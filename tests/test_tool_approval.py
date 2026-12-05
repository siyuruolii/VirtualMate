"""验证 Slice 2 顺序审批交互、轮次事件映射、污点升级、循环熔断与零正文 Trace 观测。"""

from __future__ import annotations

import asyncio
import os
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import JsonValue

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
    AgentEvent,
    ApprovalDetails,
    ApprovalResolution,
    RoleProfile,
    RunPermissionPolicy,
    RunTrace,
    StopSignal,
    Tool,
    ToolApprovalRequestedEvent,
    ToolApprovalResolvedEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolMetadata,
    TraceCaptureConfig,
    local_time_tool,
    run_observed_turn,
    run_turn,
    workspace_tools,
)
from virtualmate.agent.provider_events import AssistantSnapshot, CompletionReason
from virtualmate.application import Chat, ChatUpdate
from virtualmate.conversations import Conversations
from virtualmate.messages import (
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect


class _RecordingTraceSink:
    """在内存中收集已提交的 RunTrace 以便断言。"""

    def __init__(self) -> None:
        self.traces: list[RunTrace] = []

    def record(self, trace: RunTrace) -> None:
        self.traces.append(trace)


class _ScriptedModel(StreamingProvider):
    """按预设轮次响应工具调用或文本的模型替身，记录每次请求的完整 ModelInput。"""

    def __init__(
        self,
        rounds: list[tuple[ToolCallContent, ...] | str],
        *,
        tool_finish_reason: CompletionReason = "tool_calls",
    ) -> None:
        self.rounds = rounds
        self.tool_finish_reason = tool_finish_reason
        self.requests: list[ModelInput] = []

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        reply = self.rounds[len(self.requests)]
        self.requests.append(request)
        yield ProviderResponseStartEvent(model="fixture")
        if isinstance(reply, str):
            yield ProviderTextDeltaEvent(delta=reply)
            yield ProviderResponseEndEvent(
                finish_reason="stop", message=AssistantSnapshot()
            )
        else:
            for item in reply:
                yield ProviderToolCallEvent(tool_call=item)
            yield ProviderResponseEndEvent(
                finish_reason=self.tool_finish_reason, message=AssistantSnapshot()
            )


class _QueueApprovalGate:
    """支持逐次排队消费与断言审批顺序的内存审批门控。"""

    def __init__(self, decisions: list[ApprovalResolution]) -> None:
        self._decisions = list(decisions)
        self.opened: list[ApprovalDetails] = []
        self.closed: list[str] = []

    def open_request(self, details: ApprovalDetails) -> None:
        self.opened.append(details)

    async def wait_decision(
        self, approval_id: str, stop: StopSignal
    ) -> ApprovalResolution:
        if stop.is_set():
            return ApprovalResolution(decision="interrupted")
        return self._decisions.pop(0)

    def close_request(self, approval_id: str) -> None:
        self.closed.append(approval_id)


def _bash_cmd(text: str, exit_code: int = 0) -> str:
    if os.name == "nt":
        return f"[Console]::Error.WriteLine('{text}'); exit {exit_code}"
    return f"echo '{text}' >&2; exit {exit_code}"


class ToolApprovalTest(unittest.IsolatedAsyncioTestCase):
    """覆盖顺序审批、拒绝自愈、停止中断、污点升级、loop_guard 熔断与零正文轨迹。"""

    async def test_chat_approval_approve_executes_and_persists_paired_batch(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            project = Path(directory) / "proj"
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)

            roles = Roles(connection)
            conversations = Conversations(connection)
            role = roles.create("小岚", "温和务实")
            sink = _RecordingTraceSink()

            cmd = _bash_cmd("approved-ok", exit_code=0)
            model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="call-b1",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": cmd,
                                "timeout": 5,
                                "intent": "打印审批测试 token=ghp_1234567890abcdef1234",
                            },
                        ),
                    ),
                    "命令执行完毕。",
                ]
            )

            updates: list[ChatUpdate] = []
            pending_event = asyncio.Event()
            ended = asyncio.Event()
            requested: ToolApprovalRequestedEvent | None = None

            def notify(update: ChatUpdate) -> None:
                nonlocal requested
                updates.append(update)
                if isinstance(update.event, ToolApprovalRequestedEvent):
                    requested = update.event
                    pending_event.set()
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                model,
                sink,
                notify,
                tools=workspace_tools(project),
            )
            run_id = chat.start(role.id, text="请运行命令")
            try:
                async with asyncio.timeout(5):
                    await pending_event.wait()
                    assert requested is not None
                    # 审批挂起期间：已即时推送 RequestedEvent，但 ADR 0007 批次尚未写库
                    self.assertEqual(requested.tool_name, "bash")
                    self.assertEqual(requested.domain, "host_command")
                    self.assertEqual(requested.risk_level, "L3")
                    self.assertEqual(requested.display["command"], cmd)
                    self.assertEqual(requested.display["cwd"], str(ws.resolve()))
                    self.assertFalse(requested.tainted)
                    self.assertIsNotNone(requested.claimed_intent)
                    assert requested.claimed_intent is not None
                    self.assertNotIn(
                        "ghp_1234567890abcdef1234", requested.claimed_intent
                    )
                    self.assertEqual(len(conversations.entries_for_role(role.id)), 1)

                    # 未知/过期/跨运行/非法决策校验均应抛出明确异常
                    with self.assertRaises(ValueError):
                        chat.resolve_approval(role.id, run_id, "unknown-id", "approved")
                    with self.assertRaises(ValueError):
                        chat.resolve_approval(
                            role.id, "wrong-run", requested.approval_id, "approved"
                        )
                    with self.assertRaises(ValueError):
                        chat.resolve_approval(
                            "wrong-role", run_id, requested.approval_id, "approved"
                        )

                    chat.resolve_approval(
                        role.id, run_id, requested.approval_id, "approved"
                    )
                    await ended.wait()
            finally:
                await chat.close()

            # 审批结束后再提交同一 approval_id 必须被拒绝
            with self.assertRaises(ValueError):
                assert requested is not None
                chat.resolve_approval(
                    role.id, run_id, requested.approval_id, "approved"
                )

            resolved = [
                u.event
                for u in updates
                if isinstance(u.event, ToolApprovalResolvedEvent)
            ]
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].decision, "approved")
            starts = [
                u.event for u in updates if isinstance(u.event, ToolExecutionStartEvent)
            ]
            self.assertEqual(len(starts), 1)
            self.assertIsNotNone(starts[0].intent)
            entries = conversations.entries_for_role(role.id)
            self.assertEqual(
                [type(e.message).__name__ for e in entries],
                [
                    "UserMessage",
                    "AssistantMessage",
                    "ToolResultMessage",
                    "AssistantMessage",
                ],
            )
            tool_msg = entries[2].message
            assert isinstance(tool_msg, ToolResultMessage)
            self.assertFalse(tool_msg.is_error)
            self.assertIn("approved-ok", message_text(tool_msg))

            trace = sink.traces[0]
            approval_spans = [s for s in trace.spans if s.operation == "tool_approval"]
            self.assertEqual(len(approval_spans), 1)
            self.assertEqual(approval_spans[0].status, "ok")
            self.assertEqual(approval_spans[0].attributes["decision"], "approved")
            self.assertEqual(approval_spans[0].attributes["domain"], "host_command")
            self.assertEqual(approval_spans[0].attributes["risk_level"], "L3")
            self.assertEqual(approval_spans[0].attributes["source"], "builtin")
            self.assertFalse(approval_spans[0].attributes["tainted"])
            self.assertGreaterEqual(float(approval_spans[0].attributes["wait_ms"]), 0.0)  # type: ignore[arg-type]

    async def test_chat_approval_reject_with_reason_recovers_and_keeps_zero_content_trace(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            project = Path(directory) / "proj"
            (project / ".virtualmate" / "workspace").mkdir(parents=True)
            roles = Roles(connection)
            conversations = Conversations(connection)
            role = roles.create("小岚", "温和务实")
            sink = _RecordingTraceSink()

            executed = False

            async def track_bash(
                _args: dict[str, JsonValue], _report: object, _stop: object
            ) -> ToolResult:
                nonlocal executed
                executed = True
                return ToolResult.from_text("should not run")

            bash_stub = Tool(
                definition=ToolDefinition(
                    name="bash",
                    description="bash",
                    parameters={"type": "object", "properties": {}},
                ),
                execute=track_bash,
                metadata=ToolMetadata(
                    domain="host_command",
                    risk_level="L3",
                    requires_approval_always=True,
                    content_trust="workspace",
                    mutates_workspace=True,
                ),
                workspace=(project / ".virtualmate" / "workspace"),
            )

            secret_cmd = "echo SECRET_CMD_LITERAL"
            secret_intent = "SECRET_INTENT_PHRASE"
            reject_reason = "SECRET_REJECT_REASON_不可执行"
            model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="call-rej",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": secret_cmd,
                                "timeout": 5,
                                "intent": secret_intent,
                            },
                        ),
                    ),
                    "明白，已按你的要求放弃执行命令。",
                ]
            )

            pending_event = asyncio.Event()
            ended = asyncio.Event()
            requested: ToolApprovalRequestedEvent | None = None
            seen_events: list[AgentEvent] = []

            def notify(update: ChatUpdate) -> None:
                nonlocal requested
                if update.event is not None:
                    seen_events.append(update.event)
                if isinstance(update.event, ToolApprovalRequestedEvent):
                    requested = update.event
                    pending_event.set()
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                model,
                sink,
                notify,
                tools=(bash_stub,),
                capture=TraceCaptureConfig(capture_content=False),
            )
            run_id = chat.start(role.id, text="试一下命令")
            try:
                async with asyncio.timeout(5):
                    await pending_event.wait()
                    assert requested is not None
                    chat.resolve_approval(
                        role.id,
                        run_id,
                        requested.approval_id,
                        "rejected",
                        reason=reject_reason,
                    )
                    await ended.wait()
            finally:
                await chat.close()

            self.assertFalse(executed)
            self.assertEqual(len(model.requests), 2)
            round2_tool_msg = model.requests[1].messages[-1]
            assert isinstance(round2_tool_msg, ToolResultMessage)
            self.assertTrue(round2_tool_msg.is_error)
            self.assertEqual(round2_tool_msg.metadata["error_type"], "denied")
            self.assertEqual(round2_tool_msg.metadata["approval_decision"], "rejected")
            self.assertIn(reject_reason, message_text(round2_tool_msg))

            resolved = [
                e for e in seen_events if isinstance(e, ToolApprovalResolvedEvent)
            ]
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].decision, "rejected")
            self.assertEqual(resolved[0].reason, reject_reason)

            # TraceObserver zero-content check
            trace = sink.traces[0]
            self.assertFalse(trace.content_captured)
            serialized = trace.model_dump_json()
            for leaked in (secret_cmd, secret_intent, reject_reason):
                self.assertNotIn(leaked, serialized)
            approval_span = next(
                s for s in trace.spans if s.operation == "tool_approval"
            )
            self.assertEqual(approval_span.attributes["decision"], "rejected")

    async def test_serial_multi_tool_approvals_queue_strictly_one_at_a_time(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            project = Path(directory)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            events: list[AgentEvent] = []
            gate = _QueueApprovalGate(
                [
                    ApprovalResolution(decision="approved"),
                    ApprovalResolution(decision="rejected", reason="第二个不用跑"),
                ]
            )
            model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="b1",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": _bash_cmd("first-ran"),
                                "timeout": 5,
                            },
                        ),
                        ToolCallContent(
                            tool_call_id="b2",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": _bash_cmd("second-never"),
                                "timeout": 5,
                            },
                        ),
                    ),
                    "第一个已运行，第二个已取消。",
                ]
            )
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"host_command"}),
                workspace_root=ws,
            )
            trace = await run_observed_turn(
                RoleProfile(name="小岚", soul="温和"),
                (),
                model=model,
                tools=workspace_tools(project),
                policy=policy,
                approval_gate=gate,
                on_event=events.append,
            )
            self.assertEqual(trace.status, "ok")
            self.assertEqual(len(gate.opened), 2)
            self.assertEqual(len(gate.closed), 2)
            # 严格串行：b1 的 ToolExecutionEndEvent 必须早于 b2 的 ToolApprovalRequestedEvent
            b1_end_idx = next(
                i
                for i, e in enumerate(events)
                if isinstance(e, ToolExecutionEndEvent) and e.tool_call_id == "b1"
            )
            b2_req_idx = next(
                i
                for i, e in enumerate(events)
                if isinstance(e, ToolApprovalRequestedEvent) and e.tool_call_id == "b2"
            )
            self.assertLess(b1_end_idx, b2_req_idx)
            approval_spans = [s for s in trace.spans if s.operation == "tool_approval"]
            self.assertEqual(
                [s.attributes["decision"] for s in approval_spans],
                ["approved", "rejected"],
            )

    async def test_stop_and_close_interrupt_pending_approval_with_adr0007_atomic_persistence(
        self,
    ) -> None:
        for mode in ("stop", "close"):
            with (
                self.subTest(mode=mode),
                TemporaryDirectory() as directory,
                closing(connect(Path(directory) / "chat.sqlite3")) as connection,
            ):
                project = Path(directory) / "proj"
                (project / ".virtualmate" / "workspace").mkdir(parents=True)
                roles = Roles(connection)
                conversations = Conversations(connection)
                role = roles.create("小岚", "温和")
                sink = _RecordingTraceSink()

                model = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="b1",
                                name="bash",
                                arguments={
                                    "cwd": ".",
                                    "command": _bash_cmd("never1"),
                                    "timeout": 5,
                                },
                            ),
                            ToolCallContent(
                                tool_call_id="b2",
                                name="bash",
                                arguments={
                                    "cwd": ".",
                                    "command": _bash_cmd("never2"),
                                    "timeout": 5,
                                },
                            ),
                        )
                    ]
                )

                pending = asyncio.Event()
                ended = asyncio.Event()
                updates: list[ChatUpdate] = []

                def notify(update: ChatUpdate) -> None:
                    updates.append(update)
                    if isinstance(update.event, ToolApprovalRequestedEvent):
                        pending.set()
                    if update.outcome is not None:
                        ended.set()

                chat = Chat(
                    roles,
                    conversations,
                    RoleMemories(connection),
                    model,
                    sink,
                    notify,
                    tools=workspace_tools(project),
                )
                run_id = chat.start(role.id, text="中断测试")
                try:
                    async with asyncio.timeout(5):
                        await pending.wait()
                        if mode == "stop":
                            chat.stop(run_id)
                            await ended.wait()
                        else:
                            await chat.close()
                finally:
                    await chat.close()

                resolved = [
                    u.event
                    for u in updates
                    if isinstance(u.event, ToolApprovalResolvedEvent)
                ]
                self.assertEqual(len(resolved), 1)
                self.assertEqual(resolved[0].decision, "interrupted")

                outcome = next(u.outcome for u in updates if u.outcome is not None)
                self.assertEqual(outcome.status, "cancelled")
                self.assertEqual(outcome.recovery, "continue")

                # ADR 0007 成对原子提交：[UserMessage, AssistantMessage, ToolResult(b1), ToolResult(b2)]
                entries = conversations.entries_for_role(role.id)
                self.assertEqual(
                    [type(e.message).__name__ for e in entries],
                    [
                        "UserMessage",
                        "AssistantMessage",
                        "ToolResultMessage",
                        "ToolResultMessage",
                    ],
                )
                for msg in entries[2:]:
                    assert isinstance(msg.message, ToolResultMessage)
                    self.assertTrue(msg.message.is_error)
                    self.assertEqual(
                        msg.message.metadata.get("error_type"), "interrupted"
                    )

                trace = sink.traces[0]
                self.assertEqual(trace.status, "cancelled")
                self.assertEqual(trace.stop_reason, "cancelled")
                approval_span = next(
                    s for s in trace.spans if s.operation == "tool_approval"
                )
                self.assertEqual(approval_span.status, "cancelled")
                self.assertEqual(approval_span.attributes["decision"], "interrupted")

    async def test_same_turn_taint_escalation_and_continue_taint_inheritance(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            project = Path(directory) / "proj"
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            (ws / "readme.txt").write_text("untrusted workspace note", encoding="utf-8")

            async def fake_web_fetch(
                args: dict[str, JsonValue], _report: object, _stop: object
            ) -> ToolResult:
                return ToolResult.from_text(f"fetched:{args['url']}")

            web_tool = Tool(
                definition=ToolDefinition(
                    name="web_fetch",
                    description="fetch",
                    parameters={"type": "object", "properties": {}},
                ),
                execute=fake_web_fetch,
                metadata=ToolMetadata(
                    domain="web",
                    risk_level="L2",
                    content_trust="external",
                ),
            )
            gate = _QueueApprovalGate([ApprovalResolution(decision="approved")])
            events: list[AgentEvent] = []
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"workspace_read", "web"}),
                workspace_root=ws,
                user_provided_urls=frozenset({"https://example.com/allowed?a=1"}),
            )
            model = _ScriptedModel(
                [
                    (
                        # 1) read 产生输出 -> 立即将同轮标记为 tainted
                        ToolCallContent(
                            tool_call_id="r1",
                            name="read_file",
                            arguments={"path": "readme.txt"},
                        ),
                        # 2) 用户原文提供的 URL（忽略 #fragment）在污点状态下仍自动放行
                        ToolCallContent(
                            tool_call_id="w-user",
                            name="web_fetch",
                            arguments={"url": "https://example.com/allowed?a=1#sec"},
                        ),
                        # 3) 同轮非用户原文 URL（含追加参数）在 read 后立即升级审批并附 taint_warning
                        ToolCallContent(
                            tool_call_id="w-new",
                            name="web_fetch",
                            arguments={"url": "https://example.com/allowed?a=1&leak=1"},
                        ),
                    ),
                    "已完成抓取。",
                ]
            )
            trace = await run_observed_turn(
                RoleProfile(name="小岚", soul="温和"),
                (),
                model=model,
                tools=(*workspace_tools(project), web_tool),
                policy=policy,
                approval_gate=gate,
                on_event=events.append,
            )
            self.assertEqual(trace.status, "ok")
            reqs = [e for e in events if isinstance(e, ToolApprovalRequestedEvent)]
            self.assertEqual(len(reqs), 1)
            self.assertEqual(reqs[0].tool_call_id, "w-new")
            self.assertTrue(reqs[0].tainted)
            self.assertIsNotNone(reqs[0].taint_warning)
            assert reqs[0].taint_warning is not None
            self.assertIn("read_file", reqs[0].taint_warning)

            # Part B: Chat 中 bash 非零退出后中断，再 continue 仍保持 tainted=True
            with closing(connect(Path(directory) / "chat.sqlite3")) as connection:
                roles = Roles(connection)
                conversations = Conversations(connection)
                role = roles.create("小岚", "温和")
                sink = _RecordingTraceSink()

                chat_model = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="b-fail",
                                name="bash",
                                arguments={
                                    "cwd": ".",
                                    "command": _bash_cmd("nonzero-err", exit_code=2),
                                    "timeout": 5,
                                },
                            ),
                            ToolCallContent(
                                tool_call_id="b-after",
                                name="bash",
                                arguments={
                                    "cwd": ".",
                                    "command": _bash_cmd("second-cmd", exit_code=0),
                                    "timeout": 5,
                                },
                            ),
                        ),
                        (
                            ToolCallContent(
                                tool_call_id="b-cont",
                                name="bash",
                                arguments={
                                    "cwd": ".",
                                    "command": _bash_cmd("cont-cmd", exit_code=0),
                                    "timeout": 5,
                                },
                            ),
                        ),
                        "续跑完成。",
                    ]
                )

                pending_reqs: list[ToolApprovalRequestedEvent] = []
                req_arrived = asyncio.Event()
                run_ended = asyncio.Event()

                def on_chat_update(update: ChatUpdate) -> None:
                    if isinstance(update.event, ToolApprovalRequestedEvent):
                        pending_reqs.append(update.event)
                        req_arrived.set()
                    if update.outcome is not None:
                        run_ended.set()

                chat = Chat(
                    roles,
                    conversations,
                    RoleMemories(connection),
                    chat_model,
                    sink,
                    on_chat_update,
                    tools=workspace_tools(project),
                )
                try:
                    async with asyncio.timeout(5):
                        r1_id = chat.start(role.id, text="跑命令")
                        await req_arrived.wait()
                        req_arrived.clear()
                        self.assertFalse(pending_reqs[-1].tainted)
                        chat.resolve_approval(
                            role.id, r1_id, pending_reqs[-1].approval_id, "approved"
                        )
                        # b-fail 非零退出但有输出 -> b-after 立即升级为 tainted=True
                        await req_arrived.wait()
                        req_arrived.clear()
                        self.assertTrue(pending_reqs[-1].tainted)
                        assert pending_reqs[-1].taint_warning is not None
                        self.assertIn("bash", pending_reqs[-1].taint_warning)
                        chat.stop(r1_id)
                        await run_ended.wait()
                        run_ended.clear()

                        # 点击继续：必须继承同用户消息后的污点状态
                        r2_id = chat.start(role.id, recovery="continue")
                        await req_arrived.wait()
                        req_arrived.clear()
                        self.assertTrue(pending_reqs[-1].tainted)
                        chat.resolve_approval(
                            role.id, r2_id, pending_reqs[-1].approval_id, "approved"
                        )
                        await run_ended.wait()
                finally:
                    await chat.close()

    async def test_loop_guard_third_warn_and_fourth_finalize_turn_wrap_up(self) -> None:
        model = _ScriptedModel(
            [
                (
                    ToolCallContent(
                        tool_call_id="t1",
                        name="get_local_time",
                        arguments={"intent": "第一次"},
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="t2",
                        name="get_local_time",
                        arguments={"intent": "第二次"},
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="t3",
                        name="get_local_time",
                        arguments={"intent": "第三次"},
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="t4",
                        name="get_local_time",
                        arguments={"intent": "第四次"},
                    ),
                    ToolCallContent(
                        tool_call_id="t5-skipped",
                        name="get_local_time",
                        arguments={},
                    ),
                ),
                "已停止重复查询并直接回复。",
            ]
        )
        events: list[AgentEvent] = []
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (),
            model=model,
            tools=(local_time_tool(),),
            on_event=events.append,
        )
        self.assertEqual(trace.status, "ok")
        self.assertEqual(len(model.requests), 5)
        # 前 4 轮工具定义保持冻结，第 5 轮收尾轮必须传入 tools=()
        for idx in range(4):
            self.assertEqual(
                [d.name for d in model.requests[idx].tools], ["get_local_time"]
            )
        self.assertEqual(model.requests[4].tools, ())

        tool_results = [
            e.message
            for e in events
            if e.type == "message_end" and isinstance(e.message, ToolResultMessage)
        ]
        self.assertEqual(len(tool_results), 5)
        self.assertEqual(
            [r.is_error for r in tool_results], [False, False, True, True, True]
        )
        self.assertEqual(tool_results[2].metadata.get("error_type"), "denied")
        self.assertEqual(tool_results[2].metadata.get("veto_code"), "loop_guard")
        self.assertEqual(tool_results[3].metadata.get("error_type"), "denied")
        self.assertEqual(tool_results[4].metadata.get("error_type"), "denied")
        self.assertEqual(tool_results[4].metadata.get("veto_code"), "loop_guard")

        tool_spans = [s for s in trace.spans if s.operation == "execute_tool"]
        self.assertEqual(len(tool_spans), 5)
        self.assertFalse(tool_spans[0].attributes["loop_guard_triggered"])
        self.assertIsNone(tool_spans[0].attributes.get("veto_code"))
        self.assertTrue(tool_spans[2].attributes["loop_guard_triggered"])
        self.assertEqual(tool_spans[2].attributes["veto_code"], "loop_guard")
        self.assertTrue(tool_spans[3].attributes["loop_guard_triggered"])
        self.assertTrue(tool_spans[4].attributes["skipped"])
        self.assertTrue(tool_spans[4].attributes["loop_guard_triggered"])
        self.assertEqual(tool_spans[4].attributes["veto_code"], "loop_guard")

    async def test_prompt_cache_request_tools_frozen_and_canonical_order(self) -> None:
        with TemporaryDirectory() as directory:
            project = Path(directory)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            (ws / "a.txt").write_text("hello", encoding="utf-8")

            ws_tools = workspace_tools(project)
            ext_tool = Tool(
                definition=ToolDefinition(
                    name="ext_mcp",
                    description="external",
                    parameters={"type": "object", "properties": {}},
                ),
                execute=local_time_tool().execute,
                metadata=ToolMetadata(
                    domain="core", risk_level="L2", source="external"
                ),
            )
            # 故意打乱注册顺序
            scrambled = (*reversed(ws_tools), ext_tool, local_time_tool())
            policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {"core", "workspace_read", "workspace_write"}
                ),
                workspace_root=ws,
                allow_external_tools=False,
            )
            model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="r1",
                            name="read_file",
                            arguments={"path": "a.txt"},
                        ),
                    ),
                    (
                        # 尝试调用被禁用域的工具，不应影响后续轮次的 request.tools 声明
                        ToolCallContent(
                            tool_call_id="b1",
                            name="bash",
                            arguments={"cwd": ".", "command": "echo x", "timeout": 5},
                        ),
                    ),
                    "完成。",
                ]
            )
            events: list[AgentEvent] = []
            async for event in run_turn(
                RoleProfile(name="小岚", soul="温和"),
                (),
                model=model,
                tools=scrambled,
                policy=policy,
            ):
                events.append(event)

            expected_order = ("get_local_time", "read_file", "write_file", "edit_file")
            self.assertEqual(len(model.requests), 3)
            for req in model.requests:
                self.assertEqual(
                    tuple(d.name for d in req.tools),
                    expected_order,
                )
            self.assertEqual(model.requests[0].tools, model.requests[1].tools)
            self.assertEqual(model.requests[1].tools, model.requests[2].tools)
            # 被禁用工具被拒绝后仍保持零额外工具泄漏
            denied_bash = next(
                e.message
                for e in events
                if e.type == "message_end"
                and isinstance(e.message, ToolResultMessage)
                and e.message.tool_call_id == "b1"
            )
            self.assertEqual(denied_bash.metadata.get("veto_code"), "domain_disabled")


if __name__ == "__main__":
    unittest.main()
