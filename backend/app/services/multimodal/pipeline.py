"""拆解链路的可复用执行体：ffprobe → 场景切分 → 转写 → 视觉观测 → 时间线 → 落库。

为什么要单独成模块（而不是留在 `api/multimodal.py` 里）：
这段逻辑有两个调用方，而且它们的**失败语义不同**：

* 作业中心 handler（`services/job_handlers.py`）—— 失败要由 `JobStore` 按错误分类
  决定"退避重试"还是"交人工"，所以异常要能被识别成 `JobFailure`；
* 早期那版 `task_queue` 包装 —— 失败只是把任务行标失败。

把链路写在 `api/` 里，service 层的 handler 就得**反向 import api 层**。
`on_progress` 是**注入**的回调而不是直接写库：链路本身不该知道"进度写哪张表"
（作业中心写 `jobs`，旧任务队列写 `tasks`），也不该知道"要不要心跳"。

⚠️ **进度不编造百分比**。作业中心明确声明进度为 `unknown`（见 `api/jobs.py`），
所以 handler 传进来的回调只用来续租约，不会把 10/85 这类数字当真实进度对外报。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from ... import config
from ...database import SessionLocal
from . import store, timeline

#: 进度回调：``(percent, message)``。``percent`` 只用于本地日志/心跳节奏，不作对外承诺。
ProgressCallback = Callable[[int, str], None]


def frames_dir(reference_id: str) -> Path:
    """取样帧的落盘目录（`evidence_items.artifact_id` 指向这里）。

    按 `reference_id[:8]` 分目录：同一台机器上跑不同参考视频时帧不会互相覆盖，
    且目录名短、便于人工去翻（这是给**人**看的目录，不是内部缓存）。
    """
    d = Path(config.DATA_DIR) / "frames" / reference_id[:8]
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_breakdown(
    *,
    reference_id: str,
    media_path: str,
    media_sha256: str,
    input_version: int,
    spoken_overrides: Mapping[int, str] | None = None,
    with_vision: bool = True,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """跑完一次拆解并落库，返回结果摘要（**不含任何本机路径**）。

    返回值会被写进作业的自述摘要，所以里面只放"结果"，不放路径或指纹原料。
    """
    def progress(percent: int, message: str) -> None:
        if on_progress is not None:
            on_progress(percent, message)

    progress(10, "拆解中：媒体 → 场景 → 转写 → 观测")
    breakdown = timeline.build_breakdown(
        reference_id=reference_id, media_path=media_path, media_sha256=media_sha256,
        input_version=int(input_version),
        spoken_overrides={int(k): v for k, v in (spoken_overrides or {}).items()},
        with_vision=bool(with_vision), frames_dir=frames_dir(reference_id))

    progress(85, "落库中")
    with SessionLocal() as db:
        store.save_evidence(db, reference_id, breakdown.evidence)
        row, created = store.save_breakdown(
            db, breakdown,
            revision_reason=("人工修正口播后重新拆解" if spoken_overrides else None))
        db.commit()
        return {
            "breakdown_id": row.id, "version": row.version, "created": created,
            "status": row.status, "segments": len(breakdown.segments),
            "evidence": len(breakdown.evidence),
            "transcript_status": breakdown.transcript_status,
            "vision_status": breakdown.vision_status,
            "input_hash": breakdown.input_hash,
        }


__all__ = ["ProgressCallback", "frames_dir", "run_breakdown"]
