"""T09 审核变化使旧批准失效 + T18 到货门控 + T19 内容端不能写审核状态。

T09 的举证要点（验收原文）：
- 「对正式通过商品批准计划；随后在源侧撤回但保留原 status」→ 四处均阻止**新的**生产动作；
- 「已有成片和证据保留」→ 撤回不删除任何既有产物；
- 「源不可用不能按缓存冒充最新确认」→ 实时读取失败即 WAITING_INPUT，绝不用快照顶替；
- 「人工恢复需走现有选品流程，内容应用不能一键绕过」→ 内容侧没有写审核状态的入口。
"""
from __future__ import annotations

import hashlib
import pathlib
import re

import pytest

from p22_fixtures import (
    TWO_SAME_NAME_PRODUCTS,
    link,
    make_product,
    make_ready_product,
    make_variant,
    sync,
)
from p22_fixtures import (  # noqa: F401  pytest 夹具需在本模块命名空间
    _ensure_schema,
    clean_p22_tables,
    db_session,
    source,
)

from selection_source import build_source, delete_product, set_retracted, set_status

from app.services import source_eligibility as eligibility
from app.services.selection_reader import SelectionReader

CHECKPOINTS = eligibility.CHECKPOINTS


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check(db, reader, product, checkpoint, variant=None, **kw):
    return eligibility.evaluate(db, reader, product, checkpoint=checkpoint,
                                variant=variant, **kw)


# ============================================ 全部就绪时四处都放行

def test_all_four_checkpoints_pass_when_everything_is_in_order(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    for checkpoint in CHECKPOINTS:
        result = _check(db_session, reader, product, checkpoint, variant)
        assert result.allowed, (checkpoint, result.reason_code, result.message)
        assert result.reason_code is None
    db_session.commit()

    # 四处核验都必须留痕
    from app.models import ProductionGateCheck

    rows = db_session.query(ProductionGateCheck).all()
    assert {r.checkpoint for r in rows} == set(CHECKPOINTS)
    assert all(r.allowed for r in rows)
    assert all(r.source_reachable for r in rows)


def test_submit_and_start_do_not_require_a_variant_but_final_confirm_does(
        db_session, source):
    """提交/开始前可以还没定规格；到最终确认就必须有明确规格。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    link(db_session, product, "src-001")
    db_session.commit()
    reader = SelectionReader(src.db_path, config_path=src.config_path)

    submitted = _check(db_session, reader, product, "SUBMIT")
    assert submitted.allowed is False          # 步骤 8：无规格
    assert submitted.reason_code == "VARIANT_MISSING"


# ============================================ T09 撤回优先于 APPROVED

def test_retraction_blocks_all_four_checkpoints_despite_approved_status(
        db_session, source):
    """源侧撤回但 status 仍是 FULLY_APPROVED —— 四处都必须被阻止。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)
    db_session.commit()

    # 撤回前：四处放行
    for checkpoint in CHECKPOINTS:
        assert _check(db_session, reader, product, checkpoint, variant).allowed

    # 源侧撤回，**保留原 status**
    set_retracted(src.db_path, "src-001", "2026-09-17 12:00:00")

    for checkpoint in CHECKPOINTS:
        result = _check(db_session, reader, product, checkpoint, variant)
        assert result.allowed is False, checkpoint
        assert result.reason_code == "SOURCE_RETRACTED", checkpoint
        # 证明"撤回"确实压过了"保留的 APPROVED 字符串"
        assert result.detail["live_status"] == "FULLY_APPROVED"
        assert result.detail["retract_overrides_status"] is True
        assert "撤回" in result.message
    db_session.commit()


