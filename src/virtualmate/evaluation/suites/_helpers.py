"""提供评估套件共用的请求 token 估算、时间线读取、脚本响应构造与轨迹公共校验辅助函数。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import closing
from typing import Any

from virtualmate.agent import RunTrace
from virtualmate.conversations import ConversationEntry, Conversations
from virtualmate.storage import connect

from ..assertions import assert_metadata_only, assert_span_tree_valid
from ..session import EvalSession, ScriptedTurn


def text_token_units(text: str) -> int:
    """按 ASCII 计 1 单位、非 ASCII 计 4 单位估算文本 token 单位数。"""
    if text.isascii():
        return len(text)
    ascii_count = len(text.encode("ascii", "ignore"))
    return len(text) + 3 * (len(text) - ascii_count)


def estimate_request_payload_tokens(request_payload: dict[str, Any]) -> int:
    """根据受控服务端收到的请求载荷估算输入 token，用于生成贴近真实的 fixture usage。"""
    units = text_token_units(str(request_payload.get("instructions", "")))
    for extra in (
        request_payload.get("compaction_summary"),
        request_payload.get("recalled_memories"),
    ):
        if isinstance(extra, str) and extra:
            units += text_token_units(extra)
    tools = request_payload.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict):
                units += text_token_units(str(tool.get("name", "")))
                units += text_token_units(str(tool.get("description", "")))
                units += text_token_units(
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
                    units += text_token_units(str(block.get("text", "")))
                elif block.get("type") == "tool_call":
                    units += text_token_units(str(block.get("name", "")))
                    units += text_token_units(
                        json.dumps(block.get("arguments", {}), ensure_ascii=False)
                    )
    return max(1, (units + 3) // 4)


def message_blocks_text(message: dict[str, Any]) -> str:
    """拼接序列化消息字典中的所有文本内容块。"""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def request_messages_text(payload: dict[str, Any]) -> str:
    """提取模型请求消息列表中全部文本块拼接字符串。"""
    parts: list[str] = []
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        parts.append(message_blocks_text(msg))
    return "\n".join(parts)


def build_filler_text(
    prefix: str,
    *,
    target_chars: int,
    body: str = "记录阶段进展、核对接口参数与确认后续交互约定，维持连续上下文信息。",
) -> str:
    """构造指定中文字符规模的长对话填充文本，用于稳定推进上下文累计水位。"""
    lines = [prefix]
    index = 1
    total = len(prefix) + 1
    while total < target_chars:
        line = f"要点{index:02d}：{body}"
        lines.append(line)
        total += len(line) + 1
        index += 1
    return "\n".join(lines)


def estimate_turn_output_tokens(turn: ScriptedTurn) -> int:
    """根据受控脚本响应的文本与工具调用估算逼近真实模型的 output_tokens。"""
    units = sum(text_token_units(delta) for delta in turn.text_deltas)
    for call in turn.tool_calls:
        units += text_token_units(call.name) + text_token_units(
            json.dumps(call.arguments, ensure_ascii=False)
        )
    return max(24, (units + 3) // 4)


def script_turn_with_usage(
    base: ScriptedTurn,
    payload: dict[str, Any],
    *,
    output_tokens: int | None = None,
) -> ScriptedTurn:
    """按受控请求实际载荷估算输入 token，生成附带真实 usage 的 ScriptedTurn。"""
    resolved_output = (
        output_tokens
        if output_tokens is not None
        else estimate_turn_output_tokens(base)
    )
    return ScriptedTurn(
        model=base.model,
        text_deltas=base.text_deltas,
        tool_calls=base.tool_calls,
        finish_reason=base.finish_reason,
        usage=(estimate_request_payload_tokens(payload), resolved_output),
        error=base.error,
        error_kind=base.error_kind,
        hold_cancel=base.hold_cancel,
        cancelled_tail=base.cancelled_tail,
        malformed_lines=base.malformed_lines,
    )


def load_timeline(session: EvalSession, role_id: str) -> list[ConversationEntry]:
    """短连接读取业务库中指定角色的完整会话时间线并立即关闭连接。"""
    db_path = session.directory / "virtualmate-v6.sqlite3"
    with closing(connect(db_path)) as conn:
        return Conversations(conn).timeline_for_role(role_id)


def assert_all_span_trees(traces: Sequence[RunTrace]) -> None:
    """逐条校验试验运行产出的所有 RunTrace 跨度树拓扑完整性。"""
    for trace in traces:
        assert_span_tree_valid(trace)


def check_traces_common(session: EvalSession, sensitive_texts: tuple[str, ...]) -> None:
    """校验当前试验全部 RunTrace 的 Span 树完整性及可选零正文隐私保证。"""
    session.verify(
        "all_traces_valid",
        lambda: assert_all_span_trees(session.traces),
    )
    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path, session.traces, sensitive_texts
            ),
        )
