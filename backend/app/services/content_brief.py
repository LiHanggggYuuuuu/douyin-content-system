"""内容任务书与拍摄清单（实施手册 §3：「新增 ``services/content_brief.py`` ——
**商品事实、拍摄清单**、镜头索引与身份约束」；契约 §3 ``content_briefs`` /
§11 ``POST /briefs``；主 PRD §8 B-01/B-02；实施手册 §9 P5.1；验收 T20）。

这个模块回答一个问题：**店主只看这一份东西，能不能把片子拍出来。**

    T20 原文：「每条包含目的、构图、动作、口播/声音、时长、光线/收音、必要证据，
    且知道哪些镜头不可缺。生成三个开头候选，可独立修改。**若店主需要猜
    '该拍什么才能证明卖点'，该条不通过。**」

为了"不用猜"，任务书里每一镜都必须自带**为什么拍它**（``purpose`` /
``evidence_for``）与**拍什么才算数**（``must_show``），而不是只写"补拍一个特写"。

⚠️ 本模块**不调用大模型**
------------------------
PRD §7 的口径是「**频数由程序计算，模型负责命名和解释**」，而本模块产出的是
**可执行、可复算的结构**（段落、镜头、事实键、证据指向），不是文案。
所以默认 ``producer="deterministic"``：同样的输入**必然**得到相同的 body
（``body_hash`` 相同 ⇒ 幂等复用，见 ``generate_brief``）。

这不只是工程偏好，也是 T18 的硬要求：「**不能凭参考口播新增商品事实**」。
口播句在本模块里**只能由事实字段模板化生成**（``SPOKEN_TEMPLATES``）——
事实里没有 ``material``，就不可能产出一句材质断言。把这句话交给模型自由发挥，
就是把 T18 的守卫交给概率。模型层将来若要接，只能做"改写措辞"，
且必须过 ``audit_claims`` 那道禁词闸（见下）。

四条结构性保证（都是"用结构挡住"，不是"用纪律挡住"）
--------------------------------------------------
1. **口播事实可追溯** —— 每句口播带 ``fact_refs``（用到了哪几个事实键），
   事实来源在 ``body["fact_sources"]`` 里能查到 ``fact_version_id``。
2. **缺证据只要求补录、不生成断言** —— 口播需要但事实里没有的键进 ``fact_gaps``，
   并给出 ``need``（补什么）。P5.1 第 2 条「缺证据要求补录，不生成材质/不过敏等断言」。
3. **三个开头候选共用同一个主张** —— 每个开头都带 ``claim_ref="main_claim"``，
   且 ``audit_claims`` 会核对三者引用的主张文本**逐字相同**。
   B-01：「生成默认最多 3 个开头，正文保持同一主张…**不得为了变体而虚构不同商品优点**」。
4. **禁词闸** —— ``FORBIDDEN_CLAIM_WORDS``（纯银/不过敏/防过敏…）在
   ``audit_claims`` 里被扫描：只要事实里没有对应字段，正文出现这些词就是缺陷。
   这条闸对**将来接模型后的产物**同样适用。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from ..models import (
    ContentBrief,
    ContentBriefShotState,
    ContentProduct,
    ProductFactVersion,
    ProductVariant,
    TemplateVersion,
)

# --------------------------------------------------------------- 状态与常量

#: 契约 §3 ``content_briefs.status``。语义见 ``generate_brief`` / ``approve_brief``。
BRIEF_DRAFT = "DRAFT"
#: 未到货的准备版（T18「商品未到货可生成准备版，实物体验相关句子明确待确认」）
BRIEF_PREP = "PREP"
#: 事实齐、已到货 ⇒ 可以照着拍
BRIEF_READY = "READY"
#: 人工批准（B-01「已批准版本」）
BRIEF_APPROVED = "APPROVED"
#: 同业务键出了新版本，此行不再是当前版本
BRIEF_SUPERSEDED = "SUPERSEDED"
BRIEF_STATUSES = frozenset({
    BRIEF_DRAFT, BRIEF_PREP, BRIEF_READY, BRIEF_APPROVED, BRIEF_SUPERSEDED,
})

#: 只有到货状态为这个值，才允许把任务书判成"可照拍"（T18）
ARRIVAL_READY = "ARRIVED"

PRODUCER_DETERMINISTIC = "deterministic"

#: 单份任务书的开头候选个数（B-01「默认最多 3 个」；T20「生成三个开头候选」）
OPENING_COUNT = 3

# ------------------------------------------------------- 镜头拍摄进度（P5.1 第 4 条）
# 实施手册 §9 P5.1 第 4 条：「拆分必拍与可替换镜头；**店主可勾选到货、已拍、待补拍**。」
# 实施手册 §9 P5.2 第 4 条：「UI 提供**补拍原因**和**一键回到对应任务书条目**。」
#
# ⚠️ 三件事分别落在三个地方，**不合并**：
#   - 到货   → 商品/规格的 ``arrival_state``（既有链路 ``POST /variants/{id}/arrival``），
#             本模块只**读**它做展示（``merge_shot_progress`` 里的派生字段）。
#   - 已拍/待补拍 → 本模块的 ``content_brief_shot_states.shoot_state``。
#   - 补拍原因   → 同表的 ``reshoot_reason``。
#
# ⚠️ 进度**外挂在表上、不写进 body**：``content_briefs.body`` 是不可变正文，
#    它的 ``body_hash`` 参与幂等判定；把进度塞进 body，"重新勾选一次"
#    就会变成"生成了一份新任务书"。见迁移 ``p5a1s0s0e0t4`` 的说明。
SHOOT_NOT_STARTED = "NOT_STARTED"   # 还没拍（初值，也是"取消已拍"后回到的状态）
SHOOT_DONE = "SHOT"                 # 已拍
SHOOT_NEEDS_RESHOOT = "NEEDS_RESHOOT"  # 待补拍
#: 与 DB 里的 ``ck_brief_shot_states_state_known`` **必须逐字一致**（两处都要改）
SHOOT_STATES = (SHOOT_NOT_STARTED, SHOOT_DONE, SHOOT_NEEDS_RESHOOT)

# --------------------------------------------------------------- 段落角色
# ⚠️ **措辞型判据**：角色靠段名/段内容里的关键词归类，模板段名是上游（P4 模板提炼）
#    自由生成的，所以这里必然有"归不进去"的情况 —— 那种情况走 ROLE_GENERIC，
#    并把模板原文当作 purpose，**不猜**。与 P4 的 wear_demo/detail_shot 同族风险
#    （见报告"措辞型判据"一节）。
ROLE_HOOK = "HOOK"
ROLE_CLAIM = "CLAIM"
ROLE_PROOF = "PROOF"
ROLE_WEAR = "WEAR"
ROLE_DETAIL = "DETAIL"
ROLE_CTA = "CTA"
ROLE_GENERIC = "GENERIC"

ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    ROLE_HOOK: ("钩子", "开场", "开头", "吸引", "冲突", "反差", "提问"),
    ROLE_CLAIM: ("卖点", "主张", "痛点", "需求", "价值"),
    # ⚠️ 顺序有影响：先判的先赢。实测把「细节」放在 PROOF 里，
    #    模板段名"细节特写"就被判成 PROOF 而不是 DETAIL
    #    —— 于是用例红在"我这个词表猜错了"，而不是"实现坏了"。
    #    "细节"归 DETAIL（它问的是"有没有凑近拍"），PROOF 只留"可核对"的词。
    ROLE_PROOF: ("证据", "证明", "实测", "对比", "参数"),
    ROLE_WEAR: ("佩戴", "上身", "上身效果", "试戴", "搭配", "使用"),
    ROLE_DETAIL: ("特写", "微距", "近景", "细节", "材质", "纹理", "表面"),
    ROLE_CTA: ("引导", "行动", "转化", "关注", "购买", "下单", "私信", "评论"),
}

#: 没有任何模板时的默认段落骨架（如实标注 ``segments_source="default"``）
DEFAULT_SEGMENTS: tuple[tuple[str, str], ...] = (
    ("钩子", "用一个具体的观察/反差把人留下来"),
    ("卖点说明", "把主卖点讲清楚，并给出支撑证据"),
    ("佩戴展示", "展示真实佩戴效果与实际比例"),
    ("行动引导", "给出自然的下一步动作"),
)

#: 角色权重（用来把模板的目标时长分配到各段）
_ROLE_WEIGHT = {
    ROLE_HOOK: 3, ROLE_CLAIM: 5, ROLE_PROOF: 5, ROLE_WEAR: 5,
    ROLE_DETAIL: 4, ROLE_CTA: 3, ROLE_GENERIC: 4,
}

#: 无模板时的默认目标时长（秒）
DEFAULT_TARGET_DURATION = 21.5

# --------------------------------------------------------------- 口播模板
# 键 → 句子模板。**只对事实里真实存在的键生成句子**（见模块 docstring 第 1、2 条）。
SPOKEN_TEMPLATES: dict[str, str] = {
    "material": "这条的材质是{value}",
    "length": "长度是{value}",
    "width": "宽度是{value}",
    "weight": "重量是{value}",
    "color": "颜色是{value}",
    "craft": "工艺是{value}",
    "clasp": "扣合方式是{value}",
    "size": "尺码是{value}",
    "care": "日常保养是{value}",
}

#: 口播必须能讲清、但事实里常常没有的键。缺了就进 ``fact_gaps``（要求补录）。
#: 只对"这个角色本来就会讲这个字段"的情况报缺（见 ``ROLE_SPOKEN_FIELDS``）——
#: 否则 CTA 段也会报"缺材质"，而 CTA 段本来就不讲材质。
REQUIRED_SPOKEN_FIELDS: tuple[str, ...] = ("material", "length")

#: **每个角色讲哪些事实字段**。刻意把口播按角色分工，而不是每段都把
#: ``SPOKEN_TEMPLATES`` 全说一遍 —— 那样三段口播会逐字重复
#: （第一版实测就是这样：钩子/卖点/证据三段都在说"长度是45cm"）。
ROLE_SPOKEN_FIELDS: dict[str, tuple[str, ...]] = {
    # 开场**不讲参数** —— 它讲的是主张（用第一个开头候选，见 build_body）。
    # 一开始把 material 也放在这里，结果开场与卖点段逐字重复同一句话。
    ROLE_HOOK: (),
    # 卖点段说全（主卖点在这里讲透）
    ROLE_CLAIM: ("material", "length", "width", "weight", "color", "craft",
                 "clasp", "size", "care"),
    # 证据段只讲**能核对**的（数值/工艺/扣合），不讲形容词
    ROLE_PROOF: ("length", "width", "weight", "clasp", "craft"),
    ROLE_WEAR: ("color", "size", "care"),
    # 行动引导段不讲参数，用 DEFAULT_CTA
    ROLE_CTA: (),
}

#: 禁词闸：事实里**没有**对应字段时，正文出现这些词即缺陷。
#: 键 = 词，值 = 一旦出现就必须具备的事实字段（具备则可出现）。
FORBIDDEN_CLAIM_WORDS: dict[str, str] = {
    "纯银": "material",
    "999银": "material",
    "925银": "material",
    "不过敏": "material",
    "防过敏": "material",
    "抗过敏": "material",
    "医用级": "material",
    "正品": "craft",
}

#: 开头机制（三个候选各用一个机制，**共用同一个主张**）
OPENING_MECHANISMS: tuple[tuple[str, str], ...] = (
    ("QUESTION", "提一个目标人群真正会问的问题，再用主张回答它"),
    ("CONTRAST", "先说一个反常识的观察，再落到主张"),
    ("CONCLUSION_FIRST", "先把结论说出来，再用证据补上"),
)

# --------------------------------------------------------------- 拍摄剧本
# 每个角色的拍摄要求。字段与 T20 逐条对应：
# purpose(目的) / composition(构图) / action(动作) / audio(口播或静音)
# / duration(时长，由权重算) / lighting(光线) / audio_capture(收音)
# / must_show(必要证据) / alternatives(替代方案)
SHOT_PLAYBOOK: dict[str, dict[str, Any]] = {
    ROLE_HOOK: {
        "purpose": "3 秒内让人知道这条片子跟他有关，别让他划走",
        "composition": "人物上半身居中偏左，留出右侧字幕安全区；商品入画",
        "action": "一个明确的小动作（抬手/转头/把商品拿到胸前），动作起止各留 1 秒余量",
        "audio": "口播",
        "lighting": "固定同一机位与光源；避免镜头内自动曝光跳变",
        "audio_capture": "手机贴近或领夹麦；**连续录完整句**，句间不停机",
        "must_show": ["商品整体轮廓", "佩戴者的上半身"],
        "alternatives": ["改用静音 + 大字幕开场", "用商品特写替代人物开场"],
    },
    ROLE_CLAIM: {
        "purpose": "把主卖点讲清楚，并且让人相信",
        "composition": "人物口播为主，讲到关键处切商品手持近景",
        "action": "手指点出商品上支撑卖点的部位，动作慢、停得住",
        "audio": "口播",
        "lighting": "与钩子段同一光源方向；商品表面避免高光过曝",
        "audio_capture": "同上；**不要在句中剪断**，语气连贯",
        "must_show": ["支撑主卖点的那个部位的特写"],
        "alternatives": ["若实物不在手边，先拍准备版并标注待确认"],
    },
    ROLE_PROOF: {
        "purpose": "给出可核对的东西，而不是再说一遍形容词",
        "composition": "固定机位，商品占画面 1/2 以上；可叠尺寸参考物",
        "action": "把要证明的部位依次转给镜头看，每个部位停留 ≥1 秒",
        "audio": "口播",
        "lighting": "均匀侧光，避免反光斑遮挡纹理",
        "audio_capture": "同上",
        "must_show": ["与卖点直接相关的证据部位（轮廓/连接处/扣合/表面）"],
        "alternatives": ["证据不在手上的，直接进待补录，不要用别的部位凑"],
    },
    ROLE_WEAR: {
        "purpose": "让人看到它**戴起来**是什么样、多大比例",
        "composition": "**固定同一机位和光线**拍佩戴前后；人物全身或半身入画以体现真实比例",
        "action": "留完整抬手和落手动作；前后各留约 1 秒剪辑余量",
        # 主 PRD §9：「静音的佩戴/特写可用，静音的必需口播不可用」⇒ 佩戴段允许静音
        "audio": "静音或口播",
        "lighting": "前后两次拍摄必须同机位同光线，否则无法对比",
        "audio_capture": "若口播：同上；若静音：保留环境底噪，避免拼接处突兀",
        "must_show": ["佩戴前的空镜", "佩戴后的实拍比例"],
        "alternatives": ["不能用摆拍的三分之一侧脸替代真实比例"],
    },
    ROLE_DETAIL: {
        "purpose": "给出只有凑近才看得到的证据",
        "composition": "超近景，商品填满画面 2/3 以上，背景干净",
        "action": "缓慢平移或旋转，让表面纹理连续入画；不要快速甩镜",
        "audio": "静音",
        "lighting": "侧逆光勾勒轮廓；避免正打闪光把纹理压平",
        "audio_capture": "不适用（静音段），但保留环境底噪",
        "must_show": ["表面纹理/刻字", "连接处", "扣合动作"],
        "alternatives": ["手机微距不够时，用近摄镜或放大后裁切（并在报告里说明画质损失）"],
    },
    ROLE_CTA: {
        "purpose": "给一个自然的下一步，不硬广",
        "composition": "商品与佩戴效果同框，字幕位留白",
        "action": "一个收尾动作（把商品放回盒中/对镜头点头）",
        "audio": "口播",
        "lighting": "同上",
        "audio_capture": "同上；尾句不要被 BGM 压掉",
        "must_show": ["商品与佩戴效果同框"],
        "alternatives": ["若结尾素材不足，用静音 + 字幕收尾"],
    },
    ROLE_GENERIC: {
        "purpose": "（模板未给出足够信息，此处直接沿用模板原文）",
        "composition": "按模板段落意图自定；保持与相邻段同一机位",
        "action": "动作要能起止分明，便于后期裁切",
        "audio": "口播",
        "lighting": "固定同一机位与光源",
        "audio_capture": "连续录完整句",
        "must_show": ["与该段目的直接相关的画面"],
        "alternatives": ["模板信息不足，建议补一条模板或人工改写本段要求"],
    },
}

#: 行动引导的默认文案（主 PRD §8 B-01「自然行动引导」）
DEFAULT_CTA = "想看上身效果的，评论区说一句，我拍给你看"


# --------------------------------------------------------------- 错误 / 工具


class ContentBriefError(Exception):
    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id() -> str:
    return str(uuid.uuid4())


def _sha256(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def brief_key(*, product_ids: Iterable[str], variant_ids: Iterable[str],
              objective: str | None, template_version_id: str | None) -> str:
    """业务键指纹：**不包含**事实版本。

    契约的列里有 ``fact_version_ids``，但我们刻意**不**把它放进业务键 ——
    事实补录之后应当得到**同一个业务键的新版本**（好让人看到"上一版是基于
    旧事实的"），而不是一个全新的业务键。
    """
    return _sha256({
        "products": sorted(product_ids),
        "variants": sorted(variant_ids),
        "objective": objective or "",
        "template": template_version_id or "",
    })


def _fact_value(entry: Any) -> Any:
    """事实字段形如 ``{"value": …, "source": …}``（见 product_catalog）。"""
    if isinstance(entry, dict):
        return entry.get("value")
    return entry


def audit_claims(text: str, facts: dict[str, Any]) -> list[str]:
    """禁词闸：返回**违规词**列表（空列表 = 通过）。

    规则：某个禁词出现，而它要求的那个事实字段不在 ``facts`` 里 ⇒ 违规。
    这条闸对"确定性产物"与"将来接模型后的产物"同样适用 ——
    所以它被单独做成一个纯函数，好让用例可以直接喂字符串来测。
    """
    if not text:
        return []
    present = set(facts or {})
    return sorted(
        word for word, field in FORBIDDEN_CLAIM_WORDS.items()
        if word in text and field not in present
    )


# --------------------------------------------------------------- 输入装配


def _normalize_variants(variants: Sequence[Any]) -> list[dict[str, str]]:
    """把契约 §11 的 ``variants`` 入参归一成 ``[{"variant_id","role"}]``。

    接受两种形态：纯 id 字符串（默认主商品），或 ``{"variant_id","role"}``。
    B-02：「成套搭配可含多个商品，但任务书**显式列出主商品和辅助商品**」
    ⇒ 所以角色的默认值只给**第一个**，其余默认 ``support``，
    且非法 role 直接报错而不是静默当作主商品。
    """
    out: list[dict[str, str]] = []
    for index, item in enumerate(variants):
        if isinstance(item, str):
            vid, role = item.strip(), ("primary" if index == 0 else "support")
        elif isinstance(item, dict):
            vid = str(item.get("variant_id") or "").strip()
            role = str(item.get("role") or ("primary" if index == 0 else "support"))
        else:
            raise ContentBriefError("VARIANT_ENTRY_INVALID",
                                    f"variants[{index}] 既不是 id 也不是对象")
        if not vid:
            raise ContentBriefError("VARIANT_ID_REQUIRED", f"variants[{index}] 缺少 variant_id")
        if role not in ("primary", "support"):
            raise ContentBriefError(
                "UNKNOWN_VARIANT_ROLE", f"未知角色 {role!r}",
                "只允许 primary / support（B-02 要求显式区分主商品与辅助商品）")
        out.append({"variant_id": vid, "role": role})
    if not out:
        raise ContentBriefError("VARIANTS_REQUIRED", "至少需要一个规格")
    if not any(v["role"] == "primary" for v in out):
        out[0]["role"] = "primary"
    if sum(1 for v in out if v["role"] == "primary") > 1:
        raise ContentBriefError(
            "MULTIPLE_PRIMARY", "只能有一个主商品",
            "B-02：成套搭配要显式列出**主**商品与辅助商品，主商品只能有一个")
    return out


def collect_facts(db, entries: Sequence[dict[str, str]]
                  ) -> tuple[list[dict[str, Any]], list[str]]:
    """取每个规格的**最新事实版本**，并在**不取最新**这件事上显式报错。

    返回 ``(snapshot, variant_ids)``，其中 ``snapshot`` 每项含
    ``variant_id/product_id/product_name/variant_key/arrival_state/fact_version_id/
    fact_version/fields/facts/unknowns/approved``。
    """
    snapshot: list[dict[str, Any]] = []
    for entry in entries:
        variant = db.get(ProductVariant, entry["variant_id"])
        if variant is None:
            raise ContentBriefError("VARIANT_NOT_FOUND",
                                    f"规格不存在：{entry['variant_id']}")
        product = db.get(ContentProduct, variant.product_id)
        latest = (db.query(ProductFactVersion)
                  .filter(ProductFactVersion.variant_id == variant.id)
                  .order_by(ProductFactVersion.version.desc()).first())
        facts = dict(latest.facts or {}) if latest is not None else {}
        snapshot.append({
            "variant_id": variant.id,
            "product_id": variant.product_id,
            "product_name": product.name if product is not None else "",
            "variant_key": variant.variant_key,
            "role": entry["role"],
            "arrival_state": variant.arrival_state,
            "fact_version_id": latest.id if latest is not None else None,
            "fact_version": latest.version if latest is not None else None,
            "facts": facts,
            "fields": sorted(facts),
            "unknowns": list(latest.unknowns or []) if latest is not None else [],
            "approved": bool(latest is not None and latest.approved_at is not None),
        })
    return snapshot, [s["variant_id"] for s in snapshot]


def load_template(db, template_version_id: str | None) -> TemplateVersion | None:
    if not template_version_id:
        return None
    row = db.get(TemplateVersion, template_version_id)
    if row is None:
        raise ContentBriefError("TEMPLATE_VERSION_NOT_FOUND",
                                f"模板版本不存在：{template_version_id}")
    return row


def template_requirements(template: TemplateVersion | None) -> list[dict[str, Any]]:
    """把模板版本 body 里的**要求项原样带出来**（不解释、不映射）。

    ⚠️ **实测缺口（2026-10-03）**：生产库真实模板 ``p4-template-v3`` 的 body 里
    **没有** ``structure``（段落骨架），只有 ``required`` / ``observable_only``
    两组**特征门槛**：

        {"group": …, "required": [{"feature": "开场即给出钩子", "support_rate": 1.0, …}],
         "observable_only": [{"level": "WEAK", "feature": "有超近距细节…", …}], …}

    而主 PRD §7 要的「开头机制 / 口播槽位 / 每段目的 / 证据镜头要求 / 替代镜头 /
    时长范围 / 必需可选段 / CTA类型 / 拍摄条件 / 不可迁移因素」**在 P4 的产物里不存在**
    ⇒ 段落骨架目前只能走内置默认（``segments_source == "default"``），这一点会在
    响应与报告里如实暴露。

    本函数**只做透传**：让店主能看到"这个模板要求片子里必须有什么"。
    ⚠️ 它**不**替业主决定"这条特征该对应哪个镜头" —— 那是产品决策，
    需要业主认可一条映射规则后再落（写进报告"没做的与边界"）。
    """
    if template is None:
        return []
    body = template.body or {}
    out: list[dict[str, Any]] = []
    for level, key in (("REQUIRED", "required"), ("OPTIONAL", "observable_only")):
        for item in body.get(key) or []:
            if isinstance(item, dict):
                # ⚠️ 用 ``bucket`` 而不是 ``level``：``observable_only`` 项自己带
                # ``level: "WEAK"``（那是**强弱档位**，与本函数的**分组**是两件事）。
                # 一开始写成 ``{"level": level, **item}`` ⇒ item 的 level 把分组覆盖了，
                # 于是"观察项"看起来像"必需项"。
                out.append({"bucket": level, **item})
    return out


# --------------------------------------------------------------- 结构生成


def _role_of(name: str, content: str) -> str:
    """把模板段落归类到有限角色集。归不进去 = ``GENERIC``（**不猜**）。

    ⚠️ **段名优先于段内容**。段名是模板给出的段落角色，内容只是描述。
    实测：段名"细节特写" + 内容"表面纹理证据"，若把两者拼成一个字符串一起匹配，
    内容里的"证据"会先命中 ``ROLE_PROOF`` ⇒ 整段判成 PROOF（判据红，实现没错）。
    所以先只拿段名匹配一轮，归不进去才把内容并进来。
    """
    haystacks = (str(name or ""), f"{name or ''} {content or ''}")
    for text in haystacks:
        for role, words in ROLE_KEYWORDS.items():
            if any(w in text for w in words):
                return role
    return ROLE_GENERIC


def segment_plan(template: TemplateVersion | None
                 ) -> tuple[list[dict[str, str]], str, float]:
    """取段落骨架。返回 ``(segments, segments_source, target_duration)``。

    ``segments_source`` 有两个值：``template:<版本id>`` / ``default``。
    后者会在报告与响应里如实暴露 —— "这份任务书不是照任何模板生成的"。
    """
    body = (template.body or {}) if template is not None else {}
    structure = body.get("structure") or []
    segments: list[dict[str, str]] = []
    for index, item in enumerate(structure):
        if isinstance(item, str):
            name, content = item, ""
        elif isinstance(item, dict):
            name = str(item.get("segment") or item.get("name") or f"第{index + 1}段")
            content = str(item.get("content") or "")
        else:
            continue
        segments.append({"segment": name, "content": content,
                         "role": _role_of(name, content)})
    if segments:
        target = body.get("target_duration")
        try:
            target = float(target)
        except (TypeError, ValueError):
            target = DEFAULT_TARGET_DURATION
        if target <= 0:
            target = DEFAULT_TARGET_DURATION
        return segments, f"template:{template.id}", target
    return ([{"segment": n, "content": c, "role": _role_of(n, c)}
             for n, c in DEFAULT_SEGMENTS], "default", DEFAULT_TARGET_DURATION)


def _duration_range(role: str, weights_total: int, target_seconds: float
                    ) -> list[int]:
    """按角色权重把目标时长分配到该段，给出 ``[下界, 上界]``（毫秒，100ms 取整）。"""
    weight = _ROLE_WEIGHT.get(role, _ROLE_WEIGHT[ROLE_GENERIC])
    center = target_seconds * 1000.0 * weight / max(1, weights_total)
    lo = int(round(center * 0.8 / 100.0) * 100)
    hi = int(round(center * 1.2 / 100.0) * 100)
    return [max(500, lo), max(1000, hi)]


def _spoken_for(snapshot: dict[str, Any], role: str
                ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """为一个规格 + 一个角色生成口播句。

    返回 ``(texts, used_fields, gaps)``。**只有事实里存在的键才会被说出** ——
    这是"不生成材质/不过敏等断言"的结构性落点。
    """
    facts = snapshot.get("facts") or {}
    wanted = ROLE_SPOKEN_FIELDS.get(role, ())
    texts: list[str] = []
    used: list[str] = []
    for key in wanted:
        if key not in facts:
            continue
        value = _fact_value(facts[key])
        if value in (None, "", []):
            continue
        texts.append(SPOKEN_TEMPLATES[key].format(value=value))
        used.append(key)
    if role == ROLE_HOOK and texts:
        texts = texts[:1]          # 开场只留一句，避免一上来就堆参数
        used = used[:1]
    # 缺证据的必需字段：只**要求补录**，不生成断言。
    # 只对"这个角色本来就会讲"的字段报缺（见 ROLE_SPOKEN_FIELDS 的说明）。
    gaps: list[dict[str, Any]] = []
    known_unknown = {str(u) for u in (snapshot.get("unknowns") or [])}
    for field in REQUIRED_SPOKEN_FIELDS:
        if field not in wanted or field in facts:
            continue
        gaps.append({
            "variant_id": snapshot["variant_id"],
            "field": field,
            "roles": [role],
            "reason": ("事实版本里已标为待确认" if field in known_unknown
                       else "口播需要但事实版本里没有这个字段"),
            "need": f"补录 {field} 的真实取值（店主确认/实测/源记录），再来生成这句口播",
        })
    return texts, used, gaps


def _merge_gaps(gaps: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一个规格的同一个字段只报一条，``roles`` 合并。

    第一版实测：三个口播角色各报一次 ``material`` ⇒ 任务书里同一件事写三遍，
    看起来像三个问题，其实是一个。
    """
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for gap in gaps:
        key = (str(gap.get("variant_id")), str(gap.get("field")))
        if key not in merged:
            merged[key] = {**gap, "roles": list(gap.get("roles") or [])}
            continue
        roles = set(merged[key]["roles"]) | set(gap.get("roles") or [])
        merged[key]["roles"] = sorted(roles)
    return [merged[k] for k in sorted(merged)]


