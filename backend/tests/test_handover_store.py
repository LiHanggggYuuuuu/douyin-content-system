# -*- coding: utf-8 -*-
"""P9 b6：**全店待办视图** —— 把一个商品的移交单摊到全店。

判据原文（取自矩阵 `04:268`，不取自实现）：

> **预期：** …自动来源不可用、未发布或窗口未成熟时**列出明确未完成项，不颁发端到端通过**。

单品版（``test_handover.py``）已经把「一个商品还差什么」钉住了。这一批只多问一句：
**店主今天一共要做什么**。多出来的风险全部来自"合并"，所以用例按合并的后果分层：

1. **三层不许合并**：``by_owner`` 三分桶 / ``checklist_extras``（店铺级，只算一次）/
   ``products``（只给判定与计数，不给条目）。合并的每一种都对应一条具体谎话；
2. **没有店铺级 verdict**：``store_verdict`` 恒 ``None``。合成只有两种写法，两种都是撒谎；
3. **跨商品不合并同一码**：「给 A 补拍」与「给 B 补拍」是两件事；
4. **截断必须说出来**：静默截断会让"待办清空了"变成假象；
5. **空表 ≠ 通过**：没有商品时这张表也是空的 —— 而 ``checklist_extras`` 仍然非空；
6. **计数自洽**：分母加起来必须等于总数（分项加总不等于总数，本项目的经典坑）；
7. **只读**：AST + 调用前后行数不变；
8. **HTTP/接线**：集合路径与详情路径不抢位、都只读。

⚠️ 环境纪律：``--basetemp`` 父目录**先建**；测试库持久 ⇒ 造数带 uuid、每次清表。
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
    "content_action_receipts", "content_brief_receipt_refs",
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


def _codes(rows) -> list[str]:
    return [r["code"] for r in rows]


# ================================================================ 1. 三层不许合并
def test_owner_buckets_add_up_to_the_chain_total(db, tmp_path):
    """三分桶的合计必须等于链上项总数。

    ⚠️ 这是本项目最贵的坑之一（「分层表分项加总必须等于总数」）：摊平时漏一条，
    总数照样对，分项少了也没人发现 —— 一直到业主问"这条为什么没人做"。
    """
    FX.build_chain(db, tmp_path, publish=False)
    out = HO.build_store(db)
    total = sum(len(out["by_owner"][o]) for o in HO.OWNERS)
    assert total == out["counts"]["chain_items"]
    assert out["coverage"]["owner_buckets_sum"] == total
    # 三个桶都要在，哪怕某个桶是空的 —— 缺一个键前端就少一栏
    assert set(out["by_owner"]) == set(HO.OWNERS)


def test_extras_are_counted_once_not_per_product(db, tmp_path):
    """``checklist_extras`` 是**店铺级**的：两个商品仍然只出现一份。

    ⚠️ 反过来的写法（每个商品各带一份）会把 4 条变成 8 条 —— 让业主以为
    "备份恢复手册"要做两遍。而且 ``counts.total`` 会跟着虚高。
    """
    FX.seed_product(db, name=f"甲-{uuid.uuid4().hex[:6]}")
    FX.seed_product(db, name=f"乙-{uuid.uuid4().hex[:6]}")

    out = HO.build_store(db)
    assert out["counts"]["products"] == 2
    assert len(out["checklist_extras"]) == len(HO.EXTRAS)
    assert all(e["scope"] == "store" for e in out["checklist_extras"])
    assert out["counts"]["checklist_items"] == len(HO.EXTRAS)
    assert out["coverage"]["extras_counted_once"] is True


def test_extras_never_leak_into_the_owner_buckets(db, tmp_path):
    """链外事项不许混进按归属分的三栏 —— 混进去 ``READY_FOR_ACCEPTANCE`` 永远走不到。"""
    FX.build_chain(db, tmp_path)
    out = HO.build_store(db)
    chain_codes = {c for bucket in out["by_owner"].values() for c in _codes(bucket)}
    assert chain_codes.isdisjoint(_codes(out["checklist_extras"]))


def test_products_block_carries_no_items(db, tmp_path):
    """``products`` 只给判定与代码，不给条目本体 —— 单品明细只留在详情端点。

    两处都放 items，迟早一处先更新、一处还在说旧话。这里钉住"结构上没有第二个来源"。
    """
    fx = FX.build_chain(db, tmp_path, publish=False)
    out = HO.build_store(db)
    row = next(p for p in out["products"] if p["product_id"] == fx["product"].id)
    assert "items" not in row
    assert "checklist_extras" not in row
    # 但它得让业主知道"这个商品还差哪几类"，否则点进去才知道
    assert "WAITING_PUBLISH" in row["open_codes"]
    sheet = HO.build(db, fx["product"].id)
    assert row["open_codes"] == _codes(sheet["items"])


def test_total_counts_both_layers(db, tmp_path):
    FX.build_chain(db, tmp_path, publish=False)
    out = HO.build_store(db)
    c = out["counts"]
    assert c["total"] == c["chain_items"] + c["checklist_items"]
    # 加总再验一次（分项 vs 总数）
    assert c["total"] == sum(c[o] for o in HO.OWNERS) + len(HO.EXTRAS)


# ================================================================ 2. 没有店铺级 verdict
def test_store_never_issues_a_verdict(db, tmp_path):
    """``store_verdict`` 恒 ``None`` —— 哪怕所有商品都到了「可以验收」。

    ⚠️ 这里必须**构造得出来**「全 READY」的前置，否则「它没给结论」可能是
    因为根本没有商品（空跑）。所以先断言至少扫到一个商品。

    构造法（与 ``test_content_actions`` 里那条同源）：同一商品**两轮都跑完整条链**，
    回执由第一轮产生、挂在第二轮上 —— 只挂一份新任务书不够，
    新任务书自己会带出 ``WAITING_PLAN``。
    """
    first = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12], objective="首发")
    receipt = FX.make_action_receipt(db, first["product"],
                                     basis=[f"analysis:{first['analysis'].id}"],
                                     from_brief=first["brief"])
    second = FX.build_chain(db, tmp_path, srid=uuid.uuid4().hex[:12],
                            product=first["product"], objective="按回执补拍版")
    from app.services import content_actions as CA
    CA.link_receipt(db, brief_id=second["brief"].id, receipt_id=receipt.id,
                    note="第 3 镜补拍")

    sheet = HO.build(db, first["product"].id)
    assert sheet["verdict"] == "READY_FOR_ACCEPTANCE", sheet["items"]

    out = HO.build_store(db)
    assert out["products_scanned"] >= 1
    assert out["verdict_counts"] == {"READY_FOR_ACCEPTANCE": 1}
    assert out["store_verdict"] is None
    assert "不把多个商品的 verdict 合成一个" in out["why_no_store_verdict"]
    # 全 READY 的店里，链上项是 0，但清单外事项**仍然 4 条** ——
    # 「待办数 = 0」和「没事可做」不是一回事。
    assert out["counts"]["chain_items"] == 0
    assert out["counts"]["total"] == len(HO.EXTRAS)


def test_no_pass_word_anywhere_in_the_store_output(db, tmp_path):
    """整份输出里不许出现 PASS 这一档 —— 只有一个商品的 verdict 字段是封闭集合内的值。"""
    FX.build_chain(db, tmp_path)
    out = HO.build_store(db)
    for p in out["products"]:
        assert p["verdict"] in HO.VERDICTS
    # 店铺级不提供 verdict 这个键（None 是"不给"，不是"给了个空字符串"）
    assert out["store_verdict"] is None


# ================================================================ 3. 跨商品不合并同一码
def test_same_code_on_two_products_stays_two_rows(db, tmp_path):
    """两个商品都缺任务书 ⇒ 两条待办，不是一条。

    合并会让业主点进任一条都找不到具体是哪个商品要补任务书。
    """
    a, _ = FX.seed_product(db, name=f"甲-{uuid.uuid4().hex[:6]}")
    b, _ = FX.seed_product(db, name=f"乙-{uuid.uuid4().hex[:6]}")

    out = HO.build_store(db)
    briefs = [i for i in out["by_owner"]["owner"] if i["code"] == "WAITING_BRIEF"]
    assert len(briefs) == 2
    assert {i["product_id"] for i in briefs} == {a.id, b.id}
    assert all(i["product_name"] for i in briefs)


def test_products_without_content_are_counted_not_hidden(db):
    """没有内容的商品**不藏**：它是「该商品还没有任务书」这条待办的来源。"""
    FX.seed_product(db, name=f"没内容-{uuid.uuid4().hex[:6]}")
    out = HO.build_store(db)
    assert out["counts"]["products_without_content"] == 1
    assert len(out["products_without_content"]) == 1
    assert "WAITING_BRIEF" in _codes(out["by_owner"]["owner"])


# ================================================================ 4. 截断必须说出来
def test_truncation_is_explicit(db):
    for i in range(3):
        FX.seed_product(db, name=f"商品{i}-{uuid.uuid4().hex[:6]}")

    capped = HO.build_store(db, limit_products=2)
    assert capped["truncated"] is True
    assert capped["products_scanned"] == 2
    # 总数必须是真数出来的 3，不是 len(rows)+1 猜出来的
    assert capped["products_total"] == 3
    assert capped["products_total"] > capped["products_scanned"]
    assert capped["limit_products"] == 2

    full = HO.build_store(db, limit_products=10)
    assert full["truncated"] is False
    assert full["products_total"] == full["products_scanned"] == 3


# ================================================================ 5. 空表 ≠ 通过
def test_empty_store_is_not_a_pass(db):
    """一条商品都没有时：三个桶全空，**但清单外事项仍然非空**。

    ⚠️ 这两句必须一起断言。只断言"桶是空的"，读起来就像"没事了"；
    而 ``checklist_extras`` 非空恰好证明"没事了"是错的读法。
    """
    out = HO.build_store(db)
    assert out["products_scanned"] == 0
    assert all(out["by_owner"][o] == [] for o in HO.OWNERS)
    assert out["counts"]["chain_items"] == 0
    assert out["store_verdict"] is None
    assert len(out["checklist_extras"]) == len(HO.EXTRAS) > 0
    assert "空表不等于通过" in out["note"]
    # 界面逐字渲染 note ⇒ 不许出现 markdown 强调号（第一版 `**空表不等于通过**`
    # 在截图里就是两个星号原样躺在句中）
    assert "**" not in out["note"]
    assert any("店铺整体是否通过验收" in s for s in out["not_evaluated"])


# ================================================================ 6. 排序
def test_order_is_stable_across_calls(db, tmp_path):
    """两次调用顺序必须一致 —— 否则业主没法用「第 3 条」指代任何事。"""
    fx = FX.build_chain(db, tmp_path)
    orphan = FX.make_render(db, None)
    FX.make_publication(db, orphan, srid=fx["srid"])

    def flat(out):
        return [(i["product_id"], i["code"]) for o in HO.OWNERS for i in out["by_owner"][o]]

    assert flat(HO.build_store(db)) == flat(HO.build_store(db))


def test_ordering_follows_the_declared_action_order(db):
    """店主那栏按 ``ACTIONS`` 的声明顺序排。

    ⚠️ 这条用例是**注入抓出来的**（``ordering_reversed`` 首轮 NOT_RED，铁律 62）。
    原来写的是 ``order = [OWNERS.index(i["owner"]) for i in by_owner["software"]]``
    再跟 ``sorted(order)`` 比 —— 同一个桶里 ``owner`` 全一样 ⇒ 恒等 ⇒ 永远绿。
    **永远绿的断言和永远红的一样没用。** 现在改成比较 ``ACTIONS`` 的序号，
    而且先断言"这个桶里确实有两种以上 code"，否则比较本身也是空跑。
    """
    # 两个商品造出两个不同的店主 code：一个有任务书没计划，一个还没有任务书
    _p1, v1 = FX.seed_product(db, name=f"有任务书-{uuid.uuid4().hex[:6]}")
    FX.make_brief(db, v1)
    FX.seed_product(db, name=f"没任务书-{uuid.uuid4().hex[:6]}")

    out = HO.build_store(db)
    codes = _codes(out["by_owner"]["owner"])
    assert {"WAITING_BRIEF", "WAITING_PLAN"} <= set(codes), codes

    order = {c: i for i, c in enumerate(HO.ACTIONS)}
    ranks = [order[c] for c in codes]
    assert ranks == sorted(ranks), f"顺序没按 ACTIONS 声明：{codes}"
    # 桶本身的顺序 = OWNERS 声明顺序（"断链排最前"靠的是这一点，不是靠桶内排序）
    assert list(out["by_owner"]) == list(HO.OWNERS)


def test_broken_comes_before_the_owner_items_across_buckets(db, tmp_path):
    """真断链排在最前，**而且清单里确实还有别的项**（否则"排最前"没有意义）。"""
    fx = FX.build_chain(db, tmp_path)
    orphan = FX.make_render(db, None)
    FX.make_publication(db, orphan, srid=fx["srid"])

    out = HO.build_store(db)
    flat = [i for o in HO.OWNERS for i in out["by_owner"][o]]
    assert any(i["origin"] != "chain_broken" for i in flat), "没有非断链项，这条断言等于空跑"
    assert flat[0]["origin"] == "chain_broken"
    assert flat[0]["blocking"] is True
    assert out["counts"]["blocking_items"] >= 1


# ================================================================ 7. 只读
def _db_calls(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.func.attr for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "db"]


def test_store_service_never_writes():
    calls = set(_db_calls(_SERVICE))
    forbidden = {"add", "add_all", "delete", "commit", "flush", "merge", "execute"}
    assert not (calls & forbidden), f"全店视图里出现写调用：{sorted(calls & forbidden)}"


def test_store_service_has_no_write_sql():
    src = _SERVICE.read_text(encoding="utf-8")
    assert not re.search(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", src, re.I)


def test_calling_it_does_not_change_row_counts(db, tmp_path):
    FX.build_chain(db, tmp_path)

    def counts() -> dict[str, int]:
        with engine.begin() as conn:
            return {t: conn.exec_driver_sql(f'SELECT count(*) FROM "{t}"').scalar()
                    for t in _TABLES}

    before = counts()
    HO.build_store(db)
    assert before == counts()


# ================================================================ 8. HTTP / 接线
def test_http_returns_the_whole_store(client, db, tmp_path):
    fx = FX.build_chain(db, tmp_path, publish=False)
    resp = client.get("/api/v1/handover")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["schema_version"] == HO.STORE_SCHEMA_VERSION
    assert body["products_scanned"] >= 1
    codes = [i["code"] for b in body["by_owner"].values() for i in b]
    assert "WAITING_PUBLISH" in codes
    assert any(i["product_id"] == fx["product"].id
               for b in body["by_owner"].values() for i in b)


def test_collection_path_does_not_shadow_the_detail_path(client, db, tmp_path):
    """两条路由互不抢位：集合路径是 GET 列表，详情路径照旧按 id 取。

    ⚠️ 这里刻意用 ``"store"`` 当商品 id 走详情路径 —— 如果当初把列表端点写成
    ``/handover/store``，这一句就会变成"列表接口"，而业主以为他在查某个商品。
    """
    paths = client.get("/openapi.json").json()["paths"]
    mine = [p for p in paths if p.split("/")[:4] == ["", "api", "v1", "handover"]]
    assert sorted(mine) == ["/api/v1/handover", "/api/v1/handover/{product_id}"], mine
    for p in mine:
        assert set(paths[p]) == {"get"}, f"{p} 出现了非 GET 方法：{sorted(paths[p])}"

    resp = client.get("/api/v1/handover/store")
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "ANCHOR_NOT_FOUND"
