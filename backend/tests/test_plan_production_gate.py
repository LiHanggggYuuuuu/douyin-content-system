"""A stored plan never replaces the current production checks on its inputs."""
import pytest

from app import config
from app.models import Asset, AssetProduct, ContentBrief, TemplateFamily, TemplateVersion, VideoOut
from app.services import plan_freshness, planning, render_plan
from p22_fixtures import _ensure_schema, db_session  # noqa: F401
from test_render_plan import _make_plan, clean_tables, db  # noqa: F401


def _ready_plan(db, tmp_path, *, frozen):
    plan, assets, shots, _ = _make_plan(db, tmp_path)
    variant_id = db.query(AssetProduct).filter_by(asset_id=assets[0].id).one().variant_id
    for shot in shots:
        shot.variant_ids = [variant_id]
    plan.segments = [{**seg, "variant_ids": [variant_id]} for seg in plan.segments]
    brief = db.get(ContentBrief, plan.brief_id)
    if brief is None:
        brief = ContentBrief(id=plan.brief_id, product_ids=[], variant_ids=[variant_id],
                             fact_version_ids=[], objective="detail", status="APPROVED", version=1,
                             brief_key=plan.brief_id, body_hash="approved-test-body",
                             body={"shot_list": [{"seq": i + 1, "variant_id": variant_id}
                                                 for i, _ in enumerate(plan.segments)]})
        db.add(brief)
    plan.source_refs = {**plan.source_refs, "template_version_id": brief.template_version_id}
    db.commit()
    if frozen:
        plan.source_refs = {**plan.source_refs, "frozen": plan_freshness.freeze_inputs(
            db, segments=plan.segments, template_version_id=None, fact_version_ids=[],
            brief_key=None, brief_version=plan.brief_version,
            input_hash=planning.compute_input_version(planning.load_candidate_shots(db),
                        brief_version=f"{plan.brief_id}-v{plan.brief_version}"))}
        db.commit()
        assert plan_freshness.check_plan_freshness(db, plan)["stale"] is False
    return plan, assets, shots


@pytest.mark.parametrize("mode", ["ffmpeg", "draft"])
@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("mutation", ["reference", "unknown_rights", "unconfirmed_identity", "excluded"])
def test_render_rechecks_current_production_inputs(db, tmp_path, monkeypatch, mode, frozen, mutation):
    plan, assets, shots = _ready_plan(db, tmp_path, frozen=frozen)
    if mutation == "reference":
        assets[0].rights_scope = "reference"
    elif mutation == "unknown_rights":
        assets[0].rights_scope = None
    elif mutation == "unconfirmed_identity":
        db.query(AssetProduct).filter(AssetProduct.asset_id == assets[0].id).delete()
    else:
        shots[0].status = "EXCLUDED"
    db.commit()
    draft_root = tmp_path / "drafts"
    out_dir = tmp_path / "outs"
    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(draft_root))
    before = db.query(VideoOut).count()
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, mode=mode, out_dir=out_dir,
                           add_subtitle=False, beat_sync=False)
    assert exc.value.code in {"PLAN_PRODUCTION_BLOCKED", "STALE_INPUT"}
    assert db.query(VideoOut).count() == before
    assert not draft_root.exists()
    assert not out_dir.exists()


def test_dry_run_reports_current_gate_failures_without_writing(db, tmp_path):
    plan, assets, _ = _ready_plan(db, tmp_path, frozen=False)
    assets[0].rights_scope = "reference"
    db.commit()
    out_dir = tmp_path / "outs"
    before = db.query(VideoOut).count()
    result = render_plan.render(db, plan, dry_run=True, out_dir=out_dir,
                                add_subtitle=False, beat_sync=False)
    assert result["production_gate"]["ok"] is False
    assert "REFERENCE_ASSET" in {
        failure["code"] for row in result["production_gate"]["segments"]
        for failure in row["failures"]}
    assert db.query(VideoOut).count() == before
    assert not out_dir.exists()


def test_render_refuses_a_current_variant_mismatch(db, tmp_path):
    plan, _, shots = _ready_plan(db, tmp_path, frozen=False)
    shots[0].variant_ids = ["another-variant"]
    db.commit()
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, add_subtitle=False, beat_sync=False,
                           out_dir=tmp_path / "outs")
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"
    assert "规格" in exc.value.message


@pytest.mark.parametrize("mutation", ["another_assets_shot", "trimmed_shot"])
def test_render_refuses_stale_shot_ownership_or_interval(db, tmp_path, mutation):
    plan, _, shots = _ready_plan(db, tmp_path, frozen=False)
    if mutation == "another_assets_shot":
        plan.segments = [{**plan.segments[0], "shot_id": shots[1].id}, plan.segments[1]]
    else:
        shots[0].start_ms = 400
    db.commit()
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, add_subtitle=False, beat_sync=False,
                           out_dir=tmp_path / "outs")
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"


def test_render_uses_brief_variant_requirement_instead_of_mutated_plan_labels(db, tmp_path):
    plan, _, shots = _ready_plan(db, tmp_path, frozen=False)
    variant_id = plan.segments[0]["variant_ids"][0]
    brief = db.get(ContentBrief, plan.brief_id)
    shots[0].variant_ids = ["another-variant"]
    plan.segments = [{**plan.segments[0], "variant_ids": ["another-variant"]}, plan.segments[1]]
    db.commit()
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, add_subtitle=False, beat_sync=False,
                           out_dir=tmp_path / "outs")
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"
    assert "规格" in exc.value.message