def build_body(*, snapshot: Sequence[dict[str, Any]], objective: str | None,
               template: TemplateVersion | None, segments_source: str,
               segments: Sequence[dict[str, str]], target_duration: float,
               template_requirements: Sequence[dict[str, Any]] = ()
               ) -> dict[str, Any]:
    """组装任务书正文（B-01 输出 + B-02 拍摄清单）。**纯函数**，好测。"""
    weights_total = sum(_ROLE_WEIGHT.get(s["role"], _ROLE_WEIGHT[ROLE_GENERIC])
                        for s in segments) or 1
    primary = next(s for s in snapshot if s["role"] == "primary")

    # --- 一个主卖点（B-01「一个主卖点」；T20 的"证明卖点"指的就是它）---
    main_claim = {
        "id": "main_claim",
        "text": _claim_text(primary),
        "fact_refs": list(primary["fields"]),
        "variant_id": primary["variant_id"],
    }

    # --- 三个开头候选：共用同一个主张（B-01）---
    openings = []
    for index, (mechanism, how) in enumerate(OPENING_MECHANISMS[:OPENING_COUNT]):
        openings.append({
            "id": f"open-{index + 1}",
            "mechanism": mechanism,
            "how": how,
            "text": _opening_text(mechanism, primary, main_claim["text"]),
            "claim_ref": main_claim["id"],
            "claim_text": main_claim["text"],
            "independent": True,
        })

    # --- 逐段口播 + 拍摄清单 ---
    spoken_lines: list[dict[str, Any]] = []
    shot_list: list[dict[str, Any]] = []
    fact_gaps: list[dict[str, Any]] = []
    not_arrived = [s for s in snapshot if s["arrival_state"] != ARRIVAL_READY]

    for seq, seg in enumerate(segments, start=1):
        role = seg["role"]
        play = SHOT_PLAYBOOK.get(role, SHOT_PLAYBOOK[ROLE_GENERIC])
        duration = _duration_range(role, weights_total, target_duration)
        # 口播只由主商品产出（辅助商品不抢主张）；静音角色不给口播。
        # 收尾段没有事实句可讲，它的口播就是行动引导本身。
        texts, used, gaps = ([], [], [])
        line_kind = "FACT"       # FACT：由事实字段模板化生成，必然带 fact_refs
        if play["audio"] == "口播":
            texts, used, gaps = _spoken_for(primary, role)
            fact_gaps.extend(gaps)
            if role == ROLE_HOOK and openings:
                # 开场那句就是**第一个开头候选**：既让"三个开头候选"不是摆设，
                # 又保证开场说的是主张而不是参数（否则会与卖点段逐字重复）。
                # 它挂的事实 = 主张挂的事实（那句里确实报了这些值）——
                # 开场句也是口播，同样要能追到事实，否则 P5.1 第 2 条在这一段就断了。
                texts, used = [openings[0]["text"]], list(main_claim["fact_refs"])
                line_kind = "OPENING"
            if role == ROLE_CTA and not texts:
                texts, used = [DEFAULT_CTA], []
                line_kind = "CTA"   # 行动引导不报商品事实，所以 fact_refs 允许为空
        shot_hint = texts[0] if texts else ""
        for text in texts:
            spoken_lines.append({
                "segment": seg["segment"], "role": role, "text": text,
                "kind": line_kind,
                "fact_refs": list(used),
                "variant_id": primary["variant_id"],
                "pending_confirmation": bool(not_arrived),
            })
        shot_list.append({
            "seq": seq,
            "segment": seg["segment"],
            "segment_content": seg["content"],
            "role": role,
            "variant_id": primary["variant_id"],
            "product_role": "primary",
            "purpose": play["purpose"],
            "composition": play["composition"],
            "action": play["action"],
            "audio": play["audio"],
            "spoken_hint": shot_hint,
            "duration_range_ms": duration,
            # T18：未到货时"实物体验相关句子明确待确认"
            "pending_confirmation": bool(not_arrived),
            "lighting": play["lighting"],
            "audio_capture": play["audio_capture"],
            "must_show": list(play["must_show"]),
            "evidence_for": ([main_claim["id"]] if role in
                             (ROLE_HOOK, ROLE_CLAIM, ROLE_PROOF, ROLE_WEAR, ROLE_DETAIL)
                             else []),
            # T20「知道哪些镜头不可缺」：钩子/卖点/证据段必拍，其余可替换
            "required": role in (ROLE_HOOK, ROLE_CLAIM, ROLE_PROOF),
            "alternatives": list(play["alternatives"]),
            # 初值：还没拍。真正的进度由 set_shot_state 外挂在
            # content_brief_shot_states 上，读时用 merge_shot_progress 合上来。
            "shoot_state": SHOOT_NOT_STARTED,
        })

    fact_gaps = _merge_gaps(fact_gaps)
    body: dict[str, Any] = {
        "schema_version": "1.0",
        "objective": objective or "",
        "audience": _audience(primary, objective),
        "main_claim": main_claim,
        "openings": openings,
        "spoken_lines": spoken_lines,
        "shot_list": shot_list,
        "cta": {"text": DEFAULT_CTA, "kind": "COMMENT_PROMPT"},
        "products": [{
            "variant_id": s["variant_id"], "product_id": s["product_id"],
            "product_name": s["product_name"], "variant_key": s["variant_key"],
            "role": s["role"], "arrival_state": s["arrival_state"],
            "display_set": sorted({s["product_name"]} | {s["variant_key"]}),
        } for s in snapshot],
        "fact_sources": [{
            "variant_id": s["variant_id"], "fact_version_id": s["fact_version_id"],
            "fact_version": s["fact_version"], "fields": list(s["fields"]),
            "approved": s["approved"], "arrival_state": s["arrival_state"],
        } for s in snapshot],
        "segments_source": segments_source,
        "target_duration_s": target_duration,
        #: 模板要求项**原样透传**（见 template_requirements 的说明：
        #: 真实模板 body 里没有段落骨架，只有特征门槛）
        "template_requirements": list(template_requirements),
        "unknowns": sorted({u for s in snapshot for u in s["unknowns"]}),
        "fact_gaps": fact_gaps,
        "alternatives": [
            "若关键证据不在手上，先按已确认事实拍准备版，并保持本任务书的 fact_gaps 可见",
            "若某段实物体验无法完成，删段而不是用不相关素材填时长（PRD §10 C-01）",
        ],
        "review": {
            "facts_passed": not fact_gaps,
            "pending_facts": sorted({g["field"] for g in fact_gaps}),
            "shootable": not not_arrived and not fact_gaps,
            "approved": False,
        },
    }
    return body


