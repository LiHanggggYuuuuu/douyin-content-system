"""P5 批次 5：任务书镜头进度（实施手册 §9 **P5.1 第 4 条** / **P5.2 第 4 条**）。

规格原文逐条对应本文件哪一组：

| 规格原文 | 本文件 |
|---|---|
| P5.1 第 4 条「拆分必拍与可替换镜头」 | ``test_required_and_replaceable_shots_both_checkable`` |
| P5.1 第 4 条「**店主可勾选**……**已拍、待补拍**」 | ``test_set_shot_state_creates_row`` / ``test_get_brief_exposes_progress_and_merged_shot_list`` |
| P5.1 第 4 条「……**到货**」 | ``test_arrival_stays_on_the_product_not_duplicated_here`` |
| P5.2 第 4 条「UI 提供**补拍原因**」 | ``test_reshoot_reason_is_recorded_and_cleared`` / ``test_p5_2_reshoot_reason_round_trips_through_api`` |
| P5.2 第 4 条「**一键回到对应任务书条目**」 | ``test_every_shot_entry_is_addressable_by_seq`` |

⚠️ 本批是**清单外的写动作**（契约 §11 没有这一行）。它的三条存在理由写在迁移
``p5a1s0s0e0t4`` 的文件头；本文件用 ``test_progress_does_not_touch_body_or_hash``
把其中最关键的一条（**没有业务副作用**）钉死。

三层：纯函数（``merge_shot_progress``）、服务层（``content_brief``）、HTTP 层，
外加 DB 级约束（直接写库，证明约束真的在库里而不只在服务层 if）。
**全部不打桩**。
"""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.models import (ContentBrief, ContentBriefShotState, TemplateFamily,
                        TemplateVersion)

from app.services import content_brief as cb
from app.services import product_catalog as catalog

from p22_fixtures import _ensure_schema, db_session  # noqa: F401


# ⚠️ 子表必须排在父表**之前**：progress 有指向 content_briefs 的外键
_P5_TABLES = ("content_brief_shot_states", "content_briefs",
              "product_fact_versions", "product_variants", "content_products",
              "template_versions", "template_families")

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


def _make_brief(db, *, arrival: str = "ARRIVED"):
    """造一个「商品 + 规格 + 事实 + 任务书」，返回 ``(brief, variant)``。

    4 段默认骨架 ⇒ ``body.shot_list`` 有 ``seq = 1..4``。
    """
    product, _ = catalog.create_product(db, name="示例项链")
    variant = catalog.create_variant(db, product=product, variant_key="45cm")
    catalog.create_fact_version(db, variant=variant, facts=_FULL_FACTS,
                                unknowns=[], approve=True, approved_by="店主")
    if arrival:
        catalog.confirm_arrival(db, variant, arrival_state=arrival,
                                confirmed_by="店主")
    db.commit()
    out = cb.generate_brief(db, variants=[variant.id], objective="日常通勤")
    db.commit()
    return out["brief"], variant


# ------------------------------------------------- A. 纯函数 merge_shot_progress
def test_merge_puts_initial_state_when_no_progress(db_session):
    brief, _ = _make_brief(db_session)
    merged = cb.merge_shot_progress(brief.body, [])
    assert len(merged) == len(brief.body["shot_list"]) == 4
    for shot in merged:
        assert shot["shoot_state"] == cb.SHOOT_NOT_STARTED
        assert shot["reshoot_reason"] is None
        assert shot["shoot_version"] == 0
        assert shot["shoot_updated_by"] is None
        # 到货是**派生**读（真值在商品/规格上），这里是带出来给 UI 用的
        assert shot["arrival_state"] == "ARRIVED"


def test_merge_overlays_progress_row(db_session):
    brief, _ = _make_brief(db_session)
    cb.set_shot_state(db_session, brief=brief, seq=2, shoot_state=cb.SHOOT_DONE,
                      updated_by="店主")
    db_session.commit()
    states = cb.list_shot_states(db_session, brief.id)
    merged = {s["seq"]: s for s in cb.merge_shot_progress(brief.body, states)}
    assert merged[2]["shoot_state"] == cb.SHOOT_DONE
    assert merged[2]["shoot_version"] == 1
    assert merged[2]["shoot_updated_by"] == "店主"
    assert merged[1]["shoot_state"] == cb.SHOOT_NOT_STARTED  # 别的镜头不受影响


def test_merge_does_not_mutate_input(db_session):
    brief, _ = _make_brief(db_session)
    before = json.dumps(brief.body, sort_keys=True, ensure_ascii=False)
    cb.merge_shot_progress(brief.body, [])
    after = json.dumps(brief.body, sort_keys=True, ensure_ascii=False)
    assert before == after, "merge 必须是纯函数，不能改入参"