@pytest.mark.parametrize("mode", ["ffmpeg", "draft"])
@pytest.mark.parametrize("status", ["READY", "PREP", "SUPERSEDED", "MISSING"])
def test_render_requires_a_current_approved_brief(db, tmp_path, monkeypatch, mode, status):
    plan, _, _ = _ready_plan(db, tmp_path, frozen=False)
    brief = db.get(ContentBrief, plan.brief_id)
    if status == "MISSING":
        db.delete(brief)
    else:
        brief.status = status
    db.commit()
    draft_root = tmp_path / "drafts"
    out_dir = tmp_path / "outs"
    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(draft_root))
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, mode=mode, out_dir=out_dir,
                           add_subtitle=False, beat_sync=False)
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"
    assert "任务书" in exc.value.message
    assert not draft_root.exists() and not out_dir.exists()


def _template(db, status):
    import uuid

    family = TemplateFamily(id=uuid.uuid4().hex, name="gate fixture", category=uuid.uuid4().hex,
                            mechanism="detail", presentation="demo")
    db.add(family)
    db.flush()
    row = TemplateVersion(id=uuid.uuid4().hex, family_id=family.id,
                          version=1, sample_hash=uuid.uuid4().hex, status=status)
    db.add(row)
    db.flush()
    return row


@pytest.mark.parametrize("mode", ["ffmpeg", "draft"])
@pytest.mark.parametrize("mutation", ["RETIRED", "OBSERVATION", "MISSING", "OTHER_VERSION"])
def test_render_requires_the_briefs_exact_eligible_template(db, tmp_path, monkeypatch, mode, mutation):
    plan, _, _ = _ready_plan(db, tmp_path, frozen=False)
    brief = db.get(ContentBrief, plan.brief_id)
    template = _template(db, "ACTIVE")
    brief.template_version_id = template.id
    plan.source_refs = {**plan.source_refs, "template_version_id": template.id}
    if mutation == "MISSING":
        db.delete(template)
    elif mutation == "OTHER_VERSION":
        other = _template(db, "ACTIVE")
        plan.source_refs = {**plan.source_refs, "template_version_id": other.id}
    else:
        template.status = mutation
    db.commit()
    draft_root = tmp_path / "drafts"
    out_dir = tmp_path / "outs"
    monkeypatch.setattr(config, "JIANYING_DRAFT_ROOT", str(draft_root))
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, mode=mode, out_dir=out_dir,
                           add_subtitle=False, beat_sync=False)
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"
    assert "模板" in exc.value.message
    assert not draft_root.exists() and not out_dir.exists()


def test_dry_run_reports_an_unapproved_brief_without_writing(db, tmp_path):
    plan, _, _ = _ready_plan(db, tmp_path, frozen=False)
    db.get(ContentBrief, plan.brief_id).status = "READY"
    db.commit()
    out_dir = tmp_path / "outs"
    result = render_plan.render(db, plan, dry_run=True, out_dir=out_dir,
                                add_subtitle=False, beat_sync=False)
    assert result["production_gate"]["ok"] is False
    assert "BRIEF_NOT_APPROVED" in {f["code"] for f in result["production_gate"]["failures"]}
    assert not out_dir.exists()


@pytest.mark.parametrize("rights", ["reference", None, "missing"])
def test_render_refuses_unconfirmed_or_missing_bgm(db, tmp_path, rights):
    plan, assets, _ = _ready_plan(db, tmp_path, frozen=False)
    bgm = Asset(filename="bgm.mp4", file_path=assets[0].file_path, duration=3,
                has_audio=True, status="ready", rights_scope=rights)
    db.add(bgm)
    db.commit()
    bgm_id = bgm.id
    if rights == "missing":
        db.delete(bgm)
        db.commit()
    plan.quality_constraints = {**plan.quality_constraints, "bgm": {"asset_id": bgm_id}}
    db.commit()
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, add_subtitle=False, beat_sync=False, out_dir=tmp_path / "outs")
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"
    assert "BGM" in exc.value.message


@pytest.mark.parametrize("rights", ["self_shot", "licensed"])
def test_authorized_bgm_needs_rights_but_not_product_identity(db, tmp_path, rights):
    plan, assets, _ = _ready_plan(db, tmp_path, frozen=False)
    bgm = Asset(filename="bgm.mp4", file_path=assets[0].file_path, duration=3,
                has_audio=True, status="ready", rights_scope=rights)
    db.add(bgm)
    db.commit()
    assert not db.query(AssetProduct).filter_by(asset_id=bgm.id).all()
    plan.quality_constraints = {**plan.quality_constraints, "bgm": {"asset_id": bgm.id}}
    db.commit()
    result = render_plan.render(db, plan, dry_run=True, add_subtitle=False, beat_sync=False)
    assert result["production_gate"]["ok"] is True


def test_render_requires_the_exact_approved_brief_version(db, tmp_path):
    plan, _, _ = _ready_plan(db, tmp_path, frozen=False)
    plan.brief_version += 1
    db.commit()
    with pytest.raises(render_plan.RenderError) as exc:
        render_plan.render(db, plan, add_subtitle=False, beat_sync=False)
    assert exc.value.code == "PLAN_PRODUCTION_BLOCKED"
    assert "任务书" in exc.value.message
