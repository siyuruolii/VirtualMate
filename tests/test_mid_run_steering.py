import asyncio
import unittest
from collections.abc import AsyncGenerator, Sequence
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from pydantic import JsonValue, ValidationError

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import ModelInput, ToolDefinition
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    AgentEndEvent,
    AgentEvent,
    MessageEndEvent,
    RoleProfile,
    RunTrace,
    Tool,
    ToolMetadata,
    TurnEndEvent,
    run_observed_turn,
)
from virtualmate.agent.permission import (
    ApprovalDetails,
    ApprovalResolution,
    RunPermissionPolicy,
    RunSecurityState,
)
from virtualmate.agent.provider_events import (
    AssistantSnapshot,
    CompletionReason,
    ProviderErrorKind,
)
from virtualmate.agent.tool import StopSignal
from virtualmate.application import (
    DEFAULT_WAKEUP_MAX_MODEL_REQUESTS,
    MAX_PENDING_INPUTS_PER_ROLE,
    Chat,
    ChatUpdate,
)
from virtualmate.conversations import (
    Conversations,
    MessageEntry,
    SystemEventEntry,
)
from virtualmate.inbox import EventInbox
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    UserMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.settings import AppSettings, GlobalCapabilitySettings
from virtualmate.storage import connect


def _call(identifier: str, name: str, **arguments: JsonValue) -> ToolCallContent:
    return ToolCallContent(tool_call_id=identifier, name=name, arguments=arguments)


class _ScriptedModel(StreamingProvider):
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


class _RecordingApprovalGate:
    def __init__(self, decision: ApprovalResolution) -> None:
        self._decision = decision
        self.opened: list[ApprovalDetails] = []
        self.closed: list[str] = []

    def open_request(self, details: ApprovalDetails) -> None:
        self.opened.append(details)

    async def wait_decision(
        self, approval_id: str, stop: StopSignal
    ) -> ApprovalResolution:
        del approval_id, stop
        return self._decision

    def close_request(self, approval_id: str) -> None:
        self.closed.append(approval_id)


def _make_tick_tool(
    executed: list[int] | None = None,
    *,
    on_step: dict[int, object] | None = None,
    fail_on: set[int] | None = None,
) -> Tool:
    async def tick(
        args: dict[str, JsonValue], _report: object, _stop: object
    ) -> ToolResult:
        raw_step = args.get("step", 0)
        assert isinstance(raw_step, int)
        if executed is not None:
            executed.append(raw_step)
        if on_step is not None and raw_step in on_step:
            cb = on_step[raw_step]
            if callable(cb):
                cb()
        if fail_on is not None and raw_step in fail_on:
            return ToolResult.from_text(
                f"boom-{raw_step}",
                is_error=True,
                metadata={"error_type": "tool_error"},
            )
        return ToolResult.from_text(f"step-{raw_step}")

    return Tool(
        definition=ToolDefinition(
            name="tick",
            description="tick",
            parameters={
                "type": "object",
                "properties": {"step": {"type": "integer"}},
            },
        ),
        execute=tick,
        metadata=ToolMetadata(domain="core", risk_level="L0"),
    )


def _tool_results(events: list[AgentEvent]) -> list[ToolResultMessage]:
    return [
        event.message
        for event in events
        if isinstance(event, MessageEndEvent)
        and isinstance(event.message, ToolResultMessage)
    ]


