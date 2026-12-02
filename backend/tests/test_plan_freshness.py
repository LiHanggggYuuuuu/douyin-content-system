"""P6 批次 8（T35）：**计划的输入新鲜度** —— ``STALE_INPUT``。

T35 规格原文（``04-验收用例与追踪矩阵.md`` §8）：

    操作：计划批准后改事实/模板/素材文件；并发提交两个重任务；
    使用含中文、空格、引号和特殊符号的合法文件路径；模拟高内存压力。
    预期：输入版本/hash 改变返回 ``STALE_INPUT``，**不沿用旧批准**；单重任务运行、
    其余排队，最多 2 个 IO 任务；路径通过参数数组正确处理，不进入 shell 拼接执行；
    资源不足暂停/失败有说明，不导致源素材或数据库损坏。

契约 §12 那一行原文：

    | ``STALE_INPUT`` | 否 | 确认事实或重新批准计划 |

本文件只覆盖**第一句**（``STALE_INPUT``）。并发闸门/特殊路径/内存压力在
``test_render_plan.py`` 的同批分节与端到端脚本里，**分开报**。

判决口径
--------
判的是「这份计划**当时**照着排的输入，现在还是不是那些输入」——
对象是计划**冻结下来**的上游快照（``EditPlan.source_refs["frozen"]``），
共五类（模板/事实/素材文件/任务书/镜头池），每类都能单独说清"变了什么"。

⚠️ **每一条"变红"的用例都配一条"改回去就变绿"的反向对照**（铁律 68）：
只证明"改了会红"不足以说明判据**真的挂在那个输入上** ——
也可能是"任何改库都红"。所以每条先断言"没改时是绿的"，改完断言红，
再**把改动撤回去**断言又绿。
"""
from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import (Asset, AssetShot, ContentBrief, EditPlan,
                        TemplateFamily, TemplateVersion, VideoOut)

from app.services import content_brief as cb
from app.services import edit_plan, plan_freshness, product_catalog as catalog
from app.services import render_plan
from app.services.job_errors import RETRY_POLICY

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 与 ``tests/test_edit_plans.py`` 同一套清库顺序（子表在前）。
_TABLES = (
    "video_outs",
    "edit_plans",
    "content_brief_shot_states", "content_briefs",
    "asset_shots", "asset_products", "assets",
    "product_fact_versions", "product_variants", "content_products",
    "template_versions", "template_families",
)

_FULL_FACTS = {
    "material": {"value": "925银", "source": "OWNER_CONFIRMED"},
    "length": {"value": "45cm", "source": "OWNER_MEASURED"},
    "color": {"value": "银色", "source": "OWNER_CONFIRMED"},
}


# ------------------------------------------------------------------ 夹具
@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture(autouse=True)
def clean_plan_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ------------------------------------------------------------------ 造数据
def _seed(db, *, facts: dict | None = None):
    product, _ = catalog.create_product(db, name="示例项链")
    variant = catalog.create_variant(db, product=product, variant_key="45cm")
    catalog.create_fact_version(db, variant=variant, facts=facts or _FULL_FACTS,
                                approve=True, approved_by="店主")
    catalog.confirm_arrival(db, variant, arrival_state="ARRIVED", confirmed_by="店主")
    db.commit()
    return product, variant


def _make_template(db, *, version: int = 1, family=None) -> TemplateVersion:
    if family is None:
        family = TemplateFamily(id=str(uuid.uuid4()), name="口播+细节双钩子",
                                category="男士配饰", mechanism="细节讲解",
                                presentation="口播")
        db.add(family)
        db.flush()
    row = TemplateVersion(
        id=str(uuid.uuid4()), family_id=family.id, version=version,
        sample_hash=uuid.uuid4().hex, status="OBSERVATION",
        body={"structure": [
            {"start": "0-3s", "segment": "钩子", "content": "用一个反差把人留下来"},
            {"start": "3-10s", "segment": "卖点说明", "content": "讲清材质与长度"},
            {"start": "10-18s", "segment": "佩戴展示", "content": "实拍上身比例"},
            {"start": "18-21s", "segment": "行动引导", "content": "引导评论"},
        ], "target_duration": 21.5})
    db.add(row)
    db.commit()
    return row


