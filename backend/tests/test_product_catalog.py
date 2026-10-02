"""T08 同名与变体不串货 + T18 商品事实（契约 §3/§4；实施手册 §6 P2.2）。

覆盖验收原文的每一句：
- T08「初始不自动合并」「关联有记录，原来源 ID 保留」
  「特定变体任务不能静默使用另一链长素材」「SKU 前导零不丢失」
- T18「可做研究与拍摄准备」「不能凭参考口播新增商品事实」
  「缺失事实明确待确认」「实际状态由店主输入，不能按日期自行认定到货」
  「证据补齐后仅对应字段解锁」
"""
from __future__ import annotations

import pytest

from p22_fixtures import (
    TWO_SAME_NAME_PRODUCTS,
    link,
    make_product,
    make_ready_product,
    make_variant,
    sync,
)
# pytest 只认当前模块命名空间里的夹具，所以必须显式导入（含下划线开头的）
from p22_fixtures import (  # noqa: F401
    _ensure_schema,
    clean_p22_tables,
    db_session,
    source,
)

from app.services import product_catalog as catalog
from app.services import research_task as research
from app.services.source_eligibility import compare_referenced_facts


# ============================================================ T08 同名不合并

def test_two_same_name_records_do_not_auto_merge(db_session, source):
    """两个批次不同源 ID、同名"银色项链"：初始**不**自动合并。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)

    a, same_a = make_product(db_session, "银色项链")
    b, same_b = make_product(db_session, "银色项链")
    db_session.commit()

    assert a.id != b.id, "同名商品被自动合并了"
    # 第二次新建时，能看到同名既有商品 —— 但需要人工决定，不是自动合并
    assert [p.id for p in same_b] == [a.id]
    assert same_a == []
    assert db_session.query(catalog.ContentProduct).count() == 2


def test_explicit_link_keeps_original_source_id(db_session, source):
    """关联有记录，原来源 ID 保留。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)

    a, _ = make_product(db_session, "银色项链")
    row = link(db_session, a, "src-001")
    db_session.commit()

    assert row.source_record_id == "src-001"
    assert row.batch_id == "B1"
    assert row.content_product_id == a.id
    assert a.primary_source_link_id == row.id

    # 两条同名记录各自关联到不同商品，互不干扰
    b, _ = make_product(db_session, "银色项链")
    row_b = link(db_session, b, "src-002")
    db_session.commit()
    assert row_b.source_record_id == "src-002"
    assert row_b.batch_id == "B2"
    assert row.content_product_id != row_b.content_product_id


def test_relinking_a_source_record_requires_explicit_reassign(db_session, source):
    """不采用"最后写入者获胜"：改挂必须显式确认。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    a, _ = make_product(db_session, "银色项链")
    b, _ = make_product(db_session, "银色项链")
    link(db_session, a, "src-001")
    db_session.commit()

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        link(db_session, b, "src-001")
    assert excinfo.value.code == "SOURCE_ALREADY_LINKED"

    db_session.rollback()
    row = link(db_session, b, "src-001", reassign=True)
    db_session.commit()
    assert row.content_product_id == b.id


def test_two_variants_of_same_product_are_distinct(db_session, source):
    """同一商品的两种链长是两个规格，不是同一个。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")

    v45 = make_variant(db_session, product, "链长=45cm",
                       attributes={"chain_length_cm": 45})
    v50 = make_variant(db_session, product, "链长=50cm",
                       attributes={"chain_length_cm": 50})
    db_session.commit()

    assert v45.id != v50.id
    assert {v.variant_key for v in (v45, v50)} == {"链长=45cm", "链长=50cm"}


def test_same_variant_key_requires_manual_confirmation(db_session, source):
    """同规格重复录入必须人工确认，不能静默合并。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    make_variant(db_session, product, "链长=45cm")
    db_session.commit()

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        make_variant(db_session, product, "链长=45cm")
    assert excinfo.value.code == "VARIANT_KEY_EXISTS"


def test_json_attributes_do_not_substitute_for_explicit_id(db_session, source):
    """JSON 属性不能替代显式 id：属性相同但 variant_key 不同就是两个规格。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    make_variant(db_session, product, "A", attributes={"chain_length_cm": 45})
    make_variant(db_session, product, "B", attributes={"chain_length_cm": 45})
    db_session.commit()
    assert db_session.query(catalog.ProductVariant).count() == 2


