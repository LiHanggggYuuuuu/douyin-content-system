# -*- coding: utf-8 -*-
"""P9 批次 1：**全链路追溯**（只读重建）—— 主 PRD §17；验收 T36。

判据原文（**取自正本，不取自实现**）：

| 原文 | 本文件 |
|---|---|
| 主 PRD §17：「…并能**沿任一结果追溯全部输入版本**。」 | ``test_chain_walks_from_analysis_back_to_product``（七个锚点都走通）+ ``test_all_anchors_resolve_to_the_same_spine`` |
| T36：「**每一步**均有同一内容商品及**版本追踪**」 | ``test_product_mismatch_is_detected``（同一商品）+ ``test_versions_are_collected_from_rows_not_guessed``（版本） |
| T36：「店主能找出**某条口播依据**」 | ``test_claim_basis_resolves_each_line_to_a_fact_value`` |
| T36：「**某镜头原片**」 | ``test_shot_origins_points_to_the_raw_file_and_time_range`` |
| T36：「和**某结论指标**」 | ``test_conclusion_metrics_keeps_zero_and_missing_apart`` |
| T36：「未发布或窗口未成熟时**列出明确未完成项**」 | ``test_unpublished_is_waiting_publish`` 等一组"等待不是失败"用例 |
| T36：「**不颁发端到端通过**」 | ``test_closed_is_record_level_only`` |

九层（每层失败的含义不同）：

1. **只读**：AST 扫描，模块里没有任何写调用/写 SQL；
2. **锚点**：封闭白名单、找不到就报错（**不返回空链**）、歧义**不替你挑**；
3. **链**：每一跳都写出 ``via``，且 ``via`` 必须是**真实列名**；
4. **版本**：从行上收，不猜；字符串版本标签单列（不硬转 int 被静默丢掉）；
5. **同一商品**：真去核对发布归属；"核对不了"与"不一致"**分开记**；
6. **等待态**：``waiting`` 与 ``broken`` 分开；手册 §13 的措辞；
7. **三段可查**：口播依据 / 镜头原片 / 结论指标；
8. **HTTP**：状态码语义（422 改请求 / 404 不存在 / 409 数据接不上）；
9. **接线**：路由挂在自己的命名空间下。

⚠️ 环境纪律（P8 的实测教训）：临时目录 **D 盘 + 纯 ASCII**；
``--basetemp`` 父目录**先建**；测试库是持久文件 ⇒ 造数用 uuid 后缀。
"""
from __future__ import annotations

import ast
import re
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import engine
from app.main import app
from app.services import content_brief as cb
from app.services import trace as TR

import p9_fixtures as FX
from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具

_SERVICE = Path(__file__).resolve().parents[1] / "app" / "services" / "trace.py"

