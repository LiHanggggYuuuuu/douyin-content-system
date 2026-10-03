"""持久作业生命周期底座（P1.2）。

契约 §10 的状态机落地：作业的推进权由 **租约** 授予，任何回写都必须同时满足
``job_id + owner_token + status=RUNNING + 租约未过期``。这是"崩溃后的旧 worker
不得把结果发布为有效"的唯一实现手段 —— 不依赖进程内标志，因为崩溃后那些标志
本来就不存在。

关键不变量：

* ``owner_token`` 唯一决定谁有权推进；换租约即换 token。
* 阶段产物只有 ``commit_state=COMMITTED`` 才有效；临时文件存在不算成功。
* 取消与完成由一次条件更新裁定，先到者赢，后者 rowcount=0 即失败。
* 时间全部来自注入的 ``Clock``，租约/心跳/退避可被确定性验证。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, Sequence

import sqlalchemy as sa

from ..models import Job, JobArtifact, JobStage
from .clock import Clock, SystemClock
from .job_errors import classify

# 契约 T04 的硬性数值
HEARTBEAT_SECONDS = 20
LEASE_SECONDS = 120
SCAN_SECONDS = 15


class JobStatus:
    """状态机取值（契约 §10）。用字符串常量而非 Enum，便于与库中文本直接比较。"""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    WAITING_INPUT = "WAITING_INPUT"
    RETRY_WAIT = "RETRY_WAIT"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"


TERMINAL_STATUSES = frozenset(
    {JobStatus.SUCCEEDED, JobStatus.PARTIAL, JobStatus.FAILED, JobStatus.CANCELLED}
)

ARTIFACT_PENDING = "PENDING"
ARTIFACT_COMMITTED = "COMMITTED"

STAGE_PENDING = "PENDING"
STAGE_RUNNING = "RUNNING"
STAGE_DONE = "DONE"
STAGE_FAILED = "FAILED"


# --------------------------------------------------------------- 返回值视图
@dataclass(frozen=True)
class JobView:
    id: str
    type: str
    input_payload: Any
    idempotency_key: str | None
    status: str
    attempt: int
    owner_token: str | None
    lease_expires_at: datetime | None
    heartbeat_at: datetime | None
    active_stage: str | None
    error_code: str | None
    error_message: str | None
    cancel_requested: bool
    input_hash: str
    next_run_at: datetime | None
    payload_summary: Any
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class StageView:
    id: int
    job_id: str
    stage_name: str
    input_hash: str
    status: str
    attempt: int
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None


@dataclass(frozen=True)
class ArtifactView:
    id: int
    job_id: str
    stage_name: str
    path_relative_to_data_root: str
    sha256: str
    size: int
    media_type: str
    producer_version: str
    commit_state: str
    committed_at: datetime | None


@dataclass(frozen=True)
class StageCommitResult:
    accepted: bool
    reason: str | None = None
    reused: bool = False
    stage_id: int | None = None


@dataclass(frozen=True)
class FailureDecision:
    accepted: bool
    next_status: str
    retry_at: datetime | None = None
    reason: str | None = None


# --------------------------------------------------------------- 工具
def _canonical_hash(payload: Any) -> str:
    """稳定的输入指纹：键排序 + 紧凑分隔符，避免字典顺序造成假变更。"""
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _to_view(row: Job) -> JobView:
    return JobView(
        id=row.id,
        type=row.type,
        input_payload=row.input_payload,
        idempotency_key=row.idempotency_key,
        status=row.status,
        attempt=row.attempt,
        owner_token=row.owner_token,
        lease_expires_at=row.lease_expires_at,
        heartbeat_at=row.heartbeat_at,
        active_stage=row.active_stage,
        error_code=row.error_code,
        error_message=row.error_message,
        cancel_requested=bool(row.cancel_requested),
        input_hash=row.input_hash,
        next_run_at=row.next_run_at,
        payload_summary=row.payload_summary,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class OwnershipLost(Exception):
    """调用方拿着过期 token 试图推进作业。"""


# --------------------------------------------------------------- 主体
class JobStore:
    """作业状态的唯一写入口。"""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        clock: Clock | None = None,
        lease_seconds: int = LEASE_SECONDS,
        heartbeat_seconds: int = HEARTBEAT_SECONDS,
        scan_seconds: int = SCAN_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self.clock = clock or SystemClock()
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.scan_seconds = scan_seconds

    # ----------------------------------------------------------- 读
    def get(self, job_id: str) -> JobView | None:
        with self._session_factory() as s:
            row = s.get(Job, job_id)
            return _to_view(row) if row else None

    def list_jobs(self, *, limit: int = 50, offset: int = 0,
                  status: str | None = None) -> list[JobView]:
        stmt = sa.select(Job).order_by(Job.created_at.desc(), Job.id.desc())
        if status:
            stmt = stmt.where(Job.status == status)
        stmt = stmt.limit(limit).offset(offset)
        with self._session_factory() as s:
            return [_to_view(r) for r in s.execute(stmt).scalars()]

    def next_queued(self, job_type: str) -> str | None:
        """取该类型最早入队的一条待办作业（FIFO）。"""
        with self._session_factory() as s:
            return s.execute(
                sa.select(Job.id)
                .where(Job.type == job_type, Job.status == JobStatus.QUEUED)
                .order_by(Job.created_at, Job.id)
                .limit(1)
            ).scalar_one_or_none()

    def counts_by_status(self) -> dict[str, int]:
        with self._session_factory() as s:
            rows = s.execute(
                sa.select(Job.status, sa.func.count()).group_by(Job.status)
            ).all()
            return {status: count for status, count in rows}

    def stages(self, job_id: str) -> list[StageView]:
        with self._session_factory() as s:
            rows = s.execute(
                sa.select(JobStage).where(JobStage.job_id == job_id).order_by(JobStage.id)
            ).scalars()
            return [
                StageView(r.id, r.job_id, r.stage_name, r.input_hash, r.status,
                          r.attempt, r.started_at, r.finished_at, r.error)
                for r in rows
            ]

    def stage_artifacts(self, job_id: str, stage_name: str,
                        input_hash: str) -> list[ArtifactView]:
        """只返回该阶段版本 **已提交** 的产物。

        归属关系取自阶段记录的清单，因此同一阶段名的不同输入版本不会互相污染；
        ``commit_state != COMMITTED`` 的临时文件永远不在此列。
        """
        with self._session_factory() as s:
            stage = self._find_stage(s, job_id, stage_name, input_hash)
            if stage is None:
                return []
            ids = list((stage.artifact_manifest or {}).get("artifact_ids") or [])
            if not ids:
                return []
            rows = s.execute(
                sa.select(JobArtifact)
                .where(JobArtifact.id.in_(ids),
                       JobArtifact.commit_state == ARTIFACT_COMMITTED)
                .order_by(JobArtifact.id)
            ).scalars()
            return [
                ArtifactView(r.id, r.job_id, r.stage_name, r.path_relative_to_data_root,
                             r.sha256, r.size, r.media_type, r.producer_version,
                             r.commit_state, r.committed_at)
                for r in rows
            ]

    def latest_stage(self, job_id: str, stage_name: str) -> StageView | None:
        """该阶段最近一次提交的记录（按自增 id 判定先后，不依赖时间戳精度）。"""
        with self._session_factory() as s:
            row = s.execute(
                sa.select(JobStage)
                .where(JobStage.job_id == job_id, JobStage.stage_name == stage_name)
                .order_by(JobStage.id.desc()).limit(1)
            ).scalar_one_or_none()
            if row is None:
                return None
            return StageView(row.id, row.job_id, row.stage_name, row.input_hash,
                             row.status, row.attempt, row.started_at, row.finished_at,
                             row.error)

    def stage_is_current(self, job_id: str, stage_name: str, input_hash: str) -> bool:
        latest = self.latest_stage(job_id, stage_name)
        return bool(latest and latest.input_hash == input_hash)

    def check_stale(self, job_id: str, stage_name: str, input_hash: str) -> bool:
        """输入版本相对最近一次已提交阶段是否已变化。

        变化即视为陈旧输入：不得沿用旧批准继续渲染（T35）。
        """
        latest = self.latest_stage(job_id, stage_name)
        if latest is None:
            return False
        return latest.input_hash != input_hash

    # ----------------------------------------------------------- 写
    def create(self, job_type: str, input_payload: Any = None, *,
               idempotency_key: str | None = None,
               retry_of: str | None = None,
               active_stage: str | None = None) -> str:
        """新建作业；``(type, idempotency_key)`` 相同则复用既有作业。"""
        now = self.clock.now()
        input_hash = _canonical_hash(input_payload)

        with self._session_factory() as s:
            if idempotency_key:
                existing = s.execute(
                    sa.select(Job.id).where(Job.type == job_type,
                                            Job.idempotency_key == idempotency_key)
                ).scalar_one_or_none()
                if existing:
                    return existing

            job_id = str(uuid.uuid4())
            s.add(Job(
                id=job_id, type=job_type, input_payload=input_payload,
                input_hash=input_hash, idempotency_key=idempotency_key,
                retry_of=retry_of, status=JobStatus.QUEUED,
                active_stage=active_stage, attempt=0,
                cancel_requested=False, created_at=now, updated_at=now,
            ))
            s.commit()
            return job_id

    def find_by_key(self, job_type: str, idempotency_key: str) -> str | None:
        """按 `(type, idempotency_key)` 找既有作业；找不到返回 `None`。

        **只读**，存在的理由只有一条：让调用方能如实区分"这次新建了一条作业"
        还是"这次复用了旧的那条"。`create()` 两种情况都只返回一个 id，
        靠它是分不出来的 —— 而那正是"接口说新建、其实返回了旧作业"的成因
        （实测：跨参考视频撞键时，接口回 `reused: false` + 一个**别人家的**
        已成功作业号，调用方轮询拿到的结果是另一条视频的）。
        """
        with self._session_factory() as s:
            return s.execute(
                sa.select(Job.id).where(Job.type == job_type,
                                        Job.idempotency_key == idempotency_key)
            ).scalar_one_or_none()

    def claim(self, job_id: str, owner_token: str) -> bool:
        """以租约认领作业。只接受 QUEUED，避免抢占有效租约。"""
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.QUEUED)
                .values(status=JobStatus.RUNNING,
                        owner_token=owner_token,
                        heartbeat_at=now,
                        lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                        next_run_at=None,
                        updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def heartbeat(self, job_id: str, owner_token: str) -> bool:
        """续租。租约已过期则拒绝 —— 过期后该 worker 已失去推进权。"""
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id,
                       Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING,
                       Job.lease_expires_at > now)
                .values(heartbeat_at=now,
                        lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                        updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def _owns(self, s: Any, job_id: str, owner_token: str, now: datetime) -> bool:
        row = s.get(Job, job_id)
        if row is None:
            return False
        return (
            row.status == JobStatus.RUNNING
            and row.owner_token == owner_token
            and row.lease_expires_at is not None
            and row.lease_expires_at > now
        )

    def commit_stage(self, job_id: str, owner_token: str, stage_name: str,
                     input_hash: str,
                     artifacts: Sequence[dict[str, Any]],
                     *, producer_version: str = "") -> StageCommitResult:
        """原子提交阶段产物。

        所有权校验与写入在同一事务内：先以条件更新"触碰"作业行，rowcount=0 即
        表示失去所有权，此时 **不写任何产物**。
        """
        now = self.clock.now()
        with self._session_factory() as s:
            touch = s.execute(
                sa.update(Job)
                .where(Job.id == job_id,
                       Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING,
                       Job.lease_expires_at > now)
                .values(updated_at=now)
            )
            if touch.rowcount != 1:
                s.rollback()
                return StageCommitResult(accepted=False, reason="LOST_OWNERSHIP")

            existing = self._find_stage(s, job_id, stage_name, input_hash)
            if existing is not None and existing.status == STAGE_DONE:
                # 幂等：只有已完成的阶段才可复用；RUNNING/FAILED 记录必须被本次提交覆盖，
                # 否则"登记开始 → 提交"的正常流程会误判为已完成而丢掉产物。
                s.commit()
                return StageCommitResult(accepted=True, reason="REUSED",
                                         reused=True, stage_id=existing.id)

            if existing is not None:
                stage = existing
                stage.status = STAGE_DONE
                stage.started_at = stage.started_at or now
                stage.finished_at = now
                stage.attempt = (stage.attempt or 0) + 1
            else:
                stage = JobStage(
                    job_id=job_id, stage_name=stage_name, input_hash=input_hash,
                    status=STAGE_DONE, attempt=1,
                    started_at=now, finished_at=now,
                )
                s.add(stage)
            s.flush()

            written: list[JobArtifact] = []
            for spec in artifacts:
                artifact = JobArtifact(
                    job_id=job_id, stage_name=stage_name,
                    temp_path=spec.get("temp_path"),
                    path_relative_to_data_root=spec["path_relative_to_data_root"],
                    sha256=spec["sha256"], size=int(spec.get("size", 0)),
                    media_type=spec.get("media_type", ""),
                    producer_version=spec.get("producer_version", producer_version),
                    commit_state=ARTIFACT_COMMITTED, created_at=now, committed_at=now,
                )
                s.add(artifact)
                written.append(artifact)
            s.flush()

            # 阶段清单记录产物 id，作为产物归属的唯一依据
            stage.artifact_manifest = {
                "artifact_ids": [a.id for a in written],
                "paths": [a.path_relative_to_data_root for a in written],
                "sha256": [a.sha256 for a in written],
            }

            s.execute(sa.update(Job).where(Job.id == job_id)
                      .values(active_stage=stage_name, updated_at=now))
            s.commit()
            return StageCommitResult(accepted=True, reason="COMMITTED", stage_id=stage.id)

    def begin_stage(self, job_id: str, owner_token: str, stage_name: str,
                    input_hash: str) -> bool:
        """登记阶段开始（不产生产物），用于崩溃后判断是否需要重做。"""
        now = self.clock.now()
        with self._session_factory() as s:
            touch = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING, Job.lease_expires_at > now)
                .values(active_stage=stage_name, updated_at=now)
            )
            if touch.rowcount != 1:
                s.rollback()
                return False
            if self._find_stage(s, job_id, stage_name, input_hash) is None:
                s.add(JobStage(job_id=job_id, stage_name=stage_name, input_hash=input_hash,
                               status=STAGE_RUNNING, attempt=1, started_at=now))
            s.commit()
            return True

    def fail_stage(self, job_id: str, stage_name: str, input_hash: str,
                   error: str) -> None:
        """标记阶段失败（保留记录，供诊断与重做判定）。"""
        with self._session_factory() as s:
            s.execute(
                sa.update(JobStage)
                .where(JobStage.job_id == job_id, JobStage.stage_name == stage_name,
                       JobStage.input_hash == input_hash)
                .values(status=STAGE_FAILED, error=error[:512], finished_at=self.clock.now())
            )
            s.commit()

    def mark_succeeded(self, job_id: str, owner_token: str) -> bool:
        """完成作业。取消已确认时 rowcount=0 → 不得改写为成功。"""
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING,
                       Job.cancel_requested.is_(False),
                       Job.lease_expires_at > now)
                .values(status=JobStatus.SUCCEEDED, owner_token=None,
                        lease_expires_at=None, updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def mark_partial(self, job_id: str, owner_token: str, error_code: str,
                     error_message: str) -> bool:
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING)
                .values(status=JobStatus.PARTIAL, owner_token=None,
                        lease_expires_at=None, error_code=error_code,
                        error_message=error_message[:512], updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def mark_waiting_input(self, job_id: str, owner_token: str, error_code: str,
                           error_message: str) -> bool:
        """进入待人工处理：释放所有权，避免被自动重试路径再次捡起。"""
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING)
                .values(status=JobStatus.WAITING_INPUT, owner_token=None,
                        lease_expires_at=None, cancel_requested=False,
                        error_code=error_code, error_message=error_message[:512],
                        updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def record_failure(self, job_id: str, owner_token: str, error_code: str,
                       error_message: str, *,
                       retry_after_seconds: int | None = None) -> FailureDecision:
        """按契约 §12 决定"重试还是交人工"。无所有权时不改状态。"""
        now = self.clock.now()
        with self._session_factory() as s:
            row = s.get(Job, job_id)
            if row is None or not self._owns(s, job_id, owner_token, now):
                return FailureDecision(accepted=False,
                                       next_status=row.status if row else JobStatus.FAILED,
                                       reason="LOST_OWNERSHIP")

            policy = classify(error_code)
            attempt = row.attempt + 1

            if not policy.auto_retry:
                s.execute(
                    sa.update(Job).where(Job.id == job_id)
                    .values(status=JobStatus.WAITING_INPUT, owner_token=None,
                            lease_expires_at=None, attempt=attempt,
                            error_code=error_code, error_message=error_message[:512],
                            updated_at=now)
                )
                s.commit()
                return FailureDecision(accepted=True, next_status=JobStatus.WAITING_INPUT,
                                       retry_at=None)

            delay = retry_after_seconds if retry_after_seconds is not None \
                else policy.delay_for(attempt)

            if delay is None:
                s.execute(
                    sa.update(Job).where(Job.id == job_id)
                    .values(status=JobStatus.FAILED, owner_token=None,
                            lease_expires_at=None, attempt=attempt,
                            error_code=error_code, error_message=error_message[:512],
                            updated_at=now)
                )
                s.commit()
                return FailureDecision(accepted=True, next_status=JobStatus.FAILED,
                                       retry_at=None)

            retry_at = now + timedelta(seconds=delay)
            s.execute(
                sa.update(Job).where(Job.id == job_id)
                .values(status=JobStatus.RETRY_WAIT, owner_token=None,
                        lease_expires_at=None, attempt=attempt,
                        error_code=error_code, error_message=error_message[:512],
                        next_run_at=retry_at, updated_at=now)
            )
            s.commit()
            return FailureDecision(accepted=True, next_status=JobStatus.RETRY_WAIT,
                                   retry_at=retry_at)

    def record_summary(self, job_id: str, owner_token: str,
                       summary: Mapping[str, Any]) -> bool:
        """写入作业的**自述摘要**（须持租约）。

        为什么需要它：作业真正的产物是**数据库行**（`breakdown_versions` /
        `evidence_items`），不是文件。没有自述的话，界面拿到的只有"成功"两个字，
        还得自己反查"到底产出了哪一版、多少段" —— 而"反查最新一版"是错的
        （同一条参考视频会有多版，最新那版未必是这条作业产的）。

        **必须持租约写**，理由与 `commit_stage` 完全相同：失去所有权的旧 worker
        不得改写作业的自述 —— 否则一个被收割的进程可以在新进程跑完之后，
        再把自己的（过期）结论盖上去。

        写的是 ``payload_summary`` 列（此前无人写过）。它**不参与**任何判据：
        幂等看 `input_hash`，重试看 `attempt`，产物看 `job_stages`/`job_artifacts`。
        纯展示用，所以这里不做结构校验。
        """
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id,
                       Job.owner_token == owner_token,
                       Job.status == JobStatus.RUNNING,
                       Job.lease_expires_at > now)
                .values(payload_summary=dict(summary), updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def promote_due_retries(self) -> list[str]:
        """到期的 RETRY_WAIT 回到 QUEUED；未到期保持不动。"""
        now = self.clock.now()
        with self._session_factory() as s:
            rows = s.execute(
                sa.select(Job.id).where(Job.status == JobStatus.RETRY_WAIT,
                                        Job.next_run_at <= now)
            ).scalars().all()
            if rows:
                s.execute(
                    sa.update(Job).where(Job.id.in_(rows))
                    .values(status=JobStatus.QUEUED, next_run_at=None, updated_at=now)
                )
                s.commit()
            return list(rows)

    # ----------------------------------------------------------- 取消
    def request_cancel(self, job_id: str) -> str | None:
        """排队中直接取消；运行中转为"已请求取消"，等进程结束后再落终态。"""
        now = self.clock.now()
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.QUEUED)
                .values(status=JobStatus.CANCELLED, cancel_requested=True,
                        owner_token=None, lease_expires_at=None, updated_at=now)
            )
            if res.rowcount == 1:
                s.commit()
                return JobStatus.CANCELLED

            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.RUNNING)
                .values(status=JobStatus.CANCEL_REQUESTED, cancel_requested=True,
                        updated_at=now)
            )
            s.commit()
            if res.rowcount == 1:
                return JobStatus.CANCEL_REQUESTED

            row = s.get(Job, job_id)
            return row.status if row else None

    def finalise_cancel(self, job_id: str, owner_token: str | None = None) -> bool:
        """进程已退出后落取消终态。允许 worker 自行确认，也允许监督者代确认。"""
        now = self.clock.now()
        conds = [Job.id == job_id, Job.status == JobStatus.CANCEL_REQUESTED]
        if owner_token is not None:
            conds.append(Job.owner_token == owner_token)
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job).where(*conds)
                .values(status=JobStatus.CANCELLED, owner_token=None,
                        lease_expires_at=None, updated_at=now)
            )
            s.commit()
            return res.rowcount == 1

    def is_cancel_requested(self, job_id: str) -> bool:
        job = self.get(job_id)
        return bool(job and (job.cancel_requested
                             or job.status == JobStatus.CANCEL_REQUESTED))

    # ----------------------------------------------------------- 崩溃收割
    def reap_expired(self) -> list[str]:
        """租约过期的 RUNNING 作业 → INTERRUPTED 并释放所有权。

        只收割 ``RUNNING``：已请求取消的作业归取消流程处理，混进来会把它
        变成"可恢复"，从而绕过用户的取消意图。
        """
        now = self.clock.now()
        with self._session_factory() as s:
            rows = s.execute(
                sa.select(Job.id).where(Job.status == JobStatus.RUNNING,
                                        Job.lease_expires_at.is_not(None),
                                        Job.lease_expires_at <= now)
            ).scalars().all()
            if rows:
                s.execute(
                    sa.update(Job).where(Job.id.in_(rows))
                    .values(status=JobStatus.INTERRUPTED, owner_token=None,
                            lease_expires_at=None, updated_at=now)
                )
                s.commit()
            return list(rows)

    def recover_interrupted(self, job_id: str, *, resumable: bool,
                            error_code: str | None = None,
                            error_message: str | None = None) -> str | None:
        """中断作业的下一步：可幂等恢复则回到队列，否则交人工。

        判据来自调用方：阶段可幂等重跑 → resumable；外部副作用已发出但结果
        未知、或旧渲染无检查点 → 不可恢复，必须人工核对。
        """
        now = self.clock.now()
        if resumable:
            values = dict(status=JobStatus.QUEUED, owner_token=None,
                          lease_expires_at=None, updated_at=now)
        else:
            values = dict(status=JobStatus.WAITING_INPUT, owner_token=None,
                          lease_expires_at=None,
                          error_code=error_code or "EXTERNAL_RESULT_UNKNOWN",
                          error_message=(error_message or "")[:512], updated_at=now)
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.INTERRUPTED)
                .values(**values)
            )
            s.commit()
            return values["status"] if res.rowcount == 1 else None

    def list_interrupted(self, job_type: str | None = None) -> list[str]:
        """处于 ``INTERRUPTED`` 的作业 id（最旧在前）。

        ⚠️ ``INTERRUPTED`` 是一个**过渡态**，不是一个可以长期停留的状态：
        ``recover_interrupted()`` 负责把它送到 ``QUEUED``（可幂等重跑）或
        ``WAITING_INPUT``（交人工）。**留在那里就等于进了死胡同** ——
        ``next_queued()`` 只认 ``QUEUED``，而 UI 的 ``available_actions``
        对 ``INTERRUPTED`` 也是空的（既不能取消也不能重试），用户看不到任何出路。

        存在的理由：产生 ``INTERRUPTED`` 的路径**不止一条**（启动收割、运行期收割、
        handler 自己发现丢租约），只跟着其中一条做复原，另外两条就会滞留下来。
        以"扫库里全部"为准既覆盖全部路径、又天然幂等。
        """
        with self._session_factory() as s:
            stmt = sa.select(Job.id).where(Job.status == JobStatus.INTERRUPTED)
            if job_type is not None:
                stmt = stmt.where(Job.type == job_type)
            return list(s.execute(
                stmt.order_by(Job.created_at, Job.id)).scalars().all())

    # ----------------------------------------------------------- 人工放行
    def requeue_waiting_input(self, job_id: str, *, input_payload: Any = None) -> bool:
        """人工处理后放回队列；可同时替换输入（随后重新校验输入哈希）。"""
        now = self.clock.now()
        values: dict[str, Any] = dict(status=JobStatus.QUEUED, owner_token=None,
                                      lease_expires_at=None, error_code=None,
                                      error_message=None, updated_at=now)
        if input_payload is not None:
            values["input_payload"] = input_payload
            values["input_hash"] = _canonical_hash(input_payload)
        with self._session_factory() as s:
            res = s.execute(
                sa.update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.WAITING_INPUT)
                .values(**values)
            )
            s.commit()
            return res.rowcount == 1

    def requeue_failed(self, job_id: str, *, new_idempotency_key: str | None = None
                       ) -> bool:
        """失败重试：清空尝试计数，可换新幂等键以允许一次真实重跑。"""
        now = self.clock.now()
        with self._session_factory() as s:
            row = s.get(Job, job_id)
            if row is None or row.status != JobStatus.FAILED:
                return False
            row.status = JobStatus.QUEUED
            row.attempt = 0
            row.owner_token = None
            row.lease_expires_at = None
            row.error_code = None
            row.error_message = None
            row.next_run_at = None
            row.updated_at = now
            if new_idempotency_key is not None:
                row.idempotency_key = new_idempotency_key
            s.commit()
            return True

    # ----------------------------------------------------------- 内部
    @staticmethod
    def _find_stage(s: Any, job_id: str, stage_name: str,
                    input_hash: str) -> JobStage | None:
        return s.execute(
            sa.select(JobStage).where(JobStage.job_id == job_id,
                                      JobStage.stage_name == stage_name,
                                      JobStage.input_hash == input_hash)
        ).scalar_one_or_none()


__all__ = [
    "HEARTBEAT_SECONDS",
    "LEASE_SECONDS",
    "SCAN_SECONDS",
    "ARTIFACT_COMMITTED",
    "ARTIFACT_PENDING",
    "JobStatus",
    "JobStore",
    "JobView",
    "StageView",
    "ArtifactView",
    "StageCommitResult",
    "FailureDecision",
    "OwnershipLost",
]