# --------------------------------------------------- B. 服务层 set_shot_state
def test_set_shot_state_creates_row(db_session):
    brief, _ = _make_brief(db_session)
    row = cb.set_shot_state(db_session, brief=brief, seq=1,
                            shoot_state=cb.SHOOT_DONE, updated_by="店主")
    db_session.commit()
    assert row.seq == 1 and row.shoot_state == cb.SHOOT_DONE
    assert row.version == 1  # 首次记进度
    assert len(cb.list_shot_states(db_session, brief.id)) == 1


def test_set_shot_state_bumps_version(db_session):
    brief, _ = _make_brief(db_session)
    cb.set_shot_state(db_session, brief=brief, seq=1, shoot_state=cb.SHOOT_DONE,
                      updated_by="店主")
    row = cb.set_shot_state(db_session, brief=brief, seq=1,
                            shoot_state=cb.SHOOT_NEEDS_RESHOOT,
                            updated_by="店主", reshoot_reason="反光看不清扣合")
    db_session.commit()
    assert row.version == 2
    assert row.shoot_state == cb.SHOOT_NEEDS_RESHOOT
    assert row.reshoot_reason == "反光看不清扣合"
    # 还是同一行（同 (brief_id, seq) 唯一）
    assert len(cb.list_shot_states(db_session, brief.id)) == 1


def test_seq_out_of_range_is_rejected(db_session):
    brief, _ = _make_brief(db_session)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.set_shot_state(db_session, brief=brief, seq=99,
                          shoot_state=cb.SHOOT_DONE, updated_by="店主")
    assert exc.value.code == "SHOT_SEQ_NOT_FOUND"
    # 零号也不行（seq 从 1 起）
    with pytest.raises(cb.ContentBriefError) as exc0:
        cb.set_shot_state(db_session, brief=brief, seq=0,
                          shoot_state=cb.SHOOT_DONE, updated_by="店主")
    assert exc0.value.code == "SHOT_SEQ_NOT_FOUND"


def test_unknown_state_is_rejected(db_session):
    brief, _ = _make_brief(db_session)
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.set_shot_state(db_session, brief=brief, seq=1,
                          shoot_state="WAT", updated_by="店主")
    assert exc.value.code == "UNKNOWN_SHOOT_STATE"


def test_actor_is_required(db_session):
    brief, _ = _make_brief(db_session)
    for bad in ("", "   ", None):
        with pytest.raises(cb.ContentBriefError) as exc:
            cb.set_shot_state(db_session, brief=brief, seq=1,
                              shoot_state=cb.SHOOT_DONE, updated_by=bad)
        assert exc.value.code == "SHOOT_ACTOR_REQUIRED"


def test_brief_without_shot_list_is_rejected(db_session):
    brief, _ = _make_brief(db_session)
    brief.body = {"shot_list": []}
    db_session.commit()
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.set_shot_state(db_session, brief=brief, seq=1,
                          shoot_state=cb.SHOOT_DONE, updated_by="店主")
    assert exc.value.code == "BRIEF_HAS_NO_SHOT_LIST"


def test_optimistic_lock_conflict_does_not_overwrite(db_session):
    brief, _ = _make_brief(db_session)
    cb.set_shot_state(db_session, brief=brief, seq=1, shoot_state=cb.SHOOT_DONE,
                      updated_by="甲")
    db_session.commit()
    # 乙拿着"还没有进度"的旧认知来提交 ⇒ 冲突，**不覆盖**甲
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.set_shot_state(db_session, brief=brief, seq=1,
                          shoot_state=cb.SHOOT_NEEDS_RESHOOT, updated_by="乙",
                          expected_version=0)
    assert exc.value.code == "SHOT_STATE_VERSION_CONFLICT"
    db_session.rollback()
    row = cb.list_shot_states(db_session, brief.id)[0]
    assert row.shoot_state == cb.SHOOT_DONE and row.updated_by == "甲"


def test_expected_version_zero_means_unset(db_session):
    brief, _ = _make_brief(db_session)
    # 首次：expected_version=0 = "我认为还没记过" ⇒ 允许
    row = cb.set_shot_state(db_session, brief=brief, seq=1,
                            shoot_state=cb.SHOOT_DONE, updated_by="店主",
                            expected_version=0)
    db_session.commit()
    assert row.version == 1
    # 再传 0 就不符了（当前是 1）
    with pytest.raises(cb.ContentBriefError) as exc:
        cb.set_shot_state(db_session, brief=brief, seq=1,
                          shoot_state=cb.SHOOT_DONE, updated_by="店主",
                          expected_version=0)
    assert exc.value.code == "SHOT_STATE_VERSION_CONFLICT"


