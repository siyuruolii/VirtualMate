"""协调角色后台任务（bash 与异步子代理）的生命周期、并发上限、尾部刷新、单事务落盘与启动对账。"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from virtualmate.agent import (
    BackgroundBashLaunchRequest,
    BackgroundSubagentLaunchRequest,
    BackgroundSubagentOutcome,
    BackgroundTaskPort,
    BackgroundTaskSnapshot,
    BackgroundTaskStopResult,
    ContentTrust,
    RunTrace,
    ShellProcessHandle,
    ToolError,
    max_content_trust,
    redact_text,
    spawn_shell_process,
)
from virtualmate.inbox import EventInbox, InboxEvent, StartupInboxReconciliation
from virtualmate.tasks import (
    ACTIVE_TASK_STATUSES,
    BackgroundTask,
    BackgroundTaskView,
    StartupTaskReconciliation,
    TaskRegistry,
    TaskStatus,
)

MAX_BACKGROUND_TASKS_PER_ROLE = 3
DEFAULT_BACKGROUND_MAX_RUNTIME_SECONDS = 1800.0
DEFAULT_TAIL_FLUSH_INTERVAL_SECONDS = 2.0
DEFAULT_CLEANUP_GRACE_SECONDS = 2.0
_INBOX_PAYLOAD_TAIL_CHARS = 4000
_MAX_TASK_OUTPUT_BYTES = 50 * 1024
_MAX_LIVE_SUBAGENT_LINES = 200


@dataclass
class _LiveBashTask:
    """维护内存中正在运行的后台 bash 进程句柄与增量刷新状态。"""

    task_id: str
    role_id: str
    summary: str
    started_monotonic: float
    timeout_seconds: float
    handle: ShellProcessHandle
    runner_task: asyncio.Task[None] | None = None
    finalizing: bool = False
    stop_requested: bool = False
    terminal_override: Literal["cancelled", "interrupted"] | None = None
    last_flushed_tail: str = ""
    last_flushed_truncated: bool = False


@dataclass
class _LiveSubagentTask:
    """维护内存中正在运行的后台异步子代理协程、停止信号、实时尾部进度与动态污点状态。"""

    task_id: str
    role_id: str
    summary: str
    profile: str
    started_monotonic: float
    timeout_seconds: float
    stop_event: asyncio.Event
    request: BackgroundSubagentLaunchRequest
    runner_task: asyncio.Task[None] | None = None
    finalizing: bool = False
    stop_requested: bool = False
    terminal_override: Literal["cancelled", "interrupted"] | None = None
    progress_lines: list[str] = field(default_factory=list)
    live_trust: ContentTrust = "trusted"
    live_local_tainted: bool = False
    last_flushed_tail: str = ""
    last_flushed_truncated: bool = False
    last_flush_monotonic: float = 0.0


type _LiveTask = _LiveBashTask | _LiveSubagentTask


class _BoundRoleBackgroundTaskPort:
    """绑定单一角色与可选来源运行标识的 BackgroundTaskPort 适配器。"""

    def __init__(
        self,
        coordinator: BackgroundTaskCoordinator,
        role_id: str,
        *,
        origin_run_id: str | None = None,
    ) -> None:
        """固定角色范围与可选 origin_run_id，防止工具跨角色越权访问任务。"""
        self._coordinator = coordinator
        self._role_id = role_id
        self._origin_run_id = origin_run_id

    def check_bash_launch_available(self) -> str | None:
        """检查当前角色是否允许启动新的后台 bash 任务。"""
        return self._coordinator.can_start_for_role(self._role_id)

    async def launch_bash(
        self, request: BackgroundBashLaunchRequest
    ) -> BackgroundTaskSnapshot:
        """为当前角色启动后台 bash 进程并返回初始快照。"""
        return await self._coordinator.launch_bash(
            self._role_id, request, origin_run_id=self._origin_run_id
        )

    def check_subagent_launch_available(self) -> str | None:
        """检查当前角色是否允许启动新的后台异步子代理任务。"""
        return self._coordinator.can_start_for_role(self._role_id)

    async def launch_subagent(
        self, request: BackgroundSubagentLaunchRequest
    ) -> BackgroundTaskSnapshot:
        """为当前角色启动后台异步子代理并返回初始快照。"""
        return await self._coordinator.launch_subagent(
            self._role_id, request, origin_run_id=self._origin_run_id
        )

    def list_tasks(self, *, limit: int = 20) -> tuple[BackgroundTaskSnapshot, ...]:
        """列出当前角色的活动及最近后台任务快照。"""
        return self._coordinator.list_tasks_for_role(self._role_id, limit=limit)

    def get_task_output(
        self, task_id: str, *, max_chars: int = 12_000
    ) -> BackgroundTaskSnapshot | None:
        """读取当前角色指定后台任务的实时或落盘尾部输出快照。"""
        return self._coordinator.get_task_output(
            self._role_id, task_id, max_chars=max_chars
        )

    async def stop_task(self, task_id: str) -> BackgroundTaskStopResult:
        """幂等停止当前角色指定的后台任务。"""
        return await self._coordinator.stop_task(self._role_id, task_id)


def _summarize_command(command: str) -> str:
    """生成用于持久化与展示的脱敏单行命令摘要。"""
    first_line = next(
        (line.strip() for line in command.splitlines() if line.strip()),
        command.strip(),
    )
    redacted = redact_text(first_line)
    preview = redacted if len(redacted) <= 80 else f"{redacted[:77]}..."
    return f"后台命令：{preview}" if preview else "后台命令"


def _parse_json_dict(raw: str) -> dict[str, object]:
    """安全解析任务或事件载荷 JSON 文本，异常或非对象时返回空字典。"""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _trust_and_taint_for_task(
    task: BackgroundTask, *, live: _LiveTask | None = None
) -> tuple[ContentTrust, bool]:
    """按实时内存状态或持久化任务元数据推导动态内容可信度与本地污点标记。"""
    if isinstance(live, _LiveSubagentTask):
        return live.live_trust, live.live_local_tainted
    if task.kind == "bash":
        return "workspace", True
    if task.kind == "webhook":
        return "external", False
    if task.kind == "subagent":
        meta = _parse_json_dict(task.metadata_json)
        raw_trust = meta.get("content_trust")
        trust: ContentTrust = (
            raw_trust
            if raw_trust in ("trusted", "workspace", "external")
            else "trusted"
        )
        local_tainted = meta.get("local_tainted") is True or trust == "workspace"
        return trust, local_tainted
    return "trusted", False


def _bound_tail_text(
    text: str, *, max_bytes: int = _MAX_TASK_OUTPUT_BYTES, keep_head: bool = False
) -> tuple[str, bool]:
    """将输出正文按 UTF-8 字节上限裁剪为有界片段并返回 (文本, 是否截断)。"""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if keep_head:
        return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
    return encoded[-max_bytes:].decode("utf-8", errors="ignore"), True


def _format_subagent_live_tail(lines: Sequence[str]) -> tuple[str, bool]:
    """将后台子代理实时进度行序列格式化为脱敏且不超过 50 KiB 的尾部文本。"""
    if not lines:
        return "", False
    joined = redact_text("\n".join(lines))
    return _bound_tail_text(joined, keep_head=False)


def _compute_elapsed_seconds(
    task: BackgroundTask, *, live_elapsed: float | None = None
) -> float | None:
    """计算后台任务耗时秒数，优先采用内存单调时钟以规避系统校时抖动。"""
    if live_elapsed is not None:
        return round(max(0.0, live_elapsed), 3)
    if task.started_at is None:
        return None
    try:
        start_dt = datetime.fromisoformat(task.started_at)
        end_dt = (
            datetime.fromisoformat(task.ended_at)
            if task.ended_at is not None
            else datetime.now(UTC)
        )
    except ValueError:
        return None
    return round(max(0.0, (end_dt - start_dt).total_seconds()), 3)


class BackgroundTaskCoordinator:
    """集中管理所有角色的后台进程树与后台子代理生命周期、并发限制、单事务收件箱投递与启动/关闭对账。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        tasks: TaskRegistry | None = None,
        inbox: EventInbox | None = None,
        on_task_updated: Callable[[str, BackgroundTaskView], None] | None = None,
        on_wakeup_ready: Callable[[str], None] | None = None,
        on_trace: Callable[[RunTrace], None] | None = None,
        max_concurrent_per_role: int = MAX_BACKGROUND_TASKS_PER_ROLE,
        default_max_runtime_seconds: float = DEFAULT_BACKGROUND_MAX_RUNTIME_SECONDS,
        tail_flush_interval_seconds: float = DEFAULT_TAIL_FLUSH_INTERVAL_SECONDS,
        cleanup_grace_seconds: float = DEFAULT_CLEANUP_GRACE_SECONDS,
    ) -> None:
        """初始化后台任务协调器，共享调用方管理的 SQLite 连接与回调通道。"""
        self._connection = connection
        self._tasks = tasks if tasks is not None else TaskRegistry(connection)
        self._inbox = inbox if inbox is not None else EventInbox(connection)
        self._on_task_updated = on_task_updated
        self._on_wakeup_ready = on_wakeup_ready
        self._on_trace = on_trace
        self.max_concurrent_per_role = max_concurrent_per_role
        self.default_max_runtime_seconds = default_max_runtime_seconds
        self.tail_flush_interval_seconds = tail_flush_interval_seconds
        self.cleanup_grace_seconds = cleanup_grace_seconds
        self._live_tasks: dict[str, _LiveTask] = {}
        self._deleting_roles: set[str] = set()
        self._closing = False

    @property
    def has_task_callback(self) -> bool:
        """返回当前是否已绑定后台任务视图状态更新推送回调。"""
        return self._on_task_updated is not None

    def set_task_callback(
        self, callback: Callable[[str, BackgroundTaskView], None] | None
    ) -> None:
        """设置或替换后台任务视图状态更新推送回调。"""
        self._on_task_updated = callback

    @property
    def has_wakeup_callback(self) -> bool:
        """返回当前是否已绑定终端事件唤醒调度回调。"""
        return self._on_wakeup_ready is not None

    def set_wakeup_callback(self, callback: Callable[[str], None] | None) -> None:
        """设置或替换后台任务进入终端状态入队后的唤醒调度回调。"""
        self._on_wakeup_ready = callback

    @property
    def has_trace_callback(self) -> bool:
        """返回当前是否已绑定后台子代理独立运行轨迹记录回调。"""
        return self._on_trace is not None

    def set_trace_callback(self, callback: Callable[[RunTrace], None] | None) -> None:
        """设置或替换后台子代理独立运行轨迹记录回调。"""
        self._on_trace = callback

    def for_role(
        self, role_id: str, *, origin_run_id: str | None = None
    ) -> BackgroundTaskPort:
        """为单次角色运行绑定角色隔离的 BackgroundTaskPort 实例。"""
        return _BoundRoleBackgroundTaskPort(self, role_id, origin_run_id=origin_run_id)

    def _notify_task_updated(self, role_id: str, view: BackgroundTaskView) -> None:
        """以尽力而为方式推送任务视图更新，避免回调异常破坏生命周期收尾。"""
        if self._on_task_updated is not None:
            with suppress(Exception):
                self._on_task_updated(role_id, view)

    def _emit_trace(self, trace: RunTrace | None, task_id: str) -> None:
        """以尽力而为方式记录关联 task_id 的后台子代理独立 RunTrace。"""
        if trace is None or self._on_trace is None:
            return
        enriched = trace.model_copy(
            update={"attributes": {**trace.attributes, "task_id": task_id}}
        )
        with suppress(Exception):
            self._on_trace(enriched)

    def _to_snapshot(
        self,
        task: BackgroundTask,
        *,
        max_chars: int | None = None,
        live: _LiveTask | None = None,
    ) -> BackgroundTaskSnapshot:
        """将持久化或实时后台任务投影为脱敏、有界的 BackgroundTaskSnapshot。"""
        if isinstance(live, _LiveBashTask):
            raw_tail, truncated = live.handle.output.snapshot(
                final=False, include_truncation_header=False
            )
            live_elapsed: float | None = monotonic() - live.started_monotonic
        elif isinstance(live, _LiveSubagentTask):
            raw_tail, truncated = _format_subagent_live_tail(live.progress_lines)
            live_elapsed = monotonic() - live.started_monotonic
        else:
            raw_tail = task.output_tail
            truncated = task.output_truncated
            live_elapsed = None
        scrubbed_tail = redact_text(raw_tail)
        if max_chars is not None and max_chars >= 0 and len(scrubbed_tail) > max_chars:
            scrubbed_tail = scrubbed_tail[-max_chars:]
            truncated = True
        trust, local_tainted = _trust_and_taint_for_task(task, live=live)
        return BackgroundTaskSnapshot(
            task_id=task.id,
            kind=task.kind,
            status=task.status,
            summary=task.summary,
            content_trust=trust,
            local_tainted=local_tainted,
            output_tail=scrubbed_tail,
            output_truncated=truncated,
            exit_code=task.exit_code,
            error_message=task.error_message,
            created_at=task.created_at,
            started_at=task.started_at,
            ended_at=task.ended_at,
            elapsed_seconds=_compute_elapsed_seconds(task, live_elapsed=live_elapsed),
        )

    def can_start_for_role(self, role_id: str) -> str | None:
        """检查应用关闭、角色删除围栏与每角色活动并发上限，允许启动返回 None。"""
        if self._closing:
            return "应用正在关闭，无法启动新的后台任务。"
        if role_id in self._deleting_roles:
            return "该角色正在删除中，无法启动新的后台任务。"
        active_count = self._tasks.count_active_for_role(role_id)
        if active_count >= self.max_concurrent_per_role:
            return (
                f"当前角色活动后台任务已达上限（最多 {self.max_concurrent_per_role} 个），"
                "请等待现有任务结束或先用 task_stop 停止不需要的任务。"
            )
        return None

    def list_views_for_role(
        self, role_id: str, *, limit: int = 20
    ) -> tuple[BackgroundTaskView, ...]:
        """按活动优先与最近更新顺序列出指定角色的轻量后台任务视图。"""
        return tuple(
            BackgroundTaskView.from_task(task)
            for task in self._tasks.list_for_role(role_id, limit=limit)
        )

    def list_tasks_for_role(
        self, role_id: str, *, limit: int = 20
    ) -> tuple[BackgroundTaskSnapshot, ...]:
        """按活动优先与最近更新顺序列出指定角色的任务快照（不含尾部正文）。"""
        tasks = self._tasks.list_for_role(role_id, limit=limit)
        snapshots: list[BackgroundTaskSnapshot] = []
        for task in tasks:
            live = self._live_tasks.get(task.id)
            live_elapsed = (
                monotonic() - live.started_monotonic if live is not None else None
            )
            trust, local_tainted = _trust_and_taint_for_task(task, live=live)
            snapshots.append(
                BackgroundTaskSnapshot(
                    task_id=task.id,
                    kind=task.kind,
                    status=task.status,
                    summary=task.summary,
                    content_trust=trust,
                    local_tainted=local_tainted,
                    output_tail="",
                    output_truncated=task.output_truncated,
                    exit_code=task.exit_code,
                    error_message=task.error_message,
                    created_at=task.created_at,
                    started_at=task.started_at,
                    ended_at=task.ended_at,
                    elapsed_seconds=_compute_elapsed_seconds(
                        task, live_elapsed=live_elapsed
                    ),
                )
            )
        return tuple(snapshots)

    def get_task_view(
        self, role_id: str, task_id: str, *, max_chars: int = 12_000
    ) -> BackgroundTaskView | None:
        """按角色隔离读取指定后台任务的实时或持久化脱敏视图，越权或不存在返回 None。"""
        task = self._tasks.get(task_id, role_id=role_id)
        if task is None:
            return None
        live = self._live_tasks.get(task.id)
        if live is None:
            return BackgroundTaskView.from_task(task)
        snapshot = self._to_snapshot(task, max_chars=max_chars, live=live)
        return BackgroundTaskView.from_task(
            task.model_copy(
                update={
                    "output_tail": snapshot.output_tail,
                    "output_truncated": snapshot.output_truncated,
                }
            )
        )

    def get_task_output(
        self, role_id: str, task_id: str, *, max_chars: int = 12_000
    ) -> BackgroundTaskSnapshot | None:
        """按角色隔离读取指定任务的实时或持久化脱敏尾部输出，越权或不存在返回 None。"""
        task = self._tasks.get(task_id, role_id=role_id)
        if task is None:
            return None
        live = self._live_tasks.get(task.id)
        return self._to_snapshot(task, max_chars=max_chars, live=live)

    async def launch_bash(
        self,
        role_id: str,
        request: BackgroundBashLaunchRequest,
        *,
        origin_run_id: str | None = None,
    ) -> BackgroundTaskSnapshot:
        """派生受托管的后台 bash 进程树，登记任务注册表并启动后台监控协程。"""
        avail_error = self.can_start_for_role(role_id)
        if avail_error is not None:
            raise ToolError(avail_error)
        if not math.isfinite(request.timeout_seconds) or request.timeout_seconds <= 0:
            raise ToolError("后台命令超时秒数无效。")
        timeout_seconds = min(
            float(request.timeout_seconds), self.default_max_runtime_seconds
        )
        try:
            handle = await spawn_shell_process(request.command, request.cwd)
        except OSError as exc:
            raise ToolError(f"无法启动后台命令进程：{redact_text(str(exc))}") from exc

        # 派生 await 返回后无 await 复核并发与删除围栏，确保绝不突破角色上限。
        post_spawn_error = self.can_start_for_role(role_id)
        if post_spawn_error is not None:
            await handle.terminate_and_wait(grace_seconds=self.cleanup_grace_seconds)
            raise ToolError(post_spawn_error)

        summary = _summarize_command(request.command)
        metadata_json = json.dumps(
            {
                "command": redact_text(request.command),
                "cwd": request.cwd,
                "timeout_seconds": timeout_seconds,
            },
            ensure_ascii=False,
        )
        task = self._tasks.create(
            role_id,
            "bash",
            summary,
            recovery_policy="ephemeral",
            status="running",
            origin_run_id=origin_run_id or request.origin_run_id,
            origin_tool_call_id=request.origin_tool_call_id,
            metadata_json=metadata_json,
        )
        live = _LiveBashTask(
            task_id=task.id,
            role_id=role_id,
            summary=summary,
            started_monotonic=monotonic(),
            timeout_seconds=timeout_seconds,
            handle=handle,
        )
        self._live_tasks[task.id] = live
        live.runner_task = asyncio.create_task(self._monitor_live_task(live))
        self._notify_task_updated(role_id, BackgroundTaskView.from_task(task))
        return self._to_snapshot(task, live=live)

    async def launch_subagent(
        self,
        role_id: str,
        request: BackgroundSubagentLaunchRequest,
        *,
        origin_run_id: str | None = None,
    ) -> BackgroundTaskSnapshot:
        """登记后台子代理任务（共享每角色并发配额）并启动受管异步执行协程。"""
        avail_error = self.can_start_for_role(role_id)
        if avail_error is not None:
            raise ToolError(avail_error)
        if not math.isfinite(request.timeout_seconds) or request.timeout_seconds <= 0:
            raise ToolError("后台子代理超时秒数无效。")
        timeout_seconds = min(
            float(request.timeout_seconds), self.default_max_runtime_seconds
        )
        summary = (
            redact_text(request.summary).strip() or f"后台子代理（{request.profile}）"
        )
        task = self._tasks.create(
            role_id,
            "subagent",
            summary,
            recovery_policy="ephemeral",
            status="running",
            origin_run_id=origin_run_id or request.origin_run_id,
            origin_tool_call_id=request.origin_tool_call_id,
            metadata_json=request.metadata_json,
        )
        live = _LiveSubagentTask(
            task_id=task.id,
            role_id=role_id,
            summary=summary,
            profile=request.profile,
            started_monotonic=monotonic(),
            timeout_seconds=timeout_seconds,
            stop_event=asyncio.Event(),
            request=request,
        )
        self._live_tasks[task.id] = live
        live.runner_task = asyncio.create_task(self._monitor_subagent_task(live))
        self._notify_task_updated(role_id, BackgroundTaskView.from_task(task))
        return self._to_snapshot(task, live=live)

    def _flush_live_tail_if_changed(self, live: _LiveBashTask) -> None:
        """节流刷新活动 bash 任务的脱敏尾部输出到数据库。"""
        if live.finalizing:
            return
        raw_tail, truncated = live.handle.output.snapshot(
            final=False, include_truncation_header=False
        )
        scrubbed = redact_text(raw_tail)
        if (
            scrubbed == live.last_flushed_tail
            and truncated == live.last_flushed_truncated
        ):
            return
        updated = self._tasks.update_output_tail(
            live.task_id, scrubbed, output_truncated=truncated
        )
        live.last_flushed_tail = scrubbed
        live.last_flushed_truncated = truncated
        if updated is not None:
            self._notify_task_updated(
                live.role_id, BackgroundTaskView.from_task(updated)
            )

    def _flush_subagent_tail_if_needed(
        self, live: _LiveSubagentTask, *, force: bool = False
    ) -> None:
        """按节流间隔将后台子代理最新进度尾部持久化到 task_registry 并推送增量视图。"""
        if live.finalizing:
            return
        now_m = monotonic()
        if (
            not force
            and live.last_flush_monotonic > 0.0
            and (now_m - live.last_flush_monotonic) < self.tail_flush_interval_seconds
        ):
            return
        tail_text, truncated = _format_subagent_live_tail(live.progress_lines)
        if (
            tail_text == live.last_flushed_tail
            and truncated == live.last_flushed_truncated
        ):
            live.last_flush_monotonic = now_m
            return
        updated = self._tasks.update_output_tail(
            live.task_id, tail_text, output_truncated=truncated
        )
        live.last_flushed_tail = tail_text
        live.last_flushed_truncated = truncated
        live.last_flush_monotonic = now_m
        if updated is not None:
            self._notify_task_updated(
                live.role_id, BackgroundTaskView.from_task(updated)
            )

    def _finalize_live_task(
        self,
        live: _LiveBashTask,
        *,
        status: TaskStatus,
        exit_code: int | None,
        error_message: str | None,
    ) -> BackgroundTask | None:
        """单一非重入 bash 终态落盘入口：单事务更新任务注册表并按规则幂等入队唤醒事件。"""
        if live.finalizing:
            return None
        live.finalizing = True
        self._live_tasks.pop(live.task_id, None)
        raw_tail, truncated = live.handle.output.snapshot(
            final=True, include_truncation_header=False
        )
        scrubbed_tail = redact_text(raw_tail)
        should_enqueue = (
            status in ("succeeded", "failed", "timed_out")
            and not self._closing
            and live.role_id not in self._deleting_roles
        )
        completed: BackgroundTask | None = None
        enqueued: InboxEvent | None = None
        with self._connection:
            completed = self._tasks.complete_in_tx(
                live.task_id,
                status,
                output_tail=scrubbed_tail,
                output_truncated=truncated,
                exit_code=exit_code,
                error_message=error_message,
            )
            if completed is not None and should_enqueue:
                payload_json = json.dumps(
                    {
                        "task_id": completed.id,
                        "kind": completed.kind,
                        "status": completed.status,
                        "summary": completed.summary,
                        "exit_code": completed.exit_code,
                        "error_message": completed.error_message,
                        "output_tail": completed.output_tail[
                            -_INBOX_PAYLOAD_TAIL_CHARS:
                        ],
                        "output_truncated": completed.output_truncated
                        or len(completed.output_tail) > _INBOX_PAYLOAD_TAIL_CHARS,
                    },
                    ensure_ascii=False,
                )
                enqueued = self._inbox.enqueue_in_tx(
                    live.role_id,
                    source=completed.kind,
                    kind="task_terminal",
                    trust="workspace",
                    dedupe_key=f"task:{completed.id}:terminal",
                    task_id=completed.id,
                    deliver_on_restart=False,
                    payload_json=payload_json,
                )
        if completed is not None:
            self._notify_task_updated(
                live.role_id, BackgroundTaskView.from_task(completed)
            )
        if enqueued is not None and self._on_wakeup_ready is not None:
            with suppress(Exception):
                self._on_wakeup_ready(live.role_id)
        return completed

    def _finalize_live_subagent_task(
        self,
        live: _LiveSubagentTask,
        *,
        status: TaskStatus,
        error_message: str | None,
        outcome: BackgroundSubagentOutcome | None = None,
    ) -> BackgroundTask | None:
        """单一非重入后台子代理终态落盘入口：合并安全污点元数据并单事务更新注册表与收件箱。"""
        if live.finalizing:
            return None
        live.finalizing = True
        self._live_tasks.pop(live.task_id, None)

        if outcome is not None:
            effective_trust = max_content_trust(
                live.live_trust, outcome.effective_content_trust
            )
            effective_local_tainted = (
                live.live_local_tainted
                or outcome.local_tainted
                or effective_trust == "workspace"
            )
            taint_sources = outcome.taint_sources
            result_urls = outcome.result_urls
            raw_output = outcome.text
            subagent_run_id = (
                outcome.trace.run_id if outcome.trace is not None else None
            )
            rounds = outcome.rounds
            tool_calls = outcome.tool_calls
            tool_errors = outcome.tool_errors
            outcome_truncated = outcome.truncated
            partial = outcome.partial
            timed_out_flag = outcome.timed_out or status == "timed_out"
        else:
            effective_trust = live.live_trust
            effective_local_tainted = (
                live.live_local_tainted or effective_trust == "workspace"
            )
            taint_sources = ()
            result_urls = ()
            raw_output, _ = _format_subagent_live_tail(live.progress_lines)
            subagent_run_id = None
            rounds = 0
            tool_calls = 0
            tool_errors = 0
            outcome_truncated = False
            partial = False
            timed_out_flag = status == "timed_out"

        scrubbed_output = redact_text(raw_output)
        bounded_tail, bytes_truncated = _bound_tail_text(
            scrubbed_output, keep_head=True
        )
        final_truncated = outcome_truncated or bytes_truncated

        existing_meta = _parse_json_dict(live.request.metadata_json)
        merged_meta: dict[str, object] = {
            **existing_meta,
            "profile": live.profile,
            "content_trust": effective_trust,
            "local_tainted": effective_local_tainted,
            "taint_sources": list(taint_sources),
            "result_urls": list(result_urls),
            "rounds": rounds,
            "tool_calls": tool_calls,
            "tool_errors": tool_errors,
            "truncated": final_truncated,
            "partial": partial,
            "timed_out": timed_out_flag,
        }
        if subagent_run_id is not None:
            merged_meta["subagent_run_id"] = subagent_run_id
        merged_meta_json = json.dumps(merged_meta, ensure_ascii=False)

        should_enqueue = (
            status in ("succeeded", "failed", "timed_out")
            and not self._closing
            and live.role_id not in self._deleting_roles
        )
        completed: BackgroundTask | None = None
        enqueued: InboxEvent | None = None
        with self._connection:
            completed = self._tasks.complete_in_tx(
                live.task_id,
                status,
                output_tail=bounded_tail,
                output_truncated=final_truncated,
                exit_code=None,
                error_message=error_message,
                metadata_json=merged_meta_json,
            )
            if completed is not None and should_enqueue:
                inbox_tail = completed.output_tail[:_INBOX_PAYLOAD_TAIL_CHARS]
                inbox_truncated = (
                    completed.output_truncated
                    or len(completed.output_tail) > _INBOX_PAYLOAD_TAIL_CHARS
                )
                payload: dict[str, object] = {
                    "task_id": completed.id,
                    "kind": completed.kind,
                    "profile": live.profile,
                    "status": completed.status,
                    "summary": completed.summary,
                    "error_message": completed.error_message,
                    "output_tail": inbox_tail,
                    "output_truncated": inbox_truncated,
                    "local_tainted": effective_local_tainted,
                    "taint_sources": list(taint_sources),
                    "result_urls": list(result_urls),
                }
                if subagent_run_id is not None:
                    payload["subagent_run_id"] = subagent_run_id
                enqueued = self._inbox.enqueue_in_tx(
                    live.role_id,
                    source="subagent",
                    kind="task_terminal",
                    trust=effective_trust,
                    dedupe_key=f"task:{completed.id}:terminal",
                    task_id=completed.id,
                    deliver_on_restart=False,
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
        if completed is not None:
            self._notify_task_updated(
                live.role_id, BackgroundTaskView.from_task(completed)
            )
        if enqueued is not None and self._on_wakeup_ready is not None:
            with suppress(Exception):
                self._on_wakeup_ready(live.role_id)
        return completed

    async def _monitor_live_task(self, live: _LiveBashTask) -> None:
        """监控后台命令退出或超时，周期刷新脱敏尾部并完成进程树清理与单事务落盘。"""
        deadline = live.started_monotonic + live.timeout_seconds
        termination: Literal["exited", "stopped", "timeout"] = "timeout"
        exit_task = asyncio.create_task(live.handle.output.exited.wait())
        try:
            while True:
                if live.stop_requested:
                    termination = "stopped"
                    break
                if live.handle.output.exited.is_set():
                    termination = "exited"
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    termination = "timeout"
                    break
                tick = min(remaining, self.tail_flush_interval_seconds)
                await asyncio.wait(
                    (exit_task,), timeout=tick, return_when=asyncio.FIRST_COMPLETED
                )
                if live.stop_requested:
                    termination = "stopped"
                    break
                if live.handle.output.exited.is_set():
                    termination = "exited"
                    break
                self._flush_live_tail_if_changed(live)

            if termination == "exited" and not live.stop_requested:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        live.handle.output.closed.wait(), timeout=0.2
                    )
            await live.handle.terminate_and_wait(
                grace_seconds=self.cleanup_grace_seconds
            )

            if live.terminal_override is not None:
                final_status: TaskStatus = live.terminal_override
                exit_code: int | None = None
                error_message: str | None = (
                    "后台任务已停止。"
                    if final_status == "cancelled"
                    else "应用关闭导致后台任务中断。"
                )
            elif termination == "stopped":
                final_status = "cancelled"
                exit_code = None
                error_message = "后台任务已停止。"
            elif termination == "timeout":
                final_status = "timed_out"
                exit_code = None
                error_message = (
                    f"后台任务运行超过 {live.timeout_seconds:g} 秒已超时终止。"
                )
            else:
                exit_code = live.handle.returncode
                if exit_code == 0:
                    final_status = "succeeded"
                    error_message = None
                else:
                    final_status = "failed"
                    error_message = f"命令退出码 {exit_code}。"

            self._finalize_live_task(
                live,
                status=final_status,
                exit_code=exit_code,
                error_message=error_message,
            )
        except asyncio.CancelledError:
            await live.handle.terminate_and_wait(
                grace_seconds=self.cleanup_grace_seconds
            )
            fallback_status: TaskStatus = (
                live.terminal_override
                if live.terminal_override is not None
                else ("interrupted" if self._closing else "cancelled")
            )
            self._finalize_live_task(
                live,
                status=fallback_status,
                exit_code=None,
                error_message=(
                    "应用关闭导致后台任务中断。"
                    if fallback_status == "interrupted"
                    else "后台任务已停止。"
                ),
            )
        finally:
            if not exit_task.done():
                exit_task.cancel()
            await asyncio.gather(exit_task, return_exceptions=True)

    async def _monitor_subagent_task(self, live: _LiveSubagentTask) -> None:
        """监控后台异步子代理运行、节流刷新进度与污点状态、处理超时/停止并单事务落盘。"""

        def _report_progress(
            line: str, trust: ContentTrust, local_tainted: bool
        ) -> None:
            """接收子代理单行进度并单调合并当前任务的实时污点等级。"""
            live.live_trust = max_content_trust(live.live_trust, trust)
            live.live_local_tainted = (
                live.live_local_tainted
                or local_tainted
                or live.live_trust == "workspace"
            )
            cleaned = redact_text(line).strip()
            if cleaned and (
                not live.progress_lines or live.progress_lines[-1] != cleaned
            ):
                live.progress_lines.append(cleaned)
                if len(live.progress_lines) > _MAX_LIVE_SUBAGENT_LINES:
                    del live.progress_lines[:-_MAX_LIVE_SUBAGENT_LINES]
            self._flush_subagent_tail_if_needed(live)

        async def _run_execute() -> BackgroundSubagentOutcome:
            """包装后台子代理可执行句柄为协程以供 asyncio.create_task 调度。"""
            return await live.request.execute(live.stop_event, _report_progress)

        execute_task: asyncio.Task[BackgroundSubagentOutcome] = asyncio.create_task(
            _run_execute()
        )
        # 为子代理内部超时守卫与 bash 清理预留足够宽限，避免外部看门狗抢先置位 stop_event。
        watchdog_margin = max(3.0, min(10.0, live.timeout_seconds * 0.25))
        deadline = live.started_monotonic + live.timeout_seconds + watchdog_margin
        timed_out_by_watchdog = False
        outcome: BackgroundSubagentOutcome | None = None
        unexpected_exc: BaseException | None = None

        try:
            while not execute_task.done():
                if live.stop_requested:
                    live.stop_event.set()
                    grace = max(self.cleanup_grace_seconds, 2.5)
                    _, pending = await asyncio.wait((execute_task,), timeout=grace)
                    if pending:
                        execute_task.cancel()
                        await asyncio.gather(execute_task, return_exceptions=True)
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    timed_out_by_watchdog = True
                    live.stop_event.set()
                    grace = max(self.cleanup_grace_seconds, 2.5)
                    _, pending = await asyncio.wait((execute_task,), timeout=grace)
                    if pending:
                        execute_task.cancel()
                        await asyncio.gather(execute_task, return_exceptions=True)
                    break
                tick = min(remaining, self.tail_flush_interval_seconds)
                await asyncio.wait(
                    (execute_task,), timeout=tick, return_when=asyncio.FIRST_COMPLETED
                )
                if not execute_task.done() and not live.stop_requested:
                    self._flush_subagent_tail_if_needed(live)

            if execute_task.done() and not execute_task.cancelled():
                exc = execute_task.exception()
                if exc is not None:
                    unexpected_exc = exc
                else:
                    outcome = execute_task.result()
        except asyncio.CancelledError:
            live.stop_event.set()
            if not execute_task.done():
                execute_task.cancel()
            await asyncio.gather(execute_task, return_exceptions=True)
            fallback_status: TaskStatus = (
                live.terminal_override
                if live.terminal_override is not None
                else ("interrupted" if self._closing else "cancelled")
            )
            self._finalize_live_subagent_task(
                live,
                status=fallback_status,
                error_message=(
                    "应用关闭导致后台子代理中断。"
                    if fallback_status == "interrupted"
                    else "后台子代理已停止。"
                ),
            )
            return

        if live.terminal_override is not None:
            final_status: TaskStatus = live.terminal_override
            error_message: str | None = (
                "后台子代理已被手动停止。"
                if final_status == "cancelled"
                else "应用关闭导致后台子代理中断。"
            )
        elif live.stop_requested:
            final_status = "cancelled"
            error_message = "后台子代理已停止。"
        elif timed_out_by_watchdog or (outcome is not None and outcome.timed_out):
            final_status = "timed_out"
            error_message = (
                outcome.text
                if outcome is not None and outcome.timed_out and outcome.text
                else f"后台子代理运行超过 {live.timeout_seconds:g} 秒已超时终止。"
            )
        elif unexpected_exc is not None:
            final_status = "failed"
            error_message = f"后台子代理执行异常：{type(unexpected_exc).__name__}。"
        elif outcome is None:
            final_status = "failed"
            error_message = "后台子代理未能正常返回结果。"
        elif outcome.is_error:
            final_status = "failed"
            error_message = outcome.text or "后台子代理执行失败。"
        else:
            final_status = "succeeded"
            error_message = None

        self._finalize_live_subagent_task(
            live,
            status=final_status,
            error_message=error_message,
            outcome=outcome,
        )
        if outcome is not None:
            self._emit_trace(outcome.trace, live.task_id)

    async def _terminate_live_tasks(
        self,
        targets: list[_LiveTask],
        *,
        terminal_status: Literal["cancelled", "interrupted"],
        error_message: str,
    ) -> None:
        """并发终止目标后台进程树与异步子代理并有界等待监控协程落盘收尾。"""
        if not targets:
            return
        bash_targets: list[_LiveBashTask] = []
        has_subagent = False
        for live in targets:
            live.stop_requested = True
            live.terminal_override = terminal_status
            if isinstance(live, _LiveBashTask):
                bash_targets.append(live)
            else:
                has_subagent = True
                live.stop_event.set()
        if bash_targets:
            await asyncio.gather(
                *(
                    live.handle.terminate_and_wait(
                        grace_seconds=self.cleanup_grace_seconds
                    )
                    for live in bash_targets
                ),
                return_exceptions=True,
            )
        runners = [live.runner_task for live in targets if live.runner_task is not None]
        if runners:
            wait_timeout = (
                max(self.cleanup_grace_seconds, 2.5)
                if has_subagent
                else self.cleanup_grace_seconds
            )
            _, pending = await asyncio.wait(runners, timeout=wait_timeout)
            for runner in pending:
                runner.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for live in targets:
            if not live.finalizing:
                if isinstance(live, _LiveBashTask):
                    self._finalize_live_task(
                        live,
                        status=terminal_status,
                        exit_code=None,
                        error_message=error_message,
                    )
                else:
                    self._finalize_live_subagent_task(
                        live,
                        status=terminal_status,
                        error_message=error_message,
                    )

    async def stop_task(self, role_id: str, task_id: str) -> BackgroundTaskStopResult:
        """按角色范围幂等停止指定后台任务（bash 或子代理），不向收件箱投递唤醒事件。"""
        task = self._tasks.get(task_id, role_id=role_id)
        if task is None:
            return BackgroundTaskStopResult(
                task_id=task_id,
                found=False,
                stopped=False,
                message=f"未找到属于当前角色的后台任务：{task_id}。",
            )
        if task.status not in ACTIVE_TASK_STATUSES:
            return BackgroundTaskStopResult(
                task_id=task.id,
                found=True,
                stopped=False,
                status=task.status,
                summary=task.summary,
                message=f"后台任务 {task.id} 已处于终态（{task.status}），无需重复停止。",
            )
        live = self._live_tasks.get(task.id)
        if live is not None:
            await self._terminate_live_tasks(
                [live],
                terminal_status="cancelled",
                error_message="后台任务已被手动停止。",
            )
            latest = self._tasks.get(task.id, role_id=role_id)
            latest_status = latest.status if latest is not None else "cancelled"
            return BackgroundTaskStopResult(
                task_id=task.id,
                found=True,
                stopped=latest_status == "cancelled",
                status=latest_status,
                summary=task.summary,
                message=(
                    f"已停止后台任务 {task.id}（{task.summary}）。"
                    if latest_status == "cancelled"
                    else f"后台任务 {task.id} 已结束（{latest_status}）。"
                ),
            )
        cancelled = self._tasks.complete(
            task.id, "cancelled", error_message="后台任务已被手动停止。"
        )
        if cancelled is not None:
            self._notify_task_updated(role_id, BackgroundTaskView.from_task(cancelled))
            return BackgroundTaskStopResult(
                task_id=task.id,
                found=True,
                stopped=True,
                status="cancelled",
                summary=task.summary,
                message=f"已停止后台任务 {task.id}（{task.summary}）。",
            )
        latest = self._tasks.get(task.id, role_id=role_id)
        latest_status = latest.status if latest is not None else "cancelled"
        return BackgroundTaskStopResult(
            task_id=task.id,
            found=True,
            stopped=False,
            status=latest_status,
            summary=task.summary,
            message=f"后台任务 {task.id} 已结束（{latest_status}）。",
        )

    def begin_role_delete(self, role_id: str) -> None:
        """标记角色进入删除流程，阻断新任务启动与终端事件入队。"""
        self._deleting_roles.add(role_id)

    def finish_role_delete(self, role_id: str) -> None:
        """解除指定角色的删除围栏标记。"""
        self._deleting_roles.discard(role_id)

    async def stop_role_tasks(self, role_id: str) -> None:
        """有界终止并等待指定角色名下全部活动后台进程树与子代理退出，确保释放工作区句柄。"""
        targets = [
            live for live in self._live_tasks.values() if live.role_id == role_id
        ]
        await self._terminate_live_tasks(
            targets,
            terminal_status="cancelled",
            error_message="角色删除导致后台任务停止。",
        )
        for task in self._tasks.list_for_role(role_id, active_only=True, limit=100):
            self._tasks.complete(
                task.id, "cancelled", error_message="角色删除导致后台任务停止。"
            )

    async def close(self) -> None:
        """在关闭数据库连接前终止全部活动进程树与子代理并标记为 interrupted，不触发任何唤醒。"""
        self._closing = True
        targets = list(self._live_tasks.values())
        await self._terminate_live_tasks(
            targets,
            terminal_status="interrupted",
            error_message="应用关闭导致后台任务中断。",
        )
        with self._connection:
            self._tasks.reconcile_startup_in_tx(
                error_message="应用关闭导致后台任务中断。"
            )

    def reconcile_startup(
        self,
        *,
        on_resumable: Callable[[tuple[str, ...]], None] | None = None,
    ) -> tuple[StartupTaskReconciliation, StartupInboxReconciliation]:
        """冷启动单事务对账：静默中断残留 ephemeral 任务并过期非跨重启收件箱事件。"""
        with self._connection:
            task_rec = self._tasks.reconcile_startup_in_tx()
            inbox_rec = self._inbox.expire_non_restartable_in_tx()
        if task_rec.resumable_task_ids and on_resumable is not None:
            on_resumable(task_rec.resumable_task_ids)
        return task_rec, inbox_rec
