# -*- coding: utf-8 -*-
"""P9 批次 3：**内容侧行动回执 + 被下一轮引用** —— 验收 T36 第三段。

判据原文（`04:270`，逐字取，不从实现反推）：

> 至少一个**经店主确认**的适当行动形成回执，**并被下一轮研究/拍摄任务引用**；
> 可以是补拍或继续观察，**不要求激活策略或改评分**。

这句话拆成四个可判定点，每个点都有一层用例：

| 原文片段 | 判定点 | 本文件哪层 |
|---|---|---|
| 「经店主确认」 | 写不出系统占位名；`decided_at` 不接受调用方传入 | 2 |
| 「适当行动」 | 必须是补拍或继续观察，且带**真实存在**的依据 | 3 |
| 「形成回执」 | 幂等：同一份决定只留一行 | 5 |
| 「被下一轮…引用」 | 挂在更早那轮 / 同一轮都被拒 | 4 |
| 「不要求激活策略或改评分」 | 表里**没有**这类列，接口里**没有**这类动作 | 1 |

另有四层是"接进去没有"：追溯（6）、移交件（7）、HTTP（8）、只读（9）。

⚠️ 为什么第 1 层要扫**表结构**而不是扫服务代码：``score_delta`` 这类列一旦被加进来，
   不是靠"服务层不写"就能防住的 —— 换个脚本照样写。列不存在才是结构保证。
"""
from __future__ import annotations

import ast
import inspect
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import engine
from app.main import app
from app.services import content_actions as CA
from app.services import handover as HO
from app.services import trace as TR

import p9_fixtures as FX
from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具

_SERVICE = Path(__file__).resolve().parents[1] / "app" / "services" / "content_actions.py"

#: 清理顺序：先子表（引用）再父表（回执），最后是链上的表。
_TABLES = (
    "content_brief_receipt_refs", "content_action_receipts",
    "selection_feedback", "analysis_runs", "metric_snapshots",
    "content_evidence", "publications", "video_outs", "edit_plans",
    "content_brief_shot_states", "content_briefs",
    "asset_shots", "asset_products", "assets",
    "product_fact_versions", "product_variants", "content_products",
    "source_product_links", "template_versions", "template_families",
)


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe() -> None:
        with engine.begin() as conn:
            for table in _TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _basis(fx) -> list[str]:
    """一条真实存在的依据（指向本链的分析）。"""
    return [f"analysis:{fx['analysis'].id}"]


def _chain_with_receipt(db, tmp_path, *, cite: bool = True, **kw):
    """完整链 + 行动回执（可选：是否挂到下一轮）。

    ⚠️ 用 ``srid`` 区分商品：测试库持久，两个用例之间若复用同一个 srid，
    ``source_product_links`` 的映射会把两条链连到同一个源记录上。
    """
    fx = FX.build_chain(db, tmp_path, srid=kw.pop("srid", uuid.uuid4().hex[:12]), **kw)
    receipt = FX.make_action_receipt(db, fx["product"], basis=_basis(fx),
                                     from_brief=fx["brief"])
    fx["receipt"] = receipt
    fx["next_brief"] = FX.make_next_round_brief(db, fx["variant"], receipt,
                                                note="第 3 镜补拍") if cite else None
    return fx


def _age(db, brief, *, seconds: int = 3600) -> None:
    """把任务书的时间**挪到过去** —— 专门用来构造「挂到了更早一轮」。

    只改本用例的造数，不改实现：真实业务里 ``created_at`` 由服务端取，
    测试要造一个"回执之后才该被挂、但实际更早"的任务书，只能这么造。
    """
    brief.created_at = datetime.utcnow() - timedelta(seconds=seconds)
    db.commit()