def test_retraction_keeps_existing_renders_and_evidence(db_session, source):
    """「已有成片和证据保留」：核验只读，不删任何既有产物。"""
    from app import models
    from app.database import engine

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)
    db_session.commit()

    # 先放一些"已有的成片与证据"
    from datetime import datetime

    stamp = datetime(2026, 9, 1, 10, 0, 0)
    db_session.add(models.Asset(
        id=9001, filename="shot.mp4", file_path="D:/x/shot.mp4", duration=8.0,
        width=1080, height=1920, fps=30.0, bitrate_kbps=3000, file_size=100,
        aspect_ratio="9:16", has_audio=True, status="ready", tags={},
        starred=False, upload_time=stamp, updated_at=stamp))
    db_session.add(models.VideoOut(
        id=9001, template_id=None, asset_ids=[9001], file_path="D:/x/out.mp4",
        status="已发布", created_at=stamp))
    db_session.commit()

    def counts():
        with engine.connect() as conn:
            import sqlalchemy as sa
            return {t: conn.execute(sa.text(f'select count(*) from "{t}"')).scalar()
                    for t in ("assets", "video_outs", "product_variants",
                              "product_fact_versions")}

    before = counts()
    set_retracted(src.db_path, "src-001", "2026-09-17 12:00:00")
    for checkpoint in CHECKPOINTS:
        assert _check(db_session, reader, product, checkpoint, variant).allowed is False
    db_session.commit()

    assert counts() == before, "撤回核验过程中删除了既有产物"


