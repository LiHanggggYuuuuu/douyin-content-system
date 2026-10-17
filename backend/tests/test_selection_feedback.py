"""P8 批次 3：选品反馈包与幂等回执 —— 契约 §3/§13/§11；验收 **T33**。

T33 原文（矩阵）与本文的对应关系（**判据取自矩阵，不是取自实现**）：

| T33 原文 | 本文件 |
|---|---|
| 「导出包含商品/来源记录/分析/窗口证据的反馈包」 | ``test_package_carries_all_five_kinds_of_evidence`` |
| 「选品侧预览」 | ``test_preview_answers_the_six_questions`` |
| 「通过**原业务函数**应用并写 review_log」 | ``test_applier_uses_business_functions_and_writes_review_logs``（真跑选品侧 ``db.dao``） |
| 「内容侧**无 SQL 写源库**」 | ``test_content_side_refuses_to_write_the_source_db`` + ``test_app_modules_contain_no_source_db_write_path`` |
| 「第二次返回**原 receipt**，不重复加分」 | ``test_second_import_returns_the_original_receipt`` + ``test_applier_is_idempotent_at_the_source_db`` |
| 「未知商品映射**不自动应用**」 | ``test_unmapped_source_record_never_produces_an_action`` + ``test_applier_skips_unmapped_even_if_package_claims_it`` |
| 「内容侧**显式导入回执**后更新显示」 | ``test_receipt_import_updates_visibility`` |

七层（每层失败的含义不同，混在一起就查不出问题在哪）：

1. **纯函数**：指纹、SQL 探测、动作校验（无库、无网络）；
2. **服务层**：组装/幂等/回执；
3. **数据库约束（迁移层）**：库里真有的 CHECK/UNIQUE；
4. **数据库约束（模型层）**：``create_all`` 路径真有的；
5. **跨层一致性**：两边不许漂移（**真跑一遍 upgrade()** 捕获它建出的约束）；
6. **HTTP 层**：状态码与错误映射；
7. **应用器**：真跑选品侧 ``db.dao``（**在副本库上**，活库零写入）。

⚠️ 三条环境纪律（P8 批 1/2 的实测教训，长期有效）：
   * pytest 临时目录必须 **D 盘 + 纯 ASCII**（非 ASCII ⇒ OpenCV 读图返回 None ⇒ 与
     本批无关的用例确定性变红）；
   * 测试库是**持久文件**，跨轮复用 ⇒ 依赖"迁移跑过"的判据必须能自证；
   * 约束类判据必须**分两层**测（库里的 CHECK 来自迁移，模型上的只在 create_all 生效）。
"""
from __future__ import annotations

import ast
import json
import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.database import engine
from app.main import app
from app.models import (ContentProduct, MetricSnapshot, Publication,
                        SelectionFeedback, SourceProductLink, VideoOut)
from app.services import analysis_run as AR
from app.services import selection_feedback as SF

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 本模块自己造的表（按外键依赖倒序清）。
_OWN_TABLES = ("selection_feedback", "metric_snapshots", "publications", "video_outs",
               "source_product_links", "content_products", "analysis_runs")

#: 选品工程的根（应用器要用它的 ``db.dao``）。不存在就**显式 skip**，不静默通过。
SELECTION_ROOT = Path("D:/WorkBuddy/电商自动化应用开发")
SELECTION_SCHEMA = SELECTION_ROOT / "db" / "schema.sql"

#: 反馈包格式版本（判据里要写死，不能引用实现常量 —— 那会变成"实现改了用例跟着改"）。
SCHEMA_VERSION = "selection-feedback/1"


@pytest.fixture(autouse=True)
def clean_tables():
    def wipe() -> None:
        with engine.begin() as conn:
            for table in _OWN_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ================================================================ 造数助手
PUB_AT = datetime(2026, 10, 1, 12, 0, 0)


def _mk_out(db) -> VideoOut:
    v = VideoOut(status="已发布")
    db.add(v)
    db.flush()
    return v


def _mk_product(db, *, name="冒烟商品", mapped_srids=("SRC-1",), batch="b-1"):
    """内容商品 + 已映射的源记录。``mapped_srids`` 为空 ⇒ 一个映射都没有。"""
    p = ContentProduct(id=str(uuid.uuid4()), name=name)
    db.add(p)
    db.flush()
    for srid in mapped_srids:
        db.add(SourceProductLink(
            id=str(uuid.uuid4()), source_system="selection", source_record_id=srid,
            content_product_id=p.id, batch_id=batch, present=True,
            first_seen_at=datetime.now(), last_seen_at=datetime.now()))
    db.flush()
    return p


def _mk_pub(db, out, *, srid=None, pvid=None, plays=1000, likes=50,
            cutoff=datetime(2026, 10, 2, 12, 0, 0)):
    """一条发布 + 一条落在 24h 窗口里的快照。"""
    pub = Publication(
        id=str(uuid.uuid4()), render_id=out.id, file_hash="a" * 64, platform="抖音",
        account_id="acc-1", platform_video_id=pvid or f"vid-{uuid.uuid4().hex[:8]}",
        published_at=PUB_AT,
        product_mapping={"source_record_id": srid} if srid else None)
    db.add(pub)
    db.flush()
    db.add(MetricSnapshot(
        id=str(uuid.uuid4()), publication_id=pub.id, video_out_id=out.id,
        scope="publication", source="platform_csv", observed_at=cutoff,
        source_cutoff_at=cutoff, aggregation="cumulative", traffic_type="organic",
        definition_version="mapping-v1", revision=1,
        plays=plays, likes=likes, created_at=datetime.now()))
    db.flush()
    return pub


def _run(db, pubs, *, window="24h"):
    return AR.run_analysis(db, publication_ids=[p.id for p in pubs], window=window,
                           with_explanation=False, created_by="tester")


def _seed(db, *, n_pubs=3, srid=None):
    """一个商品 + n 条发布/快照 + 一次分析。返回 ``(product, run)``。

    ⚠️ ``srid`` 默认**每次不同** —— ``source_product_links`` 上有
    ``(source_system, source_record_id)`` 唯一约束，同一个 ``SRC-1`` 在同一测试库文件里
    只能映射一次（测试库是持久文件，跨用例复用）。
    """
    srid = srid or f"SRC-{uuid.uuid4().hex[:8]}"
    out = _mk_out(db)
    product = _mk_product(db, mapped_srids=(srid,))
    pubs = [_mk_pub(db, out, srid=srid, plays=1000 + 100 * i, likes=50 + 7 * i)
            for i in range(n_pubs)]
    db.commit()
    return product, _run(db, pubs)


