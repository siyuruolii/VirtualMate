"""验证连续工具失败次数熔断、成功清零、中断豁免、批次跳过与现有相同签名熔断无回归。"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncGenerator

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
    AgentEndEvent,
    AgentEvent,
    ApprovalDetails,
    ApprovalResolution,
    RoleProfile,
    RunPermissionPolicy,
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    run_observed_turn,
)
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.agent.tool import ToolProgress, build_tool_parameters
from virtualmate.messages import (
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    message_text,
)


class _ScriptedModel(StreamingProvider):
    """按预设轮次吐出工具调用或文本回复，并记录每次请求的 ModelInput。"""

    def __init__(self, rounds: list[tuple[ToolCallContent, ...] | str]) -> None:
        self._rounds = rounds
        self.requests: list[ModelInput] = []

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        reply = self._rounds[len(self.requests)]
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
                finish_reason="tool_calls", message=AssistantSnapshot()
            )


class _RejectApprovalGate:
    """固定拒绝所有待审批工具调用的门控替身。"""

    def open_request(self, details: ApprovalDetails) -> None:
        del details

    async def wait_decision(
        self, approval_id: str, stop: StopSignal
    ) -> ApprovalResolution:
        del approval_id, stop
        return ApprovalResolution(decision="rejected", reason="不同意")

    def close_request(self, approval_id: str) -> None:
        del approval_id


class _StrictEchoInput(BaseModel):
    """严格参数校验测试模型，用于触发 Stage 1A invalid_args。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    value: str


def _make_strict_echo_tool() -> Tool:
    """构造带严格输入模型的 core 只读工具，正常返回参数中的 value。"""

    async def execute(
        args: dict[str, JsonValue],
        _report: ToolProgress,
        _stop: StopSignal | None,
    ) -> ToolResult:
        return ToolResult.from_text(f"echo:{args['value']}")

    return Tool(
        definition=ToolDefinition(
            name="echo_strict",
            description="strict echo",
            parameters=build_tool_parameters(_StrictEchoInput),
        ),
        execute=execute,
        metadata=ToolMetadata(domain="core", risk_level="L0", idempotency="read_only"),
        input_model=_StrictEchoInput,
    )


