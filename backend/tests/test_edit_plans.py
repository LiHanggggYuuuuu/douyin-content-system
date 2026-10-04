"""P6.1：**统一剪辑计划**（主 PRD §10；契约 §3 ``edit_plans`` / §7 ``EditPlan`` / §11；T22/T23）。

三条规格原文（逐字）：

    主 PRD §10：使用统一EditPlan作为FFmpeg直出与剪映草稿的共同输入，
    时间、字幕、裁剪、BGM来源一致。

    契约 §3：| edit_plans | id,brief_id,version,input_hash,seed,segments,
    quality_constraints,status | **严格引用asset_shot及区间** |

    契约 §11：| POST /edit-plans | brief_version,seed | **缺必需段返回可审阅缺口，不渲染** |

本文件要证明六件事（对应下面的 A–F 分节）：

1. **映射**：``body.shot_list`` 逐条 → 段落需求，且**角色标签真的到了排序入参**
   （首版把 ``ROLE_MATCH_TAGS`` 键写小写，两维恒判未知 —— 那条回归防线在此）；
2. **契约 §7 形状**：段严格引用 ``asset_shot.id`` 与**原片区间**，``timeline_in_ms`` 按真实片段时长逐段累加；
3. **缺必需段 ⇒ NEEDS_INPUT + 可审阅缺口 + 不渲染**（``video_outs`` 一行不加）；
4. **幂等与版本**：同输入同 seed 命中同一行；输入变 ⇒ 新版本且旧版转 ``SUPERSEDED``；
5. **只读端点无副作用**；
6. **硬过滤优先于相似分**在计划这一层同样成立（参考片永不补位）。

**全部走真实实现**：建商品/规格/事实/模板 → 真文件素材 → 真镜头 → 真排计划。
不打桩 —— 这条链路是纯本地确定性计算。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Asset, AssetShot, ContentBrief, EditPlan, VideoOut

from app.services import content_brief as cb
from app.services import product_catalog as catalog

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 清库顺序：子表在前。``edit_plans`` **不建外键**（计划是一次性输入快照），放哪都行，
#: 放最前只是习惯。镜头表在素材表前（``asset_shots.asset_id`` 指向 ``assets``）。
_TABLES = (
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
    """本文件里统一用 ``db`` 这个短名（夹具本体来自 p22_fixtures）。"""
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


def _seed(db, *, facts: dict | None = None, arrival: str = "ARRIVED"):
    """商品 + 规格 + 事实版本（+ 到货）。"""
    product, _ = catalog.create_product(db, name="示例项链")
    variant = catalog.create_variant(db, product=product, variant_key="45cm")
    catalog.create_fact_version(db, variant=variant, facts=facts or _FULL_FACTS,
                                approve=True, approved_by="店主")
    if arrival:
        catalog.confirm_arrival(db, variant, arrival_state=arrival, confirmed_by="店主")
    db.commit()
    return product, variant


def _brief(db, variant, **kw):
    out = cb.generate_brief(db, variants=kw.pop("variants", [variant.id]), **kw)
    db.commit()
    return out["brief"]


def _asset(db, tmp_path, *, rights="self_shot", tags=None, filename="a.mp4",
           real_file=True) -> Asset:
    path = ""
    if real_file:
        f = tmp_path / filename
        f.write_bytes(b"\x00" * 16)
        path = str(f)
    a = Asset(filename=filename, file_path=path, status="ready",
              rights_scope=rights, tags=dict(tags or {}))
    db.add(a)
    db.commit()
    return a


def _bind(db, asset, variant, *, confirmed=True):
    from app.services import asset_index

    if confirmed:
        asset_index.confirm_binding(db, asset=asset, variant_id=variant.id,
                                    confirmed_by="店主")
    else:
        asset_index.declare_candidates(db, asset=asset, variant_ids=[variant.id])
    db.commit()


def _shot(db, asset, *, status="READY", start=0, end=8000, source_ms=12000,
          variants=(), quality=None, transcripts=()) -> AssetShot:
    s = AssetShot(id=str(uuid.uuid4()), asset_id=asset.id, start_ms=start,
                  end_ms=end, source_duration_ms=source_ms,
                  variant_ids=list(variants), tags=[], quality=quality,
                  transcript_refs=list(transcripts), status=status, version=1)
    db.add(s)
    db.commit()
    return s


def _ready_shot(db, tmp_path, *, variant, speech=False, tags=None, **kw):
    """一条"该有的都有"的镜头：真文件 + self_shot + 已确认身份 + READY。

    ``speech=True`` 时挂一条**观测到的口播句**（``transcript_refs``），
    用来满足"必需声音存在"这条硬过滤。
    """
    asset = _asset(db, tmp_path, tags=tags, **{k: v for k, v in kw.items()
                                               if k in ("rights", "filename", "real_file")})
    _bind(db, asset, variant)
    tr = [{"text": "这条项链是 925 银的", "start_ms": 0, "end_ms": 1000}] if speech else []
    shot = _shot(db, asset, variants=[variant.id], transcripts=tr,
                 **{k: v for k, v in kw.items()
                    if k in ("status", "start", "end", "source_ms", "quality")})
    return asset, shot


def _post(client, brief, **over):
    body = {"brief_id": brief.id}
    body.update(over)
    return client.post("/api/v1/edit-plans", json=body)


# ============================================================ A. 映射
def test_sections_map_one_to_one_with_shot_list(db, tmp_path):
    """``body.shot_list`` 逐条 → 一个段落需求，逐项可对账。"""
    from app.services import edit_plan

    _, variant = _seed(db)
    brief = _brief(db, variant)
    sections = edit_plan.sections_from_brief(brief)

    assert len(sections) == len(brief.body["shot_list"])
    for spec, entry in zip(sections, brief.body["shot_list"]):
        assert spec["section_id"] == f"seg-{entry['seq']}"
        assert spec["role"] == entry["role"]
        assert spec["required"] == entry["required"]
        # 「必需口播」= entry["audio"] 逐字等于 "口播"（主 PRD §9：静音佩戴/特写可用）
        assert spec["requires_speech"] == (entry["audio"] == "口播")
        # 时长要求取下界（够不够长）
        assert spec["required_duration_ms"] == int(entry["duration_range_ms"][0])
        assert spec["required_variant_ids"] == [entry["variant_id"]]
        assert spec["claim_ids"] == tuple(entry["evidence_for"])


def test_role_tags_actually_reach_scoring(db, tmp_path):
    """**回归防呆**：HOOK/CLAIM 段的表达/构图要求标签必须非空。

    首版把 ``ROLE_MATCH_TAGS`` 的键写成小写（``"hook"``），而 ``build_body`` 写进
    ``shot_list[].role`` 的是 ``ROLE_HOOK`` 常量（值 ``"HOOK"``，**全大写**）
    ⇒ ``.get(role, {})`` 恒返回 ``{}`` ⇒ 表达/构图两维**永远判未知**。
    这是「未知项不伪造高分」的**对偶错**：一个本可判的维度被判成未知。
    改回小写键，这条即红。
    """
    from app.services import edit_plan

    _, variant = _seed(db)
    brief = _brief(db, variant)
    sections = {s["role"]: s for s in edit_plan.sections_from_brief(brief)}

    assert "HOOK" in sections and "CLAIM" in sections, "默认骨架应产出 HOOK/CLAIM 段"
    for role in ("HOOK", "CLAIM"):
        assert sections[role]["expression_tags"], f"{role} 段没有表达要求标签"
        assert sections[role]["composition_tags"], f"{role} 段没有构图要求标签"
    # 且标签**就是** ROLE_MATCH_TAGS 里那一份（不是随便塞的占位）
    assert set(sections["HOOK"]["expression_tags"]) == \
        set(edit_plan.ROLE_MATCH_TAGS["HOOK"]["expression"])


def test_role_tags_move_the_score_not_just_exist(db, tmp_path):
    """标签不只"存在"，还要**真的影响打分**：带命中标签的素材表达分高于不带的。"""
    from app.services import edit_plan, planning

    _, variant = _seed(db)
    brief = _brief(db, variant)
    hook = next(s for s in edit_plan.sections_from_brief(brief) if s["role"] == "HOOK")

    _, shot_hit = _ready_shot(db, tmp_path, variant=variant,
                              tags={"C": ["人货同框"]}, filename="hit.mp4")
    _, shot_miss = _ready_shot(db, tmp_path, variant=variant,
                               tags={"C": ["无关标签"]}, filename="miss.mp4")

    def expr(shot):
        asset = db.get(Asset, shot.asset_id)
        c = planning.score_candidate(
            db, shot=shot, asset=asset,
            expression_tags=hook["expression_tags"],
            composition_tags=hook["composition_tags"])
        return c.dimensions["expression_evidence"].score

    assert expr(shot_hit) == 1.0
    assert expr(shot_miss) == 0.0
    assert expr(shot_hit) > expr(shot_miss)


# ============================================================ B. 契约 §7 形状
def _plan_doc(client, brief, **over):
    r = _post(client, brief, **over)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_post_returns_contract_section7_shape(db, tmp_path, client):
    """契约 §7 的字段齐备，且 ``segments`` **严格引用 asset_shot 的 id 与原片区间**。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    # 四段各备一条可用镜头。四段**全带口播** ⇒ 四段都能选到（必拍段需口播，
    # 非必拍段也照样能用带口播的素材）。这里刻意给满，好在下一节核对四段时间线。
    for name in ("h.mp4", "c.mp4", "w.mp4", "a.mp4"):
        _ready_shot(db, tmp_path, variant=variant, speech=True, filename=name)

    data = _plan_doc(client, brief)
    doc = data["document"]

    for key in ("brief_version_id", "template_version_id", "fact_version_ids",
                "seed", "segments", "bgm", "subtitles", "render",
                "status", "missing_sections"):
        assert key in doc, f"契约 §7 缺字段 {key}"

    assert doc["brief_version_id"] == f"{brief.id}-v{brief.version}"
    assert doc["seed"] == 0
    assert doc["bgm"]["asset_id"] is None and doc["bgm"]["beat_ids"] == []
    assert doc["render"]["width"] == 1080 and doc["render"]["height"] == 1920

    assert data["segment_count"] == len(doc["segments"]) == 4
    for seg in doc["segments"]:
        for key in ("section_id", "shot_id", "asset_id", "source_in_ms",
                    "source_out_ms", "timeline_in_ms", "variant_ids",
                    "audio_mode", "claim_ids", "match_reasons", "required"):
            assert key in seg, f"§7 段缺字段 {key}"
        shot = db.get(AssetShot, seg["shot_id"])
        assert shot is not None, "段必须引用一条**存在**的 asset_shot"
        assert seg["asset_id"] == shot.asset_id
        assert seg["source_in_ms"] == shot.start_ms
        assert seg["source_out_ms"] == shot.end_ms
    # 界面专用字段**不得**泄进契约文档
    assert all("coverage" not in s and "duration_ms" not in s
               for s in doc["segments"])


