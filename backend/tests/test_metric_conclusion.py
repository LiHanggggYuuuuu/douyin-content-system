"""P7 批次 2：T29 结论面 + T30 导入冲突与可修订 —— 契约 §8/§9/§11；验收 **T29**、**T30**。

判据**逐字取自验收矩阵**（不是取自实现）：

| T29 原文 | 本文件 |
|---|---|
| 「0 与 null 分开」 | ``test_t29_zero_and_null_denominators_are_reported_apart``、``test_t29_explicit_zero_is_not_unknown_in_storage`` |
| 「缺分母不计算比例」 | ``test_t29_zero_and_null_denominators_are_reported_apart``、``test_t29_no_ratio_without_denominator`` |
| 「店铺订单不能分摊成视频订单」 | ``test_t29_store_order_is_never_allocated_to_video`` |
| 「organic/paid/mixed/unknown 分组」 | ``test_t29_traffic_types_are_grouped`` |
| 「平台已有比例但未知分母不可加权合并」 | ``test_t29_percent_only_completion_rate_is_not_merged`` |
| 「不能通过减广告数据凭空构造自然结果」 | ``test_t29_organic_is_never_derived_by_subtraction`` |

| T30 原文 | 本文件 |
|---|---|
| 「预览逐行指出问题」 | ``test_t30_preview_points_out_problems_per_row`` |
| 「未经确认不写部分正确行」 | ``test_t30_unconfirmed_partial_write_is_rejected`` |
| 「确认部分导入必须明确记录范围」 | ``test_t30_confirmed_partial_records_its_scope`` |
| 「同值幂等」 | ``test_t30_same_value_is_idempotent_and_needs_no_confirmation`` |
| 「不同值保存 revision 和原始证据」 | ``test_t30_unconfirmed_revision_is_rejected``（未确认时**挂起**）、``test_t30_confirmed_revision_keeps_old_row_and_raw`` |
| 「未配置来源优先级的冲突等待处理，不能最后写入者获胜」 | ``test_t30_source_conflict_waits_instead_of_last_writer_wins`` |

三层：纯函数（``_ratio``/``traffic_groups``/``scope_summary``）、服务层（``conclusions``/
``preview_import``/``commit_batch``）、HTTP 层。**不打桩**：全是本地确定性计算。
"""
from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import MetricImportBatch, MetricSnapshot, Publication, VideoOut

from app.services import metric_conclusion as mc
from app.services import metric_snapshot as ms

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

_P7_TABLES = ("metric_snapshots", "metric_import_batches", "publications", "video_outs")
_MAPPING = "mapping-v1"
PUB = datetime(2026, 9, 1, 12, 0, 0)


@pytest.fixture(autouse=True)
def clean_p7_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P7_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ------------------------------------------------------------------ 造数
def _mk_out(db):
    v = VideoOut(status="已发布")
    db.add(v)
    db.flush()
    return v


def _mk_pub(db, *, published_at=PUB, pvid="vid-A"):
    pub = Publication(id=str(uuid.uuid4()), render_id=_mk_out(db).id,
                      file_hash="a" * 64, platform="抖音", account_id="acct-1",
                      platform_video_id=pvid, published_at=published_at)
    db.add(pub)
    db.flush()
    return pub


def _cols(*extra: str) -> list[str]:
    return list(ms.TEMPLATE_COLUMNS) + list(extra)


def _csv(rows, columns=None) -> bytes:
    cols = list(columns or _cols("source"))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", restval="")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode("utf-8")


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _row(pub, *, cutoff, source="platform_csv", scope=None, **extra) -> dict:
    r = {"source_cutoff_at": _ts(cutoff), "aggregation": "cumulative",
         "traffic_type": "organic", "source": source}
    if scope:
        r["scope"] = scope
    else:
        r["publication_id"] = pub.id
    r.update(extra)
    return r


def _import(db, content, *, mapping=_MAPPING, commit=True, **commit_kw):
    prev = ms.preview_import(db, content=content, mapping_version=mapping)
    db.commit()
    out = None
    if commit and prev["staged_rows"]:
        out = ms.commit_batch(db, prev["batch_id"], **commit_kw)
        db.commit()
    return prev, out


