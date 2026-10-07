"""P6.1：**统一剪辑计划** —— 把选材结果落成契约 §7 的 ``EditPlan``（主 PRD §10；T22/T23）。

契约 §7 原文（EditPlan 是 **FFmpeg 直出与剪映草稿的共同输入**）：

    使用统一EditPlan作为FFmpeg直出与剪映草稿的共同输入，时间、字幕、裁剪、BGM来源一致。

契约 §11 那一行原文：

    | POST /edit-plans | brief_version,seed | **缺必需段返回可审阅缺口，不渲染** |

本模块做三件事，边界很清楚：

1. **映射**：把任务书 ``body.shot_list`` 的每一条 → 一个「段落需求」（``planning`` 的入参）。
   这是**规格映射**，不是重新设计 —— 逐项来源写在 ``sections_from_brief`` 的注释里。
2. **排计划**：调 P6 批次 1 的 ``planning.select_plan``（硬过滤 + 40/25/20/10/5 排序 +
   跨段去重 + 补拍清单），把结果转成契约 §7 的 ``segments``
   （**每项严格引用 ``asset_shot.id`` 与它在原片里的区间**，``timeline_in_ms`` 逐段累加）。
3. **落库**：``create_plan`` 幂等写入 ``edit_plans``（同一 ``brief_version`` + ``input_hash``
   + ``seed`` ⇒ 同一行）。

⚠️ **本模块不渲染**。原文「缺必需段返回可审阅缺口，**不渲染**」；且"渲染"是
``POST /edit-plans/{id}/render`` 与 ``render_versions`` 的事（后续批次）。这里连
``video_outs`` 都不碰 —— ``video_outs.plan_id`` 是留给渲染那一步回填的。

⚠️ **两条不越界**：
- **不新增业务状态**：``edit_plans.status`` 只有 ``NEEDS_INPUT`` / ``NEEDS_REVIEW`` /
  ``SUPERSEDED``；**没有**"已渲染/已发布" —— 那两件事不在本表。
- **不改上游**：本模块**只读** ``content_briefs``，不写它。任务书要改版本走它自己的入口。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Sequence

from ..models import Asset, AssetShot, ContentBrief, EditPlan
from . import plan_freshness, planning

#: 契约 §7 的 ``render`` 缺省（与主 PRD §10「最终默认 1080×1920、30fps、H.264、
#: yuv420p、AAC、faststart」对齐；AAC/faststart 由渲染端保证，这里只声明容器参数）。
DEFAULT_RENDER = {"width": 1080, "height": 1920, "fps": 30,
                  "codec": "h264", "pixel_format": "yuv420p"}

#: 契约 §7 的 ``bgm`` 缺省 —— **不猜**：没选 BGM 就是 ``asset_id=null``。
DEFAULT_BGM = {"asset_id": None, "beat_ids": [], "ducking": True}

#: 角色 → 排序用的标签要求（**只进排序、绝不进硬过滤**）。
#:
#: ⚠️ 这是**首版操作映射**，不是规格原文：主 PRD §10 只说"表达/证据匹配 40%、动作构图 25%"，
#: 没规定"要求侧"从哪来。标签串**沿用**本工程既有的标签词表（``editing._SEGMENT_PREF``
#: 用的同一批 C/D 层标签），不新造词。判据缺省（角色不在表里）⇒ 该维度记 **未知**，
#: **不拿散文硬比标签**造出一个"已知的 0"。
#:
#: ⚠️ **键必须是大写**：``content_brief.build_body`` 写进 ``shot_list[].role`` 的是
#: ``content_brief.ROLE_HOOK`` 等常量（值为 ``"HOOK"`` / ``"CLAIM"`` …，**全大写**）。
#: 首版曾误用小写键 ⇒ ``.get(role, {})`` 恒返回 ``{}`` ⇒ 表达/构图两维**永远未知**，
#: 这正是「未知项不伪造高分」的对偶错：一个**本来该判的维度被判成未知**。
#: 用例 ``test_role_tags_actually_reach_scoring`` 对此设防。
ROLE_MATCH_TAGS: dict[str, dict[str, tuple[str, ...]]] = {
    "HOOK":   {"expression": ("人货同框",), "composition": ("人物主导", "上身上手效果")},
    "CLAIM":  {"expression": ("口播讲解",), "composition": ("产品主导", "人货同框")},
    "PROOF":  {"expression": ("细节特写(针脚logo表盘)", "材质对比"),
               "composition": ("产品主导",)},
    "WEAR":   {"expression": ("上身上手效果",), "composition": ("人货同框", "通勤场景演绎")},
    "DETAIL": {"expression": ("细节特写(针脚logo表盘)",), "composition": ("产品主导",)},
    "CTA":    {"expression": ("价格价值展示", "口播讲解"), "composition": ("口播讲解",)},
}


class EditPlanError(RuntimeError):
    """排计划失败。``code`` 供 API 映射 HTTP 状态码（与 content_brief 同约定）。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# ------------------------------------------------------------------ 映射
