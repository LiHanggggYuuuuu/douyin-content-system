"""P5 批次 4：内容任务书与拍摄清单（契约 §3 ``content_briefs`` / §11 ``POST /briefs``；
主 PRD §8 B-01/B-02；实施手册 P5.1；验收 T20）。

T20 的预期逐条对应本文件的哪一组：

| T20 原文 | 本文件 |
|---|---|
| 每条包含**目的、构图、动作、口播/声音、时长、光线/收音、必要证据** | ``test_every_shot_has_the_eight_fields_t20_asks_for`` |
| 且**知道哪些镜头不可缺** | ``test_shots_split_required_and_replaceable`` |
| 生成**三个开头候选** | ``test_three_openings_share_one_claim`` |
| 可**独立修改** | ``test_openings_are_independently_addressable`` |
| 若店主需要猜"该拍什么才能证明卖点"，该条不通过 | ``test_every_shot_declares_its_purpose_and_must_show`` |

P5.1 四条：
1. 三个开头候选 + 目标人群/情境 + **一个**主要卖点 + 证据展示 + 自然行动引导
   → ``test_brief_carries_audience_claim_evidence_and_cta`` /
   ``test_only_one_main_claim``
2. 口播每个商品事实关联证据；**缺证据要求补录，不生成材质/不过敏等断言**
   → ``test_spoken_lines_reference_fact_fields`` /
   ``test_missing_evidence_becomes_a_gap_not_an_assertion`` /
   ``test_generated_body_contains_no_unsupported_claims``
3. 每镜头写清拍摄目的/构图/动作/口播/时长范围/收音/光线/必须展示部位
   → 同 T20 第 1 条
4. 拆分必拍与可替换镜头 → ``test_shots_split_required_and_replaceable``；
   「店主可勾选到货/已拍/待补拍」由**批次 5** 补上写端点，见
   ``tests/test_brief_shot_states.py``（本文件只覆盖初值 ``shoot_state``）。

T18（未到货）交叉项：
| 原文 | 本文件 |
|---|---|
| 商品未到货可生成**准备版** | ``test_not_arrived_yields_prep_status`` |
| 实物体验相关句子**明确待确认** | ``test_not_arrived_marks_spoken_lines_pending`` |
| 证据补齐后**仅对应字段解锁** | ``test_new_fact_version_unlocks_without_mutating_old_rows`` |

三层：纯函数（禁词闸/归一化）、服务层（``content_brief``）、HTTP 层。
**全部不打桩**：生成是确定性的纯本地计算，没有外部调用可打。
"""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.models import ContentBrief, TemplateFamily, TemplateVersion

from app.services import content_brief as cb
from app.services import product_catalog as catalog

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

_P5_TABLES = ("content_brief_shot_states",  # 子表在前（外键指向 content_briefs）
              "content_briefs", "product_fact_versions", "product_variants",
              "content_products",
              # 模板表也要清：`_make_template` 里 family 有
              # (category, mechanism, presentation) 唯一约束，
              # 不清的话第二个造模板的用例会撞唯一键（与本批逻辑无关的红）。
              "template_versions", "template_families")

#: T20 逐字列出的八项。用例直接拿它当判据 —— 写死的是**规格原文**，
#: 不是"我实现出来的字段"（后者写在 SHOT_PLAYBOOK 里，改了这里会红）。
T20_SHOT_FIELDS = ("purpose", "composition", "action", "audio",
                   "duration_range_ms", "lighting", "audio_capture", "must_show")

_FULL_FACTS = {
    "material": {"value": "925银", "source": "OWNER_CONFIRMED"},
    "length": {"value": "45cm", "source": "OWNER_MEASURED"},
    "color": {"value": "银色", "source": "OWNER_CONFIRMED"},
}


# ------------------------------------------------------------------ 夹具
@pytest.fixture(autouse=True)
def clean_brief_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P5_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _seed(db, *, name: str = "示例项链", key: str = "45cm",
          facts: dict | None = None, unknowns: tuple[str, ...] = (),
          arrival: str = "ARRIVED", approve_facts: bool = True):
    """造一个商品 + 规格 + 事实版本（+ 到货状态）。"""
    product, _ = catalog.create_product(db, name=name)
    variant = catalog.create_variant(db, product=product, variant_key=key)
    if facts or unknowns:
        catalog.create_fact_version(
            db, variant=variant, facts=facts or {}, unknowns=list(unknowns),
            approve=approve_facts, approved_by="店主" if approve_facts else None)
    if arrival:
        catalog.confirm_arrival(db, variant, arrival_state=arrival,
                                confirmed_by="店主")
    db.commit()
    return product, variant


def _make_template(db, *, segments=None, target=21.5) -> TemplateVersion:
    family = TemplateFamily(id=str(uuid.uuid4()), name="口播+细节双钩子",
                            category="男士配饰", mechanism="细节讲解",
                            presentation="口播")
    db.add(family)
    row = TemplateVersion(
        id=str(uuid.uuid4()), family_id=family.id, version=1,
        sample_hash=uuid.uuid4().hex, status="OBSERVATION",
        body={"structure": segments if segments is not None else [
            {"start": "0-3s", "segment": "钩子", "content": "用一个反差把人留下来"},
            {"start": "3-10s", "segment": "卖点说明", "content": "讲清材质与长度"},
            {"start": "10-18s", "segment": "佩戴展示", "content": "实拍上身比例"},
            {"start": "18-21s", "segment": "行动引导", "content": "引导评论"},
        ], "target_duration": target},
    )
    db.add(row)
    db.commit()
    return row