class ConsecutiveFailureLoopGuardTest(unittest.IsolatedAsyncioTestCase):
    """覆盖连续失败 4 次熔断、变参校验/工具异常/拒绝/结构化错误与中断豁免。"""

    async def test_four_stage1a_invalid_args_and_denied_varied_args_trip_wrap_up(
        self,
    ) -> None:
        echo_tool = _make_strict_echo_tool()
        model = _ScriptedModel(
            [
                # 1. Stage 1A unknown_tool (denied)
                (
                    ToolCallContent(
                        tool_call_id="c1", name="missing_tool_a", arguments={"k": 1}
                    ),
                ),
                # 2. Stage 1A invalid_args (varied arg)
                (
                    ToolCallContent(
                        tool_call_id="c2", name="echo_strict", arguments={"value": 101}
                    ),
                ),
                # 3. Stage 1A invalid_args (extra key)
                (
                    ToolCallContent(
                        tool_call_id="c3",
                        name="echo_strict",
                        arguments={"value": "ok", "extra": 2},
                    ),
                ),
                # 4. Stage 1A unknown_tool (denied) + trailing unexecuted call in same batch
                (
                    ToolCallContent(
                        tool_call_id="c4", name="missing_tool_b", arguments={"k": 4}
                    ),
                    ToolCallContent(
                        tool_call_id="c5-skipped",
                        name="echo_strict",
                        arguments={"value": "should_skip"},
                    ),
                ),
                "连续多次参数或权限校验失败，已停止继续调用工具。",
            ]
        )
        events: list[AgentEvent] = []
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (),
            model=model,
            tools=(echo_tool,),
            policy=RunPermissionPolicy(enabled_domains=frozenset({"core"})),
            on_event=events.append,
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(len(model.requests), 5)
        for idx in range(4):
            self.assertEqual(
                [d.name for d in model.requests[idx].tools], ["echo_strict"]
            )
        self.assertEqual(model.requests[4].tools, ())

        tool_results = [
            e.message
            for e in events
            if e.type == "message_end" and isinstance(e.message, ToolResultMessage)
        ]
        self.assertEqual(len(tool_results), 5)
        self.assertTrue(all(r.is_error for r in tool_results))
        self.assertEqual(tool_results[0].metadata.get("error_type"), "denied")
        self.assertEqual(tool_results[1].metadata.get("error_type"), "invalid_args")
        self.assertEqual(tool_results[2].metadata.get("error_type"), "invalid_args")
        self.assertEqual(tool_results[3].metadata.get("error_type"), "denied")

        skipped = tool_results[4]
        self.assertEqual(skipped.tool_call_id, "c5-skipped")
        self.assertEqual(
            message_text(skipped),
            "连续多次工具调用失败，已暂停继续调用工具，请基于现有结果直接向用户说明情况。",
        )
        self.assertEqual(skipped.metadata.get("error_type"), "denied")
        self.assertEqual(skipped.metadata.get("veto_code"), "loop_guard")
        self.assertIs(skipped.metadata.get("loop_guard_triggered"), True)

        tool_spans = [s for s in trace.spans if s.operation == "execute_tool"]
        self.assertEqual(len(tool_spans), 5)
        self.assertIs(tool_spans[4].attributes.get("skipped"), True)
        self.assertEqual(tool_spans[4].attributes.get("veto_code"), "loop_guard")
        self.assertIs(tool_spans[4].attributes.get("loop_guard_triggered"), True)

    async def test_four_varied_arg_tool_errors_trip_wrap_up_and_force_text_reply(
        self,
    ) -> None:
        executed_queries: list[str] = []

        async def flaky_search(
            args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            executed_queries.append(str(args["value"]))
            raise ToolError(f"查询失败：{args['value']}")

        failing_tool = Tool(
            definition=ToolDefinition(
                name="search_stub",
                description="failing search",
                parameters=build_tool_parameters(_StrictEchoInput),
            ),
            execute=flaky_search,
            metadata=ToolMetadata(
                domain="core", risk_level="L0", idempotency="read_only"
            ),
            input_model=_StrictEchoInput,
        )
        model = _ScriptedModel(
            [
                (
                    ToolCallContent(
                        tool_call_id="t1", name="search_stub", arguments={"value": "q1"}
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="t2", name="search_stub", arguments={"value": "q2"}
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="t3", name="search_stub", arguments={"value": "q3"}
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="t4", name="search_stub", arguments={"value": "q4"}
                    ),
                ),
                "四次不同参数的查询均报错，请核查目标资源。",
            ]
        )
        events: list[AgentEvent] = []
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (),
            model=model,
            tools=(failing_tool,),
            policy=RunPermissionPolicy(enabled_domains=frozenset({"core"})),
            on_event=events.append,
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(executed_queries, ["q1", "q2", "q3", "q4"])
        self.assertEqual(len(model.requests), 5)
        self.assertEqual(model.requests[4].tools, ())
        end_event = events[-1]
        self.assertIsInstance(end_event, AgentEndEvent)
        assert isinstance(end_event, AgentEndEvent)
        self.assertEqual(end_event.status, "ok")

    async def test_misbehaving_model_calling_tool_after_wrap_up_errors_cleanly(
        self,
    ) -> None:
        async def always_fail(
            args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            raise ToolError(f"boom:{args['value']}")

        failing_tool = Tool(
            definition=ToolDefinition(
                name="fail_stub",
                description="always fail",
                parameters=build_tool_parameters(_StrictEchoInput),
            ),
            execute=always_fail,
            metadata=ToolMetadata(domain="core", risk_level="L0"),
            input_model=_StrictEchoInput,
        )
        model = _ScriptedModel(
            [
                (
                    ToolCallContent(
                        tool_call_id="b1", name="fail_stub", arguments={"value": "1"}
                    ),
                    ToolCallContent(
                        tool_call_id="b2", name="fail_stub", arguments={"value": "2"}
                    ),
                    ToolCallContent(
                        tool_call_id="b3", name="fail_stub", arguments={"value": "3"}
                    ),
                    ToolCallContent(
                        tool_call_id="b4", name="fail_stub", arguments={"value": "4"}
                    ),
                ),
                # Wrap-up round (tools=()) still tries to call a tool
                (
                    ToolCallContent(
                        tool_call_id="b5", name="fail_stub", arguments={"value": "5"}
                    ),
                ),
            ]
        )
        events: list[AgentEvent] = []
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (),
            model=model,
            tools=(failing_tool,),
            policy=RunPermissionPolicy(enabled_domains=frozenset({"core"})),
            on_event=events.append,
        )

        self.assertEqual(trace.status, "error")
        self.assertEqual(model.requests[1].tools, ())
        end_event = events[-1]
        assert isinstance(end_event, AgentEndEvent)
        self.assertEqual(end_event.status, "error")
        self.assertIn("工具循环已熔断", end_event.error or "")

    async def test_success_resets_consecutive_failures_and_counts_all_error_sources(
        self,
    ) -> None:
        async def mode_exec(
            args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            val = str(args["value"])
            if val == "tool_error":
                raise ToolError("工具内部错误")
            if val == "unexpected":
                raise RuntimeError("boom")
            if val == "structured_error":
                return ToolResult.from_text("命令返回非零退出码", is_error=True)
            return ToolResult.from_text(f"ok:{val}")

        mixed_tool = Tool(
            definition=ToolDefinition(
                name="mixed",
                description="mixed outcomes",
                parameters=build_tool_parameters(_StrictEchoInput),
            ),
            execute=mode_exec,
            metadata=ToolMetadata(domain="core", risk_level="L0"),
            input_model=_StrictEchoInput,
        )
        approval_tool = Tool(
            definition=ToolDefinition(
                name="guarded",
                description="requires approval",
                parameters=build_tool_parameters(_StrictEchoInput),
            ),
            execute=mode_exec,
            metadata=ToolMetadata(
                domain="core", risk_level="L2", requires_approval_always=True
            ),
            input_model=_StrictEchoInput,
        )
        # 3 failures (tool_error, unexpected_error, approval rejected) -> 1 success -> 3 failures (structured, invalid_args, tool_error)
        model = _ScriptedModel(
            [
                (
                    ToolCallContent(
                        tool_call_id="f1",
                        name="mixed",
                        arguments={"value": "tool_error"},
                    ),
                    ToolCallContent(
                        tool_call_id="f2",
                        name="mixed",
                        arguments={"value": "unexpected"},
                    ),
                    ToolCallContent(
                        tool_call_id="f3",
                        name="guarded",
                        arguments={"value": "need_ok"},
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="s1", name="mixed", arguments={"value": "good"}
                    ),
                ),
                (
                    ToolCallContent(
                        tool_call_id="f4",
                        name="mixed",
                        arguments={"value": "structured_error"},
                    ),
                    ToolCallContent(
                        tool_call_id="f5", name="mixed", arguments={"value": 999}
                    ),
                    ToolCallContent(
                        tool_call_id="f6",
                        name="mixed",
                        arguments={"value": "tool_error"},
                    ),
                ),
                "最终成功收敛。",
            ]
        )
        events: list[AgentEvent] = []
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (),
            model=model,
            tools=(mixed_tool, approval_tool),
            policy=RunPermissionPolicy(enabled_domains=frozenset({"core"})),
            approval_gate=_RejectApprovalGate(),
            on_event=events.append,
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(len(model.requests), 4)
        # Tools were NEVER stripped because consecutive failures reset after s1
        for req in model.requests:
            self.assertEqual({d.name for d in req.tools}, {"mixed", "guarded"})

        tool_results = [
            e.message
            for e in events
            if e.type == "message_end" and isinstance(e.message, ToolResultMessage)
        ]
        self.assertEqual(
            [r.is_error for r in tool_results],
            [True, True, True, False, True, True, True],
        )

    async def test_interrupted_tool_result_does_not_increment_consecutive_failures(
        self,
    ) -> None:
        stop = asyncio.Event()

        async def cancel_aware_exec(
            args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            val = str(args["value"])
            if val == "cancelled_cmd":
                return ToolResult.from_text(
                    "命令已取消",
                    is_error=True,
                    metadata={"termination": "cancelled"},
                )
            if val == "interrupted_meta":
                return ToolResult.from_text(
                    "中断",
                    is_error=True,
                    metadata={"error_type": "interrupted"},
                )
            raise ToolError(f"失败:{val}")

        tool = Tool(
            definition=ToolDefinition(
                name="probe",
                description="probe",
                parameters=build_tool_parameters(_StrictEchoInput),
            ),
            execute=cancel_aware_exec,
            metadata=ToolMetadata(domain="core", risk_level="L0"),
            input_model=_StrictEchoInput,
        )
        # 2 real failures + 2 interrupted results + 1 real failure = total 3 real failures (< 4)
        model = _ScriptedModel(
            [
                (
                    ToolCallContent(
                        tool_call_id="r1", name="probe", arguments={"value": "err1"}
                    ),
                    ToolCallContent(
                        tool_call_id="r2", name="probe", arguments={"value": "err2"}
                    ),
                    ToolCallContent(
                        tool_call_id="i1",
                        name="probe",
                        arguments={"value": "cancelled_cmd"},
                    ),
                    ToolCallContent(
                        tool_call_id="i2",
                        name="probe",
                        arguments={"value": "interrupted_meta"},
                    ),
                    ToolCallContent(
                        tool_call_id="r3", name="probe", arguments={"value": "err3"}
                    ),
                ),
                "未触发熔断，工具仍然可用。",
            ]
        )
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (),
            model=model,
            tools=(tool,),
            stop=stop,
            policy=RunPermissionPolicy(enabled_domains=frozenset({"core"})),
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(len(model.requests), 2)
        self.assertEqual([d.name for d in model.requests[1].tools], ["probe"])


if __name__ == "__main__":
    unittest.main()