def test_reshoot_reason_is_recorded_and_cleared(db_session):
    """补拍原因属于**当前状态**：勾回已拍且不带原因 = 清空（不是永久备注）。"""
    brief, _ = _make_brief(db_session)
    cb.set_shot_state(db_session, brief=brief, seq=1,
                      shoot_state=cb.SHOOT_NEEDS_RESHOOT, updated_by="店主",
                      reshoot_reason="手抖模糊")
    db_session.commit()
    assert cb.list_shot_states(db_session, brief.id)[0].reshoot_reason == "手抖模糊"
    row = cb.set_shot_state(db_session, brief=brief, seq=1,
                            shoot_state=cb.SHOOT_DONE, updated_by="店主")
    db_session.commit()
    assert row.reshoot_reason is None


def test_p5_2_reshoot_reason_round_trips_through_api(client, db_session):
    brief, _ = _make_brief(db_session)
    res = client.patch(f"/api/v1/briefs/{brief.id}/shots/3", json={
        "shoot_state": "NEEDS_RESHOOT", "updated_by": "店主",
        "reshoot_reason": "扣合处没拍清"})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["shot"]["reshoot_reason"] == "扣合处没拍清"
    got = client.get(f"/api/v1/briefs/{brief.id}").json()["data"]
    row = [p for p in got["brief"]["shot_progress"] if p["seq"] == 3][0]
    assert row["reshoot_reason"] == "扣合处没拍清"


# ------------------------------------------------------- C. 关键不变量
def test_progress_does_not_touch_body_or_hash(db_session):
    """**这是本批存在的核心论证**：进度没有业务副作用。

    勾选前后：``body`` 逐字节相同、``body_hash`` 不变、``brief.version`` 不变、
    ``brief.updated_at`` 不变（勾一次不该变成"生成了一份新任务书"）。
    """
    brief, _ = _make_brief(db_session)
    body_before = json.dumps(brief.body, sort_keys=True, ensure_ascii=False)
    hash_before, ver_before = brief.body_hash, brief.version
    at_before = brief.updated_at
    cb.set_shot_state(db_session, brief=brief, seq=1, shoot_state=cb.SHOOT_DONE,
                      updated_by="店主")
    db_session.commit()
    db_session.refresh(brief)
    assert json.dumps(brief.body, sort_keys=True,
                      ensure_ascii=False) == body_before
    assert brief.body_hash == hash_before
    assert brief.version == ver_before
    assert brief.updated_at == at_before


def test_arrival_stays_on_the_product_not_duplicated_here(db_session):
    """到货是商品/规格属性：进度表**不携带**它，只读时**现场派生**。"""
    brief, variant = _make_brief(db_session, arrival="ARRIVED")
    cols = set(ContentBriefShotState.__table__.columns.keys())
    assert "arrival_state" not in cols and "arrived" not in cols
    view = cb.brief_view(db_session, brief)
    assert {s["arrival_state"] for s in view["shot_list"]} == {"ARRIVED"}
    # 正文里那份是**生成时刻的快照**，不会随商品变化（正文不可变）
    assert {p["arrival_state"] for p in brief.body["products"]} == {"ARRIVED"}
    # 走**既有链路**改到货 ⇒ 视图派生的值随之变化，进度表一个字没动
    catalog.confirm_arrival(db_session, variant, arrival_state="NOT_ARRIVED",
                            confirmed_by="店主")
    db_session.commit()
    view2 = cb.brief_view(db_session, brief)
    assert {s["arrival_state"] for s in view2["shot_list"]} == {"NOT_ARRIVED"}
    assert len(cb.list_shot_states(db_session, brief.id)) == 0
    assert cb._sha256(brief.body) == brief.body_hash  # 正文一个字没动


def test_every_shot_entry_is_addressable_by_seq(db_session):
    """P5.2 第 4 条「一键回到对应任务书条目」：seq 唯一且连续。"""
    brief, _ = _make_brief(db_session)
    seqs = cb.shot_seqs(brief.body)
    assert seqs == [1, 2, 3, 4]
    assert len(set(seqs)) == len(seqs)


def test_required_and_replaceable_shots_both_checkable(db_session):
    """P5.1 第 4 条前半（必拍/可替换）与后半（可勾选）都能落到同一批条目上。"""
    brief, _ = _make_brief(db_session)
    shots = brief.body["shot_list"]
    required = [s["seq"] for s in shots if s["required"]]
    replaceable = [s["seq"] for s in shots if not s["required"]]
    assert required and replaceable, "默认骨架应当同时有必拍与可替换镜头"
    for seq in required + replaceable:
        cb.set_shot_state(db_session, brief=brief, seq=seq,
                          shoot_state=cb.SHOOT_DONE, updated_by="店主")
    db_session.commit()
    assert len(cb.list_shot_states(db_session, brief.id)) == len(shots)