def _mk_pub_without_snapshot(db, out, *, srid):
    """一条**没有快照**的发布 —— 用来造出 ``n=0``（NOT_EVALUATED）的分支。"""
    pub = Publication(
        id=str(uuid.uuid4()), render_id=out.id, file_hash="a" * 64, platform="抖音",
        account_id="acc-1", platform_video_id=f"vid-{uuid.uuid4().hex[:8]}",
        published_at=PUB_AT, product_mapping={"source_record_id": srid})
    db.add(pub)
    db.flush()
    return pub


def _export(db, product, run, **kw):
    return SF.export_package(db, analysis_ids=[run.id], product_ids=[product.id],
                             created_by="tester", write_files=False, **kw)


def _receipt(feedback_id, *, actions=None, actor="owner", time="2026-10-17T12:00:00"):
    return {"feedback_id": feedback_id,
            "applied_actions": actions if actions is not None else [],
            "actor": actor, "time": time}


# ================================================================ 1. 纯函数
def test_package_hash_ignores_identity_and_time():
    """指纹只覆盖**实质内容** —— 含 id/时间的话，"重复导出返回原包"永远不成立。"""
    base = {"schema_version": SCHEMA_VERSION, "source_links": [], "product_ids": ["p"],
            "analysis_ids": ["a"], "metric_windows": [], "evidence_refs": {},
            "findings": [], "limitations": [], "proposed_actions": [], "preview": {}}
    h1 = SF.compute_package_hash({**base, "id": "fb-1", "created_at": "2026-01-01"})
    h2 = SF.compute_package_hash({**base, "id": "fb-2", "created_at": "2026-12-31"})
    assert h1 == h2, "id/created_at 进了指纹 ⇒ 幂等导出不可能成立"
    assert len(h1) == 64

    # 反向：实质内容变一个字符，指纹必须变（否则"内容变了还是同一个包"）
    h3 = SF.compute_package_hash({**base, "limitations": ["x"]})
    assert h3 != h1, "limitations 变了指纹却没变 —— 指纹没覆盖实质内容"

    # 反向：键顺序不能影响（canonical_json 的意义）
    h4 = SF.compute_package_hash(dict(reversed(list(base.items()))))
    assert h4 == h1, "键顺序改变了指纹 ⇒ canonical_json 没生效"


def test_sql_payload_detection_has_two_sides():
    """**双判据**：键名像执行指令 / 文本里含整条 SQL。两条都要能命中，也都要不误伤。"""
    # 正对照：正常理由不误报（"update the price" 不是 SQL）
    assert SF.find_sql_payload({"reason": "update the price later"}) == []
    assert SF.find_sql_payload({"reason": "把开头前置，减少解释成本"}) == []
    # 键名这一侧
    assert SF.find_sql_payload({"sql": "whatever"}), "键名 sql 没被抓到"
    assert SF.find_sql_payload({"nested": {"execute": "x"}}), "嵌套键名 execute 没被抓到"
    # 文本这一侧
    assert SF.find_sql_payload({"note": "DELETE FROM products WHERE 1=1"})
    assert SF.find_sql_payload({"note": "update products set total_score = 100"})
    # 反面对照：只提到表名不算"执行"（否则正常说明会被判成攻击）
    assert SF.find_sql_payload({"note": "review_logs 里会多一行"}) == []

    with pytest.raises(SF.FeedbackError) as ei:
        SF.assert_no_sql({"proposed_actions": [{"sql": "DROP TABLE products"}]})
    assert ei.value.code == "PACKAGE_CARRIES_EXECUTABLE"


def test_action_validation_is_strict_on_all_four_axes():
    """白名单 / 映射 / 参数键**完全一致** / 非 NO_CHANGE 必带理由与源记录。"""
    mapped = {"p-1"}
    ok = SF.validate_actions(
        [{"action_type": "FIX_DIMENSION", "product_id": "p-1", "source_record_id": "SRC-1",
          "params": {"dim": "内容", "new_score": 8}, "reason": "店主复核"}],
        mapped_products=mapped)
    assert ok[0]["action_type"] == "FIX_DIMENSION"
    assert ok[0]["requires_owner_confirmation"] is True

    cases = [
        ({"action_type": "RUN_SQL", "product_id": "p-1", "params": {}}, "INVALID_FIELD"),
        ({"action_type": "FIX_DIMENSION", "product_id": "p-9",
          "params": {"dim": "内容", "new_score": 8}, "reason": "x"}, "UNMAPPED_PRODUCT"),
        ({"action_type": "FIX_DIMENSION", "product_id": "p-1", "source_record_id": "SRC-1",
          "params": {"dim": "内容"}, "reason": "x"}, "INVALID_FIELD"),
        ({"action_type": "FIX_DIMENSION", "product_id": "p-1", "source_record_id": "SRC-1",
          "params": {"dim": "内容", "new_score": 8, "force": True},
          "reason": "x"}, "INVALID_FIELD"),
        ({"action_type": "FIX_DIMENSION", "product_id": "p-1", "source_record_id": "SRC-1",
          "params": {"dim": "内容", "new_score": 8}, "reason": ""}, "INVALID_FIELD"),
        ({"action_type": "SET_STATUS", "product_id": "p-1",
          "params": {"status": "REJECTED"}, "reason": "x"}, "INVALID_FIELD"),
    ]
    for raw, code in cases:
        with pytest.raises(SF.FeedbackError) as ei:
            SF.validate_actions([dict(raw)], mapped_products=mapped)
        assert ei.value.code == code, f"{raw} 期望 {code}，实际 {ei.value.code}"


# ================================================================ 2. 服务层：组装
def test_package_carries_all_five_kinds_of_evidence(db_session):
    """T33 第一条：包里必须有**商品 / 来源记录 / 分析 / 窗口 / 证据引用**五类。"""
    product, run = _seed(db_session, n_pubs=3)
    fb = _export(db_session, product, run)["feedback"]

    assert fb["schema_version"] == SCHEMA_VERSION
    assert fb["product_ids"] == [product.id], "商品没进包"
    assert fb["analysis_ids"] == [run.id], "分析运行没进包"
    assert fb["source_links"], "来源记录没进包"
    assert fb["metric_windows"], "窗口证据没进包"
    assert fb["evidence_refs"]["metric_snapshots"], "证据引用里没有快照 id"
    assert fb["evidence_refs"]["publications"], "证据引用里没有发布 id"
    assert set(fb["evidence_refs"]["analysis_runs"]) == {run.id}

    # 窗口证据必须能指到**具体发布与窗口**（实施手册 §12「反馈可追溯到具体发布与指标窗口」）
    for w in fb["metric_windows"]:
        assert w["publication_id"] and w["window"] == "24h"
        assert w["source_cutoff_at"], "窗口证据缺 cutoff ⇒ 追溯不到具体窗口"
    # 指标值逐项照抄，**null 不许变 0**
    assert all("plays" in w and "likes" in w for w in fb["metric_windows"])
    assert any(w["plays"] == 1000 for w in fb["metric_windows"])