#: 本模块自己造的表（按外键依赖倒序清）。
_TABLES = (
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


def _trace(db, kind, ident, **kw):
    return TR.trace_chain(db, anchor_kind=kind, anchor_id=str(ident), **kw)


def _codes(items) -> list[str]:
    return [i["code"] for i in items]


# ================================================================ 1. 只读
def _db_calls(path: Path) -> list[str]:
    """收集**以数据库句柄为接收者**的调用（``db.add`` / ``db.commit`` …）。

    ⚠️ 不能只按方法名扫：``dict.update(...)`` 与 ``db.query(...).update(...)``
    名字一样、性质完全不同。按"接收者是不是 ``db``"区分，才不会逼人去改代码迁就扫描器。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.func.attr for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "db"]


_SQL_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", re.I)


def _sql_writes(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and _SQL_WRITE.search(n.value)]


def test_service_has_no_write_calls():
    """**只读**：模块里没有 ``db.add`` / ``db.commit`` / ``db.flush`` / ``db.delete``。

    追溯一旦能写，它就不再是证据。
    ⚠️ 按 AST 看**接收者**而不是扫文本：模块开头就写着"本模块没有 INSERT/UPDATE/DELETE"，
    文本扫描会把那句注释当违规 —— 那种扫描器只会逼人去改注释。
    """
    forbidden = {"add", "add_all", "commit", "flush", "delete", "execute",
                 "exec_driver_sql", "merge", "bulk_save_objects", "bulk_update_mappings"}
    hits = sorted(set(_db_calls(_SERVICE)) & forbidden)
    assert not hits, f"trace.py 出现了写调用：{hits}（追溯必须只读）"


def test_service_has_no_write_sql():
    """**只读**：模块里没有 INSERT INTO / UPDATE … SET / DELETE FROM 的 SQL 字面量。"""
    bad = _sql_writes(_SERVICE)
    assert not bad, f"trace.py 出现了写 SQL：{bad}"


def test_public_surface_has_no_write_verbs():
    """公开函数里没有"写"动词 —— 防的是**以后加的**那一版。"""
    public = [n for n in dir(TR) if not n.startswith("_") and callable(getattr(TR, n))]
    bad = [n for n in public
           if n.startswith(("create_", "save_", "update_", "delete_", "set_", "write_"))]
    assert not bad, f"追溯服务出现了写入口：{bad}"


# ================================================================ 2. 锚点
def test_unknown_anchor_kind_is_rejected(db):
    with pytest.raises(TR.TraceError) as exc:
        _trace(db, "sqlite_master", "1")
    assert exc.value.code == "ANCHOR_KIND_UNKNOWN"


def test_blank_anchor_id_is_rejected(db):
    with pytest.raises(TR.TraceError) as exc:
        _trace(db, "product", "   ")
    assert exc.value.code == "INVALID_FIELD"


def test_missing_anchor_raises_instead_of_empty_chain(db):
    """找不到锚点 ⇒ **报错**，不返回一条空链。

    空链最危险：调用方会把它读成"这条内容什么都没做过"。
    """
    with pytest.raises(TR.TraceError) as exc:
        _trace(db, "product", str(uuid.uuid4()))
    assert exc.value.code == "ANCHOR_NOT_FOUND"


def test_render_without_plan_is_refused(db):
    """``plan_id`` 为空 ⇒ 拒绝从它追溯，**不拿"最近的一条计划"顶上**。"""
    render = FX.make_render(db, None)
    with pytest.raises(TR.TraceError) as exc:
        _trace(db, "render", render.id)
    assert exc.value.code == "RENDER_WITHOUT_PLAN"


def test_publication_requires_a_render_by_schema(db):
    """``publications.render_id`` 是 **NOT NULL** ⇒ "发布没有成片"这种数据造不出来。

    所以服务里**没有** ``PUBLICATION_WITHOUT_RENDER`` 这条分支 —— 不是漏了，
    是结构上不可能。写一条永远打不到的分支，等于往报告里添一条假证据。
    这条用例把"为什么没有那条分支"钉在**库约束**上，而不是靠一段注释自说自话。
    """
    assert models.Publication.__table__.columns["render_id"].nullable is False
    assert not hasattr(TR, "PUBLICATION_WITHOUT_RENDER")


def test_ambiguous_anchor_lists_candidates_instead_of_picking(db, tmp_path):
    """一个分析背后有两条内容时，**不替你挑一条** —— 挑错就是沿错误链追溯。"""
    product, variant = FX.seed_product(db)
    srid = FX.link_source(db, product)
    brief_a = FX.make_brief(db, variant, objective="A 款开场")
    brief_b = FX.make_brief(db, variant, objective="B 款开场")
    snaps = []
    for brief in (brief_a, brief_b):
        asset = FX.make_asset(db, tmp_path, filename=f"{brief.id}.mp4")
        FX.bind_asset(db, asset, variant)
        FX.make_shot(db, asset, variants=[variant.id])
        plan = FX.make_plan(db, brief)
        render = FX.make_render(db, plan)
        pub = FX.make_publication(db, render, srid=srid)
        snaps.append(FX.make_snapshot(db, pub))
    run = FX.make_analysis(db, snaps)

    with pytest.raises(TR.TraceError) as exc:
        _trace(db, "analysis", run.id)
    assert exc.value.code == "AMBIGUOUS_ANCHOR"
    assert "条内容任务书" in exc.value.message
    assert "不替你挑" in (exc.value.hint or ""), f"提示里没说明不替人挑：{exc.value.hint}"


def test_all_anchors_resolve_to_the_same_spine(db, tmp_path):
    """七个锚点解析到**同一条主干**（product_id + brief_id）。"""
    chain = FX.build_chain(db, tmp_path)
    spines = {}
    for kind in ("product", "brief", "plan", "render", "publication", "analysis", "feedback"):
        out = _trace(db, kind, chain[kind].id)
        spines[kind] = (out["spine"]["product_id"], out["spine"]["brief_id"])
    assert len(set(spines.values())) == 1, f"主干不一致：{spines}"
    assert spines["product"][0] == chain["product"].id
    assert spines["product"][1] == chain["brief"].id


# ================================================================ 3. 链路
def test_chain_walks_from_analysis_back_to_product(db, tmp_path):
    """「沿任一**结果**追溯全部输入版本」—— 从结论出发能一路走到商品与事实版本。"""
    chain = FX.build_chain(db, tmp_path)
    out = _trace(db, "analysis", chain["analysis"].id)
    kinds = {n["kind"] for n in out["nodes"]}
    for required in ("product", "variant", "fact_version", "brief",
                     "shot", "plan", "render", "publication", "snapshot",
                     "analysis", "feedback"):
        assert required in kinds, f"链上缺 {required}：{sorted(kinds)}"
    # 反向：结果 → 输入。这就是 §17 那句"沿任一结果追溯全部输入版本"。
    refs = {n["ref"] for n in out["nodes"]}
    assert f"brief:{chain['brief'].id}" in refs
    assert f"fact_version:{chain['brief'].fact_version_ids[0]}" in refs


def test_every_link_names_a_real_column(db, tmp_path):
    """每条边都写出 ``via``，且 ``via`` 是**模型里真实存在的列**。

    这条用例防的是"看起来连上了"：只要允许 ``via`` 随便写，
    追溯就会退化成一段没人能复核的叙述。
    """
    chain = FX.build_chain(db, tmp_path)
    out = _trace(db, "analysis", chain["analysis"].id)
    assert out["links"], "一条边都没有，说明没真走链"

    tables = models.Base.metadata.tables
    for link in out["links"]:
        assert link["via_kind"] in ("foreign_key", "shared_list"), link
        # via 形如 `table.column` 或 `a.x ∩ b.y`（集合相交）
        for part in link["via"].split(" ∩ "):
            table, _, column = part.strip().partition(".")
            assert table in tables, f"不存在的表：{table!r}（via={link['via']}）"
            assert column in tables[table].columns, \
                f"不存在的列：{table}.{column}（via={link['via']}）"
        assert link["from"] != link["to"]


def test_shared_list_links_are_marked_as_such(db, tmp_path):
    """**没有外键**的跳必须标 ``shared_list`` —— 精度比外键低，不能混为一谈。"""
    chain = FX.build_chain(db, tmp_path)
    out = _trace(db, "product", chain["product"].id)
    shared = [l for l in out["links"] if l["via_kind"] == "shared_list"]
    assert shared, "brief↔variant / brief↔shot 都是集合相交，至少要有一条被标出来"
    for link in shared:
        assert "∩" in link["via"] or link["via"].endswith("ids"), link


def test_versions_are_collected_from_rows_not_guessed(db, tmp_path):
    """版本从**行上收**：同一任务书有两版计划 ⇒ ``versions["plan"] == [1, 2]``。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    FX.make_plan(db, chain["brief"], seed=1)
    out = _trace(db, "brief", chain["brief"].id)
    assert out["versions"]["plan"] == [1, 2]
    assert out["versions"]["brief"] == [1]
    assert out["versions"]["fact_version"] == [1]


def test_string_version_label_is_not_silently_dropped(db, tmp_path):
    """``analysis_version`` 是**字符串标签**，要单列。

    若一律按 int 收，``isinstance(..., int)`` 会把它**静默丢掉** ——
    输出里少一个键，看起来却像"本来就没有版本"。
    """
    chain = FX.build_chain(db, tmp_path)
    out = _trace(db, "analysis", chain["analysis"].id)
    assert out["versions"]["analysis_version"] == ["1"]
    assert out["versions"]["schema_version"] == ["selection-feedback/1"]


def test_plan_on_older_brief_is_a_note_not_a_break(db, tmp_path):
    """计划照的是旧版任务书 ⇒ 记 ``notes``，**不算断链**。

    ⚠️ 这是**防御性**检查：正常情况下每版任务书是**独立一行**，
    计划不会挂在一个 version 更高的行上。本用例直接改 ``brief.version`` 模拟
    被外部改过的库（团队确实会直接动活库），用来证明这条提示真的会出来。
    """
    chain = FX.build_chain(db, tmp_path, publish=False)
    brief = chain["brief"]
    brief.version = brief.version + 1
    db.commit()

    out = _trace(db, "brief", brief.id)
    assert "PLAN_BUILT_ON_OLDER_BRIEF" in _codes(out["notes"])
    assert out["broken"] == [], "旧版任务书不是断链，不能进 broken"


def test_publication_that_cannot_reach_a_plan_is_named(db, tmp_path):
    """**追溯不到计划的发布**必须被点名，而不是表现成"这个商品没发布"。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    render = chain["render"]
    render.plan_id = None                       # 渲染没回填 plan_id
    db.commit()
    pub = FX.make_publication(db, render, srid=chain["srid"])

    out = _trace(db, "product", chain["product"].id)
    broken = [b for b in out["broken"]
              if b["code"] == "PUBLICATION_WITHOUT_TRACEABLE_PLAN"]
    assert broken, f"没点名：{out['broken']}"
    assert broken[0]["publication_id"] == pub.id
    assert out["completeness"]["closed"] is False


# ================================================================ 4. 同一商品
def test_product_mismatch_is_detected(db, tmp_path):
    """T36「**同一**内容商品」：发布映射到别的商品 ⇒ 必须报出来。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    other, _ = FX.seed_product(db, name="另一个商品")
    other_srid = FX.link_source(db, other)
    pub = FX.make_publication(db, chain["render"], srid=other_srid)

    out = _trace(db, "product", chain["product"].id)
    consistency = out["product_consistency"]
    assert consistency["consistent"] is False
    assert consistency["mismatches"][0]["id"] == pub.id
    assert consistency["mismatches"][0]["found_product_id"] == other.id


def test_unmappable_publication_is_uncheckable_not_consistent(db, tmp_path):
    """"核对不了"与"一致"**分开记**。

    混成一件事的后果：没有映射的发布会被算成"一致"，等于默认通过。
    """
    chain = FX.build_chain(db, tmp_path, publish=False)
    pub = FX.make_publication(db, chain["render"], srid=None)

    out = _trace(db, "product", chain["product"].id)
    consistency = out["product_consistency"]
    assert consistency["consistent"] is True          # 没有**不一致**
    assert consistency["uncheckable"], "没有映射的发布必须进 uncheckable"
    assert consistency["uncheckable"][0]["id"] == pub.id
    assert consistency["checked_publications"] == 1


def test_shot_outside_brief_variants_is_recorded_as_uncheckable(db, tmp_path):
    """镜头带了任务书之外的规格 ⇒ 归属不唯一，**不当作一致证据**。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    from app.services import product_catalog as catalog

    other_variant = catalog.create_variant(db, product=chain["product"],
                                          variant_key="50cm")
    db.commit()
    asset = FX.make_asset(db, tmp_path, filename="outside.mp4")
    FX.make_shot(db, asset, variants=[other_variant.id])

    out = _trace(db, "product", chain["product"].id)
    reasons = [u for u in out["product_consistency"]["uncheckable"]
               if u["kind"] == "shot"]
    assert reasons, f"没记下归属不唯一的镜头：{out['product_consistency']}"
    assert "任务书之外" in reasons[0]["reason"]


# ================================================================ 5. 等待 ≠ 失败
def test_not_arrived_is_waiting_not_failure(db, tmp_path):
    """未到货 ⇒ ``WAITING_ARRIVAL``，**不是失败**（手册 §13）。"""
    chain = FX.build_chain(db, tmp_path, arrived=False, publish=False)
    out = _trace(db, "product", chain["product"].id)
    assert "WAITING_ARRIVAL" in _codes(out["waiting"])
    assert out["broken"] == []
    assert out["completeness"]["stage"] == "variant"


def test_unpublished_is_waiting_publish(db, tmp_path):
    chain = FX.build_chain(db, tmp_path, publish=False)
    out = _trace(db, "product", chain["product"].id)
    assert out["completeness"]["waiting_reason"] == "WAITING_PUBLISH"
    assert out["completeness"]["stage"] == "render"
    assert out["completeness"]["closed"] is False
    assert "还没有发布记录" in out["completeness"]["waiting_detail"]


def test_no_window_is_waiting_window(db, tmp_path):
    chain = FX.build_chain(db, tmp_path, snapshot=False)
    out = _trace(db, "product", chain["product"].id)
    assert out["completeness"]["waiting_reason"] == "WAITING_WINDOW"
    assert out["completeness"]["stage"] == "publication"


def test_no_receipt_is_waiting_receipt(db, tmp_path):
    """有反馈包但没回执 ⇒ 等店主确认，**不能说闭环**。"""
    chain = FX.build_chain(db, tmp_path, feedback_status="EXPORTED")
    out = _trace(db, "product", chain["product"].id)
    assert out["completeness"]["waiting_reason"] == "WAITING_RECEIPT"
    assert out["completeness"]["closed"] is False


def test_closed_is_record_level_only(db, tmp_path):
    """``closed`` 只在**记录层面**成立 —— 它不等于端到端通过。

    ⚠️ P9.3 起这条链路会同时出现 ``closed=True`` 与 ``waiting=[WAITING_ACTION_RECEIPT]``。
    这不是矛盾，正是**本条用例要证明的事**：记录层面（反馈包回执已导入）闭合了，
    而 T36 第三段那一步（店主确认行动、且被下一轮引用）还在等。
    ``closed`` 若因为"等店主"而变 False，那它就和 ``waiting`` 说了同一件事，
    两者都不再各自有用。
    """
    chain = FX.build_chain(db, tmp_path)
    out = _trace(db, "feedback", chain["feedback"].id)
    assert out["completeness"]["closed"] is True
    # 记录层面闭合，但行动层还等着 —— 两者**同时**成立才叫"只到记录层面"。
    assert out["completeness"]["waiting_reason"] == "WAITING_ACTION_RECEIPT"
    note = out["completeness"]["note"]
    assert "端到端" in note
    assert "不表示" in note


def test_product_without_brief_does_not_raise(db):
    """商品还没有任务书：正常早期阶段，返回 stage=product + WAITING_BRIEF。"""
    product, _ = FX.seed_product(db)
    out = _trace(db, "product", product.id)
    assert out["no_brief"] is True
    assert out["completeness"]["stage"] == "product"
    assert "WAITING_BRIEF" in _codes(out["waiting"])
    assert out["nodes"] and out["nodes"][0]["kind"] == "product"


def test_product_anchor_prefers_the_branch_that_has_a_chain(db, tmp_path):
    """商品有新版任务书时，仍要沿**有发布的那一条**追溯。

    否则会输出"等待排计划"，而这个商品其实已经发过一条 —— 那是最会骗人的错。
    """
    chain = FX.build_chain(db, tmp_path)                 # brief v1 上有全链
    FX.add_fact_version(db, chain["variant"],
                        facts={**FX.FULL_FACTS,
                               "material": {"value": "999银", "source": "OWNER_CONFIRMED"}})
    newer = FX.make_brief(db, chain["variant"])          # 新版任务书（没有计划）
    assert newer.version == 2 and newer.id != chain["brief"].id

    out = _trace(db, "product", chain["product"].id)
    assert out["spine"]["brief_id"] == chain["brief"].id, "取了最新版 ⇒ 会把已发布的内容藏起来"
    assert out["completeness"]["stage"] == "feedback"

    other_note = [n for n in out["notes"] if n["code"] == "PRODUCT_HAS_OTHER_CONTENT"]
    assert other_note, f"没说明还有别的版本：{out['notes']}"
    assert any(o["version"] == 2 for o in other_note[0]["others"])


# ================================================================ 6. 三段可查
def test_claim_basis_resolves_each_line_to_a_fact_value(db, tmp_path):
    """「某条**口播依据**」：每句话 → 字段 → **具体取值 + 来源 + 事实版本**。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    out = _trace(db, "brief", chain["brief"].id)
    basis = out["lookups"]["claim_basis"]
    assert basis["unresolved_total"] == 0, f"有解不出的字段：{basis}"
    assert basis["spoken_lines"], "口播句一条都没落出来"

    resolved = [b for line in basis["spoken_lines"] for b in line["basis"]]
    assert resolved, "一句口播的依据都没解出来"
    for row in resolved:
        assert row["fact_version_id"]
        assert row["value"] not in (None, "", [])
        assert row["source"], f"取值没有来源：{row}"


def test_claim_basis_keeps_unresolved_fields_visible(db, tmp_path):
    """事实版本里少了字段 ⇒ 记进 ``unresolved``，**不编一个值**。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    brief = chain["brief"]
    fv = db.get(models.ProductFactVersion, brief.fact_version_ids[0])
    trimmed = {k: v for k, v in (fv.facts or {}).items() if k != "material"}
    fv.facts = trimmed
    db.commit()

    out = _trace(db, "brief", brief.id)
    basis = out["lookups"]["claim_basis"]
    assert basis["unresolved_total"] > 0
    unresolved = [f for line in basis["spoken_lines"] for f in line["unresolved"]]
    assert "material" in unresolved
    # 解不出的字段**不能**出现在 basis 里（不能拿别的字段的值顶上）
    assert not [b for line in basis["spoken_lines"] for b in line["basis"]
                if b["field"] == "material"]


def test_shot_origins_points_to_the_raw_file_and_time_range(db, tmp_path):
    """「某**镜头原片**」：计划片段 → 镜头 → 原片路径 + 起止毫秒。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    out = _trace(db, "plan", chain["plan"].id)
    origins = out["lookups"]["shot_origins"]
    assert origins["plan_id"] == chain["plan"].id
    assert origins["segments"], "计划里有段，却一个原片都没落出来"
    assert origins["unresolved"] == []
    for seg in origins["segments"]:
        assert seg["file_path"], f"没有原片路径：{seg}"
        assert Path(seg["file_path"]).is_file()
        assert seg["file_available"] is True
        assert seg["source_in_ms"] is not None and seg["source_out_ms"] is not None


def test_shot_origins_reports_missing_file_without_breaking_chain(db, tmp_path):
    """原片文件不见了 ⇒ ``file_available=False``，但**链路不算断**。

    两件事必须分开：记录接不上（数据问题）与文件没了（存储问题）。
    """
    chain = FX.build_chain(db, tmp_path, publish=False)
    out = _trace(db, "plan", chain["plan"].id)
    victim = Path(out["lookups"]["shot_origins"]["segments"][0]["file_path"])
    victim.unlink()

    out2 = _trace(db, "plan", chain["plan"].id)
    flags = [s["file_available"] for s in out2["lookups"]["shot_origins"]["segments"]]
    assert False in flags
    assert out2["broken"] == [], "文件没了不是链路断"


def test_conclusion_metrics_keeps_zero_and_missing_apart(db, tmp_path):
    """「某**结论指标**」：明确 0 与缺失**分开**报，比率算不出就 ``None`` + 原因。"""
    chain = FX.build_chain(db, tmp_path, plays=1000, likes=100)
    pub = chain["publication"]
    zero = FX.make_snapshot(db, pub, plays=0, likes=5,
                            cutoff=datetime(2026, 10, 3, 12, 0, 0))
    half = FX.make_snapshot(db, pub, plays=None, likes=3,
                            cutoff=datetime(2026, 10, 4, 12, 0, 0))
    run = FX.make_analysis(db, [chain["snapshot"], zero, half])

    out = _trace(db, "analysis", run.id)
    rows = {r["snapshot_id"]: r for r in out["lookups"]["conclusion_metrics"]["snapshots"]}
    assert rows[chain["snapshot"].id]["rate"] == pytest.approx(0.1)
    assert rows[zero.id]["rate"] is None
    assert "明确为 0" in rows[zero.id]["rate_unavailable_reason"]
    assert rows[half.id]["rate"] is None
    assert "缺失" in rows[half.id]["rate_unavailable_reason"]
    assert rows[half.id]["plays"] is None, "缺失被写成了 0"


def test_lookups_report_what_is_missing(db, tmp_path):
    """没有的那一段**明说没有**，不返回空壳让人以为"查过了、是空的"。"""
    chain = FX.build_chain(db, tmp_path, publish=False)
    out = _trace(db, "plan", chain["plan"].id)
    assert out["lookups"]["conclusion_metrics"] is None
    assert out["lookups"]["missing"] == ["conclusion_metrics"]


# ================================================================ 7. HTTP
def test_http_trace_returns_404_for_unknown_anchor(client):
    resp = client.get(f"/api/v1/trace/product/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "ANCHOR_NOT_FOUND"


def test_http_trace_returns_409_for_render_without_plan(client, db):
    render = FX.make_render(db, None)
    resp = client.get(f"/api/v1/trace/render/{render.id}")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "RENDER_WITHOUT_PLAN"


def test_http_trace_returns_422_for_unknown_kind(client):
    resp = client.get("/api/v1/trace/sqlite_master/1")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "ANCHOR_KIND_UNKNOWN"


def test_http_render_anchor_is_addressable_by_string_id(client, db, tmp_path):
    """成片的主键是 **INTEGER**，URL 里是**字符串** —— 端到端必须能用。

    ⚠️ 这条用例**不是**在验证某段"类型转换代码"：实测（注入
    ``render_anchor_skips_pk_coercion``）证明，去掉转换后它**照样绿** ——
    SQLite 对 INTEGER 亲和性的列会隐式转换，PG 也会按列类型解析字面量。
    所以原本写的那层 ``_coerce_pk`` 被**删掉**了：留一段无法证伪的保险，
    比没有更糟（它会让人以为"这里有个必须存在的机制"）。
    """
    chain = FX.build_chain(db, tmp_path, publish=False)
    resp = client.get(f"/api/v1/trace/render/{chain['render'].id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["spine"]["brief_id"] == chain["brief"].id
    assert body["completeness"]["waiting_reason"] == "WAITING_PUBLISH"


def test_http_summary_lists_each_content(client, db, tmp_path):
    """一个商品有几条内容就列几条 —— **不合并成一句"已完成"**。"""
    chain = FX.build_chain(db, tmp_path)
    FX.add_fact_version(db, chain["variant"],
                        facts={**FX.FULL_FACTS,
                               "material": {"value": "999银", "source": "OWNER_CONFIRMED"}})
    FX.make_brief(db, chain["variant"])

    resp = client.get(f"/api/v1/trace/product/{chain['product'].id}/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["content_count"] == 2
    stages = {c["stage"] for c in body["contents"]}
    assert "feedback" in stages and "brief" in stages, f"两条内容的阶段没有分开：{body}"


# ================================================================ 8. 接线
def test_route_is_mounted_under_its_own_namespace():
    """``/api/v1/trace`` 是**独立命名空间**。

    P8.3 §3.8 的教训：拿 ``startswith("/api/v1/selection")`` 去判，
    会把 ``selection-feedback`` 一起算进来。这里按**路径段**核对。
    """
    paths = app.openapi()["paths"]
    trace_paths = [p for p in paths if p.split("/")[:4] == ["", "api", "v1", "trace"]]
    assert "/api/v1/trace/{anchor_kind}/{anchor_id}" in trace_paths
    assert "/api/v1/trace/product/{product_id}/summary" in trace_paths
    # 只增不改：这些端点全是 GET（不要隐式业务动作）
    for path in trace_paths:
        assert set(paths[path].keys()) == {"get"}, f"{path} 不该有写方法"
    # 与 P8 的三棵树不混
    for other in ("/api/v1/selection", "/api/v1/selection-feedback",
                  "/api/v1/content-evidence"):
        assert not any(p.startswith(other + "/") for p in trace_paths)
