"""P5 批次 2：素材身份与来源（契约 §3 / 主 PRD §9 / 实施手册 P5.2 / T21）。

本文件刻意分两层，两层缺一不可：

- **服务层**：直接调 ``app.services.asset_index``（纯库，无 HTTP、无媒体）；
- **HTTP 层**：走 ``POST /api/assets/upload``，并用**本机 ffmpeg 造的真实短片**，
  **不打桩** —— 上传路径必须真的经过 ffprobe / 抽帧 / 自动打标。
  如果在这里把 ``auto_tag`` 打桩掉，"去重生效"就可能是"路径根本没跑到那一步"
  的假象（本项目在 P4 已经栽过一次：断言在错处通过）。

⚠️ 上传接口在此批次之前**零用例覆盖** —— 这一点写进报告，别把它说成"原有保障"。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.models import Asset, AssetProduct

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

_P5_TABLES = ("asset_products", "assets")


# ------------------------------------------------------------------ 夹具
@pytest.fixture(autouse=True)
def clean_p5_tables():
    """每个用例前后清空素材与身份绑定，并清掉临时媒体目录里的文件。"""
    from app.database import engine

    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    config.THUMB_DIR.mkdir(parents=True, exist_ok=True)

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P5_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')
        for directory in (config.MEDIA_DIR, config.THUMB_DIR):
            for item in directory.glob("*"):
                if item.is_file():
                    item.unlink(missing_ok=True)

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def make_clip(tmp_path_factory):
    """用本机 ffmpeg 造**真实**短片（9:16，带音轨）。

    ``color``/``duration`` 不同 ⇒ 字节不同 ⇒ 内容哈希不同，正好用来区分
    "同一份内容"与"另一份内容"。
    """
    base = tmp_path_factory.mktemp("p5-media")

    def _make(name: str, *, color: str = "black", duration: float = 1.0) -> Path:
        dest = base / name
        cmd = [
            config.FFMPEG_BIN, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=360x640:d={duration}:r=30",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(dest),
        ]
        proc = subprocess.run(cmd, capture_output=True)
        assert proc.returncode == 0, (
            "造测试短片失败（{}）：{}".format(
                name, proc.stderr.decode("utf-8", "replace")[-800:]))
        return dest

    return _make


def _make_product_variant(db, *, name: str = "银色项链", key: str = "链长=45cm"):
    from app.services import product_catalog as catalog

    product, _ = catalog.create_product(db, name=name)
    variant = catalog.create_variant(db, product=product, variant_key=key)
    db.commit()
    return product, variant


def _make_asset(db, *, rights_scope: str | None = "self_shot",
                content_hash: str | None = None, filename: str = "a.mp4") -> Asset:
    asset = Asset(filename=filename, file_path=f"D:/not/here/{filename}",
                  status="ready", rights_scope=rights_scope,
                  content_hash=content_hash)
    db.add(asset)
    db.commit()
    return asset


def _upload(client, path: Path, **form):
    with open(path, "rb") as fh:
        return client.post("/api/assets/upload",
                           files={"file": (path.name, fh, "video/mp4")},
                           data=form)


# ============================================================ 服务层：内容哈希
def test_content_hash_is_content_addressed(make_clip, tmp_path):
    """T21「相同 hash 不重复占用」的前提：哈希只认内容，不认路径/文件名。"""
    from app.services import asset_index

    src = make_clip("same.mp4", color="black")
    copy = tmp_path / "renamed-and-moved.mp4"
    copy.write_bytes(src.read_bytes())

    assert asset_index.compute_content_hash(src) == asset_index.compute_content_hash(copy)


def test_content_hash_differs_for_different_content(make_clip):
    from app.services import asset_index

    a = make_clip("h-a.mp4", color="black")
    b = make_clip("h-b.mp4", color="white")

    assert asset_index.compute_content_hash(a) != asset_index.compute_content_hash(b)


def test_find_by_content_hash_returns_none_for_blank(db_session):
    from app.services import asset_index

    assert asset_index.find_by_content_hash(db_session, "") is None
    assert asset_index.find_by_content_hash(db_session, None) is None


# ============================================================ 服务层：身份绑定
def test_asset_identity_starts_unassigned(db_session):
    from app.services import asset_index

    asset = _make_asset(db_session)
    assert asset_index.identity_state(db_session, asset.id) == asset_index.IDENTITY_UNASSIGNED
    assert asset_index.list_bindings(db_session, asset.id) == []


def test_declare_candidates_records_candidate_not_confirmed(db_session):
    """契约 §11 的"身份候选"：**有人指认 ≠ 已确认**（主 PRD §9「不靠视觉自动确认身份」）。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session)

    rows = asset_index.declare_candidates(db_session, asset=asset,
                                          variant_ids=[variant.id])
    db_session.commit()

    assert len(rows) == 1
    assert rows[0].identity_status == asset_index.IDENTITY_CANDIDATE
    assert rows[0].confirmed_by is None
    assert asset_index.identity_state(db_session, asset.id) == asset_index.IDENTITY_CANDIDATE