def _one(db, key: str, metrics: list[dict]) -> dict:
    hits = [m for m in metrics if m["metric"] == key]
    assert len(hits) == 1, f"结论面必须恰好给出一条 {key}"
    return hits[0]


# ================================================================ T29 结论面
def test_t29_zero_and_null_denominators_are_reported_apart(db_session):
    """T29：**明确为 0** 的分母与**未知**的分母是两件事，不能都叫"算不出来"。

    造法：A 的 24h 快照把商品曝光**明确写 0**；B 的 72h 快照**不写**曝光（NULL）。
    两个窗口各看一次 —— 若实现把 NULL 当成 0（或反之），两次的原因就会相同。
    """
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    b = _mk_pub(db, pvid="vid-B")
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50,
                           product_clicks=0, product_impressions=0)]))
    _import(db, _csv([_row(b, cutoff=PUB + timedelta(hours=72), plays=1000, likes=50,
                           product_clicks=5)]) + b"\n")

    w24 = mc.conclusions(db, window="24h")
    ctr24 = _one(db, "product_ctr", w24["metrics"])
    assert (ctr24["status"], ctr24["reason"]) == (mc.NOT_COMPUTABLE, mc.ZERO_DENOMINATOR), \
        "分母**明确为 0** ⇒ 必须报 ZERO_DENOMINATOR"
    assert ctr24["denominator"]["state"] == mc.KNOWN_ZERO
    assert ctr24["detail"]["denominator_zero"] == 1

    w72 = mc.conclusions(db, window="72h")
    ctr72 = _one(db, "product_ctr", w72["metrics"])
    assert (ctr72["status"], ctr72["reason"]) == (mc.NOT_COMPUTABLE, mc.MISSING_DENOMINATOR), \
        "分母**未知（NULL）** ⇒ 必须报 MISSING_DENOMINATOR，而不是 0"
    assert ctr72["denominator"]["state"] == mc.UNKNOWN
    assert ctr72["detail"]["denominator_missing"] == 1
    # 两种"算不出来"的解释**不同** —— 这就是 T29 第一条预期的判据。
    assert ctr24["reason"] != ctr72["reason"]


def test_t29_explicit_zero_is_not_unknown_in_storage(db_session):
    """0 落 0、空落 NULL；赞播比在有 0 播放的行上**不计算**（§8 要求 plays>0）。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=0, likes=0,
                           product_clicks=0)]))
    s = db.query(MetricSnapshot).one()
    assert s.plays == 0 and s.likes == 0 and s.product_clicks == 0
    assert s.product_impressions is None

    out = mc.conclusions(db, window="24h")
    assert out["cohort"]["n"] == 0, "0 播放的行不进样本（§8：plays>0）"
    ratio = _one(db, "like_play_ratio", out["metrics"])
    assert (ratio["status"], ratio["reason"]) == (mc.NOT_COMPUTABLE, mc.ZERO_DENOMINATOR)
    # 该行**在手里**（不是被丢掉）：所以能说清"是 0，不是缺失"。
    assert ratio["detail"]["denominator_zero"] == 1


def test_t29_no_ratio_without_denominator(db_session):
    """缺分母**不**计算比例 —— 六条比率里凡分母无值的都必须是 NOT_COMPUTABLE。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50,
                           product_clicks=7, paid_orders=3)]))
    out = mc.conclusions(db, window="24h")
    for name, reason in (("product_ctr", mc.MISSING_DENOMINATOR),
                         ("roas", mc.MISSING_BOTH)):
        m = _one(db, name, out["metrics"])
        assert m["value"] is None, f"{name} 缺分母却给了值：{m['value']}"
        assert m["status"] == mc.NOT_COMPUTABLE and m["reason"] == reason
    # 分母有的那条照常算：每千播放商品点击 = 1000*7/1000 = 7.0
    per1k = _one(db, "clicks_per_1k_plays", out["metrics"])
    assert per1k["status"] == mc.COMPUTED and per1k["value"] == pytest.approx(7.0)
    # 它是**单独命名**的，不与商品 CTR 混（§8 表末列）。
    assert per1k["metric"] != _one(db, "product_ctr", out["metrics"])["metric"]
    # 别把门槛设过头：分母有的那条（点击支付率 = 3/7）必须照算。
    c2p = _one(db, "click_to_paid_rate", out["metrics"])
    assert c2p["status"] == mc.COMPUTED and c2p["value"] == pytest.approx(3 / 7)