def _claim_text(primary: dict[str, Any]) -> str:
    """主卖点文案。**只由已确认事实拼出**；没有事实就退回"待补录"表述。"""
    facts = primary.get("facts") or {}
    parts: list[str] = []
    for key in ("material", "length", "color", "craft", "weight"):
        if key in facts:
            value = _fact_value(facts[key])
            if value not in (None, "", []):
                parts.append(str(value))
    name = primary.get("product_name") or "这件商品"
    if parts:
        return f"{name}：" + "、".join(parts) + "，值得上手细看"
    return f"{name}：实物细节见画面（参数待补录后再定稿）"


def _opening_text(mechanism: str, primary: dict[str, Any], claim: str) -> str:
    """三个开头候选共用 ``claim``（同一个主张），只改**说法**不改**主张**。"""
    name = primary.get("product_name") or "这件"
    if mechanism == "QUESTION":
        return f"为什么有人戴起来像换了个人？{claim}"
    if mechanism == "CONTRAST":
        return f"别急着买贵的 —— 先把{name}这个细节看清楚。{claim}"
    return f"{claim}（先给结论，证据在后面）"


def _audience(primary: dict[str, Any], objective: str | None) -> dict[str, str]:
    """目标人群/情境（P5.1 第 1 条）。"""
    category = primary.get("product_name") or "配饰"
    return {
        "who": f"正在挑 {category} 的男性用户",
        "situation": objective or "日常通勤/送礼场景下希望一眼看出质感的购买决策",
    }