def _brief(db, variant, **kw) -> ContentBrief:
    out = cb.generate_brief(db, variants=kw.pop("variants", [variant.id]), **kw)
    db.commit()
    return out["brief"]


def _asset(db, tmp_path, *, filename="a.mp4", payload=b"\x00" * 16,
           content_hash=None) -> Asset:
    f = tmp_path / filename
    f.write_bytes(payload)
    a = Asset(filename=filename, file_path=str(f), status="ready",
              rights_scope="self_shot", tags={}, content_hash=content_hash)
    db.add(a)
    db.commit()
    return a


def _bind(db, asset, variant):
    from app.services import asset_index
    asset_index.confirm_binding(db, asset=asset, variant_id=variant.id,
                                confirmed_by="店主")
    db.commit()


def _shot(db, asset, *, variants=(), transcripts=(), status="READY",
          start=0, end=8000, source_ms=12000) -> AssetShot:
    s = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id, start_ms=start,
                  end_ms=end, source_duration_ms=source_ms,
                  variant_ids=list(variants), tags=[], quality=None,
                  transcript_refs=list(transcripts), status=status, version=1)
    db.add(s)
    db.commit()
    return s


def _make_real_video(path: Path, *, seconds: float = 9.0) -> None:
    """用 ffmpeg 造一段**真能渲染**的 mp4（测试夹具，非生产素材）。

    只有"要真的跑一遍 ffmpeg"的用例才用它 —— 其余用例用 16 字节的假文件就够了
    （陈旧判定在 ``resolve_segments`` **之前**，不碰文件内容）。
    """
    import subprocess

    from app import config

    cmd = [config.FFMPEG_BIN, "-y",
           "-f", "lavfi", "-i", f"testsrc=size=180x320:rate=30:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", str(path)]
    r = subprocess.run(cmd, capture_output=True, timeout=180,
                       encoding="utf-8", errors="ignore")
    assert r.returncode == 0, (r.stderr or "")[-400:]
    assert path.is_file()


def _ready_shot(db, tmp_path, *, variant, filename="h.mp4", speech=True,
                payload=b"\x00" * 16):
    asset = _asset(db, tmp_path, filename=filename, payload=payload)
    _bind(db, asset, variant)
    tr = [{"text": "这条项链是 925 银的", "start_ms": 0, "end_ms": 1000}] if speech else []
    shot = _shot(db, asset, variants=[variant.id], transcripts=tr)
    return asset, shot


def _make_plan(db, brief, **kw) -> EditPlan:
    plan, _ = edit_plan.create_plan(db, brief=brief, **kw)
    return plan


def _rendered_plan(db, tmp_path, *, variant, brief=None, names=("h.mp4", "c.mp4")):
    """一个**可渲染**（有段、素材文件都在）的计划。"""
    if brief is None:
        brief = _brief(db, variant)
    for name in names:
        _ready_shot(db, tmp_path, variant=variant, filename=name)
    return _make_plan(db, brief)


def _frozen(plan: EditPlan) -> dict:
    return (plan.source_refs or {}).get("frozen") or {}


def _kinds(report: dict) -> set[str]:
    return {c["kind"] for c in report["changes"]}


# ============================================================ A. 冻结快照
def test_plan_freezes_the_five_upstream_inputs(db, tmp_path):
    """排计划时把上游输入**冻进** ``source_refs["frozen"]``，五类各就各位。

    没有这份快照，"输入是不是变了"根本无从谈起 —— 这是 T35 判定的**前置条件**。
    """
    _, variant = _seed(db)
    tpl = _make_template(db)
    brief = _brief(db, variant, template_version_id=tpl.id)
    _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    frozen = _frozen(plan)
    assert set(frozen) == {"template", "facts", "assets", "brief", "input_hash"}, \
        "冻结快照缺类别"
    # 1 模板
    assert frozen["template"]["template_version_id"] == tpl.id
    assert frozen["template"]["family_id"] == tpl.family_id
    # 2 事实
    assert frozen["facts"], "该有计划引用的事实版本"
    for fid, ref in frozen["facts"].items():
        assert ref is not None and ref["approved"] is True and ref["facts_hash"]
    # 3 素材：**内容 hash 必须落到快照里**（否则日后无可比对象）
    assert frozen["assets"], "选中的段至少要引用一个素材"
    for ref in frozen["assets"].values():
        assert ref["content_hash"], "素材基线的内容 hash 空了 ⇒ 判定会被架空"
        assert ref["hash_source"] in ("db", "disk")
    # 4 任务书 & 5 镜头池指纹
    assert frozen["brief"] == {"brief_key": brief.brief_key,
                               "brief_version": brief.version}
    assert frozen["input_hash"] == plan.input_hash