def test_platform_sku_keeps_leading_zeros(db_session, source):
    """平台 SKU 按字符串保存，前导零不丢失。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    variant = make_variant(db_session, product, "链长=45cm",
                           merchant_sku_id="007",
                           merchant_product_id="000123")
    db_session.commit()
    db_session.expire_all()

    reloaded = db_session.get(catalog.ProductVariant, variant.id)
    assert reloaded.merchant_sku_id == "007"
    assert reloaded.merchant_product_id == "000123"


def test_integer_sku_is_rejected_rather_than_coerced(db_session, source):
    """拒绝整数 SKU，而不是悄悄转成字符串（那会丢前导零）。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        make_variant(db_session, product, "链长=45cm", merchant_sku_id=7)
    assert excinfo.value.code == "ID_MUST_BE_STRING"


def test_variant_task_cannot_silently_use_another_length(db_session, source):
    """特定变体任务不能静默使用另一链长素材。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    v45 = make_variant(db_session, product, "链长=45cm")
    v50 = make_variant(db_session, product, "链长=50cm")
    db_session.commit()

    siblings = [v45.id, v50.id]
    # 任务目标是 45cm，却拿到 50cm 的素材 → 拒绝，且明确指出是哪一条
    bad = catalog.check_variant_scope(
        target_variant_id=v45.id, provided_variant_ids=[v50.id],
        sibling_variant_ids=siblings)
    assert bad.ok is False
    assert bad.offending == (v50.id,)

    # 用自己的素材当然可以
    good = catalog.check_variant_scope(
        target_variant_id=v45.id, provided_variant_ids=[v45.id],
        sibling_variant_ids=siblings)
    assert good.ok is True and good.offending == ()


# ============================================================ T18 商品事实

def test_research_task_is_allowed_before_arrival(db_session, source):
    """未到货商品请求任务书：允许（研究与拍摄准备不受可拍摄限制）。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src, arrive=False)
    assert variant.arrival_state == "NOT_ARRIVED"

    task = research.create_research_task(
        db_session, purpose="SHOOT_PREP", products=[product])
    db_session.commit()

    assert task.status == "DRAFT"
    assert task.target_ids == [product.id]
    assert task.selection_snapshot_id is not None, "任务必须冻结本次输入快照"
    assert task.preferences_version is not None, "任务必须冻结偏好版本"


def test_reference_spoken_facts_cannot_become_product_facts(db_session, source):
    """参考口播里说的"纯银/不过敏"不能变成商品事实。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.create_fact_version(
            db_session, variant=variant,
            facts={"material": {"value": "纯银", "source": "REFERENCE_SCRIPT"}})
    assert excinfo.value.code == "FACT_SOURCE_FORBIDDEN"
    assert "参考口播" in excinfo.value.hint

    db_session.rollback()
    with pytest.raises(catalog.ProductCatalogError) as excinfo2:
        catalog.create_fact_version(
            db_session, variant=variant,
            facts={"hypoallergenic": {"value": True, "source": "MODEL_INFERRED"}})
    assert excinfo2.value.code == "FACT_SOURCE_FORBIDDEN"


def test_fact_without_source_is_rejected(db_session, source):
    """"无来源的数字"不是事实。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.create_fact_version(
            db_session, variant=variant, facts={"weight_g": 4.2})
    assert excinfo.value.code == "FACT_ENTRY_INVALID"


def test_missing_facts_are_recorded_as_unknowns(db_session, source):
    """缺失事实明确待确认，而不是猜一个值。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    row = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"material": {"value": "925银", "source": "OWNER_MEASURED",
                            "evidence": ["IMG-001"]}},
        unknowns=["weight_g", "chain_length_cm"])
    db_session.commit()

    assert row.unknowns == ["chain_length_cm", "weight_g"]
    assert "weight_g" not in (row.facts or {}), "待确认字段不得被写入事实"


def test_same_field_cannot_be_both_fact_and_unknown(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.create_fact_version(
            db_session, variant=variant,
            facts={"material": {"value": "925银", "source": "OWNER_MEASURED"}},
            unknowns=["material"])
    assert excinfo.value.code == "FACT_UNKNOWN_CONFLICT"


def test_arrival_state_defaults_to_unknown_and_needs_owner_input(db_session, source):
    """到货状态默认 UNKNOWN，且必须记录确认人。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    variant = make_variant(db_session, product, "链长=45cm")
    db_session.commit()
    assert variant.arrival_state == "UNKNOWN"

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.confirm_arrival(db_session, variant, arrival_state="ARRIVED",
                                confirmed_by="  ")
    assert excinfo.value.code == "CONFIRMER_REQUIRED"


