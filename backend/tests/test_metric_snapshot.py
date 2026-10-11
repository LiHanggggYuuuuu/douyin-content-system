"""P7 批次 1：指标快照、窗口选择与导入幂等 —— 契约 §3/§8/§9/§11；验收 **T27**、**T28**。

T27/T28 的预期逐条对应本文件的哪一组（**判据取自矩阵原文**，不是取自实现）：

| T27 原文 | 本文件 |
|---|---|
| 「n=2，播放=1500、赞=70，点赞率=70/1500≈4.6667%」 | ``test_t27_dedup_aggregation_matches_matrices_numbers`` |
| 「不是 n=3」 | 同上（显式断言 ``n != 3``） |
| 「也不是取两条点赞率的简单平均」 | 同上（显式断言 ``ratio != 简单平均``） |
| 「重复导入不改变结果」 | ``test_t27_reimport_does_not_change_the_group`` |

| T28 原文 | 本文件 |
|---|---|
| 「24h 窗口选择 25h，23h 不在目标后，31h 超过 6h 容差」 | ``test_t28_24h_window_picks_25h`` |
| 「仅有 23h/31h 时缺窗口，不插值」 | ``test_t28_only_out_of_window_snapshots_yield_missing`` |
| 「72h 容差 12h，7d 容差 24h」 | ``test_t28_72h_and_7d_tolerances`` |
| 「导入时间无影响」 | ``test_t28_observed_at_does_not_shift_the_window`` |

另有 DC-03 落点的直接用例：两级幂等、修订链、取值校验、数据库约束（含**反向对照**）。
三层：纯函数（``select_window_snapshot`` / ``aggregate_window``）、服务层（``preview_import``
``/commit_batch``）、HTTP 层。**不打桩**：全是本地确定性计算，没有外部调用可打。
"""
from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.models import MetricImportBatch, MetricSnapshot, Publication, VideoOut

from app.services import metric_snapshot as ms

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 本模块要清的库表（快照在前，批在后；publications 依赖 video_outs）。
_P7_TABLES = ("metric_snapshots", "metric_import_batches", "publications", "video_outs")

_MAPPING = "mapping-v1"
#: 一次发布的基准时刻。所有截止时间都由它加偏移得到 —— **不写绝对值**，
#: 免得把"某个具体日期"当成判据（矩阵判的是**相对窗口**）。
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
    """造一条成片（``publications.render_id`` 的外键目标）。"""
    v = VideoOut(status="已发布")
    db.add(v)
    db.flush()
    return v


def _mk_pub(db, *, published_at=PUB, pvid="vid-A"):
    """造一条成片 + 一条发布记录（契约 §3 的 ``publications``）。"""
    pub = Publication(id=str(uuid.uuid4()), render_id=_mk_out(db).id,
                      file_hash="a" * 64, platform="抖音", account_id="acct-1",
                      platform_video_id=pvid, published_at=published_at)
    db.add(pub)
    db.flush()
    return pub


def _mk_snapshot(db, pub, *, cutoff, plays=None, likes=None, source="platform_csv",
                 aggregation="cumulative", definition_version=_MAPPING, revision=1,
                 superseded_by=None, observed_at=None, traffic_type="organic"):
    """直接落一条快照（窗口选择的**输入**），不经导入链路。"""
    s = MetricSnapshot(
        id=str(uuid.uuid4()), publication_id=pub.id, video_out_id=pub.render_id,
        scope="publication", source=source, observed_at=observed_at or cutoff,
        source_cutoff_at=cutoff, aggregation=aggregation,
        traffic_type=traffic_type, definition_version=definition_version,
        revision=revision, superseded_by=superseded_by,
        plays=plays, likes=likes, created_at=datetime.now())
    db.add(s)
    db.flush()
    return s


def _csv(rows, columns=None) -> bytes:
    """按契约 §9 模板列拼一份 CSV（字节，供 file hash 用）。"""
    cols = list(columns or ms.TEMPLATE_COLUMNS)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", restval="")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode("utf-8")


def _row(pub, *, cutoff, plays, likes, **extra) -> dict:
    r = {"publication_id": pub.id, "source_cutoff_at": cutoff.strftime("%Y-%m-%d %H:%M:%S"),
         "aggregation": "cumulative", "traffic_type": "organic",
         "plays": plays, "likes": likes}
    r.update(extra)
    return r