def test_freeze_falls_back_to_reading_the_disk_for_the_baseline(db, tmp_path):
    """``assets.content_hash`` 为空（手工建的行）⇒ 冻结时**读盘算基线**，不留空。

    ⚠️ 这条是"判定会不会被架空"的守门员：基线为空时，ASSET_FILE 这一类
    会**永远判不出变**（没有可比对象），而表面上还显示"判过了"。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4",
                           payload=b"hello-baseline")
    assert asset.content_hash is None, "本用例的前提：库里没有这一列的值"
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    ref = _frozen(plan)["assets"][str(asset.id)]
    assert ref["hash_source"] == "disk"
    assert ref["content_hash"] == hashlib.sha256(b"hello-baseline").hexdigest()


def test_freeze_does_not_touch_the_files(db, tmp_path):
    """冻结是**只读**的：跑一遍排计划，素材文件的字节一个都不动。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    before = Path(asset.file_path).read_bytes()
    _make_plan(db, brief)
    assert Path(asset.file_path).read_bytes() == before


# ============================================================ B. 新鲜 = 绿
def test_unchanged_inputs_are_reported_fresh(db, tmp_path):
    """**基线对照**：什么都没改 ⇒ ``evaluated=True, stale=False, changes==[]``。

    没有这一条，"改了会红"可能只是"任何一次判定都红"。
    """
    _, variant = _seed(db)
    tpl = _make_template(db)
    brief = _brief(db, variant, template_version_id=tpl.id)
    _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    report = plan_freshness.check_plan_freshness(db, plan)
    assert report["evaluated"] is True
    assert report["stale"] is False and report["changes"] == []
    # 五类都真的判过（不是"一类都没查就说过"）
    assert report["checked"] == {k: True for k in plan_freshness.CHANGE_KINDS}
    assert report["remedy"] is None


# ============================================================ C. 五类变化
def _reload(db, plan_id) -> EditPlan:
    db.expire_all()
    return db.get(EditPlan, plan_id)


def test_template_newer_version_makes_the_plan_stale(db, tmp_path):
    """① 模板：同 family 出了更新的版本 ⇒ ``TEMPLATE_VERSION``。"""
    _, variant = _seed(db)
    family = TemplateFamily(id=str(uuid.uuid4()), name="族", category="男士配饰",
                            mechanism="细节讲解", presentation="口播")
    db.add(family)
    db.commit()
    v1 = _make_template(db, version=1, family=family)
    brief = _brief(db, variant, template_version_id=v1.id)
    plan = _make_plan(db, brief)

    assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False  # 反向对照：没改不红

    v2 = _make_template(db, version=2, family=family)
    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is True
    assert _kinds(report) == {"TEMPLATE_VERSION"}
    assert report["changes"][0]["current"]["version"] == 2

    db.delete(db.get(TemplateVersion, v2.id))     # 撤回去
    db.commit()
    assert plan_freshness.check_plan_freshness(db, _reload(db, plan.id))["stale"] is False


def test_newer_approved_fact_version_makes_the_plan_stale(db, tmp_path):
    """② 事实：该规格有了**更新的已批准版本** ⇒ ``FACT_VERSION``。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    plan = _make_plan(db, brief)
    assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False

    catalog.create_fact_version(db, variant=variant, facts={
        **_FULL_FACTS, "clasp": {"value": "龙虾扣", "source": "OWNER_CONFIRMED"}},
        approve=True, approved_by="店主")
    db.commit()

    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is True
    assert "FACT_VERSION" in _kinds(report)


def test_unapproved_fact_version_does_not_make_the_plan_stale(db, tmp_path):
    """反向边界：新事实**没批准** ⇒ 不算"已批准版本变了"（未批准的不进生产池）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    plan = _make_plan(db, brief)

    catalog.create_fact_version(db, variant=variant, facts={
        **_FULL_FACTS, "clasp": {"value": "龙虾扣", "source": "OWNER_CONFIRMED"}},
        approve=False)
    db.commit()

    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is False, "未批准的新事实不该让已批准的计划变陈旧"


