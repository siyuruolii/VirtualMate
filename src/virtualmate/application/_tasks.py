"""协调角色后台任务的进程树生命周期、并发上限、尾部刷新、单事务落盘与启动对账。"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from virtualmate.agent import (
    BackgroundBashLaunchRequest,
    BackgroundTaskPort,
    BackgroundTaskSnapshot,
    BackgroundTaskStopResult,
    ContentTrust,
    ShellProcessHandle,
    ToolError,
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


def _trust_for_task_kind(kind: str) -> ContentTrust:
    """按后台任务类型映射对应的动态内容可信度等级。"""
    if kind == "bash":
        return "workspace"
    if kind == "webhook":
        return "external"
    return "trusted"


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
    """集中管理所有角色的后台进程树生命周期、并发限制、单事务收件箱投递与启动/关闭对账。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        tasks: TaskRegistry | None = None,
        inbox: EventInbox | None = None,
        on_task_updated: Callable[[str, BackgroundTaskView], None] | None = None,
        on_wakeup_ready: Callable[[str], None] | None = None,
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
        self.max_concurrent_per_role = max_concurrent_per_role
        self.default_max_runtime_seconds = default_max_runtime_seconds
        self.tail_flush_interval_seconds = tail_flush_interval_seconds
        self.cleanup_grace_seconds = cleanup_grace_seconds
        self._live_tasks: dict[str, _LiveBashTask] = {}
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

    def _to_snapshot(
        self,
        task: BackgroundTask,
        *,
        max_chars: int | None = None,
        live: _LiveBashTask | None = None,
    ) -> BackgroundTaskSnapshot:
        """将持久化或实时后台任务投影为脱敏、有界的 BackgroundTaskSnapshot。"""
        if live is not None:
            raw_tail, truncated = live.handle.output.snapshot(
                final=False, include_truncation_header=False
            )
            live_elapsed: float | None = monotonic() - live.started_monotonic
        else:
            raw_tail = task.output_tail
            truncated = task.output_truncated
            live_elapsed = None
        scrubbed_tail = redact_text(raw_tail)
        if max_chars is not None and max_chars >= 0 and len(scrubbed_tail) > max_chars:
            scrubbed_tail = scrubbed_tail[-max_chars:]
            truncated = True
        return BackgroundTaskSnapshot(
            task_id=task.id,
            kind=task.kind,
            status=task.status,
            summary=task.summary,
            content_trust=_trust_for_task_kind(task.kind),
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
            snapshots.append(
                BackgroundTaskSnapshot(
                    task_id=task.id,
                    kind=task.kind,
                    status=task.status,
                    summary=task.summary,
                    content_trust=_trust_for_task_kind(task.kind),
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

    def _flush_live_tail_if_changed(self, live: _LiveBashTask) -> None:
        """节流刷新活动任务的脱敏尾部输出到数据库。"""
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

    def _finalize_live_task(
        self,
        live: _LiveBashTask,
        *,
        status: TaskStatus,
        exit_code: int | None,
        error_message: str | None,
    ) -> BackgroundTask | None:
        """单一非重入终态落盘入口：单事务更新任务注册表并按规则幂等入队唤醒事件。"""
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
                    trust=_trust_for_task_kind(completed.kind),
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

    async def _terminate_live_tasks(
        self,
        targets: list[_LiveBashTask],
        *,
        terminal_status: Literal["cancelled", "interrupted"],
        error_message: str,
    ) -> None:
        """并发终止目标后台进程树并有界等待监控协程落盘收尾。"""
        if not targets:
            return
        for live in targets:
            live.stop_requested = True
            live.terminal_override = terminal_status
        await asyncio.gather(
            *(
                live.handle.terminate_and_wait(grace_seconds=self.cleanup_grace_seconds)
                for live in targets
            ),
            return_exceptions=True,
        )
        runners = [live.runner_task for live in targets if live.runner_task is not None]
        if runners:
            _, pending = await asyncio.wait(runners, timeout=self.cleanup_grace_seconds)
            for runner in pending:
                runner.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for live in targets:
            if not live.finalizing:
                self._finalize_live_task(
                    live,
                    status=terminal_status,
                    exit_code=None,
                    error_message=error_message,
                )

    async def stop_task(self, role_id: str, task_id: str) -> BackgroundTaskStopResult:
        """按角色范围幂等停止指定后台任务进程树，不向收件箱投递唤醒事件。"""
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
        """有界终止并等待指定角色名下全部活动后台进程树退出，确保释放工作区句柄。"""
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
        """在关闭数据库连接前终止全部活动进程树并标记为 interrupted，不触发任何唤醒。"""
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