def _brief(db, variant, **kw):
    out = cb.generate_brief(db, variants=kw.pop("variants", [variant.id]), **kw)
    db.commit()
    return out["brief"], out


# ------------------------------------------------------- A. T20 结构完整性
def test_every_shot_has_the_eight_fields_t20_asks_for(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant, objective="日常通勤")
    shots = brief.body["shot_list"]
    assert shots, "任务书里至少要有一镜"
    for shot in shots:
        for field in T20_SHOT_FIELDS:
            assert shot.get(field), f"第 {shot['seq']} 镜缺 {field}（T20 逐字要求）"


def test_every_shot_declares_its_purpose_and_must_show(db_session):
    """T20 的判据句：「若店主需要猜'该拍什么才能证明卖点'，该条不通过」。

    所以每镜必须**自己说清**为什么拍它（purpose）与拍什么才算数（must_show），
    而不是只留一句"补拍一个特写"。
    """
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant, objective="日常通勤")
    for shot in brief.body["shot_list"]:
        assert len(str(shot["purpose"])) >= 8
        assert shot["must_show"], "must_show 为空 = 店主不知道要拍什么才算数"


def test_shots_split_required_and_replaceable(db_session):
    """P5.1 第 4 条 / T20「知道哪些镜头不可缺」。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    required = [s for s in brief.body["shot_list"] if s["required"]]
    optional = [s for s in brief.body["shot_list"] if not s["required"]]
    assert required, "至少要有一镜是必拍的"
    assert optional, "可替换镜头也要被标出来（不是所有镜头都不可缺）"


def test_replaceable_shots_carry_alternatives(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    for shot in brief.body["shot_list"]:
        assert shot["alternatives"], f"第 {shot['seq']} 镜没给替代方案"


def test_three_openings_share_one_claim(db_session):
    """B-01：「生成默认最多 3 个开头，正文保持同一主张…不得为了变体而虚构不同商品优点」。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    openings = brief.body["openings"]
    assert len(openings) == cb.OPENING_COUNT == 3
    # 三者引用的主张文本**逐字相同**，且都指向同一个 main_claim
    assert {o["claim_ref"] for o in openings} == {"main_claim"}
    assert len({o["claim_text"] for o in openings}) == 1
    assert openings[0]["claim_text"] == brief.body["main_claim"]["text"]
    # 只是**说法**不同（机制各异），不是主张不同
    assert len({o["mechanism"] for o in openings}) == 3


def test_openings_are_independently_addressable(db_session):
    """T20「可独立修改」⇒ 每个开头要有自己的 id（否则前端改的是同一个东西）。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    ids = [o["id"] for o in brief.body["openings"]]
    assert len(set(ids)) == len(ids) == 3
    assert all(i for i in ids)


def test_only_one_main_claim(db_session):
    """P5.1 第 1 条写的是「**一个**主要卖点」。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    body = brief.body
    assert isinstance(body["main_claim"], dict)
    assert body["main_claim"]["id"] == "main_claim"
    # 断言"只有一个"：正文里不存在第二个 claim 容器
    assert "claims" not in body and "secondary_claims" not in body


# ------------------------------------------------------------- B. P5.1 四条
def test_brief_carries_audience_claim_evidence_and_cta(db_session):
    """P5.1 第 1 条：三个开头候选 + 目标人群/情境 + 一个主要卖点 + 证据展示 + 自然行动引导。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant, objective="日常通勤")
    body = brief.body
    assert body["audience"]["who"] and body["audience"]["situation"]
    assert body["main_claim"]["text"]
    assert body["main_claim"]["fact_refs"], "主卖点必须挂到事实上"
    assert body["cta"]["text"], "P5.1 要求自然行动引导"
    asserted = [s for s in body["shot_list"] if s["evidence_for"]]
    assert asserted, "要有一个镜头是在为卖点提供证据"


def test_spoken_lines_reference_fact_fields(db_session):
    """P5.1 第 2 条：「将口播每个商品事实关联证据」。

    口播句分三类（``kind``）：``FACT``（事实字段模板化生成）、
    ``OPENING``（开头候选，句里报了主张的事实值）、``CTA``（行动引导，
    **本就不含商品事实**）。前两类必须挂 ``fact_refs``，CTA 型允许为空 ——
    这是规格本身的区别，不是给实现开的口子。
    """
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    lines = brief.body["spoken_lines"]
    assert lines, "至少有口播"
    assert {line["kind"] for line in lines} <= {"FACT", "OPENING", "CTA"}
    for line in lines:
        if line["kind"] == "CTA":
            assert line["fact_refs"] == [], "行动引导句不该凭空挂事实"
            continue
        assert line["fact_refs"], f"这句口播没挂事实：{line['text']}"
        assert set(line["fact_refs"]) <= set(_FULL_FACTS)


def test_missing_evidence_becomes_a_gap_not_an_assertion(db_session):
    """P5.1 第 2 条：「缺证据**要求补录**，不生成材质/不过敏等断言」。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    brief, _ = _brief(db_session, variant)
    gaps = {g["field"] for g in brief.fact_gaps}
    assert "material" in gaps, "事实里没有材质就必须报缺，而不是闭嘴"
    gap = next(g for g in brief.fact_gaps if g["field"] == "material")
    assert gap["need"], "报缺必须告诉店主补什么"
    assert gap["variant_id"] == variant.id
    # 反向：真的没有生成任何材质断言
    spoken = " ".join(l["text"] for l in brief.body["spoken_lines"])
    assert "材质" not in spoken
    assert brief.body["review"]["facts_passed"] is False