# ================================================================ 1. 不越权（结构保证）
def test_receipt_table_has_no_score_or_strategy_columns():
    """T36「不要求激活策略或改评分」—— 表里**没有**这类列，才叫结构保证。"""
    cols = set(models.ContentActionReceipt.__table__.columns.keys())
    for forbidden in ("score", "score_delta", "rating", "strategy",
                      "strategy_version_id", "activated_at", "applied",
                      "status", "weight"):
        hits = [c for c in cols if forbidden in c]
        assert hits == [], f"回执表出现了不该有的列 {hits}"


def test_action_kinds_are_exactly_two():
    """原文「可以是补拍或继续观察」—— 封闭集合，且**不含**策略/评分动作。"""
    assert set(models.ACTION_KINDS) == {"RESHOOT", "KEEP_OBSERVING"}
    for forbidden in ("ACTIVATE_STRATEGY", "RESCORE", "ADJUST_SCORE", "APPLY"):
        assert forbidden not in models.ACTION_KINDS


def test_no_public_function_applies_or_scores():
    """服务层没有"应用/生效/改分"的入口 —— 没有入口就没有假装闭环的地方。"""
    public = [n for n in dir(CA) if not n.startswith("_")]
    for forbidden in ("apply", "activate", "rescore", "adjust", "commit_score"):
        hits = [n for n in public if forbidden in n.lower()]
        assert hits == [], f"出现了越权入口 {hits}"


def test_db_check_is_declared_in_model_and_migration():
    """``decided_by`` 的人名校验必须同时声明在**模型**与**迁移**里。

    ⚠️ 为什么不只靠上一条（``pytest.raises(IntegrityError)``）：测试库是**持久**的，
    ``create_all`` 不会重建已存在的表 —— 删掉模型里的 CHECK 之后，库上的旧约束
    还在，那条用例照样绿（P9.3 注入实测撞到：``drop_decided_by_check`` 打不响）。
    所以"约束声明在不在"必须**看源码**，这是它能被证伪的唯一形式。

    两处都要有：模型管"测试库怎么建"，迁移管"生产库怎么建"。只改一处，
    另一个环境里就没这道门。
    """
    root = Path(__file__).resolve().parents[1]
    sources = {
        "模型": (root / "app" / "models.py").read_text(encoding="utf-8"),
        "迁移": (root / "alembic" / "versions"
                 / "p9a1r0e0c0i1_content_actions.py").read_text(encoding="utf-8"),
    }
    for where, src in sources.items():
        assert "ck_content_action_receipts_decided_by_human" in src, where
        assert "RESERVED_ACTORS" in src, where
        # 判定必须真的按"小写去空格后比对"，不是只放个约束名
        assert "lower(trim(decided_by))" in src, where


def test_db_check_rejects_system_actor_even_if_service_is_bypassed(db, tmp_path):
    """DB 层是**护栏**：绕过服务层直接插，也写不进 ``system``。

    ⚠️ 这条不是在重复服务层的判据（铁律 68 的反面），它测的是**另一条路径**：
    服务层被绕过时（脚本、迁移、手工 UPDATE）还有没有拦住。
    """
    from sqlalchemy.exc import IntegrityError

    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    row = models.ContentActionReceipt(
        id=str(uuid.uuid4()), schema_version=models.ACTION_SCHEMA_VERSION,
        product_id=fx["product"].id, action="RESHOOT",
        decided_by="system", decided_at=datetime.utcnow(),
        basis=["analysis:x"], basis_count=1,
        receipt_hash="a" * 64, created_at=datetime.utcnow())
    db.add(row)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ================================================================ 2. 经店主确认
def test_decided_by_is_required(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    with pytest.raises(CA.ActionError) as exc:
        CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                          decided_by="   ", basis=_basis(fx))
    assert exc.value.code == "DECIDED_BY_REQUIRED"


@pytest.mark.parametrize("who", ["system", "AUTO", "bot", " Platform ", "api"])
def test_system_placeholders_are_refused(db, tmp_path, who):
    """大小写、前后空格都不放过 —— 否则 ``"System "`` 就能绕过。"""
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    with pytest.raises(CA.ActionError) as exc:
        CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                          decided_by=who, basis=_basis(fx))
    assert exc.value.code == "DECIDED_BY_NOT_HUMAN"


