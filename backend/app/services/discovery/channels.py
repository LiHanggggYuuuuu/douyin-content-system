"""来源通道注册、配置判定与降级（实施手册 §7 P3.1 / P3.2；验收 T12）。

本模块回答三个问题：

1. **哪些来源算"已接通"？** —— 判定规则是硬性的：对标账号必须同时有
   **有效账号 ID 或链接**才算已配置。只有名字（``Feu`` 这种）而没有 URL 的记录，
   是选品库里的人工主观备注，**不能**当成已接通来源。
2. **一个来源坏了会怎样？** —— 只有它自己退场，其余来源照跑。绝不因为
   搜索来源被限流就让整个发现任务失败。
3. **全都坏了怎么办？** —— 进入**明确的人工导入兜底**：保留待研究任务、
   说明导入方式、并**保持自动发现验收阻塞**（不能因为"人工能顶"就宣称自动
   发现可用）。

降级不是"静默降级"。每一次降级都要带 ``reason`` 与 ``next_step``，否则用户
看到的只是"没结果"，无法区分"市场没需求"和"通道坏了"。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from .contracts import (
    CHANNEL_HALT_STATUSES,
    CapabilityHealth,
    DiscoveryCapability,
    DiscoveryStatus,
    utcnow,
)


class ChannelKind(str, Enum):
    """来源通道的类型。"""

    SEARCH = "SEARCH"  # 关键词搜索
    AUTHOR = "AUTHOR"  # 对标账号订阅
    MANUAL_IMPORT = "MANUAL_IMPORT"  # 人工导入（永远是兜底通道）


#: 需要"有效账号 ID / 链接"才算已配置的通道类型
NEEDS_IDENTITY: frozenset[ChannelKind] = frozenset({ChannelKind.AUTHOR})


class ConfigState(str, Enum):
    """通道的配置状态（T12："账号只有名称无有效 ID/链接时明确未配置"）。"""

    CONFIGURED = "CONFIGURED"
    NOT_CONFIGURED = "NOT_CONFIGURED"  # 只有名称，没有可用 ID/链接
    DISABLED = "DISABLED"  # 人工停用


@dataclass
class SourceChannel:
    """一个来源通道。

    ``display_name`` 只是给人看的；**判定一律走 ``account_id`` / ``url``**，
    因为同名账号完全可能是两个不同的人。
    """

    channel_id: str
    kind: ChannelKind
    provider: str
    display_name: str | None = None
    #: 平台内有效账号 ID（契约要求的"有效账号 ID"）
    account_id: str | None = None
    url: str | None = None
    enabled: bool = True
    #: 人工维护时的备注（例如"选品表里只写了名字"）
    note: str | None = None
    #: 运行期诊断结果（由 :func:`apply_diagnosis` 写入）
    status: DiscoveryStatus | None = None
    failure_reason: str | None = None
    last_checked_at: Any = None

    # -------------------------------------------------------------- 配置判定

    @property
    def has_identity(self) -> bool:
        """是否有可用的平台内标识。

        只接受**非空白**的 ID 或链接；空串与全空白等同于没有。
        """
        return bool((self.account_id or "").strip()) or bool((self.url or "").strip())

    @property
    def config_state(self) -> ConfigState:
        if not self.enabled:
            return ConfigState.DISABLED
        if self.kind in NEEDS_IDENTITY and not self.has_identity:
            return ConfigState.NOT_CONFIGURED
        return ConfigState.CONFIGURED

    @property
    def halted(self) -> bool:
        """是否处于"需人工处理"的暂停状态（登录 / 受限 / 结构变化）。"""
        return self.status is not None and self.status in CHANNEL_HALT_STATUSES

    @property
    def runnable(self) -> bool:
        """当前能否发起调用。

        三条都要满足：已配置、未被诊断成暂停、诊断结果不是失败类。
        ``status is None`` 表示"还没诊断过"，此时按已配置处理（首次运行）。
        """
        if self.config_state is not ConfigState.CONFIGURED:
            return False
        if self.halted:
            return False
        return self.status not in {
            DiscoveryStatus.NETWORK_ERROR,
            DiscoveryStatus.SCHEMA_CHANGED,
            DiscoveryStatus.UNSUPPORTED,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "kind": self.kind.value,
            "provider": self.provider,
            "display_name": self.display_name,
            "account_id": self.account_id,
            "url": self.url,
            "config_state": self.config_state.value,
            "has_identity": self.has_identity,
            "runnable": self.runnable,
            "status": self.status.value if self.status else None,
            "failure_reason": self.failure_reason,
            "note": self.note,
        }


def channel_from_selection_row(row: Mapping[str, Any]) -> SourceChannel:
    """把选品库里的对标账号行转成通道。

    这条转换是 T12 的关键落点：选品里"只有名字、URL 为空"的记录**必须**变成
    ``NOT_CONFIGURED``。默认值全部取保守侧（``enabled=True`` 但身份为空 ⇒
    仍是未配置），避免"因为默认开着就当成能跑"。
    """
    return SourceChannel(
        channel_id=str(row.get("channel_id") or row.get("id") or "").strip(),
        kind=ChannelKind(str(row.get("kind") or "AUTHOR")),
        provider=str(row.get("provider") or "douyin"),
        display_name=(str(row["display_name"]).strip() if row.get("display_name") else None),
        account_id=(str(row["account_id"]).strip() if row.get("account_id") else None),
        url=(str(row["url"]).strip() if row.get("url") else None),
        enabled=bool(row.get("enabled", True)),
        note=(str(row["note"]).strip() if row.get("note") else None),
    )


def apply_diagnosis(
    channel: SourceChannel,
    *,
    status: DiscoveryStatus,
    reason: str | None = None,
    checked_at: Any = None,
) -> SourceChannel:
    """把一次调用的诊断结果写回通道（原地修改并返回，便于链式使用）。"""
    channel.status = status
    channel.failure_reason = reason
    channel.last_checked_at = checked_at or utcnow()
    return channel


# ------------------------------------------------------------------ 注册表


class DegradeMode(str, Enum):
    """本轮发现的运行模式。"""

    FULL = "FULL"  # 至少有一个自动来源可用
    MANUAL_ONLY = "MANUAL_ONLY"  # 自动来源全不可用 → 人工导入兜底


@dataclass
class DegradeDecision:
    """降级决策（T12："无可用来源时保留待研究任务并说明人工导入方式"）。"""

    mode: DegradeMode
    #: 人话解释：为什么降级（必填 —— 没有理由的降级等于静默失败）
    reason: str
    runnable_channels: list[str] = field(default_factory=list)
    failed_channels: list[str] = field(default_factory=list)
    #: 下一步该做什么（人工导入时必须写清方式）
    next_step: str | None = None
    #: 自动发现验收是否仍被阻塞 —— 降级时**恒为真**
    auto_discovery_blocked: bool = False
    #: 待研究任务是否保留（降级时**恒为真**，不得因为通道坏掉就丢任务）
    research_task_kept: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "runnable_channels": list(self.runnable_channels),
            "failed_channels": list(self.failed_channels),
            "reason": self.reason,
            "next_step": self.next_step,
            "auto_discovery_blocked": self.auto_discovery_blocked,
            "research_task_kept": self.research_task_kept,
        }


#: 人工导入的说明文案（T12 要求"说明人工导入方式"）
MANUAL_IMPORT_GUIDE = (
    "把本地合法参考视频放进本机导入目录，在该任务里选择「人工导入参考片」；"
    "导入后拆解、模板、拍摄单等后续环节可继续，但自动发现验收保持阻塞。"
)


@dataclass
class ChannelRegistry:
    """本轮可用的来源通道集合。"""

    channels: list[SourceChannel] = field(default_factory=list)

    def by_kind(self, kind: ChannelKind) -> list[SourceChannel]:
        return [c for c in self.channels if c.kind is kind]

    def runnable(self) -> list[SourceChannel]:
        """能发起调用的通道。

        人工导入通道**不在此列** —— 它不是自动来源，把它算进来会让
        "自动来源全挂"被误判成"还有来源可用"。
        """
        return [c for c in self.channels if c.kind is not ChannelKind.MANUAL_IMPORT and c.runnable]

    def not_configured(self) -> list[SourceChannel]:
        return [c for c in self.channels if c.config_state is ConfigState.NOT_CONFIGURED]

    def halted(self) -> list[SourceChannel]:
        return [c for c in self.channels if c.halted]

    def decide(self) -> DegradeDecision:
        """给出本轮降级决策。

        T12 的场景顺序正是这个函数要覆盖的：
        ① 停用搜索、保留对标 → ``FULL``（可用来源继续）；
        ② 两者都受限 → ``MANUAL_ONLY``（保留任务 + 说明导入方式）。
        """
        runnable = self.runnable()
        failed = [
            c
            for c in self.channels
            if c.kind is not ChannelKind.MANUAL_IMPORT and not c.runnable
        ]

        if runnable:
            return DegradeDecision(
                mode=DegradeMode.FULL,
                runnable_channels=[c.channel_id for c in runnable],
                failed_channels=[c.channel_id for c in failed],
                reason=(
                    f"{len(runnable)} 个自动来源可用，"
                    f"{len(failed)} 个不可用；不可用来源已单独退场，不影响本轮发现"
                ),
            )

        reasons = []
        if self.not_configured():
            reasons.append(f"{len(self.not_configured())} 个来源未配置（缺有效 ID/链接）")
        if self.halted():
            reasons.append(f"{len(self.halted())} 个来源需人工处理（登录/受限/结构变化）")
        if not reasons:
            reasons.append("没有已接入的自动来源")
        return DegradeDecision(
            mode=DegradeMode.MANUAL_ONLY,
            runnable_channels=[],
            failed_channels=[c.channel_id for c in failed],
            reason="自动来源全部不可用：" + "；".join(reasons),
            next_step=MANUAL_IMPORT_GUIDE,
            auto_discovery_blocked=True,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "channels": [c.as_dict() for c in self.channels],
            "runnable": [c.channel_id for c in self.runnable()],
            "not_configured": [c.channel_id for c in self.not_configured()],
            "halted": [c.channel_id for c in self.halted()],
            "decision": self.decide().as_dict(),
        }


def registry_from_rows(rows: Iterable[Mapping[str, Any]]) -> ChannelRegistry:
    return ChannelRegistry(channels=[channel_from_selection_row(r) for r in rows])


#: 隐式搜索通道的固定 id（显式登记同名 id 即可覆盖它）
IMPLICIT_SEARCH_CHANNEL_ID = "CH-SEARCH"


def implicit_search_channel(provider: str = "douyin") -> SourceChannel:
    """关键词搜索通道。

    **为什么需要它**：``ChannelKind.SEARCH`` 不需要"有效账号 ID/链接"
    （``NEEDS_IDENTITY`` 只含作者通道），所以它根本不是一个需要人工维护的东西。
    没有它，一个**来源清单为空**的系统会被判成"自动来源全不可用"而进入人工导入
    降级 —— 可实际上关键词搜索一直是好的。那是一次凭空制造的降级，
    而且更糟：它会让业主以为"自动发现不可用"。

    仍由人工清单覆盖：显式登记一条 ``kind=SEARCH`` 的记录（例如 ``enabled=False``）
    即可让 T12 的"停用搜索来源"场景成立。
    """
    return SourceChannel(
        channel_id=IMPLICIT_SEARCH_CHANNEL_ID,
        kind=ChannelKind.SEARCH,
        provider=provider,
        display_name="关键词搜索",
        note="平台内置通道，无需账号身份；显式登记 kind=SEARCH 可覆盖（含停用）",
    )


def health_from_channel(
    channel: SourceChannel, capability: DiscoveryCapability
) -> CapabilityHealth:
    """由通道诊断结果生成某能力的健康条目。

    未配置的通道**恒定**给出 ``configured=False``，且状态记为 ``UNSUPPORTED``
    —— 因为"没配置"与"配置了但坏了"是两件需要不同处理的事，前者要人去补链接，
    后者要人去修通道。
    """
    if channel.config_state is ConfigState.NOT_CONFIGURED:
        return CapabilityHealth(
            capability=capability,
            status=DiscoveryStatus.UNSUPPORTED,
            provider=channel.provider,
            configured=False,
            failure_reason="缺有效账号 ID / 链接，未配置",
            note=channel.note or "只有名称不能当作已接通来源",
        )
    if channel.config_state is ConfigState.DISABLED:
        return CapabilityHealth(
            capability=capability,
            status=DiscoveryStatus.UNSUPPORTED,
            provider=channel.provider,
            configured=False,
            failure_reason="该来源已被人工停用",
        )
    status = channel.status or DiscoveryStatus.OK
    return CapabilityHealth(
        capability=capability,
        status=status,
        provider=channel.provider,
        configured=True,
        last_verified_at=channel.last_checked_at,
        failure_reason=channel.failure_reason,
    )


def distinct_providers(channels: Sequence[SourceChannel]) -> list[str]:
    """去重后的适配器名（T10 要按适配器分别报告）。"""
    seen: list[str] = []
    for c in channels:
        if c.provider not in seen:
            seen.append(c.provider)
    return seen