def test_t29_store_order_is_never_allocated_to_video(db_session):
    """T29：一条店铺日订单进来后，**不得**出现在任何视频口径里。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50,
                           paid_orders=1, paid_revenue_fen=1990)]))
    store, _ = _import(db, _csv([
        _row(None, cutoff=PUB + timedelta(hours=24), scope="store",
             source="store:daily", paid_orders=99, paid_revenue_fen=99900,
             plays=0)], columns=_cols("scope", "source")),
        confirmed=True)
    assert store["importable_rows"] == 1, "店铺范围的行必须能进来（否则谈不上『不摊』）"

    out = mc.conclusions(db, window="24h")
    # 视频口径：只算那条 publication 快照。
    assert out["cohort"]["n"] == 1
    assert out["scope_isolation"]["publication_rows"] == 1
    assert out["scope_isolation"]["other_scope_row_count"] == 1
    assert out["scope_isolation"]["allocation"]["allocated_to_video"] is False
    grp = out["scope_isolation"]["groups"]["store"]
    assert grp["n"] == 1 and grp["paid_orders"] == 99, "店铺数字要**单独报**出来"
    # 反向对照：视频侧若把 99 摊进来，paid_orders 就会是 100 —— 断言它**不是**。
    rows = db.query(MetricSnapshot).filter(MetricSnapshot.scope == "publication").all()
    assert sum(r.paid_orders for r in rows) == 1
    assert out["scope_isolation"]["excluded_non_publication"][0]["reason"] == \
        "SCOPE_NOT_PUBLICATION"


def test_t29_store_scope_rejects_publication_id_and_requires_source(db_session):
    """§8：product/account/store 范围**无发布**；且本表无 owner 列 ⇒ 必须显式给 source。"""
    db = db_session
    a = _mk_pub(db)
    bad1 = _csv([{"publication_id": a.id, "scope": "store", "source": "s",
                  "source_cutoff_at": _ts(PUB), "aggregation": "cumulative",
                  "traffic_type": "organic", "paid_orders": 1}], columns=_cols("scope", "source"))
    prev, _ = _import(db, bad1, commit=False)
    assert prev["row_errors"][0]["code"] == ms.SCOPE_PUBLICATION_MISMATCH

    bad2 = _csv([{"scope": "store", "publication_id": "",
                  "source_cutoff_at": _ts(PUB), "aggregation": "cumulative",
                  "traffic_type": "organic", "paid_orders": 1}], columns=_cols("scope"))
    prev2, _ = _import(db, bad2, commit=False)
    assert prev2["row_errors"][0]["code"] == ms.INVALID_FIELD


def test_t29_traffic_types_are_grouped(db_session):
    """T29：organic/paid/mixed/unknown **分组**。"""
    db = db_session
    rows = []
    for i, (tt, plays, likes) in enumerate((("organic", 1000, 50), ("paid", 200, 4),
                                            ("mixed", 300, 6), ("unknown", 500, 5))):
        p = _mk_pub(db, pvid=f"vid-{tt}")
        rows.append(_row(p, cutoff=PUB + timedelta(hours=24), traffic_type=tt,
                         plays=plays, likes=likes))
    _import(db, _csv(rows))
    out = mc.conclusions(db, window="24h")
    g = out["traffic_groups"]
    assert set(g) == {"organic", "paid", "mixed", "unknown"}
    assert (g["organic"]["n"], g["organic"]["plays"], g["organic"]["likes"]) == (1, 1000, 50)
    assert (g["paid"]["n"], g["paid"]["plays"]) == (1, 200)
    assert (g["mixed"]["n"], g["mixed"]["plays"]) == (1, 300)
    assert (g["unknown"]["n"], g["unknown"]["plays"]) == (1, 500)
    assert g["organic"]["like_play_ratio"] == pytest.approx(50 / 1000)
    assert out["cohort"]["n"] == 4, "四组各自成样本，合计 4"


def test_t29_organic_is_never_derived_by_subtraction(db_session):
    """T29：**不能**通过减广告数据凭空构造自然结果。

    只有 paid/mixed 两组时：
      * ``organic`` 必须是 ``n=0 / plays=None``（未知）；
      * 反向对照：把"总量 − paid"当 organic 会得到一个**具体的数**并让下面的断言变红。
    """
    db = db_session
    p1 = _mk_pub(db, pvid="vid-paid")
    p2 = _mk_pub(db, pvid="vid-mixed")
    _import(db, _csv([
        _row(p1, cutoff=PUB + timedelta(hours=24), traffic_type="paid", plays=200, likes=4),
        _row(p2, cutoff=PUB + timedelta(hours=24), traffic_type="mixed", plays=300, likes=6),
    ]))
    out = mc.conclusions(db, window="24h")
    org = out["traffic_groups"]["organic"]
    assert org["n"] == 0 and org["plays"] is None and org["like_play_ratio"] is None
    assert org["state"] == mc.UNKNOWN, "没有自然流量行 ⇒ 未知，不能是 0"
    assert out["organic_derivation"]["allowed"] is False
    assert out["organic_derivation"]["organic_rows"] == 0

    # 反向对照：减法会给出 500-200=300（具体数字）—— 断言系统**没有**给这个数。
    total_minus_paid = 500 - 200
    assert org["plays"] != total_minus_paid, "若相等，说明 organic 是由减法造的"


def test_t29_percent_only_completion_rate_is_not_merged(db_session):
    """T29：平台已有比例但**未知分母**不可加权合并 —— 保留原率，不伪造完成数。"""
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    b = _mk_pub(db, pvid="vid-B")
    _import(db, _csv([
        _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=1,
             completion_rate="35%"),
        _row(b, cutoff=PUB + timedelta(hours=24), plays=200, likes=1,
             completion_rate="0.45"),
    ]))
    out = mc.conclusions(db, window="24h")
    m = _one(db, "weighted_completion_rate", out["metrics"])
    assert m["value"] is None and m["status"] == mc.NOT_COMPUTABLE
    assert m["reason"] == mc.NO_RAW_NUMERATOR
    assert sorted(m["original_rates"]) == pytest.approx([0.35, 0.45])
    # 反向对照：简单平均 0.40 也必须**没有**被当成结论给出来。
    assert m["value"] != pytest.approx(0.40)
    assert m["excluded_from_merge"] is True


def test_t29_roas_and_contribution(db_session):
    """§8：ROAS 要 ad_spend>0；贡献估算**只展示已知项**、不给完整值。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50,
                           paid_revenue_fen=50000, refund_revenue_fen=2000,
                           ad_spend_fen=10000, paid_orders=10, product_clicks=100,
                           product_impressions=5000)]))
    out = mc.conclusions(db, window="24h")
    roas = _one(db, "roas", out["metrics"])
    assert roas["status"] == mc.COMPUTED and roas["value"] == pytest.approx(5.0)
    contrib = _one(db, "contribution", out["metrics"])
    assert contrib["status"] == mc.INCOMPLETE and contrib["complete"] is False
    assert contrib["value"] is None
    assert contrib["known_items"]["paid_revenue_fen"] == 50000
    assert "product_cost" in contrib["missing_cost_fields"]