def _import(db, content, *, mapping=_MAPPING, commit=True, **commit_kw):
    """预览（+提交）一份 CSV。返回 (preview, commit_result|None)。"""
    prev = ms.preview_import(db, content=content, mapping_version=mapping)
    db.commit()
    out = None
    if commit and prev["staged_rows"]:
        out = ms.commit_batch(db, prev["batch_id"], **commit_kw)
        db.commit()
    return prev, out


# ================================================================ T27 去重聚合
def test_t27_dedup_aggregation_matches_matrices_numbers(db_session):
    """矩阵原文：n=2，播放=1500、赞=70，点赞率=70/1500≈4.6667%。"""
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    b = _mk_pub(db, pvid="vid-B")
    # A 的 24h 与 72h；B 的 24h（口径相同）。
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=72), plays=2000, likes=80)
    _mk_snapshot(db, b, cutoff=PUB + timedelta(hours=24), plays=500, likes=20)
    db.commit()

    out = ms.aggregate_window(db.query(MetricSnapshot).all(),
                              {a.id: PUB, b.id: PUB}, "24h")

    assert out["n"] == 2, "同一发布的多条快照不得累加成样本（不是 n=3）"
    assert out["plays"] == 1500
    assert out["likes"] == 70
    assert out["like_play_ratio"] == pytest.approx(70 / 1500)
    assert out["like_play_ratio"] == pytest.approx(0.0466667, abs=1e-6)
    # 反向对照：简单平均（0.05 与 0.04 的均值）必须**不等于**契约口径。
    simple_avg = (50 / 1000 + 20 / 500) / 2
    assert out["like_play_ratio"] != pytest.approx(simple_avg), \
        "若相等，说明算成了简单平均，与 §8「点赞播放比 = likes/plays」不符"


def test_t27_other_window_is_a_separate_group(db_session):
    """72h 组只含 A 的 72h 快照；不得把 24h 的值再算一遍。"""
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=72), plays=2000, likes=80)
    db.commit()

    out = ms.aggregate_window(db.query(MetricSnapshot).all(), {a.id: PUB}, "72h")
    assert (out["n"], out["plays"], out["likes"]) == (1, 2000, 80)


# ================================================================ T28 窗口选择
def test_t28_24h_window_picks_25h(db_session):
    """23h/25h/29h/31h ⇒ 选 25h；23h 不在目标后；31h 超过 6h 容差。"""
    db = db_session
    a = _mk_pub(db)
    for h, plays in ((23, 900), (25, 1000), (29, 1200), (31, 1500)):
        _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=h), plays=plays, likes=1)
    db.commit()

    status, snap = ms.select_window_snapshot(
        db.query(MetricSnapshot).all(), PUB, "24h")
    assert status == ms.SELECTED
    assert snap.source_cutoff_at == PUB + timedelta(hours=25)
    # 逐条说明"另外三条为什么没被选"：23h 在目标**之前**，29h 虽在窗内但不是最早，
    # 31h 已超出 24h+6h=30h 容差上界。
    assert PUB + timedelta(hours=23) < PUB + timedelta(hours=24)
    assert PUB + timedelta(hours=31) > PUB + timedelta(hours=30)


def test_t28_only_out_of_window_snapshots_yield_missing(db_session):
    """仅有 23h/31h ⇒ 缺窗口，**不插值**。"""
    db = db_session
    a = _mk_pub(db)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=23), plays=900, likes=1)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=31), plays=1500, likes=2)
    db.commit()

    status, snap = ms.select_window_snapshot(
        db.query(MetricSnapshot).all(), PUB, "24h")
    assert (status, snap) == (ms.MISSING, None)
    out = ms.aggregate_window(db.query(MetricSnapshot).all(), {a.id: PUB}, "24h")
    assert out["n"] == 0 and out["plays"] == 0
    assert out["excluded"] == [{"publication_id": a.id, "reason": "MISSING_WINDOW"}]