def test_decided_at_cannot_be_supplied_by_the_caller():
    """回执时间取**服务端**：允许传入就等于允许"补记昨天的决定"，
    而「必须是下一轮」正是按这个时间判的 —— 一个填早的日期能绕过它。"""
    params = inspect.signature(CA.create_receipt).parameters
    assert "decided_at" not in params, "create_receipt 不该接受 decided_at"


def test_server_sets_decided_at(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    before = datetime.utcnow()
    receipt = FX.make_action_receipt(db, fx["product"], basis=_basis(fx))
    assert receipt.decided_at >= before - timedelta(seconds=2)
    assert receipt.decided_at <= datetime.utcnow() + timedelta(seconds=2)


def test_unknown_action_is_refused(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    with pytest.raises(CA.ActionError) as exc:
        CA.create_receipt(db, product_id=fx["product"].id, action="ACTIVATE_STRATEGY",
                          decided_by="店主-小陈", basis=_basis(fx))
    assert exc.value.code == "INVALID_ACTION"


# ================================================================ 3. 适当行动要有依据
def test_basis_is_required(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    with pytest.raises(CA.ActionError) as exc:
        CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                          decided_by="店主-小陈", basis=[])
    assert exc.value.code == "BASIS_REQUIRED"


@pytest.mark.parametrize("bad", ["analysis", "made_up:123", "analysis:"])
def test_malformed_basis_is_refused(db, tmp_path, bad):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    with pytest.raises(CA.ActionError) as exc:
        CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                          decided_by="店主-小陈", basis=[bad])
    assert exc.value.code == "INVALID_BASIS"


def test_basis_must_point_to_a_real_row(db, tmp_path):
    """指向一个不存在的分析 = 引用一个不存在的理由。"""
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    with pytest.raises(CA.ActionError) as exc:
        CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                          decided_by="店主-小陈", basis=[f"analysis:{uuid.uuid4()}"])
    assert exc.value.code == "BASIS_NOT_FOUND"


def test_basis_fingerprint_ignores_order_and_duplicates(db, tmp_path):
    """同一组依据换个顺序、重复写两遍，必须算出**同一个**哈希。

    否则"重复提交返回原回执"会变成两个回执，而两条看起来都对。
    """
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    a = f"analysis:{fx['analysis'].id}"
    b = f"snapshot:{fx['snapshot'].id}"
    h1 = CA.compute_receipt_hash(product_id=fx["product"].id, action="RESHOOT",
                                 basis=sorted([a, b]), decided_by="店主-小陈",
                                 reason=None)
    h2 = CA.compute_receipt_hash(product_id=fx["product"].id, action="RESHOOT",
                                 basis=sorted([b, a, b]), decided_by=" 店主-小陈 ",
                                 reason=None)
    assert h1 == h2


# ================================================================ 4. 必须是下一轮
def test_cannot_cite_the_round_the_decision_came_from(db, tmp_path):
    """挂在**回执依据的那一轮**上不算「下一轮」—— 否则"引用"只是自指。"""
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    receipt = FX.make_action_receipt(db, fx["product"], basis=_basis(fx),
                                     from_brief=fx["brief"])
    with pytest.raises(CA.ActionError) as exc:
        CA.link_receipt(db, brief_id=fx["brief"].id, receipt_id=receipt.id)
    assert exc.value.code == "NOT_A_LATER_ROUND"


def test_cannot_cite_an_earlier_round(db, tmp_path):
    """挂在**回执之前**生成的一轮上，是事后补一条好看的关系。

    ⚠️ 必须用**不同 objective** 造"另一条链"：``generate_brief`` 对同输入是幂等的，
    同一个变体再调一次只会拿回**同一行**（P9.3 实测撞过 —— 那时把 created_at
    挪早的是整条链自己，用例绿得毫无意义）。
    """
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    older = FX.make_brief(db, fx["variant"], objective="上一轮（更早）")
    assert older.id != fx["brief"].id, "造数失败：拿回的是同一行"
    _age(db, older, seconds=3600)
    receipt = FX.make_action_receipt(db, fx["product"], basis=_basis(fx),
                                     from_brief=fx["brief"])
    with pytest.raises(CA.ActionError) as exc:
        CA.link_receipt(db, brief_id=older.id, receipt_id=receipt.id)
    assert exc.value.code == "NOT_A_LATER_ROUND"