def test_fact_gaps_are_deduplicated(db_session):
    """同一个规格的同一个字段只报一条（第一版实测报了三条：钩子/卖点/证据各一次）。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    brief, _ = _brief(db_session, variant)
    keys = [(g["variant_id"], g["field"]) for g in brief.fact_gaps]
    assert len(keys) == len(set(keys))
    gap = next(g for g in brief.fact_gaps if g["field"] == "material")
    assert gap["roles"], "要说清是哪些段需要它"


def test_multi_product_brief_lists_primary_and_support_explicitly(db_session):
    """B-02：「成套搭配可含多个商品，但任务书**显式列出主商品和辅助商品**」。"""
    _, main = _seed(db_session, name="主项链", key="45cm", facts=_FULL_FACTS)
    _, extra = _seed(db_session, name="配套耳饰", key="银色", facts=_FULL_FACTS)
    brief, _ = _brief(db_session, main, variants=[
        {"variant_id": main.id, "role": "primary"},
        {"variant_id": extra.id, "role": "support"},
    ])
    roles = {p["variant_id"]: p["role"] for p in brief.body["products"]}
    assert roles == {main.id: "primary", extra.id: "support"}
    # 主卖点只来自主商品
    assert brief.body["main_claim"]["variant_id"] == main.id


def test_multiple_primary_variants_rejected(db_session):
    _, a = _seed(db_session, name="A", key="1", facts=_FULL_FACTS)
    _, b = _seed(db_session, name="B", key="2", facts=_FULL_FACTS)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.generate_brief(db_session, variants=[
            {"variant_id": a.id, "role": "primary"},
            {"variant_id": b.id, "role": "primary"}])
    assert exc.value.code == "MULTIPLE_PRIMARY"


def test_unknown_variant_role_rejected(db_session):
    _, a = _seed(db_session, facts=_FULL_FACTS)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.generate_brief(db_session, variants=[
            {"variant_id": a.id, "role": "主角"}])
    assert exc.value.code == "UNKNOWN_VARIANT_ROLE"


def test_first_variant_defaults_to_primary(db_session):
    _, a = _seed(db_session, name="A", key="1", facts=_FULL_FACTS)
    _, b = _seed(db_session, name="B", key="2", facts=_FULL_FACTS)
    brief, _ = _brief(db_session, a, variants=[a.id, b.id])
    roles = {p["variant_id"]: p["role"] for p in brief.body["products"]}
    assert roles[a.id] == "primary" and roles[b.id] == "support"


# ------------------------------------------------------------- C. 禁词闸
def test_claim_audit_flags_forbidden_words_without_facts():
    """纯函数：事实里没有 material ⇒ "不过敏/纯银"一律违规。"""
    hits = cb.audit_claims("这条项链纯银不过敏", {})
    assert set(hits) == {"不过敏", "纯银"}
    # 只喂**一个**禁词时，只报那一个（别顺手报出别的）
    assert cb.audit_claims("这条不过敏", {}) == ["不过敏"]
    # 完全不涉及禁词的句子，空 facts 也通过
    assert cb.audit_claims("长度是 45cm", {}) == []


def test_claim_audit_passes_when_fact_present():
    """反向对照：一旦 material 真的在事实里，同样的话**不再**违规。"""
    assert cb.audit_claims("这条项链纯银", {"material": {"value": "925银"}}) == []


def test_generated_body_contains_no_unsupported_claims(db_session):
    """端到端：真实生成的正文过禁词闸（空列表 = 通过）。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    brief, _ = _brief(db_session, variant)
    assert cb.audit_body(brief.body) == []


def test_body_may_speak_material_once_the_fact_exists(db_session):
    """从"没有"到"有"：补录材质后，正文才开始说材质。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    before, _ = _brief(db_session, variant)
    assert "材质" not in " ".join(l["text"] for l in before.body["spoken_lines"])

    catalog.create_fact_version(db_session, variant=variant,
                                facts=_FULL_FACTS, approve=True,
                                approved_by="店主")
    db_session.commit()
    after, _ = _brief(db_session, variant)
    assert "材质" in " ".join(l["text"] for l in after.body["spoken_lines"])


# ------------------------------------------------- D. 未到货（T18 交叉项）
def test_not_arrived_yields_prep_status(db_session):
    """T18「商品未到货可生成准备版」。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS, arrival="NOT_ARRIVED")
    brief, _ = _brief(db_session, variant)
    assert brief.status == cb.BRIEF_PREP
    assert brief.body["review"]["shootable"] is False


def test_not_arrived_marks_spoken_lines_pending(db_session):
    """T18「实物体验相关句子**明确待确认**」——注意不是"不生成"。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS, arrival="NOT_ARRIVED")
    brief, _ = _brief(db_session, variant)
    assert brief.body["spoken_lines"]
    assert all(l["pending_confirmation"] for l in brief.body["spoken_lines"])
    assert all(s["pending_confirmation"] for s in brief.body["shot_list"])


def test_arrival_confirmation_flips_to_ready(db_session):
    """反向对照：同一个商品，到货后状态必须从 PREP 变成 READY。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS, arrival="NOT_ARRIVED")
    prep, _ = _brief(db_session, variant)
    assert prep.status == cb.BRIEF_PREP

    catalog.confirm_arrival(db_session, variant, arrival_state="ARRIVED",
                            confirmed_by="店主")
    db_session.commit()
    ready, _ = _brief(db_session, variant)
    assert ready.status == cb.BRIEF_READY
    assert not any(l["pending_confirmation"] for l in ready.body["spoken_lines"])