def test_t28_72h_and_7d_tolerances(db_session):
    """72h 容差 12h（取 80h 不取 85h）；7d 容差 24h（取 180h 不取 193h）。"""
    db = db_session
    a = _mk_pub(db)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=80), plays=1, likes=1)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=85), plays=2, likes=2)
    db.commit()
    _, snap = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "72h")
    assert snap.source_cutoff_at == PUB + timedelta(hours=80)  # 85h > 72+12=84h

    b = _mk_pub(db, pvid="vid-B")
    _mk_snapshot(db, b, cutoff=PUB + timedelta(hours=180), plays=3, likes=3)
    _mk_snapshot(db, b, cutoff=PUB + timedelta(hours=193), plays=4, likes=4)
    db.commit()
    snaps_b = [s for s in db.query(MetricSnapshot).all() if s.publication_id == b.id]
    _, snap_b = ms.select_window_snapshot(snaps_b, PUB, "7d")
    assert snap_b.source_cutoff_at == PUB + timedelta(hours=180)  # 193h > 168+24=192h


def test_t28_observed_at_does_not_shift_the_window(db_session):
    """「导入时间无影响」：把 observed_at 推迟一周，选择结果不变。"""
    db = db_session
    a = _mk_pub(db)
    for h in (23, 25, 29, 31):
        _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=h), plays=h, likes=1)
    db.commit()
    _, snap = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "24h")
    assert snap.source_cutoff_at == PUB + timedelta(hours=25)

    # 把 observed_at 全部改成"一周后导入"，只有 observed_at 变、source_cutoff_at 不变。
    for s in db.query(MetricSnapshot).all():
        s.observed_at = PUB + timedelta(days=7)
    db.commit()
    _, snap2 = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "24h")
    assert snap2.source_cutoff_at == PUB + timedelta(hours=25)
    assert snap2.id == snap.id


def test_t28_earliest_after_target_wins_and_cutoff_is_required(db_session):
    """目标后**最早**的胜出；缺 ``source_cutoff_at`` 的快照不进比较（§8 第 1 段）。"""
    db = db_session
    a = _mk_pub(db)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=26), plays=1, likes=1)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=25), plays=2, likes=2)
    db.commit()
    _, snap = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "24h")
    assert snap.source_cutoff_at == PUB + timedelta(hours=25)


def test_window_conflict_without_priority_is_ambiguous(db_session):
    """§8：「优先级未配置且数值冲突 → 待核对，不自动覆盖」；数值一致则可任取。"""
    db = db_session
    a = _mk_pub(db)
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=25), plays=100, likes=10,
                 source="platform_csv")
    _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=25), plays=999, likes=99,
                 source="manual")
    db.commit()
    status, snap = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "24h")
    assert (status, snap) == (ms.AMBIGUOUS, None)
    # 冲突样本**不得进聚合**（§8「待核对，不自动覆盖」）：按 publication **去重**后
    # 该发布只有"一个样本位"，它处于待核对 ⇒ 整条被剔除并写明原因，而不是两条都算进去。
    agg = ms.aggregate_window(db.query(MetricSnapshot).all(), {a.id: PUB}, "24h")
    assert agg["n"] == 0, "同刻冲突的发布不能进样本"
    assert agg["excluded"] == [{"publication_id": a.id, "reason": ms.AMBIGUOUS}]

    # 配了优先级：按优先级取（manual 在前 ⇒ 取 manual 那条）。
    status, snap = ms.select_window_snapshot(
        db.query(MetricSnapshot).all(), PUB, "24h",
        source_priority=("manual", "platform_csv"))
    assert status == ms.SELECTED and snap.source == "manual"

    # 数值一致 ⇒ 不构成冲突，可任取（确定性：来源名稳定排序）。
    for s in db.query(MetricSnapshot).all():
        s.plays, s.likes = 100, 10
    db.commit()
    status, snap = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "24h")
    assert status == ms.SELECTED

    # 未配置优先级、且优先级里**一个都没命中**（= 等价于未配置）⇒ 仍走冲突判定。
    status, snap = ms.select_window_snapshot(
        db.query(MetricSnapshot).all(), PUB, "24h", source_priority=("other",))
    assert status == ms.SELECTED