def test_timeline_is_running_sum_of_real_segment_durations(db, tmp_path, client):
    """契约 §7「时间线按确定后的**真实片段时长**累加」—— 逐段核对。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    for name in ("h.mp4", "c.mp4", "w.mp4", "a.mp4"):
        _ready_shot(db, tmp_path, variant=variant, speech=True, filename=name)

    data = _plan_doc(client, brief)
    assert data["segment_count"] == 4
    cursor = 0
    for seg in data["document"]["segments"]:
        assert seg["timeline_in_ms"] == cursor
        cursor += seg["source_out_ms"] - seg["source_in_ms"]
    assert data["total_duration_ms"] == cursor


def test_segments_never_reuse_the_same_interval(db, tmp_path, client):
    """契约 §7：默认**不重复**同一时间区间。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    for name in ("h.mp4", "c.mp4", "w.mp4", "a.mp4"):
        _ready_shot(db, tmp_path, variant=variant, speech=True, filename=name)

    segments = _plan_doc(client, brief)["document"]["segments"]
    intervals = [(s["asset_id"], s["source_in_ms"], s["source_out_ms"])
                 for s in segments]
    assert len(intervals) == len(set(intervals)), "出现了重复使用的时间区间"


def test_audio_mode_branches():
    """``audio_mode`` 三条分支：必需口播 ⇒ 原声；否则随观测到的口播走。"""
    from app.services import edit_plan, planning

    def cand(has_speech):
        return planning.Candidate(
            shot_id="s", asset_id=1, start_ms=0, end_ms=1000, variant_ids=(),
            dimensions={}, total=None, known_weight=0.0, coverage=0.0,
            insufficient_evidence=True, has_speech=has_speech)

    # 必需口播：即便没观测到（硬过滤已挡下这种），本函数也不许静音
    assert edit_plan._audio_mode({"requires_speech": True}, cand(False)) == "original"
    # 非必需：观测到口播 ⇒ 保留原声
    assert edit_plan._audio_mode({"requires_speech": False}, cand(True)) == "original"
    # 非必需且没口播 ⇒ 静音
    assert edit_plan._audio_mode({"requires_speech": False}, cand(False)) == "mute"