def test_t29_cohort_matches_windows_endpoint(db_session):
    """结论面的 ``cohort`` 与 T27 的 ``/metrics/windows`` **同源**，数字必须一致。"""
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    b = _mk_pub(db, pvid="vid-B")
    _import(db, _csv([
        _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
        _row(a, cutoff=PUB + timedelta(hours=72), plays=2000, likes=80),
        _row(b, cutoff=PUB + timedelta(hours=24), plays=500, likes=20),
    ]))
    w = ms.aggregate_window(db.query(MetricSnapshot).all(), {a.id: PUB, b.id: PUB}, "24h")
    c = mc.conclusions(db, window="24h")["cohort"]
    assert (c["n"], c["plays"], c["likes"]) == (w["n"], w["plays"], w["likes"])
    assert (c["n"], c["plays"], c["likes"]) == (2, 1500, 70)
    assert c["like_play_ratio"] == pytest.approx(w["like_play_ratio"])


def test_api_conclusions_endpoint(client, db_session):
    db = db_session
    a = _mk_pub(db)
    db.commit()
    content = _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50,
                         product_clicks=20, product_impressions=400)])
    r = client.post("/api/v1/metrics/import/preview",
                    files={"file": ("m.csv", content, "text/csv")},
                    data={"mapping_version": _MAPPING})
    bid = r.json()["data"]["batch_id"]
    assert client.post(f"/api/v1/metrics/import/{bid}/commit",
                       json={}).status_code == 200

    r = client.get("/api/v1/metrics/conclusions", params={"window": "24h"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["cohort"]["n"] == 1
    assert _one(db, "product_ctr", data["metrics"])["value"] == pytest.approx(20 / 400)
    r = client.get("/api/v1/metrics/conclusions", params={"window": "9h"})
    assert r.status_code == 400


# ================================================================ T30 交互面
def test_t30_preview_points_out_problems_per_row(db_session):
    """T30：预览**逐行**指出问题（错误码 + 行号），并说清每行提交会怎样。"""
    db = db_session
    a = _mk_pub(db)
    rows = [_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
            {"publication_id": "不存在", "source_cutoff_at": _ts(PUB),
             "aggregation": "cumulative", "traffic_type": "organic", "plays": 1, "likes": 1}]
    prev, _ = _import(db, _csv(rows), commit=False)
    assert [e["row"] for e in prev["row_errors"]] == [3]
    assert prev["row_errors"][0]["code"] == ms.UNMATCHED_PUBLICATION
    assert [r["action"] for r in prev["staged_rows"]] == [ms.INSERT]
    assert prev["confirmation_required"] is True, "有错误行 ⇒ 必须要求确认"
    assert prev["pending_revisions"] == []


def test_t30_unconfirmed_partial_write_is_rejected(db_session):
    """T30 逐字：**未经确认不写部分正确行** —— 拒绝后库里必须一行都不多。"""
    db = db_session
    a = _mk_pub(db)
    rows = [_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
            {**_row(a, cutoff=PUB + timedelta(hours=24), plays=-1, likes=1)}]
    prev = ms.preview_import(db, content=_csv(rows), mapping_version=_MAPPING)
    db.commit()
    with pytest.raises(ms.MetricError) as exc:
        ms.commit_batch(db, prev["batch_id"])          # 不传 confirmed
    assert exc.value.code == ms.UNCONFIRMED_PARTIAL
    db.rollback()
    assert db.query(MetricSnapshot).count() == 0, "拒绝后不得有任何部分写入"
    assert db.get(MetricImportBatch, prev["batch_id"]).status == ms.BATCH_PREVIEW


def test_t30_confirmed_partial_records_its_scope(db_session):
    """T30：确认后的部分导入必须**明确记录范围**（PARTIAL + 范围说明 + 未写入的错误行数）。"""
    db = db_session
    a = _mk_pub(db)
    rows = [_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
            {**_row(a, cutoff=PUB + timedelta(hours=24), plays=-1, likes=1)}]
    prev, out = _import(db, _csv(rows), confirmed=True)
    assert out["status"] == ms.BATCH_PARTIAL
    assert out["unwritten_error_rows"] == 1
    assert out["partial_note"] and "错误行未写入" in out["partial_note"]
    assert db.query(MetricSnapshot).count() == 1


def test_t30_same_value_is_idempotent_and_needs_no_confirmation(db_session):
    """T30：同值幂等（SKIP），**不**触发确认门槛。"""
    db = db_session
    a = _mk_pub(db)
    row = _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)
    _import(db, _csv([row]))
    prev, out = _import(db, _csv([row]) + b"\n")
    assert [r["action"] for r in prev["staged_rows"]] == [ms.SKIP]
    assert prev["confirmation_required"] is False, "同值幂等不该要求确认"
    assert out["skipped"] == 1 and out["inserted"] == 0
    assert db.query(MetricSnapshot).count() == 1


def test_t30_unconfirmed_revision_is_rejected(db_session):
    """§9「值不同 → **待确认修订**」：没确认 ⇒ 挂起（拒绝），旧值原封不动。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)]))
    prev = ms.preview_import(
        db, content=_csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1200, likes=60)]) + b"\n",
        mapping_version=_MAPPING)
    db.commit()
    assert prev["pending_revisions"], "预览必须指出这是待确认修订"
    assert prev["confirmation_required"] is True
    with pytest.raises(ms.MetricError) as exc:
        ms.commit_batch(db, prev["batch_id"])
    assert exc.value.code == ms.UNCONFIRMED_REVISION
    db.rollback()
    assert db.query(MetricSnapshot).count() == 1
    assert db.query(MetricSnapshot).one().plays == 1000, "旧值不得被悄悄覆盖"


def test_t30_confirmed_revision_keeps_old_row_and_raw(db_session):
    """T30：不同值 ⇒ 保存 ``revision`` 与**原始证据**（旧行不删）。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)]))
    prev, out = _import(
        db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1200, likes=60,
                       product_clicks=3)]) + b"\n", confirmed=True)
    assert out["revised"] == 1 and out["inserted"] == 0
    rows = db.query(MetricSnapshot).order_by(MetricSnapshot.revision).all()
    assert [r.revision for r in rows] == [1, 2]
    assert rows[0].superseded_by == rows[1].id
    assert rows[1].raw is not None and str(rows[1].raw.get("plays")) == "1200"
    assert rows[1].import_batch_id == prev["batch_id"]