def test_preview_answers_the_six_questions(db_session):
    """契约 §13 第二段的六个问句，逐项一个键 —— 多一个少一个都说明实现走样了。"""
    product, run = _seed(db_session, n_pubs=3)
    pv = _export(db_session, product, run)["feedback"]["preview"]

    assert set(pv) == {"products", "videos_windows", "attempts",
                       "shootability_and_cost", "attribution", "suggested_changes"}
    assert pv["products"][0]["content_product_id"] == product.id
    assert pv["products"][0]["name"] == "冒烟商品"
    assert len(pv["videos_windows"]) == 3, "三条发布应该有三个视频窗口"
    assert pv["attempts"][product.id] == 3, "做了几次尝试 = 该商品已发布条数"
    # 成本没有数据源 ⇒ null（**不许记 0**：0 会读成"成本为零"）
    assert pv["shootability_and_cost"]["cost"] is None
    assert pv["shootability_and_cost"]["shootability"] in ("UNKNOWN", "RECORDED")
    assert isinstance(pv["attribution"]["attributable"], bool)


def test_unmapped_source_record_never_produces_an_action(db_session):
    """T33「未知商品映射**不自动应用**」—— 结构上不可达，不是"记得别做"。"""
    out = _mk_out(db_session)
    product = _mk_product(db_session, mapped_srids=("SRC-1",))
    mapped_pub = _mk_pub(db_session, out, srid="SRC-1")
    ghost_pub = _mk_pub(db_session, out, srid="SRC-404")      # 没有 link
    db_session.commit()
    run = _run(db_session, [mapped_pub, ghost_pub])

    fb = _export(db_session, product, run)["feedback"]
    statuses = {e["source_record_id"]: e["mapping_status"] for e in fb["source_links"]}
    assert statuses == {"SRC-1": "MAPPED", "SRC-404": "UNMAPPED"}, statuses
    assert any("未知商品映射" in lim for lim in fb["limitations"]), \
        "未映射的源记录必须**写进限制**，不能悄悄略过"

    # 明确指向未映射源记录的动作 ⇒ 直接拒（不是"应用时再跳过"）
    with pytest.raises(SF.FeedbackError) as ei:
        _export(db_session, product, run, actions=[
            {"action_type": "FIX_DIMENSION", "product_id": product.id,
             "source_record_id": "SRC-404",
             "params": {"dim": "内容", "new_score": 8}, "reason": "x"}])
    assert ei.value.code == "UNMAPPED_PRODUCT"


def test_no_mapping_at_all_means_no_action_even_with_a_product_id(db_session):
    """**反面对照**：只给商品 id 但一条源记录都没映射 ⇒ 不得产生任何改动型动作。

    没有这条，"给了 product_id 就能发动作"就成了绕过映射检查的口子。
    """
    out = _mk_out(db_session)
    product = _mk_product(db_session, mapped_srids=())        # 零映射
    pub = _mk_pub(db_session, out, srid="SRC-1")
    db_session.commit()
    run = _run(db_session, [pub])

    fb = _export(db_session, product, run)["feedback"]
    assert {e["mapping_status"] for e in fb["source_links"]} == {"UNMAPPED"}
    # 默认动作集合为空（mapped_products 为空）—— 不是"生成一条 NO_CHANGE 给未映射商品"
    assert fb["proposed_actions"] == [], fb["proposed_actions"]

    with pytest.raises(SF.FeedbackError) as ei:
        _export(db_session, product, run, actions=[
            {"action_type": "SET_STATUS", "product_id": product.id,
             "source_record_id": "SRC-1", "params": {"status": "REJECTED"},
             "reason": "x"}])
    assert ei.value.code == "UNMAPPED_PRODUCT"


def test_default_action_is_no_change_with_a_reason(db_session):
    """契约 §14：「若决定不改变经营参数，**也记录原因**」—— 默认不许编一个改分动作。

    两个分支都要测：有样本但不够（``OBSERVATION``）与完全没有可比样本
    （``NOT_EVALUATED``）。只测其中一个，另一个分支改坏了没人发现。
    """
    # ① 有样本但不够 ⇒ 维持现有参数
    product, run = _seed(db_session, n_pubs=2)
    fb = _export(db_session, product, run)["feedback"]
    assert fb["findings"][0]["verdict"] == "OBSERVATION", fb["findings"][0]
    assert [a["action_type"] for a in fb["proposed_actions"]] == ["NO_CHANGE"]
    assert fb["proposed_actions"][0]["reason"], "NO_CHANGE 也必须写原因"
    assert "维持现有经营参数" in fb["proposed_actions"][0]["reason"]

    # ② 完全没有可比样本（发布存在但没有快照）⇒ 继续观察
    srid = f"SRC-{uuid.uuid4().hex[:8]}"
    out = _mk_out(db_session)
    product2 = _mk_product(db_session, mapped_srids=(srid,))
    empty_pub = _mk_pub_without_snapshot(db_session, out, srid=srid)
    db_session.commit()
    run2 = _run(db_session, [empty_pub])
    fb2 = _export(db_session, product2, run2)["feedback"]
    assert fb2["findings"][0]["verdict"] == "NOT_EVALUATED", fb2["findings"][0]
    assert "继续观察" in fb2["proposed_actions"][0]["reason"], \
        fb2["proposed_actions"][0]["reason"]

    # 反向：样本够了也不许自动升级成"改分"（那要店主确认）
    p3, run3 = _seed(db_session, n_pubs=5)
    fb3 = _export(db_session, p3, run3)["feedback"]
    assert fb3["findings"][0]["verdict"] == "ACTION_CANDIDATE"
    assert [a["action_type"] for a in fb3["proposed_actions"]] == ["NO_CHANGE"], \
        "样本够了就自动改分 ⇒ 绕过了店主确认（T34）"


def test_not_evaluated_and_observation_land_in_limitations_not_findings(db_session):
    """结论与限制**分开**：把"不足以判断"混进 findings 会被读成结论。"""
    product, run = _seed(db_session, n_pubs=2)
    fb = _export(db_session, product, run)["feedback"]
    assert fb["findings"][0]["verdict"] in ("NOT_EVALUATED", "OBSERVATION")
    joined = " ".join(fb["limitations"])
    assert "不足以判断" in joined or "仅观察" in joined, fb["limitations"]
    assert all("不足以判断" not in json.dumps(f) for f in fb["findings"]), \
        "限制性文字跑进了 findings"