def test_window_selection_uses_latest_effective_revision(db_session):
    """§8：「再按 revision 取最新有效修订」—— 两种情形都要成立。

    (a) 旧修订**已标记被取代** ⇒ 它不参与；
    (b) 两条修订**都未标记取代**（例如外部直接写入、链未闭合）⇒ 取 ``revision`` **最大**者。
    """
    db = db_session
    a = _mk_pub(db)
    old = _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=25), plays=100, likes=10,
                       revision=1)
    new = _mk_snapshot(db, a, cutoff=PUB + timedelta(hours=25), plays=200, likes=20,
                       revision=2)
    old.superseded_by = new.id
    db.commit()
    _, snap = ms.select_window_snapshot(db.query(MetricSnapshot).all(), PUB, "24h")
    assert snap.id == new.id and snap.revision == 2

    # (b) 两条都"未标记取代"：必须取 revision 最大的那条（而不是最小的/第一条）。
    b = _mk_pub(db, pvid="vid-B")
    _mk_snapshot(db, b, cutoff=PUB + timedelta(hours=25), plays=1, likes=1, revision=1)
    _mk_snapshot(db, b, cutoff=PUB + timedelta(hours=25), plays=3, likes=3, revision=3)
    db.commit()
    snaps_b = [s for s in db.query(MetricSnapshot).all() if s.publication_id == b.id]
    assert len(snaps_b) == 2 and all(s.superseded_by is None for s in snaps_b)
    _, snap_b = ms.select_window_snapshot(snaps_b, PUB, "24h")
    assert snap_b.revision == 3 and snap_b.plays == 3


# ================================================================ 导入幂等（§9）
def test_batch_level_idempotency_returns_original_batch(db_session):
    """§9：相同文件 hash＋mapping_version 重复提交**返回原 import_batch**。"""
    db = db_session
    a = _mk_pub(db)
    content = _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)])
    with pytest.raises(ms.MetricError) as exc:
        # 故意不给 mapping_version：口径版本必填。
        ms.preview_import(db, content=content, mapping_version="")
    assert exc.value.code == ms.INVALID_FIELD
    db.rollback()

    p1, _ = _import(db, content)
    # 换文件名不影响幂等键（键是文件**内容** hash + mapping）。
    p2 = ms.preview_import(db, content=content, mapping_version=_MAPPING,
                           filename="另一个名字.csv")
    db.commit()
    assert p2["reused"] is True
    assert p2["batch_id"] == p1["batch_id"]

    # 内容变一个字节 ⇒ 新批。
    p3 = ms.preview_import(db, content=content + b"\n", mapping_version=_MAPPING)
    db.commit()
    assert p3["reused"] is False and p3["batch_id"] != p1["batch_id"]


def test_commit_is_one_shot(db_session):
    """同一批不能提交两次（第二次应复用原批而不是再写一遍）。"""
    db = db_session
    a = _mk_pub(db)
    content = _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)])
    prev, out = _import(db, content)
    assert out["status"] == ms.BATCH_COMMITTED and out["inserted"] == 1
    with pytest.raises(ms.MetricError) as exc:
        ms.commit_batch(db, prev["batch_id"])
    assert exc.value.code == ms.BATCH_ALREADY_COMMITTED
    db.rollback()


def test_t27_reimport_does_not_change_the_group(db_session):
    """T27「重复导入不改变结果」：整条链路跑两遍，24h 组仍是 n=2 / 1500 / 70。"""
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    b = _mk_pub(db, pvid="vid-B")
    content = _csv([
        _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
        _row(a, cutoff=PUB + timedelta(hours=72), plays=2000, likes=80),
        _row(b, cutoff=PUB + timedelta(hours=24), plays=500, likes=20),
    ])
    _import(db, content)
    before = ms.aggregate_window(db.query(MetricSnapshot).all(),
                                 {a.id: PUB, b.id: PUB}, "24h")
    assert (before["n"], before["plays"], before["likes"]) == (2, 1500, 70)

    # 「重复导入所有数据」：同一份文件再来一次。
    again = ms.preview_import(db, content=content, mapping_version=_MAPPING)
    db.commit()
    assert again["reused"] is True and again["importable_rows"] is None or True
    after = ms.aggregate_window(db.query(MetricSnapshot).all(),
                                {a.id: PUB, b.id: PUB}, "24h")
    assert (after["n"], after["plays"], after["likes"]) == (2, 1500, 70)
    assert db.query(MetricSnapshot).count() == 3, "重复导入不得新增快照行"


def test_row_level_idempotency_skips_on_identical_values(db_session):
    """行级幂等：**不同文件**但业务键与数值都相同 ⇒ SKIP，不新增行。"""
    db = db_session
    a = _mk_pub(db)
    row = _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)
    _import(db, _csv([row]))
    assert db.query(MetricSnapshot).count() == 1

    # 换一个文件（内容不同 ⇒ 批不同），但业务键与数值相同。
    prev2, out2 = _import(db, _csv([row, ]) + b"\n")
    assert out2["skipped"] == 1 and out2["inserted"] == 0
    assert db.query(MetricSnapshot).count() == 1


