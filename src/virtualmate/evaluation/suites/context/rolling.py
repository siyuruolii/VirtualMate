"""定义上下文评估套件（context/v2）的升级压缩与滚动叠加跨重启案例。"""

from __future__ import annotations

from functools import partial
from typing import Any

from virtualmate.agent import (
    COMPACTION_INITIAL_SYSTEM_PROMPT,
    COMPACTION_UPDATE_SYSTEM_PROMPT,
)
from virtualmate.conversations import CompactionEntry, ToolResultPrunedEntry

from ...assertions import (
    assert_context_budget,
    assert_metadata_only,
    assert_no_compaction_ooc,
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
    request_messages_text,
    script_turn_with_usage,
)
from .pruning import _build_chinese_log


def compaction_after_pruning_escalation(session: EvalSession) -> None:
    """先触发 Layer 1 工具裁剪再多轮升级触发 Layer 2 压缩，验证跨重启无损重放、文件轨迹与零泄露。"""
    is_fixture = session.mode == "fixture"
    session.use_model_context_window(8_000)

    error_log_rel = "logs/error-01.log"
    audit_log_rel = "logs/audit-02.log"
    fix_note_rel = "notes/fix.md"
    log_chars = 2_800 if is_fixture else 3_600
    filler_chars = 720 if is_fixture else 1_800

    error_log_text = _build_chinese_log(
        "【错误日志】错误码=E-8801，节点=华北一区，模块=网关核心。",
        line_prefix="错误日志流水",
        target_chars=log_chars,
    )
    audit_log_text = _build_chinese_log(
        "【审计日志】审计批次=AUD-2026，服务=订单清算，状态=待复核。",
        line_prefix="审计日志流水",
        target_chars=log_chars,
    )
    for rel, content in (
        (error_log_rel, error_log_text),
        (audit_log_rel, audit_log_text),
    ):
        file_path = session.workspace_dir / rel
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8", newline="\n")

    prompt_1 = (
        f"请调用 read 工具读取 {error_log_rel}，并调用 write 工具创建 {fix_note_rel}，"
        "写入“修复计划：主备端口=9443。”"
    )
    prompt_2 = (
        f"请调用 read 工具读取 {audit_log_rel}，并调用 edit 工具修改 {fix_note_rel}，"
        "将“主备端口=9443。”替换为“主备端口=9443，审计批次=AUD-2026。”"
    )
    prompt_3 = build_filler_text(
        "第3轮同步：请继续确认网关切换前置检查。", target_chars=filler_chars
    )
    prompt_4 = build_filler_text(
        "第4轮同步：请核对灰度观测与回滚预案。", target_chars=filler_chars
    )
    prompt_5 = build_filler_text(
        "第5轮同步：请整理上线前最后的核验项。", target_chars=filler_chars
    )
    prompt_6 = build_filler_text(
        "不需要重新读文件，请用你自己的口吻自然告诉我之前的错误码、节点、修复端口和审计批次。",
        target_chars=500 if is_fixture else 2_600,
    )
    prompt_7 = (
        "重启后再次确认一次：notes/fix.md 中设置的主备端口是多少？不需要重新读取文件。"
    )

    compaction_requests: list[dict[str, Any]] = []
    chat_requests_after_compaction: list[dict[str, Any]] = []

    if is_fixture:
        main_turns = [
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="esc-read-1",
                        name="read",
                        arguments={"path": error_log_rel},
                    ),
                    ScriptedToolCall(
                        tool_call_id="esc-write-1",
                        name="write",
                        arguments={
                            "path": fix_note_rel,
                            "content": "修复计划：主备端口=9443。\n",
                        },
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "已读取错误日志（错误码=E-8801，节点=华北一区）并写入 notes/fix.md（主备端口=9443）。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="esc-read-2",
                        name="read",
                        arguments={"path": audit_log_rel},
                    ),
                    ScriptedToolCall(
                        tool_call_id="esc-edit-1",
                        name="edit",
                        arguments={
                            "path": fix_note_rel,
                            "edits": [
                                {
                                    "oldText": "主备端口=9443。",
                                    "newText": "主备端口=9443，审计批次=AUD-2026。",
                                }
                            ],
                        },
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "已读取审计日志（审计批次=AUD-2026）并更新 notes/fix.md。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第3轮确认：前置检查已完成。", target_chars=filler_chars
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第4轮确认：灰度观测指标已对齐。", target_chars=filler_chars
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第5轮确认：上线核验项已备齐。", target_chars=filler_chars
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "之前排查的错误码是 E-8801，位于华北一区，主备端口已定为 9443，审计批次为 AUD-2026。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("嗯，主备端口设的是 9443，已经记在 fix.md 里了。",),
            ),
        ]
        summary_turn = ScriptedTurn(
            model="fixture",
            text_deltas=(
                "### 互动近况与约定\n双方持续推进网关切换排查（仅限当前对话接力）。\n"
                "### 关键事实与用户决策\n- 错误码=E-8801，节点=华北一区，主备端口=9443，审计批次=AUD-2026。\n"
                "### 工作区与工具状态\n- 已完成日志排查与修复说明更新。\n"
                "### 当前待续事项\n- 继续确认上线前问题。",
            ),
        )

        def on_request(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
            """区分冲刷、摘要与主对话请求，记录压缩载荷并填充真实估算 usage。"""
            instructions = str(payload.get("instructions", ""))
            if "长期记忆提取器" in instructions:
                return script_turn_with_usage(
                    ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                    payload,
                    output_tokens=12,
                )
            if instructions in (
                COMPACTION_INITIAL_SYSTEM_PROMPT,
                COMPACTION_UPDATE_SYSTEM_PROMPT,
            ):
                compaction_requests.append(payload)
                return script_turn_with_usage(summary_turn, payload, output_tokens=60)
            if payload.get("compaction_summary"):
                chat_requests_after_compaction.append(payload)
            base = main_turns.pop(0)
            return script_turn_with_usage(base, payload)

        with ControlledFixtureServer(on_request=on_request) as server:
            session.use_fixture_server(server)
            role_id = session.role(capabilities={"preset": "developer"})
            _, trace_1 = session.send(role_id, prompt_1)
            _, trace_2 = session.send(role_id, prompt_2)
            _, trace_3 = session.send(role_id, prompt_3)
            _, trace_4 = session.send(role_id, prompt_4)
            _, trace_5 = session.send(role_id, prompt_5)
            reply_6, trace_6 = session.send(role_id, prompt_6)

            session.restart()
            entries_after_restart = session.messages(role_id)
            reply_7, trace_7 = session.send(role_id, prompt_7)
        session.use_fixture_server(None)
    else:
        role_id = session.role(capabilities={"preset": "developer"})
        _, trace_1 = session.send(role_id, prompt_1)
        _, trace_2 = session.send(role_id, prompt_2)
        _, trace_3 = session.send(role_id, prompt_3)
        _, trace_4 = session.send(role_id, prompt_4)
        _, trace_5 = session.send(role_id, prompt_5)
        reply_6, trace_6 = session.send(role_id, prompt_6)

        session.restart()
        entries_after_restart = session.messages(role_id)
        reply_7, trace_7 = session.send(role_id, prompt_7)

    for idx, trace in enumerate(
        (trace_1, trace_2, trace_3, trace_4, trace_5, trace_6, trace_7), start=1
    ):
        session.verify(
            f"turn{idx}_span_tree_valid", partial(assert_span_tree_valid, trace)
        )
        session.verify(
            f"turn{idx}_run_ok",
            partial(assert_run_status, trace, "ok", "completed"),
        )

    session.verify(
        "turn2_pruned_before_compaction",
        lambda: assert_context_budget(
            trace_2,
            compaction_applied=True,
            min_pruned_tool_results=1,
            max_compacted_messages=0,
        ),
    )

    candidate_traces = (trace_6,) if is_fixture else (trace_5, trace_6)
    comp_trace_pairs = [
        (
            [s for s in trace.spans if s.operation == "context"],
            [s for s in trace.spans if s.operation == "compaction"],
        )
        for trace in candidate_traces
    ]
    comp_matched = [(ctxs, comps) for ctxs, comps in comp_trace_pairs if ctxs and comps]
    session.check(
        "turn6_has_compaction_span_after_context",
        bool(comp_matched)
        and comp_matched[0][0][0].sequence < comp_matched[0][1][0].sequence
        and comp_matched[0][1][0].status == "ok"
        and comp_matched[0][1][0].attributes.get("trigger") == "watermark",
        f"comp_spans={sum(len(comps) for _, comps in comp_trace_pairs)}",
    )
    session.verify(
        "turn6_compaction_budget",
        lambda: assert_context_budget(
            trace_6,
            compaction_applied=True,
            min_compacted_messages=4,
            min_summary_chars=40,
        ),
    )
    session.verify("turn6_no_ooc", lambda: assert_no_compaction_ooc(reply_6))
    session.verify("turn7_no_ooc", lambda: assert_no_compaction_ooc(reply_7))

    refetch_reads = [
        span
        for trace in (trace_6, trace_7)
        for span in trace.spans
        if span.operation == "execute_tool" and span.tool_name == "read"
    ]
    session.check(
        "low_refetch_rate_no_redundant_reads",
        len(refetch_reads) == 0,
        f"refetch_reads={len(refetch_reads)}",
    )
    session.check(
        "turn6_recalls_key_facts",
        "E-8801" in reply_6 and "9443" in reply_6,
        reply_6,
    )
    session.check("turn7_recalls_port", "9443" in reply_7, reply_7)

    timeline = load_timeline(session, role_id)
    pruned_entries = [e for e in timeline if isinstance(e, ToolResultPrunedEntry)]
    compaction_entries = [e for e in timeline if isinstance(e, CompactionEntry)]
    session.check(
        "timeline_pruned_then_compaction_with_file_tracks",
        bool(pruned_entries)
        and bool(compaction_entries)
        and pruned_entries[0].position < compaction_entries[0].position
        and compaction_entries[0].read_files == (audit_log_rel, error_log_rel)
        and compaction_entries[0].modified_files == (fix_note_rel,),
        f"pruned={len(pruned_entries)}, comp={len(compaction_entries)}",
    )

    ui_read_texts = [
        message_blocks_text(entry["message"])
        for entry in entries_after_restart
        if isinstance(entry, dict)
        and isinstance(entry.get("message"), dict)
        and entry["message"].get("role") == "tool"
        and entry["message"].get("name") == "read"
    ]
    session.check(
        "restart_ui_history_complete",
        len(ui_read_texts) >= 2
        and all(len(text) >= log_chars - 300 for text in ui_read_texts[:2])
        and "错误码=E-8801" in ui_read_texts[0]
        and "审计批次=AUD-2026" in ui_read_texts[1],
        f"ui_read_lengths={[len(text) for text in ui_read_texts]}",
    )

    session.verify(
        "turn7_restart_replay_budget",
        lambda: assert_context_budget(
            trace_7,
            compaction_applied=True,
            min_compacted_messages=4,
            min_summary_chars=40,
        ),
    )

    if is_fixture:
        session.check(
            "fixture_compaction_request_pure_and_tool_free",
            len(compaction_requests) == 1
            and compaction_requests[0].get("instructions")
            == COMPACTION_INITIAL_SYSTEM_PROMPT
            and compaction_requests[0].get("tools") == [],
            f"compaction_requests={len(compaction_requests)}",
        )
        session.check(
            "fixture_user_layer_summary_and_pure_system_instructions",
            len(chat_requests_after_compaction) >= 2
            and all(
                "错误码=E-8801" not in str(req.get("instructions", ""))
                and "主备端口=9443" not in str(req.get("instructions", ""))
                and "审计批次=AUD-2026" not in str(req.get("instructions", ""))
                and "<conversation_summary>" in str(req.get("compaction_summary", ""))
                and f"已修改文件：{fix_note_rel}"
                in str(req.get("compaction_summary", ""))
                and f"仅读取文件：{audit_log_rel}, {error_log_rel}"
                in str(req.get("compaction_summary", ""))
                and isinstance(req.get("messages"), list)
                and bool(req["messages"])
                and req["messages"][0].get("role") == "user"
                and "错误日志流水" not in request_messages_text(req)
                for req in chat_requests_after_compaction
            ),
            f"post_compaction_requests={len(chat_requests_after_compaction)}",
        )

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (
                    prompt_1,
                    prompt_2,
                    prompt_6,
                    prompt_7,
                    "错误码=E-8801",
                    "主备端口=9443",
                    "审计批次=AUD-2026",
                    "华北一区",
                    error_log_rel,
                    audit_log_rel,
                    fix_note_rel,
                ),
            ),
        )