def test_unknown_facts_are_recorded_on_the_brief(db_session):
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]},
                       unknowns=("material",))
    brief, _ = _brief(db_session, variant)
    assert "material" in brief.unknown_facts
    gap = next(g for g in brief.fact_gaps if g["field"] == "material")
    assert "待确认" in gap["reason"]


def test_new_fact_version_unlocks_without_mutating_old_rows(db_session):
    """T18「证据补齐后**仅对应字段解锁**」—— 旧事实版本行不被改写。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    brief1, _ = _brief(db_session, variant)
    catalog.create_fact_version(db_session, variant=variant, facts=_FULL_FACTS,
                                approve=True, approved_by="店主")
    db_session.commit()
    brief2, _ = _brief(db_session, variant)

    assert {g["field"] for g in brief1.fact_gaps} == {"material"}
    assert brief2.fact_gaps == []
    # 旧行仍指向**旧的**事实版本（没有被"顺手更新到最新"）
    from app.models import ProductFactVersion
    old_id = brief1.fact_version_ids[0]
    assert old_id != brief2.fact_version_ids[0]
    assert db_session.get(ProductFactVersion, old_id) is not None


# --------------------------------------------------------- E. 版本与幂等
def test_same_input_reuses_same_version(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    first, out1 = _brief(db_session, variant, objective="通勤")
    second, out2 = _brief(db_session, variant, objective="通勤")
    assert out1["reused"] is False
    assert out2["reused"] is True
    assert second.id == first.id and second.version == 1


def test_body_hash_is_stable_across_runs(db_session):
    """确定性：``body_hash`` 是 body 的指纹，且同输入再生成时 body 逐字相同
    （否则"可复算"是假的）。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    first, _ = _brief(db_session, variant, objective="通勤")
    assert first.body_hash == cb._sha256(first.body)

    again, out = _brief(db_session, variant, objective="通勤")
    assert out["reused"] is True
    assert again.body == first.body


def test_changed_input_creates_new_version_and_supersedes_old(db_session):
    """契约「版本改变使未渲染计划待复核」。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    old, _ = _brief(db_session, variant, objective="通勤")
    catalog.create_fact_version(db_session, variant=variant, facts=_FULL_FACTS,
                                approve=True, approved_by="店主")
    db_session.commit()
    new, out = _brief(db_session, variant, objective="通勤")

    assert out["reused"] is False
    assert new.version == old.version + 1
    db_session.refresh(old)
    assert old.status == cb.BRIEF_SUPERSEDED
    assert new.status != cb.BRIEF_SUPERSEDED


def test_supersede_keeps_old_approval_history(db_session):
    """旧行被取代时**只改状态**，"曾被批准过"这段历史不许被抹掉。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    old, _ = _brief(db_session, variant, objective="通勤")
    cb.approve_brief(db_session, brief=old, approved_by="店主")
    db_session.commit()

    catalog.create_fact_version(db_session, variant=variant,
                                facts={**_FULL_FACTS, "weight": {"value": "3g",
                                                                 "source": "OWNER_MEASURED"}},
                                approve=True, approved_by="店主")
    db_session.commit()
    new, _ = _brief(db_session, variant, objective="通勤")
    assert new.version == 2
    db_session.refresh(old)
    assert old.status == cb.BRIEF_SUPERSEDED
    assert old.approved_by == "店主" and old.approved_at is not None


def test_brief_key_ignores_fact_version(db_session):
    """业务键不含事实版本 ⇒ 补录事实得到的是**同一业务键的新版本**。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    a, _ = _brief(db_session, variant, objective="通勤")
    catalog.create_fact_version(db_session, variant=variant, facts=_FULL_FACTS,
                                approve=True, approved_by="店主")
    db_session.commit()
    b, _ = _brief(db_session, variant, objective="通勤")
    assert a.brief_key == b.brief_key
    assert a.id != b.id


def test_objective_change_makes_a_different_brief_key(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    a, _ = _brief(db_session, variant, objective="通勤")
    b, _ = _brief(db_session, variant, objective="送礼")
    assert a.brief_key != b.brief_key
    assert a.version == 1 and b.version == 1


# ------------------------------------------------------------ F. 批准
def test_approve_rejects_unconfirmed_facts(db_session):
    """契约 §11：「**未确认事实拒绝**」。"""
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.approve_brief(db_session, brief=brief, approved_by="店主")
    assert exc.value.code == "BRIEF_UNCONFIRMED_FACTS"
    assert "material" in exc.value.message


def test_approve_requires_approver(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.approve_brief(db_session, brief=brief, approved_by="   ")
    assert exc.value.code == "APPROVER_REQUIRED"


def test_approve_happy_path(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    cb.approve_brief(db_session, brief=brief, approved_by="店主")
    db_session.commit()
    assert brief.status == cb.BRIEF_APPROVED
    assert brief.approved_by == "店主" and brief.approved_at is not None
    # 批准**只改行上的状态**，不改写 body（正文是那次生成的证据，事后不许被改）
    assert brief.body["review"]["approved"] is False


def test_approve_version_conflict(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.approve_brief(db_session, brief=brief, approved_by="店主",
                         expected_version=brief.version + 1)
    assert exc.value.code == "BRIEF_VERSION_CONFLICT"


def test_approve_rejects_superseded(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    old, _ = _brief(db_session, variant, objective="通勤")
    catalog.create_fact_version(db_session, variant=variant,
                                facts={**_FULL_FACTS, "weight": {"value": "3g",
                                                                 "source": "OWNER_MEASURED"}},
                                approve=True, approved_by="店主")
    db_session.commit()
    _brief(db_session, variant, objective="通勤")
    db_session.refresh(old)
    assert old.status == cb.BRIEF_SUPERSEDED
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.approve_brief(db_session, brief=old, approved_by="店主")
    assert exc.value.code == "BRIEF_SUPERSEDED"


# ------------------------------------------------------------ G. 模板
def test_template_structure_drives_segments(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    template = _make_template(db_session, segments=[
        {"start": "0-3s", "segment": "钩子", "content": "反差开场"},
        {"start": "3-20s", "segment": "细节特写", "content": "表面纹理证据"},
    ], target=20.0)
    brief, _ = _brief(db_session, variant, template_version_id=template.id)
    body = brief.body
    assert body["segments_source"] == f"template:{template.id}"
    assert [s["segment"] for s in body["shot_list"]] == ["钩子", "细节特写"]
    assert body["shot_list"][1]["role"] == cb.ROLE_DETAIL
    assert body["target_duration_s"] == 20.0
    # 时长范围按目标时长分配，且下界 < 上界
    for shot in body["shot_list"]:
        lo, hi = shot["duration_range_ms"]
        assert 0 < lo < hi


def test_template_missing_falls_back_to_default(db_session):
    """没给模板要**如实说**这份任务书不是照任何模板生成的。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    assert brief.body["segments_source"] == "default"
    assert len(brief.body["shot_list"]) == len(cb.DEFAULT_SEGMENTS)