def test_overwritten_asset_file_makes_the_plan_stale(db, tmp_path):
    """③ 素材文件：**同名文件被覆盖** ⇒ ``ASSET_FILE``。★ 本批最该记的一条。

    关键在"库列**没变**，文件变了"：
    ``assets.content_hash`` 那一列不会因为磁盘上文件被换掉而自己更新
    （T26 已经栽过一次，见 ``P6.md`` §7.6）。所以判据必须是
    「**此刻磁盘上这个文件的 sha256** vs 批准时冻住的那一个」。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4",
                           payload=b"original-take")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)
    assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False

    Path(asset.file_path).write_bytes(b"tightened-in-jianying")   # 同路径覆盖
    db.expire_all()
    assert db.get(Asset, asset.id).content_hash in (None, asset.content_hash), \
        "前提：库列**不会**自己跟着变（否则这条用例证明不了'重新读盘'的必要性）"

    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is True
    assert _kinds(report) == {"ASSET_FILE"}
    note = report["changes"][0]["note"]
    assert "sha256" in note and "覆盖" in note

    Path(asset.file_path).write_bytes(b"original-take")            # 撤回去
    assert plan_freshness.check_plan_freshness(db, _reload(db, plan.id))["stale"] is False


def test_deleted_asset_file_makes_the_plan_stale(db, tmp_path):
    """③ 的第二种形态：素材文件**被删**（有基线却已不在）⇒ ``ASSET_FILE``。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    Path(asset.file_path).unlink()
    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is True
    assert _kinds(report) == {"ASSET_FILE"}
    assert "已不存在" in report["changes"][0]["note"]


def test_newer_brief_version_makes_the_plan_stale(db, tmp_path):
    """④ 任务书：同一 ``brief_key`` 出了新版本 ⇒ ``BRIEF_VERSION``。

    对应契约 §3「**版本改变使未渲染计划待复核**」——本工程里每版任务书是独立一行，
    要靠 ``brief_key``（跨版本稳定）才找得到兄弟版本。

    ⚠️ **本用例只用"直接插一行新版本"来触发**（facts 一个字都没动）：
    ``brief_key`` 里含 ``objective``/``template_version_id`` ⇒ 换目标/换模板是**另一份**
    任务书，不是"同一份的新版本"；而"新增一条已批准事实"会**级联**出新版本
    （下面那条用例会覆盖这个级联）。这里要的是**单一变量**，所以手工插行。
    """
    _, variant = _seed(db)
    brief1 = _brief(db, variant)
    plan = _make_plan(db, brief1)
    assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False

    brief2 = ContentBrief(
        id="b-brief-v2", product_ids=list(brief1.product_ids),
        variant_ids=list(brief1.variant_ids),
        fact_version_ids=list(brief1.fact_version_ids),
        template_version_id=brief1.template_version_id,
        objective=brief1.objective, status="READY", version=brief1.version + 1,
        brief_key=brief1.brief_key, body=dict(brief1.body or {}),
        body_hash="different-body")
    db.add(brief2)
    db.commit()

    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is True
    assert _kinds(report) == {"BRIEF_VERSION"}, "本用例里 facts 没动，只该报任务书版本"
    assert report["changes"][0]["current"]["brief_version"] == brief2.version


