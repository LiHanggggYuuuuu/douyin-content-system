"""``DiscoveryProvider`` 协议与轮预算守卫（实施手册 §7 P3.1；验收 T10–T13）。

本模块定义**接口与预算**，不含任何具体平台代码。真实适配器（``douyin.py``）
与测试用的夹具适配器实现同一组方法。

三条容易做错、已被验收用例钉住的规则
-----------------------------------
1. **声明 ≠ 实测**（T10）：provider 在代码里"声称"自己有哪些能力，只是
   声明；能力矩阵必须由**真实调用**得出。README 或代码里的能力表**不能**
   替代实测 —— 因此 :class:`CapabilityHealth` 要求 ``last_verified_at``，
   而 :func:`auto_discovery_available` 只在**至少一个能力被真实样本验证过**
   时才返回真。
2. **先查预算再动手**（P3.1）：每轮最多 10 个查询、每查询最多 30 个样本，
   且要能中途取消。预算检查必须发生在**发起请求之前**，否则"超限"会表现成
   "多跑了一次"。
3. **游标不前进就停**：契约 §5 要求"游标不前进或达预算时停止并记录
   ``stop_reason``"。不检查会出现死循环式翻页。

游标停滞的判据是"新游标 == 旧游标"，而不是"新游标为空" —— 空游标是
"没有下一页"的正常结束，两者是不同的收尾原因。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .contracts import (
    COLLECTION_CAPABILITIES,
    CapabilityHealth,
    DiscoveryCapability,
    DiscoveryItem,
    DiscoveryPage,
    DiscoveryStatus,
    MediaResult,
    ReferenceDetail,
)
from .quota import MAX_QUERIES, PER_QUERY_LIMIT

#: 停止原因（契约 §5 的 ``stop_reason``）
STOP_BUDGET = "BUDGET_EXHAUSTED"
STOP_CURSOR_STALL = "CURSOR_STALL"
STOP_NO_MORE = "NO_MORE_PAGES"
STOP_CANCELLED = "CANCELLED"
STOP_ERROR = "ERROR"

#: 合法停止原因白名单：出现新值说明有人偷偷加了收尾路径
LEGAL_STOP_REASONS: frozenset[str] = frozenset(
    {STOP_BUDGET, STOP_CURSOR_STALL, STOP_NO_MORE, STOP_CANCELLED, STOP_ERROR}
)


class StopReasons:
    """收尾原因的命名空间。

    单独给一个类而不是让调用方各自写字符串：收尾原因会被写进报告与数据库，
    拼错一个字母就会变成一个新的"未知原因"，而且不会有任何报错。
    """

    BUDGET = STOP_BUDGET
    CURSOR_STALL = STOP_CURSOR_STALL
    NO_MORE = STOP_NO_MORE
    CANCELLED = STOP_CANCELLED
    ERROR = STOP_ERROR


class BudgetExhausted(RuntimeError):
    """轮预算已用尽。调用方应据此收尾，而不是继续发起请求。"""


@dataclass
class RoundBudget:
    """一轮发现的预算与取消开关。

    预算是**资源护栏**而非目标：不是为了"用满 10 个查询"，而是为了在异常情况下
    有确定的上界。因此 :meth:`reserve_query` 只回答"还能不能跑"。
    """

    max_queries: int = MAX_QUERIES
    per_query_limit: int = PER_QUERY_LIMIT
    queries_used: int = 0
    samples_seen: int = 0
    cancelled: bool = False
    cancel_reason: str | None = None

    def __post_init__(self) -> None:
        if self.max_queries <= 0:
            raise ValueError("max_queries 必须为正")
        if self.per_query_limit <= 0:
            raise ValueError("per_query_limit 必须为正")

    @property
    def queries_left(self) -> int:
        return max(0, self.max_queries - self.queries_used)

    @property
    def exhausted(self) -> bool:
        return self.queries_used >= self.max_queries

    def cancel(self, reason: str) -> None:
        """请求中途取消（P3.1："先检查轮预算与取消"）。"""
        self.cancelled = True
        self.cancel_reason = reason

    def stop_reason(self) -> str | None:
        """当前该收尾的原因；``None`` 表示可以继续。"""
        if self.cancelled:
            return STOP_CANCELLED
        if self.exhausted:
            return STOP_BUDGET
        return None

    def reserve_query(self) -> int:
        """占用一个查询名额，返回该查询允许的样本上限。

        在**发起请求前**调用；预算用尽时抛 :class:`BudgetExhausted`，
        让调用方走收尾分支而不是继续打网络。
        """
        reason = self.stop_reason()
        if reason:
            raise BudgetExhausted(f"不可再发起查询：{reason}")
        self.queries_used += 1
        return self.per_query_limit

    def note_samples(self, n: int) -> None:
        """记录本次实际看到的样本数（含重复命中的条目）。"""
        self.samples_seen += max(0, int(n))

    def clamp_page(self, items: Sequence[DiscoveryItem]) -> list[DiscoveryItem]:
        """把一页结果裁剪到每查询上限。

        契约要求"每查询最多 30 个样本"：来源可能一次给 50 条，超出的部分
        必须截断并如实记录，而不是照单全收。
        """
        capped = list(items[: self.per_query_limit])
        self.note_samples(len(capped))
        return capped

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_queries": self.max_queries,
            "per_query_limit": self.per_query_limit,
            "queries_used": self.queries_used,
            "queries_left": self.queries_left,
            "samples_seen": self.samples_seen,
            "cancelled": self.cancelled,
            "cancel_reason": self.cancel_reason,
            "stop_reason": self.stop_reason(),
        }


def cursor_stalled(previous: str | None, current: str | None) -> bool:
    """游标是否停滞（契约 §5：游标不前进即停止）。

    注意 ``current is None`` **不算**停滞 —— 那是"没有下一页"，收尾原因是
    :data:`STOP_NO_MORE`。把两者混为一谈会掩盖真实的翻页故障。
    """
    if current is None:
        return False
    return previous is not None and current == previous


def stop_after_page(
    *,
    budget: RoundBudget,
    previous_cursor: str | None,
    page: DiscoveryPage,
) -> str | None:
    """给一页结果判定收尾原因，``None`` 表示可以继续翻页。"""
    budget_reason = budget.stop_reason()
    if budget_reason:
        return budget_reason
    if page.status is not DiscoveryStatus.OK:
        # 空/失败页不继续翻页：继续翻只会在同一个故障上重复消耗预算
        return STOP_ERROR
    if cursor_stalled(previous_cursor, page.next_cursor):
        return STOP_CURSOR_STALL
    if not page.has_more or page.next_cursor is None:
        return STOP_NO_MORE
    return None


@runtime_checkable
class DiscoveryProvider(Protocol):
    """来源适配器接口（契约 §5.5 的五个方法）。

    ``capabilities()`` 返回的是**声明**；真实可用性一律以 :class:`CapabilityHealth`
    为准（T10）。
    """

    #: 适配器标识（进每条记录的 ``provider`` 字段）
    name: str
    #: 适配器版本（T10 要求每项记录适配器版本）
    version: str

    def capabilities(self) -> Mapping[DiscoveryCapability, bool]:
        """声明本适配器**设计上**支持哪些能力。不是实测结论。"""

    def search(
        self,
        query: str,
        *,
        cursor: str | None = None,
        limit: int = PER_QUERY_LIMIT,
        sort: str | None = None,
        time_filter: str | None = None,
    ) -> DiscoveryPage:
        """关键词搜索。"""

    def list_author(
        self, author_id: str, *, cursor: str | None = None, since: str | None = None
    ) -> DiscoveryPage:
        """对标账号增量。"""

    def fetch_detail(self, platform_video_id: str) -> ReferenceDetail:
        """单条视频详情。"""

    def acquire_media(self, reference_id: str, output_dir: str) -> MediaResult:
        """获取可拆解的媒体文件。不支持时返回 ``state=UNSUPPORTED``。"""


# ------------------------------------------------------------------ 矩阵装配


@dataclass
class CapabilityMatrix:
    """四种采集能力的**独立**健康矩阵（T10："四种能力独立呈现"）。

    存在的意义就是**禁止**出现"搜索通了所以媒体也能下"这类推定：
    ``usable`` 只看该能力自己的状态，任何能力都不从别的能力推断。
    """

    provider: str
    provider_version: str
    health: dict[DiscoveryCapability, CapabilityHealth] = field(default_factory=dict)
    #: 声明（来自 ``capabilities()``），仅用于对照"声明与实测是否一致"
    declared: dict[DiscoveryCapability, bool] = field(default_factory=dict)

    def add(self, item: CapabilityHealth) -> None:
        cap = (
            item.capability
            if isinstance(item.capability, DiscoveryCapability)
            else DiscoveryCapability(item.capability)
        )
        self.health[cap] = item

    def get(self, capability: DiscoveryCapability) -> CapabilityHealth | None:
        return self.health.get(capability)

    @property
    def usable_capabilities(self) -> list[DiscoveryCapability]:
        return [c for c in COLLECTION_CAPABILITIES if (h := self.health.get(c)) and h.usable]

    def unprobed(self) -> list[DiscoveryCapability]:
        """尚未实测的能力。

        为什么要把"没测"单独列出来：矩阵里**缺失**一个能力是有歧义的 ——
        看不出是"不支持"还是"这轮没测"。UI 与报告必须能区分这两件事，
        否则一次被跳过的探测会被读成一次失败。
        """
        return [c for c in COLLECTION_CAPABILITIES if c not in self.health]

    def is_fixture_only(self) -> bool:
        """矩阵里所有条目都来自夹具（⇒ 不能用于宣布自动发现可用）。"""
        measured = [h for h in self.health.values()]
        return bool(measured) and all(h.is_fixture for h in measured)

    def declaration_mismatches(self) -> list[dict[str, str]]:
        """声明与实测不一致的项。

        **两个方向都要报**：声明支持但实测不可用（功能坏了），以及声明不支持
        但实测可用（声明过时）。只报前者会漏掉"其实能跑但被自己标注成不支持"
        的情况 —— 那正是会让人白白放弃可用能力的那种错。
        """
        out: list[dict[str, str]] = []
        for cap in COLLECTION_CAPABILITIES:
            declared = self.declared.get(cap)
            health = self.health.get(cap)
            if declared is None or health is None:
                continue
            if declared and not health.usable:
                out.append(
                    {
                        "capability": cap.value,
                        "declared": "supported",
                        "observed": health.status.value,
                        "kind": "DECLARED_BUT_UNUSABLE",
                        "note": health.failure_reason or "声明支持但实测不可用",
                    }
                )
            elif not declared and health.usable:
                out.append(
                    {
                        "capability": cap.value,
                        "declared": "unsupported",
                        "observed": health.status.value,
                        "kind": "UNDECLARED_BUT_USABLE",
                        "note": "声明不支持但实测可用 —— 声明已过时",
                    }
                )
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "provider_version": self.provider_version,
            "capabilities": {
                cap.value: (self.health[cap].as_dict() if cap in self.health else None)
                for cap in COLLECTION_CAPABILITIES
            },
            "declared": {
                cap.value: self.declared.get(cap) for cap in COLLECTION_CAPABILITIES
            },
            "usable": [c.value for c in self.usable_capabilities],
            "unprobed": [c.value for c in self.unprobed()],
            "declaration_mismatches": self.declaration_mismatches(),
            "auto_discovery_available": auto_discovery_available(self),
        }


def auto_discovery_available(matrix: CapabilityMatrix) -> bool:
    """能否宣布"自动发现可用"（T10 关卡明文条件）。

    条件比"有任一能力可用"严格：必须**至少一个能力被真实样本验证过**
    （``last_verified_at`` 非空、该次验证真的返回了样本，**且不是夹具**）。
    夹具跑通**不算** —— 这一点直接来自关卡原文"夹具只证明内部处理正确"。

    ⚠️ 这里一度只写了文档没写代码：``is_fixture`` 没有参与判定，于是"夹具
    通过"就能宣布可用 —— 恰好是关卡明文禁止的自证循环。现由
    ``test_fixture_samples_cannot_declare_auto_discovery_available`` 钉住。

    注意这里**不要求**全部四种能力可用：媒体下载被跨域拦时，搜索与详情
    仍可支撑自动发现。要求全绿会把一个可用系统判成不可用。
    """
    for cap in COLLECTION_CAPABILITIES:
        h = matrix.health.get(cap)
        if h is None:
            continue
        if h.is_fixture:
            # 夹具证据一律不作数，无论状态多好
            continue
        if not h.usable or h.last_verified_at is None:
            continue
        if cap is DiscoveryCapability.ACQUIRE_MEDIA:
            # 媒体能力的"可用"不能替代样本证据：它证明的是能下载，
            # 不证明"发现"环节能取到候选。发现样本必须来自采集类能力。
            continue
        return True
    return False