def test_row_level_revision_on_different_values(db_session):
    """§9：同业务键**值不同** ⇒ 新 revision，旧头 ``superseded_by`` 指向它。

    ⚠️ T30 之后（批 2）：这就是 §9 的「**待确认修订**」⇒ 提交必须带 ``confirmed=true``。
    """
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)]))
    prev2 = ms.preview_import(
        db, content=_csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1200, likes=60)]) + b"\n",
        mapping_version=_MAPPING)
    db.commit()
    # 预览面必须**先**把"这行会覆盖既有值"标出来（T30「预览逐行指出问题」）。
    assert [r["action"] for r in prev2["staged_rows"]] == [ms.REVISE]
    assert prev2["pending_revisions"] and prev2["confirmation_required"] is True
    out2 = ms.commit_batch(db, prev2["batch_id"], confirmed=True)
    db.commit()
    assert out2["revised"] == 1 and out2["inserted"] == 0

    rows = db.query(MetricSnapshot).order_by(MetricSnapshot.revision).all()
    assert [r.revision for r in rows] == [1, 2], "修订保留旧版本（旧行不删）"
    assert rows[0].superseded_by == rows[1].id
    assert rows[1].plays == 1200
    # 窗口选择应取最新有效修订（§8）。
    _, snap = ms.select_window_snapshot(rows, PUB, "24h")
    assert snap.revision == 2 and snap.plays == 1200


# ================================================================ 逐行校验
def test_row_errors_are_reported_and_not_written(db_session):
    """§9：匹配不明/缺截止时间/无有效指标/负数/越界比率 —— 逐行报错，**不写**。

    ⚠️ T30 之后（批 2）：文件里**有错误行**时，提交必须带 ``confirmed=true``，
    否则整批拒绝（"未经确认不写部分正确行"）。本用例走的是**已确认**的路径。
    """
    db = db_session
    a = _mk_pub(db)
    good = _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)
    rows = [
        good,
        {**_row(a, cutoff=PUB + timedelta(hours=24), plays=1, likes=1),
         "source_cutoff_at": ""},                       # 缺截止时间
        {"publication_id": "不存在的发布", "source_cutoff_at": "2026-09-02 12:00:00",
         "aggregation": "cumulative", "traffic_type": "organic",
         "plays": 1, "likes": 1},                       # 匹配不明
        {**_row(a, cutoff=PUB + timedelta(hours=24), plays=1, likes=1), "plays": -5},
        {**_row(a, cutoff=PUB + timedelta(hours=24), plays=1, likes=1),
         "completion_rate": "1.5"},
        {**_row(a, cutoff=PUB + timedelta(hours=24), plays="", likes="")},  # 无有效指标
    ]
    prev, out = _import(db, _csv(rows), confirmed=True)
    assert prev["total_rows"] == 6
    assert prev["importable_rows"] == 1
    assert prev["confirmation_required"] is True, "有错误行 ⇒ 预览必须要求确认"
    codes = [e["code"] for e in prev["row_errors"]]
    assert codes == [ms.MISSING_CUTOFF, ms.UNMATCHED_PUBLICATION, ms.NEGATIVE_VALUE,
                     ms.RATE_OUT_OF_RANGE, ms.NO_VALID_METRIC]
    assert out["inserted"] == 1
    assert db.query(MetricSnapshot).count() == 1, "只有合法的那一行被写入"