def test_declare_candidates_is_idempotent_and_merges_evidence(db_session):
    """重复声明是**更新**而不是新增行；证据要**具名合并**，不能整段覆盖。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session)

    asset_index.declare_candidates(db_session, asset=asset, variant_ids=[variant.id],
                                   evidence={"first": 1})
    asset_index.declare_candidates(db_session, asset=asset, variant_ids=[variant.id],
                                   evidence={"second": 2})
    db_session.commit()

    rows = db_session.query(AssetProduct).filter(AssetProduct.asset_id == asset.id).all()
    assert len(rows) == 1
    assert rows[0].evidence == {"first": 1, "second": 2}


def test_declare_candidates_rejects_unknown_variant(db_session):
    """规格不存在要**报错**，不能静默丢弃 —— 静默丢弃会让"我选了"和"没记上"长得一样。"""
    from app.services import asset_index

    asset = _make_asset(db_session)
    with pytest.raises(asset_index.AssetIndexError) as exc:
        asset_index.declare_candidates(db_session, asset=asset,
                                       variant_ids=["no-such-variant"])
    assert exc.value.code == "UNKNOWN_VARIANT"


def test_confirm_requires_confirmer_name(db_session):
    """与 `product_catalog.confirm_arrival` 同口径：没有确认人的确认无法复盘。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session)

    with pytest.raises(asset_index.AssetIndexError) as exc:
        asset_index.confirm_binding(db_session, asset=asset, variant_id=variant.id,
                                    confirmed_by="   ")
    assert exc.value.code == "CONFIRMER_REQUIRED"


def test_confirm_then_state_is_confirmed(db_session):
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session)

    row = asset_index.confirm_binding(db_session, asset=asset, variant_id=variant.id,
                                      confirmed_by="店主张三")
    db_session.commit()

    assert row.identity_status == asset_index.IDENTITY_CONFIRMED
    assert row.confirmed_by == "店主张三"
    assert asset_index.identity_state(db_session, asset.id) == asset_index.IDENTITY_CONFIRMED


