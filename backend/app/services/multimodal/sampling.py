"""从库里读回样本，并把一段拆解拆成「观察 / 推断 / 未决」三视图（P4 批次 4）。

两件事，都是**只读**的：

1. `load_samples` —— `breakdown_versions` + `evidence_items` → `TemplateSample`，
   供 `template-groups/{id}/extract` 聚合。
2. `segment_views` —— 把一段拆解切成**观察 / 推断 / 未决**三类，
   关卡原文要求"人能点开模板里的每个关键判断，看到对应视频与时间片，
   **且知道哪些是观察、哪些是推断、哪些是未决**"。分类不能交给前端各自发挥，
   否则同一段在两张页面上会被标成两类 —— 这类"同一语义各写各的"已在本项目栽过。

两个刻意的判定
--------------

**样本身份 = `reference_id`，不是 `breakdown_id`。**
一条参考视频重新拆一次（人工改一处口播 ⇒ 新版本）会多出一行 breakdown，
但那是**同一条视频**。若拿 breakdown 当样本身份，`unique_videos` 会把
"同一视频的两个版本"数成两条 ⇒ **分母虚高、门槛被悄悄放过**，
而界面上看起来一切正常。所以 `sample_id` 用 reference，`breakdown_id`
只作为"这一次拆解是哪一行"的引用（进 `sample_hash`，让重新拆解产生新模板版本）。

**找不到的样本必须报错，不能静默少算。**
少算一条样本，分母就错一个数，而**报告里看不出来**（它照样给出一组干净的支持率）。
所以 `load_samples` 遇到取不到的行直接抛 `SamplingError`。
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from ... import models
from . import contracts as C
from . import template as T

logger = logging.getLogger(__name__)


class SamplingError(RuntimeError):
    """读取样本时的错误（缺行 / 重复 / 形状不符）。"""


# ------------------------------------------------------------------ 重建

def _evidence_of(db, evidence_ids: list[str]) -> tuple[C.Evidence, ...]:
    """按 id 取证据行并重建契约对象。

    ⚠️ 缺一条就报错：`segments[].evidence_ids` 指向的证据如果读不出来，
    那一段就变成"有结论没依据"，而这正是 T16 要防的形态。
    """
    if not evidence_ids:
        return ()
    rows = db.execute(select(models.EvidenceItem).where(
        models.EvidenceItem.id.in_(list(evidence_ids)))).scalars().all()
    by_id = {r.id: r for r in rows}
    missing = [i for i in evidence_ids if i not in by_id]
    if missing:
        raise SamplingError(f"证据行缺失：{missing}（该段会变成'有结论没依据'）")
    out = []
    for eid in evidence_ids:            # 保持拆解里的顺序（稳定）
        r = by_id[eid]
        out.append(C.Evidence(
            kind=r.kind, start_ms=r.start_ms, end_ms=r.end_ms,
            artifact_id=r.artifact_id, text=r.text,
            producer_version=r.producer_version, evidence_id=r.id, note=r.note))
    return tuple(out)


def _segments_of(row: models.BreakdownVersion) -> tuple[C.Segment, ...]:
    out = []
    for s in (row.segments or []):
        out.append(C.Segment(
            segment_id=s.get("segment_id", ""), start_ms=int(s.get("start_ms") or 0),
            end_ms=int(s.get("end_ms") or 0), spoken_text=s.get("spoken_text") or "",
            onscreen_text=s.get("onscreen_text") or "",
            visual_description=s.get("visual_description") or "",
            role=s.get("role") or "UNKNOWN",
            claimed_benefits=tuple(s.get("claimed_benefits") or ()),
            evidence_ids=tuple(s.get("evidence_ids") or ()),
            uncertainties=tuple(s.get("uncertainties") or ())))
    return tuple(out)


def unresolved_of(row: models.BreakdownVersion) -> tuple[C.Issue, ...]:
    """把 `unresolved[]` 读回 `Issue`（kind 非法会被 `Issue` 自己拒掉）。"""
    out = []
    for u in (row.unresolved or []):
        try:
            out.append(C.Issue(kind=u.get("kind", ""), detail=u.get("detail") or "",
                               segment_id=u.get("segment_id")))
        except ValueError as exc:
            # 库里存了法外的 kind ⇒ 说明写入时没校验。这里报出来，不吞掉。
            raise SamplingError(f"unresolved 里的 kind 不合法：{u!r}（{exc}）") from exc
    return tuple(out)


def load_samples(db, breakdown_ids, *,
                 with_evidence: bool = True) -> list[T.TemplateSample]:
    """按 breakdown id 列表组装样本（顺序保持传入顺序）。

    同一条参考视频只允许出现一次 —— 重复传入直接报错：
    静默去重会让人以为"我给了 10 条"，实际只有 5 条，而分母照样算得漂漂亮亮。
    """
    ids = [str(b) for b in breakdown_ids]
    if not ids:
        raise SamplingError("sample_ids 不能为空（没有样本就没有分母）")
    if len(set(ids)) != len(ids):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        raise SamplingError(f"sample_ids 里有重复：{dup}")

    rows = db.execute(select(models.BreakdownVersion).where(
        models.BreakdownVersion.id.in_(ids))).scalars().all()
    by_id = {r.id: r for r in rows}
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise SamplingError(f"拆解版本不存在：{missing}")

    refs = {}
    samples: list[T.TemplateSample] = []
    seen_refs: dict[str, str] = {}
    for bid in ids:
        row = by_id[bid]
        if row.reference_id not in refs:
            ref = db.get(models.ReferenceVideo, row.reference_id)
            if ref is None:
                raise SamplingError(f"拆解 {bid} 指向的参考视频不存在：{row.reference_id}")
            refs[row.reference_id] = ref
        ref = refs[row.reference_id]
        if row.reference_id in seen_refs:
            raise SamplingError(
                f"同一条参考视频被当成两个样本：{row.reference_id}"
                f"（{seen_refs[row.reference_id]} 与 {bid}）—— 那会把 denominator 数虚高")
        seen_refs[row.reference_id] = bid

        segs = _segments_of(row)
        evs: tuple[C.Evidence, ...] = ()
        if with_evidence:
            all_ids: list[str] = []
            for s in segs:
                all_ids.extend(s.evidence_ids)
            evs = _evidence_of(db, list(dict.fromkeys(all_ids)))
        samples.append(T.TemplateSample(
            sample_id=row.reference_id, author_id=ref.author_id, breakdown_id=row.id,
            segments=segs, evidence=evs, is_synthetic=bool(ref.is_synthetic)))
    return samples


# ------------------------------------------------------------------ 三视图

#: 观察类字段：**工具/模型直接看到或听到的**，可逐条回到证据。
OBSERVATION_FIELDS: tuple[str, ...] = (
    "spoken_text", "onscreen_text", "visual_description")

#: 推断类字段：由**规则**从观察推出来的（角色、卖点归属）。
INFERENCE_FIELDS: tuple[str, ...] = ("role", "claimed_benefits")


def _field_sources(seg: C.Segment, ev_by_id: dict[str, C.Evidence]) -> dict:
    """每个观察字段的**证据来源种类**（前端据此知道"这句话是听来的还是看来的"）。"""
    kinds = {ev_by_id[i].kind for i in seg.evidence_ids if i in ev_by_id}
    return {
        "spoken_text": "SPOKEN" in kinds,
        "onscreen_text": "ONSCREEN_TEXT" in kinds,
        "visual_description": "VISUAL" in kinds,
    }


def segment_view(seg: C.Segment, ev_by_id: dict[str, C.Evidence], *,
                 issues: tuple[C.Issue, ...] = (),
                 role_basis: str | None = None) -> dict:
    """一个结构段的三视图。

    - ``observation``：看到/听到的（带 ``sources`` 说明每项来自哪类证据）
    - ``inference``：规则推出来的（``role`` 必须同时给出 ``role_basis``，
      否则界面会把"规则给的角色"读成"模型看清了"）
    - ``unresolved``：这一段看不了 / 没看清的地方（连同 ``uncertainties``）
    """
    seg_issues = [i for i in issues if i.segment_id == seg.segment_id]
    is_hypo = C.is_hypothesis(seg)
    return {
        "segment_id": seg.segment_id, "start_ms": seg.start_ms, "end_ms": seg.end_ms,
        "duration_ms": seg.duration_ms,
        "observation": {
            "spoken_text": seg.spoken_text,
            "onscreen_text": seg.onscreen_text,
            "visual_description": seg.visual_description,
            "sources": _field_sources(seg, ev_by_id),
        },
        "inference": {
            "role": seg.role,
            # 角色是**规则**给的（`producer_versions.role_basis="rule"`），不是观测结论
            "role_basis": role_basis,
            "claimed_benefits": list(seg.claimed_benefits),
            "claims_scope": "reference_only",
        },
        "unresolved": {
            "uncertainties": list(seg.uncertainties),
            "issues": [i.to_dict() for i in seg_issues],
        },
        # 空证据的条目：只能作 hypothesis，**不计共性**（契约 §6）
        "is_hypothesis": is_hypo,
        "evidence_ids": list(seg.evidence_ids),
    }


def breakdown_view(db, row: models.BreakdownVersion) -> dict:
    """一段拆解的完整视图（`GET /breakdowns/{id}` 的回报体）。

    ⚠️ 这个函数是**唯一的**构造器：详情端点与"重新拆解"端点的回报体都走它。
    本项目的教训（`discovery._detail_view`）：同一个语义的两处各写各的开关，
    必有一处漏字段，而症状是"提交之后历史不见了"。
    """
    segs = _segments_of(row)
    all_ids: list[str] = []
    for s in segs:
        all_ids.extend(s.evidence_ids)
    evs = _evidence_of(db, list(dict.fromkeys(all_ids)))
    issues = unresolved_of(row)
    ref = db.get(models.ReferenceVideo, row.reference_id)
    ev_by_id = {e.evidence_id: e for e in evs}
    role_basis = (row.producer_versions or {}).get("role_basis")

    global_issues = [i for i in issues if not i.segment_id]
    segment_issues = [i for i in issues if i.segment_id]
    return {
        "breakdown": {
            "id": row.id, "reference_id": row.reference_id, "version": row.version,
            "input_version": row.input_version, "input_hash": row.input_hash,
            "status": row.status, "duration_ms": row.duration_ms,
            "transcript_status": row.transcript_status,
            "transcript_error": row.transcript_error,
            "vision_status": row.vision_status, "vision_error": row.vision_error,
            # 转写成功 ≠ 有人声（契约 §6）
            "transcript_succeeded": C.transcript_succeeded(row.transcript_status),
            "vision_usable": C.vision_usable(row.vision_status),
            "model_version": row.model_version, "prompt_version": row.prompt_version,
            "producer_versions": row.producer_versions or {},
            "revision_of": row.revision_of, "revision_reason": row.revision_reason,
            "created_at": row.created_at.isoformat(sep=" ", timespec="seconds")
            if row.created_at else None,
        },
        "reference": ref.to_dict() if ref is not None else None,
        "segments": [segment_view(s, ev_by_id, issues=tuple(segment_issues),
                                  role_basis=role_basis) for s in segs],
        # 全局未决项（不挂在某一段上的，如"卖点是参考视频的主张""转场类型未确认"）
        "unresolved": [i.to_dict() for i in global_issues],
        "evidence": [
            {"id": e.evidence_id, "kind": e.kind, "start_ms": e.start_ms,
             "end_ms": e.end_ms, "text": e.text, "producer_version": e.producer_version,
             "note": e.note,
             # 证据能不能播放/查看：画面证据指向取样帧，口播/文字指向媒体
             "artifact_kind": "IMAGE" if str(e.artifact_id).lower().endswith(
                 (".png", ".jpg", ".jpeg", ".webp")) else "MEDIA",
             "artifact_url": _artifact_url(row.reference_id, e)}
            for e in evs
        ],
        # 三类分离的**计数**，让界面能一眼看出"这段拆解里有几条是推断、几条未决"
        "counts": {
            "segments": len(segs),
            "hypotheses": sum(1 for s in segs if C.is_hypothesis(s)),
            "evidence": len(evs),
            "unresolved": len(issues),
            "by_kind": _count_by_kind(evs),
        },
    }


def _count_by_kind(evs: tuple[C.Evidence, ...]) -> dict[str, int]:
    out: dict[str, int] = {}
    for e in evs:
        out[e.kind] = out.get(e.kind, 0) + 1
    return dict(sorted(out.items()))


def _artifact_url(reference_id: str, e: C.Evidence) -> str:
    """证据产物的可访问 URL。

    ⚠️ 路径**不出现在 URL 里** —— 只暴露 reference id 与证据 id，
    真实文件路径由服务端按这两者查库解析（契约 §11"无任意本机路径"）。
    直接回一个本机绝对路径，等于把磁盘结构交给浏览器。
    """
    base = f"/api/v1/references/{reference_id}/media"
    if str(e.artifact_id).lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
        return f"{base}/frames/{e.evidence_id}"
    return base