def test_citing_the_next_round_works(db, tmp_path):
    fx = _chain_with_receipt(db, tmp_path)
    refs = CA.refs_of_receipt(db, fx["receipt"].id)
    assert [r.brief_id for r in refs] == [fx["next_brief"].id]
    assert refs[0].note == "第 3 镜补拍"


def test_next_version_of_the_same_brief_key_counts_as_later(db, tmp_path):
    """同一份任务书链的**更高版本**算下一轮，且按版本号判、不按时间判。

    版本号是业务顺序；时间可能因为补录、迁移、钟差而失真。
    """
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    receipt = FX.make_action_receipt(db, fx["product"], basis=_basis(fx),
                                     from_brief=fx["brief"])
    nxt = FX.make_next_round_brief(db, fx["variant"], receipt)
    assert nxt.brief_key == fx["brief"].brief_key
    assert nxt.version > fx["brief"].version
    assert [r.brief_id for r in CA.refs_of_receipt(db, receipt.id)] == [nxt.id]


def test_cross_product_citation_is_refused(db, tmp_path):
    """跨商品引用会让追溯指到另一条链上。"""
    fx = _chain_with_receipt(db, tmp_path, cite=False)
    other = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12],
                           name="另一个商品")
    with pytest.raises(CA.ActionError) as exc:
        CA.link_receipt(db, brief_id=other["brief"].id,
                        receipt_id=fx["receipt"].id)
    assert exc.value.code == "CROSS_PRODUCT_REF"


def test_brief_without_product_is_refused(db, tmp_path):
    fx = _chain_with_receipt(db, tmp_path, cite=False)
    orphan = FX.make_brief(db, fx["variant"])
    orphan.product_ids = []
    db.commit()
    with pytest.raises(CA.ActionError) as exc:
        CA.link_receipt(db, brief_id=orphan.id, receipt_id=fx["receipt"].id)
    assert exc.value.code == "BRIEF_WITHOUT_PRODUCT"


# ================================================================ 5. 幂等
def test_same_decision_twice_returns_the_same_row(db, tmp_path):
    """⚠️ 钉「同一个 id」＋「库里只有一行」。

    P8.4 的教训：只钉"两次都 200/201"的用例，在幂等**从未生效**时也是绿的。
    """
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    kwargs = dict(product_id=fx["product"].id, action="RESHOOT",
                  decided_by="店主-小陈", basis=_basis(fx), reason="第 3 镜看不清")
    first, created1 = CA.create_receipt(db, **kwargs)
    second, created2 = CA.create_receipt(db, **kwargs)
    assert (created1, created2) == (True, False)
    assert first.id == second.id
    assert db.query(models.ContentActionReceipt).filter(
        models.ContentActionReceipt.product_id == fx["product"].id).count() == 1


def test_a_different_reason_is_a_new_receipt(db, tmp_path):
    """换了理由就是另一个决定 —— 两条都留着，谁先谁后看 decided_at。"""
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    a, _ = CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                             decided_by="店主-小陈", basis=_basis(fx), reason="A")
    b, created = CA.create_receipt(db, product_id=fx["product"].id, action="RESHOOT",
                                   decided_by="店主-小陈", basis=_basis(fx), reason="B")
    assert created is True and a.id != b.id


def test_same_citation_twice_keeps_one_row(db, tmp_path):
    fx = _chain_with_receipt(db, tmp_path)
    ref, created = CA.link_receipt(db, brief_id=fx["next_brief"].id,
                                   receipt_id=fx["receipt"].id)
    assert created is False
    assert ref.brief_id == fx["next_brief"].id
    assert db.query(models.ContentBriefReceiptRef).count() == 1


