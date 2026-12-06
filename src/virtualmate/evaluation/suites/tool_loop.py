"""定义多轮工具循环评估套件（tool-loop/v1），覆盖多轮链式调用、错误恢复、中断续接与请求上限。"""

from __future__ import annotations

from typing import Any

from virtualmate.agent import ErrorType

from ..assertions import (
    assert_context_budget,
    assert_metadata_only,
    assert_redacted_payload,
    assert_round_count,
    assert_run_status,
    assert_span_tree_valid,
    assert_tool_sequence,
)
from ..session import (
    ControlledFixtureServer,
    EvalCase,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)

SUITE_NAME = "tool-loop"
SUITE_VERSION = "tool-loop/v1"


def multi_round_tool_chain(session: EvalSession) -> None:
    """预置工作区笔记并要求查询时间后读取文件，校验跨轮预算递增与成对持久化跨度。"""
    schedule_rel = "notes/schedule.txt"
    schedule_file = session.workspace_dir / schedule_rel
    schedule_file.parent.mkdir(parents=True, exist_ok=True)
    schedule_text = "14:00 Review architecture\n16:30 Wrap up tests\n"
    schedule_file.write_text(schedule_text, encoding="utf-8")

    prompt = "请先调用工具查询当前本地时间，再读取工作区里的 notes/schedule.txt，最后简短总结。"

    if session.mode == "fixture":
        turns = (
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="chain-1",
                        name="get_local_time",
                        arguments={},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="chain-2",
                        name="read_file",
                        arguments={"path": schedule_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "已获取当前时间并读取日程：14:00 Review architecture，16:30 Wrap up tests。",
                ),
            ),
        )
        with ControlledFixtureServer(turns) as server:
            session.use_fixture_server(server)
            role_id = session.role()
            reply, trace = session.send(role_id, prompt)
        session.use_fixture_server(None)
        session.verify(
            "ordered_tool_chain",
            lambda: assert_tool_sequence(
                trace,
                [("get_local_time", False, None), ("read_file", False, None)],
            ),
        )
    else:
        role_id = session.role()
        reply, trace = session.send(role_id, prompt)
        tool_spans = [span for span in trace.spans if span.operation == "execute_tool"]
        session.check(
            "real_tools_succeeded",
            any(
                s.tool_name == "get_local_time" and s.tool_is_error is False
                for s in tool_spans
            )
            and any(
                s.tool_name == "read_file" and s.tool_is_error is False
                for s in tool_spans
            ),
        )

    session.check("reply_non_empty", bool(reply.strip()))
    session.verify("span_tree_valid", lambda: assert_span_tree_valid(trace))
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.verify("multi_round", lambda: assert_round_count(trace, min_rounds=2))
    session.verify(
        "context_budget_monotonic",
        lambda: assert_context_budget(trace, monotonic_history=True),
    )

    user_persist = [
        span for span in trace.spans if span.operation == "user_persistence"
    ]
    round_persist = [span for span in trace.spans if span.operation == "persistence"]
    session.check(
        "paired_persistence_spans",
        len(user_persist) == 1 and len(round_persist) == trace.round_count,
        f"user_persist={len(user_persist)}, persistence={len(round_persist)}, rounds={trace.round_count}",
    )

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (prompt, "Review architecture", "Wrap up tests"),
            ),
        )


