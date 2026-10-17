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

import hashlib
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from app.models import (AnalysisRun, Asset, AssetShot, ContentActionReceipt,
                        ContentBrief, ContentProduct,
                        EditPlan, MetricSnapshot, ProductFactVersion, ProductVariant,
                        Publication, SelectionFeedback, SourceProductLink, VideoOut)
from app.services import content_actions as ca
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
    # ⚠️ 两个哈希都**按分析 id 派生**，不写死。写死值是 P9.2 真链路脚本踩过的坑：
    #    造第二个商品时撞 ``uq_selection_feedback_package_hash`` / ``..._receipt_hash``，
    #    错误信息指向"幂等约束"，看起来像实现 bug，其实是用例造数的锅。
    seed = "|".join(a.id for a in analyses)
    package_hash = hashlib.sha256(("pkg:" + seed).encode("utf-8")).hexdigest()
    receipt_hash = hashlib.sha256(("rcpt:" + seed).encode("utf-8")).hexdigest()
    row = SelectionFeedback(
        id=str(uuid.uuid4()), schema_version="selection-feedback/1",
        package_hash=package_hash, analysis_ids=[a.id for a in analyses],
        product_ids=[], status=status,
        receipt={"applied": True, "results": []} if imported else None,
        receipt_hash=receipt_hash if imported else None,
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
                name: str = "示例项链", product=None,
                objective: str | None = None) -> dict[str, Any]:
    """一条**完整**的链（可逐段截断，用于造"等待 / 断链"）。

    顺序：商品 → 事实 → 任务书 → 素材/镜头 → 计划 → 成片 → 发布 → 快照 → 分析 → 反馈。
    ``name`` 只影响商品名（真链路脚本要造多个商品时便于区分）。

    ``product`` 可复用**已有商品**造第二条内容 —— 用来验"同一个商品的两轮内容
    都闭环时，移交清单能不能真的空"（否则 ``READY_FOR_ACCEPTANCE`` 是不可达的死分支）。
    ``objective`` 决定 ``brief_key``：复用同一商品时**必须换目的**，
    否则 ``generate_brief`` 会幂等复用同一行，第二轮根本不存在。
    """
    if product is None:
        product, variant = seed_product(db, name=name, arrived=arrived)
    else:
        variant = (db.query(ProductVariant)
                   .filter(ProductVariant.product_id == product.id).first())
        assert variant is not None, "复用商品时必须已经有变体"
    srid = link_source(db, product, srid)
    brief = make_brief(db, variant, objective=objective)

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


# ------------------------------------------------------------------ T36 第三段：行动回执
def make_action_receipt(db, product, *, basis, action: str = "RESHOOT",
                        decided_by: str = "店主-小陈", reason: str | None = None,
                        from_brief=None) -> ContentActionReceipt:
    """走**真实服务**登记一条行动回执（不手搓行）。

    ⚠️ 不直接构造 ``ContentActionReceipt(...)``：那样会绕开
    ``decided_by`` 的人名校验与 ``basis`` 的存在性校验，于是用例绿了、
    而生产路径仍然可能写进一条没有依据、没有真人的回执。
    """
    receipt, _ = ca.create_receipt(
        db, product_id=product.id, action=action, decided_by=decided_by,
        reason=reason, basis=basis,
        from_brief_id=(from_brief.id if from_brief is not None else None),
    )
    return receipt


def make_next_round_brief(db, variant, receipt, *, note: str | None = None,
                          new_objective: str | None = None) -> ContentBrief:
    """**回执之后**的那一轮任务书，并把回执挂上去（T36「被下一轮引用」）。

    ⚠️ 顺序是判据的一部分：``link_receipt`` 会拒"挂在回执之前的那一轮"。

    ⚠️ 为什么不能直接再调一次 ``make_brief``：``generate_brief`` 是**幂等**的
    （同 key + 同 body_hash ⇒ 复用原行），第二次调用拿回的是**同一个 brief**，
    挂上去必然被判成「不是下一轮」。要造出真正的新一轮，必须让输入变：

    - 默认走**同 brief_key 的更高版本**：给变体加一个新事实版本。``brief_key``
      由 (商品集合, 变体集合, 目的, 模板) 组成，不含事实 ⇒ 键不变、正文变、版本 +1。
      这条路径正好验到「按版本号判先后」那一支。
    - 传 ``new_objective`` 则换目的 ⇒ 换 ``brief_key``，走「按时间判先后」那一支。
    """
    if new_objective is None:
        # 同键下一版：只改事实，不改业务键。
        add_fact_version(db, variant, facts={
            **FULL_FACTS,
            "color": {"value": "浅银色（第二版）", "source": "OWNER_CONFIRMED"},
        })
        brief = make_brief(db, variant)
    else:
        brief = make_brief(db, variant, objective=new_objective)
    ca.link_receipt(db, brief_id=brief.id, receipt_id=receipt.id, note=note)
    return brief
