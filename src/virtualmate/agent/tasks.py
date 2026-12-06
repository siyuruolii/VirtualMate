"""定义 Agent 侧后台任务窄协议与交互数据结构，保持与持久化及应用协调层解耦。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from .tool import ContentTrust

if TYPE_CHECKING:
    from .trace import RunTrace


@dataclass(frozen=True)
class BackgroundBashLaunchRequest:
    """工具层向后台任务端口提交异步命令启动请求的最小参数投影。"""

    command: str
    cwd: str
    timeout_seconds: float = 1800.0
    origin_run_id: str | None = None
    origin_tool_call_id: str | None = None


@dataclass(frozen=True)
class BackgroundSubagentOutcome:
    """后台异步子代理执行完成后的脱敏结果、安全污点、统计指标与独立运行轨迹投影。"""

    text: str
    is_error: bool
    effective_content_trust: ContentTrust = "trusted"
    local_tainted: bool = False
    taint_sources: tuple[str, ...] = ()
    result_urls: tuple[str, ...] = ()
    rounds: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    truncated: bool = False
    partial: bool = False
    timed_out: bool = False
    trace: RunTrace | None = None


@dataclass(frozen=True)
class BackgroundSubagentLaunchRequest:
    """工具层向后台任务端口提交异步子代理启动请求的不可变参数与执行闭包投影。"""

    summary: str
    profile: str
    timeout_seconds: float
    origin_run_id: str | None
    origin_tool_call_id: str | None
    metadata_json: str
    execute: Callable[
        [asyncio.Event, Callable[[str, ContentTrust, bool], None]],
        Awaitable[BackgroundSubagentOutcome],
    ]


@dataclass(frozen=True)
class BackgroundTaskSnapshot:
    """后台任务端口返回给工具层的只读任务状态与有界脱敏输出快照。"""

    task_id: str
    kind: str
    status: str
    summary: str
    content_trust: ContentTrust = "workspace"
    local_tainted: bool = False
    output_tail: str = ""
    output_truncated: bool = False
    exit_code: int | None = None
    error_message: str | None = None
    created_at: str = ""
    started_at: str | None = None
    ended_at: str | None = None
    elapsed_seconds: float | None = None


@dataclass(frozen=True)
class BackgroundTaskStopResult:
    """停止指定后台任务后返回给工具层的幂等结果描述。"""

    task_id: str
    found: bool
    stopped: bool
    status: str | None = None
    summary: str | None = None
    message: str = ""


class BackgroundTaskPort(Protocol):
    """Agent 工具层操作当前角色后台任务的窄协议，由应用层按角色与运行上下文注入。"""

    def check_bash_launch_available(self) -> str | None:
        """在人工审批前检查当前角色是否允许启动新的后台命令，不可用时返回中文原因。"""
        ...

    async def launch_bash(
        self, request: BackgroundBashLaunchRequest
    ) -> BackgroundTaskSnapshot:
        """启动受托管的后台命令进程并立即返回任务快照。"""
        ...

    def list_tasks(self, *, limit: int = 20) -> tuple[BackgroundTaskSnapshot, ...]:
        """按活动优先与最近更新顺序列出当前角色的后台任务摘要。"""
        ...

    def get_task_output(
        self, task_id: str, *, max_chars: int = 12_000
    ) -> BackgroundTaskSnapshot | None:
        """读取当前角色指定后台任务的实时或落盘尾部输出，不存在或越权时返回 None。"""
        ...

    async def stop_task(self, task_id: str) -> BackgroundTaskStopResult:
        """幂等停止当前角色指定的后台任务进程树并回收句柄。"""
        ...

    def check_subagent_launch_available(self) -> str | None:
        """在人工审批前检查当前角色是否允许启动新的后台异步子代理，不可用时返回中文原因。"""
        ...

    async def launch_subagent(
        self, request: BackgroundSubagentLaunchRequest
    ) -> BackgroundTaskSnapshot:
        """启动受托管的后台异步子代理并返回初始任务快照。"""
        ...
