"""P5 批次 6：素材就绪门槛与消费侧接线（主 PRD §9 / §10；T21）。

规格原文（主 PRD §9）：

    素材就绪门槛：**文件可读、身份确认、允许用途确认、可用时间区间非空、
    关键质量问题已处理**。产品事实或规格变化时只标记相关镜头需复核，不删除素材。

以及 §10 硬过滤第一条「**非参考素材**」、§9「**reference绝不进入生产候选**」。

本批次要解决的是**一个具体的结构性缺口**：这三句规格此前在三个地方各写一半
（`check_assets_for_production` 判权利与身份、`source_eligibility` 判商品侧、
素材列表**一条都不判**），而 ``assert_shot_ready_for_production`` 是"留好的钩子、
全库零调用点"。⇒ 本文件要证明：

1. 五条门槛能被**逐项**判定，且**缺哪一项报哪一项**（不折算成分数）；
2. 素材库**浏览**仍能看到全部（含 reference），但 ``production_ready=true`` 只出就绪的；
3. 镜头级的"已排除 / 未处理质量问题"**真的**能挡住生产门控（步骤 8.7）；
4. 不传新参数时行为与接线前**完全一致**（向后兼容）。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.models import Asset, AssetShot

from p22_fixtures import (  # noqa: F401  pytest 夹具需在本模块命名空间
    _ensure_schema,
    clean_p22_tables,
    db_session,
    make_ready_product,
    source,
)

_P6_TABLES = ("asset_shots", "asset_products", "assets")


@pytest.fixture(autouse=True)
def clean_asset_tables():
    """清空镜头/绑定/素材三张表。

    ⚠️ 顺序要紧：``asset_shots`` 对 ``assets`` 有 ``ON DELETE CASCADE``，
    先删子表再删父表，避免在开了 ``PRAGMA foreign_keys`` 的 SQLite 上踩到约束。
    """
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P6_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """把 config 里的来源路径指向离线源副本（HTTP 层用到）。"""
    from selection_source import build_source
    from app.services.selection_reader import SOURCE_SYSTEM

    def _make(**kwargs):
        src = build_source(tmp_path / "src", **kwargs)
        monkeypatch.setattr(config, "SELECTION_SOURCE_PATH", str(src.db_path),
                            raising=False)
        monkeypatch.setattr(config, "SELECTION_SOURCE_SYSTEM", SOURCE_SYSTEM,
                            raising=False)
        return src

    return _make


# ------------------------------------------------------------------ 夹具
def _variant(db, *, name: str = "银色项链", key: str = "链长=45cm"):
    from app.services import product_catalog as catalog

    product, _ = catalog.create_product(db, name=name)
    variant = catalog.create_variant(db, product=product, variant_key=key)
    db.commit()
    return product, variant


def _asset(db, *, rights="self_shot", path=None, filename="a.mp4",
           status="ready") -> Asset:
    # ⚠️ 用 `is not None` 而不是 `or`：`path=""` 是**故意**要造"没记路径"的用例，
    #    用 `or` 会把它悄悄换成默认路径，于是那条用例其实什么都没测到。
    resolved = path if path is not None else f"D:/media/{filename}"
    a = Asset(filename=filename, file_path=resolved,
              status=status, rights_scope=rights)
    db.add(a)
    db.commit()
    return a


def _shot(db, asset, *, status="READY", start=0, end=1000, source_ms=2000,
          quality=None) -> AssetShot:
    s = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id,
                  start_ms=start, end_ms=end, source_duration_ms=source_ms,
                  variant_ids=[], tags=[], quality=quality, transcript_refs=[],
                  status=status, version=1)
    db.add(s)
    db.commit()
    return s


def _bind(db, asset, variant, *, confirmed: bool, by: str = "店主"):
    from app.services import asset_index

    if confirmed:
        asset_index.confirm_binding(db, asset=asset, variant_id=variant.id,
                                    confirmed_by=by)
    else:
        asset_index.declare_candidates(db, asset=asset, variant_ids=[variant.id])
    db.commit()


def _tmpdir():
    """给"不关心具体路径、但需要文件真存在"的用例一个一次性目录。"""
    import tempfile
    from pathlib import Path

    return Path(tempfile.mkdtemp(prefix="p6-ready-"))


def _ready_asset(db, tmp_path, **kwargs) -> Asset:
    """一条"该有的都有"的素材：真文件 + self_shot + 已确认身份 + 一个 READY 镜头。"""
    media = tmp_path / "ready.mp4"
    media.write_bytes(b"\x00" * 16)
    asset = _asset(db, path=str(media), filename="ready.mp4", **kwargs)
    _, variant = _variant(db)
    _bind(db, asset, variant, confirmed=True)
    _shot(db, asset, status="READY")
    return asset


# ============================================================ A. 单条就绪门槛
def test_all_five_items_hold_for_a_fully_ready_asset(db_session, tmp_path):
    """五条**全**满足 ⇒ ready=True，且逐项都真。用真文件，`check_file=True`。"""
    from app.services import asset_index as ai

    asset = _ready_asset(db_session, tmp_path)
    rd = ai.assess_asset_readiness(db_session, asset)
    assert rd.ready is True
    assert rd.missing == ()
    assert rd.items == {
        ai.READINESS_FILE: True, ai.READINESS_IDENTITY: True,
        ai.READINESS_RIGHTS: True, ai.READINESS_INTERVAL: True,
        ai.READINESS_QUALITY: True,
    }


def test_reference_is_never_ready(db_session):
    """§9「reference 绝不进入生产候选」—— 权利这一项必须为假。"""
    from app.services import asset_index as ai

    asset = _asset(db_session, rights="reference")
    _, variant = _variant(db_session)
    _bind(db_session, asset, variant, confirmed=True)
    _shot(db_session, asset, status="READY")
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_RIGHTS] is False
    assert rd.ready is False
    assert ai.READINESS_RIGHTS in rd.missing


def test_null_rights_is_unconfirmed_not_default(db_session):
    """NULL = 用途未确认（**不是**"默认可生产"）。与"未知记 null 不记 0"同族。"""
    from app.services import asset_index as ai

    asset = _asset(db_session, rights=None)
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_RIGHTS] is False


def test_licensed_rights_are_allowed(db_session):
    """licensed 与 self_shot 一样可以进生产候选（只有 reference 被排除）。"""
    from app.services import asset_index as ai

    asset = _asset(db_session, rights="licensed")
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_RIGHTS] is True
    assert ai.ALLOWED_PRODUCTION_RIGHTS == {"self_shot", "licensed"}


def test_identity_candidate_is_not_confirmed(db_session):
    """只登记了候选（没人工确认）⇒ 身份这一项为假（T21「未知商品需人工确认」）。"""
    from app.services import asset_index as ai

    asset = _asset(db_session)
    _, variant = _variant(db_session)
    _bind(db_session, asset, variant, confirmed=False)
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_IDENTITY] is False
    assert rd.detail["identity_state"] == ai.IDENTITY_CANDIDATE


def test_unassigned_identity_when_no_binding(db_session):
    from app.services import asset_index as ai

    asset = _asset(db_session)
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.detail["identity_state"] == ai.IDENTITY_UNASSIGNED
    assert rd.items[ai.READINESS_IDENTITY] is False


def test_no_shot_means_no_usable_interval_and_no_quality_evidence(db_session):
    """一条镜头都没有 ⇒ "可用时间区间非空"与"关键质量问题已处理"**都**为假。

    第二条容易漏：不能因为"没探测到质量问题"就说质量已处理 —— 那是**没观测**，
    不是**没有问题**（与"取不到判据要三态、不当作阴性"同族）。
    """
    from app.services import asset_index as ai

    asset = _asset(db_session)
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_INTERVAL] is False
    assert rd.items[ai.READINESS_QUALITY] is False


def test_all_shots_excluded_kills_interval_but_quality_is_handled(db_session):
    """全部镜头被**人**排除：可用区间为空（假），但质量**已处理**（真）。

    「排除」是主 PRD §9 允许的人工动作，不是"未处理"。这个区分如果搞反了，
    人就永远无法通过"排除掉坏镜头"来推进。
    """
    from app.services import asset_index as ai

    asset = _asset(db_session)
    _shot(db_session, asset, status=ai.SHOT_EXCLUDED)
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_INTERVAL] is False
    assert rd.items[ai.READINESS_QUALITY] is True


def test_needs_review_shot_blocks_quality_but_keeps_interval(db_session):
    """有 NEEDS_REVIEW 镜头 ⇒ 质量未处理（假）；区间仍在（真）。

    两者**必须分开**：区间"存不存在"与"质量处理没处理"是两件事，
    合成一个布尔就再也说不清"到底卡在哪"。
    """
    from app.services import asset_index as ai

    asset = _asset(db_session)
    _shot(db_session, asset, status=ai.SHOT_NEEDS_REVIEW)
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.items[ai.READINESS_INTERVAL] is True
    assert rd.items[ai.READINESS_QUALITY] is False
    assert rd.detail["pending_quality_shot_count"] == 1


def test_missing_file_is_not_readable(db_session):
    """路径指向不存在的文件 ⇒ 文件这一项为假（`check_file=True` 的默认行为）。"""
    from app.services import asset_index as ai

    asset = _asset(db_session, path="D:/definitely/not/here.mp4")
    rd = ai.assess_asset_readiness(db_session, asset, check_file=True)
    assert rd.items[ai.READINESS_FILE] is False
    assert rd.detail["file_checked"] is True


def test_check_file_false_only_requires_a_path(db_session):
    """纯库上下文（`check_file=False`）：只看"有没有记路径"，并**如实标未探**。"""
    from app.services import asset_index as ai

    with_path = _asset(db_session, path="D:/somewhere/x.mp4", filename="x.mp4")
    rd = ai.assess_asset_readiness(db_session, with_path, check_file=False)
    assert rd.items[ai.READINESS_FILE] is True
    assert rd.detail["file_checked"] is False

    empty = _asset(db_session, path="", filename="empty.mp4")
    rd2 = ai.assess_asset_readiness(db_session, empty, check_file=False)
    assert rd2.items[ai.READINESS_FILE] is False


def test_missing_reports_every_gap_in_spec_order(db_session):
    """`missing` 必须**列全**且按规格顺序，不能只报第一项。"""
    from app.services import asset_index as ai

    asset = _asset(db_session, rights="reference", path="")
    rd = ai.assess_asset_readiness(db_session, asset, check_file=False)
    assert rd.ready is False
    assert rd.missing == (ai.READINESS_FILE, ai.READINESS_IDENTITY,
                          ai.READINESS_RIGHTS, ai.READINESS_INTERVAL,
                          ai.READINESS_QUALITY)
    assert rd.as_dict()["missing_labels"][0] == "文件不可读"


# ============================================================ B. 批量版
def test_batch_matches_manually_expected_values(db_session):
    """批量结果按**手工给出的期望值**核对（不拿批量与单条互比，避免自证）。"""
    from app.services import asset_index as ai

    good = _asset(db_session, filename="good.mp4")
    _, variant = _variant(db_session)
    _bind(db_session, good, variant, confirmed=True)
    _shot(db_session, good, status="READY")

    ref = _asset(db_session, rights="reference", filename="ref.mp4")
    _shot(db_session, ref, status="READY")

    pending = _asset(db_session, filename="pending.mp4")
    _bind(db_session, pending, variant, confirmed=True)
    _shot(db_session, pending, status="NEEDS_REVIEW")

    out = ai.assess_assets_readiness(db_session, [good, ref, pending], check_file=False)
    assert out[good.id].ready is True
    assert out[ref.id].ready is False and ai.READINESS_RIGHTS in out[ref.id].missing
    assert out[pending.id].ready is False
    assert ai.READINESS_QUALITY in out[pending.id].missing
    assert set(out) == {good.id, ref.id, pending.id}


def test_batch_on_empty_input_is_empty(db_session):
    from app.services import asset_index as ai

    assert ai.assess_assets_readiness(db_session, [], check_file=False) == {}


# ============================================================ C. 生产候选挑拣
def test_production_candidate_ids_keeps_only_ready_and_preserves_order(db_session):
    from app.services import asset_index as ai

    a = _ready_asset(db_session, _tmpdir())
    b = _asset(db_session, rights="reference", filename="b.mp4")
    c = _ready_asset(db_session, _tmpdir())

    ids = ai.production_candidate_ids(db_session, [b.id, a.id, c.id])
    assert ids == [a.id, c.id]          # 保序、剔除 reference


def test_production_candidate_ids_ignores_junk(db_session):
    from app.services import asset_index as ai

    assert ai.production_candidate_ids(db_session, [None, "", "abc", 999999]) == []


# ============================================================ D. 检索（消费侧）
def test_default_search_returns_everything_including_reference(db_session):
    """默认**不过滤** —— 浏览要能看到全部，否则人没法去排除/确认。"""
    from app.services import asset_index as ai
    from app.services import retrieval

    ready = _ready_asset(db_session, _tmpdir())
    ref = _asset(db_session, rights="reference", filename="ref.mp4")

    data = retrieval.search_assets(db_session)
    ids = [it["id"] for it in data["items"]]
    assert set(ids) == {ready.id, ref.id}
    by_id = {it["id"]: it for it in data["items"]}
    assert by_id[ready.id]["production_ready"] is True
    assert by_id[ref.id]["production_ready"] is False
    assert ai.READINESS_RIGHTS in by_id[ref.id]["readiness"]["missing"]


def test_production_ready_true_excludes_reference_and_unconfirmed(db_session):
    """生产候选：reference / 未确认用途 / 未确认身份 / 无可用区间 一律不出。"""
    from app.services import retrieval

    good = _ready_asset(db_session, _tmpdir())
    _asset(db_session, rights="reference", filename="ref.mp4")
    _asset(db_session, rights=None, filename="norights.mp4")
    _asset(db_session, filename="noshots.mp4")        # 无镜头

    data = retrieval.search_assets(db_session, production_ready=True)
    assert [it["id"] for it in data["items"]] == [good.id]
    assert data["total"] == 1


def test_rights_scope_filter(db_session):
    from app.services import retrieval

    _ready_asset(db_session, _tmpdir())
    _asset(db_session, rights="reference", filename="r1.mp4")
    _asset(db_session, rights="reference", filename="r2.mp4")

    data = retrieval.search_assets(db_session, rights_scope="reference")
    assert data["total"] == 2
    assert all(it["rights_scope"] == "reference" for it in data["items"])


def test_identity_state_filter(db_session):
    from app.services import asset_index as ai
    from app.services import retrieval

    confirmed = _ready_asset(db_session, _tmpdir())
    cand = _asset(db_session, filename="cand.mp4")
    _, variant = _variant(db_session)
    _bind(db_session, cand, variant, confirmed=False)

    only_confirmed = retrieval.search_assets(db_session, identity_state="CONFIRMED")
    assert [it["id"] for it in only_confirmed["items"]] == [confirmed.id]

    only_candidate = retrieval.search_assets(db_session, identity_state="CANDIDATE")
    assert [it["id"] for it in only_candidate["items"]] == [cand.id]
    assert ai.IDENTITY_UNASSIGNED == "UNASSIGNED"

    # ⚠️ 光"筛得对"不够 —— **载荷里也要看得见**这个字段。
    #    第一版只有筛选接了它、`_decorate` 没给：结果界面拿到 None，
    #    身份徽章一律显示"身份未指派"，而筛选出来的却全是已确认的
    #    （用户看到的是"筛出来的是已确认，卡片上写着未指派"这种自相矛盾）。
    #    UI 真实点击探针实测踩到，这里补上判据。
    assert [it["identity_state"] for it in only_confirmed["items"]] == ["CONFIRMED"]
    assert [it["identity_state"] for it in only_candidate["items"]] == ["CANDIDATE"]

    every = retrieval.search_assets(db_session)
    assert every["items"], "这个用例至少该有几条素材"
    for it in every["items"]:
        assert it["identity_state"] in retrieval.IDENTITY_VALUES
        # 与就绪明细里的同一真值一致（同一个真值有两个出口 ⇒ 必须同源）
        assert it["identity_state"] == it["readiness"]["detail"]["identity_state"]


def test_unknown_filters_are_rejected_not_silently_empty(db_session):
    """未知取值要**报错**，不能静默返回空 —— 否则"我筛错了"与"确实没有"长得一样。"""
    from app.services import retrieval

    with pytest.raises(ValueError):
        retrieval.search_assets(db_session, identity_state="NOPE")
    with pytest.raises(ValueError):
        retrieval.search_assets(db_session, rights_scope="nope")


def test_pagination_total_is_the_filtered_count(db_session):
    from app.services import retrieval

    _ready_asset(db_session, _tmpdir())
    _ready_asset(db_session, _tmpdir())
    _asset(db_session, rights="reference", filename="ref.mp4")

    data = retrieval.search_assets(db_session, production_ready=True, page=1, page_size=1)
    assert data["total"] == 2            # total 是被过滤后的总数
    assert len(data["items"]) == 1      # 但只回一页


# ============================================================ E. 镜头就绪判定
def test_ready_shot_passes_all(db_session):
    from app.services import asset_index as ai

    asset = _asset(db_session)
    shot = _shot(db_session, asset, status="READY")
    decision = ai.check_shots_for_production(db_session, [shot.id])
    assert decision.ok is True
    assert decision.detail["checked"] == 1


def test_excluded_shot_is_blocked(db_session):
    from app.services import asset_index as ai

    asset = _asset(db_session)
    shot = _shot(db_session, asset, status="EXCLUDED")
    decision = ai.check_shots_for_production(db_session, [shot.id])
    assert decision.ok is False
    assert decision.code == "SHOT_EXCLUDED"
    assert decision.offending == (shot.id,)


def test_needs_review_shot_is_blocked(db_session):
    from app.services import asset_index as ai

    asset = _asset(db_session)
    shot = _shot(db_session, asset, status="NEEDS_REVIEW")
    decision = ai.check_shots_for_production(db_session, [shot.id])
    assert decision.ok is False
    assert decision.code == "SHOT_NOT_READY"


def test_missing_shot_is_blocked_not_skipped(db_session):
    """不存在的镜头**不能**被当成"没用到"跳过 —— 否则"我引用了一条已删镜头"
    会静默变成"没问题"。
    """
    from app.services import asset_index as ai

    decision = ai.check_shots_for_production(db_session, ["no-such-shot"])
    assert decision.ok is False
    assert decision.code == "SHOT_NOT_FOUND"


def test_priority_missing_then_excluded_then_not_ready(db_session):
    """三类同时出现时，按**固定优先级**报第一类（可预期 > 各自为政）。"""
    from app.services import asset_index as ai

    asset = _asset(db_session)
    excluded = _shot(db_session, asset, status="EXCLUDED")
    pending = _shot(db_session, asset, status="NEEDS_REVIEW")

    first = ai.check_shots_for_production(db_session, ["ghost", excluded.id, pending.id])
    assert first.code == "SHOT_NOT_FOUND"

    second = ai.check_shots_for_production(db_session, [excluded.id, pending.id])
    assert second.code == "SHOT_EXCLUDED"

    third = ai.check_shots_for_production(db_session, [pending.id])
    assert third.code == "SHOT_NOT_READY"


def test_empty_shot_ids_ok(db_session):
    from app.services import asset_index as ai

    assert ai.check_shots_for_production(db_session, []).ok is True


# ============================================================ F. 门控步骤 8.7
def _gate(db, src, *, shot_ids):
    from app.services import source_eligibility as eligibility

    product, variant, reader = make_ready_product(db, src)
    return eligibility.evaluate(
        db, reader, product, checkpoint="FINAL_CONFIRM", variant=variant,
        used_shot_ids=shot_ids)


def test_gate_blocks_excluded_shot(db_session, source):
    src = source(products=[{"id": "src-001", "batch_id": "B1",
                            "product_name": "银色项链", "status": "FULLY_APPROVED",
                            "missing_dims": "[]", "price": 29.9}])
    asset = _asset(db_session)
    shot = _shot(db_session, asset, status="EXCLUDED")

    result = _gate(db_session, src, shot_ids=[shot.id])
    assert result.allowed is False
    assert result.reason_code == "SHOT_EXCLUDED"
    assert result.detail["offending_shot_ids"] == [shot.id]


def test_gate_blocks_needs_review_shot(db_session, source):
    src = source(products=[{"id": "src-001", "batch_id": "B1",
                            "product_name": "银色项链", "status": "FULLY_APPROVED",
                            "missing_dims": "[]", "price": 29.9}])
    asset = _asset(db_session)
    shot = _shot(db_session, asset, status="NEEDS_REVIEW")

    result = _gate(db_session, src, shot_ids=[shot.id])
    assert result.allowed is False
    assert result.reason_code == "SHOT_NOT_READY"


def test_gate_allows_ready_shot_and_records_it(db_session, source):
    src = source(products=[{"id": "src-001", "batch_id": "B1",
                            "product_name": "银色项链", "status": "FULLY_APPROVED",
                            "missing_dims": "[]", "price": 29.9}])
    asset = _asset(db_session)
    shot = _shot(db_session, asset, status="READY")

    result = _gate(db_session, src, shot_ids=[shot.id])
    assert result.allowed is True
    assert result.detail["checked_shot_ids"] == [shot.id]
    assert result.detail["checked_shot_count"] == 1


def test_gate_without_shot_ids_keeps_previous_behaviour(db_session, source):
    """向后兼容：不传 `used_shot_ids` ⇒ 与接线前完全一致（放行、且不留 shot 字段）。"""
    src = source(products=[{"id": "src-001", "batch_id": "B1",
                            "product_name": "银色项链", "status": "FULLY_APPROVED",
                            "missing_dims": "[]", "price": 29.9}])
    result = _gate(db_session, src, shot_ids=[])
    assert result.allowed is True
    assert "checked_shot_ids" not in result.detail
    assert "offending_shot_ids" not in result.detail


# ============================================================ G. HTTP
def test_http_list_assets_carries_readiness(client, tmp_path):
    with client:
        from app.database import SessionLocal

        with SessionLocal() as db:
            _ready_asset(db, tmp_path)
            _asset(db, rights="reference", filename="ref.mp4")

        body = client.get("/api/assets").json()["data"]
        assert body["total"] == 2
        assert all("readiness" in it and "production_ready" in it
                   for it in body["items"])

        only_ready = client.get("/api/assets",
                                params={"production_ready": True}).json()["data"]
        assert only_ready["total"] == 1
        assert only_ready["items"][0]["production_ready"] is True


def test_http_invalid_filter_returns_400(client):
    with client:
        resp = client.get("/api/assets", params={"identity_state": "NOPE"})
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "INVALID_FILTER"


def test_http_eligibility_check_honours_used_shot_ids(client, wired):
    wired(products=[{"id": "src-001", "batch_id": "B1",
                     "product_name": "银色项链", "status": "FULLY_APPROVED",
                     "missing_dims": "[]", "price": 29.9}])
    assert client.post("/api/v1/selection/sync").json()["status"] == "SUCCESS"
    product_id = client.post("/api/v1/products", json={"name": "银色项链"}).json()[
        "product"]["id"]
    client.post(f"/api/v1/products/{product_id}/link-source",
                json={"source_record_id": "src-001"})
    variant_id = client.post(
        f"/api/v1/products/{product_id}/variants",
        json={"variant_key": "链长=45cm"}).json()["variant"]["id"]
    client.post(f"/api/v1/variants/{variant_id}/arrival",
                json={"arrival_state": "ARRIVED", "confirmed_by": "店主张三"})

    from app.database import SessionLocal

    with SessionLocal() as db:
        asset = _asset(db)
        shot = _shot(db, asset, status="EXCLUDED")
        shot_id = shot.id

    resp = client.post("/api/v1/eligibility/check", json={
        "product_id": product_id, "variant_id": variant_id,
        "checkpoint": "FINAL_CONFIRM", "used_shot_ids": [shot_id]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["allowed"] is False           # 200 不代表放行
    assert body["reason_code"] == "SHOT_EXCLUDED"