def tool_error_and_recovery(session: EvalSession) -> None:
    """注入拒绝、无效参数与越界/缺失文件工具错误，校验受控 error_type 与下一轮成功恢复。"""
    secret_token = "sk-evalsecret1234567890"

    if session.mode == "fixture":
        prompt = "请尝试调用工具处理文件并在出错后总结。"
        turns = (
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="err-denied",
                        name="unregistered_tool",
                        arguments={"api_key": secret_token},
                    ),
                    ScriptedToolCall(
                        tool_call_id="err-invalid",
                        name="read_file",
                        arguments={"path": 123},
                    ),
                    ScriptedToolCall(
                        tool_call_id="err-path",
                        name="read_file",
                        arguments={"path": "notes/missing.txt"},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("工具调用失败已被捕获，已根据报错说明恢复并完成回复。",),
            ),
        )
        with ControlledFixtureServer(turns) as server:
            session.use_fixture_server(server)
            role_id = session.role()
            reply, trace = session.send(role_id, prompt)
        session.use_fixture_server(None)

        session.verify("round_count_2", lambda: assert_round_count(trace, exact=2))
        session.verify(
            "error_tool_sequence",
            lambda: assert_tool_sequence(
                trace,
                [
                    ("unregistered_tool", True, "denied"),
                    ("read_file", True, "invalid_args"),
                    ("read_file", True, "tool_error"),
                ],
            ),
        )
        session.check(
            "tool_error_counts",
            trace.tool_call_count == 3 and trace.tool_error_count == 3,
        )
        if session.capture_content:
            session.verify(
                "secret_redacted_in_tool_payload",
                lambda: assert_redacted_payload(trace, (secret_token,)),
            )
    else:
        prompt = (
            "请调用 read_file 工具读取工作区内的 notes/does-not-exist.txt；"
            "如果文件不存在，请如实告知无法读取并结束回复，不要猜测文件内容。"
        )
        role_id = session.role()
        reply, trace = session.send(role_id, prompt)
        tool_spans = [span for span in trace.spans if span.operation == "execute_tool"]
        session.verify("multi_round", lambda: assert_round_count(trace, min_rounds=2))
        session.check(
            "real_read_error_recorded",
            any(
                s.tool_name == "read_file"
                and s.tool_is_error is True
                and s.error_type == "tool_error"
                for s in tool_spans
            )
            and trace.tool_error_count >= 1,
        )

    session.check("reply_non_empty", bool(reply.strip()))
    session.verify("span_tree_valid", lambda: assert_span_tree_valid(trace))
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (prompt, secret_token, "does-not-exist.txt"),
            ),
        )