def test_later_candidate_declaration_does_not_downgrade_confirmed(db_session):
    """一次重复导入**不该**抹掉人已经做过的确认（不降级）。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session)

    asset_index.confirm_binding(db_session, asset=asset, variant_id=variant.id,
                                confirmed_by="店主张三")
    asset_index.declare_candidates(db_session, asset=asset, variant_ids=[variant.id])
    db_session.commit()

    assert asset_index.identity_state(db_session, asset.id) == asset_index.IDENTITY_CONFIRMED


def test_one_asset_binds_multiple_variants(db_session):
    """契约 §3「多对多，单镜头允许明确多商品」+ T21「多商品有显式标签」。

    单值列表达不了这个 —— 这正是当初不把 variant_id 加到 assets 上的理由。
    """
    from app.services import asset_index

    product, v1 = _make_product_variant(db_session, key="链长=45cm")
    from app.services import product_catalog as catalog

    v2 = catalog.create_variant(db_session, product=product, variant_key="链长=60cm")
    asset = _make_asset(db_session)

    asset_index.confirm_binding(db_session, asset=asset, variant_id=v1.id,
                                confirmed_by="店主张三")
    asset_index.confirm_binding(db_session, asset=asset, variant_id=v2.id,
                                confirmed_by="店主张三")
    db_session.commit()

    bindings = asset_index.list_bindings(db_session, asset.id)
    assert sorted(b["variant_key"] for b in bindings) == ["链长=45cm", "链长=60cm"]
    assert all(b["product_id"] == product.id for b in bindings)


def test_unbind_removes_binding_and_reports_whether_removed(db_session):
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session)
    asset_index.declare_candidates(db_session, asset=asset, variant_ids=[variant.id])
    db_session.commit()

    assert asset_index.unbind_binding(db_session, asset=asset, variant_id=variant.id) is True
    db_session.commit()
    assert asset_index.identity_state(db_session, asset.id) == asset_index.IDENTITY_UNASSIGNED
    # 再删一次：false，而不是抛错
    assert asset_index.unbind_binding(db_session, asset=asset, variant_id=variant.id) is False


# ============================================================ 服务层：生产可用性
def test_gate_passes_for_confirmed_self_shot(db_session):
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session, rights_scope="self_shot")
    asset_index.confirm_binding(db_session, asset=asset, variant_id=variant.id,
                                confirmed_by="店主张三")
    db_session.commit()

    decision = asset_index.check_assets_for_production(db_session, [asset.id])
    assert decision.ok, decision.as_dict()
    assert decision.detail["assets"][str(asset.id)]["identity_state"] == "CONFIRMED"


def test_gate_blocks_reference_asset(db_session):
    """主 PRD §9「reference绝不进入生产候选」/ T21「reference 永不作为生产素材」。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session, rights_scope="reference")
    asset_index.confirm_binding(db_session, asset=asset, variant_id=variant.id,
                                confirmed_by="店主张三")
    db_session.commit()

    decision = asset_index.check_assets_for_production(db_session, [asset.id])
    assert not decision.ok
    assert decision.code == "REFERENCE_ASSET_IN_PRODUCTION"


