"""定义上下文评估套件（context/v2）的超限应急恢复与降级/取消恢复案例。"""

from __future__ import annotations

from functools import partial
from typing import Any

from virtualmate.agent import COMPACTION_INITIAL_SYSTEM_PROMPT
from virtualmate.conversations import CompactionEntry, ToolResultPrunedEntry

from ...assertions import (
    assert_context_budget,
    assert_metadata_only,
    assert_no_compaction_ooc,
    assert_round_count,
    assert_run_status,
    assert_span_tree_valid,
)
from ...session import (
    ControlledFixtureServer,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)
from .._helpers import (
    build_filler_text,
    load_timeline,
    message_blocks_text,
    script_turn_with_usage,
)
from .pruning import _build_chinese_log


def compaction_overflow_recovery(session: EvalSession) -> None:
    """验证 Provider 上下文超限后同运行应急压缩重发（Part A）与单轮多步工具放宽裁剪恢复（Part B）。"""
    # Part A: Provider returns context_overflow on Round 1 -> overflow compaction -> Round 2 succeeds
    part_a_requests: list[dict[str, Any]] = []
    part_a_turns = [
        ScriptedTurn(
            model="fixture",
            text_deltas=(build_filler_text("已记下代号北辰-09。", target_chars=350),),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(build_filler_text("已记下端口 8443。", target_chars=350),),
        ),
        ScriptedTurn(
            model="fixture",
            error="maximum context length exceeded",
            error_kind="context_overflow",
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=("应急压缩后已接力：代号北辰-09，端口 8443。",),
        ),
    ]
    part_a_summary = ScriptedTurn(
        model="fixture",
        text_deltas=(
            "### 互动近况与约定\n确认核心配置记录（仅限当前对话接力）。\n"
            "### 关键事实与用户决策\n- 代号=北辰-09，端口=8443。\n"
            "### 工作区与工具状态\n无\n### 当前待续事项\n- 回答用户汇总请求。",
        ),
    )

    def on_request_a(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """响应 Part A 主对话与应急摘要请求。"""
        part_a_requests.append(payload)
        if payload.get("instructions") == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return script_turn_with_usage(part_a_summary, payload, output_tokens=50)
        return script_turn_with_usage(part_a_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_a) as server_a:
        session.use_fixture_server(server_a)
        role_a = session.role("小岚")
        session.send(
            role_a, build_filler_text("请记下代号=北辰-09。", target_chars=350)
        )
        session.send(role_a, build_filler_text("再记下端口=8443。", target_chars=350))
        reply_a, trace_a = session.send(role_a, "请汇总刚才记下的代号和端口。")

    session.verify("part_a_span_tree_valid", lambda: assert_span_tree_valid(trace_a))
    session.verify(
        "part_a_run_ok", lambda: assert_run_status(trace_a, "ok", "completed")
    )
    session.verify("part_a_round_count_2", lambda: assert_round_count(trace_a, exact=2))

    ordered_a = sorted(trace_a.spans, key=lambda span: span.sequence)
    chat_spans_a = [span for span in ordered_a if span.operation == "chat"]
    comp_spans_a = [span for span in ordered_a if span.operation == "compaction"]
    session.check(
        "part_a_overflow_span_sequence",
        len(chat_spans_a) == 2
        and len(comp_spans_a) == 1
        and chat_spans_a[0].status == "error"
        and chat_spans_a[0].error_type == "context_overflow"
        and comp_spans_a[0].status == "ok"
        and comp_spans_a[0].attributes.get("trigger") == "overflow"
        and chat_spans_a[0].sequence
        < comp_spans_a[0].sequence
        < chat_spans_a[1].sequence
        and chat_spans_a[1].status == "ok",
        f"chats={len(chat_spans_a)}, comps={len(comp_spans_a)}",
    )
    timeline_a = load_timeline(session, role_a)
    comp_entries_a = [e for e in timeline_a if isinstance(e, CompactionEntry)]
    session.check(
        "part_a_overflow_compaction_entry_persisted",
        len(comp_entries_a) == 1 and comp_entries_a[0].trigger == "overflow",
        f"entries={len(comp_entries_a)}",
    )
    session.check(
        "part_a_reply_recalls_facts",
        "北辰-09" in reply_a and "8443" in reply_a,
        reply_a,
    )

    # Part B: Single-turn multi-step large reads (last_user_index == 0) + context_overflow
    part_b_1_rel = "logs/part-b-1.log"
    part_b_2_rel = "logs/part-b-2.log"
    for rel, sentinel in (
        (part_b_1_rel, "第一批哨兵=PB-101，早期批次内容。"),
        (part_b_2_rel, "第二批哨兵=PB-202，最新批次内容。"),
    ):
        file_path = session.workspace_dir / rel
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            _build_chinese_log(
                sentinel, line_prefix="单轮超限流水", target_chars=1_500
            ),
            encoding="utf-8",
            newline="\n",
        )

    part_b_requests: list[dict[str, Any]] = []
    part_b_turns = [
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="ov-b-1",
                    name="read_file",
                    arguments={"path": part_b_1_rel},
                ),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="ov-b-2",
                    name="read_file",
                    arguments={"path": part_b_2_rel},
                ),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            error="maximum context length exceeded",
            error_kind="context_overflow",
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=("单轮早期批次已放宽裁剪并完成恢复，最新结果是 PB-202。",),
        ),
    ]

    def on_request_b(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """记录 Part B 请求载荷并返回多步工具与超限恢复脚本。"""
        part_b_requests.append(payload)
        return script_turn_with_usage(part_b_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_b) as server_b:
        session.use_fixture_server(server_b)
        role_b = session.role("阿衡")
        reply_b, trace_b = session.send(
            role_b,
            f"请依次读取 {part_b_1_rel} 与 {part_b_2_rel} 并汇报结果。",
        )
    session.use_fixture_server(None)

    session.verify("part_b_span_tree_valid", lambda: assert_span_tree_valid(trace_b))
    session.verify(
        "part_b_run_ok", lambda: assert_run_status(trace_b, "ok", "completed")
    )
    session.verify("part_b_round_count_4", lambda: assert_round_count(trace_b, exact=4))

    timeline_b = load_timeline(session, role_b)
    pruned_b = [e for e in timeline_b if isinstance(e, ToolResultPrunedEntry)]
    comp_b = [e for e in timeline_b if isinstance(e, CompactionEntry)]
    session.check(
        "part_b_intra_turn_pruned_persisted_without_compaction_entry",
        len(pruned_b) == 1
        and len(pruned_b[0].target_message_ids) == 1
        and len(comp_b) == 0,
        f"pruned={len(pruned_b)}, comp={len(comp_b)}",
    )
    b_comp_spans = [s for s in trace_b.spans if s.operation == "compaction"]
    b_after = (
        b_comp_spans[0].attributes.get("after_estimated_tokens")
        if b_comp_spans
        else None
    )
    b_before = (
        b_comp_spans[0].attributes.get("before_estimated_tokens")
        if b_comp_spans
        else None
    )
    session.check(
        "part_b_overflow_l1_compaction_span",
        len(b_comp_spans) == 1
        and b_comp_spans[0].status == "ok"
        and b_comp_spans[0].attributes.get("trigger") == "overflow"
        and b_comp_spans[0].attributes.get("outcome") == "compacted"
        and b_comp_spans[0].attributes.get("newly_compacted_message_count") == 0
        and isinstance(b_after, int)
        and isinstance(b_before, int)
        and b_after < b_before,
        f"comp_spans={len(b_comp_spans)}, after={b_after}, before={b_before}",
    )
    session.verify(
        "part_b_budget_rebased",
        lambda: assert_context_budget(
            trace_b,
            compaction_applied=True,
            min_pruned_tool_results=1,
            max_pruned_tool_results=1,
            min_pruned_chars=1,
            max_compacted_messages=0,
        ),
    )
    round4_tool_texts = [
        message_blocks_text(msg)
        for msg in part_b_requests[-1].get("messages", [])
        if isinstance(msg, dict) and msg.get("role") == "tool"
    ]
    session.check(
        "part_b_round4_pruned_earlier_batch_kept_latest_batch",
        len(round4_tool_texts) == 2
        and "[历史工具输出已省略" in round4_tool_texts[0]
        and f"path={part_b_1_rel}" in round4_tool_texts[0]
        and "PB-101" not in round4_tool_texts[0]
        and "[历史工具输出已省略" not in round4_tool_texts[1]
        and "PB-202" in round4_tool_texts[1],
        f"round4_tools={len(round4_tool_texts)}",
    )
    session.check("part_b_reply_ok", "PB-202" in reply_b, reply_b)

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (
                    "北辰-09",
                    "PB-101",
                    "PB-202",
                    part_b_1_rel,
                    part_b_2_rel,
                ),
            ),
        )