def test_arrival_is_not_inferred_from_a_date(db_session, source):
    """不能按日期自行认定到货：把日期塞进属性里也不改变到货状态。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    variant = make_variant(
        db_session, product, "链长=45cm",
        attributes={"expected_delivery": "2026-09-01", "delivered_on": "2026-09-10"})
    db_session.commit()

    assert variant.arrival_state == "UNKNOWN"
    assert variant.arrival_confirmed_at is None
    assert variant.arrival_confirmed_by is None


def test_unknown_arrival_state_is_rejected(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.confirm_arrival(db_session, variant, arrival_state="ALMOST_HERE",
                                confirmed_by="店主")
    assert excinfo.value.code == "UNKNOWN_ARRIVAL_STATE"


def test_evidence_unlocks_only_the_corresponding_field(db_session, source):
    """证据补齐后**仅对应字段**解锁。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    facts = {
        "weight_g": {"value": 4.2, "source": "OWNER_MEASURED",
                     "evidence": ["SCALE-20260917"]},
        "material": {"value": "925银", "source": "OWNER_CONFIRMED"},
    }
    unlocked = catalog.unlockable_fields(
        ["weight_g", "material", "chain_length_cm"], facts)
    assert unlocked == ["weight_g"], "只有真的补了证据的字段才解锁"


def test_ready_state_requires_an_arrived_variant(db_session, source):
    """未到货不能标为正式实拍成片就绪。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src, arrive=False)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.set_production_state(db_session, product, "READY")
    assert excinfo.value.code == "VARIANT_NOT_ARRIVED"

    # 到货后即可推进
    db_session.rollback()
    catalog.confirm_arrival(db_session, variant, arrival_state="ARRIVED",
                            confirmed_by="店主张三")
    catalog.set_production_state(db_session, product, "READY")
    db_session.commit()
    assert product.production_state == "READY"


def test_product_without_variant_cannot_be_ready(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    db_session.commit()

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.set_production_state(db_session, product, "READY")
    assert excinfo.value.code == "VARIANT_MISSING"


def test_unknown_production_state_is_rejected(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, _, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.set_production_state(db_session, product, "SHOOTING_SOON")
    assert excinfo.value.code == "UNKNOWN_PRODUCTION_STATE"


# ============================================================ 事实版本不可变

def test_fact_versions_are_immutable_and_increment(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    v1 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"weight_g": {"value": 4.0, "source": "OWNER_MEASURED"}})
    v2 = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"weight_g": {"value": 4.2, "source": "OWNER_MEASURED"}})
    db_session.commit()

    assert (v1.version, v2.version) == (1, 2)
    assert v1.facts_hash != v2.facts_hash
    db_session.expire_all()
    assert db_session.get(catalog.ProductFactVersion, v1.id).facts["weight_g"]["value"] == 4.0


def test_stale_input_only_covers_referenced_fields(db_session, source):
    """未涉及变化不强制所有视频重做；涉及才 STALE_INPUT 并列明变化。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)
    version = catalog.create_fact_version(
        db_session, variant=variant,
        facts={"weight_g": {"value": 4.2, "source": "OWNER_MEASURED"},
               "material": {"value": "925银", "source": "OWNER_CONFIRMED"}})
    db_session.commit()

    # 脚本引用的是 material，而 material 没变 → 不算陈旧
    report = compare_referenced_facts(version, {"material": "925银"})
    assert report.stale is False

    # 引用 weight_g，值变了 → 陈旧，并列出具体字段
    report2 = compare_referenced_facts(version, {"weight_g": 4.5})
    assert report2.stale is True
    assert report2.changed_fields == ("weight_g",)

    # 引用了根本不存在的字段 → 也陈旧（缺失）
    report3 = compare_referenced_facts(version, {"hypoallergenic": True})
    assert report3.stale is True
    assert report3.missing_fields == ("hypoallergenic",)


def test_approving_a_fact_version_requires_an_approver(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        catalog.create_fact_version(
            db_session, variant=variant,
            facts={"material": {"value": "925银", "source": "OWNER_CONFIRMED"}},
            approve=True)
    assert excinfo.value.code == "APPROVER_REQUIRED"


# ============================================================ 任务目的校验

def test_research_task_rejects_unknown_purpose(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, _, _ = make_ready_product(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        research.create_research_task(db_session, purpose="MAKE_IT_VIRAL",
                                      products=[product])
    assert excinfo.value.code == "UNKNOWN_PURPOSE"


def test_research_task_requires_targets(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)

    with pytest.raises(catalog.ProductCatalogError) as excinfo:
        research.create_research_task(db_session, purpose="RESEARCH", products=[])
    assert excinfo.value.code == "TARGETS_REQUIRED"