class MidRunSteeringAndLimitTest(unittest.IsolatedAsyncioTestCase):
    def test_global_capability_settings_max_model_requests_validation(self) -> None:
        defaults = GlobalCapabilitySettings()
        self.assertIsNone(defaults.max_model_requests)

        configured = GlobalCapabilitySettings(max_model_requests=12)
        self.assertEqual(configured.max_model_requests, 12)
        self.assertEqual(
            GlobalCapabilitySettings(max_model_requests=1).max_model_requests, 1
        )
        self.assertEqual(
            GlobalCapabilitySettings(max_model_requests=1000).max_model_requests, 1000
        )

        for bad in (0, -1, 1001, True, "8"):
            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(max_model_requests=cast(int, bad))

    def test_run_security_state_reset_loop_guard_preserves_taint_and_urls(self) -> None:
        state = RunSecurityState(
            tainted=True,
            local_tainted=True,
            taint_sources=("read_file", "web_fetch"),
            search_result_urls=frozenset({"https://example.com/search"}),
            last_call_signature=("tick", '{"step":1}'),
            consecutive_repeats=3,
            consecutive_failures=4,
        )
        reset = state.reset_loop_guard()
        self.assertIsNone(reset.last_call_signature)
        self.assertEqual(reset.consecutive_repeats, 0)
        self.assertEqual(reset.consecutive_failures, 0)
        self.assertTrue(reset.tainted)
        self.assertTrue(reset.local_tainted)
        self.assertEqual(reset.taint_sources, ("read_file", "web_fetch"))
        self.assertEqual(
            reset.search_result_urls, frozenset({"https://example.com/search"})
        )
        self.assertIs(reset.reset_loop_guard(), reset)

    async def test_unbounded_default_runs_beyond_eight_rounds(self) -> None:
        executed: list[int] = []
        tick_tool = _make_tick_tool(executed)
        rounds: list[tuple[ToolCallContent, ...] | str] = [
            (_call(f"c{i}", "tick", step=i),) for i in range(1, 11)
        ]
        rounds.append("Completed 11 rounds.")
        model = _ScriptedModel(rounds)

        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (),
            model=model,
            tools=(tick_tool,),
        )
        self.assertEqual(trace.status, "ok")
        self.assertEqual(trace.stop_reason, "completed")
        self.assertEqual(trace.round_count, 11)
        self.assertEqual(len(model.requests), 11)
        self.assertEqual(executed, list(range(1, 11)))

    async def test_explicit_max_model_requests_enforces_limit(self) -> None:
        executed: list[int] = []
        tick_tool = _make_tick_tool(executed)
        model = _ScriptedModel([(_call(f"c{i}", "tick", step=i),) for i in range(1, 5)])
        events: list[AgentEvent] = []

        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (),
            model=model,
            tools=(tick_tool,),
            max_model_requests=3,
            on_event=events.append,
        )
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(executed, [1, 2])
        self.assertEqual(trace.status, "error")
        self.assertEqual(trace.stop_reason, "max_requests")
        self.assertEqual(trace.round_count, 3)
        tool_msgs = _tool_results(events)
        self.assertEqual([msg.is_error for msg in tool_msgs], [False, False, True])
        self.assertEqual(tool_msgs[-1].metadata.get("error_type"), "request_limit")
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertIn("3 次", end.error or "")

    async def test_steering_skips_remaining_batch_calls_and_consumes_after_turn_end(
        self,
    ) -> None:
        executed: list[int] = []
        pending_steers: list[UserMessage] = []
        event_log: list[str] = []

        def trigger_steer() -> None:
            pending_steers.append(
                UserMessage(message_id="steer-1", content=(TextContent(text="改查 B"),))
            )

        tick_tool = _make_tick_tool(executed, on_step={1: trigger_steer})
        model = _ScriptedModel(
            [
                (
                    _call("c1", "tick", step=1),
                    _call("c2", "tick", step=2),
                    _call("c3", "tick", step=3),
                ),
                "已按转向处理 B。",
            ]
        )
        events: list[AgentEvent] = []

        def record_event(event: AgentEvent) -> None:
            events.append(event)
            if isinstance(event, TurnEndEvent):
                event_log.append(f"turn_end:{event.round_number}")

        def has_steering() -> bool:
            return bool(pending_steers)

        def consume_steering() -> tuple[UserMessage, ...]:
            event_log.append("consume_steering")
            drained = tuple(pending_steers)
            pending_steers.clear()
            return drained

        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (UserMessage(message_id="u1", content=(TextContent(text="查 A"),)),),
            model=model,
            tools=(tick_tool,),
            has_steering=has_steering,
            consume_steering=consume_steering,
            on_event=record_event,
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(trace.round_count, 2)
        self.assertEqual(executed, [1])

        # consume_steering must happen strictly after TurnEndEvent for round 1
        self.assertEqual(event_log, ["turn_end:1", "consume_steering", "turn_end:2"])

        tool_msgs = _tool_results(events)
        self.assertEqual(len(tool_msgs), 3)
        self.assertFalse(tool_msgs[0].is_error)
        self.assertTrue(tool_msgs[1].is_error)
        self.assertTrue(tool_msgs[2].is_error)
        self.assertEqual(tool_msgs[1].metadata.get("error_type"), "interrupted")
        self.assertIs(tool_msgs[1].metadata.get("steered"), True)
        self.assertEqual(tool_msgs[2].metadata.get("error_type"), "interrupted")
        self.assertIs(tool_msgs[2].metadata.get("steered"), True)

        # Round 2 model request must include [u1, assistant1, T1, T2_skipped, T3_skipped, steer-1]
        round2_messages = model.requests[1].messages
        self.assertEqual(len(round2_messages), 6)
        self.assertIsInstance(round2_messages[0], UserMessage)
        self.assertIsInstance(round2_messages[1], AssistantMessage)
        self.assertIsInstance(round2_messages[2], ToolResultMessage)
        self.assertIsInstance(round2_messages[3], ToolResultMessage)
        self.assertIsInstance(round2_messages[4], ToolResultMessage)
        self.assertIsInstance(round2_messages[5], UserMessage)
        self.assertEqual(round2_messages[5].message_id, "steer-1")

        # AgentEndEvent.messages must preserve exact ordering
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(
            [type(m) for m in end.messages],
            [
                AssistantMessage,
                ToolResultMessage,
                ToolResultMessage,
                ToolResultMessage,
                UserMessage,
                AssistantMessage,
            ],
        )

    async def test_steering_extracts_urls_and_preserves_monotonic_taint(self) -> None:
        fetched_urls: list[str] = []

        async def fake_web_fetch(
            args: dict[str, JsonValue], _report: object, _stop: object
        ) -> ToolResult:
            url = str(args.get("url", ""))
            fetched_urls.append(url)
            return ToolResult.from_text(f"fetched:{url}")

        web_fetch_tool = Tool(
            definition=ToolDefinition(
                name="web_fetch",
                description="fetch",
                parameters={
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
            ),
            execute=fake_web_fetch,
            metadata=ToolMetadata(domain="web", risk_level="L1"),
        )
        pending_steers: list[UserMessage] = []

        def trigger_steer() -> None:
            pending_steers.append(
                UserMessage(
                    message_id="steer-url",
                    content=(TextContent(text="改看 https://example.com/steered 吧"),),
                )
            )

        tick_tool = _make_tick_tool(on_step={1: trigger_steer})
        gate = _RecordingApprovalGate(ApprovalResolution(decision="rejected"))
        policy = RunPermissionPolicy(
            enabled_domains=frozenset({"core", "web"}),
            user_provided_urls=frozenset(),
        )
        model = _ScriptedModel(
            [
                (_call("t1", "tick", step=1),),
                (
                    _call("w1", "web_fetch", url="https://example.com/steered"),
                    _call("w2", "web_fetch", url="https://other.example.com/blocked"),
                ),
                "Done.",
            ]
        )
        events: list[AgentEvent] = []

        def consume() -> tuple[UserMessage, ...]:
            drained = tuple(pending_steers)
            pending_steers.clear()
            return drained

        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (UserMessage(message_id="u1", content=(TextContent(text="开始"),)),),
            model=model,
            tools=(tick_tool, web_fetch_tool),
            policy=policy,
            approval_gate=gate,
            initial_tainted=True,
            initial_local_tainted=True,
            has_steering=lambda: bool(pending_steers),
            consume_steering=consume,
            on_event=events.append,
        )

        self.assertEqual(trace.status, "ok")
        # User-provided URL from steer message bypassed approval
        self.assertEqual(fetched_urls, ["https://example.com/steered"])
        # Non-user URL still required approval and carried monotonic taint
        self.assertEqual(len(gate.opened), 1)
        self.assertEqual(
            gate.opened[0].display.get("url"), "https://other.example.com/blocked"
        )
        self.assertTrue(gate.opened[0].tainted)
        self.assertIn("本地工作区", gate.opened[0].taint_warning or "")

    async def test_steering_resets_loop_guard_and_clears_wrap_up(self) -> None:
        executed: list[int] = []
        pending_steers: list[UserMessage] = []

        def trigger_on_4th_failure() -> None:
            pending_steers.append(
                UserMessage(
                    message_id="steer-reset",
                    content=(TextContent(text="换个方式再试试"),),
                )
            )

        # Round 1: 4 consecutive failures trip consecutive_failures guard (which would normally set wrap_up_only=True
        # and strip tools=() on round 2), and steering arrives on the 4th failure.
        tick_tool = _make_tick_tool(
            executed,
            fail_on={1, 2, 3, 4},
            on_step={4: trigger_on_4th_failure},
        )
        model = _ScriptedModel(
            [
                (
                    _call("f1", "tick", step=1),
                    _call("f2", "tick", step=2),
                    _call("f3", "tick", step=3),
                    _call("f4", "tick", step=4),
                ),
                (_call("ok1", "tick", step=5),),
                "Recovered after steer.",
            ]
        )

        def consume() -> tuple[UserMessage, ...]:
            drained = tuple(pending_steers)
            pending_steers.clear()
            return drained

        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (UserMessage(message_id="u1", content=(TextContent(text="go"),)),),
            model=model,
            tools=(tick_tool,),
            has_steering=lambda: bool(pending_steers),
            consume_steering=consume,
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(trace.round_count, 3)
        # Round 2 still received tools (wrap_up_only was cleared) and executed step=5 cleanly
        self.assertTrue(model.requests[1].tools)
        self.assertEqual(executed, [1, 2, 3, 4, 5])

    async def test_steering_extends_explicit_limit_up_to_cap(self) -> None:
        # Subcase 1: max_model_requests=3, steer on round 2 extends limit by +4 from round 2 -> 6
        pending_steers_a: list[UserMessage] = []
        tick_a = _make_tick_tool(
            on_step={
                2: lambda: pending_steers_a.append(
                    UserMessage(message_id="s-a", content=(TextContent(text="继续"),))
                )
            }
        )
        model_a = _ScriptedModel(
            [
                (_call("a1", "tick", step=1),),
                (_call("a2", "tick", step=2),),
                (_call("a3", "tick", step=3),),
                (_call("a4", "tick", step=4),),
                (_call("a5", "tick", step=5),),
                "Finished in 6 rounds.",
            ]
        )

        def consume_a() -> tuple[UserMessage, ...]:
            drained = tuple(pending_steers_a)
            pending_steers_a.clear()
            return drained

        trace_a = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (),
            model=model_a,
            tools=(tick_a,),
            max_model_requests=3,
            has_steering=lambda: bool(pending_steers_a),
            consume_steering=consume_a,
        )
        self.assertEqual(trace_a.status, "ok")
        self.assertEqual(trace_a.round_count, 6)

        # Subcase 2: max_model_requests=2, repeated steering cannot exceed max(initial * 2, 16) = 16
        pending_steers_b: list[UserMessage] = []

        def enqueue_each_round() -> None:
            pending_steers_b.append(
                UserMessage(message_id="s-b", content=(TextContent(text="继续"),))
            )

        tick_b = _make_tick_tool(on_step={i: enqueue_each_round for i in range(1, 20)})
        model_b = _ScriptedModel(
            [(_call(f"b{i}", "tick", step=i),) for i in range(1, 20)]
        )
        events_b: list[AgentEvent] = []

        def consume_b() -> tuple[UserMessage, ...]:
            drained = tuple(pending_steers_b)
            pending_steers_b.clear()
            return drained

        trace_b = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (),
            model=model_b,
            tools=(tick_b,),
            max_model_requests=2,
            has_steering=lambda: bool(pending_steers_b),
            consume_steering=consume_b,
            on_event=events_b.append,
        )
        self.assertEqual(trace_b.status, "error")
        self.assertEqual(trace_b.stop_reason, "max_requests")
        self.assertEqual(trace_b.round_count, 16)
        self.assertEqual(len(model_b.requests), 16)
        end_b = events_b[-1]
        assert isinstance(end_b, AgentEndEvent)
        self.assertIn("16 次", end_b.error or "")