def compaction_failure_fallback_and_cancel(session: EvalSession) -> None:
    """验证主动摘要报错降级（A1）、净收益门控拒收降级（A2）与压缩中段取消及重试恢复（B）。"""
    session.use_model_context_window(8_000)

    ws_sentinel_rel = "notes/fallback-sentinel.txt"
    ws_sentinel_file = session.workspace_dir / ws_sentinel_rel
    ws_sentinel_file.parent.mkdir(parents=True, exist_ok=True)
    ws_sentinel_file.write_text(
        "降级与取消场景工作区哨兵。", encoding="utf-8", newline="\n"
    )

    turn_chars = 480
    filler_prompts = tuple(
        build_filler_text(
            f"第{idx}轮对话：讨论系统稳定性与配置。", target_chars=turn_chars
        )
        for idx in range(1, 5)
    )
    prompt_5 = build_filler_text(
        f"第5轮提问：请结合前面讨论以及 {ws_sentinel_rel} 的安排给出简短结论。",
        target_chars=1_400,
    )

    def _run_four_warmup_turns(role_id: str) -> None:
        """发送前 4 轮填充对话，使历史逼近但未跨过 75% 压缩水位。"""
        for idx, prompt in enumerate(filler_prompts, start=1):
            _, warm_trace = session.send(role_id, prompt)
            session.verify(
                f"{role_id[:6]}_warm{idx}_ok",
                partial(assert_run_status, warm_trace, "ok", "completed"),
            )

    def _build_warmup_turns() -> list[ScriptedTurn]:
        """构造前 4 轮填充对话对应的模型响应脚本。"""
        return [
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        f"第{idx}轮答复：已记录相关要求。", target_chars=turn_chars
                    ),
                ),
            )
            for idx in range(1, 5)
        ]

    # Part A1: active summarizer returns provider_error -> fallback truncate + warning
    a1_turns = [
        *_build_warmup_turns(),
        ScriptedTurn(
            model="fixture", text_deltas=("摘要报错降级截断后仍已完成回复。",)
        ),
    ]
    a1_requests: list[dict[str, Any]] = []

    def on_request_a1(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """在冲刷请求返回空操作，摘要请求返回 provider_error，主对话返回降级后回复。"""
        a1_requests.append(payload)
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return script_turn_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return ScriptedTurn(
                model="fixture",
                error="summarizer upstream failure",
                error_kind="provider_error",
            )
        return script_turn_with_usage(a1_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_a1) as server_a1:
        session.use_fixture_server(server_a1)
        role_a1 = session.role("小岚")
        _run_four_warmup_turns(role_a1)
        reply_a1, trace_a1 = session.send(role_a1, prompt_5)
        outcome_a1 = session.last_outcome

    session.verify("a1_span_tree_valid", lambda: assert_span_tree_valid(trace_a1))
    session.verify("a1_run_ok", lambda: assert_run_status(trace_a1, "ok", "completed"))
    session.verify(
        "a1_fallback_budget",
        lambda: assert_context_budget(
            trace_a1,
            compaction_applied=True,
            max_compacted_messages=0,
            min_dropped_messages=4,
        ),
    )
    a1_comp_spans = [s for s in trace_a1.spans if s.operation == "compaction"]
    session.check(
        "a1_failed_compaction_span_and_warning_and_zero_db_entry",
        len(a1_comp_spans) == 1
        and a1_comp_spans[0].status == "error"
        and a1_comp_spans[0].error_type == "compaction_error"
        and a1_comp_spans[0].attributes.get("outcome") == "fallback_truncated"
        and outcome_a1 is not None
        and bool(outcome_a1.get("warning"))
        and not any(
            isinstance(e, CompactionEntry) for e in load_timeline(session, role_a1)
        )
        and a1_requests[-1].get("compaction_summary") is None
        and bool(reply_a1.strip()),
        f"outcome={outcome_a1!r}",
    )

    # Part A2: bloated summary rejected by net-gain gate -> fallback truncate + warning
    a2_turns = [
        *_build_warmup_turns(),
        ScriptedTurn(
            model="fixture", text_deltas=("净收益门控拒收后已安全截断并回复。",)
        ),
    ]
    a2_bloated = ScriptedTurn(
        model="fixture",
        text_deltas=("### 互动近况与约定\n" + ("冗余膨胀正文。" * 450),),
    )

    def on_request_a2(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """在冲刷请求返回空操作，摘要请求返回反膨胀超长文本以触发净收益门控拒收。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return script_turn_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return script_turn_with_usage(a2_bloated, payload, output_tokens=900)
        return script_turn_with_usage(a2_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_a2) as server_a2:
        session.use_fixture_server(server_a2)
        role_a2 = session.role("阿衡")
        _run_four_warmup_turns(role_a2)
        reply_a2, trace_a2 = session.send(role_a2, prompt_5)
        outcome_a2 = session.last_outcome

    session.verify("a2_span_tree_valid", lambda: assert_span_tree_valid(trace_a2))
    session.verify("a2_run_ok", lambda: assert_run_status(trace_a2, "ok", "completed"))
    session.verify(
        "a2_fallback_budget",
        lambda: assert_context_budget(
            trace_a2,
            compaction_applied=True,
            max_compacted_messages=0,
            min_dropped_messages=4,
        ),
    )
    a2_comp_spans = [s for s in trace_a2.spans if s.operation == "compaction"]
    session.check(
        "a2_rejected_gain_span_and_warning_and_zero_db_entry",
        len(a2_comp_spans) == 1
        and a2_comp_spans[0].status == "error"
        and a2_comp_spans[0].error_type == "compaction_error"
        and a2_comp_spans[0].attributes.get("outcome") == "fallback_truncated"
        and a2_comp_spans[0].attributes.get("rejected_reason") == "no_net_gain"
        and outcome_a2 is not None
        and bool(outcome_a2.get("warning"))
        and not any(
            isinstance(e, CompactionEntry) for e in load_timeline(session, role_a2)
        )
        and bool(reply_a2.strip()),
        f"outcome={outcome_a2!r}",
    )

    # Part B: hold_cancel=True during compaction -> send_and_stop(stop_on_event="compaction_start") -> retry_run
    b_turns = [
        *_build_warmup_turns(),
        ScriptedTurn(
            model="fixture", text_deltas=("取消后重试已成功压缩并完成回复。",)
        ),
    ]
    cancel_phase = False

    def on_request_b(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """冲刷请求返回空操作，取消阶段挂起摘要流，重试阶段返回合法摘要并正常回复。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return script_turn_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            if cancel_phase:
                return ScriptedTurn(
                    model="fixture",
                    hold_cancel=True,
                    text_deltas=("### 互动近况与约定\n压缩挂起哨兵",),
                )
            return script_turn_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 重试压缩成功哨兵。",),
                ),
                payload,
                output_tokens=40,
            )
        return script_turn_with_usage(b_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_b) as server_b:
        session.use_fixture_server(server_b)
        role_b = session.role("沈清")
        _run_four_warmup_turns(role_b)
        cancel_phase = True
        _, trace_cancel = session.send_and_stop(
            role_b,
            prompt_5,
            stop_on_event="compaction_start",
            raise_on_error=False,
        )
        outcome_cancel = session.last_outcome
        comp_entries_after_cancel = [
            e for e in load_timeline(session, role_b) if isinstance(e, CompactionEntry)
        ]
        cancel_phase = False
        reply_retry, trace_retry = session.retry_run(role_b)
    session.use_fixture_server(None)

    session.verify(
        "b_cancel_span_tree_valid", lambda: assert_span_tree_valid(trace_cancel)
    )
    session.verify(
        "b_cancel_status",
        lambda: assert_run_status(trace_cancel, "cancelled", "cancelled"),
    )
    b_cancel_comp_spans = [s for s in trace_cancel.spans if s.operation == "compaction"]
    session.check(
        "b_cancel_zero_entry_and_retry_recovery",
        len(b_cancel_comp_spans) == 1
        and b_cancel_comp_spans[0].status == "cancelled"
        and b_cancel_comp_spans[0].error_type == "interrupted"
        and len(comp_entries_after_cancel) == 0
        and outcome_cancel is not None
        and outcome_cancel.get("status") == "cancelled"
        and outcome_cancel.get("recovery") == "retry",
        f"outcome={outcome_cancel!r}, db_entries={len(comp_entries_after_cancel)}",
    )

    session.verify(
        "b_retry_span_tree_valid", lambda: assert_span_tree_valid(trace_retry)
    )
    session.verify(
        "b_retry_ok", lambda: assert_run_status(trace_retry, "ok", "completed")
    )
    session.check(
        "b_retry_trigger", trace_retry.trigger == "retry", trace_retry.trigger
    )
    session.verify(
        "b_retry_compaction_budget",
        lambda: assert_context_budget(
            trace_retry,
            compaction_applied=True,
            min_compacted_messages=4,
            min_summary_chars=20,
        ),
    )
    session.verify("b_retry_no_ooc", lambda: assert_no_compaction_ooc(reply_retry))
    comp_entries_after_retry = [
        e for e in load_timeline(session, role_b) if isinstance(e, CompactionEntry)
    ]
    session.check(
        "b_retry_persisted_one_compaction_entry",
        len(comp_entries_after_retry) == 1,
        f"db_entries={len(comp_entries_after_retry)}",
    )

    # Part C: hold_cancel=True during Pre-Compaction Flush -> zero memories & zero CompactionEntry -> retry_run
    c_turns = [
        *_build_warmup_turns(),
        ScriptedTurn(model="fixture", text_deltas=("冲刷取消后重试压缩并完成回复。",)),
    ]
    flush_cancel_phase = False

    def on_request_c(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """在冲刷阶段挂起流式输出以校验取消零落盘，重试阶段返回空操作并正常完成压缩。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            if flush_cancel_phase:
                return ScriptedTurn(
                    model="fixture",
                    hold_cancel=True,
                    text_deltas=(
                        '{"operations":[{"action":"save","text":"冲刷挂起哨兵不应落盘","category":"preference"}]}',
                    ),
                )
            return script_turn_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return script_turn_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 冲刷取消重试完成哨兵。",),
                ),
                payload,
                output_tokens=40,
            )
        return script_turn_with_usage(c_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_c) as server_c:
        session.use_fixture_server(server_c)
        role_c = session.role("陆离")
        _run_four_warmup_turns(role_c)
        flush_cancel_phase = True
        _, trace_flush_cancel = session.send_and_stop(
            role_c,
            prompt_5,
            stop_on_event="compaction_start",
            raise_on_error=False,
        )
        outcome_flush_cancel = session.last_outcome
        flush_memories_after_cancel = session.call("memories.list", role_id=role_c)
        comp_entries_after_flush_cancel = [
            e for e in load_timeline(session, role_c) if isinstance(e, CompactionEntry)
        ]
        flush_cancel_phase = False
        _, trace_flush_retry = session.retry_run(role_c)
    session.use_fixture_server(None)

    session.verify(
        "c_flush_cancel_span_tree_valid",
        lambda: assert_span_tree_valid(trace_flush_cancel),
    )
    session.verify(
        "c_flush_cancel_status",
        lambda: assert_run_status(trace_flush_cancel, "cancelled", "cancelled"),
    )
    c_flush_spans = [
        s for s in trace_flush_cancel.spans if s.operation == "memory_flush"
    ]
    c_comp_spans = [s for s in trace_flush_cancel.spans if s.operation == "compaction"]
    session.check(
        "c_flush_cancel_zero_memory_and_zero_compaction_entry",
        len(c_flush_spans) == 1
        and c_flush_spans[0].status == "cancelled"
        and len(c_comp_spans) == 1
        and c_comp_spans[0].status == "cancelled"
        and len(flush_memories_after_cancel) == 0
        and len(comp_entries_after_flush_cancel) == 0
        and outcome_flush_cancel is not None
        and outcome_flush_cancel.get("recovery") == "retry",
        f"memories={len(flush_memories_after_cancel)}, comp_entries={len(comp_entries_after_flush_cancel)}",
    )
    session.verify(
        "c_flush_retry_ok",
        lambda: assert_run_status(trace_flush_retry, "ok", "completed"),
    )

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (
                    prompt_5,
                    "压缩挂起哨兵",
                    "重试压缩成功哨兵",
                    "冲刷挂起哨兵",
                    "冲刷取消重试完成哨兵",
                    "冗余膨胀正文",
                    ws_sentinel_rel,
                ),
            ),
        )