def test_t30_source_conflict_waits_instead_of_last_writer_wins(db_session):
    """T30：未配置来源优先级的冲突**等待处理**，**不能最后写入者获胜**。

    两个来源同刻同业务键、数值不同：两条都**如实存下**（各自是真实口径），
    但读取侧必须判 ``AMBIGUOUS`` 而**不**自动选一条 —— 这就是"不是最后写入者获胜"。
    """
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), source="platform_csv",
                           plays=1000, likes=50)]))
    prev2, out2 = _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), source="manual",
                                        plays=999, likes=99)]) + b"\n")
    assert prev2["conflicts"], "预览必须把'同一业务位有别的来源'摆出来"
    assert prev2["conflicts"][0]["other_sources"] == ["platform_csv"]
    assert prev2["conflicts"][0]["status"] == ms.SOURCE_CONFLICT
    assert out2["inserted"] == 1, "另一个来源是**真实的另一条口径**，如实存下"
    assert db.query(MetricSnapshot).count() == 2

    w = ms.aggregate_window(db.query(MetricSnapshot).all(), {a.id: PUB}, "24h")
    assert w["n"] == 0, "冲突样本不得进样本"
    assert w["excluded"] == [{"publication_id": a.id, "reason": ms.AMBIGUOUS}]
    c = mc.conclusions(db, window="24h")
    assert c["cohort"]["n"] == 0
    # 配了优先级就不再是冲突（§8「多 source 相同时按用户已配置的权威来源优先级」）。
    w2 = ms.aggregate_window(db.query(MetricSnapshot).all(), {a.id: PUB}, "24h",
                             source_priority=("manual", "platform_csv"))
    assert w2["n"] == 1 and w2["plays"] == 999


