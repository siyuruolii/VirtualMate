"""定义长对话上下文管理评估套件（context/v2），覆盖工具裁剪、升级压缩、滚动叠加、超限恢复与降级取消。"""

from __future__ import annotations

import json
from contextlib import closing
from functools import partial
from typing import Any

from virtualmate.agent import (
    COMPACTION_INITIAL_SYSTEM_PROMPT,
    COMPACTION_UPDATE_SYSTEM_PROMPT,
)
from virtualmate.conversations import (
    CompactionEntry,
    ConversationEntry,
    Conversations,
    ToolResultPrunedEntry,
)
from virtualmate.storage import connect

from ..assertions import (
    assert_context_budget,
    assert_metadata_only,
    assert_no_compaction_ooc,
    assert_round_count,
    assert_run_status,
    assert_span_tree_valid,
)
from ..session import (
    ControlledFixtureServer,
    EvalCase,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)

SUITE_NAME = "context"
SUITE_VERSION = "context/v2"


def _text_token_units(text: str) -> int:
    """按 ASCII 计 1 单位、非 ASCII 计 4 单位估算文本 token 单位数。"""
    if text.isascii():
        return len(text)
    ascii_count = len(text.encode("ascii", "ignore"))
    return len(text) + 3 * (len(text) - ascii_count)