class _RecordingTraceSink:
    def __init__(self) -> None:
        self.traces: list[RunTrace] = []

    def record(self, trace: RunTrace) -> None:
        self.traces.append(trace)


class _HookedModel(StreamingProvider):
    def __init__(
        self,
        rounds: Sequence[
            tuple[ToolCallContent, ...]
            | str
            | tuple[str, ProviderErrorKind, int | None]
        ],
        *,
        on_request: dict[int, object] | None = None,
    ) -> None:
        self.rounds = rounds
        self.on_request = on_request or {}
        self.requests: list[ModelInput] = []

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        idx = len(self.requests)
        self.requests.append(request)
        hook = self.on_request.get(idx)
        if callable(hook):
            maybe = hook(request)
            if asyncio.iscoroutine(maybe):
                await maybe
        reply = self.rounds[idx]
        yield ProviderResponseStartEvent(model="fixture")
        if isinstance(reply, str):
            yield ProviderTextDeltaEvent(delta=reply)
            yield ProviderResponseEndEvent(
                finish_reason="stop", message=AssistantSnapshot()
            )
        elif isinstance(reply, tuple) and len(reply) == 3 and isinstance(reply[0], str):
            err_msg, kind, status_code = reply
            assert isinstance(kind, str)
            yield ProviderErrorEvent(
                message=err_msg,
                error_kind=kind,
                status_code=status_code,
            )
        else:
            for item in reply:
                assert isinstance(item, ToolCallContent)
                yield ProviderToolCallEvent(tool_call=item)
            yield ProviderResponseEndEvent(
                finish_reason="tool_calls", message=AssistantSnapshot()
            )


