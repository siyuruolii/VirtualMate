"""定义单次 Agent 运行的冻结权限策略、安全状态、策略裁决与窄审批门控协议。"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from pydantic import JsonValue

from ..tool import CapabilityDomain, RiskLevel, StopSignal, ToolSource

type ApprovalOutcome = Literal["approved", "rejected", "interrupted"]

type DenyCode = Literal[
    "domain_disabled",
    "external_disabled",
    "workspace_unconfigured",
    "unknown_tool",
    "tool_not_loaded",
    "invalid_args",
    "sensitive_path",
    "invalid_cwd",
    "ssrf_blocked",
    "catastrophic_command",
    "interactive_command",
    "loop_guard",
]


@dataclass(frozen=True)
class RunPermissionPolicy:
    """单次 Agent 运行冻结的权限、工作区与信任目录白名单投影（零持久化依赖）。"""

    enabled_domains: frozenset[CapabilityDomain]
    workspace_root: Path | None = None
    allowed_directories: tuple[Path, ...] = ()
    user_provided_urls: frozenset[str] = frozenset()
    allow_external_tools: bool = False
    host_command_preapproved: bool = False


@dataclass(frozen=True)
class RunSecurityState:
    """单次运行内单调演进的污点状态、本地数据污点标记、搜索白名单与循环/失败计数。"""

    tainted: bool = False
    local_tainted: bool = False
    taint_sources: tuple[str, ...] = ()
    search_result_urls: frozenset[str] = frozenset()
    last_call_signature: tuple[str, str] | None = None
    consecutive_repeats: int = 0
    consecutive_failures: int = 0

    def __post_init__(self) -> None:
        """确保 local_tainted 为真时同步置位 tainted。"""
        if self.local_tainted and not self.tainted:
            object.__setattr__(self, "tainted", True)

    def mark_tainted(self, source: str, *, local: bool = False) -> "RunSecurityState":
        """记录新的污点来源（可选升级本地污点）并返回不可变更新后的安全状态。"""
        sources = (
            self.taint_sources
            if source in self.taint_sources
            else (*self.taint_sources, source)
        )
        return replace(
            self,
            tainted=True,
            local_tainted=self.local_tainted or local,
            taint_sources=sources,
        )

    def add_search_result_urls(self, urls: Iterable[str]) -> "RunSecurityState":
        """单调追加已通过 SSRF 预检的规范化搜索结果 URL 到当前运行白名单。"""
        incoming = frozenset(url for url in urls if url)
        if not incoming or incoming <= self.search_result_urls:
            return self
        return replace(
            self,
            search_result_urls=self.search_result_urls | incoming,
        )

    def record_call_signature(
        self, tool_name: str, canonical_args_json: str
    ) -> "RunSecurityState":
        """更新连续相同工具签名计数（已排除 intent 展示字段）。"""
        signature = (tool_name, canonical_args_json)
        if self.last_call_signature == signature:
            return replace(self, consecutive_repeats=self.consecutive_repeats + 1)
        return replace(self, last_call_signature=signature, consecutive_repeats=1)

    def record_tool_outcome(
        self, *, is_error: bool, error_type: str | None
    ) -> "RunSecurityState":
        """按单次工具调用结果更新连续失败计数（中断不计入，成功则清零）。"""
        if error_type == "interrupted":
            return self
        if not is_error:
            return (
                self
                if self.consecutive_failures == 0
                else replace(self, consecutive_failures=0)
            )
        return replace(self, consecutive_failures=self.consecutive_failures + 1)

    def reset_loop_guard(self) -> "RunSecurityState":
        """重置连续重复与连续失败熔断计数，同时严格保留污点标记与搜索 URL 白名单。"""
        if (
            self.last_call_signature is None
            and self.consecutive_repeats == 0
            and self.consecutive_failures == 0
        ):
            return self
        return replace(
            self,
            last_call_signature=None,
            consecutive_repeats=0,
            consecutive_failures=0,
        )


@dataclass(frozen=True)
class ApprovalDetails:
    """提交给审批界面的结构化摘要与原始高风险参数快照。"""

    approval_id: str
    tool_call_id: str
    tool_name: str
    domain: CapabilityDomain
    risk_level: RiskLevel
    source: ToolSource
    summary: str
    display: dict[str, JsonValue]
    tainted: bool
    taint_warning: str | None = None
    claimed_intent: str | None = None


@dataclass(frozen=True)
class ApprovalResolution:
    """人工审批或取消信号返回的最终裁决。"""

    decision: ApprovalOutcome
    reason: str | None = None


@dataclass(frozen=True)
class Allow:
    """策略求值通过，携带已剥离 intent 且经规范化的参数与可选展示意图。"""

    normalized_args: dict[str, JsonValue]
    intent: str | None = None


@dataclass(frozen=True)
class Deny:
    """策略求值拒绝，携带给模型的安全失败信息、错误分类与可选收尾熔断标志。"""

    reason: str
    error_type: Literal["denied", "invalid_args"]
    code: DenyCode
    intent: str | None = None
    finalize_turn: bool = False


@dataclass(frozen=True)
class RequireApproval:
    """策略要求执行前取得人工确认。"""

    normalized_args: dict[str, JsonValue]
    details: ApprovalDetails
    intent: str | None = None


type PolicyDecision = Allow | Deny | RequireApproval


class ApprovalGate(Protocol):
    """Agent 与应用层之间的窄审批协调协议（零 RunEvent/IPC 耦合）。"""

    def open_request(self, details: ApprovalDetails) -> None:
        """在通知界面之前同步注册挂起的审批请求。"""
        ...

    async def wait_decision(
        self, approval_id: str, stop: StopSignal
    ) -> ApprovalResolution:
        """挂起等待用户批准、拒绝或运行停止信号。"""
        ...

    def close_request(self, approval_id: str) -> None:
        """在审批结束或取消时清理请求状态。"""
        ...