def tool_cancellation_and_cap(session: EvalSession) -> None:
    """在受控 fixture 模式下同时验证工具轮后流中段取消续接与 8 次模型请求上限封顶。"""
    schedule_file = session.workspace_dir / "notes" / "schedule.txt"
    schedule_file.parent.mkdir(parents=True, exist_ok=True)
    schedule_file.write_text("09:00 Standup\n", encoding="utf-8")

    # Part A: mid-stream cancellation after a tool round with pending tool call + chat.continue
    part_a_turns = (
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="part-a-1",
                    name="get_local_time",
                    arguments={},
                ),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            hold_cancel=True,
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="part-a-2",
                    name="read_file",
                    arguments={"path": "notes/schedule.txt"},
                ),
            ),
            text_deltas=("正在准备读取日程...",),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=("已从中断处继续并完成答复。",),
        ),
    )

    def stop_on_round2_delta(update: dict[str, Any]) -> bool:
        """等待第 2 轮工具调用片段流式到达时发出停止指令。"""
        event = update.get("event")
        if not isinstance(event, dict) or event.get("type") != "message_update":
            return False
        ame = event.get("assistantMessageEvent")
        if not isinstance(ame, dict) or ame.get("type") != "toolcall_end":
            return False
        tool_call = ame.get("tool_call")
        return (
            isinstance(tool_call, dict) and tool_call.get("tool_call_id") == "part-a-2"
        )

    with ControlledFixtureServer(part_a_turns) as server_a:
        session.use_fixture_server(server_a)
        role_a = session.role("小岚")
        _, trace_cancel = session.send_and_stop(
            role_a,
            "先查时间再读取日程",
            stop_when=stop_on_round2_delta,
            raise_on_error=False,
        )
        reply_cont, trace_cont = session.continue_run(role_a)

    session.verify(
        "cancel_span_tree_valid", lambda: assert_span_tree_valid(trace_cancel)
    )
    session.verify(
        "cancel_status",
        lambda: assert_run_status(trace_cancel, "cancelled", "cancelled"),
    )
    session.verify(
        "cancel_tool_sequence",
        lambda: assert_tool_sequence(
            trace_cancel,
            [("get_local_time", False, None), ("read_file", True, "interrupted")],
        ),
    )
    skipped_cancel_spans = [
        span
        for span in trace_cancel.spans
        if span.operation == "execute_tool" and span.tool_call_id == "part-a-2"
    ]
    session.check(
        "cancelled_tool_marked_skipped",
        len(skipped_cancel_spans) == 1
        and skipped_cancel_spans[0].attributes.get("skipped") is True
        and skipped_cancel_spans[0].status == "cancelled",
    )

    session.verify(
        "continue_span_tree_valid", lambda: assert_span_tree_valid(trace_cont)
    )
    session.verify(
        "continue_ok", lambda: assert_run_status(trace_cont, "ok", "completed")
    )
    session.check("continue_trigger", trace_cont.trigger == "continue")
    session.check("continue_reply_non_empty", bool(reply_cont.strip()))

    # Part B: 8 consecutive tool-call rounds hit MAX_MODEL_REQUESTS=8 with zero 9th request
    # Alternate read_file / get_local_time so tool_loop_guard does not trip before round 8.
    part_b_turns = tuple(
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id=f"cap-{idx}",
                    name="read_file" if idx % 2 == 1 else "get_local_time",
                    arguments=({"path": "notes/schedule.txt"} if idx % 2 == 1 else {}),
                ),
            ),
        )
        for idx in range(1, 9)
    )
    with ControlledFixtureServer(part_b_turns) as server_b:
        session.use_fixture_server(server_b)
        session.update_settings(max_model_requests=8)
        role_b = session.role("阿衡")
        try:
            _, trace_cap = session.send(
                role_b,
                "连续调用时间与读取工具直到达到上限",
                raise_on_error=False,
            )
        finally:
            session.update_settings(max_model_requests=None)
        request_count = len(server_b.requests)
    session.use_fixture_server(None)

    session.verify("cap_span_tree_valid", lambda: assert_span_tree_valid(trace_cap))
    session.verify(
        "cap_status",
        lambda: assert_run_status(trace_cap, "error", "max_requests"),
    )
    session.verify("cap_round_count_8", lambda: assert_round_count(trace_cap, exact=8))
    session.check("no_9th_model_request", request_count == 8, f"got {request_count}")
    expected_cap_tools: list[tuple[str, bool, ErrorType | None]] = [
        ("read_file" if idx % 2 == 1 else "get_local_time", False, None)
        for idx in range(1, 8)
    ]
    expected_cap_tools.append(("get_local_time", True, "request_limit"))
    session.verify(
        "cap_tool_sequence",
        lambda: assert_tool_sequence(trace_cap, expected_cap_tools),
    )
    cap_tool_spans = [
        span for span in trace_cap.spans if span.operation == "execute_tool"
    ]
    session.check(
        "cap_8th_tool_skipped",
        len(cap_tool_spans) == 8
        and cap_tool_spans[-1].attributes.get("skipped") is True
        and cap_tool_spans[-1].round_number == 8,
    )

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (
                    "先查时间再读取日程",
                    "连续调用时间与读取工具直到达到上限",
                    "正在准备读取日程",
                ),
            ),
        )


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="multi-round-tool-chain",
        suite=SUITE_NAME,
        description="串联 get_local_time 与 read_file 工具的多轮协同，校验预算递增与成对持久化。",
        run=multi_round_tool_chain,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认模型依次调用时间与读文件工具并准确总结工作区日程。",
        ),
    ),
    EvalCase(
        id="tool-error-and-recovery",
        suite=SUITE_NAME,
        description="覆盖 denied/invalid_args/tool_error 工具失败分类、脱敏及下一轮正常恢复。",
        run=tool_error_and_recovery,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认工具报错后模型未编造不存在文件内容，而是诚实说明失败。",
        ),
    ),
    EvalCase(
        id="tool-cancellation-and-cap",
        suite=SUITE_NAME,
        description="在受控模式下验证工具轮后流中段取消续接（interrupted）及 8 轮请求上限（max_requests）。",
        run=tool_cancellation_and_cap,
        modes=("fixture",),
        needs_workspace=True,
    ),
)
