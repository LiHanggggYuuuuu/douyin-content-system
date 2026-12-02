"""Human approval belongs to the reviewed file, never just a mutable path."""
import json
import subprocess

import pytest
from fastapi import HTTPException

from app import config
from app.api.renders import QualityRun, ReviewSubmit, run_quality, submit_review
from app.database import engine
from app.models import Asset, ProductFactVersion, VideoOut
from app.services import publication, quality_gate
from p22_fixtures import _ensure_schema, clean_p22_tables, db_session  # noqa: F401
from p9_fixtures import bind_asset, seed_product


def _video(path, color):
    result = subprocess.run([
        config.FFMPEG_BIN, "-y", "-f", "lavfi", "-i",
        f"color=c={color}:size=180x320:rate=30:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=1",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(path),
    ], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-1000:]


@pytest.fixture
def reviewed_render(db_session, tmp_path):
    tables = ("publications", "metrics", "video_outs", "asset_products", "asset_shots", "assets")
    with engine.begin() as conn:
        for table in tables:
            conn.exec_driver_sql(f'DELETE FROM "{table}"')
    _, variant = seed_product(db_session)
    fact = db_session.query(ProductFactVersion).filter_by(variant_id=variant.id).one()
    path = tmp_path / "reviewed.mp4"
    _video(path, "red")
    asset = Asset(filename=path.name, file_path=str(path), status="ready",
                  rights_scope="self_shot", duration=1, has_audio=True)
    db_session.add(asset)
    db_session.commit()
    bind_asset(db_session, asset, variant)
    vo = VideoOut(file_path=str(path), asset_ids=[asset.id], status="待微调")
    db_session.add(vo)
    db_session.commit()
    payload = QualityRun(plan={
        "render": {"width": 180, "height": 320, "fps": 30},
        "segments": [{"section_id": "detail", "asset_id": asset.id, "required": True,
                      "source_in_ms": 0, "source_out_ms": 1000, "timeline_in_ms": 0}],
        "subtitles": [], "fact_version_ids": [fact.id],
    }, output_sections=["detail"])
    run_quality(vo.id, payload, db_session)
    assert not vo.quality_report["technical"]["failed"]
    assert not vo.quality_report["technical"]["not_evaluated"]
    assert not vo.quality_report["business"]["failed"]
    assert not vo.quality_report["business"]["not_evaluated"]
    review = ReviewSubmit(checks={k: True for k in quality_gate.REVIEW_ITEMS},
                          decision="APPROVED", reviewer="reviewer", reason="reviewed red file")
    submit_review(vo.id, review, db_session)
    yield db_session, vo, payload, review
    with engine.begin() as conn:
        for table in tables:
            conn.exec_driver_sql(f'DELETE FROM "{table}"')


def test_review_signature_records_the_actual_file_hash(reviewed_render):
    _, vo, _, _ = reviewed_render
    assert vo.review_report.get("file_hash") == quality_gate.file_hash_of(vo.file_path)


def test_changed_file_quality_rerun_requires_a_new_human_review(reviewed_render):
    db, vo, payload, review = reviewed_render
    old_hash = quality_gate.file_hash_of(vo.file_path)
    _video(vo.file_path, "blue")
    run_quality(vo.id, payload, db)
    assert vo.quality_report["technical"]["file_hash"] != old_hash
    assert vo.review_report is None
    with pytest.raises(publication.PublicationError) as exc:
        publication.create_publication(db, vo, platform="抖音", account_id="a",
                                       platform_video_id="changed-file")
    assert exc.value.code == publication.PUBLISH_UNAPPROVED
    submit_review(vo.id, review, db)
    result = publication.create_publication(db, vo, platform="抖音", account_id="a",
                                            platform_video_id="changed-file")
    assert result["publication"].file_hash != old_hash


def test_unchanged_file_quality_rerun_preserves_its_human_review(reviewed_render):
    db, vo, payload, _ = reviewed_render
    before = json.dumps(vo.review_report, sort_keys=True)
    run_quality(vo.id, payload, db)
    assert json.dumps(vo.review_report, sort_keys=True) == before
    assert publication.assert_publishable(vo)["publishable"] is True


def test_legacy_approval_without_hash_cannot_be_rebound_by_quality_rerun(reviewed_render):
    db, vo, payload, _ = reviewed_render
    legacy = dict(vo.review_report)
    legacy.pop("file_hash", None)
    vo.review_report = legacy
    db.commit()
    assert publication.publish_verdict(vo)["publishable"] is False
    run_quality(vo.id, payload, db)
    assert publication.publish_verdict(vo)["publishable"] is False


def test_publication_rejects_an_approval_for_another_hash(reviewed_render):
    db, vo, _, _ = reviewed_render
    vo.review_report = {**vo.review_report, "file_hash": "0" * 64}
    db.commit()
    with pytest.raises(publication.PublicationError) as exc:
        publication.create_publication(db, vo, platform="抖音", account_id="a",
                                       platform_video_id="wrong-review-hash")
    assert exc.value.code == publication.PUBLISH_UNAPPROVED


def test_review_refuses_to_sign_overwritten_file_under_stale_quality(reviewed_render):
    db, vo, _, review = reviewed_render
    previous = json.dumps(vo.review_report, sort_keys=True)
    _video(vo.file_path, "blue")
    with pytest.raises(HTTPException) as exc:
        submit_review(vo.id, review, db)
    assert exc.value.status_code == 409
    assert json.dumps(vo.review_report, sort_keys=True) == previous
