"""定义长对话上下文管理评估套件（context/v1），验证未超水位保护、高/低水位裁剪与重启恢复。"""

from __future__ import annotations

import json
from functools import partial
from typing import Any

from ..assertions import (
    assert_context_budget,
    assert_metadata_only,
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
SUITE_VERSION = "context/v1"


def _text_token_units(text: str) -> int:
    """按 ASCII 计 1 单位、非 ASCII 计 4 单位估算文本 token 单位数。"""
    if text.isascii():
        return len(text)
    ascii_count = len(text.encode("ascii", "ignore"))
    return len(text) + 3 * (len(text) - ascii_count)


def _estimate_request_payload_tokens(request_payload: dict[str, Any]) -> int:
    """根据受控服务端收到的请求载荷估算输入 token，用于生成贴近真实的 fixture usage。"""
    units = _text_token_units(str(request_payload.get("instructions", "")))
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
        session.verify(
            "turn2_no_pruning",
            lambda: assert_context_budget(
                trace_2, compaction_applied=False, max_pruned_tool_results=0
            ),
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
)