# ------------------------------------------------------------- D. HTTP 层
def test_patch_endpoint_records_progress(client, db_session):
    brief, _ = _make_brief(db_session)
    res = client.patch(f"/api/v1/briefs/{brief.id}/shots/1", json={
        "shoot_state": "SHOT", "updated_by": "店主"})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["progress"]["seq"] == 1 and data["progress"]["version"] == 1
    assert data["shot"]["shoot_state"] == "SHOT"
    assert data["shot"]["seq"] == 1


def test_patch_unknown_brief_404(client):
    res = client.patch("/api/v1/briefs/nope/shots/1",
                       json={"shoot_state": "SHOT", "updated_by": "店主"})
    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "BRIEF_NOT_FOUND"


def test_patch_bad_seq_404(client, db_session):
    brief, _ = _make_brief(db_session)
    res = client.patch(f"/api/v1/briefs/{brief.id}/shots/99",
                       json={"shoot_state": "SHOT", "updated_by": "店主"})
    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "SHOT_SEQ_NOT_FOUND"


def test_patch_unknown_state_422(client, db_session):
    brief, _ = _make_brief(db_session)
    res = client.patch(f"/api/v1/briefs/{brief.id}/shots/1",
                       json={"shoot_state": "WAT", "updated_by": "店主"})
    assert res.status_code == 422


def test_patch_missing_actor_422(client, db_session):
    brief, _ = _make_brief(db_session)
    res = client.patch(f"/api/v1/briefs/{brief.id}/shots/1",
                       json={"shoot_state": "SHOT"})
    assert res.status_code == 422


def test_patch_version_conflict_409(client, db_session):
    brief, _ = _make_brief(db_session)
    client.patch(f"/api/v1/briefs/{brief.id}/shots/1",
                 json={"shoot_state": "SHOT", "updated_by": "甲"})
    res = client.patch(f"/api/v1/briefs/{brief.id}/shots/1",
                       json={"shoot_state": "NEEDS_RESHOOT", "updated_by": "乙",
                             "expected_version": 0})
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "SHOT_STATE_VERSION_CONFLICT"


def test_get_brief_exposes_progress_and_merged_shot_list(client, db_session):
    brief, _ = _make_brief(db_session)
    client.patch(f"/api/v1/briefs/{brief.id}/shots/2",
                 json={"shoot_state": "SHOT", "updated_by": "店主"})
    data = client.get(f"/api/v1/briefs/{brief.id}").json()["data"]
    view = data["brief"]
    assert view["shot_progress"][0]["seq"] == 2
    merged = {s["seq"]: s for s in view["shot_list"]}
    assert merged[2]["shoot_state"] == "SHOT"
    assert merged[1]["shoot_state"] == "NOT_STARTED"
    # ⚠️ body 原文**不带**进度（不变量：_sha256(body) == body_hash）
    raw = {s["seq"]: s for s in view["body"]["shot_list"]}
    assert raw[2]["shoot_state"] == "NOT_STARTED"
    assert cb._sha256(view["body"]) == view["body_hash"]


def test_list_endpoint_still_lists_briefs(client, db_session):
    brief, _ = _make_brief(db_session)
    res = client.get("/api/v1/briefs")
    assert res.status_code == 200
    ids = [b["id"] for b in res.json()["data"]["items"]]
    assert brief.id in ids


# --------------------------------------------------------- E. DB 级约束
def _raw_state(db, brief_id: str, **over) -> ContentBriefShotState:
    kw = {"id": str(uuid.uuid4()), "brief_id": brief_id, "seq": 1,
          "shoot_state": "SHOT", "updated_by": "店主", "version": 1}
    kw.update(over)
    return ContentBriefShotState(**kw)


def test_db_rejects_nonpositive_seq(db_session):
    brief, _ = _make_brief(db_session)
    db_session.add(_raw_state(db_session, brief.id, seq=0))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_db_rejects_unknown_state(db_session):
    """状态枚举是 **DB 级 CHECK**，不只服务层 if。"""
    brief, _ = _make_brief(db_session)
    db_session.add(_raw_state(db_session, brief.id, shoot_state="WAT"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_db_rejects_nonpositive_version(db_session):
    brief, _ = _make_brief(db_session)
    db_session.add(_raw_state(db_session, brief.id, version=0))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_db_rejects_duplicate_brief_seq(db_session):
    brief, _ = _make_brief(db_session)
    db_session.add(_raw_state(db_session, brief.id, seq=1))
    db_session.flush()
    db_session.add(_raw_state(db_session, brief.id, seq=1))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_db_cascades_when_brief_is_deleted(db_session):
    """进度是任务书的**从属**状态：任务书删了，进度跟着走。"""
    brief, _ = _make_brief(db_session)
    db_session.add(_raw_state(db_session, brief.id, seq=1))
    db_session.commit()
    bid = brief.id
    assert len(cb.list_shot_states(db_session, bid)) == 1
    db_session.delete(brief)
    db_session.commit()
    assert cb.list_shot_states(db_session, bid) == []