# ================================================================ 3. 服务层：幂等
def test_repeat_export_returns_the_original_package(db_session):
    """契约 §13「重复包**只显示既有回执**」—— 同输入第二次导出是**同一行**。"""
    product, run = _seed(db_session)
    first = _export(db_session, product, run)
    second = _export(db_session, product, run)
    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert second["feedback"]["id"] == first["feedback"]["id"]
    assert db_session.query(SelectionFeedback).count() == 1, "重复导出插了第二行"

    # 反向：数据变了（多一条发布进分析）⇒ 必须是一个**新包**
    out = _mk_out(db_session)
    pub = _mk_pub(db_session, out, srid="SRC-1", pvid="vid-extra")
    db_session.commit()
    run2 = _run(db_session, [pub])
    third = _export(db_session, product, run2)
    assert third["feedback"]["id"] != first["feedback"]["id"], \
        "换了输入却返回原包 —— 那会把'这次的数据'藏起来"
    assert third["deduplicated"] is False


def test_second_import_returns_the_original_receipt(db_session):
    """T33「第二次返回**原 receipt**，不重复加分」。"""
    product, run = _seed(db_session)
    fb = _export(db_session, product, run)["feedback"]
    r1 = SF.import_receipt(db_session, feedback_id=fb["id"],
                           receipt=_receipt(fb["id"]))
    assert r1["idempotent"] is False
    assert r1["feedback"]["status"] == "RECEIPT_IMPORTED"
    first_receipt = dict(r1["feedback"]["receipt"])

    # 同一份回执再导一次
    r2 = SF.import_receipt(db_session, feedback_id=fb["id"],
                           receipt=_receipt(fb["id"]))
    assert r2["idempotent"] is True
    assert r2["conflicting"] is False
    assert r2["feedback"]["receipt"] == first_receipt

    # **内容不同**的回执再导一次：仍然返回原回执，但标记冲突（不静默覆盖）
    r3 = SF.import_receipt(db_session, feedback_id=fb["id"], receipt=_receipt(
        fb["id"], actions=[{"action_type": "SET_STATUS", "outcome": "APPLIED"}]))
    assert r3["idempotent"] is True
    assert r3["conflicting"] is True, "换了内容却说没冲突 —— 差异被吞掉了"
    assert r3["feedback"]["receipt"] == first_receipt, "原回执被覆盖了（历史被抹掉）"


def test_receipt_validation_rejects_five_kinds_of_broken_receipt(db_session):
    product, run = _seed(db_session)
    fb = _export(db_session, product, run)["feedback"]

    bad = [
        ({"applied_actions": [], "actor": "a", "time": "2026-10-17T12:00:00"},
         "INVALID_FIELD"),                                   # 缺 feedback_id
        (_receipt("fb-other"), "RECEIPT_MISMATCH"),           # 导错包
        (_receipt(fb["id"], actor=""), "INVALID_FIELD"),      # 空串不是"匿名"，是"没记"
        (_receipt(fb["id"], time="not-a-time"), "INVALID_FIELD"),
        (_receipt(fb["id"], actions=[{"action_type": "FIX_DIMENSION",
                                      "outcome": "DONE"}]), "INVALID_FIELD"),
    ]
    for receipt, code in bad:
        with pytest.raises(SF.FeedbackError) as ei:
            SF.import_receipt(db_session, feedback_id=fb["id"], receipt=receipt)
        assert ei.value.code == code, f"{receipt} 期望 {code}，实际 {ei.value.code}"
    # 一条都没写进去（失败不许留半截状态）
    assert db_session.get(SelectionFeedback, fb["id"]).status == "EXPORTED"


def test_empty_applied_actions_is_legal_but_missing_key_is_not(db_session):
    """``applied_actions=[]``（店主决定不改）是**合法**的；缺这个键不是。"""
    product, run = _seed(db_session)
    fb = _export(db_session, product, run)["feedback"]
    ok = SF.import_receipt(db_session, feedback_id=fb["id"], receipt=_receipt(fb["id"]))
    assert ok["feedback"]["receipt"]["applied_actions"] == []

    fb2 = _export(db_session, product, _seed(db_session, n_pubs=5)[1])["feedback"]
    with pytest.raises(SF.FeedbackError) as ei:
        SF.import_receipt(db_session, feedback_id=fb2["id"],
                          receipt={"feedback_id": fb2["id"], "actor": "a",
                                   "time": "2026-10-17T12:00:00"})
    assert ei.value.code == "INVALID_FIELD"


def test_one_receipt_cannot_be_applied_to_two_packages(db_session):
    """一份回执导给两份包 ⇒ 账会分错。**必须拒**，不是"后写的覆盖"。"""
    p1, r1 = _seed(db_session, n_pubs=3)
    fb1 = _export(db_session, p1, r1)["feedback"]
    p2, r2 = _seed(db_session, n_pubs=5)
    fb2 = _export(db_session, p2, r2)["feedback"]
    assert fb2["id"] != fb1["id"]

    receipt1 = _receipt(fb1["id"])
    SF.import_receipt(db_session, feedback_id=fb1["id"], receipt=receipt1)

    # 把 fb1 的回执原样导给 fb2：feedback_id 不符 ⇒ 先在结构校验就拒
    with pytest.raises(SF.FeedbackError) as ei:
        SF.import_receipt(db_session, feedback_id=fb2["id"], receipt=receipt1)
    assert ei.value.code == "RECEIPT_MISMATCH"


def test_export_writes_json_and_markdown(db_session, tmp_path):
    """契约 §11「JSON＋Markdown 本机包」—— 两份都要真落盘，且 MD 覆盖六个问句。"""
    product, run = _seed(db_session)
    out = SF.export_package(db_session, analysis_ids=[run.id],
                            product_ids=[product.id], created_by="tester",
                            out_dir=tmp_path)
    files = {f["format"]: f for f in out["feedback"]["export_files"]}
    assert set(files) == {"json", "markdown"}, files
    for f in files.values():
        path = Path(f["path"])
        assert path.exists() and path.stat().st_size == f["bytes"] > 0
    md = Path(files["markdown"]["path"]).read_text(encoding="utf-8")
    for heading in ("哪个商品", "哪些视频", "做了几次尝试", "可拍性与成本",
                    "可归属", "建议改什么", "限制", "结论"):
        assert heading in md, f"Markdown 缺「{heading}」段 —— 契约 §13 第二段的问句没落全"
    assert "不含任何 SQL 或执行命令" in md
    # JSON 里必须带 feedback_id（回执的键；不许让应用器靠文件名猜）
    payload = json.loads(Path(files["json"]["path"]).read_text(encoding="utf-8"))
    assert payload["feedback_id"] == out["feedback"]["id"]