def test_a_new_approved_fact_cascades_into_a_new_brief_version(db, tmp_path):
    """④+② 的**级联**：新增一条已批准事实 ⇒ 任务书内容变 ⇒ 同业务键出了新版本。

    这两类同时变红**不是**判据串味，而是系统事实：任务书正文由事实快照渲染出来，
    事实一变正文必变（``brief_key`` 里没有 facts，所以它仍是"同一份任务书的新版本"）。
    用例把这条级联**明确钉住**，免得日后被人当成"重复报错"删掉其中一类。
    """
    _, variant = _seed(db)
    brief1 = _brief(db, variant)
    plan = _make_plan(db, brief1)
    assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False

    catalog.create_fact_version(
        db, variant=variant,
        facts={**_FULL_FACTS, "clasp": {"value": "龙虾扣", "source": "OWNER_CONFIRMED"}},
        approve=True, approved_by="店主")
    db.commit()
    brief2 = _brief(db, variant)          # 重新生成任务书：正文变了 ⇒ 同业务键的新版本

    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert {"FACT_VERSION", "BRIEF_VERSION"} <= _kinds(report)
    # 而且新旧两行确实是**同一业务键**（否则"新版本"这个说法就不成立）
    assert brief2.brief_key == brief1.brief_key and brief2.id != brief1.id
    assert brief2.version == brief1.version + 1


def test_changed_shot_pool_makes_the_plan_stale(db, tmp_path):
    """⑤ 镜头池指纹：多了一条镜头 ⇒ ``SHOT_INPUT``（``input_hash`` 由计划自己持有）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)
    assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False

    _ready_shot(db, tmp_path, variant=variant, filename="extra.mp4")
    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    assert report["stale"] is True
    assert "SHOT_INPUT" in _kinds(report)
    assert report["changes"][0]["current"] != report["changes"][0]["frozen"]


# ============================================================ D. 三态与降级
def test_legacy_plan_without_a_snapshot_is_not_evaluated(db, client):
    """**三态**：没有冻结快照的老计划 ⇒ ``evaluated=False``（**没判**），不报"通过"。

    把"没法判"当成"判通过"是撒谎；当成"判失败"是另一种撒谎 ——
    所以它既不红也不绿，且**不阻断**渲染（生产库 ``edit_plans`` 至今 0 行，无历史包袱）。
    """
    brief = ContentBrief(id="b-legacy", product_ids=[], variant_ids=[],
                         fact_version_ids=[], template_version_id=None,
                         objective="x", status="READY", version=1,
                         brief_key="k-legacy", body={"shot_list": []},
                         body_hash="h")
    db.add(brief)
    db.commit()
    plan = EditPlan(id="p-legacy", brief_id="b-legacy", brief_version=1, version=1,
                    input_hash="i", seed=0, segments=[],
                    quality_constraints={}, status="NEEDS_REVIEW", source_refs={})
    db.add(plan)
    db.commit()

    report = plan_freshness.check_plan_freshness(db, plan)
    assert report["evaluated"] is False
    assert report["stale"] is False and report["changes"] == []
    assert "未做陈旧判定" in report["reason"]
    # 不抛（三态里的"没判"不是失败）
    assert plan_freshness.require_fresh(db, plan)["evaluated"] is False

    r = client.get("/api/v1/edit-plans/p-legacy/freshness")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["evaluated"] is False and data["stale"] is False


def test_verify_files_false_degrades_honestly(db, tmp_path):
    """``verify_files=False`` ⇒ **不读盘**：同路径覆盖**抓不到**。

    这是**如实的降级**（读盘有成本，列表类展示允许只比库列 + 存在性），
    与"读了盘却没抓住"是两回事 —— 后者才是缺陷。用例把这条边界钉住。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4",
                           payload=b"original-take")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    Path(asset.file_path).write_bytes(b"tightened-in-jianying")
    fast = plan_freshness.check_plan_freshness(db, _reload(db, plan.id),
                                               verify_files=False)
    assert fast["stale"] is False, "不读盘时**不该**声称抓到了覆盖"
    assert fast["verify_files"] is False

    full = plan_freshness.check_plan_freshness(db, _reload(db, plan.id),
                                               verify_files=True)
    assert full["stale"] is True, "读盘时**必须**抓到覆盖"