async def _wait_for_condition(predicate: object, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while callable(predicate) and not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Condition not met within timeout")
        await asyncio.sleep(0.01)


class ChatPendingQueueAndSteeringTest(unittest.IsolatedAsyncioTestCase):
    async def test_steer_causal_position_in_db_and_memory_source_attribution(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            updates: list[ChatUpdate] = []
            outcomes: list[str] = []

            tool_entered = asyncio.Event()
            release_tool = asyncio.Event()

            async def slow_step(
                _args: dict[str, JsonValue], _report: object, _stop: object
            ) -> ToolResult:
                tool_entered.set()
                await release_tool.wait()
                return ToolResult.from_text("done-step")

            slow_tool = Tool(
                definition=ToolDefinition(
                    name="slow_step", description="slow", parameters={"type": "object"}
                ),
                execute=slow_step,
                metadata=ToolMetadata(domain="core", risk_level="L0"),
            )

            model = _HookedModel(
                [
                    (
                        _call("c1", "slow_step"),
                        _call("c2", "slow_step"),
                    ),
                    (
                        _call(
                            "m1",
                            "save_memory",
                            text="用户改偏爱乌龙茶",
                            category="preference",
                        ),
                    ),
                    "好的，已记住并转向。",
                ]
            )

            def on_update(update: ChatUpdate) -> None:
                updates.append(update)
                if update.outcome is not None:
                    outcomes.append(update.outcome.status)

            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                on_update,
                tools=(slow_tool,),
            )
            try:
                idle_res = chat.enqueue_input(role.id, "先执行慢步骤")
                self.assertEqual(idle_res.kind, "started")
                self.assertIsNotNone(idle_res.run_id)

                await asyncio.wait_for(tool_entered.wait(), timeout=5.0)
                enq_res = chat.enqueue_input(
                    role.id, "转向：记住我偏爱乌龙茶", mode="steer"
                )
                self.assertEqual(enq_res.kind, "enqueued")
                self.assertIsNotNone(enq_res.item)
                self.assertEqual(len(enq_res.pending_inputs.items), 1)
                release_tool.set()

                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertEqual(outcomes, ["ok"])

                timeline = conversations.timeline_for_role(role.id)
                msg_entries = [e for e in timeline if isinstance(e, MessageEntry)]
                # Expect: [User1, Assistant1, ToolResult1, ToolResult2(steered), UserSteer, Assistant2, ToolResult_save_memory, Assistant3]
                self.assertEqual(len(msg_entries), 8)
                self.assertIsInstance(msg_entries[0].message, UserMessage)
                self.assertIsInstance(msg_entries[1].message, AssistantMessage)
                self.assertIsInstance(msg_entries[2].message, ToolResultMessage)
                self.assertIsInstance(msg_entries[3].message, ToolResultMessage)
                steered_msg = msg_entries[3].message
                assert isinstance(steered_msg, ToolResultMessage)
                self.assertTrue(steered_msg.is_error)
                self.assertIs(steered_msg.metadata.get("steered"), True)
                self.assertIsInstance(msg_entries[4].message, UserMessage)
                self.assertEqual(
                    message_text(msg_entries[4].message), "转向：记住我偏爱乌龙茶"
                )
                self.assertGreater(msg_entries[4].position, msg_entries[3].position)

                active_mems = memories.list_for_role(role.id, status="active")
                self.assertEqual(len(active_mems), 1)
                self.assertEqual(
                    active_mems[0].source_entry_id, msg_entries[4].entry_id
                )
                self.assertEqual(chat.pending_inputs_state(role.id).items, [])
            finally:
                await chat.close()

    async def test_drain_priority_and_queue_absorbs_inbox_and_restart_loses_pending(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            inbox = EventInbox(conn)
            outcomes: list[str] = []

            gate_round1 = asyncio.Event()
            release_round1 = asyncio.Event()

            async def pause_round1(_req: ModelInput) -> None:
                gate_round1.set()
                await release_round1.wait()

            model = _HookedModel(
                [
                    "第一轮完成",
                    "合并转向批完成",
                    "排队第一条完成（含收件箱）",
                    "排队第二条完成",
                    "唤醒完成",
                ],
                on_request={0: pause_round1},
            )

            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                lambda u: outcomes.append(u.outcome.status) if u.outcome else None,
                inbox=inbox,
            )
            try:
                chat.enqueue_input(role.id, "初始问题")
                await asyncio.wait_for(gate_round1.wait(), timeout=5.0)

                # Enqueue mix of queue and steer items while round 1 streams pure text
                q1 = chat.enqueue_input(role.id, "排队一", mode="queue")
                s1 = chat.enqueue_input(role.id, "插话一", mode="steer")
                q2 = chat.enqueue_input(role.id, "排队二", mode="queue")
                s2 = chat.enqueue_input(role.id, "插话二", mode="steer")
                self.assertEqual(
                    [item.id for item in chat.pending_inputs_state(role.id).items],
                    [q1.item.id, s1.item.id, q2.item.id, s2.item.id],  # type: ignore[union-attr]
                )
                # Also enqueue an inbox event that should NOT preempt user turns
                inbox.enqueue(
                    role.id,
                    source="background_task",
                    kind="task_completed",
                    trust="trusted",
                    payload_json='{"summary":"后台完成"}',
                )
                release_round1.set()

                await _wait_for_condition(lambda: len(outcomes) == 4)
                self.assertEqual(outcomes, ["ok", "ok", "ok", "ok"])

                # Round 2 (req 1): steer batch (s1 + s2) AND absorbed inbox SystemEventEntry!
                # Round 3 (req 2): q1 (1 per turn)
                # Round 4 (req 3): q2 (1 per turn)
                # Verify timeline order: User(init), Asst1, SysEvent(inbox), User(s1), User(s2), Asst2, User(q1), Asst3, User(q2), Asst4
                timeline = conversations.timeline_for_role(role.id)
                self.assertIsInstance(timeline[2], SystemEventEntry)
                msg_texts = [
                    message_text(e.message)
                    for e in timeline
                    if isinstance(e, MessageEntry)
                    and isinstance(e.message, UserMessage)
                ]
                self.assertEqual(
                    msg_texts,
                    ["初始问题", "插话一", "插话二", "排队一", "排队二"],
                )
                self.assertFalse(inbox.has_pending(role.id))
            finally:
                await chat.close()

            # Fresh Chat restart has empty in-memory pending queue
            fresh_chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                lambda _u: None,
                inbox=inbox,
            )
            try:
                self.assertEqual(fresh_chat.pending_inputs_state(role.id).items, [])
                self.assertFalse(fresh_chat.pending_inputs_state(role.id).paused)
            finally:
                await fresh_chat.close()

    async def test_steer_auto_rejects_approval_while_queue_leaves_it_pending(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            approval_opened = asyncio.Event()
            outcomes: list[str] = []

            async def danger(
                _args: dict[str, JsonValue], _report: object, _stop: object
            ) -> ToolResult:
                return ToolResult.from_text("ok")

            danger_tool = Tool(
                definition=ToolDefinition(
                    name="danger_op",
                    description="danger",
                    parameters={"type": "object"},
                ),
                execute=danger,
                metadata=ToolMetadata(
                    domain="core", risk_level="L2", requires_approval_always=True
                ),
            )
            model = _HookedModel(
                [
                    (_call("d1", "danger_op"),),
                    "已按转向取消审批并继续。",
                ]
            )

            def on_update(update: ChatUpdate) -> None:
                if (
                    update.event is not None
                    and update.event.type == "tool_approval_requested"
                ):
                    approval_opened.set()
                if update.outcome is not None:
                    outcomes.append(update.outcome.status)

            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                on_update,
                tools=(danger_tool,),
            )
            try:
                chat.enqueue_input(role.id, "执行危险操作")
                await asyncio.wait_for(approval_opened.wait(), timeout=5.0)

                # Queueing does NOT resolve the pending approval
                q = chat.enqueue_input(role.id, "顺便一提", mode="queue")
                assert q.item is not None
                self.assertIn(role.id, chat.pending_approvals())

                # Switching queue -> steer auto-rejects approval with expected reason
                updated = chat.update_pending_input(
                    role.id, q.item.id, text="改为直接总结", mode="steer"
                )
                self.assertEqual(updated.items[0].mode, "steer")

                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertEqual(outcomes, ["ok"])
                timeline = conversations.timeline_for_role(role.id)
                tool_msgs = [
                    e.message
                    for e in timeline
                    if isinstance(e, MessageEntry)
                    and isinstance(e.message, ToolResultMessage)
                ]
                self.assertEqual(len(tool_msgs), 1)
                self.assertTrue(tool_msgs[0].is_error)
                self.assertIn("用户已发送转向消息", message_text(tool_msgs[0]))
            finally:
                await chat.close()

    async def test_stop_and_error_pause_pending_inputs_and_resume_or_remove_clears(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            inbox = EventInbox(conn)
            outcomes: list[str] = []

            started_req0 = asyncio.Event()
            hold_req0 = asyncio.Event()

            async def wait_req0(_req: ModelInput) -> None:
                started_req0.set()
                await hold_req0.wait()

            model = _HookedModel(
                [
                    "不会被完成",
                    ("上游错误", "server_error", 500),
                    "恢复后成功",
                ],
                on_request={0: wait_req0},
            )

            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                lambda u: outcomes.append(u.outcome.status) if u.outcome else None,
                inbox=inbox,
            )
            try:
                run1 = chat.enqueue_input(role.id, "跑一条").run_id
                assert run1 is not None
                await asyncio.wait_for(started_req0.wait(), timeout=5.0)
                q1 = chat.enqueue_input(role.id, "下一条", mode="queue")
                assert q1.item is not None
                inbox.enqueue(
                    role.id,
                    source="background_task",
                    kind="task_completed",
                    trust="trusted",
                    payload_json='{"summary":"完成"}',
                )
                chat.stop(run1)
                hold_req0.set()

                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertEqual(outcomes, ["cancelled"])
                # Paused=True, item preserved, neither queue nor inbox auto-drained
                state_paused = chat.pending_inputs_state(role.id)
                self.assertTrue(state_paused.paused)
                self.assertEqual([i.id for i in state_paused.items], [q1.item.id])
                await asyncio.sleep(0.05)
                self.assertEqual(len(model.requests), 1)
            finally:
                await chat.close()

        # Separate clean sub-scenario for error -> pause -> resume -> remove last item clears paused
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat2.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            outcomes2: list[str] = []
            req0_started = asyncio.Event()
            req0_release = asyncio.Event()

            async def gate0(_req: ModelInput) -> None:
                req0_started.set()
                await req0_release.wait()

            model2 = _HookedModel(
                [
                    ("服务异常", "server_error", 500),
                    "恢复后成功",
                ],
                on_request={0: gate0},
            )
            chat2 = Chat(
                roles,
                conversations,
                memories,
                model2,
                _RecordingTraceSink(),
                lambda u: outcomes2.append(u.outcome.status) if u.outcome else None,
            )
            try:
                chat2.enqueue_input(role.id, "会失败的消息")
                await asyncio.wait_for(req0_started.wait(), timeout=5.0)
                queued = chat2.enqueue_input(role.id, "待恢复消息", mode="queue")
                assert queued.item is not None
                req0_release.set()

                await _wait_for_condition(lambda: len(outcomes2) == 1)
                self.assertEqual(outcomes2, ["error"])
                self.assertTrue(chat2.pending_inputs_state(role.id).paused)

                # Toggling queue -> steer while paused & idle preserves paused=True
                toggled = chat2.update_pending_input(
                    role.id, queued.item.id, mode="steer"
                )
                self.assertTrue(toggled.paused)
                self.assertEqual(toggled.items[0].mode, "steer")

                # Resume drains immediately
                resumed = chat2.resume_pending_inputs(role.id)
                self.assertEqual(resumed.kind, "started")
                self.assertFalse(resumed.pending_inputs.paused)
                await _wait_for_condition(lambda: len(outcomes2) == 2)
                self.assertEqual(outcomes2, ["error", "ok"])
            finally:
                await chat2.close()

        # Verify remove_pending_input on last paused item clears paused flag
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat3.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            outcomes3: list[str] = []
            req_started = asyncio.Event()
            req_release = asyncio.Event()

            async def gate(_req: ModelInput) -> None:
                req_started.set()
                await req_release.wait()

            model3 = _HookedModel([("异常", "server_error", 500)], on_request={0: gate})
            chat3 = Chat(
                roles,
                conversations,
                memories,
                model3,
                _RecordingTraceSink(),
                lambda u: outcomes3.append(u.outcome.status) if u.outcome else None,
            )
            try:
                chat3.enqueue_input(role.id, "触发失败")
                await asyncio.wait_for(req_started.wait(), timeout=5.0)
                item = chat3.enqueue_input(role.id, "仅此一条", mode="queue").item
                assert item is not None
                req_release.set()
                await _wait_for_condition(lambda: len(outcomes3) == 1)
                self.assertTrue(chat3.pending_inputs_state(role.id).paused)

                after_remove = chat3.remove_pending_input(role.id, item.id)
                self.assertEqual(after_remove.items, [])
                self.assertFalse(after_remove.paused)
            finally:
                await chat3.close()

    async def test_consolidation_allows_queue_rejects_steer_and_enforces_cap_10(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            outcomes: list[str] = []
            model = _HookedModel(["整理后自动发送"])

            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                lambda u: outcomes.append(u.outcome.status) if u.outcome else None,
            )
            try:
                chat.register_external_run(role.id, "consolidate-1")
                with self.assertRaisesRegex(ValueError, "整理记忆"):
                    chat.enqueue_input(role.id, "想转向", mode="steer")

                items = []
                for idx in range(MAX_PENDING_INPUTS_PER_ROLE):
                    res = chat.enqueue_input(role.id, f"消息-{idx}", mode="queue")
                    self.assertEqual(res.kind, "enqueued")
                    assert res.item is not None
                    items.append(res.item)

                with self.assertRaisesRegex(ValueError, "10 条"):
                    chat.enqueue_input(role.id, "超出上限", mode="queue")

                with self.assertRaisesRegex(ValueError, "整理记忆"):
                    chat.update_pending_input(role.id, items[0].id, mode="steer")

                # Remove 9 items so 1 remains, then unregister_external_run drains it
                for item in items[1:]:
                    chat.remove_pending_input(role.id, item.id)
                chat.unregister_external_run(role.id, "consolidate-1")

                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertEqual(outcomes, ["ok"])
                self.assertEqual(len(model.requests), 1)
            finally:
                await chat.close()

    async def test_wakeup_caps_at_24_and_interactive_honors_settings_limit(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            app_settings = AppSettings(conn)
            inbox = EventInbox(conn)
            tick_tool = _make_tick_tool()

            # 1) Wakeup with configured=None -> caps at DEFAULT_WAKEUP_MAX_MODEL_REQUESTS (24)
            wakeup_model_24 = _HookedModel(
                [(_call(f"w{i}", "tick", step=i),) for i in range(1, 30)]
            )
            outcomes: list[str] = []
            chat = Chat(
                roles,
                conversations,
                memories,
                wakeup_model_24,
                _RecordingTraceSink(),
                lambda u: outcomes.append(u.outcome.status) if u.outcome else None,
                tools=(tick_tool,),
                settings=app_settings,
                inbox=inbox,
            )
            try:
                inbox.enqueue(
                    role.id,
                    source="background_task",
                    kind="task_completed",
                    trust="trusted",
                    payload_json='{"summary":"后台完成"}',
                )
                chat.schedule_wakeup(role.id)
                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertEqual(outcomes, ["error"])
                self.assertEqual(
                    len(wakeup_model_24.requests), DEFAULT_WAKEUP_MAX_MODEL_REQUESTS
                )
            finally:
                await chat.close()

            # 2) Wakeup with configured=40 -> still caps at 24; interactive with configured=None runs > 8 (10 rounds)
            app_settings.update(GlobalCapabilitySettings(max_model_requests=40))
            self.assertEqual(
                chat._resolve_max_model_requests("wakeup"),
                DEFAULT_WAKEUP_MAX_MODEL_REQUESTS,
            )
            app_settings.update(GlobalCapabilitySettings(max_model_requests=5))
            self.assertEqual(chat._resolve_max_model_requests("wakeup"), 5)
            self.assertEqual(chat._resolve_max_model_requests("send"), 5)

            app_settings.update(GlobalCapabilitySettings(max_model_requests=None))
            interactive_rounds: list[tuple[ToolCallContent, ...] | str] = [
                (_call(f"i{idx}", "tick", step=idx),) for idx in range(1, 11)
            ]
            interactive_rounds.append("十轮完成")
            interactive_model = _HookedModel(interactive_rounds)
            outcomes_i: list[str] = []
            chat_i = Chat(
                roles,
                conversations,
                memories,
                interactive_model,
                _RecordingTraceSink(),
                lambda u: outcomes_i.append(u.outcome.status) if u.outcome else None,
                tools=(tick_tool,),
                settings=app_settings,
            )
            try:
                chat_i.enqueue_input(role.id, "跑 11 轮")
                await _wait_for_condition(lambda: len(outcomes_i) == 1)
                self.assertEqual(outcomes_i, ["ok"])
                self.assertEqual(len(interactive_model.requests), 11)
            finally:
                await chat_i.close()

    async def test_flush_failure_skips_consume_steering_and_pauses_queue(self) -> None:
        # 1) Direct loop guard: stop.set() during TurnEndEvent skips consume_steering()
        stop_ev = asyncio.Event()
        consumed_calls = 0
        steers = [
            UserMessage(message_id="s-direct", content=(TextContent(text="steer"),))
        ]
        tick_direct = _make_tick_tool()
        model_direct = _ScriptedModel([(_call("d1", "tick", step=1),), "never"])

        def on_ev(ev: AgentEvent) -> None:
            if isinstance(ev, TurnEndEvent):
                stop_ev.set()

        def consume_direct() -> tuple[UserMessage, ...]:
            nonlocal consumed_calls
            consumed_calls += 1
            return tuple(steers)

        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (),
            model=model_direct,
            tools=(tick_direct,),
            stop=stop_ev,
            has_steering=lambda: True,
            consume_steering=consume_direct,
            on_event=on_ev,
        )
        self.assertEqual(trace.status, "cancelled")
        self.assertEqual(consumed_calls, 0)

        # 2) Full Chat persistence failure: _flush_message_batch fails -> steered input stays paused in memory
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat_fail.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            conn.executescript(
                """
                CREATE TRIGGER reject_assistant BEFORE INSERT ON conversation_entries
                WHEN NEW.kind = 'message' AND json_extract(NEW.payload, '$.role') = 'assistant'
                BEGIN SELECT RAISE(ABORT, 'synthetic batch write failure'); END;
                """
            )
            outcomes: list[str] = []
            tool_entered = asyncio.Event()
            release_tool = asyncio.Event()

            async def slow_step(
                _args: dict[str, JsonValue], _report: object, _stop: object
            ) -> ToolResult:
                tool_entered.set()
                await release_tool.wait()
                return ToolResult.from_text("ok")

            slow_tool = Tool(
                definition=ToolDefinition(
                    name="slow_step", description="slow", parameters={"type": "object"}
                ),
                execute=slow_step,
                metadata=ToolMetadata(domain="core", risk_level="L0"),
            )
            model = _HookedModel([(_call("c1", "slow_step"),), "never"])
            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                lambda u: outcomes.append(u.outcome.status) if u.outcome else None,
                tools=(slow_tool,),
            )
            try:
                chat.enqueue_input(role.id, "触发写库失败")
                await asyncio.wait_for(tool_entered.wait(), timeout=5.0)
                chat.enqueue_input(role.id, "保留的转向消息", mode="steer")
                release_tool.set()

                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertEqual(outcomes, ["error"])
                state = chat.pending_inputs_state(role.id)
                self.assertTrue(state.paused)
                self.assertEqual(
                    [item.text for item in state.items], ["保留的转向消息"]
                )
                timeline = conversations.timeline_for_role(role.id)
                self.assertEqual(len(timeline), 1)
                assert isinstance(timeline[0], MessageEntry)
                self.assertEqual(message_text(timeline[0].message), "触发写库失败")
            finally:
                await chat.close()

    async def test_paused_idle_enqueue_appends_and_atomic_clear_all_resets_pause(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat_paused.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "耐心")
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            outcomes: list[str] = []
            req_started = asyncio.Event()
            req_release = asyncio.Event()

            async def gate(_req: ModelInput) -> None:
                req_started.set()
                await req_release.wait()

            model = _HookedModel([("失败", "server_error", 500)], on_request={0: gate})
            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                lambda u: outcomes.append(u.outcome.status) if u.outcome else None,
            )
            try:
                chat.enqueue_input(role.id, "先发一条")
                await asyncio.wait_for(req_started.wait(), timeout=5.0)
                first = chat.enqueue_input(role.id, "暂停队列一", mode="queue")
                self.assertEqual(first.kind, "enqueued")
                req_release.set()
                await _wait_for_condition(lambda: len(outcomes) == 1)
                self.assertTrue(chat.pending_inputs_state(role.id).paused)

                # While idle + paused, enqueue_input MUST enqueue rather than start ahead
                second = chat.enqueue_input(role.id, "暂停队列二", mode="steer")
                self.assertEqual(second.kind, "enqueued")
                self.assertIsNone(second.run_id)
                self.assertTrue(second.pending_inputs.paused)
                self.assertEqual(
                    [item.text for item in second.pending_inputs.items],
                    ["暂停队列一", "暂停队列二"],
                )
                self.assertEqual(len(model.requests), 1)

                # Atomic clear-all (input_id=None) removes all items and clears paused
                cleared = chat.remove_pending_input(role.id, None)
                self.assertEqual(cleared.items, [])
                self.assertFalse(cleared.paused)
            finally:
                await chat.close()


if __name__ == "__main__":
    unittest.main()