# --------------------------------------------------------------- 落库


def _brief_status(*, snapshot: Sequence[dict[str, Any]], fact_gaps: Sequence[dict]
                  ) -> str:
    if any(s["arrival_state"] != ARRIVAL_READY for s in snapshot):
        return BRIEF_PREP
    if fact_gaps:
        return BRIEF_DRAFT
    return BRIEF_READY


def generate_brief(db, *, variants: Sequence[Any], objective: str | None = None,
                   template_version_id: str | None = None,
                   created_by: str | None = None,
                   template: TemplateVersion | None = None) -> dict[str, Any]:
    """生成（或幂等复用）一份内容任务书。

    幂等键 = ``(brief_key, body_hash)``：同样的输入**不**产生新版本
    （``reused=True``）；输入变了才产生 ``version+1``，并把同业务键的旧行
    置 ``SUPERSEDED``（契约「版本改变使未渲染计划待复核」）。

    ⚠️ 旧行的 ``approved_at`` / ``approved_by`` **保留不清** ——
    "它确实被批准过"这段历史不该因为出了新版就消失。
    """
    entries = _normalize_variants(variants)
    snapshot, variant_ids = collect_facts(db, entries)
    if template is None:
        template = load_template(db, template_version_id)
    segments, segments_source, target_duration = segment_plan(template)

    body = build_body(snapshot=snapshot, objective=objective, template=template,
                      segments_source=segments_source, segments=segments,
                      target_duration=target_duration,
                      template_requirements=template_requirements(template))
    body_hash = _sha256(body)
    product_ids = sorted({s["product_id"] for s in snapshot})
    key = brief_key(product_ids=product_ids, variant_ids=variant_ids,
                    objective=objective, template_version_id=template_version_id)
    fact_version_ids = [s["fact_version_id"] for s in snapshot if s["fact_version_id"]]

    same = (db.query(ContentBrief)
            .filter(ContentBrief.brief_key == key,
                    ContentBrief.body_hash == body_hash,
                    # ⚠️ **必须排除已被取代的行**（DC-02 §5.4）。有了"改开头出新版"之后，
                    #    把输入改回原样会命中原版（已 ``SUPERSEDED``）的 body_hash ⇒
                    #    返回一份"已被取代"的任务书并撒谎说 ``reused=true``。
                    ContentBrief.status != BRIEF_SUPERSEDED).first())
    if same is not None:
        return {"brief": same, "reused": True, "previous_version": None}

    last = (db.query(ContentBrief)
            .filter(ContentBrief.brief_key == key)
            .order_by(ContentBrief.version.desc()).first())
    version = (last.version + 1) if last is not None else 1

    row = ContentBrief(
        id=_new_id(), product_ids=product_ids, variant_ids=list(variant_ids),
        fact_version_ids=fact_version_ids, template_version_id=template_version_id,
        objective=objective, version=version, brief_key=key,
        status=_brief_status(snapshot=snapshot, fact_gaps=body["fact_gaps"]),
        body=body, body_hash=body_hash,
        unknown_facts=body["unknowns"], fact_gaps=body["fact_gaps"],
        producer=PRODUCER_DETERMINISTIC,
        created_by=(created_by.strip() if created_by and created_by.strip() else None),
        created_at=_utcnow(), updated_at=_utcnow(),
    )
    db.add(row)
    # 同业务键的旧版本：只置状态，**不动** approved_* 与 body
    for old in (db.query(ContentBrief)
                .filter(ContentBrief.brief_key == key,
                        ContentBrief.id != row.id).all()):
        old.status = BRIEF_SUPERSEDED
        old.updated_at = _utcnow()
    db.flush()
    return {"brief": row, "reused": False,
            "previous_version": (last.version if last is not None else None)}


