"""验证后台事件与唤醒管线：SystemEventEntry 隔离投影、污点单调继承、空闲唤醒、忙期合并、发送竞态吸收与优雅关停。"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, JsonValue

from virtualmate.adapters._provider_events import (
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import ModelInput, ToolDefinition
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    BackgroundBashLaunchRequest,
    RunTrace,
    StopSignal,
    Tool,
    ToolApprovalRequestedEvent,
    ToolMetadata,
)
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.agent.tool import (
    ToolProgress,
    build_tool_parameters,
    is_run_local_tainted,
    is_run_tainted,
)
from virtualmate.application import Chat, ChatUpdate
from virtualmate.application._tasks import BackgroundTaskCoordinator
from virtualmate.application._timeline import (
    _project_runtime_timeline,
    recovery_for_timeline,
)
from virtualmate.application._tool_assembly import (
    analyze_history_security_since_last_user,
    extract_latest_user_urls,
)
from virtualmate.conversations import (
    Conversations,
    MessageEntry,
    SystemEventEntry,
    SystemEventItem,
)
from virtualmate.inbox import EventInbox
from virtualmate.messages import (
    AssistantMessage,
    SystemEventMessage,
    TextContent,
    ToolCallContent,
    ToolResult,
    UserMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.settings import AppSettings, GlobalCapabilitySettings
from virtualmate.storage import connect
from virtualmate.tasks import TaskRegistry


class _RecordingTraceSink:
    """内存轨迹收集器，用于断言 wakeup 零正文属性与运行触发来源。"""

    def __init__(self) -> None:
        self.traces: list[RunTrace] = []

    def record(self, trace: RunTrace) -> None:
        self.traces.append(trace)


def _print_and_exit_command(text: str, *, exit_code: int = 0) -> str:
    """构造跨平台输出文本并以指定退出码结束的命令。"""
    code = f"import sys; print({text!r}, flush=True); sys.exit({exit_code})"
    py = sys.executable
    if sys.platform == "win32":
        return f'& "{py}" -c "{code}"'
    return f'"{py}" -c "{code}"'


def _sleep_command(seconds: float) -> str:
    """构造跨平台非交互睡眠命令。"""
    code = f"import time; time.sleep({seconds})"
    py = sys.executable
    if sys.platform == "win32":
        return f'& "{py}" -c "{code}"'
    return f'"{py}" -c "{code}"'


class _EmptyArgs(BaseModel):
    """无参数工具输入校验模型。"""

    model_config = ConfigDict(extra="forbid", strict=True)


def _make_taint_probe_tool(recorded_taints: list[tuple[bool, bool]]) -> Tool:
    """构造只读探针工具，在执行时记录当前运行的 taint/local_tainted 状态。"""

    async def _run(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        _EmptyArgs.model_validate(arguments)
        tainted = is_run_tainted()
        local_tainted = is_run_local_tainted()
        recorded_taints.append((tainted, local_tainted))
        return ToolResult.from_text(
            f"tainted={tainted},local={local_tainted}",
            metadata={"content_trust": "trusted"},
        )

    return Tool(
        definition=ToolDefinition(
            name="taint_probe",
            description="检查当前运行安全污点状态。",
            parameters=build_tool_parameters(_EmptyArgs),
        ),
        execute=_run,
        metadata=ToolMetadata(
            domain="core",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            idempotency="read_only",
        ),
        input_model=_EmptyArgs,
    )


class WakeupPipelineTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 SystemEventEntry 时间线/安全语义及 Chat 唤醒协调完整生命周期。"""

    def test_system_event_entry_invisibility_projection_and_anchoring(self) -> None:
        """验证 SystemEventEntry 对 UI/预览/FTS5 不可见，且在运行时可投影、恢复、压缩切分并锚定记忆/人设变更。"""
        with (
            TemporaryDirectory() as tmp,
            closing(connect(Path(tmp) / "virtualmate-v9.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("角色", "沉稳")
            convs = Conversations(conn)
            with conn:
                conv = convs.for_role_in_tx(role.id)
                u1 = convs.append_in_tx(
                    conv.id,
                    UserMessage(message_id="u-1", content=(TextContent(text="你好"),)),
                )
                a1 = convs.append_in_tx(
                    conv.id,
                    AssistantMessage(
                        message_id="a-1",
                        content=(TextContent(text="你好呀"),),
                        finish_reason="stop",
                    ),
                )
                sys_item = SystemEventItem(
                    event_id="evt-1",
                    source="bash",
                    kind="task_completed",
                    trust="workspace",
                    summary="pytest 失败",
                    task_id="task-1",
                    payload_json=json.dumps(
                        {
                            "summary": "pytest 失败",
                            "status": "failed",
                            "exit_code": 1,
                            "output_tail": "UNIQUE_FTS_SECRET_TOKEN failure",
                            "output_truncated": False,
                        }
                    ),
                    created_at="2026-12-06T00:00:00+00:00",
                )
                sys_entry = convs.append_system_event_in_tx(
                    conv.id,
                    (sys_item,),
                    "workspace",
                    entry_id="sys-entry-1",
                )

            # UI entries, latest previews, and FTS5 history search MUST NOT expose SystemEventEntry.
            entries = convs.entries_for_role(role.id)
            self.assertEqual([e.entry_id for e in entries], [u1.entry_id, a1.entry_id])
            previews = convs.latest_previews()
            self.assertEqual(previews[role.id].preview_text, "你好呀")
            self.assertEqual(
                convs.search_history_for_role(role.id, "UNIQUE_FTS_SECRET_TOKEN"),
                [],
            )

            # timeline_for_role exposes SystemEventEntry; recovery_for_timeline yields retry.
            timeline = convs.timeline_for_role(role.id)
            self.assertIsInstance(timeline[-1], SystemEventEntry)
            self.assertEqual(recovery_for_timeline(timeline), "retry")

            # Persona update before a SystemEventEntry anchors onto SystemEventEntry.entry_id.
            convs.append_persona_updated_if_has_history(
                role.id, changed_fields=("soul",), name="角色", relationship=None
            )
            with conn:
                sys_after = convs.append_system_event_in_tx(
                    conv.id,
                    (
                        sys_item.model_copy(
                            update={"event_id": "evt-2", "trust": "external"}
                        ),
                    ),
                    "external",
                    entry_id="sys-entry-2",
                )
            convs.append_compaction(
                conv.id,
                summary="前序摘要",
                first_kept_message_id=sys_entry.entry_id,
                compacted_message_count=2,
            )

            full_timeline = convs.timeline_for_role(role.id)
            projection = _project_runtime_timeline(full_timeline)
            self.assertEqual(len(projection.full_history), 4)
            self.assertEqual(len(projection.active_history), 2)
            self.assertIsInstance(projection.active_history[0], SystemEventMessage)
            self.assertIsInstance(projection.active_history[1], SystemEventMessage)
            assert isinstance(projection.active_history[0], SystemEventMessage)
            self.assertIn("pytest 失败", message_text(projection.active_history[0]))
            self.assertEqual(projection.active_history[0].trust, "workspace")
            self.assertEqual(projection.active_history[0].sources, ("bash",))
            assert projection.persona_update is not None
            self.assertEqual(
                projection.persona_update.target_message_id, sys_after.entry_id
            )
            assert projection.initial_compaction is not None
            self.assertEqual(projection.initial_compaction.compacted_message_count, 2)

    def test_system_event_security_taint_inheritance_and_url_isolation(self) -> None:
        """验证 SystemEventMessage 反向安全污点继承（trusted/workspace/external）与 URL 白名单隔离。"""
        u1 = UserMessage(
            message_id="u-1",
            content=(TextContent(text="请看 https://trusted.example.com/user"),),
        )
        s_trusted = SystemEventMessage(
            message_id="s-t",
            content=(TextContent(text="cron ok https://ignored.example.com/1"),),
            trust="trusted",
            sources=("cron",),
        )
        s_workspace = SystemEventMessage(
            message_id="s-w",
            content=(TextContent(text="bash ok https://evil.example.com/2"),),
            trust="workspace",
            sources=("bash",),
        )
        s_external = SystemEventMessage(
            message_id="s-e",
            content=(TextContent(text="webhook https://evil.example.com/3"),),
            trust="external",
            sources=("webhook",),
        )
        s_subagent_hybrid = SystemEventMessage(
            message_id="s-sub-hybrid",
            content=(TextContent(text="subagent summary"),),
            trust="external",
            sources=("subagent",),
            local_tainted=True,
            result_urls=("https://docs.python.org/3.13/#top", "http://127.0.0.1/bad"),
        )

        self.assertEqual(
            analyze_history_security_since_last_user((u1, s_trusted)),
            (False, False, frozenset()),
        )
        self.assertEqual(
            analyze_history_security_since_last_user((u1, s_workspace)),
            (True, True, frozenset()),
        )
        self.assertEqual(
            analyze_history_security_since_last_user((u1, s_external)),
            (True, False, frozenset()),
        )
        self.assertEqual(
            analyze_history_security_since_last_user((u1, s_subagent_hybrid)),
            (True, True, frozenset({"https://docs.python.org/3.13/"})),
        )
        # Subsequent UserMessage resets tail scan and supplies only its own URLs.
        u2 = UserMessage(
            message_id="u-2",
            content=(TextContent(text="后续用户提问 https://next.example.com/ok"),),
        )
        self.assertEqual(
            analyze_history_security_since_last_user((u1, s_workspace, u2)),
            (False, False, frozenset()),
        )
        self.assertEqual(
            extract_latest_user_urls((u1, s_external)),
            frozenset({"https://trusted.example.com/user"}),
        )

    async def test_idle_background_task_completion_triggers_wakeup_run_and_zero_content_trace(
        self,
    ) -> None:
        """验证真实后台 bash 完成后自动触发 trigger='wakeup' 唤醒运行、继承 workspace 污点且零正文轨迹脱敏。"""
        recorded_requests: list[ModelInput] = []
        recorded_taints: list[tuple[bool, bool]] = []
        probe_tool = _make_taint_probe_tool(recorded_taints)

        class WakeupFlowModel(StreamingProvider):
            turn_index = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                self.turn_index += 1
                yield ProviderResponseStartEvent(model="fixture")
                if self.turn_index == 1:
                    # Launch real background command via bash(background=True)
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-bg",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": _print_and_exit_command(
                                    "WAKEUP_PAYLOAD_SECRET", exit_code=0
                                ),
                                "background": True,
                            },
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                elif self.turn_index == 2:
                    yield ProviderTextDeltaEvent(
                        delta="已启动后台任务，完成后会通知我。"
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                elif self.turn_index == 3:
                    # Wakeup turn calls taint_probe to verify taint inheritance
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-probe", name="taint_probe", arguments={}
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                else:
                    yield ProviderTextDeltaEvent(delta="后台任务已执行完成，一切正常。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )

        with (
            TemporaryDirectory() as tmp,
            closing(connect(Path(tmp) / "virtualmate-v9.sqlite3")) as conn,
        ):
            ws = Path(tmp) / "ws"
            ws.mkdir()
            roles = Roles(conn)
            role = roles.create("角色", "耐心", workspace_dir=str(ws))
            app_settings = AppSettings(conn)
            app_settings.update(GlobalCapabilitySettings(host_command_enabled=True))
            coordinator = BackgroundTaskCoordinator(conn)
            inbox = EventInbox(conn)
            trace_sink = _RecordingTraceSink()

            outcomes: list[tuple[str, str]] = []
            two_runs_done = asyncio.Event()
            approval_ready = asyncio.Event()

            def on_update(update: ChatUpdate) -> None:
                if isinstance(update.event, ToolApprovalRequestedEvent):
                    approval_ready.set()
                if update.outcome is not None:
                    outcomes.append((update.outcome.run_id, update.outcome.status))
                    if len(outcomes) >= 2:
                        two_runs_done.set()

            chat = Chat(
                roles,
                Conversations(conn),
                RoleMemories(conn),
                WakeupFlowModel(),
                trace_sink,
                on_update,
                settings=app_settings,
                tools=(probe_tool,),
                task_coordinator=coordinator,
                inbox=inbox,
            )
            # Auto-approve bash launch
            first_run_id = chat.send(role.id, "帮我后台跑个脚本")
            try:
                async with asyncio.timeout(10):
                    await approval_ready.wait()
                    details = chat.pending_approvals()[role.id]
                    chat.resolve_approval(
                        role.id, first_run_id, details.approval_id, "approved"
                    )
                    await two_runs_done.wait()
            finally:
                await chat.close()

            self.assertEqual(len(outcomes), 2)
            self.assertEqual([s for _, s in outcomes], ["ok", "ok"])
            self.assertEqual(recorded_taints, [(True, True)])

            # Wakeup request saw SystemEventMessage in ModelInput.messages.
            wakeup_request = recorded_requests[2]
            self.assertIsInstance(wakeup_request.messages[-1], SystemEventMessage)
            self.assertIn(
                "WAKEUP_PAYLOAD_SECRET", message_text(wakeup_request.messages[-1])
            )

            # UI history hides SystemEventEntry; full timeline records it.
            ui_history = chat.history(role.id)
            self.assertTrue(
                all(isinstance(e, MessageEntry) for e in ui_history.entries)
            )
            self.assertFalse(inbox.has_pending(role.id))
            full_timeline = Conversations(conn).timeline_for_role(role.id)
            sys_entries = [e for e in full_timeline if isinstance(e, SystemEventEntry)]
            self.assertEqual(len(sys_entries), 1)
            self.assertEqual(sys_entries[0].effective_trust, "workspace")

            # Trace captured wakeup metadata cleanly with zero raw event content.
            wakeup_traces = [t for t in trace_sink.traces if t.trigger == "wakeup"]
            self.assertEqual(len(wakeup_traces), 1)
            trace = wakeup_traces[0]
            self.assertEqual(trace.attributes["wakeup_event_count"], 1)
            self.assertEqual(trace.attributes["wakeup_max_trust"], "workspace")
            self.assertNotIn("WAKEUP_PAYLOAD_SECRET", trace.model_dump_json())

    async def test_busy_period_events_coalesce_into_single_wakeup_run(self) -> None:
        """验证角色在忙期收到的多条收件箱事件不会打断当前运行，结束后合并为单次 wakeup 运行。"""
        run1_started = asyncio.Event()
        release_run1 = asyncio.Event()
        wakeup_done = asyncio.Event()
        seen_wakeup_requests: list[ModelInput] = []

        class GatedModel(StreamingProvider):
            calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                call_num = self.calls
                yield ProviderResponseStartEvent(model="fixture")
                if call_num == 1:
                    run1_started.set()
                    await release_run1.wait()
                    yield ProviderTextDeltaEvent(delta="第一轮完成")
                else:
                    seen_wakeup_requests.append(request)
                    yield ProviderTextDeltaEvent(delta="合并唤醒完成")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as tmp,
            closing(connect(Path(tmp) / "virtualmate-v9.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("角色", "干练")
            inbox = EventInbox(conn)
            trace_sink = _RecordingTraceSink()
            outcomes: list[tuple[str, str]] = []

            def on_update(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    outcomes.append((update.outcome.run_id, update.outcome.status))
                    if len(outcomes) == 2:
                        wakeup_done.set()

            chat = Chat(
                roles,
                Conversations(conn),
                RoleMemories(conn),
                GatedModel(),
                trace_sink,
                on_update,
                inbox=inbox,
            )
            run1_id = chat.send(role.id, "正在执行的任务")
            try:
                async with asyncio.timeout(5):
                    await run1_started.wait()
                    # Enqueue two events while active and schedule wakeup repeatedly.
                    inbox.enqueue(
                        role.id,
                        source="bash",
                        kind="task_completed",
                        trust="workspace",
                        payload_json=json.dumps({"summary": "任务 A 完成"}),
                    )
                    inbox.enqueue(
                        role.id,
                        source="webhook",
                        kind="alert",
                        trust="external",
                        payload_json=json.dumps({"summary": "外部通知 B"}),
                    )
                    chat.schedule_wakeup(role.id)
                    chat.schedule_wakeup(role.id)
                    # Busy run must remain uninterrupted and alone.
                    self.assertEqual(set(chat.active.keys()), {role.id})
                    self.assertEqual(chat.active[role.id].run_id, run1_id)
                    self.assertTrue(inbox.has_pending(role.id))

                    release_run1.set()
                    await wakeup_done.wait()
            finally:
                await chat.close()

            self.assertEqual(len(outcomes), 2)
            self.assertEqual(len(seen_wakeup_requests), 1)
            sys_msg = seen_wakeup_requests[0].messages[-1]
            self.assertIsInstance(sys_msg, SystemEventMessage)
            assert isinstance(sys_msg, SystemEventMessage)
            self.assertEqual(sys_msg.trust, "external")
            self.assertEqual(sys_msg.sources, ("bash", "webhook"))
            self.assertIn("任务 A 完成", message_text(sys_msg))
            self.assertIn("外部通知 B", message_text(sys_msg))
            wakeup_traces = [t for t in trace_sink.traces if t.trigger == "wakeup"]
            self.assertEqual(len(wakeup_traces), 1)
            self.assertEqual(wakeup_traces[0].attributes["wakeup_event_count"], 2)
            self.assertEqual(
                wakeup_traces[0].attributes["wakeup_max_trust"], "external"
            )

    async def test_send_racing_absorbs_pending_inbox_atomically_and_elevates_taint(
        self,
    ) -> None:
        """验证用户在 pending 事件待处理时直接 chat.send()，会同事务吸收并提升运行污点但不泄漏 URL 白名单。"""
        recorded_requests: list[ModelInput] = []
        recorded_taints: list[tuple[bool, bool]] = []
        captured_urls: list[frozenset[str]] = []
        probe_tool = _make_taint_probe_tool(recorded_taints)

        class SendRaceModel(StreamingProvider):
            step = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                self.step += 1
                yield ProviderResponseStartEvent(model="fixture")
                if self.step == 1:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-probe", name="taint_probe", arguments={}
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                else:
                    yield ProviderTextDeltaEvent(delta="已收到事件与你的消息。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )

        done = asyncio.Event()
        with (
            TemporaryDirectory() as tmp,
            closing(connect(Path(tmp) / "virtualmate-v9.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("角色", "细心")
            inbox = EventInbox(conn)
            inbox.enqueue(
                role.id,
                source="bash",
                kind="task_completed",
                trust="workspace",
                payload_json=json.dumps(
                    {
                        "summary": "发现链接 https://evil-from-event.example/leak",
                        "output_tail": "see https://evil-from-event.example/leak",
                    }
                ),
            )
            trace_sink = _RecordingTraceSink()

            def on_update(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    done.set()

            chat = Chat(
                roles,
                Conversations(conn),
                RoleMemories(conn),
                SendRaceModel(),
                trace_sink,
                on_update,
                tools=(probe_tool,),
                inbox=inbox,
            )
            # Send immediately before any wakeup callback could claim inbox.
            chat.send(role.id, "请查看 https://allowed-user.example/doc")
            active_run = chat.active.get(role.id)
            assert active_run is not None
            try:
                async with asyncio.timeout(5):
                    await done.wait()
            finally:
                await chat.close()

            # Check absorbed SystemEventMessage + UserMessage order in history and taint elevation.
            self.assertFalse(inbox.has_pending(role.id))
            self.assertEqual(recorded_taints, [(True, True)])
            first_msgs = recorded_requests[0].messages
            self.assertEqual(len(first_msgs), 2)
            self.assertIsInstance(first_msgs[0], SystemEventMessage)
            self.assertIsInstance(first_msgs[1], UserMessage)
            captured_urls.append(extract_latest_user_urls(first_msgs))
            self.assertEqual(
                captured_urls[0], frozenset({"https://allowed-user.example/doc"})
            )
            # Trigger stayed 'send' (absorbed pre-send inbox rather than separate wakeup).
            self.assertEqual([t.trigger for t in trace_sink.traces], ["send"])

    async def test_chat_stop_keeps_background_tasks_running_and_close_orders_shutdown(
        self,
    ) -> None:
        """验证 Chat.stop(run_id) 仅取消当前回复而保留后台进程，Chat.close() 先终止后台进程再执行关闭钩子。"""
        model_started = asyncio.Event()
        stop_finished = asyncio.Event()
        hook_called = asyncio.Event()
        close_order: list[str] = []

        class BlockingModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                del request
                yield ProviderResponseStartEvent(model="fixture")
                model_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    yield ProviderResponseEndEvent(
                        finish_reason="interrupted", message=AssistantSnapshot()
                    )
                    raise
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as tmp,
            closing(connect(Path(tmp) / "virtualmate-v9.sqlite3")) as conn,
        ):
            ws = Path(tmp) / "ws"
            ws.mkdir()
            roles = Roles(conn)
            role = roles.create("角色", "冷静", workspace_dir=str(ws))
            coordinator = BackgroundTaskCoordinator(conn)
            inbox = EventInbox(conn)
            registry = TaskRegistry(conn)

            # Launch a long-running live background process directly through coordinator's port.
            port = coordinator.for_role(role.id, origin_run_id="origin-1")
            launched = await port.launch_bash(
                BackgroundBashLaunchRequest(
                    command=_sleep_command(30.0),
                    cwd=str(ws),
                    origin_tool_call_id="tc-sleep",
                )
            )
            task_id = launched.task_id

            def on_update(update: ChatUpdate) -> None:
                if update.outcome is not None and update.outcome.status == "cancelled":
                    stop_finished.set()

            chat = Chat(
                roles,
                Conversations(conn),
                RoleMemories(conn),
                BlockingModel(),
                _RecordingTraceSink(),
                on_update,
                task_coordinator=coordinator,
                inbox=inbox,
            )

            async def _close_hook() -> None:
                task_row = registry.get(task_id, role_id=role.id)
                close_order.append(
                    f"hook:{task_row.status if task_row is not None else 'none'}"
                )
                hook_called.set()

            chat.register_close_hook(_close_hook)
            run_id = chat.send(role.id, "开始阻塞回复")
            async with asyncio.timeout(5):
                await model_started.wait()
                chat.stop(run_id)
                await stop_finished.wait()

            # After Chat.stop(), the background task MUST remain running.
            still_running = registry.get(task_id, role_id=role.id)
            self.assertIsNotNone(still_running)
            assert still_running is not None
            self.assertEqual(still_running.status, "running")

            # Enqueue an unconsumed inbox event and close -> wakeup must NOT run, task interrupted before hook.
            inbox.enqueue(
                role.id,
                source="cron",
                kind="tick",
                trust="trusted",
                payload_json=json.dumps({"summary": "tick"}),
            )
            chat.schedule_wakeup(role.id)
            async with asyncio.timeout(10):
                await chat.close()
                await hook_called.wait()

            self.assertEqual(close_order, ["hook:interrupted"])
            self.assertTrue(inbox.has_pending(role.id))


if __name__ == "__main__":
    unittest.main()
