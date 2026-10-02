"""P4 落库：`reference_videos` / `evidence_items` / `breakdown_versions`。

三条不可协商的写库规则（都有对应的离线/实测断言）：

1. **拆解版本只增不改**（契约 §6）：`save_breakdown` 命中
   `(reference_id, input_hash)` 就**返回已有行**，不 UPDATE、不插入第二行。
   要产生新版本，必须改输入 —— 最典型的是人工修正口播后抬 `input_version`。
2. **证据只增不覆盖**：`save_evidence` 对已存在的 `evidence_id` 直接跳过。
   人工修订过的行（`review_state=HUMAN_CORRECTED`）因此**不会被下一次拆解冲掉** ——
   否则"当时看到的是什么"会被静默改写，追溯链就断了。
3. **产物必须真实存在**：`evidence_items.artifact_id` 指向的路径写库前校验，
   不存在就抛错（契约 §3"必须引用存在媒体/文本产物"）。
   ⚠️ 校验的是"**此刻存在**"，不是"引用格式看起来对"。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ... import models
from .. import clock
from .contracts import Evidence
from .timeline import Breakdown


class StoreError(RuntimeError):
    """落库前的校验失败。"""


def _new_id() -> str:
    """与 `app/services/discovery/store.py` 同一惯例：uuid4 字符串主键。"""
    return str(uuid.uuid4())


def _parse_dt(v) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def ensure_reference(db: Session, *, platform: str, platform_video_id: str,
                     title: str | None = None, author_id: str | None = None,
                     published_at=None, media_path: str | None = None,
                     media_sha256: str | None = None, probe: dict | None = None,
                     duration_ms: int | None = None, is_synthetic: bool = False,
                     note: str | None = None) -> models.ReferenceVideo:
    """按 `unique(platform, platform_video_id)` 幂等地取/建参考视频行。"""
    row = db.execute(select(models.ReferenceVideo).where(
        models.ReferenceVideo.platform == platform,
        models.ReferenceVideo.platform_video_id == platform_video_id
    )).scalar_one_or_none()
    if row is not None:
        return row
    row = models.ReferenceVideo(
        id=_new_id(), platform=platform, platform_video_id=platform_video_id,
        title=title, author_id=author_id, published_at=_parse_dt(published_at),
        media_path=str(media_path) if media_path else None, media_sha256=media_sha256,
        probe=probe, duration_ms=duration_ms, rights_scope="reference",
        is_synthetic=is_synthetic, note=note)
    db.add(row)
    db.flush()
    return row


# ==================================================================== 模板族 / 版本

def ensure_template_family(db: Session, *, name: str, category: str, mechanism: str,
                           presentation: str, note: str | None = None
                           ) -> tuple[models.TemplateFamily, bool]:
    """按**内容键** `(category, mechanism, presentation)` 幂等地取/建模板族。

    ⚠️ 幂等键是这三元组，**不是 name**：手册 §8 P4.2 "模板名不是唯一键"。
    同一个内容结构改个名字，不应该长出第二个族。
    """
    row = db.execute(select(models.TemplateFamily).where(
        models.TemplateFamily.category == category,
        models.TemplateFamily.mechanism == mechanism,
        models.TemplateFamily.presentation == presentation
    )).scalar_one_or_none()
    if row is not None:
        return row, False
    row = models.TemplateFamily(id=_new_id(), name=name, category=category,
                                mechanism=mechanism, presentation=presentation, note=note)
    db.add(row)
    db.flush()
    return row, True


def rename_template_family(db: Session, family_id: str, new_name: str
                           ) -> models.TemplateFamily:
    """给模板族改名（**不产生新族、不影响已有版本**）。"""
    row = db.get(models.TemplateFamily, family_id)
    if row is None:
        raise StoreError(f"模板族不存在：{family_id}")
    row.name = new_name
    row.updated_at = clock.SystemClock().now()
    db.flush()
    return row


def save_template_version(db: Session, draft, *, family_id: str
                          ) -> tuple[models.TemplateVersion, bool]:
    """写一份模板版本。**同 `(family_id, sample_hash)` 幂等、版本只增不改。**

    返回 ``(row, created)``。``created=False`` = 同一份样本集再算一次，
    这是正常现象（不是错误），也**不该**产生 v2。
    """
    row = db.execute(select(models.TemplateVersion).where(
        models.TemplateVersion.family_id == family_id,
        models.TemplateVersion.sample_hash == draft.sample_hash
    )).scalar_one_or_none()
    if row is not None:
        return row, False

    prev = db.execute(select(models.TemplateVersion).where(
        models.TemplateVersion.family_id == family_id
    ).order_by(models.TemplateVersion.version.desc())).scalars().first()
    version = (prev.version + 1) if prev else 1

    row = models.TemplateVersion(
        id=_new_id(), family_id=family_id, version=version,
        group_key=dict(draft.group_key), sample_ids=list(draft.sample_ids),
        breakdown_ids=list(draft.breakdown_ids), sample_hash=draft.sample_hash,
        rule_version=draft.rule_version,
        evidence_summary={**draft.gate.evidence_summary, "diversity": draft.diversity},
        feature_support=[s.to_dict() for s in draft.feature_support],
        limitations=list(draft.limitations), body=dict(draft.body),
        # ⚠️ 取 `gate.status`，**不取 `draft.status`**。
        # 模型里的 `TemplateDraft.status` 只是个转发属性（= gate.status），
        # 但属性可以被覆写 —— 直接读门槛对象，才能让"调用方不得自选 status"
        # 这句话在实现层也成立（否则传个 duck-typed 对象就能自报 CANDIDATE）。
        status=draft.gate.status)
    db.add(row)
    db.flush()
    return row, True


def save_evidence(db: Session, reference_id: str,
                  evidence: tuple[Evidence, ...]) -> dict:
    """只增不覆盖。返回 ``{"inserted": n, "skipped": n, "missing_artifacts": [...]}``。"""
    existing = set(db.execute(
        select(models.EvidenceItem.id).where(
            models.EvidenceItem.reference_id == reference_id)
    ).scalars().all())
    inserted = skipped = 0
    missing: list[str] = []
    for ev in evidence:
        if ev.evidence_id in existing:
            skipped += 1
            continue
        art = Path(ev.artifact_id)
        if not art.exists():
            # 契约 §3：必须引用**存在**产物。宁可在这里失败，也不要落一条指向虚空的证据。
            raise StoreError(f"证据 {ev.evidence_id} 引用的产物不存在：{ev.artifact_id}")
        db.add(models.EvidenceItem(
            id=ev.evidence_id, reference_id=reference_id, kind=ev.kind,
            start_ms=int(ev.start_ms), end_ms=int(ev.end_ms),
            artifact_id=str(ev.artifact_id), text=ev.text,
            producer_version=ev.producer_version, review_state="AUTO", note=ev.note))
        inserted += 1
    db.flush()
    return {"inserted": inserted, "skipped": skipped, "missing_artifacts": missing}


def save_breakdown(db: Session, result: Breakdown,
                   *, revision_of: str | None = None,
                   revision_reason: str | None = None) -> tuple[models.BreakdownVersion, bool]:
    """写一份拆解。**同 `(reference_id, input_hash)` 幂等**；已存在则原样返回。

    返回 ``(row, created)``；``created=False`` 表示这次没有产生新版本
    （同输入重复构建 —— 这是正常现象，不是错误）。
    """
    row = db.execute(select(models.BreakdownVersion).where(
        models.BreakdownVersion.reference_id == result.reference_id,
        models.BreakdownVersion.input_hash == result.input_hash
    )).scalar_one_or_none()
    if row is not None:
        return row, False

    prev = db.execute(select(models.BreakdownVersion).where(
        models.BreakdownVersion.reference_id == result.reference_id
    ).order_by(models.BreakdownVersion.version.desc())).scalars().first()
    version = (prev.version + 1) if prev else 1

    row = models.BreakdownVersion(
        id=_new_id(), reference_id=result.reference_id, version=version,
        input_version=int(result.producer_versions.get("input_version", 1)),
        input_hash=result.input_hash, model_version=result.model_version,
        prompt_version=result.prompt_version, status=result.status,
        duration_ms=result.duration_ms, transcript_status=result.transcript_status,
        transcript_error=result.transcript_error, vision_status=result.vision_status,
        vision_error=result.vision_error,
        segments=[s.to_dict() for s in result.segments],
        unresolved=[u.to_dict() for u in result.unresolved],
        evidence_ids=list(result.evidence_ids),
        producer_versions=result.producer_versions,
        revision_of=revision_of or (prev.id if revision_of is None and version > 1 else None),
        revision_reason=revision_reason)
    db.add(row)
    db.flush()
    return row, True


def correct_transcript(db: Session, evidence_id: str, new_text: str, *,
                       by: str, note: str | None = None) -> dict:
    """人工修正一处口播识别（T16）。

    **旧值不删**：写进 `corrected_from`，并把 `review_state` 改成
    `HUMAN_CORRECTED`。修正过程本身就是证据 —— 只留一个"最终版"等于把
    "模型当时听成了什么"抹掉，事后无法复核是谁改的、改掉了什么。
    """
    row = db.get(models.EvidenceItem, evidence_id)
    if row is None:
        raise StoreError(f"证据不存在：{evidence_id}")
    if row.kind != "SPOKEN":
        raise StoreError(f"只支持修正口播证据，实为 {row.kind}")
    original = row.text if row.review_state != "HUMAN_CORRECTED" else row.corrected_from
    row.corrected_from = original
    row.text = new_text
    row.review_state = "HUMAN_CORRECTED"
    row.corrected_by = by
    row.corrected_at = clock.SystemClock().now()
    if note:
        row.note = note
    db.flush()
    return {"evidence_id": evidence_id, "original": original,
            "corrected": new_text, "by": by}