# ================================================================ 6. 接进追溯
def test_trace_stops_waiting_for_the_owner_once_a_receipt_exists(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    before = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    assert [w["code"] for w in before["waiting"]] == ["WAITING_ACTION_RECEIPT"]

    FX.make_action_receipt(db, fx["product"], basis=_basis(fx), from_brief=fx["brief"])
    after = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    assert "WAITING_ACTION_RECEIPT" not in [w["code"] for w in after["waiting"]]
    # 有回执但还没被引用 ⇒ 换成另一个等待码，**不是变空**
    assert [w["code"] for w in after["waiting"]] == ["WAITING_NEXT_ROUND_REF"]


def test_trace_is_quiet_once_the_receipt_is_cited(db, tmp_path):
    fx = _chain_with_receipt(db, tmp_path)
    out = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    assert [w["code"] for w in out["waiting"]] == []
    assert out["actions"]["counts"] == {"receipts": 1, "cited": 1,
                                       "cited_by_this_brief": 0}


def test_trace_lists_every_round_that_cited_the_receipt(db, tmp_path):
    """一条回执可以被**好几轮**引用 —— 这正是关系放在引用表上的理由。"""
    fx = _chain_with_receipt(db, tmp_path)
    second = FX.make_next_round_brief(db, fx["variant"], fx["receipt"], note="再补一次")
    out = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    row = out["actions"]["receipts"][0]
    assert row["cited_count"] == 2
    assert {c["brief_id"] for c in row["cited_by"]} == {fx["next_brief"].id, second.id}
    # 每一轮引用都写清"凭什么连上"
    assert all(c["via"] == "content_brief_receipt_refs.brief_id"
               for c in row["cited_by"])


def test_trace_marks_the_citation_link_with_a_real_column(db, tmp_path):
    fx = _chain_with_receipt(db, tmp_path)
    out = TR.trace_chain(db, anchor_kind="brief", anchor_id=fx["next_brief"].id)
    hops = [l for l in out["links"] if l["via"].startswith("content_brief_receipt_refs")]
    assert hops, "引用关系没有出现在 links 里 ⇒ 追溯看不见这一跳"
    # 边的方向是「回执 → 这一轮任务书」：上一轮的决定被这一轮指回。
    assert all(h["to"].startswith("brief:") for h in hops)
    assert all(h["from"].startswith("receipt:") for h in hops)
    assert out["actions"]["counts"]["cited_by_this_brief"] == 1


def test_basis_edges_are_actually_connected(db, tmp_path):
    """依据在链上时，回执必须真有一条边连到那个分析。

    ⚠️ 这条是给「``_ref()`` 与裸 ``id`` 混用」那个坑配的**反向对照**：
    集合用错时边会**静默消失** —— 图里"只是少了几条边"，别处的断言
    （查的是引用边、不是依据边）照样绿。本批实测撞过一次。
    """
    fx = _chain_with_receipt(db, tmp_path)
    out = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    edges = [l for l in out["links"] if l["via"] == "content_action_receipts.basis"]
    assert len(edges) == 1, edges
    assert edges[0]["from"] == f"analysis:{fx['analysis'].id}"
    assert edges[0]["to"] == f"receipt:{fx['receipt'].id}"
    # ``basis`` 是 JSON 列表包含关系，没有外键 ⇒ 精度必须标成 shared_list
    assert edges[0]["via_kind"] == "shared_list"
    # 依据就在本链上 ⇒ 不该被报成"链外"
    assert out["actions"]["external_basis"] == []
    assert out["actions"]["receipts"][0]["basis_outside_this_chain"] == []


def test_basis_outside_the_chain_is_named_not_faked(db, tmp_path):
    """依据指向**另一轮**的分析时：点名它，不硬连一条指向不存在节点的边。"""
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    other = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12],
                           name="另一个商品")
    # ⚠️ 跨商品的依据能过校验（依据只要真实存在即可），但在这条链上是"链外"。
    receipt = FX.make_action_receipt(db, fx["product"],
                                     basis=[f"analysis:{other['analysis'].id}"])
    out = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    row = out["actions"]["receipts"][0]
    assert row["receipt_id"] == receipt.id
    assert row["basis_outside_this_chain"] == [f"analysis:{other['analysis'].id}"]
    assert out["actions"]["external_basis"]
    # 图仍然自洽：没有任何一条边的两端指向不存在的节点
    # ⚠️ 用 ``ref``（``kind:id``）而不是裸 ``id`` —— ``links`` 的 from/to 就是 ref 形态。
    refs = {n["ref"] for n in out["nodes"]}
    for link in out["links"]:
        assert link["from"] in refs and link["to"] in refs, link