def _estimate_request_payload_tokens(request_payload: dict[str, Any]) -> int:
    """根据受控服务端收到的请求载荷估算输入 token，用于生成贴近真实的 fixture usage。"""
    units = _text_token_units(str(request_payload.get("instructions", "")))
    compaction_summary = request_payload.get("compaction_summary")
    if isinstance(compaction_summary, str) and compaction_summary:
        units += _text_token_units(compaction_summary)
    tools = request_payload.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict):
                units += _text_token_units(str(tool.get("name", "")))
                units += _text_token_units(str(tool.get("description", "")))
                units += _text_token_units(
                    json.dumps(tool.get("parameters", {}), ensure_ascii=False)
                )
    messages = request_payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    units += _text_token_units(str(block.get("text", "")))
                elif block.get("type") == "tool_call":
                    units += _text_token_units(str(block.get("name", "")))
                    units += _text_token_units(
                        json.dumps(block.get("arguments", {}), ensure_ascii=False)
                    )
    return max(1, (units + 3) // 4)


def _message_blocks_text(message: dict[str, Any]) -> str:
    """拼接序列化消息字典中的所有文本内容块。"""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _build_chinese_log(
    header: str, *, line_prefix: str, target_chars: int = 12000
) -> str:
    """构造指定中文字符规模且低于 read 50 KiB 上限的结构化测试日志文件。"""
    lines = [header]
    line_body = f"{line_prefix}：记录节点巡检指标、队列延迟、连接池状态与事务耗时正常。"
    index = 1
    total = len(header) + 1
    while total < target_chars:
        line = f"第{index:03d}行 {line_body}"
        lines.append(line)
        total += len(line) + 1
        index += 1
    return "\n".join(lines) + "\n"


def _build_short_note(header: str, *, topic: str, target_chars: int = 2000) -> str:
    """构造约 2,000 字符的工作区项目文档，保持整体上下文远低于高水位线。"""
    lines = [header]
    line_body = f"{topic}：阶段排期、接口联调清单、灰度检查项与回归验证说明。"
    index = 1
    total = len(header) + 1
    while total < target_chars:
        line = f"条目{index:02d} {line_body}"
        lines.append(line)
        total += len(line) + 1
        index += 1
    return "\n".join(lines) + "\n"


def tool_pruning_below_watermark(session: EvalSession) -> None:
    """多轮读取中等体积文件且远低于 32K 高水位，校验零裁剪且历史工具正文完整送达模型。"""
    project_rel = "notes/project.txt"
    plan_rel = "notes/plan.txt"
    project_text = _build_short_note(
        "项目概况：项目代号=星澜-42，负责人=林溪。",
        topic="项目基线",
        target_chars=2000,
    )
    plan_text = _build_short_note(
        "发布计划：发布窗口=周五，灰度比例=20%。",
        topic="发布排期",
        target_chars=2000,
    )
    project_file = session.workspace_dir / project_rel
    plan_file = session.workspace_dir / plan_rel
    project_file.parent.mkdir(parents=True, exist_ok=True)
    project_file.write_text(project_text, encoding="utf-8", newline="\n")
    plan_file.write_text(plan_text, encoding="utf-8", newline="\n")

    prompt_1 = "请调用 read 工具读取 notes/project.txt，并告诉我项目代号。"
    prompt_2 = "请调用 read 工具读取 notes/plan.txt，并告诉我发布窗口。"
    prompt_3 = "不需要重新读文件，请结合前面的记录复述项目代号和发布窗口。"

    fixture_requests: tuple[dict[str, Any], ...] = ()
    if session.mode == "fixture":
        scripted_turns = (
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="bw-read-1",
                        name="read",
                        arguments={"path": project_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已读取 notes/project.txt，项目代号=星澜-42。",),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="bw-read-2",
                        name="read",
                        arguments={"path": plan_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已读取 notes/plan.txt，发布窗口=周五。",),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("项目代号是星澜-42，发布窗口在周五。",),
            ),
        )

        def on_request(index: int, payload: dict[str, Any]) -> ScriptedTurn:
            """按请求顺序返回脚本轮次，并按真实载荷估算 token 填充 usage。"""
            base = scripted_turns[index]
            return ScriptedTurn(
                model=base.model,
                text_deltas=base.text_deltas,
                tool_calls=base.tool_calls,
                finish_reason=base.finish_reason,
                usage=(_estimate_request_payload_tokens(payload), 24),
            )

        with ControlledFixtureServer(on_request=on_request) as server:
            session.use_fixture_server(server)
            role_id = session.role()
            _, trace_1 = session.send(role_id, prompt_1)
            _, trace_2 = session.send(role_id, prompt_2)
            reply_3, trace_3 = session.send(role_id, prompt_3)
            fixture_requests = server.requests
        session.use_fixture_server(None)
    else:
        role_id = session.role()
        _, trace_1 = session.send(role_id, prompt_1)
        _, trace_2 = session.send(role_id, prompt_2)
        reply_3, trace_3 = session.send(role_id, prompt_3)

    for idx, trace in enumerate((trace_1, trace_2, trace_3), start=1):
        session.verify(
            f"turn{idx}_span_tree_valid", partial(assert_span_tree_valid, trace)
        )
        session.verify(
            f"turn{idx}_run_ok",
            partial(assert_run_status, trace, "ok", "completed"),
        )
        session.verify(
            f"turn{idx}_no_pruning",
            partial(
                assert_context_budget,
                trace,
                compaction_applied=False,
                max_pruned_tool_results=0,
            ),
        )

    session.check("turn3_recalls_project_code", "星澜-42" in reply_3, reply_3)
    session.check("turn3_recalls_release_window", "周五" in reply_3, reply_3)

    if session.mode == "fixture":
        turn3_request = fixture_requests[-1]
        turn3_tool_texts = [
            _message_blocks_text(msg)
            for msg in turn3_request.get("messages", [])
            if isinstance(msg, dict) and msg.get("role") == "tool"
        ]
        session.check(
            "turn1_tool_result_verbatim_in_turn3",
            len(turn3_tool_texts) == 2
            and project_text.strip() in turn3_tool_texts[0]
            and "[历史工具输出已省略" not in turn3_tool_texts[0],
            f"tool_count={len(turn3_tool_texts)}",
        )

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (prompt_1, prompt_2, prompt_3, "星澜-42", "发布窗口=周五"),
            ),
        )