def test_required_speech_segment_gets_original_audio(db, tmp_path, client):
    """端到端：必需口播的 HOOK 段 ``audio_mode == "original"``。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    segments = {s["section_id"]: s
                for s in _plan_doc(client, brief)["document"]["segments"]}
    assert segments["seg-1"]["audio_mode"] == "original"


def test_silent_optional_segment_is_muted(db, tmp_path, client):
    """非必拍段（WEAR）拿到**静音**镜头 ⇒ ``audio_mode == "mute"``（能省掉一次转写/原声）。

    造法：两条带口播的镜头先被 HOOK/CLAIM 的"必需口播"这条硬过滤用掉，
    剩下那条静音镜头只能落到 WEAR ⇒ 该段静音。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")
    _ready_shot(db, tmp_path, variant=variant, filename="silent.mp4")   # 无口播

    segments = {s["section_id"]: s
                for s in _plan_doc(client, brief)["document"]["segments"]}
    assert "seg-3" in segments, "WEAR 段应拿到那条静音镜头"
    assert segments["seg-3"]["audio_mode"] == "mute"


# ============================================================ C. 缺必需段
def test_missing_required_section_returns_gap_and_does_not_render(db, tmp_path, client):
    """契约 §11：**缺必需段返回可审阅缺口，不渲染**。

    不给任何镜头 ⇒ HOOK(seg-1)/CLAIM(seg-2) 两个必拍段都缺 ⇒ ``NEEDS_INPUT``。
    关键证据是**没有副作用**：``video_outs`` 一行都不加。
    """
    _, variant = _seed(db)
    brief = _brief(db, variant)

    data = _plan_doc(client, brief)
    assert data["status"] == "NEEDS_INPUT"
    missing_ids = {m["section_id"] for m in data["missing_sections"]}
    assert {"seg-1", "seg-2"} <= missing_ids
    # 缺口同时进了契约文档与落库的 quality_constraints
    assert {m["section_id"] for m in data["document"]["missing_sections"]} == missing_ids
    # **不渲染**：
    assert db.query(VideoOut).count() == 0
    plan = db.get(EditPlan, data["plan_id"])
    assert plan.status == "NEEDS_INPUT"
    assert plan.segments == []