def test_unknown_template_id_raises(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.generate_brief(db_session, variants=[variant.id],
                          template_version_id="not-a-template")
    assert exc.value.code == "TEMPLATE_VERSION_NOT_FOUND"


def test_template_segment_roles_are_classified(db_session):
    """措辞型判据：段名归类。归不进去就走 GENERIC（**不猜**）。"""
    assert cb._role_of("钩子", "") == cb.ROLE_HOOK
    assert cb._role_of("佩戴展示", "") == cb.ROLE_WEAR
    assert cb._role_of("xyz", "完全没有线索") == cb.ROLE_GENERIC


def test_generic_role_keeps_template_wording(db_session):
    """归不进去的段落，purpose 直接沿用模板原文（`segment_content` 也在）。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    template = _make_template(db_session, segments=[
        {"start": "0-3s", "segment": "xyz", "content": "模板自己的一句话"}])
    brief, _ = _brief(db_session, variant, template_version_id=template.id)
    shot = brief.body["shot_list"][0]
    assert shot["role"] == cb.ROLE_GENERIC
    assert shot["segment_content"] == "模板自己的一句话"


def test_template_requirements_are_passed_through_verbatim(db_session):
    """真实模板 body 里**没有段落骨架**，只有特征门槛（实测 `p4-template-v3`）。

    所以任务书要做两件事，这一条钉第二件：
    1. 段落骨架如实标 `segments_source="default"`（另一条用例已钉）；
    2. 模板的 `required` / `observable_only` **原样透传**，让店主看到
       "这个模板要求片子里必须有什么" —— 但**不替业主猜**"这条特征对应哪个镜头"。
    """
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    template = _make_template(db_session, segments=[])
    template.body = {
        "required": [{"feature": "开场即给出钩子", "coverage": 1.0,
                      "required": True, "support_rate": 1.0}],
        "observable_only": [{"level": "WEAK", "feature": "有超近距细节",
                             "coverage": 0.5, "required": False,
                             "support_rate": 1.0}],
    }
    db_session.add(template)
    db_session.commit()

    brief, _ = _brief(db_session, variant, template_version_id=template.id)
    got = brief.body["template_requirements"]
    assert [x["feature"] for x in got] == ["开场即给出钩子", "有超近距细节"]
    assert [x["bucket"] for x in got] == ["REQUIRED", "OPTIONAL"]
    # 原样：support_rate / coverage 一个都不许被"顺手加工"
    assert got[0]["support_rate"] == 1.0 and got[1]["coverage"] == 0.5
    # 观察项自带的强/弱档位（level=WEAK）也要原样保留，**不许**被分组标记覆盖
    assert got[1]["level"] == "WEAK"
    # 没有 structure ⇒ 段落骨架是默认的（如实暴露，不假装"照模板生成"）
    assert brief.body["segments_source"] == "default"


def test_template_without_structure_falls_back_and_says_so(db_session):
    """反向对照：模板**有** structure 时就不该退化成 default。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    with_structure = _make_template(db_session)
    brief, _ = _brief(db_session, variant, template_version_id=with_structure.id)
    assert brief.body["segments_source"] == f"template:{with_structure.id}"


# ------------------------------------------------------------ H. HTTP
def test_post_briefs_endpoint(client, db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    resp = client.post("/api/v1/briefs", json={
        "variants": [variant.id], "objective": "日常通勤"})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["reused"] is False
    assert data["claim_audit"] == []
    assert data["brief"]["body"]["shot_list"]


def test_post_briefs_is_idempotent_over_http(client, db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    payload = {"variants": [variant.id], "objective": "通勤"}
    first = client.post("/api/v1/briefs", json=payload).json()["data"]
    second = client.post("/api/v1/briefs", json=payload).json()["data"]
    assert second["reused"] is True
    assert second["brief"]["id"] == first["brief"]["id"]


def test_get_and_list_briefs(client, db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    created = client.post("/api/v1/briefs",
                          json={"variants": [variant.id]}).json()["data"]
    brief_id = created["brief"]["id"]

    got = client.get(f"/api/v1/briefs/{brief_id}")
    assert got.status_code == 200
    assert got.json()["data"]["brief"]["id"] == brief_id

    listed = client.get("/api/v1/briefs").json()["data"]
    assert listed["count"] >= 1
    assert brief_id in [i["id"] for i in listed["items"]]

    assert client.get("/api/v1/briefs/not-here").status_code == 404


def test_approve_over_http(client, db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief_id = client.post("/api/v1/briefs",
                           json={"variants": [variant.id]}).json()["data"]["brief"]["id"]

    bad = client.post(f"/api/v1/briefs/{brief_id}/approve", json={})
    assert bad.status_code == 422, "缺少 approved_by 应该被 pydantic 挡下"

    conflict = client.post(f"/api/v1/briefs/{brief_id}/approve",
                           json={"approved_by": "店主", "expected_version": 99})
    assert conflict.status_code == 409

    ok = client.post(f"/api/v1/briefs/{brief_id}/approve",
                     json={"approved_by": "店主", "expected_version": 1})
    assert ok.status_code == 200
    assert ok.json()["data"]["status"] == "APPROVED"


def test_approve_over_http_rejects_unconfirmed(client, db_session):
    _, variant = _seed(db_session, facts={"length": _FULL_FACTS["length"]})
    brief_id = client.post("/api/v1/briefs",
                           json={"variants": [variant.id]}).json()["data"]["brief"]["id"]
    resp = client.post(f"/api/v1/briefs/{brief_id}/approve",
                       json={"approved_by": "店主"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "BRIEF_UNCONFIRMED_FACTS"


def test_unknown_variant_returns_404(client, db_session):
    resp = client.post("/api/v1/briefs", json={"variants": ["no-such-variant"]})
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "VARIANT_NOT_FOUND"


def test_empty_variants_rejected_by_schema(client, db_session):
    assert client.post("/api/v1/briefs", json={"variants": []}).status_code == 422


# ------------------------------------------------------------ I. DB 约束
def test_db_rejects_nonpositive_version(db_session):
    db_session.add(ContentBrief(id="b1", brief_key="k1", body_hash="h1", version=0))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_db_rejects_duplicate_key_and_version(db_session):
    db_session.add(ContentBrief(id="b1", brief_key="k1", body_hash="h1"))
    db_session.flush()
    db_session.add(ContentBrief(id="b2", brief_key="k1", body_hash="h2"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_brief_row_round_trips_through_to_dict(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant, objective="通勤")
    data = brief.to_dict()
    for key in ("id", "product_ids", "variant_ids", "fact_version_ids",
                "template_version_id", "objective", "status", "version",
                "brief_key", "body", "body_hash", "unknown_facts", "fact_gaps",
                "producer", "approved_at", "approved_by"):
        assert key in data, f"契约 §3 的列 {key} 不该在序列化里丢失"
    assert data["producer"] == cb.PRODUCER_DETERMINISTIC


# ------------------------------------------- J. 开头候选编辑（T20「可独立修改」）
# 决策与论证见 `docs/implementation-reports/design-changes/DC-02-opening-edit.md`；
# 契约侧新增行见《02-数据与接口契约》v1.1 §11。
#
# ⚠️ 这一组用例盯的是**一条不变量**：`_sha256(body) == body_hash`，
#    且**旧版本正文永不原地改动**。DC-02 方案 C（原地改 body）正是被它否掉的。
#    下面 `..._vacuity_control` 那条是**故障注入**：它先证明"原地改正文"真能被发现，
#    再证明真实现没这么干 —— 否则"旧版仍可解析"就只是一句没有牙的话。


def test_edit_opening_creates_new_version_and_keeps_old_parseable(db_session):
    """T20：三个候选**可独立修改** ⇒ 改一个产出 v+1，旧版本**仍可解析**。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    old_id, old_hash = brief.id, brief.body_hash
    old_text = brief.body["openings"][1]["text"]

    out = cb.edit_opening(db_session, brief=brief, key="open-2",
                          text="先说结论：这条链子值得细看，证据在后面。",
                          updated_by="店主")
    db_session.commit()
    assert out["reused"] is False
    assert out["previous_version"] == 1
    assert out["brief"].version == 2
    # 同业务键：改开头**不换键**（与"改事实"同型 ⇒ +1）
    assert out["brief"].brief_key == brief.brief_key

    # 旧行：置 SUPERSEDED，但正文/指纹/仍可解析
    old = cb.get_brief(db_session, old_id)
    assert old.status == cb.BRIEF_SUPERSEDED
    assert old.body_hash == old_hash, "旧版指纹不得被改动"
    assert old.body["openings"][1]["text"] == old_text, "旧版正文不得被原地改"
    assert cb.brief_key is not None and old.to_dict()["body"]["openings"], \
        "旧版仍必须能解析出正文（前端仍要能打开）"


def test_edit_opening_only_touches_the_target(db_session):
    """"独立修改"的另一半：改 open-2 **不该**动到 open-1 / open-3，也不该动主张。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    before = {o["id"]: o["text"] for o in brief.body["openings"]}
    claim_before = brief.body["main_claim"]["text"]

    out = cb.edit_opening(db_session, brief=brief, key="open-2",
                          text="别急着买贵的 —— 先把这条的细节看清楚。",
                          updated_by="店主")
    db_session.commit()
    after = {o["id"]: o["text"] for o in out["brief"].body["openings"]}
    assert after["open-2"] != before["open-2"]
    assert after["open-1"] == before["open-1"]
    assert after["open-3"] == before["open-3"]
    # B-01：不得为了变体而虚构不同商品优点 ⇒ 主张与引用**一字不动**
    for op in out["brief"].body["openings"]:
        assert op["claim_ref"] == "main_claim"
        assert op["claim_text"] == claim_before


def test_edit_opening_records_provenance(db_session):
    """溯源写在新版正文里（DC-02 §5.2）：谁的、从哪版、原文是什么。只记事实。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    old_text = brief.body["openings"][0]["text"]
    # 纯生成的任务书里**不该**有这个键（不污染既有产物）
    assert cb.OPENING_EDITS_KEY not in brief.body

    out = cb.edit_opening(db_session, brief=brief, key="open-1",
                          text="为什么有人戴起来像换了个人？先看这条的细节。",
                          updated_by="店主")
    db_session.commit()
    edits = out["brief"].body[cb.OPENING_EDITS_KEY]
    assert len(edits) == 1
    assert edits[0]["opening_key"] == "open-1"
    assert edits[0]["edited_by"] == "店主"
    assert edits[0]["source_version"] == 1
    assert edits[0]["previous_text"] == old_text
    assert edits[0]["new_text"] == out["brief"].body["openings"][0]["text"]


def test_edit_opening_is_idempotent_on_same_text(db_session):
    """改成一模一样的文案 ⇒ 不产生新版本（否则手滑两下凭空多两个版本）。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    same_text = brief.body["openings"][0]["text"]
    out = cb.edit_opening(db_session, brief=brief, key="open-1", text=same_text,
                          updated_by="店主")
    db_session.commit()
    assert out["reused"] is True
    assert out["brief"].id == brief.id
    assert out["brief"].version == 1
    assert cb.OPENING_EDITS_KEY not in (out["brief"].body or {})


def test_edit_opening_rejects_unknown_key(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as ei:
        cb.edit_opening(db_session, brief=brief, key="open-9", text="x",
                        updated_by="店主")
    assert ei.value.code == "OPENING_NOT_FOUND"


def test_edit_opening_rejects_blank_text(db_session):
    """把候选删成空不是"编辑" —— T20 要的是三个候选可修改，不是可删除。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as ei:
        cb.edit_opening(db_session, brief=brief, key="open-1", text="   ",
                        updated_by="店主")
    assert ei.value.code == "OPENING_TEXT_REQUIRED"


def test_edit_opening_requires_actor(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as ei:
        cb.edit_opening(db_session, brief=brief, key="open-1", text="改一下",
                        updated_by="  ")
    assert ei.value.code == "OPENING_ACTOR_REQUIRED"


def test_edit_opening_rejects_version_conflict(db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    with pytest.raises(cb.ContentBriefError) as ei:
        cb.edit_opening(db_session, brief=brief, key="open-1", text="改一下",
                        updated_by="店主", expected_version=99)
    assert ei.value.code == "BRIEF_VERSION_CONFLICT"


def test_edit_opening_rejects_superseded(db_session):
    """从一份"已取代的旧版"上编辑会从历史里岔出新版本 ⇒ 必须先回到最新版。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    cb.edit_opening(db_session, brief=brief, key="open-1", text="第一次改",
                    updated_by="店主")
    db_session.commit()
    old = cb.get_brief(db_session, brief.id)
    assert old.status == cb.BRIEF_SUPERSEDED
    with pytest.raises(cb.ContentBriefError) as ei:
        cb.edit_opening(db_session, brief=old, key="open-2", text="从旧版改",
                        updated_by="店主")
    assert ei.value.code == "BRIEF_SUPERSEDED"


def test_edit_opening_gate_blocks_unsupported_claims_and_its_control(db_session):
    """禁词闸在新写入口上同样生效；**反向对照**证明拦的是"闸"，不是文案本身非法。

    理由与 T18 同源：**店主手写也不能凭空造商品事实**。新开一个不设闸的写口，
    等于把批次 4 的守卫旁路掉。
    """
    # ① 事实里**没有** material ⇒ "纯银"必须被拒
    _, v1 = _seed(db_session, name="无材质事实", key="A",
                  facts={"length": _FULL_FACTS["length"]})
    b1, _ = _brief(db_session, v1)
    with pytest.raises(cb.ContentBriefError) as ei:
        cb.edit_opening(db_session, brief=b1, key="open-1",
                        text="这条是纯银的，戴久也不黑。", updated_by="店主")
    assert ei.value.code == "OPENING_CLAIM_UNSUPPORTED"

    # ② 同一句话，事实里**有** material ⇒ 必须通过（对照：证明是"闸"在拦）
    _, v2 = _seed(db_session, name="有材质事实", key="B",
                  facts=_FULL_FACTS)
    b2, _ = _brief(db_session, v2)
    ok = cb.edit_opening(db_session, brief=b2, key="open-1",
                         text="这条是纯银的，戴久也不黑。", updated_by="店主")
    db_session.commit()
    assert ok["brief"].version == 2


def test_edit_opening_new_version_is_not_born_approved(db_session):
    """批准过的任务书被改开头 ⇒ 新版本**不能**继承 APPROVED（文案已与被批准的不同）。"""
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    cb.approve_brief(db_session, brief=brief, approved_by="店主")
    db_session.commit()
    assert brief.status == cb.BRIEF_APPROVED

    out = cb.edit_opening(db_session, brief=brief, key="open-3",
                          text="先给结论，证据在后面，看完再决定。", updated_by="店主")
    db_session.commit()
    new = out["brief"]
    assert new.version == 2
    assert new.status != cb.BRIEF_APPROVED, "新版本不能顶着'已批准'的牌子"
    assert new.approved_at is None and new.approved_by is None
    # 旧版本的批准历史**保留**（"它确实被批准过"这件事不该消失）
    old = cb.get_brief(db_session, brief.id)
    assert old.approved_by == "店主" and old.approved_at is not None


def test_regenerating_original_inputs_never_reuses_a_superseded_row(db_session):
    """DC-02 §5.4 的修复：复用查询必须**排除 SUPERSEDED**。

    没有这个修复，把输入改回原样就能命中原版（已取代）的 body_hash，
    返回一份 SUPERSEDED 的任务书并撒谎说 `reused=true` —— 界面会把它当成"当前可用"。
    """
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant, objective="通勤")
    assert brief.version == 1

    cb.edit_opening(db_session, brief=brief, key="open-1",
                    text="换个问法：为什么会有人一戴就像换了个人？", updated_by="店主")
    db_session.commit()
    assert cb.get_brief(db_session, brief.id).status == cb.BRIEF_SUPERSEDED

    # 用**完全相同的原始输入**再生成一次
    again = cb.generate_brief(db_session, variants=[variant.id], objective="通勤")
    db_session.commit()
    assert again["reused"] is False, "不得复用一个已被取代的版本"
    assert again["brief"].status != cb.BRIEF_SUPERSEDED
    assert again["brief"].version > 1


def test_edit_opening_vacuity_control_in_place_edit_is_detectable(db_session):
    """**故障注入**：先证明"原地改正文"真能被发现，再证明真实现没这么干。

    如果连"改了 body 却没重算 body_hash"这种状态都发现不了，
    那本组用例里所有"旧版仍可解析 / 指纹不变"的断言都是**空断言**。
    """
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief, _ = _brief(db_session, variant)
    old_hash = brief.body_hash
    original = json.loads(json.dumps(brief.body, ensure_ascii=False))

    # —— 注入：模拟"原地改正文、不重算指纹"的错误实现 ——
    mutated = json.loads(json.dumps(original, ensure_ascii=False))
    mutated["openings"][0]["text"] = "（被原地改过的文案）"
    brief.body = mutated
    db_session.flush()
    assert cb._sha256(brief.body) != brief.body_hash, (
        "`_sha256(body) == body_hash` 这条不变量抓不住原地改正文 —— 本组用例全是空断言")

    # 复原到干净状态，继续跑正例
    brief.body = original
    db_session.flush()
    assert cb._sha256(brief.body) == brief.body_hash

    # —— 正例：真实现不得原地改旧版正文 ——
    out = cb.edit_opening(db_session, brief=brief, key="open-2",
                          text="先给结论：这条值得细看，证据在后面。", updated_by="店主")
    db_session.commit()
    old = cb.get_brief(db_session, brief.id)
    assert old.body_hash == old_hash
    assert cb._sha256(old.body) == old.body_hash, "旧版正文与指纹必须仍然自洽"
    assert old.body["openings"][0]["text"] == original["openings"][0]["text"]
    assert out["brief"].version == 2


# ------------------------------------------------------------ K. HTTP（编辑）
def test_edit_opening_over_http(client, db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief_id = client.post("/api/v1/briefs",
                           json={"variants": [variant.id]}).json()["data"]["brief"]["id"]

    resp = client.patch(f"/api/v1/briefs/{brief_id}/openings/open-2", json={
        "text": "先说结论：这条链子值得细看，证据在后面。",
        "updated_by": "店主", "expected_version": 1})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["reused"] is False and data["previous_version"] == 1
    assert data["brief"]["version"] == 2
    assert data["opening"]["id"] == "open-2"
    assert data["opening"]["text"].startswith("先说结论")
    # claim_ref 不由本端点改动（B-01）
    assert data["opening"]["claim_ref"] == "main_claim"
    assert data["edit"]["opening_key"] == "open-2"
    assert data["claim_audit"] == []

    # 旧版仍可 GET（"旧版本仍可解析"）
    old = client.get(f"/api/v1/briefs/{brief_id}")
    assert old.status_code == 200
    assert old.json()["data"]["brief"]["status"] == "SUPERSEDED"
    assert old.json()["data"]["brief"]["body"]["openings"]


def test_edit_opening_over_http_error_codes(client, db_session):
    _, variant = _seed(db_session, facts=_FULL_FACTS)
    brief_id = client.post("/api/v1/briefs",
                           json={"variants": [variant.id]}).json()["data"]["brief"]["id"]

    assert client.patch(f"/api/v1/briefs/{brief_id}/openings/open-9",
                        json={"text": "x", "updated_by": "店主"}
                        ).status_code == 404
    assert client.patch(f"/api/v1/briefs/{brief_id}/openings/open-1",
                        json={"text": "x", "updated_by": "店主",
                              "expected_version": 99}).status_code == 409
    assert client.patch(f"/api/v1/briefs/{brief_id}/openings/open-1",
                        json={"text": "x"}).status_code == 422, "缺 updated_by 应被 pydantic 挡下"
    assert client.patch("/api/v1/briefs/not-here/openings/open-1",
                        json={"text": "x", "updated_by": "店主"}).status_code == 404