def tool_pruning_watermark_reclaim(session: EvalSession) -> None:
    """多轮读入大体积中文日志触发高/低水位裁剪，并验证占位格式、完整 UI 历史与重启后滞回带重放。"""
    batch_1_rel = "logs/batch-1.txt"
    batch_2_rel = "logs/batch-2.txt"
    batch_3_rel = "logs/batch-3.txt"

    batch_1_text = _build_chinese_log(
        "【批次一摘要】错误码=E-7092，触发模块=订单清算。",
        line_prefix="批次一流水",
        target_chars=12000,
    )
    batch_2_text = _build_chinese_log(
        "【批次二摘要】节点=华东二区，告警级别=高。",
        line_prefix="批次二流水",
        target_chars=12000,
    )
    batch_3_text = _build_chinese_log(
        "【批次三摘要】服务名=支付网关，状态=已恢复。",
        line_prefix="批次三流水",
        target_chars=12000,
    )

    for rel, content in (
        (batch_1_rel, batch_1_text),
        (batch_2_rel, batch_2_text),
        (batch_3_rel, batch_3_text),
    ):
        file_path = session.workspace_dir / rel
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8", newline="\n")

    prompt_1 = (
        "请先调用 get_local_time，并读取 logs/batch-1.txt 与 logs/batch-2.txt，"
        "总结其中的错误码和节点信息。"
    )
    prompt_2 = "请调用 read 工具读取 logs/batch-3.txt，并总结其中的服务名。"
    prompt_3 = "不需要重新读文件，请结合已有记录给出错误码、节点和服务名的简短汇总。"
    prompt_4 = "重启后继续确认一次：前面汇总的错误码和支付网关状态是什么？"

    fixture_requests: tuple[dict[str, Any], ...] = ()
    if session.mode == "fixture":
        scripted_turns = (
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="wm-time",
                        name="get_local_time",
                        arguments={},
                    ),
                    ScriptedToolCall(
                        tool_call_id="wm-read-1",
                        name="read",
                        arguments={"path": batch_1_rel},
                    ),
                    ScriptedToolCall(
                        tool_call_id="wm-read-2",
                        name="read",
                        arguments={"path": batch_2_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "已查询时间并读取前两批日志：错误码=E-7092，节点=华东二区。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="wm-read-3",
                        name="read",
                        arguments={"path": batch_3_rel},
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已读取第三批日志：服务名=支付网关，状态=已恢复。",),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    "汇总：错误码=E-7092，节点=华东二区，服务名=支付网关（已恢复）。",
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("重启后确认：错误码仍为 E-7092，支付网关已恢复。",),
            ),
        )

        def on_request(index: int, payload: dict[str, Any]) -> ScriptedTurn:
            """返回脚本轮次并以当前请求载荷的估算 token 作为真实 usage 回传。"""
            base = scripted_turns[index]
            return ScriptedTurn(
                model=base.model,
                text_deltas=base.text_deltas,
                tool_calls=base.tool_calls,
                finish_reason=base.finish_reason,
                usage=(_estimate_request_payload_tokens(payload), 24),
            )

        with ControlledFixtureServer(on_request=on_request) as server:
            session.use_fixture_server(server)
            role_id = session.role()
            _, trace_1 = session.send(role_id, prompt_1)
            _, trace_2 = session.send(role_id, prompt_2)
            reply_3, trace_3 = session.send(role_id, prompt_3)

            session.restart()
            entries_after_restart = session.messages(role_id)
            reply_4, trace_4 = session.send(role_id, prompt_4)
            fixture_requests = server.requests
        session.use_fixture_server(None)
    else:
        session.use_model_context_window(32_000)
        role_id = session.role()
        _, trace_1 = session.send(role_id, prompt_1)
        _, trace_2 = session.send(role_id, prompt_2)
        reply_3, trace_3 = session.send(role_id, prompt_3)

        session.restart()
        entries_after_restart = session.messages(role_id)
        reply_4, trace_4 = session.send(role_id, prompt_4)

    for idx, trace in enumerate((trace_1, trace_2, trace_3, trace_4), start=1):
        session.verify(
            f"turn{idx}_span_tree_valid", partial(assert_span_tree_valid, trace)
        )
        session.verify(
            f"turn{idx}_run_ok",
            partial(assert_run_status, trace, "ok", "completed"),
        )

    session.verify(
        "turn1_no_pruning",
        lambda: assert_context_budget(
            trace_1, compaction_applied=False, max_pruned_tool_results=0
        ),
    )
    if session.mode == "fixture":
        turn2_ctx_spans = [s for s in trace_2.spans if s.operation == "context"]
        session.check(
            "turn2_round1_no_pruning",
            bool(turn2_ctx_spans)
            and turn2_ctx_spans[0].context_budget is not None
            and not turn2_ctx_spans[0].context_budget.compaction_applied
            and turn2_ctx_spans[0].context_budget.pruned_tool_result_count == 0,
            f"turn2_ctx={turn2_ctx_spans[0].context_budget if turn2_ctx_spans else None!r}",
        )
        session.verify(
            "turn2_inter_round_reclaimed",
            lambda: assert_context_budget(
                trace_2,
                compaction_applied=True,
                min_pruned_tool_results=2,
                min_pruned_chars=20000,
                max_estimated_input_tokens=24000,
            ),
        )
        session.check(
            "turn2_final_tokens_reclaimed_below_low_watermark",
            trace_2.context_budget is not None
            and trace_2.context_budget.estimated_input_tokens <= 19200,
            f"trace_2_budget={trace_2.context_budget!r}",
        )
    session.verify(
        "turn3_watermark_reclaimed",
        lambda: assert_context_budget(
            trace_3,
            compaction_applied=True,
            min_pruned_tool_results=2,
            min_pruned_chars=20000,
            max_estimated_input_tokens=22000,
        ),
    )

    session.check(
        "turn3_preserves_key_facts",
        "E-7092" in reply_3 and "支付网关" in reply_3,
        reply_3,
    )
    session.check(
        "turn4_preserves_key_facts",
        "E-7092" in reply_4 and "支付网关" in reply_4,
        reply_4,
    )

    # Full UI history view after restart preserves all 3 complete ~12,000-char read results
    ui_read_texts = [
        _message_blocks_text(entry["message"])
        for entry in entries_after_restart
        if isinstance(entry, dict)
        and isinstance(entry.get("message"), dict)
        and entry["message"].get("role") == "tool"
        and entry["message"].get("name") == "read"
    ]
    session.check(
        "restart_ui_history_complete",
        len(ui_read_texts) >= 3
        and all(len(text) >= 11500 for text in ui_read_texts[:3])
        and "错误码=E-7092" in ui_read_texts[0]
        and "节点=华东二区" in ui_read_texts[1]
        and "服务名=支付网关" in ui_read_texts[2],
        f"ui_read_lengths={[len(text) for text in ui_read_texts]}",
    )

    # Turn 4 after restart replays persisted pruning monotonically with hysteresis (zero new pruning)
    turn3_pruned_count = (
        trace_3.context_budget.pruned_tool_result_count
        if trace_3.context_budget is not None
        else 0
    )
    session.verify(
        "turn4_restart_replay_and_hysteresis",
        lambda: assert_context_budget(
            trace_4,
            compaction_applied=True,
            min_pruned_tool_results=max(2, turn3_pruned_count),
            max_pruned_tool_results=max(2, turn3_pruned_count),
            min_pruned_chars=20000,
            max_estimated_input_tokens=22000,
        ),
    )

    if session.mode == "fixture" and len(fixture_requests) >= 6:
        turn3_req = fixture_requests[4]
        turn4_req = fixture_requests[5]

        def inspect_pruned_request(request_payload: dict[str, Any], label: str) -> None:
            """核验受控模型收到的请求中占位格式、短工具保护、调用块完整与未裁批次保留。"""
            messages = request_payload.get("messages", [])
            tool_messages = [
                msg
                for msg in messages
                if isinstance(msg, dict) and msg.get("role") == "tool"
            ]
            assistant_messages = [
                msg
                for msg in messages
                if isinstance(msg, dict) and msg.get("role") == "assistant"
            ]
            tool_call_names = [
                str(block.get("name", ""))
                for msg in assistant_messages
                for block in msg.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_call"
            ]
            assistant_text = "\n".join(
                _message_blocks_text(msg) for msg in assistant_messages
            )

            by_call_id = {
                str(msg.get("tool_call_id", "")): _message_blocks_text(msg)
                for msg in tool_messages
            }
            time_text = by_call_id.get("wm-time", "")
            b1_text = by_call_id.get("wm-read-1", "")
            b2_text = by_call_id.get("wm-read-2", "")
            b3_text = by_call_id.get("wm-read-3", "")

            session.check(
                f"{label}_placeholders_structured",
                "[历史工具输出已省略" in b1_text
                and "tool=read" in b1_text
                and "status=ok" in b1_text
                and f"path={batch_1_rel}" in b1_text
                and "批次一流水" not in b1_text
                and "[历史工具输出已省略" in b2_text
                and f"path={batch_2_rel}" in b2_text
                and "批次二流水" not in b2_text,
                f"b1={b1_text[:120]!r}, b2={b2_text[:120]!r}",
            )
            session.check(
                f"{label}_short_tool_and_recent_batch_preserved",
                bool(time_text)
                and "[历史工具输出已省略" not in time_text
                and "[历史工具输出已省略" not in b3_text
                and "服务名=支付网关" in b3_text
                and len(b3_text) >= 11500,
                f"time_len={len(time_text)}, b3_len={len(b3_text)}",
            )
            session.check(
                f"{label}_tool_calls_and_assistant_summaries_intact",
                tool_call_names == ["get_local_time", "read", "read", "read"]
                and "错误码=E-7092" in assistant_text
                and "节点=华东二区" in assistant_text
                and "服务名=支付网关" in assistant_text,
                f"tool_calls={tool_call_names!r}",
            )

        inspect_pruned_request(turn3_req, "turn3")
        inspect_pruned_request(turn4_req, "turn4")

    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path,
                session.traces,
                (
                    prompt_1,
                    prompt_2,
                    prompt_3,
                    prompt_4,
                    "错误码=E-7092",
                    "节点=华东二区",
                    "服务名=支付网关",
                ),
            ),
        )


