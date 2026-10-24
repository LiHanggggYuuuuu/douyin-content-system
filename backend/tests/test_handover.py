# -*- coding: utf-8 -*-
"""P9 批次 2：**未完成项移交件** —— 验收 T36 预期句。

判据原文（取自矩阵 `04:268`，不取自实现）：

> **预期：** …自动来源不可用、未发布或窗口未成熟时**列出明确未完成项，不颁发端到端通过**。

手册 §13 关卡原文（`03:245`）：

> …状态是「等待真实业务验收」，不是软件失败，也不是端到端已通过。

八层（每层失败的含义不同）：

1. **清单完整性**：11 个等待码**全部**有映射 —— 少一个就是"未完成项会静默消失"；
2. **不颁发通过**：``verdict`` 的封闭集合里没有 PASS/DONE，且四种输出都可构造；
3. **责任归属**：每条都说清归谁（software/owner/external）与要花多少力气；
4. **两栏不混**：链上项与「链看不见的 §13 事项」分开放 —— 混了 READY 会变成死分支；
5. **不越权**：动作文本里不许出现投流/调价/改分等改变经营参数的建议；
6. **派生正确**：逐段截断造出各等待态，看条目对不对；
7. **只读**：AST 扫描 + 调用前后行数不变；
8. **HTTP/接线**：状态码与命名空间。

⚠️ 环境纪律：``--basetemp`` 父目录**先建**；测试库持久 ⇒ 造数带 uuid。
"""
from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import engine
from app.main import app
from app.services import handover as HO
from app.services import trace as TR

import p9_fixtures as FX
from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具

_SERVICE = Path(__file__).resolve().parents[1] / "app" / "services" / "handover.py"

_TABLES = (
    "selection_feedback", "analysis_runs", "metric_snapshots",
    "content_evidence", "publications", "video_outs", "edit_plans",
    "content_brief_shot_states", "content_briefs",
    "asset_shots", "asset_products", "assets",
    "product_fact_versions", "product_variants", "content_products",
    "source_product_links", "template_versions", "template_families",
)