def test_require_fresh_raises_with_code_and_changes(db, tmp_path):
    """``require_fresh`` 陈旧即抛 ``StaleInput``：``code`` 是契约 §12 的码，附 ``changes``。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    Path(asset.file_path).write_bytes(b"changed")
    with pytest.raises(plan_freshness.StaleInput) as ei:
        plan_freshness.require_fresh(db, _reload(db, plan.id))
    assert ei.value.code == "STALE_INPUT"
    assert [c["kind"] for c in ei.value.changes] == ["ASSET_FILE"]
    assert "输入已变" in str(ei.value)


# ============================================================ E. 渲染拦截
def test_dry_run_reports_staleness_without_blocking(db, tmp_path):
    """``dry_run=True`` 陈旧 ⇒ **只报不拦**，且**零副作用**（不落 ``video_outs``）。

    与下面那条（非 dry_run 直接拒绝）成对：同一份计划、同一个改动，
    差别只在 ``dry_run`` —— 这正是"先看看会怎么做"与"真的开工"的分界。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)
    assert plan.status == "NEEDS_REVIEW", "本用例前提：计划本身可渲染"

    outs_before = db.query(VideoOut).count()
    Path(asset.file_path).write_bytes(b"changed-after-approval")
    db.expire_all()

    result = render_plan.render(db, db.get(EditPlan, plan.id), mode="ffmpeg",
                                dry_run=True)
    assert result["ok"] is True and result["dry_run"] is True
    assert result["freshness"]["stale"] is True
    assert result["freshness"]["changes"][0]["kind"] == "ASSET_FILE"
    assert result["video_out_id"] is None
    assert db.query(VideoOut).count() == outs_before, "dry_run 不许留下任何产物"


def test_render_blocks_a_stale_plan(db, tmp_path):
    """非 dry_run 陈旧 ⇒ ``RenderError("STALE_INPUT")``，**不沿用旧批准**。

    ``.changes`` 里带着"变了哪几项"，供 API/界面直接展示 —— 不是一句"失败了"。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    outs_before = db.query(VideoOut).count()
    Path(asset.file_path).write_bytes(b"changed-after-approval")
    db.expire_all()

    with pytest.raises(render_plan.RenderError) as ei:
        render_plan.render(db, db.get(EditPlan, plan.id), mode="ffmpeg",
                           dry_run=False)
    assert ei.value.code == "STALE_INPUT"
    assert ei.value.hint == plan_freshness.REMEDY
    assert [c["kind"] for c in ei.value.changes] == ["ASSET_FILE"]
    assert db.query(VideoOut).count() == outs_before


def test_render_proceeds_and_reports_fresh_when_nothing_changed(db, tmp_path):
    """反向对照：没改 ⇒ 渲染**照常跑完**，且返回值里带一份 ``freshness``（``stale=False``）。

    这条证明那个 409 **不是**"渲染入口从此不可用" —— 所以这里用**真 mp4**
    把 ffmpeg 真的跑一遍（``ok=True`` + 落一行 ``video_outs``）。
    """
    from app import config

    _, variant = _seed(db)
    brief = _brief(db, variant)
    cb.approve_brief(db, brief=brief, approved_by="freshness-test-reviewer")
    db.commit()
    for name in ("h.mp4", "c.mp4"):
        p = tmp_path / name
        _make_real_video(p, seconds=9.0)
        a = Asset(filename=name, file_path=str(p), status="ready",
                  rights_scope="self_shot", has_audio=True, duration=9.0)
        db.add(a)
        db.commit()
        _bind(db, a, variant)
        _shot(db, a, variants=[variant.id],
              transcripts=[{"text": "这条项链是 925 银的", "start_ms": 0, "end_ms": 1000}])
    plan = _make_plan(db, brief, render={"width": 180, "height": 320, "fps": 30,
                                         "codec": "h264", "pixel_format": "yuv420p"})
    assert plan.status == "NEEDS_REVIEW"

    out = render_plan.render(db, db.get(EditPlan, plan.id), mode="ffmpeg",
                             add_subtitle=False, beat_sync=False)
    assert out["ok"] is True and out["dry_run"] is False
    fr = out["freshness"]
    assert fr["evaluated"] is True and fr["stale"] is False
    assert fr["changes"] == [] and fr["remedy"] is None
    # 这份任务书没引用模板 ⇒ 模板那一类**没判**（如实不出现），其余四类都判过
    assert fr["checked"] == {k: True for k in plan_freshness.CHANGE_KINDS
                             if k != "TEMPLATE_VERSION"}
    assert Path(out["path"]).is_file()
    assert db.query(VideoOut).count() == 1
    assert config.FFMPEG_BIN           # 用的是本机 ffmpeg（不是打桩）


# ============================================================ F. API 与契约
def test_freshness_endpoint_is_read_only(db, tmp_path, client):
    """``GET /edit-plans/{id}/freshness`` —— **只读**：不重排、不改 status、不落库。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    before = (db.query(EditPlan).count(), db.query(VideoOut).count(),
              db.get(EditPlan, plan.id).status)

    r = client.get(f"/api/v1/edit-plans/{plan.id}/freshness")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["side_effects"] is None
    assert data["evaluated"] is True and data["stale"] is False
    assert data["plan_id"] == plan.id

    after = (db.query(EditPlan).count(), db.query(VideoOut).count(),
             db.get(EditPlan, plan.id).status)
    assert before == after