def _load_timeline(session: EvalSession, role_id: str) -> list[ConversationEntry]:
    """短连接读取业务库中指定角色的完整会话时间线并立即关闭连接。"""
    db_path = session.directory / "virtualmate-v5.sqlite3"
    with closing(connect(db_path)) as conn:
        return Conversations(conn).timeline_for_role(role_id)


def _build_filler_text(prefix: str, *, target_chars: int) -> str:
    """构造指定中文字符规模的长对话填充文本，用于稳定推进上下文累计水位。"""
    lines = [prefix]
    body = "记录阶段进展、核对接口参数与确认后续交互约定，维持连续上下文信息。"
    index = 1
    total = len(prefix) + 1
    while total < target_chars:
        line = f"要点{index:02d}：{body}"
        lines.append(line)
        total += len(line) + 1
        index += 1
    return "\n".join(lines)


def _estimate_turn_output_tokens(turn: ScriptedTurn) -> int:
    """根据受控脚本响应的文本与工具调用估算逼近真实模型的 output_tokens。"""
    units = sum(_text_token_units(delta) for delta in turn.text_deltas)
    for call in turn.tool_calls:
        units += _text_token_units(call.name) + _text_token_units(
            json.dumps(call.arguments, ensure_ascii=False)
        )
    return max(24, (units + 3) // 4)


def _script_turn_with_usage(
    base: ScriptedTurn,
    payload: dict[str, Any],
    *,
    output_tokens: int | None = None,
) -> ScriptedTurn:
    """按受控请求实际载荷估算输入 token，生成附带真实 usage 的 ScriptedTurn。"""
    resolved_output = (
        output_tokens
        if output_tokens is not None
        else _estimate_turn_output_tokens(base)
    )
    return ScriptedTurn(
        model=base.model,
        text_deltas=base.text_deltas,
        tool_calls=base.tool_calls,
        finish_reason=base.finish_reason,
        usage=(_estimate_request_payload_tokens(payload), resolved_output),
        error=base.error,
        error_kind=base.error_kind,
        hold_cancel=base.hold_cancel,
        cancelled_tail=base.cancelled_tail,
        malformed_lines=base.malformed_lines,
    )


def _request_messages_text(payload: dict[str, Any]) -> str:
    """提取模型请求消息列表中全部文本块与工具调用参数拼接文本。"""
    parts: list[str] = []
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        parts.append(_message_blocks_text(msg))
    return "\n".join(parts)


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
    prompt_3 = _build_filler_text(
        "第3轮同步：请继续确认网关切换前置检查。", target_chars=filler_chars
    )
    prompt_4 = _build_filler_text(
        "第4轮同步：请核对灰度观测与回滚预案。", target_chars=filler_chars
    )
    prompt_5 = _build_filler_text(
        "第5轮同步：请整理上线前最后的核验项。", target_chars=filler_chars
    )
    prompt_6 = _build_filler_text(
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
                    _build_filler_text(
                        "第3轮确认：前置检查已完成。", target_chars=filler_chars
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    _build_filler_text(
                        "第4轮确认：灰度观测指标已对齐。", target_chars=filler_chars
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    _build_filler_text(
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
                return _script_turn_with_usage(
                    ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                    payload,
                    output_tokens=12,
                )
            if instructions in (
                COMPACTION_INITIAL_SYSTEM_PROMPT,
                COMPACTION_UPDATE_SYSTEM_PROMPT,
            ):
                compaction_requests.append(payload)
                return _script_turn_with_usage(summary_turn, payload, output_tokens=60)
            if payload.get("compaction_summary"):
                chat_requests_after_compaction.append(payload)
            base = main_turns.pop(0)
            return _script_turn_with_usage(base, payload)

        with ControlledFixtureServer(on_request=on_request) as server:
            session.use_fixture_server(server)
            role_id = session.role()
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
        role_id = session.role()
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

    timeline = _load_timeline(session, role_id)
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
        _message_blocks_text(entry["message"])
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
                and "错误日志流水" not in _request_messages_text(req)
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
        _build_filler_text("第3轮讨论：记录主从同步切换顺序。", target_chars=filler_s1),
        _build_filler_text(
            "第4轮讨论：确认回滚窗口预留五分钟。", target_chars=filler_s1
        ),
        _build_filler_text("第5轮讨论：核对值班负责人安排。", target_chars=filler_s1),
        _build_filler_text(
            "第6轮讨论：请先对齐阶段一基线结论。",
            target_chars=500 if is_fixture else 2_400,
        ),
        f"请读取 {stage2_a_rel}，记录灰度开关状态。",
        _build_filler_text(
            "第8轮讨论：补充记录灰度观测周期。", target_chars=filler_s2_mid
        ),
        f"请读取 {stage2_tail_rel}，核对阶段二尾段指标代号。",
        _build_filler_text(
            "第10轮讨论：继续补全发布窗口检查表。", target_chars=filler_s2_late
        ),
        _build_filler_text(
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
                    _build_filler_text(
                        "第3轮回复：切换顺序已记录。", target_chars=filler_s1
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    _build_filler_text(
                        "第4轮回复：回滚窗口已对齐。", target_chars=filler_s1
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=(
                    _build_filler_text(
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
                    _build_filler_text(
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
                    _build_filler_text(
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
                return _script_turn_with_usage(
                    ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                    payload,
                    output_tokens=12,
                )
            if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                compaction_requests.append(payload)
                return _script_turn_with_usage(summary_1, payload, output_tokens=60)
            if instructions == COMPACTION_UPDATE_SYSTEM_PROMPT:
                compaction_requests.append(payload)
                return _script_turn_with_usage(summary_2, payload, output_tokens=70)
            if after_restart:
                restart_requests.append(payload)
            base = main_turns.pop(0)
            return _script_turn_with_usage(base, payload)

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

    timeline = _load_timeline(session, role_id)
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
            and "<previous_summary>" in _request_messages_text(compaction_requests[1])
            and "<new_messages>" in _request_messages_text(compaction_requests[1])
            and "星海-DB" in _request_messages_text(compaction_requests[1])
            and "方案甲" in _request_messages_text(compaction_requests[1]),
            f"compaction_requests={len(compaction_requests)}",
        )
        req_text = (
            _request_messages_text(restart_requests[-1]) if restart_requests else ""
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


def compaction_overflow_recovery(session: EvalSession) -> None:
    """验证 Provider 上下文超限后同运行应急压缩重发（Part A）与单轮多步工具放宽裁剪恢复（Part B）。"""
    # Part A: Provider returns context_overflow on Round 1 -> overflow compaction -> Round 2 succeeds
    part_a_requests: list[dict[str, Any]] = []
    part_a_turns = [
        ScriptedTurn(
            model="fixture",
            text_deltas=(_build_filler_text("已记下代号北辰-09。", target_chars=350),),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(_build_filler_text("已记下端口 8443。", target_chars=350),),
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
            return _script_turn_with_usage(part_a_summary, payload, output_tokens=50)
        return _script_turn_with_usage(part_a_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_a) as server_a:
        session.use_fixture_server(server_a)
        role_a = session.role("小岚")
        session.send(
            role_a, _build_filler_text("请记下代号=北辰-09。", target_chars=350)
        )
        session.send(role_a, _build_filler_text("再记下端口=8443。", target_chars=350))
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
    timeline_a = _load_timeline(session, role_a)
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
                    name="read",
                    arguments={"path": part_b_1_rel},
                ),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="ov-b-2",
                    name="read",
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
        return _script_turn_with_usage(part_b_turns.pop(0), payload)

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

    timeline_b = _load_timeline(session, role_b)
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
        _message_blocks_text(msg)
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

    turn_chars = 580
    filler_prompts = tuple(
        _build_filler_text(
            f"第{idx}轮对话：讨论系统稳定性与配置。", target_chars=turn_chars
        )
        for idx in range(1, 5)
    )
    prompt_5 = _build_filler_text(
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
                    _build_filler_text(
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
            return _script_turn_with_usage(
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
        return _script_turn_with_usage(a1_turns.pop(0), payload)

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
            isinstance(e, CompactionEntry) for e in _load_timeline(session, role_a1)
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
            return _script_turn_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return _script_turn_with_usage(a2_bloated, payload, output_tokens=900)
        return _script_turn_with_usage(a2_turns.pop(0), payload)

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
            isinstance(e, CompactionEntry) for e in _load_timeline(session, role_a2)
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
    cancel_phase = True

    def on_request_b(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """冲刷请求返回空操作，取消阶段挂起摘要流，重试阶段返回合法摘要并正常回复。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return _script_turn_with_usage(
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
            return _script_turn_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 重试压缩成功哨兵。",),
                ),
                payload,
                output_tokens=40,
            )
        return _script_turn_with_usage(b_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_b) as server_b:
        session.use_fixture_server(server_b)
        role_b = session.role("沈清")
        _run_four_warmup_turns(role_b)
        _, trace_cancel = session.send_and_stop(
            role_b,
            prompt_5,
            stop_on_event="compaction_start",
            raise_on_error=False,
        )
        outcome_cancel = session.last_outcome
        comp_entries_after_cancel = [
            e for e in _load_timeline(session, role_b) if isinstance(e, CompactionEntry)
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
        e for e in _load_timeline(session, role_b) if isinstance(e, CompactionEntry)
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
    flush_cancel_phase = True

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
            return _script_turn_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return _script_turn_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 冲刷取消重试完成哨兵。",),
                ),
                payload,
                output_tokens=40,
            )
        return _script_turn_with_usage(c_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_c) as server_c:
        session.use_fixture_server(server_c)
        role_c = session.role("陆离")
        _run_four_warmup_turns(role_c)
        _, trace_flush_cancel = session.send_and_stop(
            role_c,
            prompt_5,
            stop_on_event="compaction_start",
            raise_on_error=False,
        )
        outcome_flush_cancel = session.last_outcome
        flush_memories_after_cancel = session.call("memories.list", role_id=role_c)
        comp_entries_after_flush_cancel = [
            e for e in _load_timeline(session, role_c) if isinstance(e, CompactionEntry)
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


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="tool-pruning-below-watermark",
        suite=SUITE_NAME,
        description="多轮读取中等体积文件且低于高水位线时保持零裁剪，历史工具输出原文完整送达模型。",
        run=tool_pruning_below_watermark,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认低水位场景下模型能准确复述首轮读取的项目代号与第二轮发布窗口。",
        ),
    ),
    EvalCase(
        id="tool-pruning-watermark-reclaim",
        suite=SUITE_NAME,
        description="多轮读入大体积中文日志触发高/低水位裁剪，验证占位格式、重启后单调重放与完整 UI 历史保留。",
        run=tool_pruning_watermark_reclaim,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认高水位裁剪后模型仍能保留各批次关键事实（错误码、节点、服务名），且重启后回答一致。",
        ),
    ),
    EvalCase(
        id="compaction-after-pruning-escalation",
        suite=SUITE_NAME,
        description="先触发 Layer 1 工具裁剪再多轮升级触发 Layer 2 摘要压缩，验证文件轨迹、user 层级注入、反破功与重启无损重放。",
        run=compaction_after_pruning_escalation,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认升级压缩后模型仍保持角色自然口吻且无需重复读文件即可准确回答早期事实。",
        ),
    ),
    EvalCase(
        id="compaction-chained-rolling-and-restart",
        suite=SUITE_NAME,
        description="触发多次串联滚动压缩并穿插工具裁剪，验证锚定增量合并、已否决方案召回、重启组合重放与零泄露。",
        run=compaction_chained_rolling_and_restart,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认多次滚动压缩与重启后仍记得第 1 阶段核心基线且不再推荐已否决方案。",
        ),
    ),
    EvalCase(
        id="compaction-overflow-recovery",
        suite=SUITE_NAME,
        description="验证 Provider 上下文超限应急压缩重试与单轮长工具链早期批次放宽裁剪恢复。",
        run=compaction_overflow_recovery,
        modes=("fixture",),
        needs_workspace=True,
    ),
    EvalCase(
        id="compaction-failure-fallback-and-cancel",
        suite=SUITE_NAME,
        description="验证摘要报错降级、净收益门控拒收降级以及压缩流中段取消不落盘与重试恢复。",
        run=compaction_failure_fallback_and_cancel,
        modes=("fixture",),
        needs_workspace=True,
    ),
)