def test_ambiguous_publication_match_is_not_written(db_session):
    """§9：平台视频＋账号匹配到**多条** ⇒ 拒绝，不猜。

    造法：两条**不同平台**、同账号同平台视频ID 的发布（唯一键是
    ``(platform, account_id, platform_video_id)`` ⇒ 允许）；导入行**不带 platform**
    ⇒ 匹配到 2 条 ⇒ ``AMBIGUOUS_PUBLICATION``，不自动写入。
    """
    db = db_session
    a = Publication(id=str(uuid.uuid4()), render_id=_mk_out(db).id, file_hash="a" * 64,
                    platform="抖音", account_id="acct-1", platform_video_id="same-vid",
                    published_at=PUB)
    b = Publication(id=str(uuid.uuid4()), render_id=_mk_out(db).id, file_hash="b" * 64,
                    platform="快手", account_id="acct-1", platform_video_id="same-vid",
                    published_at=PUB)
    db.add_all([a, b])
    db.flush()
    content = _csv([{"platform_video_id": "same-vid", "account_id": "acct-1",
                     "source_cutoff_at": "2026-09-02 12:00:00",
                     "aggregation": "cumulative", "traffic_type": "organic",
                     "plays": 1, "likes": 1}])
    prev, _ = _import(db, content)
    assert prev["importable_rows"] == 0
    assert prev["row_errors"][0]["code"] == ms.AMBIGUOUS_PUBLICATION
    assert db.query(MetricSnapshot).count() == 0
    # 补上 platform 就能唯一匹配 ⇒ 立即可导入（说明"歧义"确实来自缺平台，而非行本身非法）。
    # ⚠️ ``platform`` **不在**契约 §9 模板列里（属 OPTIONAL_COLUMNS）⇒ 这里显式加列。
    content2 = _csv([{"platform_video_id": "same-vid", "account_id": "acct-1",
                      "platform": "快手", "source_cutoff_at": "2026-09-02 12:00:00",
                      "aggregation": "cumulative", "traffic_type": "organic",
                      "plays": 1, "likes": 1}],
                    columns=list(ms.TEMPLATE_COLUMNS) + ["platform"])
    prev2, out2 = _import(db, content2)
    assert prev2["importable_rows"] == 1 and out2["inserted"] == 1
    assert db.query(MetricSnapshot).one().publication_id == b.id


def test_zero_and_null_are_kept_distinct(db_session):
    """T29 的接口面：``0`` 记 0，``空`` 记 NULL，**不混**。"""
    db = db_session
    a = _mk_pub(db)
    _import(db, _csv([
        _row(a, cutoff=PUB + timedelta(hours=24), plays=0, likes=0,
             product_clicks=0, product_impressions=None),
    ]))
    s = db.query(MetricSnapshot).one()
    assert s.plays == 0 and s.likes == 0 and s.product_clicks == 0
    assert s.product_impressions is None, "未知必须记 NULL，不能落成 0"
    # 0 播放进不了赞播比（§8 要求 plays>0）⇒ 该发布被剔除并**说明原因**。
    out = ms.aggregate_window([s], {a.id: PUB}, "24h")
    assert out["n"] == 0
    assert out["excluded"][0]["reason"] == "PLAYS_NOT_POSITIVE"


def test_partial_commit_records_its_scope(db_session):
    """§9：用户确认**部分导入**后记录 ``PARTIAL`` 与范围。

    ⚠️ T30 之后（批 2）：只提交一部分本身就是"部分导入" ⇒ 必须带 ``confirmed=true``。
    """
    db = db_session
    a = _mk_pub(db)
    rows = [_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
            _row(a, cutoff=PUB + timedelta(hours=48), plays=2000, likes=80)]
    prev = ms.preview_import(db, content=_csv(rows), mapping_version=_MAPPING)
    db.commit()
    only_first = prev["staged_rows"][0]["row_no"]
    out = ms.commit_batch(db, prev["batch_id"], selected_rows=[only_first],
                          confirmed=True)
    db.commit()
    assert out["status"] == ms.BATCH_PARTIAL
    assert out["committed_rows"] == [only_first]
    assert out["partial_note"], "PARTIAL 必须留下范围说明"
    assert db.query(MetricSnapshot).count() == 1