def test_missing_optional_section_is_not_a_gap(db, tmp_path, client):
    """只缺**非必拍**段（WEAR/CTA）不算缺口 ⇒ ``NEEDS_REVIEW``，不是 ``NEEDS_INPUT``。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    # 只给两条带口播的镜头：HOOK/CLAIM 各取一条，WEAR/CTA 拿不到
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    data = _plan_doc(client, brief)
    assert data["status"] == "NEEDS_REVIEW"
    assert data["missing_sections"] == []
    assert data["segment_count"] == 2


def test_gap_lists_the_rejection_reasons(db, tmp_path, client):
    """缺口必须**带原因**（"它为什么没进候选"与"它根本没被看到"要分得开）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    # 一条 reference 镜头：既不合法、也没口播
    asset = _asset(db, tmp_path, rights="reference", filename="ref.mp4")
    _bind(db, asset, variant)
    _shot(db, asset, variants=[variant.id])

    data = _plan_doc(client, brief)
    assert data["status"] == "NEEDS_INPUT"
    seg1 = next(m for m in data["missing_sections"] if m["section_id"] == "seg-1")
    assert "REFERENCE_ASSET" in seg1["rejected_by"]
    assert seg1["reshoot_hint"]


# ============================================================ D. 幂等与版本
def test_same_input_same_seed_is_idempotent(db, tmp_path, client):
    """同一 ``brief_version`` + 同一输入指纹 + 同一 ``seed`` ⇒ 命中同一行。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    first = _plan_doc(client, brief)
    second = _plan_doc(client, brief)
    assert first["created"] is True
    assert second["created"] is False
    assert first["plan_id"] == second["plan_id"]
    assert first["input_hash"] == second["input_hash"]
    assert db.query(EditPlan).count() == 1


def test_changed_input_creates_new_version_and_supersedes_old(db, tmp_path, client):
    """输入（镜头池）变了 ⇒ 新版本，旧版转 ``SUPERSEDED``（主 PRD「版本改变使未渲染计划待复核」）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    first = _plan_doc(client, brief)
    assert first["status"] == "NEEDS_REVIEW"

    # 加一条镜头 ⇒ 输入指纹改变
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="extra.mp4")

    second = _plan_doc(client, brief)
    assert second["created"] is True
    assert second["plan_id"] != first["plan_id"]
    assert second["input_hash"] != first["input_hash"]
    assert second["version"] == 2

    db.expire_all()
    assert db.get(EditPlan, first["plan_id"]).status == "SUPERSEDED"
    assert db.get(EditPlan, second["plan_id"]).status == second["status"]
    assert db.query(EditPlan).count() == 2