def sections_from_brief(brief: ContentBrief) -> list[dict[str, Any]]:
    """把 ``brief.body.shot_list`` 逐条映射成「段落需求」（``planning`` 的入参）。

    逐项来源（**契约/主 PRD 给了的照抄，没给的记缺省并写明**）：

    | 段落需求字段 | 来源 |
    |---|---|
    | ``section_id`` | ``f"seg-{seq}"`` —— 用 ``shot_list`` 的序号，**稳定且唯一** |
    | ``label`` / ``role`` | ``entry["segment"]`` / ``entry["role"]``（模板结构给的） |
    | ``required`` | ``entry["required"]``（B-01 的「必拍/可替换」） |
    | ``required_variant_ids`` | ``entry["variant_id"]``；缺则退 ``brief.variant_ids`` |
    | ``required_duration_ms`` | ``entry["duration_range_ms"][0]``（**下界**：够不够长） |
    | ``requires_speech`` | ``entry["audio"] == "口播"``（主 PRD §9：静音的佩戴/特写可用，静音的必需口播不可用） |
    | ``expression_tags`` / ``composition_tags`` | ``ROLE_MATCH_TAGS[role]``（首版操作映射，见该常量注释） |
    | ``claim_ids`` | ``entry["evidence_for"]``（这一段为哪些主张作证） |
    """
    body = brief.body or {}
    out: list[dict[str, Any]] = []
    for entry in (body.get("shot_list") or []):
        seq = entry.get("seq")
        role = str(entry.get("role") or "")
        dur = entry.get("duration_range_ms") or []
        tags = ROLE_MATCH_TAGS.get(role.upper(), {})   # 键全大写，容错一次 upper()
        vid = entry.get("variant_id")
        out.append({
            "section_id": f"seg-{seq}",
            "label": entry.get("segment"),
            "role": role,
            "required": bool(entry.get("required")),
            "required_variant_ids": [vid] if vid else list(brief.variant_ids or []),
            "required_duration_ms": int(dur[0]) if dur else None,
            "requires_speech": str(entry.get("audio") or "") == "口播",
            "expression_tags": tuple(entry.get("expression_tags") or tags.get("expression", ())),
            "composition_tags": tuple(entry.get("composition_tags") or tags.get("composition", ())),
            "claim_ids": tuple(entry.get("evidence_for") or ()),
        })
    return out


def _audio_mode(spec: dict, cand: planning.Candidate) -> str:
    """契约 §7 的 ``audio_mode``。

    - 该段**必需口播** ⇒ ``original``（不许静音，否则这一段就没声了）；
    - 否则：镜头里**观测到口播** ⇒ ``original``（原声有意义，别丢）；没观测到 ⇒ ``mute``。
    """
    if spec.get("requires_speech"):
        return "original"
    return "original" if cand.has_speech else "mute"


def _match_reasons(cand: planning.Candidate, limit: int = 3) -> list[str]:
    """把五维里**已知且得分靠前**的理由挑出来，供界面解释"为什么选它"。"""
    known = [(planning.WEIGHTS[k], v) for k, v in cand.dimensions.items()
             if v.score is not None]
    known.sort(key=lambda x: (-x[0] * (x[1].score or 0.0), -x[0]))
    out = []
    for _, v in known[:limit]:
        if v.score and v.score > 0:
            out.append(v.reason)
    if not out and known:
        out.append(known[0][1].reason)
    return out