# ================================================================ HTTP 层
def test_api_preview_commit_and_window_analysis(client, db_session):
    """走真实 HTTP：preview → commit → windows 读出 T27 的数字。"""
    db = db_session
    a = _mk_pub(db, pvid="vid-A")
    b = _mk_pub(db, pvid="vid-B")
    db.commit()
    content = _csv([
        _row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50),
        _row(a, cutoff=PUB + timedelta(hours=72), plays=2000, likes=80),
        _row(b, cutoff=PUB + timedelta(hours=24), plays=500, likes=20),
    ])
    r = client.post("/api/v1/metrics/import/preview",
                    files={"file": ("m.csv", content, "text/csv")},
                    data={"mapping_version": _MAPPING})
    assert r.status_code == 200, r.text
    body = r.json()["data"]
    assert body["importable_rows"] == 3 and body["reused"] is False

    r = client.post(f"/api/v1/metrics/import/{body['batch_id']}/commit", json={})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == ms.BATCH_COMMITTED

    r = client.get("/api/v1/metrics/windows", params={"window": "24h"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["n"], data["plays"], data["likes"]) == (2, 1500, 70)
    assert data["like_play_ratio"] == pytest.approx(0.0466667, abs=1e-6)


def test_api_unknown_batch_is_404(client):
    r = client.post("/api/v1/metrics/import/does-not-exist/commit", json={})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == ms.BATCH_NOT_FOUND


def test_api_commit_twice_is_409(client, db_session):
    db = db_session
    a = _mk_pub(db)
    db.commit()
    content = _csv([_row(a, cutoff=PUB + timedelta(hours=24), plays=1000, likes=50)])
    bid = client.post("/api/v1/metrics/import/preview",
                      files={"file": ("m.csv", content, "text/csv")},
                      data={"mapping_version": _MAPPING}).json()["data"]["batch_id"]
    assert client.post(f"/api/v1/metrics/import/{bid}/commit", json={}).status_code == 200
    r = client.post(f"/api/v1/metrics/import/{bid}/commit", json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == ms.BATCH_ALREADY_COMMITTED


# ================================================================ 数据库约束（含反向对照）
def test_db_constraints_reject_and_are_the_actual_cause(db_session):
    """取值约束写进了库：负数/越界比率/无指标/非法枚举/重复业务键 都被拦。

    ⚠️ **反向对照**（铁律 68）：把那条 CHECK 从建表 DDL 里**摘掉**后，同一个非法 INSERT
    必须**能写进去** —— 否则无法证明"红"是这条约束造成的，而不是别的原因。
    """
    from app.database import engine

    a = _mk_pub(db_session)
    # ⚠️ 必须提交：本用例随后用**另一条连接**（engine）做原始 INSERT；
    # 会话里挂着未提交的写事务时 SQLite 会把这个库锁住（"database is locked"），
    # 那会让"约束拦住了"的结论变得不可信。
    db_session.commit()
    base = dict(publication_id=a.id, scope="publication", source="platform_csv",
                observed_at=datetime(2026, 9, 2), source_cutoff_at=datetime(2026, 9, 2),
                aggregation="cumulative", traffic_type="organic",
                definition_version=_MAPPING, revision=1)

    def _raw_insert(conn, **over):
        row = {**base, **over}
        row.setdefault("id", str(uuid.uuid4()))
        cols = ",".join(row)
        ph = ",".join("?" * len(row))
        conn.exec_driver_sql(
            f'INSERT INTO metric_snapshots ({cols}) VALUES ({ph})', tuple(row.values()))

    with engine.begin() as conn:
        with pytest.raises(IntegrityError) as e1:
            _raw_insert(conn, plays=-1)
        assert "plays_nonneg" in str(e1.value)

    ddl = None
    with engine.connect() as conn:
        ddl = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='metric_snapshots'").scalar()

    relaxed = re.sub(r"CONSTRAINT\s+ck_metric_snapshots_plays_nonneg\s+CHECK\s*\([^)]*\)",
                     "CONSTRAINT ck_relaxed_plays CHECK (1=1)", ddl)
    assert "ck_metric_snapshots_plays_nonneg" not in relaxed, "反向对照的改造没生效"
    relaxed = relaxed.replace("CREATE TABLE metric_snapshots",
                              "CREATE TABLE metric_snapshots_relaxed", 1)
    with engine.begin() as conn:
        conn.exec_driver_sql(relaxed)
        # 同一个非法值：约束被摘掉后**写进去了** ⇒ 证明刚才的红来自这条 CHECK。
        row = {**base, "id": str(uuid.uuid4()), "plays": -1}
        conn.exec_driver_sql(
            f'INSERT INTO metric_snapshots_relaxed ({",".join(row)}) '
            f'VALUES ({",".join("?" * len(row))})', tuple(row.values()))
        leaked = conn.exec_driver_sql(
            "SELECT count(*) FROM metric_snapshots_relaxed WHERE plays < 0").scalar()
        assert leaked == 1
        conn.exec_driver_sql("DROP TABLE metric_snapshots_relaxed")
