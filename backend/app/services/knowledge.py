"""环节⑥知识沉淀服务：归因结论 → knowledges 表 + decision_params（反馈成片决策）。

防自催眠机制（PRD）：知识默认 status=候选（人工确认前不参与决策）；时间衰减
（half_life_days=30）；决策参数可被人工锁定（locked_by_user 后 AI 不覆盖）。

L-03 三条已经落地（P9 收尾 §4.1）：反超只标记不改状态；候选只产出
``param_proposals`` 不写生效参数；到期只报不改。人工确认的唯一入口是
``apply_param``（P9 收尾之三起，建议值也落库，见 ``param_proposals`` 表）。
"""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from ..models import (PARAM_VALUE_RANGES, PROPOSAL_TTL_DAYS, DecisionParam,
                      Knowledge, ParamProposal)


def _now_utc() -> datetime:
    """naive UTC（与 SQLAlchemy func.now() 一致，避免本地时区与 DB 时区相减偏差）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ParamError(ValueError):
    """人工确认被拒。带 ``code``，界面才能显示「该怎么办」而不只是一句中文。

    继承 ``ValueError``：既有调用方与用例用 ``except ValueError`` / ``pytest.raises``
    仍然接得住，不会因为加了这个子类就漏捕获。
    """

    def __init__(self, code: str, message: str, hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.hint = hint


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


def _flag_surpassed(db: Session, kind: str, dimension: str,
                    new_bad: list[str]) -> list[int]:
    """旧「定型」知识的 good 标签在新数据里沦为 bad 时**只标记待复核，不改状态**
    （L-03「不能仅凭一次反转自动淘汰已启用知识」）。

    ⚠️ 与改造前（`_expire_surpassed`）的区别：以前这里把 `old.status` 直接改成
    「淘汰」并改写 `finding`，等于**凭一次归因就宣称旧结论作废**。现在只往
    `evidence` 里写一条 `review_needed` 标记，状态由人工在界面上定。

    标记放 `evidence`（JSON）而不是新增列，是为了不动旧表结构。
    返回被**标记**的知识 id（不是被淘汰的 id）。
    """
    if not new_bad:
        return []
    flagged = []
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
        if not surpassed:
            continue
        # 只标记：不动 status、不动 finding（finding 是结论正文，改它就是宣称结论变了）
        old.evidence = (old.evidence or {}) | {
            "review_needed": True,
            "review_reason": f"新数据里「{'、'.join(surpassed)}」表现反转（仅标记待复核，状态未改）",
            "review_flagged_at": _now_utc().isoformat(timespec="seconds"),
        }
        flagged.append(old.id)
    return flagged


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
            # 被反超：**只标记待复核，不淘汰**（L-03）。以前这里会直接改 status。
            flagged = _flag_surpassed(db, "素材偏好", "素材标签", bad_tags)
            if flagged:
                k.evidence = (k.evidence or {}) | {"surpassed_knowledge_ids": flagged}
                surpassed_ids.extend(flagged)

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

    # 模板分**建议值** —— 这里不再写生效参数（L-03「候选不会写入生效参数」）。
    #
    # 改造前：这段直接 `dp.value = round(...)` 平滑更新，且**与上面是否创建了候选知识
    # 毫无关系**（无条件执行、不看任何 status）⇒ 等于「候选要走人工确认」这道闸门
    # 对 decision_params 根本不存在。现在只算出建议值随返回值带出，由店主在
    # `POST /api/attribution/params/apply` 显式确认后才落库。
    now = _now_utc()
    param_proposals: list[dict] = []
    for tid, score in template_scores.items():
        if tid is None or tid == 0:
            continue
        dp = None
        for cand in db.query(DecisionParam).filter(DecisionParam.param_type == "模板分").all():
            if (cand.scope or {}).get("template_id") == tid:
                dp = cand
                break
        if dp is None:
            param_proposals.append({
                "param_type": "模板分",
                "scope": {"template_id": tid},
                "current_value": None,
                "proposed_value": round(float(score), 3),
                "sample_count": 0,
                "locked": False,
                "applied": False,
                "note": "该模板尚无生效参数；这是建议初始值，需人工确认",
            })
            continue
        decayed = _decay(dp.value, dp.updated_at, dp.decay_half_life, now)
        param_proposals.append({
            "param_type": "模板分",
            "scope": {"template_id": tid},
            "current_value": round(float(dp.value), 3),
            "decayed_value": round(float(decayed), 3),
            "proposed_value": round((decayed * 0.7) + (float(score) * 0.3), 3),
            "sample_count": dp.sample_count,
            "locked": bool(dp.locked_by_user),
            "applied": False,
            "note": "人工锁定，建议值仅供参考" if dp.locked_by_user else "需人工确认后才生效",
        })
    # 建议值**落库**（P9 收尾之三）：不落库时它们只活在 POST /run 的响应里，
    # 刷新即失 ⇒ 店主只能在"刚算完那一屏"确认。落库后可以回来找。
    # ⚠️ 落库**不等于生效**：status 仍是 pending，decision_params 一行没动。
    saved = _persist_proposals(db, param_proposals, analysis_id, now=now)
    for p, row in zip(param_proposals, saved):
        p["proposal_id"] = row.id          # 界面上"确认这条"要用
        p["expires_at"] = row.expires_at.isoformat(timespec="seconds")
    db.commit()
    return {"created": created, "surpassed_ids": surpassed_ids,
            "param_proposals": param_proposals}


def find_expired(db: Session, *, now: datetime | None = None) -> list[dict]:
    """**到期清单：只报不改**（L-03「到期标记待复核，不因时间衰减就宣称事实变假」）。

    ⚠️ 改造前叫 `auto_expire()`，它把超过半衰期的「候选/实验」知识直接改成
    「淘汰」—— 那是"因为过了 30 天就说这个结论变假了"，L-03 明文禁止。
    P8 批 2 的新路径 `knowledge_strategy.find_due_reviews()` 早就是"只报不改"，
    旧的这条却还在归因接口里每次跑。现在两边口径一致。

    返回到期清单，由人工决定是复核、锁定还是淘汰。
    """
    now = now or _now_utc()
    out: list[dict] = []
    for k in db.query(Knowledge).filter(
        Knowledge.status.in_(["候选", "实验"]),
        Knowledge.locked_by_user.is_(False),
    ).all():
        if k.created_at is None:
            continue
        days = (now - k.created_at).total_seconds() / 86400.0
        half_life = k.half_life_days or 30
        if days > half_life:
            out.append({
                "knowledge_id": k.id,
                "kind": k.kind,
                "status": k.status,
                "days_since_created": int(days),
                "half_life_days": half_life,
                "days_overdue": int(days - half_life),
                "note": "已过复核周期 —— **只是标记**，不改状态、不宣称结论变假",
            })
    return out


# 兼容别名：旧名 `auto_expire` 已不具备"自动淘汰"语义，保留名字会误导后来的人
# 以为这里还在改状态。故意不提供别名。


def _persist_proposals(db: Session, proposals: list[dict], analysis_id: int | None,
                       *, now: datetime | None = None,
                       ttl_days: int = PROPOSAL_TTL_DAYS) -> list[ParamProposal]:
    """把本轮建议值落成 ``pending`` 行；同键旧 ``pending`` 标 ``superseded``。

    ⚠️ **写入顺序不是随意的。** ``uq_param_proposals_one_pending`` 是部分唯一索引，
    数据库**立即检查**。所以必须：
        ① 先把旧行移出 ``pending`` 并 flush；② 再插入新行。
    反过来写（先插新的再改旧的）在 SQLite 和 PostgreSQL 上都会当场撞索引 ——
    这不是理论风险，是唯一索引应有的行为。

    ``superseded_by_id`` 要指向新行，而新行的 id 得先有 —— 所以 id 在这里
    先生成（``uuid4``），再用来回填旧行，最后才 insert。

    ⚠️ 旧建议**不删**：物理删除会让「这条建议去哪了」变成无法回答的问题。
    """
    now = now or _now_utc()
    saved: list[ParamProposal] = []
    for p in proposals:
        scope = p.get("scope") or {}
        tid = int(scope.get("template_id") or 0)
        ptype = p["param_type"]
        new_id = str(uuid.uuid4())

        olds = db.query(ParamProposal).filter(
            ParamProposal.param_type == ptype,
            ParamProposal.template_id == tid,
            ParamProposal.status == "pending",
        ).all()
        for old in olds:
            old.status = "superseded"
            old.superseded_by_id = new_id
        if olds:
            db.flush()          # 必须先让旧行离开 pending（见上面 ①②）

        row = ParamProposal(
            id=new_id, param_type=ptype, template_id=tid,
            current_value=(None if p.get("current_value") is None
                           else round(float(p["current_value"]), 3)),
            proposed_value=round(float(p["proposed_value"]), 3),
            sample_count=int(p.get("sample_count") or 0),
            locked=bool(p.get("locked")),
            source_analysis_id=analysis_id,
            status="pending", ttl_days=ttl_days,
            expires_at=now + timedelta(days=ttl_days),
            note=p.get("note"),
        )
        db.add(row)
        saved.append(row)
    if saved:
        db.flush()
    return saved


def list_proposals(db: Session, *, status: str = "pending",
                   limit: int = 50) -> list[dict]:
    """列出建议值。``status=""`` 表示不过滤（审计要看全部）。

    ⚠️ **过期的不隐藏**：它们照样返回，只是 ``is_expired=True``。隐藏过期建议会
    让人以为"没有建议"，而事实是"有建议但太旧了"—— 这两种情况该做的动作完全不同。
    """
    q = db.query(ParamProposal)
    if status:
        q = q.filter(ParamProposal.status == status)
    rows = q.order_by(ParamProposal.created_at.desc(),
                      ParamProposal.param_type).limit(limit).all()
    now = _now_utc()
    return [r.to_dict(now=now) for r in rows]


def apply_param(db: Session, *, param_type: str, template_id: int, value: float,
                operator: str, analysis_id: int | None = None,
                proposal_id: str | None = None, now: datetime | None = None) -> dict:
    """人工确认后写生效参数（L-03「候选不会写入生效参数」的落地口）。

    这是**显式**动作：只有店主在界面上点确认才会走到这里。归因计算本身
    （`settle_knowledge`）不再写 `decision_params`。

    ``proposal_id``：确认的是**哪一条建议**。传了就校验三件事 —— 存在、仍待确认、
    没过期。不传也允许（店主可以不看建议直接给一个值），但那样就没有"采纳了哪条
    建议"的轨迹。

    ⚠️ **过期建议一律拒绝**（`PROPOSAL_EXPIRED`）：允许确认两周前的建议值，等于
    允许用两周前的业务数据替今天的决定签字。过期只能重算。

    ⚠️ 确认痕迹**两处都写**：``last_evidence_ids`` 追加完整历史（保留），
    ``confirmed_by`` / ``confirmed_at`` 存最近一次（P9 收尾之三新增，供直读）。
    """
    now = now or _now_utc()
    if not (operator or "").strip():
        raise ParamError("OPERATOR_REQUIRED", "必须写明确认人",
                         "写店主本人的名字。空白确认 = 没人负责。")
    if (operator or "").strip().lower() in ("system", "auto", "bot", "scheduler",
                                            "api", "platform", "anonymous", "unknown"):
        raise ParamError("OPERATOR_NOT_HUMAN", "确认人不能是系统占位名",
                         "「人工确认」的人必须能追到一个真人；system/auto 这类名字一律拒。")
    if param_type not in PARAM_VALUE_RANGES:
        raise ParamError("UNKNOWN_PARAM_TYPE", "未知参数类型",
                         "只能是「模板分」「素材分」「全局」。")
    if value is None:
        raise ParamError("VALUE_REQUIRED", "必须给出确认值", None)

    # 值域：**只拦明显非法**（负数、分数超过 1）。业务合理性不在这里判 ——
    # 业务区间会变，写死会把将来合法的值误拦。
    lo, hi = PARAM_VALUE_RANGES[param_type]
    if not (lo <= float(value) <= hi):
        raise ParamError(
            "VALUE_OUT_OF_RANGE",
            f"{param_type}的取值必须在 {lo} 到 {hi} 之间（收到 {value}）",
            "分数类参数是 0–1 的比例。要表达「比基准高一倍」请改基准值，不要填 2。")

    # 确认一条具体建议时，先把它校验干净再动 decision_params。
    proposal: ParamProposal | None = None
    if proposal_id:
        proposal = db.get(ParamProposal, proposal_id)
        if proposal is None:
            raise ParamError("PROPOSAL_NOT_FOUND", "这条建议不存在",
                             "刷新列表重取；建议值可能已被清理。")
        if proposal.status != "pending":
            raise ParamError(
                "PROPOSAL_NOT_PENDING",
                f"这条建议的状态是「{proposal.status}」，不能再确认",
                "superseded = 已被更新的一轮建议取代；confirmed = 已经确认过了。"
                "去列表里看最新的那条 pending。")
        if proposal.expires_at and proposal.expires_at < now:
            raise ParamError(
                "PROPOSAL_EXPIRED", "这条建议已过期，不能确认",
                "过期只能重算：重新跑一次归因，拿一份基于当前数据的建议。"
                "确认过期建议 = 用旧数据替今天签字。")

    dp = None
    for cand in db.query(DecisionParam).filter(DecisionParam.param_type == param_type).all():
        if (cand.scope or {}).get("template_id") == template_id:
            dp = cand
            break
    if dp is None:
        dp = DecisionParam(param_type=param_type, scope={"template_id": template_id},
                           value=round(float(value), 3), sample_count=0, confidence="中")
        db.add(dp)
    else:
        dp.value = round(float(value), 3)
    stamp_at = now.isoformat(timespec="seconds")
    stamp = {"kind": "manual_confirm", "by": operator.strip(), "at": stamp_at,
             "value": round(float(value), 3), "analysis_id": analysis_id,
             "proposal_id": proposal_id}
    dp.last_evidence_ids = list(dp.last_evidence_ids or []) + [stamp]
    dp.confirmed_by = operator.strip()
    dp.confirmed_at = now

    if proposal is not None:
        db.flush()                      # 先拿到 dp.id 再回填
        proposal.status = "confirmed"
        proposal.confirmed_by = operator.strip()
        proposal.confirmed_at = now
        proposal.confirmed_param_id = dp.id

    db.commit()
    db.refresh(dp)
    return {"id": dp.id, "param_type": dp.param_type, "scope": dp.scope,
            "value": dp.value, "confirmed_by": operator.strip(),
            "confirmed_at": stamp_at,
            # 采纳的是哪条建议（没传就是 None）—— 界面要能显示"这条已采纳"
            "proposal_id": proposal_id}


def list_knowledge(db: Session, kind: str = "") -> list[dict]:
    # 注：到期标记（find_expired）不在读接口触发（GET 应只读），由归因 run（POST）调用；
    # 且它只返回清单、不改任何状态。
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
    """生效参数清单。`last_evidence_ids` 一并带出，界面才能显示"谁在什么时候确认过"。

    ⚠️ 这些痕迹里可能**只有自动生成的 evidence**（老库的参数都是自动写的），
    界面必须能区分「有 manual_confirm 痕迹」与「一条人工确认都没有」——
    否则会把历史自动值显示成"已人工确认"。
    """
    q = db.query(DecisionParam).order_by(DecisionParam.updated_at.desc())
    return [{
        "id": p.id, "param_type": p.param_type, "scope": p.scope, "value": p.value,
        "sample_count": p.sample_count, "confidence": p.confidence,
        "locked_by_user": p.locked_by_user,
        "updated_at": str(p.updated_at)[:19] if p.updated_at else None,
        # 确认痕迹（只读）：界面据此判断「这条参数有没有人工确认记录」
        "last_evidence_ids": list(p.last_evidence_ids or []),
        # 最近一次人工确认（P9 收尾之三新增的独立列）。与上面那个 JSON 列表
        # 不重复：JSON 保**完整历史**，这两列只存**最近一次**。
        # ⚠️ 存量行为 None —— 它们从来没人确认过，别把 None 显示成"已确认"。
        "confirmed_by": p.confirmed_by,
        "confirmed_at": (p.confirmed_at.isoformat(timespec="seconds")
                         if p.confirmed_at else None),
    } for p in q.all()]
