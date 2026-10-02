"""P4 批次 2b 单测：落库语义与人工修订（T16"修订留版本"）。

本文件验的是**写库语义**，不重跑媒体链路 —— 拆解结果在这里是手工构造的，
这样"落库对不对"与"拆解对不对"不会互相掩盖。

三条来自契约的硬约束，逐条钉死：

1. 同 `(reference_id, input_hash)` **幂等**：重复构建不产生第二行，也不 UPDATE；
2. 证据**只增不覆盖**：人工修订过的行不会被下一次拆解冲掉；
3. 旧版本**不删**：修订产生新版本，旧版的 `segments` 原封不动。
"""
from __future__ import annotations

import pytest

from app.services.multimodal import contracts as C, store, timeline

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

P4_TABLES = ("reference_videos", "evidence_items", "breakdown_versions")


@pytest.fixture(autouse=True)
def clean_p4_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for t in P4_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    yield
    wipe()


def _artifact(tmp_path, name="a.bin") -> str:
    p = tmp_path / name
    p.write_bytes(b"artifact")
    return str(p)


def _breakdown(tmp_path, *, ref="ref-1", input_version=1, sha="abc",
               spoken="链身是 925 纯银", material="银色金属") -> timeline.Breakdown:
    art = _artifact(tmp_path)
    ev_spoken = C.Evidence(kind="SPOKEN", start_ms=600, end_ms=3000, artifact_id=art,
                           text=spoken, producer_version="faster-whisper:small/cpu",
                           evidence_id="ev-00000001-spoken-001")
    ev_vis = C.Evidence(kind="VISUAL", start_ms=0, end_ms=4000, artifact_id=art,
                        text=f"画面：{material}", producer_version="qwen3-vl-flash",
                        evidence_id="ev-00000001-visual-001")
    seg = C.Segment(segment_id="seg-01", start_ms=0, end_ms=4000,
                    spoken_text=spoken, visual_description=f"画面：{material}",
                    role="HOOK", claimed_benefits=C.claimed_benefits(spoken),
                    evidence_ids=(ev_spoken.evidence_id, ev_vis.evidence_id))
    return timeline.Breakdown(
        reference_id=ref, duration_ms=4000, status="DONE",
        transcript_status="OK", transcript_error=None,
        vision_status="OK", vision_error=None, segments=(seg,),
        unresolved=(), evidence=(ev_spoken, ev_vis),
        producer_versions={"input_version": input_version, "role_basis": "rule"},
        input_hash=C.compute_input_hash(media_sha256=sha, input_version=input_version,
                                        model_version="qwen3-vl-flash",
                                        prompt_version="p4-vision-v1"),
        model_version="qwen3-vl-flash", prompt_version="p4-vision-v1")


def _ref(db, tmp_path):
    return store.ensure_reference(db, platform="douyin", platform_video_id="SYN-1",
                                  title="合成夹具", author_id="SYN-authorA",
                                  media_path=_artifact(tmp_path, "media.mp4"),
                                  media_sha256="abc", is_synthetic=True)


def test_reference_is_idempotent_by_platform_video_id(db_session, tmp_path):
    r1 = _ref(db_session, tmp_path)
    r2 = _ref(db_session, tmp_path)
    assert r1.id == r2.id
    assert r1.rights_scope == "reference"


def test_save_evidence_is_insert_once_then_skip(db_session, tmp_path):
    ref = _ref(db_session, tmp_path)
    b = _breakdown(tmp_path, ref=ref.id)
    assert store.save_evidence(db_session, ref.id, b.evidence)["inserted"] == 2
    again = store.save_evidence(db_session, ref.id, b.evidence)
    assert (again["inserted"], again["skipped"]) == (0, 2)


def test_evidence_referencing_missing_artifact_is_refused(db_session, tmp_path):
    """契约 §3"必须引用存在媒体/文本产物" —— 校验的是**此刻存在**。"""
    ref = _ref(db_session, tmp_path)
    ghost = C.Evidence(kind="VISUAL", start_ms=0, end_ms=1,
                       artifact_id=str(tmp_path / "不存在.png"), text="x",
                       evidence_id="ev-ghost")
    with pytest.raises(store.StoreError):
        store.save_evidence(db_session, ref.id, (ghost,))


def test_same_input_hash_does_not_create_a_second_version(db_session, tmp_path):
    """同输入重复构建 ⇒ 幂等；**不 UPDATE、不新增行**（契约 §3）。"""
    ref = _ref(db_session, tmp_path)
    b = _breakdown(tmp_path, ref=ref.id)
    row1, created1 = store.save_breakdown(db_session, b)
    row2, created2 = store.save_breakdown(db_session, b)
    assert created1 is True and created2 is False
    assert row1.id == row2.id and row2.version == 1

    from app.models import BreakdownVersion
    from sqlalchemy import select
    n = len(db_session.execute(select(BreakdownVersion)).scalars().all())
    assert n == 1


def test_new_input_version_creates_a_new_version_and_keeps_the_old(db_session, tmp_path):
    """T16"修订留版本"：抬 `input_version` ⇒ 新版本，**旧版原封不动**。"""
    ref = _ref(db_session, tmp_path)
    b1 = _breakdown(tmp_path, ref=ref.id, input_version=1, spoken="链身是 925 纯银")
    row1, _ = store.save_breakdown(db_session, b1)

    # 人工修正一处口播识别（先把原证据落库）
    store.save_evidence(db_session, ref.id, b1.evidence)
    fixed = store.correct_transcript(
        db_session, "ev-00000001-spoken-001", "链身是 925 银饰",
        by="owner", note="人工修正：把'纯银'听成'银饰'的误识别")
    assert fixed["original"] == "链身是 925 纯银"

    b2 = _breakdown(tmp_path, ref=ref.id, input_version=2, spoken="链身是 925 银饰")
    row2, created = store.save_breakdown(db_session, b2, revision_reason="人工修正口播")
    assert created is True and row2.version == 2
    assert row2.revision_of == row1.id, "修订必须指向被修订的那一版"

    db_session.refresh(row1)
    assert row1.version == 1
    assert row1.segments[0]["spoken_text"] == "链身是 925 纯银", "旧版的当时所见必须留着"
    assert row2.segments[0]["spoken_text"] == "链身是 925 银饰"


def test_human_correction_is_not_overwritten_by_a_later_build(db_session, tmp_path):
    """证据**只增不覆盖**：再跑一次拆解，人工修正过的行必须还在。"""
    ref = _ref(db_session, tmp_path)
    b = _breakdown(tmp_path, ref=ref.id)
    store.save_evidence(db_session, ref.id, b.evidence)
    store.correct_transcript(db_session, "ev-00000001-spoken-001", "人工改过的文本",
                             by="owner")

    store.save_evidence(db_session, ref.id, b.evidence)   # 再拆一次（同 id）

    from app.models import EvidenceItem
    row = db_session.get(EvidenceItem, "ev-00000001-spoken-001")
    assert row.review_state == "HUMAN_CORRECTED"
    assert row.text == "人工改过的文本"
    assert row.corrected_from == "链身是 925 纯银", "原值必须留痕，不能被冲掉"
    assert row.corrected_by == "owner"


def test_correction_only_applies_to_spoken_evidence(db_session, tmp_path):
    ref = _ref(db_session, tmp_path)
    b = _breakdown(tmp_path, ref=ref.id)
    store.save_evidence(db_session, ref.id, b.evidence)
    with pytest.raises(store.StoreError):
        store.correct_transcript(db_session, "ev-00000001-visual-001", "改画面描述",
                                 by="owner")