def list_briefs(db, *, status: str | None = None,
                limit: int = 50) -> list[ContentBrief]:
    query = db.query(ContentBrief)
    if status:
        query = query.filter(ContentBrief.status == status)
    return (query.order_by(ContentBrief.created_at.desc(), ContentBrief.version.desc())
            .limit(limit).all())


def get_brief(db, brief_id: str) -> ContentBrief | None:
    return db.get(ContentBrief, brief_id)


def approve_brief(db, *, brief: ContentBrief, approved_by: str,
                  expected_version: int | None = None) -> ContentBrief:
    """批准这份任务书（契约 §11 ``POST /briefs/{version}/approve``）。

    ⚠️ 契约原文给的语义是「**未确认事实拒绝**」，所以：
    只要 ``unknown_facts`` 或 ``fact_gaps`` 非空，就**拒绝**，
    并把"还缺什么"原样带回 —— 而不是"批准但打个待确认标记"。
    """
    if expected_version is not None and int(expected_version) != int(brief.version):
        raise ContentBriefError(
            "BRIEF_VERSION_CONFLICT",
            f"期望版本 {expected_version}，当前版本 {brief.version}",
            "请在最新版本上再试；旧版本可能已被新输入取代")
    if not (approved_by or "").strip():
        raise ContentBriefError("APPROVER_REQUIRED",
                                "批准任务书必须记录批准人",
                                "B-01「脚本审核需标…已批准版本」")
    pending = sorted({str(u) for u in (brief.unknown_facts or [])}
                     | {str(g.get("field")) for g in (brief.fact_gaps or [])})
    if pending:
        raise ContentBriefError(
            "BRIEF_UNCONFIRMED_FACTS",
            f"还有未确认事实，不能批准：{pending}",
            "契约 §11：未确认事实拒绝；先补录事实并重新生成任务书")
    if brief.status == BRIEF_SUPERSEDED:
        raise ContentBriefError("BRIEF_SUPERSEDED",
                                "这份任务书已被新版本取代，不能批准",
                                "请批准当前版本")
    brief.status = BRIEF_APPROVED
    brief.approved_at = _utcnow()
    brief.approved_by = approved_by.strip()
    brief.updated_at = _utcnow()
    db.flush()
    return brief