#: T36 第三段「不为闭环强行改分」＋ 主 PRD §15 的非目标清单。
#: 移交件是写给业主看的，出现这些词就等于在替他做经营决定。
_FORBIDDEN = (
    "投流", "投放预算", "加预算", "调价", "降价", "促销", "改分", "改评分",
    "自动发布", "自动下单", "自动代发", "提升成交", "保证爆款", "必爆",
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


def _codes(rows) -> list[str]:
    return [r["code"] for r in rows]


# ================================================================ 1. 清单完整性
def test_every_waiting_code_has_an_action():
    """11 个等待码少一个映射，那条未完成项就会**静默消失**。"""
    assert set(HO.ACTIONS) == set(TR.WAITING), (
        f"未映射：{sorted(set(TR.WAITING) - set(HO.ACTIONS))}；"
        f"多出来：{sorted(set(HO.ACTIONS) - set(TR.WAITING))}")


def test_coverage_block_reports_no_gap():
    # ⚠️ 不写死条数（"写死数字必烂"）：改成**双向**差集为空。
    #    单向只证明"每个等待码都有映射"，证明不了"映射里没有多余的码"
    #    —— 后者才是注入把新码塞进来时会被抓到的地方。
    assert [c for c in TR.WAITING if c not in HO.ACTIONS] == []
    assert [c for c in HO.ACTIONS if c not in TR.WAITING] == []

def test_every_item_says_who_what_and_why():
    for code, row in HO.ACTIONS.items():
        assert row["owner"] in HO.OWNERS, code
        assert row["kind"] in HO.KINDS, code
        for key in ("action", "done_when", "source"):
            assert row[key].strip(), f"{code} 缺 {key}"
        # 出处必须真的引到正本，否则"凭什么要做"就是编的。
        # ⚠️ 判据来源有**两处**：手册 §13，以及矩阵 T36（第三段行动回执只在
        #    T36 里有，§13 第 7 条是同一件事的另一句）。只认 §13 会把合法的
        #    T36 条目判成"编的" —— 那是断言比正本窄，不是实现错。
        assert ("§13" in row["source"]) or ("T36" in row["source"]), code


# ================================================================ 2. 不颁发通过
def test_verdict_vocabulary_has_no_pass():
    assert "PASS" not in HO.VERDICTS
    assert "DONE" not in HO.VERDICTS
    assert "COMPLETED" not in HO.VERDICTS
    # 三态都要能构造出来，否则必有一态是死分支
    assert len(HO.VERDICTS) == 3


def test_note_says_it_never_grants_a_pass(db, tmp_path):
    """⚠️ 这条**不扫自己**：断言看的是 ``build()`` 真正返回的 note。

    前一版只 `read_text()` 源码里搜 `**没有 PASS**` —— 那是"文档里写了这句话"，
    不是"接口真的这么答"。批量收尾（2026-10-24）把 note 里的 markdown 强调号去掉
    （界面逐字渲染，`**` 会原样显示成星号），顺手把断言改成打在返回值上。
    """
    fx = FX.build_chain(db, tmp_path)
    note = HO.build(db, fx["product"].id)["note"]
    assert "没有 PASS" in note
    assert "不回答「做得怎么样」" in note
    # 界面逐字渲染这句 ⇒ 不允许出现 markdown 强调号
    assert "**" not in note


# ================================================================ 3. 派生：全链完整
def test_complete_chain_still_waits_for_the_owner_action(db, tmp_path):
    """全链跑完 ≠ 移交清单为空：T36 第三段那一步还在等店主。

    ⚠️ P9.3 之前这条用例断言的是 ``READY_FOR_ACCEPTANCE`` —— 那时「有反馈包回执」
    就是链的终点。T36 第三段（店主确认的行动 + 被下一轮引用）建了落点之后，
    终点往后挪了一格：**软件不再替店主把这一步算成已完成**。
    这不是"把用例改绿"，是判据按正本补齐了。
    """
    fx = FX.build_chain(db, tmp_path)
    out = HO.build(db, fx["product"].id)

    assert out["verdict"] == "WAITING_BUSINESS"
    codes = _codes(out["items"])
    assert "WAITING_ACTION_RECEIPT" in codes
    # 这一步只能由店主做：不能派给 software 或 external
    assert all(i["owner"] == "owner" for i in out["items"]), out["items"]


def test_complete_chain_still_carries_the_checklist_extras(db, tmp_path):
    """链上干净 ≠ 移交清单为空：§13 里还有链看不见的几条。"""
    fx = FX.build_chain(db, tmp_path)
    out = HO.build(db, fx["product"].id)

    assert out["counts"]["checklist_items"] == len(HO.EXTRAS) == 4
    codes = _codes(out["checklist_extras"])
    # 这四条是链上**根本查不到**的，最容易在"把 waiting 打成一张纸"时漏掉
    for must in ("S13_AUTO_SOURCE", "S13_TIMING_BASELINE", "S13_RECOVERY_DOC"):
        assert must in codes
    # P9.3 起「回执被下一轮引用」**在链上可查**了，所以它必须从这一栏消失 ——
    # 留着会让同一件事出现两次（一次说"链上看不到"，一次说"链上正等着"）。
    assert "S13_NEXT_ROUND_REF" not in codes
    assert all(e["in_chain"] is False for e in out["checklist_extras"])


# ================================================================ 4. 派生：各等待态
def test_unpublished_becomes_one_owner_action(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, publish=False)
    out = HO.build(db, fx["product"].id)

    assert "WAITING_PUBLISH" in _codes(out["items"])
    row = next(i for i in out["items"] if i["code"] == "WAITING_PUBLISH")
    assert row["owner"] == "owner"
    assert row["kind"] == "work"
    assert row["origin"] == "chain_waiting"
    assert row["blocking"] is False
    assert out["verdict"] == "WAITING_BUSINESS"
    assert "等待真实业务验收" in out["verdict_note"]


def test_immature_window_is_the_external_one(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, snapshot=False)
    out = HO.build(db, fx["product"].id)

    row = next(i for i in out["items"] if i["code"] == "WAITING_WINDOW")
    assert row["owner"] == "external"
    assert row["kind"] == "wait"


def test_product_without_brief_says_waiting_brief(db):
    product, _variant = FX.seed_product(db)
    out = HO.build(db, product.id)

    assert out["content_count"] == 0
    assert "WAITING_BRIEF" in _codes(out["items"])
    assert out["verdict"] == "WAITING_BUSINESS"


def test_not_arrived_is_one_of_the_items(db, tmp_path):
    fx = FX.build_chain(db, tmp_path, arrived=False)
    out = HO.build(db, fx["product"].id)
    assert "WAITING_ARRIVAL" in _codes(out["items"])


def test_missing_receipt_is_an_owner_action(db, tmp_path):
    # ⚠️ 反馈包状态只有 EXPORTED / RECEIPT_IMPORTED 两个（models.FEEDBACK_STATUSES），
    #    所以"没回执"就是 EXPORTED —— 造一个 DRAFT 会撞 CHECK 约束。
    fx = FX.build_chain(db, tmp_path, feedback_status="EXPORTED")
    out = HO.build(db, fx["product"].id)

    row = next(i for i in out["items"] if i["code"] == "WAITING_RECEIPT")
    assert row["owner"] == "owner"
    assert "§13-7" in row["source"]


# ================================================================ 5. 派生：断链
def test_orphan_render_makes_it_software_blocked(db, tmp_path):
    """真断链在我们这边 ⇒ 不必等业务事件，先修。"""
    fx = FX.build_chain(db, tmp_path)
    orphan = FX.make_render(db, None)  # plan_id 为空
    FX.make_publication(db, orphan, srid=fx["srid"])

    out = HO.build(db, fx["product"].id)
    assert out["verdict"] == "SOFTWARE_BLOCKED"
    assert "不必等业务事件" in out["verdict_note"]
    codes = _codes(out["items"])
    assert "PUBLICATION_WITHOUT_TRACEABLE_PLAN" in codes or "RENDER_WITHOUT_PLAN" in codes
    row = next(i for i in out["items"] if i["origin"] == "chain_broken")
    assert row["owner"] == "software" and row["blocking"] is True


# ================================================================ 6. 多内容聚合
def test_two_contents_aggregate_on_one_product(db, tmp_path):
    """同一商品两条内容：一条发布了一条没发布 ⇒ 条目只出一条，但 affects 有两条。"""
    product, variant = FX.seed_product(db)
    srid = FX.link_source(db, product)

    b1 = FX.make_brief(db, variant)
    p1 = FX.make_plan(db, b1)
    r1 = FX.make_render(db, p1)
    FX.make_publication(db, r1, srid=srid)

    # ⚠️ ``generate_brief`` 的幂等键是 (brief_key, body_hash)，同样的输入**不会**产生新行
    #    （reused=True）。要造第二条内容必须换一个输入（这里换 objective）。
    b2 = FX.make_brief(db, variant, objective="第二条内容：换一个目标，停在计划之前")
    assert b2.id != b1.id, "第二条任务书没造出来（幂等键把它复用了）"

    out = HO.build(db, product.id)
    assert out["content_count"] == 2

    rows = {i["code"]: i for i in out["items"]}
    # b2 没有计划，b1 已经发布 ⇒ 「等待计划」只该由 b2 触发
    assert "WAITING_PLAN" in rows
    assert rows["WAITING_PLAN"]["affects"] == [b2.id]
    # 「等待窗口」由 b1 的发布触发（有发布无快照）
    assert "WAITING_WINDOW" in rows
    assert rows["WAITING_WINDOW"]["affects"] == [b1.id]


# ================================================================ 7. 不越权
def test_actions_never_advise_business_changes():
    """T36 第三段「不为闭环强行改分」；主 PRD §15 的非目标清单。

    ⚠️ 只扫 ``action`` / ``done_when``（我们让店主去做的事），**不扫 ``source``**
    —— source 是手册原文的引用，里面本来就有「不为闭环强行改分」这种**禁止句**。
    扫全文会把禁令本身判成违规，那条断言就永远红，等于没有。
    """
    texts = []
    for row in HO.ACTIONS.values():
        texts += [row["action"], row["done_when"]]
    for row in HO.EXTRAS:
        texts += [row["action"], row["done_when"]]
    blob = "\n".join(texts)
    hits = [w for w in _FORBIDDEN if w in blob]
    assert hits == [], f"移交件里出现经营建议词：{hits}"


def test_both_columns_are_typed_consistently():
    for row in HO.ACTIONS.values():
        assert set(row) >= {"owner", "kind", "action", "done_when", "source"}
    for row in HO.EXTRAS:
        assert row["in_chain"] is False
        assert row["why_not_in_chain"].strip()
        assert row["owner"] in HO.OWNERS and row["kind"] in HO.KINDS


# ================================================================ 8. 只读
def _db_calls(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.func.attr for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "db"]


def test_service_never_writes():
    calls = set(_db_calls(_SERVICE))
    forbidden = {"add", "add_all", "delete", "commit", "flush", "merge", "execute"}
    assert not (calls & forbidden), f"移交件服务里出现写调用：{sorted(calls & forbidden)}"


def test_service_has_no_write_sql():
    src = _SERVICE.read_text(encoding="utf-8")
    assert not re.search(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", src, re.I)


def test_calling_it_does_not_change_row_counts(db, tmp_path):
    fx = FX.build_chain(db, tmp_path)

    def counts() -> dict[str, int]:
        with engine.begin() as conn:
            return {t: conn.exec_driver_sql(f'SELECT count(*) FROM "{t}"').scalar()
                    for t in _TABLES}

    before = counts()
    HO.build(db, fx["product"].id)
    after = counts()
    assert before == after


# ================================================================ 9. HTTP / 接线
def test_http_returns_the_list(client, db, tmp_path):
    fx = FX.build_chain(db, tmp_path, publish=False)
    resp = client.get(f"/api/v1/handover/{fx['product'].id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["verdict"] in HO.VERDICTS
    assert "WAITING_PUBLISH" in _codes(body["items"])


def test_http_404_for_unknown_product(client):
    resp = client.get(f"/api/v1/handover/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "ANCHOR_NOT_FOUND"


def test_route_is_its_own_namespace_and_get_only(client):
    paths = client.get("/openapi.json").json()["paths"]
    mine = [p for p in paths if p.split("/")[:4] == ["", "api", "v1", "handover"]]
    # P9 批次 4 加了店铺级集合路径 `/api/v1/handover`（全店待办视图）。
    # 这条断言跟着**合法变更**一起改，不是把红的改绿：它原本钉的是
    # "移交件自成一个命名空间、且只有 GET"，这两条都没变。
    assert sorted(mine) == ["/api/v1/handover", "/api/v1/handover/{product_id}"], mine
    for p in mine:
        assert set(paths[p]) == {"get"}, f"{p} 出现了非 GET 方法：{sorted(paths[p])}"