def test_different_seed_is_a_different_experiment_row(db, tmp_path, client):
    """``seed`` 进幂等键：换 seed 是**另一次实验** ⇒ 新行（原文「记录 seed…可重现」）。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    a = _plan_doc(client, brief, seed=0)
    b = _plan_doc(client, brief, seed=7)
    assert a["plan_id"] != b["plan_id"]
    assert b["created"] is True and b["version"] == 2
    # 同 seed 再问一次 ⇒ 命中 b
    assert _plan_doc(client, brief, seed=7)["plan_id"] == b["plan_id"]


def test_brief_version_param_is_a_consistency_check(db, tmp_path, client):
    """``brief_version`` 是**一致性校验**，不是"选第几版"（每版任务书是独立一行）。

    这一节同时把口径本身钉住：本工程里 ``content_briefs`` **每一版一行、行 id 不同**
    （``generate_brief`` 出新版时 ``id=_new_id()``）。所以"某一版"用 ``brief_id`` 指定；
    ``brief_version`` 只用来防"拿着旧行的 id 以为是最新版"。
    """
    _, variant = _seed(db)
    brief1 = _brief(db, variant)
    # 补一条事实 ⇒ **同一 brief_key 的新版本（新的一行、新 id）**
    catalog.create_fact_version(db, variant=variant, facts={
        "material": {"value": "925银", "source": "OWNER_CONFIRMED"},
        "length": {"value": "45cm", "source": "OWNER_MEASURED"},
        "color": {"value": "银色", "source": "OWNER_CONFIRMED"},
        "clasp": {"value": "龙虾扣", "source": "OWNER_CONFIRMED"}},
        approve=True, approved_by="店主")
    db.commit()
    brief2 = _brief(db, variant)
    assert brief2.version == brief1.version + 1
    assert brief2.id != brief1.id, "每一版任务书是一行，新版本有新 id"

    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    ok = _plan_doc(client, brief2, brief_version=brief2.version)
    assert ok["brief_version"] == brief2.version
    assert ok["document"]["brief_version_id"] == f"{brief2.id}-v{brief2.version}"

    # 行 id 与版本号对不上 ⇒ 404（不是静默按行 id 排）
    r = _post(client, brief2, brief_version=brief1.version)
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "BRIEF_VERSION_NOT_FOUND"

    # 旧版（已 SUPERSEDED）仍可**按它自己的行 id** 排计划 —— 历史可复算
    old = _plan_doc(client, brief1)
    assert old["document"]["brief_version_id"] == f"{brief1.id}-v{brief1.version}"


# ============================================================ E. 只读端点
def test_read_endpoints_have_no_side_effects(db, tmp_path, client):
    """只读端点**不重排、不落库、不改 status**；候选明细是重算的只读快照。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="h.mp4")
    _ready_shot(db, tmp_path, variant=variant, speech=True, filename="c.mp4")

    data = _plan_doc(client, brief)
    plans_before = db.query(EditPlan).count()
    outs_before = db.query(VideoOut).count()

    listing = client.get("/api/v1/edit-plans", params={"brief_id": brief.id})
    assert listing.status_code == 200
    assert listing.json()["data"]["count"] == 1

    detail = client.get(f"/api/v1/edit-plans/{data['plan_id']}")
    assert detail.status_code == 200
    body = detail.json()["data"]
    assert body["side_effects"] is None
    # 候选明细：**每段一条**（含没选到镜头的段 —— 那正是"为什么没选到"的解释面）
    assert len(body["candidates"]) == len(brief.body["shot_list"])
    assert {e["section_id"] for e in body["candidates"]} == \
        {f"seg-{s['seq']}" for s in brief.body["shot_list"]}
    for entry in body["candidates"]:
        for key in ("section_id", "chosen", "candidates", "rejected", "missing"):
            assert key in entry

    assert db.query(EditPlan).count() == plans_before
    assert db.query(VideoOut).count() == outs_before