# ------------------------------------------- 开头候选编辑（T20「可独立修改」）
# 决策与论证见 `docs/implementation-reports/design-changes/DC-02-opening-edit.md`，
# 契约侧新增行见《02-数据与接口契约》v1.1 §11。
#
# 一句话语义：**只改某一个候选的文案，产出任务书新版本；正文永不原地改。**
# 这样既不破坏 `body_hash` 参与的幂等（DC-02 方案 C 被否的理由），
# 也不把正文拆到外挂表里（方案 D 被否的理由）。

#: 新版本正文里记录编辑溯源的键（**只在真的有编辑时存在**）。
OPENING_EDITS_KEY = "opening_edits"


def opening_ids(body: dict[str, Any] | None) -> list[str]:
    """这份任务书里三个开头候选的 ``id``（保持正文顺序）。空 ⇒ 没有候选。"""
    return [str(o.get("id")) for o in (body or {}).get("openings") or []
            if o.get("id")]


def _facts_of_body(body: dict[str, Any] | None) -> dict[str, Any]:
    """从**正文**反推"这份任务书具备哪些事实字段"。

    ⚠️ 与 ``audit_body`` 取的是同一处（``fact_sources[].fields``），
    这样"生成时过的闸"与"编辑时过的闸"是**同一个事实集合**，不会一个新一个旧。
    """
    facts: dict[str, Any] = {}
    for src in (body or {}).get("fact_sources") or []:
        for field in src.get("fields") or []:
            facts[field] = True
    return facts


def _base_status_from_brief(brief: ContentBrief) -> str:
    """把"编辑产生的新版本"该有的状态重新算出来（**不用旧行的 status**）。

    ⚠️ 关键点：**旧行是 ``APPROVED`` 不能直接继承**。新版本的文案与"被批准的那份"
    已经不同（B-01 要的是"已批准版本"可追），继续标 ``APPROVED`` 就等于
    "没批准过的东西顶着已批准的牌子"。所以按与 ``_brief_status`` **同一规则**重算：
    有未到货 ⇒ ``PREP``；有事实缺口 ⇒ ``DRAFT``；否则 ``READY``。
    """
    body = brief.body or {}
    if any(p.get("arrival_state") != ARRIVAL_READY
           for p in body.get("products") or []):
        return BRIEF_PREP
    if brief.fact_gaps:
        return BRIEF_DRAFT
    return BRIEF_READY


