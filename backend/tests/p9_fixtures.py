# -*- coding: utf-8 -*-
"""P9.1 追溯用例共用的**全链**造数助手。

为什么单独一个模块：T36 判的是「**每一步**均有同一内容商品及版本追踪」，
只造一段没有意义 —— 必须真有一条从头到尾的链。

两条造数纪律：

1. **优先调用真实服务**（``product_catalog`` / ``content_brief.generate_brief`` /
   ``edit_plan.create_plan``），不手搓 ``body`` 结构。
   手搓的产物会和真实产物悄悄漂移，而漂移之后的"绿"正是铁律 68 说的那种假绿。
2. **只在"服务没有入口"的地方手写行**（发布 / 快照 / 分析 / 反馈包）——
   这几个对象在 P7/P8 里由各自的服务产出，本批只需要它们**存在且形状对**，
   字段名逐条照模型写（不照记忆写）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from app.models import (AnalysisRun, Asset, AssetShot, ContentBrief, ContentProduct,
                        EditPlan, MetricSnapshot, ProductFactVersion, ProductVariant,
                        Publication, SelectionFeedback, SourceProductLink, VideoOut)
from app.services import content_brief as cb
from app.services import edit_plan, product_catalog as catalog

#: 事实字段形如 ``{"value": …, "source": …}``（与 ``content_brief._fact_value`` 同口径）。
FULL_FACTS: dict[str, dict[str, str]] = {
    "material": {"value": "925银", "source": "OWNER_CONFIRMED"},
    "length": {"value": "45cm", "source": "OWNER_MEASURED"},
    "color": {"value": "银色", "source": "OWNER_CONFIRMED"},
}

PUB_AT = datetime(2026, 10, 1, 12, 0, 0)
CUTOFF_24H = datetime(2026, 10, 2, 12, 0, 0)


# ------------------------------------------------------------------ 上游
def seed_product(db, *, name: str = "示例项链", facts: dict | None = None,
                 arrived: bool = True) -> tuple[ContentProduct, ProductVariant]:
    product, _ = catalog.create_product(db, name=name)
    variant = catalog.create_variant(db, product=product, variant_key="45cm")
    catalog.create_fact_version(db, variant=variant, facts=facts or dict(FULL_FACTS),
                                approve=True, approved_by="店主")
    if arrived:
        catalog.confirm_arrival(db, variant, arrival_state="ARRIVED", confirmed_by="店主")
    db.commit()
    return product, variant


def add_fact_version(db, variant, *, facts: dict, approve: bool = True) -> ProductFactVersion:
    row = catalog.create_fact_version(db, variant=variant, facts=facts,
                                      approve=approve, approved_by="店主" if approve else None)
    db.commit()
    return row


def link_source(db, product, srid: str | None = None) -> str:
    """把商品映射到一条选品源记录（发布归属就靠它）。"""
    srid = srid or f"SRC-{uuid.uuid4().hex[:8]}"
    db.add(SourceProductLink(
        id=str(uuid.uuid4()), source_system="selection", source_record_id=srid,
        content_product_id=product.id, batch_id="b-1", present=True,
        first_seen_at=datetime.now(), last_seen_at=datetime.now()))
    db.commit()
    return srid


def make_brief(db, variant, **kw) -> ContentBrief:
    out = cb.generate_brief(db, variants=[variant.id], **kw)
    db.commit()
    return out["brief"]


# ------------------------------------------------------------------ 素材与镜头
def make_asset(db, tmp_path, *, filename: str = "shot.mp4",
               payload: bytes = b"\x00" * 16) -> Asset:
    f = Path(tmp_path) / filename
    f.write_bytes(payload)
    asset = Asset(filename=filename, file_path=str(f), status="ready",
                  rights_scope="self_shot", tags={})
    db.add(asset)
    db.commit()
    return asset


def bind_asset(db, asset, variant) -> None:
    from app.services import asset_index

    asset_index.confirm_binding(db, asset=asset, variant_id=variant.id,
                                confirmed_by="店主")
    db.commit()


def make_shot(db, asset, *, variants: Sequence[str] = (), start: int = 0,
              end: int = 8000, source_ms: int = 12000,
              status: str = "READY") -> AssetShot:
    shot = AssetShot(
        id=str(uuid.uuid4()), asset_id=asset.id, start_ms=start, end_ms=end,
        source_duration_ms=source_ms, variant_ids=list(variants), tags=[],
        quality=None,
        transcript_refs=[{"text": "这条项链是 925 银的", "start_ms": 0, "end_ms": 1000}],
        status=status, version=1)
    db.add(shot)
    db.commit()
    return shot


def make_plan(db, brief, **kw) -> EditPlan:
    plan, _ = edit_plan.create_plan(db, brief=brief, **kw)
    return plan


# ------------------------------------------------------------------ 下游
def make_render(db, plan, *, path: str | None = None,
                status: str = "已渲染") -> VideoOut:
    render = VideoOut(status=status, plan_id=plan.id if plan is not None else None,
                      file_path=path)
    db.add(render)
    db.commit()
    return render


def make_publication(db, render, *, srid: str | None = None,
                     published_at: datetime = PUB_AT) -> Publication:
    pub = Publication(
        id=str(uuid.uuid4()), render_id=render.id if render is not None else None,
        file_hash="a" * 64, platform="抖音", account_id="acc-1",
        platform_video_id=f"vid-{uuid.uuid4().hex[:8]}",
        published_at=published_at,
        product_mapping={"source_record_id": srid} if srid else None)
    db.add(pub)
    db.commit()
    return pub


def make_snapshot(db, pub, *, plays=1000, likes=50, cutoff: datetime = CUTOFF_24H,
                  scope: str = "publication") -> MetricSnapshot:
    snap = MetricSnapshot(
        id=str(uuid.uuid4()), publication_id=pub.id,
        video_out_id=pub.render_id, scope=scope, source="platform_csv",
        observed_at=cutoff, source_cutoff_at=cutoff,
        period_start=cutoff - timedelta(days=1), period_end=cutoff,
        aggregation="cumulative", traffic_type="organic",
        definition_version="mapping-v1", revision=1,
        plays=plays, likes=likes, created_at=datetime.now())
    db.add(snap)
    db.commit()
    return snap


def make_analysis(db, snaps: Sequence[MetricSnapshot], *, verdict: str = "OBSERVATION",
                  window: str = "24h", version: int = 1) -> AnalysisRun:
    run = AnalysisRun(
        id=str(uuid.uuid4()), dataset_hash="c" * 64,
        snapshot_ids=[s.id for s in snaps], window=window, verdict=verdict,
        analysis_version=version, stats={"n": len(snaps)}, model_status="OK")
    db.add(run)
    db.commit()
    return run


def make_feedback(db, analyses: Sequence[AnalysisRun], *,
                  status: str = "RECEIPT_IMPORTED",
                  actor: str | None = "owner") -> SelectionFeedback:
    imported = status == "RECEIPT_IMPORTED"
    row = SelectionFeedback(
        id=str(uuid.uuid4()), schema_version="selection-feedback/1",
        package_hash="d" * 64, analysis_ids=[a.id for a in analyses],
        product_ids=[], status=status,
        receipt={"applied": True, "results": []} if imported else None,
        receipt_hash=("e" * 64) if imported else None,
        receipt_actor=actor if imported else None,
        receipt_at=datetime.now() if imported else None)
    db.add(row)
    db.commit()
    return row


# ------------------------------------------------------------------ 一站式
def build_chain(db, tmp_path, *, srid: str | None = None, plays: int = 1000,
                likes: int = 50, feedback_status: str = "RECEIPT_IMPORTED",
                n_shots: int = 2, publish: bool = True,
                snapshot: bool = True, analysis: bool = True,
                feedback: bool = True, arrived: bool = True,
                name: str = "示例项链") -> dict[str, Any]:
    """一条**完整**的链（可逐段截断，用于造"等待 / 断链"）。

    顺序：商品 → 事实 → 任务书 → 素材/镜头 → 计划 → 成片 → 发布 → 快照 → 分析 → 反馈。
    ``name`` 只影响商品名（真链路脚本要造多个商品时便于区分）。
    """
    product, variant = seed_product(db, name=name, arrived=arrived)
    srid = link_source(db, product, srid)
    brief = make_brief(db, variant)

    shots = []
    for i in range(n_shots):
        asset = make_asset(db, tmp_path, filename=f"shot{i}.mp4",
                           payload=bytes([i]) * 16)
        bind_asset(db, asset, variant)
        shots.append(make_shot(db, asset, variants=[variant.id]))
    plan = make_plan(db, brief)
    render = make_render(db, plan)

    out: dict[str, Any] = {
        "product": product, "variant": variant, "srid": srid, "brief": brief,
        "shots": shots, "plan": plan, "render": render,
        "publication": None, "snapshot": None, "analysis": None, "feedback": None,
    }
    if not publish:
        return out
    pub = make_publication(db, render, srid=srid)
    out["publication"] = pub
    if not snapshot:
        return out
    snap = make_snapshot(db, pub, plays=plays, likes=likes)
    out["snapshot"] = snap
    if not analysis:
        return out
    run = make_analysis(db, [snap])
    out["analysis"] = run
    if not feedback:
        return out
    out["feedback"] = make_feedback(db, [run], status=feedback_status)
    return out