def test_api_commit_without_confirmation_is_409(client, db_session):
    """T30 的 HTTP 面：未确认的部分提交 ⇒ 409 ``UNCONFIRMED_PARTIAL``。"""
    db = db_session
    a = _mk_pub(db)
    db.commit()
    rows = [_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
            {**_row(a, cutoff=PUB + timedelta(hours=24), plays=-1, likes=1)}]
    content = _csv(rows)
    bid = client.post("/api/v1/metrics/import/preview",
                      files={"file": ("m.csv", content, "text/csv")},
                      data={"mapping_version": _MAPPING}).json()["data"]["batch_id"]
    r = client.post(f"/api/v1/metrics/import/{bid}/commit", json={"confirmed": False})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == ms.UNCONFIRMED_PARTIAL
    # 回看这一批（T30 交互面的读取端）。
    r = client.get(f"/api/v1/metrics/batches/{bid}")
    assert r.status_code == 200
    view = r.json()["data"]
    assert view["confirmation_required"] is True and view["error_rows"] == 1

    r = client.post(f"/api/v1/metrics/import/{bid}/commit",
                    json={"confirmed": True, "partial_note": "只导第 2 行"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == ms.BATCH_PARTIAL
    assert client.get("/api/v1/metrics/batches/nope").status_code == 404
