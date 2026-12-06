import unittest
from collections.abc import AsyncGenerator
from typing import cast

from pydantic import JsonValue, ValidationError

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
    AgentEndEvent,
    AgentEvent,
    MessageEndEvent,
    RoleProfile,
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
from virtualmate.agent.provider_events import AssistantSnapshot, CompletionReason
from virtualmate.agent.tool import StopSignal
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    UserMessage,
)
from virtualmate.settings import GlobalCapabilitySettings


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


if __name__ == "__main__":
    unittest.main()