def edit_opening(db, *, brief: ContentBrief, key: str, text: str,
                 updated_by: str, expected_version: int | None = None
                 ) -> dict[str, Any]:
    """改**某一个**开头候选的文案（T20「三个开头候选，可独立修改」）。

    返回 ``{"brief": <新版本行>, "reused": bool, "previous_version": int|None}``
    —— 与 ``generate_brief`` 同形，好让调用方用同一套逻辑处理版本。

    校验（**缺一条就拒，不静默**）：

    - 任务书存在、且不是 ``SUPERSEDED``（``BRIEF_SUPERSEDED``）——
      从一份"已被取代的旧版"上编辑会从历史里岔出一条新版本，必须先在最新版上改；
    - ``key`` 落在本版 ``body.openings[].id`` 里（``OPENING_NOT_FOUND``）；
    - ``text`` 去空白后非空（``OPENING_TEXT_REQUIRED``）——
      把候选删成空不是"编辑"，是把 T20 的"三个候选"变成两个；
    - ``updated_by`` 非空（``OPENING_ACTOR_REQUIRED``）—— 同镜头进度：无记名改不了事后追责；
    - ``expected_version`` 是乐观锁，与当前版本不符 ⇒ ``BRIEF_VERSION_CONFLICT``；
    - **禁词闸**：新文案过 ``audit_claims``，出现事实支撑不了的断言 ⇒
      ``OPENING_CLAIM_UNSUPPORTED``。理由与 T18 同源：**店主手写也不能凭空造商品事实**
      —— 新开一个不设闸的写入口，等于把批次 4 的守卫旁路掉。

    幂等：新文案与当前版本该候选**逐字相同** ⇒ 不产生新版本（``reused=True``）。
    """
    if brief is None:
        raise ContentBriefError("BRIEF_NOT_FOUND", "任务书不存在", "先 POST /briefs 生成")
    if brief.status == BRIEF_SUPERSEDED:
        raise ContentBriefError(
            "BRIEF_SUPERSEDED", "这份任务书已被新版本取代，不能在它上面编辑开头",
            "请在当前版本上编辑（GET /briefs/{id} 拿最新版本）")
    if expected_version is not None and int(expected_version) != int(brief.version):
        raise ContentBriefError(
            "BRIEF_VERSION_CONFLICT",
            f"期望版本 {expected_version}，当前版本 {brief.version}",
            "重新 GET /briefs/{id} 取最新版本再提交；不要在旧版本上改")

    body = brief.body or {}
    ids = opening_ids(body)
    if not ids:
        raise ContentBriefError(
            "BRIEF_HAS_NO_OPENINGS", "这份任务书没有开头候选，无法编辑",
            "先 POST /briefs 生成正文（body.openings 非空）")
    if key not in ids:
        raise ContentBriefError(
            "OPENING_NOT_FOUND", f"开头候选 {key!r} 不在本任务书里（有效：{ids}）",
            "候选 id 就是 body.openings[].id（open-1 / open-2 / open-3）")

    new_text = (text or "").strip()
    if not new_text:
        raise ContentBriefError(
            "OPENING_TEXT_REQUIRED", "开头候选文案不能为空",
            "T20 要的是三个候选**可修改**，不是可删除；删候选请改输入重新生成")
    actor = (updated_by or "").strip()
    if not actor:
        raise ContentBriefError(
            "OPENING_ACTOR_REQUIRED", "修改开头候选必须记录操作人",
            "无记名改文案后无法追问'当时是谁改的'")
    hits = audit_claims(new_text, _facts_of_body(body))
    if hits:
        raise ContentBriefError(
            "OPENING_CLAIM_UNSUPPORTED",
            f"新文案里有事实支撑不了的断言：{hits}",
            "先补录对应事实，或把断言改成画面能证明的说法（T18：不能凭参考口播新增商品事实）")

    target = next(o for o in body["openings"] if o.get("id") == key)
    if (target.get("text") or "") == new_text:
        return {"brief": brief, "reused": True, "previous_version": None}

    # 深拷贝后**只动那一条**；`claim_ref` / `claim_text` 一律不碰（B-01：不得换主张）
    new_body = json.loads(json.dumps(body, ensure_ascii=False, default=str))
    for opening in new_body.get("openings") or []:
        if opening.get("id") == key:
            opening["text"] = new_text
    edits = list(new_body.get(OPENING_EDITS_KEY) or [])
    edits.append({
        "opening_key": key,
        "edited_by": actor,
        "source_version": int(brief.version),
        "previous_text": target.get("text") or "",
        "new_text": new_text,
    })
    new_body[OPENING_EDITS_KEY] = edits
    body_hash = _sha256(new_body)

    same = (db.query(ContentBrief)
            .filter(ContentBrief.brief_key == brief.brief_key,
                    ContentBrief.body_hash == body_hash,
                    ContentBrief.status != BRIEF_SUPERSEDED).first())
    if same is not None:
        return {"brief": same, "reused": True, "previous_version": None}

    last = (db.query(ContentBrief)
            .filter(ContentBrief.brief_key == brief.brief_key)
            .order_by(ContentBrief.version.desc()).first())
    version = (last.version + 1) if last is not None else 1

    row = ContentBrief(
        id=_new_id(),
        product_ids=list(brief.product_ids or []),
        variant_ids=list(brief.variant_ids or []),
        fact_version_ids=list(brief.fact_version_ids or []),
        template_version_id=brief.template_version_id,
        objective=brief.objective,
        version=version, brief_key=brief.brief_key,
        # 状态**重算**，不继承（旧行 APPROVED 不能带到新版本上，见 _base_status_from_brief）
        status=_base_status_from_brief(brief),
        body=new_body, body_hash=body_hash,
        unknown_facts=list(brief.unknown_facts or []),
        fact_gaps=list(brief.fact_gaps or []),
        producer=brief.producer,
        created_by=actor,
        created_at=_utcnow(), updated_at=_utcnow(),
    )
    db.add(row)
    for old in (db.query(ContentBrief)
                .filter(ContentBrief.brief_key == brief.brief_key).all()):
        if old.id == row.id:
            continue
        # 只置状态；**不动** body / body_hash / approved_*（旧版仍可解析、批准历史留在原地）
        old.status = BRIEF_SUPERSEDED
        old.updated_at = _utcnow()
    db.flush()
    return {"brief": row, "reused": False, "previous_version": brief.version}


# ------------------------------------------------- 镜头拍摄进度（P5.1 第 4 条）


def shot_seqs(body: dict[str, Any] | None) -> list[int]:
    """任务书正文里所有镜头条目的 ``seq``（升序）。"""
    return sorted(int(s["seq"]) for s in (body or {}).get("shot_list") or []
                  if s.get("seq") is not None)


def list_shot_states(db, brief_id: str) -> list[ContentBriefShotState]:
    """读一份任务书的全部进度行（按 ``seq`` 升序）。**没有行 = 还没勾过。**"""
    return (db.query(ContentBriefShotState)
            .filter(ContentBriefShotState.brief_id == brief_id)
            .order_by(ContentBriefShotState.seq.asc()).all())


def set_shot_state(db, *, brief: ContentBrief, seq: int, shoot_state: str,
                   updated_by: str, reshoot_reason: str | None = None,
                   expected_version: int | None = None) -> ContentBriefShotState:
    """记录任务书里**某一个镜头条目**的拍摄进度（P5.1 第 4 条 / P5.2 第 4 条）。

    这是**唯一**一处新增的写动作，存在理由与它为什么不算"隐式业务动作"，
    写在迁移 ``p5a1s0s0e0t4`` 的文件头（三条论证）。要点：

    - 它是**规格明写**的动作（"店主可勾选…"），且**只有店主显式输入**才产生；
    - 它**没有业务副作用**：不加作业、不动门控、不碰 ``body`` / ``body_hash``；
    - 同类先例（"到货由店主录入"）已按同纪律落地。

    校验（缺一条就拒，不静默）：

    - ``seq`` 必须落在本任务书 ``body.shot_list`` 的序号集合里；
    - ``shoot_state`` 必须在 ``SHOOT_STATES`` 里；
    - ``updated_by`` 必填 —— 无记名勾选事后追不回"当时是谁说拍好了"；
    - ``expected_version`` 是乐观锁：传了就必须与当前版本一致，否则
      ``SHOT_STATE_VERSION_CONFLICT``，**不覆盖**别人的改动。
      ``expected_version=0`` = "我认为这条还没被记过进度"。

    ⚠️ ``reshoot_reason`` 属于**当前状态**：勾 ``SHOT`` 时不带原因即清空
    （它记录的是"这次为什么待补拍"，不是一条永久的备注）。
    """
    if brief is None:
        raise ContentBriefError("BRIEF_NOT_FOUND", "任务书不存在", "先 POST /briefs 生成")
    body = brief.body or {}
    valid = shot_seqs(body)
    if not valid:
        raise ContentBriefError(
            "BRIEF_HAS_NO_SHOT_LIST", "这份任务书没有镜头清单，无法记进度",
            "先 POST /briefs 生成正文（body.shot_list 非空）")
    if int(seq) not in valid:
        raise ContentBriefError(
            "SHOT_SEQ_NOT_FOUND", f"镜头序号 {seq} 不在本任务书里（有效：{valid}）",
            "序号就是 body.shot_list[].seq（从 1 起）")
    if shoot_state not in SHOOT_STATES:
        raise ContentBriefError(
            "UNKNOWN_SHOOT_STATE", f"未知拍摄进度 {shoot_state!r}",
            f"允许值：{list(SHOOT_STATES)}")
    actor = (updated_by or "").strip()
    if not actor:
        raise ContentBriefError(
            "SHOOT_ACTOR_REQUIRED", "勾选拍摄进度必须记录操作人",
            "无记名改状态后无法追问'当时是谁说拍好了'")

    row = (db.query(ContentBriefShotState)
           .filter(ContentBriefShotState.brief_id == brief.id,
                   ContentBriefShotState.seq == int(seq)).first())
    current = int(row.version) if row is not None else 0
    if expected_version is not None and int(expected_version) != current:
        raise ContentBriefError(
            "SHOT_STATE_VERSION_CONFLICT",
            f"期望进度版本 {expected_version}，当前 {current}",
            "重新 GET /briefs/{id} 取最新 shot_progress 再提交")

    reason = (reshoot_reason or "").strip() or None
    if row is None:
        row = ContentBriefShotState(
            id=_new_id(), brief_id=brief.id, seq=int(seq),
            shoot_state=shoot_state, reshoot_reason=reason,
            updated_by=actor, version=1,
            created_at=_utcnow(), updated_at=_utcnow())
        db.add(row)
    else:
        row.shoot_state = shoot_state
        row.reshoot_reason = reason
        row.updated_by = actor
        row.version = current + 1
        row.updated_at = _utcnow()
    # ⚠️ 不碰 brief.body / body_hash / brief.updated_at —— 进度是外挂状态，
    #    不改变"这份任务书的正文是什么"（见迁移 p5a1s0s0e0t4 文件头）。
    db.flush()
    return row