# ------------------------------------------------------------------ 排计划
def build_plan(
    db, *, brief: ContentBrief, shots: Sequence[AssetShot] | None = None,
    seed: int = 0, explore_probability: float = 0.0,
    render: dict | None = None, bgm: dict | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """排一次计划。返回 ``{status, missing_sections, segments, input_hash, selection}``。

    **不落库**（落库在 ``create_plan``）—— 这样"预览/试排"与"真的建一版"可以分开调用。
    """
    sections = sections_from_brief(brief)
    if not sections:
        raise EditPlanError("BRIEF_HAS_NO_SHOT_LIST",
                            "该任务书没有 shot_list，排不出计划",
                            "先确认任务书生成成功（body.shot_list 非空）")
    pool = list(shots) if shots is not None else planning.load_candidate_shots(db)
    sel = planning.select_plan(
        db, sections=sections, shots=pool,
        brief_version=f"{brief.id}-v{brief.version}", seed=seed,
        explore_probability=explore_probability, now=now)

    segments: list[dict[str, Any]] = []
    cursor = 0                    # 契约 §7：时间线按确定后的**真实片段时长**累加
    for spec, seg_sel in zip(sections, sel.segments):
        cand = seg_sel.chosen
        if cand is None:
            continue
        dur = cand.duration_ms
        segments.append({
            "section_id": spec["section_id"], "label": spec.get("label"),
            "role": spec.get("role"),
            "shot_id": cand.shot_id, "asset_id": cand.asset_id,
            "source_in_ms": cand.start_ms, "source_out_ms": cand.end_ms,
            "timeline_in_ms": cursor,
            "variant_ids": list(cand.variant_ids),
            "audio_mode": _audio_mode(spec, cand),
            "claim_ids": list(spec.get("claim_ids") or ()),
            "match_reasons": _match_reasons(cand),
            "required": bool(spec.get("required")),
            # ---- 以下是给界面看的（不在契约 §7 的 segments 字段里，to_document 会滤掉）
            "duration_ms": dur, "coverage": cand.coverage,
            "total": cand.total, "insufficient_evidence": cand.insufficient_evidence,
        })
        cursor += dur

    missing = [dict(m) for m in sel.missing_sections]
    status = "NEEDS_INPUT" if missing else "NEEDS_REVIEW"
    return {
        "status": status,
        "missing_sections": missing,
        "segments": segments,
        "input_hash": sel.input_version,
        "selection": sel,
        "quality_constraints": {
            "required_sections": [s["section_id"] for s in sections if s.get("required")],
            "missing_sections": missing,
            "render": dict(render or DEFAULT_RENDER),
            "bgm": dict(bgm or DEFAULT_BGM),
        },
        "source_refs": {
            "template_version_id": brief.template_version_id,
            "fact_version_ids": list(brief.fact_version_ids or []),
            "objective": brief.objective,
            "brief_body_hash": brief.body_hash,
            # 业务键：跨版本稳定（每版任务书是独立一行）。冻在这里，
            # 好让后续批次（T35 ``STALE_INPUT``）能按它找到"同一份任务书的其他版本"。
            "brief_key": brief.brief_key,
            # T35：把**当时照着排的上游输入**整份冻住（模板版本/事实版本/素材文件
            # 内容 hash/任务书版本/镜头指纹）。⚠️ 素材文件冻的是 **sha256**，判定时
            # 要**重新读盘算**再比 —— 只比库里那一列会漏掉"同名文件被覆盖"
            # （T26 已经栽过一次）。
            "frozen": plan_freshness.freeze_inputs(
                db, segments=segments,
                template_version_id=brief.template_version_id,
                fact_version_ids=brief.fact_version_ids,
                brief_key=brief.brief_key, brief_version=brief.version,
                input_hash=sel.input_version),
        },
    }


def create_plan(
    db, *, brief: ContentBrief, seed: int = 0, explore_probability: float = 0.0,
    render: dict | None = None, bgm: dict | None = None, created_by: str | None = None,
    now: datetime | None = None,
) -> tuple[EditPlan, bool]:
    """幂等建一版计划。返回 ``(plan, created)``。

    幂等键 = ``(brief_id, brief_version, input_hash, seed)``：
    输入没变、seed 没变 ⇒ **命中同一行**（``created=False``），不产生新版本。
    任一条变了 ⇒ 新版本 ``version+1``，并把**同一任务书行**尚未终态的旧版置
    ``SUPERSEDED``。

    ⚠️ **跨任务书版本的范围边界**（不在本批）：本工程里任务书每一版是**独立一行**
    （``brief_key`` 跨版本稳定）。"任务书出了新版 ⇒ 旧版上排的计划待复核"
    （契约 §3 那句「版本改变使未渲染计划待复核」）需要按 ``brief_key`` 反查兄弟版本，
    属于 **T35（``STALE_INPUT``）** 的判据面；本批只把 ``brief_key`` 冻进
    ``source_refs``，**不替它下结论**。
    """
    built = build_plan(db, brief=brief, seed=seed,
                       explore_probability=explore_probability,
                       render=render, bgm=bgm, now=now)

    existing = (db.query(EditPlan)
                .filter(EditPlan.brief_id == brief.id,
                        EditPlan.brief_version == brief.version,
                        EditPlan.input_hash == built["input_hash"],
                        EditPlan.seed == seed)
                .one_or_none())
    if existing is not None:
        return existing, False

    from sqlalchemy import func

    highest = (db.query(func.max(EditPlan.version))
               .filter(EditPlan.brief_id == brief.id).scalar() or 0)
    # 旧版置 SUPERSEDED。⚠️ 用 bulk update 且**只写 status**（不碰 JSON 列）——
    # SQLAlchemy 的 JSON 列不追踪原地嵌套改动，混进来会静默丢写（见 P5 批 9 教训）。
    (db.query(EditPlan)
     .filter(EditPlan.brief_id == brief.id,
             EditPlan.status.in_(("NEEDS_INPUT", "NEEDS_REVIEW")))
     .update({"status": "SUPERSEDED"}, synchronize_session=False))

    plan = EditPlan(
        id=uuid.uuid4().hex[:12], brief_id=brief.id, brief_version=brief.version,
        version=highest + 1, input_hash=built["input_hash"], seed=seed,
        segments=built["segments"], quality_constraints=built["quality_constraints"],
        status=built["status"], source_refs=built["source_refs"],
        created_by=created_by)
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan, True


# ------------------------------------------------------------------ 读取
def get_plan(db, plan_id: str) -> EditPlan | None:
    return db.get(EditPlan, plan_id)


def list_plans(db, *, brief_id: str | None = None,
               status: str | None = None, limit: int = 50) -> list[EditPlan]:
    q = db.query(EditPlan)
    if brief_id:
        q = q.filter(EditPlan.brief_id == brief_id)
    if status:
        q = q.filter(EditPlan.status == status)
    return (q.order_by(EditPlan.created_at.desc(), EditPlan.version.desc())
            .limit(limit).all())


def plan_document(db, plan: EditPlan) -> dict[str, Any]:
    """契约 §7 的文档 + 一份**只读**的候选明细（供店主预览/替换候选）。

    明细来自**重排**（同一 seed、同一 ``input_hash`` ⇒ 与落库那次逐字一致）——
    这样"当时有哪些候选、各自什么分"不会因为库里只存了选中项而丢失。
    """
    doc = plan.to_document()
    doc["candidates"] = _candidates_snapshot(db, plan)
    return doc


def _candidates_snapshot(db, plan: EditPlan) -> list[dict[str, Any]]:
    brief = db.get(ContentBrief, plan.brief_id)
    if brief is None or brief.version != plan.brief_version:
        # 任务书已换版 ⇒ 不重排（重排会得到**另一版**的候选，冒充这一版的证据）。
        return []
    built = build_plan(db, brief=brief, seed=plan.seed)
    out = []
    for seg in built["selection"].segments:
        out.append({
            "section_id": seg.section_id,
            "chosen": seg.chosen.shot_id if seg.chosen else None,
            "candidates": [c.as_dict() for c in seg.candidates],
            "rejected": [r.as_dict() for r in seg.rejected],
            "missing": seg.missing,
        })
    return out


__all__ = [
    "DEFAULT_BGM",
    "DEFAULT_RENDER",
    "EditPlanError",
    "ROLE_MATCH_TAGS",
    "build_plan",
    "create_plan",
    "get_plan",
    "list_plans",
    "plan_document",
    "sections_from_brief",
]