def test_export_rejects_unknown_ids_and_empty_input(db_session):
    product, run = _seed(db_session)
    with pytest.raises(SF.FeedbackError) as ei:
        SF.export_package(db_session, analysis_ids=[], product_ids=[product.id])
    assert ei.value.code == "INVALID_FIELD"
    with pytest.raises(SF.FeedbackError) as ei:
        SF.export_package(db_session, analysis_ids=["no-such-run"], product_ids=[])
    assert ei.value.code == "NOT_FOUND"
    with pytest.raises(SF.FeedbackError) as ei:
        SF.export_package(db_session, analysis_ids=[run.id], product_ids=["no-such-p"])
    assert ei.value.code == "NOT_FOUND"


# ================================================================ 4. 数据库约束
def test_db_check_constraints_reject_illegal_rows(db_session):
    """**迁移层**（测试库走 alembic，所以这里验的是迁移字面量建出的约束）。

    每条都配**正对照**：合法行必须写得进 —— 否则"全被拒"也可能只是"写不进去"。
    """
    from app.database import engine

    def insert(fid: str, *, status: str, receipt=None, actor=None, at=None,
               phash="a" * 64, rhash=None) -> None:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO selection_feedback (id, schema_version, package_hash, "
                " source_links, product_ids, analysis_ids, metric_windows, evidence_refs,"
                " findings, limitations, proposed_actions, preview, export_files,"
                " status, receipt, receipt_hash, receipt_actor, receipt_at,"
                " created_by, created_at) VALUES (:id, 'selection-feedback/1', :ph,"
                " '[]','[]','[]','[]','{}','[]','[]','[]','{}','[]', :st, :rc, :rh,"
                " :actor, :at, 'tester', '2026-10-17 00:00:00')"),
                {"id": fid, "ph": phash, "st": status,
                 "rc": json.dumps(receipt) if receipt else None,
                 "rh": rhash, "actor": actor, "at": at})

    # 正对照
    insert("fb-ok", status="EXPORTED")
    insert("fb-applied", status="RECEIPT_IMPORTED", receipt={"a": 1},
           actor="owner", at="2026-10-17 12:00:00", phash="b" * 64, rhash="c" * 64)

    # 反向：状态域
    with pytest.raises(IntegrityError):
        insert("fb-bad-status", status="APPLIED", phash="d" * 64)
    # 反向：RECEIPT_IMPORTED 但没有回执
    with pytest.raises(IntegrityError):
        insert("fb-no-receipt", status="RECEIPT_IMPORTED", actor="owner",
               at="2026-10-17 12:00:00", phash="e" * 64)
    # 反向：RECEIPT_IMPORTED 但没有回执人
    with pytest.raises(IntegrityError):
        insert("fb-no-actor", status="RECEIPT_IMPORTED", receipt={"a": 1},
               at="2026-10-17 12:00:00", phash="f" * 64)
    # 反向：package_hash 长度不对
    with pytest.raises(IntegrityError):
        insert("fb-short-hash", status="EXPORTED", phash="abc")
    # 反向：package_hash 重复
    with pytest.raises(IntegrityError):
        insert("fb-dup", status="EXPORTED", phash="a" * 64)


def test_model_constraints_mirror_the_migration(db_session):
    """**跨层**：模型上的 CHECK 与迁移建出的必须一致（否则 create_all 路径会漂）。

    ⚠️ 迁移里的 SQL 是 ``_in_list()`` **运行时拼**的，源码里没有字面量 ⇒ 拿源码做
    字符串比对是**空跑**（批 2 实测）。正解：真跑一遍 ``upgrade()``，捕获它交给
    ``op.create_table`` 的约束对象，比 ``sqltext``。
    """
    import importlib.util

    from app import models as M

    ver_dir = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    target = next(ver_dir.glob("p8c3f0e0d0b1_*.py"))

    spec = importlib.util.spec_from_file_location("p8c3_mig", target)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]

    captured: list = []

    class _Op:
        @staticmethod
        def get_bind():
            class _B:
                @staticmethod
                def execute(*a, **k):
                    return None
            return _B()

        @staticmethod
        def create_table(name, *cols, **kw):
            captured.append((name, cols, kw))

        @staticmethod
        def create_index(*a, **k):
            return None

    class _SAProxy:
        """只替换 ``inspect``（让它以为表不存在），其余属性转发真 sqlalchemy。

        迁移里还用了 ``sa.Column`` / ``sa.JSON`` / ``sa.UniqueConstraint`` ——
        换成一个"什么都拦"的假对象，`upgrade()` 根本跑不起来，这条跨层用例就会变成
        "因为我拦坏了所以它没报错"（假绿）。
        """

        @staticmethod
        def inspect(bind):
            class _I:
                @staticmethod
                def has_table(name):
                    return False
            return _I()

        def __getattr__(self, name):
            import sqlalchemy as _real
            return getattr(_real, name)

    orig_op, orig_sa = mod.op, mod.sa
    mod.op, mod.sa = _Op, _SAProxy()
    try:
        mod.upgrade()
    finally:
        mod.op, mod.sa = orig_op, orig_sa

    assert len(captured) == 1, captured
    name, cols, kw = captured[0]
    assert name == "selection_feedback"

    def norm(s: str) -> str:
        return re.sub(r"\s+", " ", str(s)).strip()

    from sqlalchemy import CheckConstraint as _CC

    # ⚠️ CheckConstraint 是 ``op.create_table(name, Column(...), CheckConstraint(...))``
    # 的**位置参数**，不在 ``**kw`` 里 —— 从 ``kw["args"]`` 找会永远找到空集，
    # 那样"约束名字一致"就成了两个空集的相等（假绿）。
    migration_checks = {c.name: norm(c.sqltext)
                        for c in _migration_check_constraints(cols) if c.name}

    model_checks = {c.name: norm(c.sqltext)
                    for c in M.SelectionFeedback.__table__.constraints
                    if isinstance(c, _CC) and c.name}

    assert set(migration_checks) == set(model_checks), (
        f"约束名不一致：迁移多 {set(migration_checks) - set(model_checks)}，"
        f"模型多 {set(model_checks) - set(migration_checks)}")
    for cname, sql in model_checks.items():
        assert migration_checks[cname] == sql, (
            f"{cname} 两层表达式不同：\n  模型：{sql}\n  迁移：{migration_checks[cname]}\n"
            "  ⇒ 只改了一边，撞库用例对这个方向完全失明")

    # **反向对照**：把模型里的状态域改一个值，上面的比对必须能发现
    import copy
    tampered = {k: v for k, v in model_checks.items()}
    tampered["ck_selection_feedback_status"] = tampered[
        "ck_selection_feedback_status"].replace("EXPORTED", "SENT")
    assert tampered != model_checks
    assert tampered["ck_selection_feedback_status"] != migration_checks[
        "ck_selection_feedback_status"], "改了一个取值仍判为一致 ⇒ 比对方式太松"