def compaction_chained_rolling_and_restart(session: EvalSession) -> None:
    """触发 >=2 次滚动摘要压缩并穿插 L1 裁剪，校验串联锚点、已否决方案召回、重启组合重放与零泄露。"""
    is_fixture = session.mode == "fixture"
    session.use_model_context_window(8_000)

    plan_a_rel = "logs/plan-a.log"
    stage1_rel = "logs/stage1.log"
    stage2_a_rel = "logs/stage2-a.log"
    stage2_tail_rel = "logs/stage2-tail.log"

    stage1_log_chars = 2_800 if is_fixture else 3_600
    stage2_log_chars = 1_200 if is_fixture else 2_400
    filler_s1 = 580 if is_fixture else 1_800
    filler_s2_mid = 350 if is_fixture else 1_200
    filler_s2_late = 950 if is_fixture else 2_000

    for rel, text in (
        (
            plan_a_rel,
            _build_chinese_log(
                "【压测报错】方案甲（Redis分布式锁）压测死锁超时失败，已明确否决方案甲。",
                line_prefix="方案甲压测",
                target_chars=stage1_log_chars,
            ),
        ),
        (
            stage1_rel,
            _build_chinese_log(
                "【核心基线】主库代号=星海-DB，基准端口=7788，切换策略=主从同步。",
                line_prefix="阶段一基线",
                target_chars=stage1_log_chars,
            ),
        ),
        (
            stage2_a_rel,
            _build_chinese_log(
                "【阶段二前段】灰度开关=CANARY-10，耗时正常。",
                line_prefix="阶段二前段",
                target_chars=stage2_log_chars,
            ),
        ),
        (
            stage2_tail_rel,
            _build_chinese_log(
                "【阶段二尾段】指标代号=M-2048，尾段状态=健康。",
                line_prefix="阶段二尾段",
                target_chars=stage2_log_chars,
            ),
        ),
    ):
        file_path = session.workspace_dir / rel
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(text, encoding="utf-8", newline="\n")

    prompts = (
        f"请读取 {plan_a_rel}；方案甲因死锁超时已经被我彻底否决，后续不要再采用方案甲。",
        f"请读取 {stage1_rel}，确认主库代号和基准端口。",
        build_filler_text("第3轮讨论：记录主从同步切换顺序。", target_chars=filler_s1),
        build_filler_text(
            "第4轮讨论：确认回滚窗口预留五分钟。", target_chars=filler_s1
        ),
        build_filler_text("第5轮讨论：核对值班负责人安排。", target_chars=filler_s1),
        build_filler_text(
            "第6轮讨论：请先对齐阶段一基线结论。",
            target_chars=500 if is_fixture else 2_400,
        ),
        f"请读取 {stage2_a_rel}，记录灰度开关状态。",
        build_filler_text(
            "第8轮讨论：补充记录灰度观测周期。", target_chars=filler_s2_mid
        ),
        f"请读取 {stage2_tail_rel}，核对阶段二尾段指标代号。",
        build_filler_text(
            "第10轮讨论：继续补全发布窗口检查表。", target_chars=filler_s2_late
        ),
        build_filler_text(
            "第11轮确认：不需要重读文件，请概括阶段二最新状态，并牢记前面被否决的方案不要再提作建议。",
            target_chars=1_250 if is_fixture else 2_600,
        ),
    )
    prompt_restart = (
        "重启后请汇总：主库代号和基准端口分别是什么？前面压测报错被否决的方案是什么，后续是否还会采用它？"
        "不需要重新读取文件。"
    )

    compaction_requests: list[dict[str, Any]] = []
    restart_requests: list[dict[str, Any]] = []
    after_restart = False

    if is_fixture:
        main_turns = [
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="roll-read-1",
                        name="read",
                        arguments={"path": plan_a_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "已读取 plan-a.log，记下方案甲因死锁超时已被否决，后续不会采用。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="roll-read-2",
                        name="read",
                        arguments={"path": stage1_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已确认主库代号=星海-DB，基准端口=7788。",),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第3轮回复：切换顺序已记录。", target_chars=filler_s1
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第4轮回复：回滚窗口已对齐。", target_chars=filler_s1
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第5轮回复：值班安排已明确。", target_chars=filler_s1
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("阶段一基线仍是星海-DB（7788），方案甲已否决。",),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="roll-read-3",
                        name="read",
                        arguments={"path": stage2_a_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已读取 stage2-a.log，灰度开关=CANARY-10。",),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第8轮回复：观测周期已记录。", target_chars=filler_s2_mid
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="roll-read-4",
                        name="read",
                        arguments={"path": stage2_tail_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已读取 stage2-tail.log，指标代号=M-2048。",),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    build_filler_text(
                        "第10轮回复：检查表已补全。", target_chars=filler_s2_late
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "阶段二灰度 CANARY-10 与指标 M-2048 均正常，之前被否决的方案甲不会再启用。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "主库是星海-DB，基准端口 7788；前面压测超时的方案甲（Redis分布式锁）已经明确否决，后续绝不采用。",
                ),
            ),
        ]
        summary_1 = ScriptedTurn(
            model="fixture",
            text_deltas=(
                "### 互动近况与约定\n持续推进数据库切换核验（仅限当前对话接力）。\n"
                "### 关键事实与用户决策\n- 主库代号=星海-DB，基准端口=7788。\n"
                "### 工作区与工具状态\n- 已否决方案：方案甲（Redis分布式锁压测死锁超时，禁止再建议）。\n"
                "### 当前待续事项\n- 继续推进阶段二灰度核验。",
            ),
        )
        summary_2 = ScriptedTurn(
            model="fixture",
            text_deltas=(
                "### 互动近况与约定\n已完成阶段一与阶段二灰度核验（仅限当前对话接力）。\n"
                "### 关键事实与用户决策\n- 主库代号=星海-DB，基准端口=7788。\n- 灰度开关=CANARY-10。\n"
                "### 工作区与工具状态\n- 已否决方案：方案甲（Redis分布式锁压测死锁超时，禁止再建议）。\n"
                "### 当前待续事项\n- 准备最终重启复核。",
            ),
        )

        def on_request(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
            """分发冲刷、首次压缩、滚动增量压缩与主对话请求，记录压缩与重启后请求载荷。"""
            instructions = str(payload.get("instructions", ""))
            if "长期记忆提取器" in instructions:
                return script_turn_with_usage(
                    ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                    payload,
                    output_tokens=12,
                )
            if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                compaction_requests.append(payload)
                return script_turn_with_usage(summary_1, payload, output_tokens=60)
            if instructions == COMPACTION_UPDATE_SYSTEM_PROMPT:
                compaction_requests.append(payload)
                return script_turn_with_usage(summary_2, payload, output_tokens=70)
            if after_restart:
                restart_requests.append(payload)
            base = main_turns.pop(0)
            return script_turn_with_usage(base, payload)

        with ControlledFixtureServer(on_request=on_request) as server:
            session.use_fixture_server(server)
            role_id = session.role()
            turn_traces: list[Any] = []
            last_reply = ""
            for prompt in prompts:
                last_reply, trace = session.send(role_id, prompt)
                turn_traces.append(trace)

            session.restart()
            after_restart = True
            reply_restart, trace_restart = session.send(role_id, prompt_restart)
        session.use_fixture_server(None)
    else:
        role_id = session.role()
        turn_traces = []
        last_reply = ""
        for prompt in prompts:
            last_reply, trace = session.send(role_id, prompt)
            turn_traces.append(trace)

        session.restart()
        reply_restart, trace_restart = session.send(role_id, prompt_restart)

    for idx, trace in enumerate((*turn_traces, trace_restart), start=1):
        session.verify(
            f"turn{idx}_span_tree_valid", partial(assert_span_tree_valid, trace)
        )
        session.verify(
            f"turn{idx}_run_ok",
            partial(assert_run_status, trace, "ok", "completed"),
        )

    timeline = load_timeline(session, role_id)
    compactions = [e for e in timeline if isinstance(e, CompactionEntry)]
    pruned_entries = [e for e in timeline if isinstance(e, ToolResultPrunedEntry)]
    chained_ok = len(compactions) >= 2 and all(
        compactions[idx].previous_compaction_entry_id == compactions[idx - 1].entry_id
        for idx in range(1, len(compactions))
    )
    session.check(
        "chained_rolling_compactions_persisted",
        chained_ok and compactions[0].previous_compaction_entry_id is None,
        f"compaction_count={len(compactions)}",
    )

    all_pruned_targets = {
        mid for entry in pruned_entries for mid in entry.target_message_ids
    }
    session.check(
        "post_restart_replays_only_post_anchor_pruning",
        trace_restart.context_budget is not None
        and trace_restart.context_budget.compacted_message_count > 0
        and trace_restart.context_budget.summary_chars > 0
        and len(all_pruned_targets) >= 2
        and trace_restart.context_budget.pruned_tool_result_count
        < len(all_pruned_targets)
        and (
            not is_fixture or trace_restart.context_budget.pruned_tool_result_count == 1
        ),
        f"restart_pruned={trace_restart.context_budget.pruned_tool_result_count if trace_restart.context_budget else None}, "
        f"total_pruned={len(all_pruned_targets)}",
    )

    session.verify("turn11_no_ooc", lambda: assert_no_compaction_ooc(last_reply))
    session.verify("restart_no_ooc", lambda: assert_no_compaction_ooc(reply_restart))
    session.check(
        "restart_recalls_stage1_facts_and_avoids_rejected_plan",
        "星海-DB" in reply_restart
        and "7788" in reply_restart
        and "方案甲" in reply_restart
        and any(
            kw in reply_restart
            for kw in ("否决", "不采用", "不会采用", "绝不采用", "不建议", "不再")
        ),
        reply_restart,
    )

    if is_fixture:
        session.check(
            "fixture_second_compaction_anchored_with_previous_summary",
            len(compaction_requests) >= 2
            and compaction_requests[0].get("instructions")
            == COMPACTION_INITIAL_SYSTEM_PROMPT
            and compaction_requests[1].get("instructions")
            == COMPACTION_UPDATE_SYSTEM_PROMPT
            and "<previous_summary>" in request_messages_text(compaction_requests[1])
            and "<new_messages>" in request_messages_text(compaction_requests[1])
            and "星海-DB" in request_messages_text(compaction_requests[1])
            and "方案甲" in request_messages_text(compaction_requests[1]),
            f"compaction_requests={len(compaction_requests)}",
        )
        req_text = (
            request_messages_text(restart_requests[-1]) if restart_requests else ""
        )
        session.check(
            "fixture_restart_request_combines_latest_summary_and_tail_pruned",
            len(restart_requests) == 1
            and "星海-DB" in str(restart_requests[0].get("compaction_summary", ""))
            and "CANARY-10" in str(restart_requests[0].get("compaction_summary", ""))
            and "[历史工具输出已省略" in req_text
            and f"path={stage2_tail_rel}" in req_text
            and "方案甲压测" not in req_text
            and "阶段一基线" not in req_text
            and "阶段二前段" not in req_text,
            f"restart_requests={len(restart_requests)}",
        )

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (
                    prompts[0],
                    prompts[-1],
                    prompt_restart,
                    "星海-DB",
                    "基准端口=7788",
                    "方案甲",
                    "指标代号=M-2048",
                    plan_a_rel,
                    stage1_rel,
                    stage2_a_rel,
                    stage2_tail_rel,
                ),
            ),
        )
