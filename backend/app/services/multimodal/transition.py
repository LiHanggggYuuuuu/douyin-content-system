"""模板版本的状态迁移（契约 §11 `POST /template-versions/{id}/transition`）。

契约原文：``target_state, reason, expected_version`` | **门槛与人工权限校验**。

三条不可协商的规则
------------------

1. **门槛是闸门，不是建议**。目标为 ``ACTIVE``（启用）时，该版本**必须**满足
   三条门槛（10 条独立视频 / 3 作者 / 单作者 ≤40%）。否则任何人（包括业主）
   都不能把一个观察版直接启用 —— 那会让"样本不足"这件事在最后一跳被绕过，
   而在此之前所有代码都在小心维护它。
   ⚠️ 门槛按**存这一版时的证据**重算（`evidence_summary`），不是按"现在的样本"：
   版本不可变，它的 status 就是那一刻判的；样本后来变了应该产生新版本。

2. **人工动作必须留名**。``TRIAL`` / ``ACTIVE`` / ``RETIRED`` 都要求 ``person``
   —— 这些是"我要用它 / 我不用它"的决定，得有人负责。
   自动化只产出 ``OBSERVATION`` / ``CANDIDATE``（门槛算出来的），
   **绝不替人写 ``TRIAL``**。

3. **``reason`` 必填**。没有理由的迁移无法复盘，而复盘正是这一跳存在的意义。
   理由落进 ``template_transitions``（append-only），不是回显一次就丢。

``expected_version`` 是乐观锁：界面读到的版本号与当前不一致时返回 409，
而不是默默改掉别人刚动过的那一版。
"""
from __future__ import annotations

import logging
import uuid

from sqlalchemy import select

from ... import models
from . import contracts as C

logger = logging.getLogger(__name__)

#: 允许的迁移（状态机）。``RETIRED`` 是终态。
ALLOWED: dict[str, tuple[str, ...]] = {
    "OBSERVATION": ("TRIAL", "RETIRED"),
    "CANDIDATE": ("TRIAL", "ACTIVE", "RETIRED"),
    "TRIAL": ("ACTIVE", "CANDIDATE", "RETIRED"),
    "ACTIVE": ("RETIRED",),
    "RETIRED": (),
}

#: 这些目标状态**要求门槛已过**（"启用/候选"是关于"这个模板可用"的断言）。
REQUIRE_GATE = ("ACTIVE", "CANDIDATE")

#: 这些目标状态**必须有人**（人的决定，不是算出来的）。
REQUIRE_PERSON = ("TRIAL", "ACTIVE", "RETIRED")


class TransitionError(RuntimeError):
    """迁移被拒。``code`` 让调用方能按种类回 HTTP 状态码，而不是靠 match 中文。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def allowed_targets(from_status: str) -> tuple[str, ...]:
    return ALLOWED.get(from_status, ())


def _gate_of(version_row: models.TemplateVersion) -> C.TemplateGate:
    """按**存这一版时的证据**重算门槛（不信任 `status` 字段本身）。

    `evidence_summary` 里存了 `unique_videos` / `authors` / `max_author_share`
    与当时用的三个门槛值；拿它们原样喂回 `template_gate`，
    得到的就是当时那次判定的结果。
    """
    ev = version_row.evidence_summary or {}
    thresholds = (version_row.body or {}).get("thresholds") or {}
    return C.template_gate(
        unique_videos=int(ev.get("unique_videos") or 0),
        authors=int(ev.get("authors") or 0),
        max_author_share=float(ev.get("max_author_share") or 0.0),
        min_unique_videos=int(thresholds.get("min_unique_videos", 10)),
        min_authors=int(thresholds.get("min_authors", 3)),
        max_share=float(thresholds.get("max_author_share", 0.40)),
    )


def transitions_of(db, version_id: str) -> list[models.TemplateTransition]:
    """某版本的迁移历史（按时间正序）。"""
    return list(db.execute(select(models.TemplateTransition).where(
        models.TemplateTransition.version_id == version_id
    ).order_by(models.TemplateTransition.created_at)).scalars().all())


def transition(db, version_row: models.TemplateVersion, *, target_state: str,
               reason: str, person: str | None = None,
               expected_version: int | None = None) -> dict:
    """执行一次状态迁移；成功返回结果字典，被拒抛 `TransitionError`。"""
    target = (target_state or "").strip().upper()
    if target not in models.TEMPLATE_STATUSES:
        raise TransitionError(
            "UNKNOWN_STATE", f"未知目标状态 {target_state!r}，合法值 {models.TEMPLATE_STATUSES}")

    current = version_row.status
    if target == current:
        raise TransitionError("NOOP", f"该版本已经是 {current}，无需迁移")

    if target not in allowed_targets(current):
        raise TransitionError(
            "ILLEGAL_TRANSITION",
            f"{current} 不允许迁移到 {target}（允许：{allowed_targets(current)}）")

    text = (reason or "").strip()
    if not text:
        raise TransitionError("REASON_REQUIRED", "迁移必须给出理由（事后要能复盘）")

    who = (person or "").strip() or None
    if target in REQUIRE_PERSON and not who:
        raise TransitionError(
            "PERSON_REQUIRED",
            f"迁移到 {target} 是人的决定（自动化只产出 OBSERVATION/CANDIDATE），必须记录发起人")

    if expected_version is not None and int(expected_version) != int(version_row.version):
        raise TransitionError(
            "VERSION_CONFLICT",
            f"版本已变：界面看到的是 v{expected_version}，当前是 v{version_row.version}；"
            "请刷新后重试（不替你改掉别人刚动过的那一版）")

    gate = _gate_of(version_row)
    if target in REQUIRE_GATE and not gate.passed:
        raise TransitionError(
            "GATE_NOT_MET",
            f"门槛未过，不能迁移到 {target}：" + "；".join(gate.reasons)
            + "。补齐独立视频/作者后重新编辑产生新版本")

    row = models.TemplateTransition(
        id=str(uuid.uuid4()), version_id=version_row.id,
        from_status=current, to_status=target, person=who, reason=text,
        expected_version=int(expected_version) if expected_version is not None
        else int(version_row.version))
    db.add(row)
    version_row.status = target   # 唯一一处写 status 的地方（且已过闸门）
    db.flush()
    return {
        "ok": True, "transition": row.to_dict(),
        "from_status": current, "to_status": target,
        "gate": gate.to_dict(),
        "note": "已记录迁移理由；版本内容本身未改动（版本不可变）",
    }
