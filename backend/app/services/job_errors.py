"""契约 §12 错误分类与用户动作。单一权威表。

设计要点：

1. **未登记的错误一律按"需人工"处理** —— 默认不可自动重试。外部付费/写副作用
   类调用最怕无限重试，宁可多要一次人工确认。
2. **自动重试只给两类**：来源繁忙/网络超时（最多 3 次，退避 2/5/15 秒），
   以及模型返回非法 JSON（最多 1 次结构修复，计预算）。
3. ``ui_action`` 是给页面直接显示的文案依据，不是日志。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    """一类错误的自动重试策略。"""

    auto_retry: bool
    ui_action: str
    max_attempts: int = 0
    backoff_seconds: tuple[int, ...] = ()

    def delay_for(self, attempt: int) -> int | None:
        """第 ``attempt`` 次失败后应等待的秒数；预算耗尽返回 None。

        ``attempt`` 从 1 开始计数。
        """
        if not self.auto_retry or attempt < 1:
            return None
        if attempt > self.max_attempts:
            return None
        index = attempt - 1
        if index >= len(self.backoff_seconds):
            return self.backoff_seconds[-1] if self.backoff_seconds else None
        return self.backoff_seconds[index]


@dataclass(frozen=True)
class RetryDecision:
    """``classify`` 的返回值快照。"""

    code: str
    auto_retry: bool
    ui_action: str
    max_attempts: int = 0
    backoff_seconds: tuple[int, ...] = ()

    def delay_for(self, attempt: int) -> int | None:
        return RetryPolicy(
            auto_retry=self.auto_retry,
            ui_action=self.ui_action,
            max_attempts=self.max_attempts,
            backoff_seconds=self.backoff_seconds,
        ).delay_for(attempt)


_TRANSIENT = RetryPolicy(
    auto_retry=True,
    ui_action="显示倒计时，可取消",
    max_attempts=3,
    backoff_seconds=(2, 5, 15),
)

_MODEL_REPAIR = RetryPolicy(
    auto_retry=True,
    ui_action="最多一次结构修复，仍失败则原输出留档待复核",
    max_attempts=1,
    backoff_seconds=(5,),
)


RETRY_POLICY: dict[str, RetryPolicy] = {
    # --- 有限重试
    "SOURCE_BUSY": _TRANSIENT,
    "NETWORK_TIMEOUT": _TRANSIENT,
    "MODEL_OUTPUT_INVALID": _MODEL_REPAIR,
    # --- 交还人工：来源与鉴权
    "SOURCE_UNAVAILABLE": RetryPolicy(False, "修复路径/正常登录后重试"),
    "AUTH_REQUIRED": RetryPolicy(False, "正常登录后重试"),
    "ACCESS_LIMITED": RetryPolicy(False, "暂停来源，其他来源继续"),
    "SCHEMA_MISMATCH": RetryPolicy(False, "导出诊断，升级适配器"),
    "SCHEMA_CHANGED": RetryPolicy(False, "导出诊断，升级适配器"),
    "UNKNOWN_EMPTY": RetryPolicy(False, "展示未确认空结果，运行健康对照或换查询"),
    # --- 交还人工：选品与事实
    "PRODUCT_RETRACTED": RetryPolicy(False, "去选品流程核对"),
    "PRODUCT_NOT_APPROVED": RetryPolicy(False, "去选品流程核对"),
    "FACT_UNVERIFIED": RetryPolicy(False, "确认事实后重新批准计划"),
    "STALE_INPUT": RetryPolicy(False, "确认事实或重新批准计划"),
    # --- 交还人工：素材与画面
    "ASSET_IDENTITY_UNKNOWN": RetryPolicy(False, "确认身份或按清单补拍"),
    "MISSING_REQUIRED_SHOT": RetryPolicy(False, "确认身份或按清单补拍"),
    # --- 交还人工：资源与质量
    "DISK_LOW": RetryPolicy(False, "清理可重建缓存或重新定位文件"),
    "MEDIA_MISSING": RetryPolicy(False, "清理可重建缓存或重新定位文件"),
    "QUALITY_FAILED": RetryPolicy(False, "看具体问题并重新生成计划"),
    # --- 交还人工：指标口径
    "METRIC_MAPPING_AMBIGUOUS": RetryPolicy(False, "人工映射与口径确认"),
    "METRIC_DEFINITION_CONFLICT": RetryPolicy(False, "人工映射与口径确认"),
    # --- 交还人工：外部副作用不确定
    "EXTERNAL_RESULT_UNKNOWN": RetryPolicy(False, "核对外部调用结果再决定重试"),
}

ALL_CODES = frozenset(RETRY_POLICY)

_UNKNOWN_POLICY = RetryPolicy(
    auto_retry=False,
    ui_action="未登记错误，保留现场并交人工判断",
)


def classify(code: str | None) -> RetryDecision:
    """把错误码映射为决策；未登记的码按"需人工"处理。"""
    key = code or ""
    policy = RETRY_POLICY.get(key, _UNKNOWN_POLICY)
    return RetryDecision(
        code=key,
        auto_retry=policy.auto_retry,
        ui_action=policy.ui_action,
        max_attempts=policy.max_attempts,
        backoff_seconds=policy.backoff_seconds,
    )


def is_retryable(code: str | None) -> bool:
    return classify(code).auto_retry


__all__ = [
    "ALL_CODES",
    "RETRY_POLICY",
    "RetryPolicy",
    "RetryDecision",
    "classify",
    "is_retryable",
]