def live_arrival(db, variant_ids: Sequence[str]) -> dict[str, str | None]:
    """按规格 id 取**当前**到货状态（真值在 ``product_variants``）。

    ⚠️ 到货**不是任务书正文的一部分**：``body["products"][].arrival_state``
    是**生成那一刻的快照**（正文不可变），而界面要回答的是"**现在能不能拍**"。
    所以读的时候现场取一次，快照只作为查不到时的回落。
    """
    ids = [v for v in dict.fromkeys(variant_ids or []) if v]
    if not ids:
        return {}
    rows = db.query(ProductVariant).filter(ProductVariant.id.in_(ids)).all()
    return {r.id: r.arrival_state for r in rows}


def merge_shot_progress(body: dict[str, Any] | None,
                        states: Sequence[ContentBriefShotState],
                        arrival_by_variant: dict[str, str | None] | None = None
                        ) -> list[dict[str, Any]]:
    """把进度**外挂**到 ``shot_list`` 上，返回**新**列表（不改入参）。

    每一镜多出：

    - ``shoot_state`` / ``reshoot_reason`` / ``shoot_updated_by`` /
      ``shoot_updated_at`` / ``shoot_version`` —— 来自进度表；
      没有进度行的镜头回落成 ``NOT_STARTED`` / ``None`` / ``shoot_version=0``。
    - ``arrival_state`` —— **派生读**：真值在商品/规格上（既有链路）。
      ``arrival_by_variant`` 给了就用它（``brief_view`` 传的是**现场取**的当前值），
      没给就用正文里那份生成时刻的快照。**不复制、不落库。**
    """
    by_seq = {int(s.seq): s for s in states}
    arrival = {p.get("variant_id"): p.get("arrival_state")
               for p in (body or {}).get("products") or []}
    if arrival_by_variant:
        arrival.update(arrival_by_variant)
    out: list[dict[str, Any]] = []
    for shot in (body or {}).get("shot_list") or []:
        item = dict(shot)
        row = by_seq.get(int(item.get("seq", -1)))
        item["shoot_state"] = row.shoot_state if row is not None else SHOOT_NOT_STARTED
        item["reshoot_reason"] = row.reshoot_reason if row is not None else None
        item["shoot_updated_by"] = row.updated_by if row is not None else None
        item["shoot_updated_at"] = (row.updated_at.isoformat()
                                    if row is not None and row.updated_at else None)
        item["shoot_version"] = int(row.version) if row is not None else 0
        item["arrival_state"] = arrival.get(item.get("variant_id"))
        out.append(item)
    return out


def brief_view(db, brief: ContentBrief) -> dict[str, Any]:
    """GET 用的视图：``brief.to_dict()`` + ``shot_progress`` + **合并后的** ``shot_list``。

    ⚠️ ``brief.body`` **原样返回**（``_sha256(body) == body_hash`` 这个不变量不能破坏）；
    合并后的镜头清单另放顶层 ``shot_list``，二者并存、语义不同，别混用。
    合并时 ``arrival_state`` 取**现场**的当前值（``live_arrival``），不是正文快照。
    """
    states = list_shot_states(db, brief.id)
    view = brief.to_dict()
    view["shot_progress"] = [s.to_dict() for s in states]
    view["shot_list"] = merge_shot_progress(
        brief.body, states, live_arrival(db, brief.variant_ids or []))
    return view


def audit_body(body: dict[str, Any]) -> list[str]:
    """对**整份正文**跑禁词闸，返回 ``["词@字段", …]``（空 = 通过）。

    ``fact_sources`` 里任一规格含有该词需要的事实字段，就算具备。

    ⚠️ **只扫"还在用的"内容**。``opening_edits[].previous_text`` 是**历史**——
    它当初上线时已经过了这道闸，而"改过之后的历史"不是当下的风险面。
    若把历史也扫进来，一条曾经写错、后来改对的候选会让这份任务书**永远**显示
    "禁词闸未通过"（假红）。所以这里刻意**不**扫 ``opening_edits``。
    """
    facts: dict[str, Any] = {}
    for src in (body or {}).get("fact_sources") or []:
        for field in src.get("fields") or []:
            facts[field] = True
    texts: list[str] = []
    main = body.get("main_claim") or {}
    texts.append(str(main.get("text") or ""))
    for op in body.get("openings") or []:
        texts.append(str(op.get("text") or ""))
    for line in body.get("spoken_lines") or []:
        texts.append(str(line.get("text") or ""))
    for shot in body.get("shot_list") or []:
        texts.append(str(shot.get("purpose") or ""))
        texts.append(str(shot.get("spoken_hint") or ""))
    texts.append(str((body.get("cta") or {}).get("text") or ""))
    hits = audit_claims("\n".join(texts), facts)
    return sorted(f"{w}@{FORBIDDEN_CLAIM_WORDS[w]}" for w in hits)


__all__ = [
    "ARRIVAL_READY",
    "BRIEF_APPROVED",
    "BRIEF_DRAFT",
    "BRIEF_PREP",
    "BRIEF_READY",
    "BRIEF_STATUSES",
    "BRIEF_SUPERSEDED",
    "ContentBriefError",
    "DEFAULT_CTA",
    "DEFAULT_SEGMENTS",
    "DEFAULT_TARGET_DURATION",
    "FORBIDDEN_CLAIM_WORDS",
    "OPENING_COUNT",
    "OPENING_EDITS_KEY",
    "OPENING_MECHANISMS",
    "PRODUCER_DETERMINISTIC",
    "REQUIRED_SPOKEN_FIELDS",
    "ROLE_CTA",
    "ROLE_DETAIL",
    "ROLE_GENERIC",
    "ROLE_HOOK",
    "ROLE_CLAIM",
    "ROLE_KEYWORDS",
    "ROLE_PROOF",
    "ROLE_WEAR",
    "SHOOT_DONE",
    "SHOOT_NEEDS_RESHOOT",
    "SHOOT_NOT_STARTED",
    "SHOOT_STATES",
    "SHOT_PLAYBOOK",
    "SPOKEN_TEMPLATES",
    "approve_brief",
    "audit_body",
    "audit_claims",
    "brief_key",
    "brief_view",
    "build_body",
    "collect_facts",
    "edit_opening",
    "generate_brief",
    "get_brief",
    "list_briefs",
    "list_shot_states",
    "live_arrival",
    "load_template",
    "merge_shot_progress",
    "opening_ids",
    "segment_plan",
    "set_shot_state",
    "shot_seqs",
    "template_requirements",
]