def test_get_unknown_plan_is_404(client):
    r = client.get("/api/v1/edit-plans/nope")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "PLAN_NOT_FOUND"


# ============================================================ F. 硬过滤与错误映射
def test_reference_asset_cannot_fill_a_segment(db, tmp_path, client):
    """T22「硬过滤优先于相似分」：参考素材**即使打成 ready**也不进生产候选。"""
    _, variant = _seed(db)
    brief = _brief(db, variant)
    asset = _asset(db, tmp_path, rights="reference", filename="ref.mp4")
    _bind(db, asset, variant)
    _shot(db, asset, variants=[variant.id], status="READY")

    data = _plan_doc(client, brief)
    assert data["segment_count"] == 0
    assert data["status"] == "NEEDS_INPUT"
    assert db.query(VideoOut).count() == 0


def test_post_unknown_brief_is_404(client):
    r = client.post("/api/v1/edit-plans", json={"brief_id": "does-not-exist"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "BRIEF_NOT_FOUND"


def test_brief_without_shot_list_is_400(db, client):
    """请求本身不对（该版任务书没有 ``shot_list``）⇒ 400，不是 500。"""
    row = ContentBrief(id="b-noshots", product_ids=[], variant_ids=[],
                       fact_version_ids=[], template_version_id=None,
                       objective="x", status="READY", version=1,
                       brief_key="k-noshots", body={"shot_list": []},
                       body_hash="h")
    db.add(row)
    db.commit()

    r = client.post("/api/v1/edit-plans", json={"brief_id": "b-noshots"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "BRIEF_HAS_NO_SHOT_LIST"