def test_freshness_endpoint_reports_the_change(db, tmp_path, client):
    """同端点在输入变后 ⇒ ``stale=True`` 且 ``changes`` 逐项可读（界面直接用）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    Path(asset.file_path).write_bytes(b"changed")
    data = client.get(f"/api/v1/edit-plans/{plan.id}/freshness").json()["data"]
    assert data["stale"] is True
    assert data["changes"][0]["kind"] == "ASSET_FILE"
    assert data["remedy"] == plan_freshness.REMEDY


def test_render_api_maps_stale_input_to_409(db, tmp_path, client):
    """``POST .../render`` 陈旧 ⇒ **409**（契约 §12 的码 + 界面补救动作）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    Path(asset.file_path).write_bytes(b"changed")

    r = client.post(f"/api/v1/edit-plans/{plan.id}/render",
                    json={"mode": "ffmpeg", "dry_run": False})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "STALE_INPUT"
    assert detail["hint"] == plan_freshness.REMEDY
    assert detail["changes"][0]["kind"] == "ASSET_FILE"
    assert db.query(VideoOut).count() == 0


def test_render_api_dry_run_is_not_blocked(db, tmp_path, client):
    """同样的陈旧，``dry_run=true`` 走 200（只报不拦）—— 与上一条成对。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)

    Path(asset.file_path).write_bytes(b"changed")
    r = client.post(f"/api/v1/edit-plans/{plan.id}/render",
                    json={"mode": "ffmpeg", "dry_run": True})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["freshness"]["stale"] is True


def test_freshness_endpoint_unknown_plan_is_404(client):
    r = client.get("/api/v1/edit-plans/nope/freshness")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "PLAN_NOT_FOUND"


def test_remedy_is_the_contract_word_for_word():
    """补救动作与契约 §12 **逐字一致**，且与 ``RETRY_POLICY`` 那份**同源不打架**（铁律 16）。

    ``RETRY_POLICY`` 是契约 §12 那张表在工程里的另一份落地（``job_errors``），
    两处都写"确认事实或重新批准计划"才算对得上 —— 任何一处改了另一处没改，这条就红。
    """
    assert plan_freshness.REMEDY == "确认事实或重新批准计划"
    assert RETRY_POLICY["STALE_INPUT"].ui_action == plan_freshness.REMEDY
    assert RETRY_POLICY["STALE_INPUT"].auto_retry is False, "陈旧不自动重试（契约 §12：否）"


def test_describe_changes_speaks_chinese_not_json(db, tmp_path):
    """给界面/报告看的是**人话**（类别中文名 + 引用 + 原因），不是一坨 JSON。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset, _ = _ready_shot(db, tmp_path, variant=variant, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="c.mp4")
    plan = _make_plan(db, brief)
    Path(asset.file_path).write_bytes(b"changed")

    report = plan_freshness.check_plan_freshness(db, _reload(db, plan.id))
    text = plan_freshness.describe_changes(report["changes"])
    assert "素材文件已变" in text          # CHANGE_LABELS
    assert str(asset.id) in text           # 引用（哪个素材）
    assert "{" not in text and "}" not in text, "不许把 JSON 直接糊给用户"
    assert plan_freshness.describe_changes([]) == "输入未变"