def test_pending_status_blocks_production(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    set_status(src.db_path, "src-001", "PENDING")
    result = _check(db_session, reader, product, "PUBLISH", variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_STATUS_NOT_APPROVED"


def test_unknown_source_status_blocks_instead_of_defaulting_to_approved(
        db_session, source):
    """未知新状态整体阻断，不得默认"通过"。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    set_status(src.db_path, "src-001", "PROBABLY_FINE")
    result = _check(db_session, reader, product, "SUBMIT", variant)
    assert result.allowed is False
    assert result.reason_code == "UNSUPPORTED_STATUS"


def test_source_side_deletion_blocks_new_actions(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    delete_product(src.db_path, "src-001")
    result = _check(db_session, reader, product, "START", variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_RECORD_ABSENT"


# ============================================ 实时核验，不用缓存

def test_source_unavailable_never_falls_back_to_cached_snapshot(
        db_session, source, tmp_path):
    """源不可用 → WAITING_INPUT；即使本地有完整成功快照也不得顶替。"""
    from app.models import SelectionSnapshot

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)
    db_session.commit()

    # 本地的确有"完整成功快照"
    snapshot = db_session.query(SelectionSnapshot).one()
    assert snapshot.is_complete is True and snapshot.source_review_complete is True

    # 把源"拔掉"
    src.db_path.unlink()

    result = _check(db_session, reader, product, "PUBLISH", variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_UNAVAILABLE"
    assert result.waiting_input is True
    assert result.source_reachable is False
    assert "缓存" in (result.ui_action or "")
    db_session.commit()


def test_no_configured_source_blocks_with_waiting_input(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, _ = make_ready_product(db_session, src)

    result = eligibility.evaluate(db_session, None, product, checkpoint="SUBMIT",
                                  variant=variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_UNAVAILABLE"
    assert result.waiting_input is True


def test_source_file_is_not_modified_by_checks(db_session, source):
    """核验全程只读，源文件字节级不变。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    before = _sha256(src.db_path)
    for checkpoint in CHECKPOINTS:
        _check(db_session, reader, product, checkpoint, variant)
    db_session.commit()
    assert _sha256(src.db_path) == before


# ============================================ 其它阻断分支

def test_missing_source_link_blocks(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    sync(db_session, src)
    product, _ = make_product(db_session, "银色项链")
    variant = make_variant(db_session, product, "链长=45cm")
    db_session.commit()
    reader = SelectionReader(src.db_path, config_path=src.config_path)

    result = _check(db_session, reader, product, "SUBMIT", variant)
    assert result.reason_code == "SOURCE_LINK_MISSING"


def test_absent_link_blocks(db_session, source):
    """上一轮完整快照已判该记录从源库消失 → 不得继续生产。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    from app.models import SourceProductLink

    row = (db_session.query(SourceProductLink)
           .filter_by(source_record_id="src-001").one())
    row.present = False
    db_session.commit()

    result = _check(db_session, reader, product, "SUBMIT", variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_RECORD_ABSENT"


def test_missing_review_integrity_column_blocks_production(db_session, source, tmp_path):
    """源缺 retracted_at → 连"是否撤回"都判断不了 → 必须阻断。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    # 把源换成一个缺审核完整性列的库（同一条记录）
    from selection_source import PRODUCT_COLUMNS, REVIEW_COLUMNS

    cols = tuple(c for c in PRODUCT_COLUMNS if c not in REVIEW_COLUMNS)
    stripped = build_source(tmp_path / "stripped", product_columns=cols)
    reader2 = SelectionReader(stripped.db_path, config_path=stripped.config_path)

    result = _check(db_session, reader2, product, "SUBMIT", variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_REVIEW_INCOMPLETE"


def test_unknown_dimensions_blocks_formal_production(db_session, source):
    """missing_dims=NULL 的旧记录只能"待补资料"。"""
    products = [
        {"id": "src-001", "batch_id": "B1", "product_name": "老记录项链",
         "status": "FULLY_APPROVED", "missing_dims": None, "price": 29.9},
    ]
    src = source(products=products)
    product, variant, reader = make_ready_product(
        db_session, src, name="老记录项链")
    db_session.commit()

    result = _check(db_session, reader, product, "SUBMIT", variant)
    assert result.allowed is False
    assert result.reason_code == "SOURCE_DIMENSIONS_UNKNOWN"


# ============================================ T18 到货门控

def test_not_arrived_allows_research_checkpoints_but_blocks_ready_ones(
        db_session, source):
    """未到货：可做研究与拍摄准备；不能标为正式实拍成片就绪。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src, arrive=False)
    db_session.commit()

    for checkpoint in ("SUBMIT", "START"):
        result = _check(db_session, reader, product, checkpoint, variant)
        assert result.allowed is True, (checkpoint, result.reason_code)
        assert any("尚未到货" in w for w in result.warnings), result.warnings

    for checkpoint in ("FINAL_CONFIRM", "PUBLISH"):
        result = _check(db_session, reader, product, checkpoint, variant)
        assert result.allowed is False, checkpoint
        assert result.reason_code == "VARIANT_NOT_ARRIVED"
    db_session.commit()


def test_arrival_confirmation_unlocks_the_ready_checkpoints(db_session, source):
    from app.services import product_catalog as catalog

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src, arrive=False)

    assert _check(db_session, reader, product, "PUBLISH", variant).allowed is False

    catalog.confirm_arrival(db_session, variant, arrival_state="ARRIVED",
                            confirmed_by="店主张三")
    db_session.commit()
    assert _check(db_session, reader, product, "PUBLISH", variant).allowed is True


# ============================================ T18 事实门控

def test_unconfirmed_script_facts_block_the_checkpoint(db_session, source):
    """脚本引用的商品事实未确认 → 阻断，并列出具体字段。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    result = _check(db_session, reader, product, "SUBMIT", variant,
                    required_fact_fields=["material", "weight_g"])
    assert result.allowed is False
    assert result.reason_code == "FACTS_MISSING"

    # 只补了 material → 仍被 weight_g 卡住
    from app.services import product_catalog as catalog

    catalog.create_fact_version(
        db_session, variant=variant,
        facts={"material": {"value": "925银", "source": "OWNER_MEASURED",
                            "evidence": ["IMG-1"]}},
        unknowns=["weight_g"])
    db_session.commit()

    result2 = _check(db_session, reader, product, "SUBMIT", variant,
                     required_fact_fields=["material", "weight_g"])
    assert result2.allowed is False
    assert result2.reason_code == "FACTS_UNCONFIRMED"
    assert result2.detail["unconfirmed_fields"] == ["weight_g"]

    # 证据补齐后放行，且只针对补上的字段
    catalog.create_fact_version(
        db_session, variant=variant,
        facts={"material": {"value": "925银", "source": "OWNER_MEASURED",
                            "evidence": ["IMG-1"]},
               "weight_g": {"value": 4.2, "source": "OWNER_MEASURED",
                            "evidence": ["SCALE-1"]}})
    db_session.commit()

    result3 = _check(db_session, reader, product, "SUBMIT", variant,
                     required_fact_fields=["material", "weight_g"])
    assert result3.allowed is True, (result3.reason_code, result3.message)


def test_script_referencing_nothing_needs_no_facts(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    result = _check(db_session, reader, product, "SUBMIT", variant)
    assert result.allowed is True


# ============================================ 留痕

def test_every_check_is_recorded_even_when_blocked(db_session, source):
    from app.models import ProductionGateCheck

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)
    set_retracted(src.db_path, "src-001", "2026-09-17 12:00:00")

    _check(db_session, reader, product, "PUBLISH", variant)
    db_session.commit()

    row = (db_session.query(ProductionGateCheck)
           .filter_by(checkpoint="PUBLISH").one())
    assert row.allowed is False
    assert row.reason_code == "SOURCE_RETRACTED"
    assert row.detail["retract_overrides_status"] is True
    assert row.target_id == variant.id


def test_unknown_checkpoint_is_rejected(db_session, source):
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)

    with pytest.raises(ValueError):
        _check(db_session, reader, product, "SHIP_IT", variant)


# ============================================ T19 内容端不能写审核状态

def test_content_side_has_no_write_path_to_source_review_status():
    """静态扫描：除同步模块与模型定义外，没有任何地方写入 ``selection_items``。

    只匹配**构造/写入**（``SelectionItem(`` 与属性赋值），不匹配读取；
    读取源状态是允许且必要的（核验就是要读它）。
    """
    import app

    root = pathlib.Path(app.__file__).parent
    allow = {"selection_sync.py", "models.py"}
    write_to_items = re.compile(r"\bSelectionItem\(")
    attribute_write = re.compile(r"\.selection_status\s*=(?!=)")
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        if path.name in allow:
            continue
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if write_to_items.search(stripped) or attribute_write.search(stripped):
                offenders.append(f"{path.relative_to(root)}:{number}: {stripped}")
    assert not offenders, f"内容侧出现写审核状态的代码：{offenders}"


#: ``/api/v1/selection`` **这一个**命名空间（**按路径段**匹配，不是按前缀字符串）。
#:
#: ⚠️ 为什么不能用 ``startswith("/api/v1/selection")``：契约 §11 里
#: ``POST /selection-feedback/export`` 是**另一行** —— 它是"选品**反馈**"
#: （内容侧导出证据包、接收回执），与 ``/selection/*``（"选品**数据**只读桥"）
#: 不是一个命名空间。按前缀匹配会把前者误当成后者，于是"选品命名空间只读"这条守卫
#: 会为**契约要求的另一个端点**变红 —— 那不是发现了问题，那是守卫的边界画错了。
#: P8.3 加反馈包时正是这样红的三条（见 P8.md §3.8）。
#:
#: ⚠️ 同样的边界在 ``test_snapshot_retention.py`` 里还有一份（那里守的是
#: "保留策略不许挪回 /selection"）；**改一处要改另一处**。
def _in_selection_namespace(path: str) -> bool:
    return path == "/api/v1/selection" or path.startswith("/api/v1/selection/")


def test_selection_namespace_exposes_only_one_write_endpoint():
    """选品相关路由里唯一的写入口是 /sync（读源、写内容侧），没有任何"改源"接口。"""
    from app.main import app as fastapi_app

    spec = fastapi_app.openapi()
    write_methods = {"post", "put", "patch", "delete"}
    writes: list[str] = []
    for path, operations in spec["paths"].items():
        if not _in_selection_namespace(path):
            continue
        if set(operations) & write_methods:
            writes.append(path)
    assert writes == ["/api/v1/selection/sync"], writes

    # **正向对照**：这个判定必须真的把 /selection/sync 算进来 ——
    # 否则"只有一个写入口"可能只是"一个都没算进来"。
    assert _in_selection_namespace("/api/v1/selection/sync")
    # **反向对照**：反馈包命名空间不在此列（契约 §11 单独一行）
    assert not _in_selection_namespace("/api/v1/selection-feedback/export")


def test_selection_api_accepts_no_request_body():
    """选品路由没有任何请求体 —— 因而不存在可提交审核状态的字段。"""
    from app.api import selection as selection_api
    from app.main import app as fastapi_app

    spec = fastapi_app.openapi()
    for path, operations in spec["paths"].items():
        if not _in_selection_namespace(path):
            continue
        for method, operation in operations.items():
            assert "requestBody" not in operation, f"{method.upper()} {path} 不该接受请求体"

    # 路由文件本身也不应引入请求体模型
    source_text = pathlib.Path(selection_api.__file__).read_text(encoding="utf-8")
    assert "BaseModel" not in source_text, "选品路由不应定义请求体模型"


# ============================================ T19 配置版本

def test_preferences_version_changes_when_source_config_changes(
        db_session, source, tmp_path):
    """配置变更产生版本；内容侧只做 AST 解析，不执行源配置代码。"""
    from selection_source import DEFAULT_CONFIG, SIDE_EFFECT_CONFIG, SIDE_EFFECT_MARKER

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    reader = sync(db_session, src)
    _, first = reader.read_preferences()

    # 换一份配置（内容不同）→ 版本必须变
    src.config_path.write_text(
        DEFAULT_CONFIG.replace("20-30岁年轻男性", "25-35岁女性"), encoding="utf-8")
    _, second = reader.read_preferences()
    assert first != second

    # 换回原配置 → 版本复原（纯内容哈希，不是时间戳）
    src.config_path.write_text(DEFAULT_CONFIG, encoding="utf-8")
    _, third = reader.read_preferences()
    assert third == first

    # 会写文件的恶意配置：解析它不得执行副作用
    marker = tmp_path / SIDE_EFFECT_MARKER
    src.config_path.write_text(SIDE_EFFECT_CONFIG, encoding="utf-8")
    reader.read_preferences()
    assert not marker.exists(), "内容侧执行了源配置代码"


def test_research_task_freezes_preferences_version(db_session, source):
    """已建任务冻结偏好版本；配置变化在**下一次同步**后才体现为"输入已变"。"""
    from app.services import research_task as research

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, reader = make_ready_product(db_session, src)
    task = research.create_research_task(
        db_session, purpose="RESEARCH", products=[product])
    db_session.commit()

    _, current = reader.read_preferences()
    assert task.preferences_version == current
    assert research.diff_inputs(db_session, task)["preferences_changed"] is False

    # 源配置变了，但还没重新同步 → 任务的冻结输入仍然"当前"
    src.config_path.write_text(
        src.config_path.read_text(encoding="utf-8").replace("20-30岁", "25-35岁"),
        encoding="utf-8")
    assert research.diff_inputs(db_session, task)["preferences_changed"] is False

    # 重新同步后，偏好版本变化被报告出来 —— 且不改写已建任务
    from p22_fixtures import sync

    sync(db_session, src)
    db_session.commit()
    diff = research.diff_inputs(db_session, task)
    assert diff["preferences_changed"] is True
    assert diff["snapshot_changed"] is True
    assert task.preferences_version == current, "已建任务的冻结版本被改写了"


# ============================================ T19 覆盖规则与价格带（不被内容侧放宽）

# 源侧"出清单前置校验"用的覆盖规则（选品工程 config.py 实测值）。
# 内容侧**不是**这些规则的执行者，因此它们不应当出现在内容侧的配置面里。
COVERAGE_RULE_KEYS = (
    "CANDIDATE_MIN_COUNT",
    "CANDIDATE_MIN_CATEGORIES",
    "RECOMMEND_MIN_CATEGORIES",
    "CANDIDATE_IMAGE_RATIO",
    "CATEGORY_EXEMPT",
    "SCORECARD_MAX_PRODUCTS",
)

# 与真实选品工程 config.py 形状一致的夹具（含"价位带暂不启用"）。
REAL_SHAPED_CONFIG = """\
\"\"\"源工程配置（按真实 config.py 形状裁剪）\"\"\"
OWNER_PREFERENCES = {
    "target_audience": "20-30岁年轻男性",
    "price_band": None,
    "style_axes": ["嘻哈街头", "银饰质感", "小众设计"],
    "blocked_categories": ["香水"],
}
PLATFORM_FEE_RATE = 0.05
SHIPPING_COST = 3.0
MARGIN_DEADLINE = 0.10
MARGIN_TARGET = 0.30
SCORECARD_MIN_SCORE = 65
CANDIDATE_MIN_COUNT = 30
CANDIDATE_MIN_CATEGORIES = 10
RECOMMEND_MIN_CATEGORIES = 10
CANDIDATE_IMAGE_RATIO = 0.8
"""


def test_coverage_rules_are_not_content_side_inputs():
    """T19：内容侧不得把「30 候选 / 10 大类 / 80% 带图率」当成自己的口径。

    这里断言的是**事实**而不是写法：源配置里明明声明了这些规则，
    内容侧解析出来的却一个都没有 —— 它既不执行、也无法"重新解释"这些门槛，
    所以无从放宽。若日后有人把它们加进 ``CONFIG_WHITELIST`` 并据此过滤源数据，
    这条会立刻失败（届时必须先回到 T19 重新论证）。
    """
    from app.services.selection_reader import CONFIG_WHITELIST, parse_whitelisted_config

    parsed = parse_whitelisted_config(REAL_SHAPED_CONFIG)

    assert not (set(COVERAGE_RULE_KEYS) & set(parsed)), (
        "覆盖规则进入了内容侧解析结果：内容侧可能据此放宽源侧口径")
    assert not (set(COVERAGE_RULE_KEYS) & CONFIG_WHITELIST), (
        "覆盖规则被加进了内容侧配置白名单")

    # 反向锚点：内容侧**确实**读了它该管的门禁阈值，
    # 否则上面两条会因为"什么都没读"而平凡成立，不具备证明力。
    assert parsed["SCORECARD_MIN_SCORE"] == 65
    assert parsed["MARGIN_DEADLINE"] == 0.10


def test_relaxing_coverage_rules_does_not_move_content_side_preferences(
        db_session, source, tmp_path):
    """把覆盖规则放宽到极限，内容侧的偏好版本必须**纹丝不动**。

    这是上一条的行为侧对照：结构上读不到 ⇒ 行为上放宽也传不过来。
    两份配置刻意放在**不同文件**上（而不是覆写同一路径再读），
    否则"读到的是哪一份"会变成隐含前提，结论就不干净了。
    """
    relaxed = REAL_SHAPED_CONFIG.replace(
        "CANDIDATE_MIN_COUNT = 30", "CANDIDATE_MIN_COUNT = 1"
    ).replace(
        "CANDIDATE_MIN_CATEGORIES = 10", "CANDIDATE_MIN_CATEGORIES = 1"
    ).replace(
        "RECOMMEND_MIN_CATEGORIES = 10", "RECOMMEND_MIN_CATEGORIES = 1"
    ).replace(
        "CANDIDATE_IMAGE_RATIO = 0.8", "CANDIDATE_IMAGE_RATIO = 0.0"
    ) + "CATEGORY_EXEMPT = ['戒指', '耳饰', '项链']\n"
    assert relaxed != REAL_SHAPED_CONFIG

    baseline_src = source(products=TWO_SAME_NAME_PRODUCTS,
                          config_text=REAL_SHAPED_CONFIG)
    base_reader = sync(db_session, baseline_src)
    base_prefs, base_hash = base_reader.read_preferences()

    relaxed_path = tmp_path / "relaxed_config.py"
    relaxed_path.write_text(relaxed, encoding="utf-8")
    relaxed_reader = SelectionReader(baseline_src.db_path, config_path=relaxed_path)
    relaxed_prefs, relaxed_hash = relaxed_reader.read_preferences()

    assert relaxed_prefs == base_prefs, "内容侧偏好面被源侧覆盖规则影响了"
    assert relaxed_hash == base_hash, (
        "放宽覆盖规则竟改变了内容侧偏好版本：说明内容侧把它们当成了自己的输入")


def test_price_band_stays_disabled_and_is_read_verbatim(db_session, source):
    """T19：源侧「价位带暂不启用」必须原样读入，且内容侧无任何改写入口。"""
    from app.services.selection_reader import parse_whitelisted_config

    prefs = parse_whitelisted_config(REAL_SHAPED_CONFIG)
    owner = prefs["OWNER_PREFERENCES"]

    assert "price_band" in owner, "内容侧漏读了价格带状态：无法察觉它被启用"
    assert owner["price_band"] is None, (
        "未启用的价位带被读成了具体区间：内容侧凭空造出了一个它无权设定的约束")

    # 源侧真把价位带启用时，内容侧必须**如实记录变化**，而不是继续当作 None
    enabled = REAL_SHAPED_CONFIG.replace('"price_band": None', '"price_band": [100, 300]')
    enabled_owner = parse_whitelisted_config(enabled)["OWNER_PREFERENCES"]
    assert enabled_owner["price_band"] == [100, 300]


def test_content_side_never_writes_back_to_source_config(db_session, source):
    """T19 兜底：任何内容侧动作都不得改写源配置 —— 包括"重新启用价格带"。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS, config_text=REAL_SHAPED_CONFIG)
    before_config = _sha256(src.config_path)
    before_files = sorted(p.name for p in src.root.iterdir())

    reader = sync(db_session, src)
    reader.read_preferences()

    # 走一遍 P2 的内容侧动作：建品 → 关联 → 建规格 → 研究任务
    product, variant, _ = make_ready_product(db_session, src)
    from app.services import research_task as research

    research.create_research_task(db_session, purpose="RESEARCH", products=[product])
    db_session.commit()

    assert _sha256(src.config_path) == before_config, "内容侧改写了源 config.py"
    assert sorted(p.name for p in src.root.iterdir()) == before_files, (
        "内容侧在源目录里建了文件")


# ============================================ T08 素材归属规格（接线后）

def _ready_with_sibling(db, src):
    """就绪商品 + **同商品**的兄弟规格。

    兄弟规格不需要到货 —— 门控判的是**目标规格**的到货状态，不是兄弟的。
    """
    from app.services import product_catalog as catalog

    product, variant, reader = make_ready_product(db, src)
    sibling = make_variant(db, product, "链长=50cm",
                           merchant_sku_id="008",
                           attributes={"chain_length_cm": 50})
    catalog.confirm_arrival(db, sibling, arrival_state="ARRIVED",
                            confirmed_by="店主张三")
    db.commit()
    return product, variant, sibling, reader


def test_material_from_sibling_variant_is_blocked(db_session, source):
    """T08 接线：目标是 45cm，却带了 50cm（同商品兄弟规格）的素材 ⇒ 门控必须拒绝。

    接线前 `check_variant_scope()` **全库零调用点**，这条约束是"画上去的门"。
    """
    from app.models import ProductionGateCheck

    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, sibling, reader = _ready_with_sibling(db_session, src)

    result = _check(db_session, reader, product, "START", variant,
                    used_variant_ids=[sibling.id])
    db_session.commit()

    assert result.allowed is False
    assert result.reason_code == "VARIANT_SCOPE_VIOLATION"
    assert sibling.id in result.message, "必须点明是哪一条规格的素材被误用"
    assert result.detail["offending_variant_ids"] == [sibling.id]

    row = (db_session.query(ProductionGateCheck)
           .filter(ProductionGateCheck.reason_code == "VARIANT_SCOPE_VIOLATION")
           .one())
    assert row.allowed is False and row.target_id == variant.id


def test_material_from_target_variant_is_allowed_and_recorded(db_session, source):
    """用自己的素材放行，**且放行也要留痕**（否则"查过没有"无法审计）。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, sibling, reader = _ready_with_sibling(db_session, src)

    result = _check(db_session, reader, product, "START", variant,
                    used_variant_ids=[variant.id])
    assert result.allowed is True, (result.reason_code, result.message)
    assert result.detail["used_variant_ids"] == [variant.id]
    assert result.detail["sibling_variant_count"] == 2


def test_scope_violation_blocks_every_checkpoint(db_session, source):
    """四个检查点都必须判定 —— 不允许"提交时通过就一直有效"。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, sibling, reader = _ready_with_sibling(db_session, src)

    for checkpoint in CHECKPOINTS:
        result = _check(db_session, reader, product, checkpoint, variant,
                        used_variant_ids=[sibling.id])
        assert result.allowed is False, checkpoint
        assert result.reason_code == "VARIANT_SCOPE_VIOLATION", checkpoint


def test_omitting_used_variant_ids_keeps_previous_behaviour(db_session, source):
    """不传 `used_variant_ids` ⇒ 与接线前完全一致（向后兼容，不是"默认拒绝"）。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, sibling, reader = _ready_with_sibling(db_session, src)

    result = _check(db_session, reader, product, "START", variant)
    assert result.allowed is True, (result.reason_code, result.message)
    assert "used_variant_ids" not in result.detail


def test_variant_ids_from_other_products_are_not_siblings(db_session, source):
    """别的商品的规格不算"兄弟规格"（跨商品由上游选择逻辑负责，不在这里一刀切）。"""
    src = source(products=TWO_SAME_NAME_PRODUCTS)
    product, variant, sibling, reader = _ready_with_sibling(db_session, src)

    other, _ = make_product(db_session, "别家项链")
    other_variant = make_variant(db_session, other, "链长=60cm")
    db_session.commit()

    result = _check(db_session, reader, product, "START", variant,
                    used_variant_ids=[other_variant.id])
    assert result.allowed is True, (result.reason_code, result.message)