def test_gate_blocks_asset_without_rights_scope(db_session):
    """NULL 用途 = 未确认，**不是**"默认可生产"（与"未知记 null 不记 0"同族）。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session, rights_scope=None)
    asset_index.confirm_binding(db_session, asset=asset, variant_id=variant.id,
                                confirmed_by="店主张三")
    db_session.commit()

    decision = asset_index.check_assets_for_production(db_session, [asset.id])
    assert not decision.ok
    assert decision.code == "ASSET_RIGHTS_UNCONFIRMED"


def test_gate_blocks_unconfirmed_identity(db_session):
    """T21「未知商品需人工确认」：只有候选、没有确认 ⇒ 不得进生产候选。"""
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    asset = _make_asset(db_session, rights_scope="self_shot")
    asset_index.declare_candidates(db_session, asset=asset, variant_ids=[variant.id])
    db_session.commit()

    decision = asset_index.check_assets_for_production(db_session, [asset.id])
    assert not decision.ok
    assert decision.code == "ASSET_IDENTITY_UNCONFIRMED"


def test_gate_blocks_missing_asset_instead_of_skipping_it(db_session):
    """凭空消失的素材**不能跳过** —— 跳过等于把它当成"没用到"。"""
    from app.services import asset_index

    decision = asset_index.check_assets_for_production(db_session, [987654])
    assert not decision.ok
    assert decision.code == "ASSET_NOT_FOUND"
    assert decision.offending == ("987654",)


def test_gate_with_no_assets_is_ok(db_session):
    """空集 ⇒ ok（向后兼容：不传 used_asset_ids 时不改变任何行为）。"""
    from app.services import asset_index

    decision = asset_index.check_assets_for_production(db_session, [None, ""])
    assert decision.ok
    assert decision.detail["checked"] == 0


def test_validate_rights_scope_keeps_null_and_rejects_unknown():
    from app.services import asset_index

    assert asset_index.validate_rights_scope(None) is None
    assert asset_index.validate_rights_scope("  ") is None
    assert asset_index.validate_rights_scope("licensed") == "licensed"
    with pytest.raises(asset_index.AssetIndexError) as exc:
        asset_index.validate_rights_scope("borrowed")
    assert exc.value.code == "UNKNOWN_RIGHTS_SCOPE"


# ============================================================ HTTP 层：上传
def test_upload_confirms_it_went_through_the_real_media_path(client, make_clip):
    """先证明这条路径**真的**跑了媒体链路 —— 否则下面的断言可能只是空转。"""
    clip = make_clip("real.mp4")
    resp = _upload(client, clip)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["deduplicated"] is False
    # ffprobe 的真结果：9:16 / 360x640 / 有音轨
    assert data["asset"]["aspect_ratio"] == "9:16"
    assert (data["asset"]["width"], data["asset"]["height"]) == (360, 640)
    assert data["asset"]["has_audio"] is True
    # 自动打标也真的跑了（不是被跳过）
    assert data["auto_tag"] is not None
    assert data["asset"]["status"] == "auto_tagged"


def test_upload_records_content_hash_and_identity_candidate(client, make_clip, db_session):
    from app.services import asset_index

    _, variant = _make_product_variant(db_session)
    clip = make_clip("cand.mp4")
    resp = _upload(client, clip, variant_ids=[variant.id], rights_scope="self_shot")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]

    assert data["identity_state"] == asset_index.IDENTITY_CANDIDATE
    assert [b["variant_id"] for b in data["bindings"]] == [variant.id]
    assert data["asset"]["content_hash"] == asset_index.compute_content_hash(clip)


def test_upload_without_variant_ids_leaves_identity_unassigned(client, make_clip):
    clip = make_clip("unassigned.mp4")
    resp = _upload(client, clip)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["identity_state"] == "UNASSIGNED"
    assert data["bindings"] == []


def test_upload_omitting_rights_scope_stores_null_not_self_shot(client, make_clip):
    """**不替业主声明权利**：留空就是 NULL（用途未确认），不是默认 self_shot。"""
    clip = make_clip("norights.mp4")
    resp = _upload(client, clip)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["asset"]["rights_scope"] is None


def test_upload_rejects_unknown_rights_scope(client, make_clip):
    """参数错误必须**在落盘之前**抛出 —— 否则会留下"接口报 400、素材却在库/盘上"。"""
    from app.database import SessionLocal

    clip = make_clip("badrights.mp4")
    resp = _upload(client, clip, rights_scope="borrowed")
    assert resp.status_code == 400
    assert "UNKNOWN_RIGHTS_SCOPE" in resp.text
    with SessionLocal() as db:
        assert db.query(Asset).count() == 0
    assert [p for p in config.MEDIA_DIR.glob("*") if p.is_file()] == []


def test_upload_rejects_unparseable_shot_at(client, make_clip):
    clip = make_clip("badshot.mp4")
    resp = _upload(client, clip, shot_at="上个月")
    assert resp.status_code == 400


def test_upload_accepts_iso_shot_at(client, make_clip):
    clip = make_clip("shotat.mp4")
    resp = _upload(client, clip, shot_at="2026-10-01T09:30:00")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["asset"]["shot_at"].startswith("2026-10-01T09:30:00")


def test_upload_rejects_unknown_variant(client, make_clip):
    """规格不存在 ⇒ 400，且**不留半截状态**（先校验后写盘）。"""
    from app.database import SessionLocal

    clip = make_clip("badvariant.mp4")
    resp = _upload(client, clip, variant_ids=["no-such-variant"])
    assert resp.status_code == 400
    assert "UNKNOWN_VARIANT" in resp.text
    with SessionLocal() as db:
        assert db.query(Asset).count() == 0
    assert [p for p in config.MEDIA_DIR.glob("*") if p.is_file()] == []


def test_second_upload_of_same_bytes_is_deduplicated(client, make_clip):
    """T21「相同 hash 不重复占用」：**行不增、盘上文件不增**，但业务引用照记。"""
    clip = make_clip("dup.mp4")

    first = _upload(client, clip, rights_scope="self_shot")
    assert first.status_code == 200, first.text
    first_data = first.json()["data"]
    files_after_first = sorted(p.name for p in config.MEDIA_DIR.glob("*") if p.is_file())

    second = _upload(client, clip, rights_scope="self_shot")
    assert second.status_code == 200, second.text
    second_data = second.json()["data"]

    assert second_data["deduplicated"] is True
    assert second_data["asset"]["id"] == first_data["asset"]["id"]
    assert second_data["deduplicated_against_hash"] == first_data["asset"]["content_hash"]
    files_after_second = sorted(p.name for p in config.MEDIA_DIR.glob("*") if p.is_file())
    assert files_after_second == files_after_first, "重复导入不得多占一份文件"

    from app.database import SessionLocal
    with SessionLocal() as db:
        assert db.query(Asset).count() == 1


def test_second_upload_still_registers_a_new_business_reference(client, make_clip, db_session):
    """主 PRD §9「原文件可有多个业务引用」：原片只一份，引用可以多一条。"""
    from app.services import product_catalog as catalog

    product, v1 = _make_product_variant(db_session, key="链长=45cm")
    v2 = catalog.create_variant(db_session, product=product, variant_key="链长=60cm")
    db_session.commit()

    clip = make_clip("refs.mp4")
    first = _upload(client, clip, variant_ids=[v1.id], rights_scope="self_shot")
    assert first.status_code == 200, first.text

    second = _upload(client, clip, variant_ids=[v2.id], rights_scope="self_shot")
    assert second.status_code == 200, second.text
    data = second.json()["data"]

    assert data["deduplicated"] is True
    assert sorted(b["variant_key"] for b in data["bindings"]) == ["链长=45cm", "链长=60cm"]


# ============================================================ HTTP 层：身份接口
def test_identity_endpoints_confirm_and_read_back(client, make_clip, db_session):
    _, variant = _make_product_variant(db_session)
    clip = make_clip("confirm.mp4")
    uploaded = _upload(client, clip, variant_ids=[variant.id], rights_scope="self_shot")
    asset_id = uploaded.json()["data"]["asset"]["id"]

    # 确认缺 confirmed_by ⇒ 400（不能"确认"了却不知道谁确认的）
    bad = client.patch(f"/api/v1/assets/{asset_id}/identity",
                       json={"variant_ids": [variant.id], "identity_status": "CONFIRMED"})
    assert bad.status_code == 400

    ok = client.patch(f"/api/v1/assets/{asset_id}/identity",
                      json={"variant_ids": [variant.id], "identity_status": "CONFIRMED",
                            "confirmed_by": "店主张三"})
    assert ok.status_code == 200, ok.text

    read = client.get(f"/api/v1/assets/{asset_id}/identity").json()["data"]
    assert read["identity_state"] == "CONFIRMED"
    assert read["bindings"][0]["confirmed_by"] == "店主张三"
    assert read["rights_scope"] == "self_shot"


def test_identity_endpoint_delete_unbinds(client, make_clip, db_session):
    _, variant = _make_product_variant(db_session)
    clip = make_clip("unbind.mp4")
    asset_id = _upload(client, clip, variant_ids=[variant.id],
                       rights_scope="self_shot").json()["data"]["asset"]["id"]

    resp = client.delete(f"/api/v1/assets/{asset_id}/identity/{variant.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["removed"] is True
    assert resp.json()["data"]["identity_state"] == "UNASSIGNED"


def test_identity_endpoints_404_for_missing_asset(client):
    assert client.get("/api/v1/assets/424242/identity").status_code == 404