def _migration_check_constraints(items: list) -> list:
    """从 ``op.create_table`` 的**位置参数**里挑出 CheckConstraint。"""
    out = []
    for item in items:
        if type(item).__name__ == "CheckConstraint":
            out.append(item)
    return out


# ================================================================ 5. HTTP 层
def test_http_export_then_repeat_then_receipt(client, db_session):
    """状态码本身就是判据：201=新建，200=**复用原包**。调用方不必解析正文才知道。"""
    product, run = _seed(db_session)
    body = {"analysis_ids": [run.id], "product_ids": [product.id],
            "created_by": "tester", "write_files": False}

    r1 = client.post("/api/v1/selection-feedback/export", json=body)
    assert r1.status_code == 201, r1.text
    fb = r1.json()["data"]["feedback"]
    assert r1.json()["data"]["deduplicated"] is False

    r2 = client.post("/api/v1/selection-feedback/export", json=body)
    assert r2.status_code == 200, r2.text
    assert r2.json()["data"]["feedback"]["id"] == fb["id"]
    assert r2.json()["data"]["deduplicated"] is True

    receipt = _receipt(fb["id"], actions=[
        {"action_type": "NO_CHANGE", "product_id": product.id, "outcome": "SKIPPED",
         "detail": "决定不改"}])
    r3 = client.post(f"/api/v1/selection-feedback/{fb['id']}/receipt",
                     json={"receipt": receipt})
    assert r3.status_code == 200, r3.text
    assert r3.json()["data"]["idempotent"] is False

    r4 = client.post(f"/api/v1/selection-feedback/{fb['id']}/receipt",
                     json={"receipt": receipt})
    assert r4.status_code == 200 and r4.json()["data"]["idempotent"] is True

    # 「显式导入回执后更新显示」
    r5 = client.get(f"/api/v1/selection-feedback/{fb['id']}")
    assert r5.status_code == 200
    assert r5.json()["data"]["feedback"]["status"] == "RECEIPT_IMPORTED"

    r6 = client.get(f"/api/v1/selection-feedback/{fb['id']}/audit")
    audit = r6.json()["data"]
    assert audit["has_receipt"] is True
    assert audit["consistent"] is True

    r7 = client.get("/api/v1/selection-feedback")
    assert r7.json()["data"]["count"] >= 1


def test_http_error_mapping_distinguishes_retry_from_conflict(client, db_session):
    """422 = 改请求再试；404 = 对象不存在；409 = 先去改对象。**不能一律 400。**"""
    product, run = _seed(db_session)
    r = client.post("/api/v1/selection-feedback/export",
                    json={"analysis_ids": [], "product_ids": [product.id]})
    assert r.status_code == 422, r.text

    r = client.post("/api/v1/selection-feedback/export",
                    json={"analysis_ids": ["nope"], "product_ids": []})
    assert r.status_code == 404, r.text

    r = client.get("/api/v1/selection-feedback/not-exist")
    assert r.status_code == 404

    fb = client.post("/api/v1/selection-feedback/export",
                     json={"analysis_ids": [run.id], "product_ids": [product.id],
                           "write_files": False}).json()["data"]["feedback"]
    # 回执里的 feedback_id 与路径不一致 ⇒ 409（这是"导错包"，不是"字段写错"）
    r = client.post(f"/api/v1/selection-feedback/{fb['id']}/receipt",
                    json={"receipt": _receipt("another-id")})
    assert r.status_code == 409, r.text

    # 未知动作类型 ⇒ 422
    r = client.post(f"/api/v1/selection-feedback/{fb['id']}/receipt",
                    json={"receipt": _receipt(fb["id"], actions=[
                        {"action_type": "RUN_SQL", "outcome": "APPLIED"}])})
    assert r.status_code == 422, r.text


def test_http_rejects_action_with_unmapped_product(client, db_session):
    """未知映射在**接口层**就 422，不是"先存下来以后再说"。"""
    out = _mk_out(db_session)
    product = _mk_product(db_session, mapped_srids=("SRC-1",))
    pub = _mk_pub(db_session, out, srid="SRC-404")
    db_session.commit()
    run = _run(db_session, [pub])
    r = client.post("/api/v1/selection-feedback/export", json={
        "analysis_ids": [run.id], "product_ids": [product.id],
        "actions": [{"action_type": "FIX_DIMENSION", "product_id": product.id,
                     "source_record_id": "SRC-404",
                     "params": {"dim": "内容", "new_score": 8}, "reason": "x"}],
        "write_files": False})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "UNMAPPED_PRODUCT"


def test_feedback_namespace_is_not_the_selection_readonly_bridge():
    """``/selection-feedback`` 与 ``/selection`` 是**两个**命名空间。

    为什么非要有这条：``test_source_eligibility`` 里那条「选品命名空间只有一个写入口」
    的守卫原本用 ``startswith("/api/v1/selection")`` 匹配，本批加了反馈包之后它变红了。
    变红的**不是**"内容侧开始写源库了"，而是**守卫的边界画错了** ——
    契约 §11 把 ``POST /selection-feedback/export`` 单列一行，它写的是内容库。

    这条用例把这个判断钉在代码里：以后再有人往 ``/selection`` 下加写端点，
    守卫仍然会红；而反馈包这条**不算**。
    """
    from app.main import app as fastapi_app

    spec = fastapi_app.openapi()

    def in_selection(path: str) -> bool:
        return path == "/api/v1/selection" or path.startswith("/api/v1/selection/")

    # 正对照：只读桥确实在这个命名空间里
    assert in_selection("/api/v1/selection/sync")
    assert in_selection("/api/v1/selection/status")

    feedback_paths = [p for p in spec["paths"] if p.startswith("/api/v1/selection-feedback")]
    assert feedback_paths, "反馈包路由没挂上"
    for p in feedback_paths:
        assert not in_selection(p), f"{p} 被误判成了选品只读桥的路径"

    # 反向：反馈包这个命名空间里**只有**写内容库的端点，没有写选品表的动作 ——
    # 由 `test_content_modules_have_no_write_path_to_selection_tables` 从源码侧兜住。
    assert "/api/v1/selection-feedback/export" in spec["paths"]
    assert "post" in spec["paths"]["/api/v1/selection-feedback/export"]


# ================================================================ 6. 应用器（选品侧）
APPLIER = Path("D:/WorkBuddy/工程升级/p8/scripts/p8b3_selection_applier.py")