def test_receipt_appears_as_a_node_with_the_owner_as_label(db, tmp_path):
    fx = _chain_with_receipt(db, tmp_path)
    out = TR.trace_chain(db, anchor_kind="product", anchor_id=fx["product"].id)
    node = next(n for n in out["nodes"] if n["kind"] == "receipt")
    assert node["status"] == "RESHOOT"
    assert node["label"] == "店主-小陈"
    assert node["version"] == models.ACTION_SCHEMA_VERSION
    # 回执的 schema 版本不能被"按整数收"那条路径静默丢掉（P9.1 踩过）
    assert models.ACTION_SCHEMA_VERSION in out["versions"]["schema_version"]


# ================================================================ 7. 接进移交件
def test_handover_stops_at_owner_action(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    out = HO.build(db, fx["product"].id)
    codes = [i["code"] for i in out["items"]]
    assert codes == ["WAITING_ACTION_RECEIPT"]
    assert out["verdict"] == "WAITING_BUSINESS"
    assert out["items"][0]["owner"] == "owner"
    assert "补拍" in out["items"][0]["action"]


def test_handover_then_waits_for_the_next_round(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    FX.make_action_receipt(db, fx["product"], basis=_basis(fx), from_brief=fx["brief"])
    out = HO.build(db, fx["product"].id)
    codes = [i["code"] for i in out["items"]]
    assert codes == ["WAITING_NEXT_ROUND_REF"]
    assert out["verdict"] == "WAITING_BUSINESS"


def test_handover_drops_the_action_items_once_the_receipt_is_cited(db, tmp_path):
    """行动层那两项消失 —— 但**下一轮自己的活还在**（刚排任务书，还没计划）。

    ⚠️ 这条**刻意不要求** ``items == []``，是一个诚实的边界：一旦挂上「下一轮」，
    下一轮本身就是一条新的、没走完的内容，它当然会出现在清单上。
    要求清单为空，等于要求"下一轮也瞬间做完" —— 那种绿是假的。
    """
    fx = _chain_with_receipt(db, tmp_path)
    out = HO.build(db, fx["product"].id)
    codes = [i["code"] for i in out["items"]]
    assert "WAITING_ACTION_RECEIPT" not in codes
    assert "WAITING_NEXT_ROUND_REF" not in codes
    assert "WAITING_PLAN" in codes, "下一轮刚排任务书，本来就还没计划"


def test_ready_for_acceptance_is_reachable(db, tmp_path):
    """``READY_FOR_ACCEPTANCE`` **必须可达**，否则它就是个死分支。

    构造：同一个商品的**两轮内容都跑完整条链**；回执由第一轮产生，
    挂在第二轮（更晚、不同 ``objective`` ⇒ 不同 ``brief_key``）上。
    """
    first = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12],
                           objective="首发")
    receipt = FX.make_action_receipt(db, first["product"], basis=_basis(first),
                                     from_brief=first["brief"])
    second = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12],
                            product=first["product"], objective="按回执补拍版")
    CA.link_receipt(db, brief_id=second["brief"].id, receipt_id=receipt.id,
                    note="第 3 镜补拍")

    out = HO.build(db, first["product"].id)
    assert out["items"] == [], out["items"]
    assert out["verdict"] == "READY_FOR_ACCEPTANCE"
    assert "不是" in out["verdict_note"]
    # 清单外仍有四条链上看不到的事 —— READY 不等于"没事可做"
    assert out["counts"]["checklist_items"] == len(HO.EXTRAS) == 4


