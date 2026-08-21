"""环节⑥知识沉淀服务：归因结论 → knowledges 表 + decision_params（反馈成片决策）。

防自催眠机制（PRD）：知识默认 status=候选（人工确认前不参与决策）；时间衰减
（half_life_days=30）；决策参数可被人工锁定（locked_by_user 后 AI 不覆盖）。
"""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from ..models import DecisionParam, Knowledge


def _now_utc() -> datetime:
    """naive UTC（与 SQLAlchemy func.now() 一致，避免本地时区与 DB 时区相减偏差）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _decay(value: float, updated_at: datetime | None, half_life_days: int | None,
           now: datetime | None = None) -> float:
    """时间衰减：value *= 0.5 ** (经过天数 / 半衰期)。PRD E4「30 天半衰期」。"""
    if updated_at is None:
        return value
    now = now or _now_utc()
    days = (now - updated_at).total_seconds() / 86400.0
    if days <= 0:
        return value
    half_life = half_life_days or 30
    return value * (0.5 ** (days / half_life))


def _expire_surpassed(db: Session, kind: str, dimension: str,
                      new_bad: list[str]) -> list[int]:
    """被反超淘汰（PRD E5）：旧「定型」知识的 good 标签若在新数据里沦为 bad，
    说明其结论被新证据反超，自动降级为淘汰（未锁定才处理，人工锁定不碰）。
    返回被淘汰的知识 id 列表。"""
    if not new_bad:
        return []
    changed = []
    for old in db.query(Knowledge).filter(
        Knowledge.kind == kind,
        Knowledge.status == "定型",
        Knowledge.locked_by_user.is_(False),
    ).all():
        scope = old.scope or {}
        if scope.get("dimension") != dimension:
            continue
        old_good = scope.get("good") or []
        if isinstance(old_good, str):
            old_good = [old_good]
        surpassed = [t for t in old_good if t in new_bad]
        if surpassed:
            old.status = "淘汰"
            old.finding = (old.finding or "") + f"（被反超淘汰：「{surpassed}」表现反转）"
            changed.append(old.id)
    return changed


def settle_knowledge(db: Session, conclusion: str, caveats: list[str], confidence: str,
                     best_template_id: int | None, template_names: dict[int, str],
                     template_scores: dict[int, float],
                     analysis_id: int | None = None, n: int = 0,
                     material_tags: dict[str, dict] | None = None,
                     gate: int = 5,
                     time_stats: list[dict] | None = None,
                     time_gate: int = 20) -> dict:
    """归因结论 → 模板偏好 + 素材偏好知识 + 模板分决策参数。返回 {"created", "surpassed_ids"}。

    证据链（PRD 可追溯）：evidence 记录真实 analysis_id 与样本数 n。
    时间衰减（PRD E4）：更新决策参数前先对旧值做 30 天半衰期贬值。
    素材偏好（P0-2）：按 D 层标签赞播比分组，产出 good/bad 标签对（样本 ≥gate 才沉淀）。
    被反超淘汰（P2-4）：旧定型知识的 good 标签沦为 bad 时自动降级淘汰。
    """
    created = []
    surpassed_ids: list[int] = []
    if best_template_id and conclusion:
        tname = template_names.get(best_template_id, f"模板{best_template_id}")
        k = Knowledge(
            kind="模板偏好",
            scope={"dimension": "模板结构", "good": tname, "bad": ""},
            evidence={"analysis_id": analysis_id, "n": n, "confidence": confidence},
            finding=conclusion[:500],
            action_advice=f"成片优先使用模板「{tname}」；caveats: {'; '.join(caveats[:3])}",
            status="候选", half_life_days=30,
        )
        db.add(k)
        created.append(k)

    # 素材偏好知识（P0-2：好坏成对，样本不足门控）
    if material_tags:
        valid = {t: s for t, s in material_tags.items() if s.get("n", 0) >= gate}
        if valid:
            ranked = sorted(valid.items(), key=lambda x: x[1]["avg_like_play_ratio"], reverse=True)
            good_tags = [t for t, _ in ranked[:3]]
            bad_tags = [t for t, _ in ranked[-3:] if t not in good_tags]
            good_str = "、".join(good_tags)
            bad_str = "、".join(bad_tags) or "（暂无显著低表现标签）"
            k = Knowledge(
                kind="素材偏好",
                scope={"dimension": "素材标签", "good": good_tags, "bad": bad_tags},
                evidence={"analysis_id": analysis_id, "n": n, "confidence": confidence},
                finding=f"素材标签表现对比：高赞播比（{good_str}）vs 低赞播比（{bad_str}）",
                action_advice=f"选材优先带「{good_str}」标签的素材，规避「{bad_str}」",
                status="候选", half_life_days=30,
            )
            db.add(k)
            created.append(k)
            # 被反超淘汰（P2-4）：旧「定型」素材偏好知识的 good 标签在新数据里沦为 bad
            surpassed = _expire_surpassed(db, "素材偏好", "素材标签", bad_tags)
            if surpassed:
                k.evidence = (k.evidence or {}) | {"surpassed_knowledge_ids": surpassed}
                surpassed_ids.extend(surpassed)

    # 全局策略知识（P2-2：时间维度归因 → 最佳发布时段，样本 ≥time_gate 才沉淀）
    if time_stats:
        valid_times = [t for t in time_stats if t.get("n", 0) >= time_gate]
        if valid_times:
            best_time = max(valid_times, key=lambda t: t["avg_like_play_ratio"])
            k = Knowledge(
                kind="全局策略",
                scope={"dimension": "发布时段", "good": best_time["bucket"], "bad": ""},
                evidence={"analysis_id": analysis_id, "n": best_time["n"], "confidence": confidence},
                finding=f"最佳发布时段：{best_time['bucket']}（赞播比 {best_time['avg_like_play_ratio']}）",
                action_advice=f"优先在「{best_time['bucket']}」时段发布",
                status="候选", half_life_days=30,
            )
            db.add(k)
            created.append(k)

    # 模板分决策参数（时间衰减 + 平滑更新 + 锁定不覆盖）
    now = _now_utc()
    for tid, score in template_scores.items():
        if tid is None or tid == 0:
            continue
        dp = None
        for cand in db.query(DecisionParam).filter(DecisionParam.param_type == "模板分").all():
            if (cand.scope or {}).get("template_id") == tid:
                dp = cand
                break
        if dp is None:
            dp = DecisionParam(param_type="模板分",
                               scope={"template_id": tid}, value=score,
                               sample_count=1, confidence="中")
            db.add(dp)
        else:
            if dp.locked_by_user:
                continue  # 人工锁定，AI 不覆盖
            old_val = _decay(dp.value, dp.updated_at, dp.decay_half_life, now)
            dp.value = round((old_val * 0.7) + (score * 0.3), 3)  # 平滑更新（旧值已衰减）
            dp.sample_count += 1
    db.commit()
    return {"created": created, "surpassed_ids": surpassed_ids}


def auto_expire(db: Session) -> int:
    """自动淘汰（PRD E5 衰减淘汰）：未锁定的候选/实验知识超过半衰期天数仍未人工确认，自动降级为淘汰。"""
    now = _now_utc()
    changed = 0
    for k in db.query(Knowledge).filter(
        Knowledge.status.in_(["候选", "实验"]),
        Knowledge.locked_by_user.is_(False),
    ).all():
        if k.created_at is None:
            continue
        days = (now - k.created_at).total_seconds() / 86400.0
        if days > (k.half_life_days or 30):
            k.status = "淘汰"
            changed += 1
    if changed:
        db.commit()
    return changed


def list_knowledge(db: Session, kind: str = "") -> list[dict]:
    # 注：auto_expire 不在读接口触发（GET 应只读），由归因 run（POST）调用
    q = db.query(Knowledge).order_by(Knowledge.created_at.desc())
    if kind:
        q = q.filter(Knowledge.kind == kind)
    return [{
        "id": k.id, "kind": k.kind, "scope": k.scope, "evidence": k.evidence,
        "finding": k.finding, "action_advice": k.action_advice,
        "status": k.status, "half_life_days": k.half_life_days,
        "locked_by_user": k.locked_by_user,
        "created_at": str(k.created_at)[:19] if k.created_at else None,
    } for k in q.all()]


def set_knowledge_status(db: Session, knowledge_id: int, status: str, locked: bool | None = None):
    k = db.get(Knowledge, knowledge_id)
    if not k:
        raise ValueError("知识不存在")
    if status in ("候选", "实验", "定型", "淘汰"):
        k.status = status
    if locked is not None:
        k.locked_by_user = locked
    db.commit()
    return k


def list_params(db: Session) -> list[dict]:
    q = db.query(DecisionParam).order_by(DecisionParam.updated_at.desc())
    return [{
        "id": p.id, "param_type": p.param_type, "scope": p.scope, "value": p.value,
        "sample_count": p.sample_count, "confidence": p.confidence,
        "locked_by_user": p.locked_by_user,
        "updated_at": str(p.updated_at)[:19] if p.updated_at else None,
    } for p in q.all()]