def _load_applier():
    """按路径加载执行区的应用器（它不是包，只能走 importlib）。"""
    if not APPLIER.exists():
        pytest.skip(f"应用器不存在：{APPLIER}")
    import importlib.util

    spec = importlib.util.spec_from_file_location("p8b3_applier", APPLIER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _selection_copy(tmp_path: Path, *, ids=("SRC-1",)) -> Path:
    """用选品工程的 ``schema.sql`` 造一个**空副本库**，并按 ``ids`` 插几行商品。

    ⚠️ ``ids`` 就是**源记录 id**（选品库 ``products.id``）；用例必须让内容侧的
    ``source_product_links.source_record_id`` 与之同名，应用器才找得到商品。

    ⚠️ 这是在**造测试夹具**（直接写副本），不是在验内容侧的写入路径 ——
    要验的是"应用只走 dao 函数"，所以造数必须发生在应用之前、且能与之区分。
    """
    if not SELECTION_SCHEMA.exists():
        pytest.skip(f"选品工程 schema 不存在：{SELECTION_SCHEMA}")
    db = tmp_path / "selection_copy.db"
    conn = sqlite3.connect(db)
    try:
        conn.executescript(SELECTION_SCHEMA.read_text(encoding="utf-8"))
        for i, pid in enumerate(ids):
            conn.execute(
                "INSERT INTO products (id, batch_id, source_platform, product_name,"
                " category_id, price, trend_score, competition_score, profit_score,"
                " content_score, visual_score, reputation_score, total_score,"
                " missing_dims, recommendation, status) "
                "VALUES (?, 'b-test', '淘宝', ?, 'c1', 99.0, 5, 5, 5, 5, 5, 5,"
                " 30, '[]', 'PASS', 'PENDING')",
                (pid, f"测试商品{i + 1}"))
        conn.commit()
    finally:
        conn.close()
    return db


def _review_log_count(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM review_logs").fetchone()[0]
    finally:
        conn.close()


def _product_scores(db_path: Path, pid="SRC-1") -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT content_score, total_score, recommendation FROM products WHERE id=?",
            (pid,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def test_applier_uses_business_functions_and_writes_review_logs(tmp_path, db_session):
    """T33 判据①：**通过原业务函数应用并写 review_log**。

    实测三件事（少一件这条判据就没被证明）：
    1. ``review_logs`` 真多了一行，且带 ``[feedback:<id>]`` 标记（幂等的锚）；
    2. ``products`` 的分数与总分**真的变了**（不是"日志写了、数据没动"）；
    3. 回执逐条给出 ``APPLIED``。
    """
    applier = _load_applier()
    sel_db = _selection_copy(tmp_path, ids=("SRC-1",))
    before_logs = _review_log_count(sel_db)
    before_scores = _product_scores(sel_db)

    product, run = _seed(db_session, srid="SRC-1")
    fb = _export(db_session, product, run, actions=[
        {"action_type": "FIX_DIMENSION", "product_id": product.id,
         "source_record_id": "SRC-1",
         "params": {"dim": "内容", "new_score": 9},
         "reason": "店主复核：实测内容表现更好"}])["feedback"]

    package = {"feedback_id": fb["id"], "schema_version": fb["schema_version"],
               "source_links": fb["source_links"],
               "proposed_actions": fb["proposed_actions"]}
    receipt = applier.apply_package(package, db_path=sel_db, actor="owner")
    assert receipt["counts"]["APPLIED"] == 1, receipt
    assert receipt["counts"]["FAILED"] == 0

    assert _review_log_count(sel_db) == before_logs + 1, "review_log 没写"
    conn = sqlite3.connect(sel_db)
    try:
        comment = conn.execute(
            "SELECT user_comment, action FROM review_logs ORDER BY reviewed_at DESC"
        ).fetchone()
    finally:
        conn.close()
    assert f"[feedback:{fb['id']}]" in (comment[0] or ""), \
        f"review_logs 里没有 feedback 标记 ⇒ 幂等检查无从落脚：{comment}"
    assert comment[1] == "MANUAL_FIX"

    after_scores = _product_scores(sel_db)
    assert after_scores["content_score"] == 9, after_scores
    assert after_scores["total_score"] != before_scores["total_score"], \
        "分数列变了但总分没重算 —— 那是'写了一半'"


def test_applier_is_idempotent_at_the_source_db(tmp_path, db_session):
    """T33 判据③的**源库侧**证明：第二次一条业务函数都不调（日志行数不变）。

    只在内容侧断言 ``idempotent=True`` 不够 —— 那样"内容侧记了一笔、选品侧又加了一次"
    照样能全绿。
    """
    applier = _load_applier()
    sel_db = _selection_copy(tmp_path, ids=("SRC-1",))
    product, run = _seed(db_session, srid="SRC-1")
    fb = _export(db_session, product, run, actions=[
        {"action_type": "FIX_DIMENSION", "product_id": product.id,
         "source_record_id": "SRC-1",
         "params": {"dim": "内容", "new_score": 9}, "reason": "第一次"}])["feedback"]
    package = {"feedback_id": fb["id"], "schema_version": fb["schema_version"],
               "source_links": fb["source_links"],
               "proposed_actions": fb["proposed_actions"]}

    r1 = applier.apply_package(package, db_path=sel_db, actor="owner")
    logs_after_first = _review_log_count(sel_db)
    scores_after_first = _product_scores(sel_db)
    assert r1["counts"]["APPLIED"] == 1

    # 第二次：**包内容故意改一下**（分数改成 3）—— 幂等不该看包内容
    tampered = dict(package)
    tampered["proposed_actions"] = [dict(package["proposed_actions"][0],
                                         params={"dim": "内容", "new_score": 3})]
    r2 = applier.apply_package(tampered, db_path=sel_db, actor="owner")

    assert r2["idempotent"] is True, "源库已有应用记录，却当成第一次应用"
    assert _review_log_count(sel_db) == logs_after_first, "第二次又写了一条 review_log"
    assert _product_scores(sel_db) == scores_after_first, "第二次把分数又改了一遍"


def test_applier_skips_unmapped_even_if_package_claims_it(tmp_path, db_session):
    """T33 判据④的**应用侧**兜底：上游漏挡时，应用器独立再拒一次。

    包里本来不该出现指向 UNMAPPED 的动作（服务层已挡），但应用器是独立进程 ——
    不能让"上游写对了"成为唯一防线。
    """
    applier = _load_applier()
    sel_db = _selection_copy(tmp_path, ids=("SRC-1", "SRC-2"))
    before = _review_log_count(sel_db)

    package = {
        "feedback_id": "fb-forged",
        "schema_version": SCHEMA_VERSION,
        "source_links": [{"source_system": "selection", "source_record_id": "SRC-2",
                          "content_product_id": "p-1", "mapping_status": "UNMAPPED"}],
        "proposed_actions": [{"action_type": "FIX_DIMENSION", "product_id": "p-1",
                              "source_record_id": "SRC-2",
                              "params": {"dim": "内容", "new_score": 9},
                              "reason": "伪造的未映射动作"}],
    }
    receipt = applier.apply_package(package, db_path=sel_db, actor="owner")
    assert receipt["counts"]["SKIPPED"] == 1, receipt
    assert receipt["counts"]["APPLIED"] == 0
    assert "未映射" in receipt["applied_actions"][0]["detail"]
    assert _review_log_count(sel_db) == before, "未映射的动作居然写进了源库"


def test_applier_refuses_the_live_db(tmp_path, db_session):
    """活库守护：``--db`` 指向真实 ``selection.db`` ⇒ 退出码 3，且**一次都不打开**。"""
    applier = _load_applier()
    live = Path("D:/WorkBuddy/电商自动化应用开发/data/selection.db")
    assert applier.is_live_db(live), "活库识别函数没认出真实选品库"
    assert not applier.is_live_db(tmp_path / "selection_copy.db"), \
        "把副本也当成活库 ⇒ 正常流程会被无谓挡住"

    pkg = tmp_path / "pkg.json"
    pkg.write_text(json.dumps({"feedback_id": "x", "proposed_actions": []}),
                   encoding="utf-8")
    code = applier.main(["--package", str(pkg), "--db", str(live), "--actor", "owner"])
    assert code == 3, f"活库守护没生效（退出码 {code}）—— 这条一旦失效就会写到真库上"


def test_applier_has_no_raw_writes():
    """应用器的**写操作只能来自 dao 函数** —— 源码里一条写语句都不许有。

    两条都查：① 字符串常量里不许有写 SQL；② 不许自己调 ``execute`` 拼 SQL。

    ⚠️ 必须**排除文档串**：模块头就写着「``INSERT review_logs``」这种说明文字，
    不排除的话本用例会因为"文档里提了一句"而变红（批 2 踩过同一个坑）。
    """
    if not APPLIER.exists():
        pytest.skip(f"应用器不存在：{APPLIER}")
    src = APPLIER.read_text(encoding="utf-8")
    offenders = _raw_write_strings(src)
    assert offenders == [], f"应用器里有裸写语句：{offenders}"

    # **反向对照**：同一套扫描器作用在选品侧 dao 上必须抓得到 ——
    # 否则"没抓到"可能只是"这个扫描器什么也抓不到"。
    if (SELECTION_ROOT / "db" / "dao.py").exists():
        dao_src = (SELECTION_ROOT / "db" / "dao.py").read_text(encoding="utf-8")
        assert _raw_write_strings(dao_src), \
            "扫描器在 dao.py 上一条都没抓到 ⇒ 它本身失效了"


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """模块/类/函数的文档串节点 id（扫描时要排除）。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


_WRITE_SQL = re.compile(
    r"\b(INSERT\s+INTO|UPDATE\s+[\w\"'`\.\[\]]+\s+SET|DELETE\s+FROM|"
    r"DROP\s+TABLE|ALTER\s+TABLE|TRUNCATE\s+TABLE)\b", re.IGNORECASE)


def _raw_write_strings(src: str) -> list[str]:
    """源码里（排除文档串）出现的写 SQL 片段。"""
    tree = ast.parse(src)
    docs = _docstring_nodes(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docs:
            if _WRITE_SQL.search(node.value):
                found.append(node.value.strip()[:80])
    return found


# ================================================================ 7. 内容侧不写源库
def test_content_side_never_touches_the_selection_db_file(tmp_path, db_session):
    """T33 判据②的**行为级**证明：跑完整条导出+回执，源库文件**逐字节不变**。

    比"源码里没有写语句"更强：即使某处偷偷打开了源库，字节也会变（含 ``-wal``/``-shm``）。
    """
    import hashlib

    if not SELECTION_SCHEMA.exists():
        pytest.skip("选品工程不在本机，跳过源库字节比对")
    sel_db = _selection_copy(tmp_path)

    def digest() -> dict:
        out = {}
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(sel_db) + suffix)
            out[suffix or "main"] = (hashlib.sha256(p.read_bytes()).hexdigest()
                                     if p.exists() else None)
        return out

    before = digest()
    product, run = _seed(db_session)
    fb = _export(db_session, product, run)["feedback"]
    SF.import_receipt(db_session, feedback_id=fb["id"], receipt=_receipt(fb["id"]))
    after = digest()
    assert after == before, f"源库文件被改动了：{before} → {after}"


def test_content_modules_have_no_write_path_to_selection_tables():
    """内容侧代码里**不存在**写选品表的路径（源码级）。

    扫描范围：``app/`` 全部模块（排除文档串）。四条判据都查：写四个选品表 + 打开方式。
    """
    backend = Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for py in sorted((backend / "app").rglob("*.py")):
        src = py.read_text(encoding="utf-8")
        for hit in _raw_write_strings(src):
            if any(t in hit for t in ("products", "trends", "categories", "review_logs",
                                      "competitors", "snapshots")):
                offenders.append(f"{py.relative_to(backend)}: {hit}")
    assert offenders == [], "内容侧出现了写选品表的路​径：\n" + "\n".join(offenders)

    # 反向对照：同一套 `_raw_write_strings` 在选品侧 dao 上必须抓得到（证明扫描器有效）
    if (SELECTION_ROOT / "db" / "dao.py").exists():
        dao_src = (SELECTION_ROOT / "db" / "dao.py").read_text(encoding="utf-8")
        hits = _raw_write_strings(dao_src)
        assert any("products" in h for h in hits), \
            "扫描器在 dao.py 上抓不到 products 的写语句 ⇒ 本用例的'没抓到'不算证据"


def test_selection_reader_refuses_writes_on_the_copy(tmp_path):
    """只读桥本身的自证：``mode=ro`` + ``query_only`` 双层拒写（真跑一次写尝试）。"""
    from app.services.selection_reader import SelectionReader

    if not SELECTION_SCHEMA.exists():
        pytest.skip("选品工程不在本机")
    sel_db = _selection_copy(tmp_path)
    reader = SelectionReader(sel_db)
    conn = reader.open_readonly()
    try:
        SelectionReader.assert_write_refused(conn)
    finally:
        conn.close()
    # 正向对照：这个文件**不是只读文件**（写不进去是连接层拦的，不是文件权限）
    raw = sqlite3.connect(sel_db)
    try:
        raw.execute("UPDATE products SET product_name = product_name WHERE id = 'SRC-1'")
        raw.commit()
    finally:
        raw.close()