# ================================================================ 8. HTTP + 接线
def test_http_create_then_idempotent(client, db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    body = {"product_id": fx["product"].id, "action": "KEEP_OBSERVING",
            "decided_by": "店主-小陈", "reason": "样本太少，先攒一轮",
            "basis": _basis(fx), "from_brief_id": fx["brief"].id}
    first = client.post("/api/v1/content-actions", json=body)
    assert first.status_code == 201, first.text
    second = client.post("/api/v1/content-actions", json=body)
    assert second.status_code == 200
    assert second.json()["receipt"]["id"] == first.json()["receipt"]["id"]
    assert second.json()["created"] is False


def test_http_system_actor_is_422(client, db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    resp = client.post("/api/v1/content-actions", json={
        "product_id": fx["product"].id, "action": "RESHOOT",
        "decided_by": "system", "basis": _basis(fx)})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "DECIDED_BY_NOT_HUMAN"


def test_http_citing_the_same_round_is_409(client, db, tmp_path):
    fx = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12])
    made = client.post("/api/v1/content-actions", json={
        "product_id": fx["product"].id, "action": "RESHOOT",
        "decided_by": "店主-小陈", "basis": _basis(fx),
        "from_brief_id": fx["brief"].id}).json()
    resp = client.post(f"/api/v1/content-actions/{made['receipt']['id']}/refs",
                       json={"brief_id": fx["brief"].id})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "NOT_A_LATER_ROUND"


def test_http_list_unknown_product_is_404(client):
    resp = client.get("/api/v1/content-actions", params={"product_id": str(uuid.uuid4())})
    assert resp.status_code == 404


def test_route_is_mounted_in_its_own_namespace():
    """按**路径段**匹配：``content-actions`` 与 ``content-evidence`` 不是一回事。"""
    paths = app.openapi()["paths"]
    mine = [p for p in paths if "content-actions" in p.split("/")]
    # 两条**路径**（`/content-actions` 与 `/content-actions/{id}/refs`），
    # 三条**操作**（POST 登记、POST 挂引用、GET 列表）。
    # 数路径而不是数操作：OpenAPI 的 paths 按路径归并，数操作会数成 3 而让人以为有三条路径。
    assert len(mine) == 2, mine
    for path in mine:
        methods = set(paths[path])
        assert methods <= {"get", "post"}, f"{path} 出现了写以外的危险方法：{methods}"
    # 不许有"应用/生效/改分"这类端点（T36：不要求激活策略或改评分）
    for path in mine:
        for forbidden in ("apply", "activate", "rescore", "score"):
            assert forbidden not in path


# ================================================================ 9. 只读边界（对追溯）
def test_trace_still_has_no_write_calls():
    """P9.3 给 trace 加了回执节点与引用跳 —— 但它仍然是**只读**的。

    这条在批 1 已有，这里再钉一次，因为本批**改的正是 trace**：
    加节点加边很容易顺手加一句"回执不存在就补一条"，那就越界了。
    """
    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "trace.py")
    tree = ast.parse(src.read_text(encoding="utf-8"))
    methods = {"add", "add_all", "delete", "commit", "flush", "merge",
               "bulk_save_objects", "bulk_insert_mappings", "execute", "exec_driver_sql"}
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            recv = node.func.value
            if (isinstance(recv, ast.Name) and recv.id == "db"
                    and node.func.attr in methods):
                hits.append((node.lineno, node.func.attr))
    assert hits == [], f"trace.py 出现了写调用：{hits}"
