"""提供纯函数的上下文 token 估算与历史工具结果水位线裁剪能力。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from virtualmate.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)


def text_token_units(text: str) -> int:
    """按 ASCII 计 1 单位、非 ASCII 计 4 单位估算文本的 token 单位数。"""
    if text.isascii():
        return len(text)
    ascii_count = len(text.encode("ascii", "ignore"))
    return len(text) + 3 * (len(text) - ascii_count)


def tokens_from_units(units: int) -> int:
    """将 token 单位数按每 4 单位 1 token 向上取整换算为 token 数，非正数返回 0。"""
    if units <= 0:
        return 0
    return (units + 3) // 4


def estimate_text_tokens(text: str) -> int:
    """使用确定性字符分类启发式估算单段文本的 token 数。"""
    return tokens_from_units(text_token_units(text))


def estimate_message_chars(message: Message) -> int:
    """确定性估算单条消息送入模型时的字符数，不依赖特定分词器。"""
    total = 0
    for block in message.content:
        if isinstance(block, TextContent):
            total += len(block.text)
        elif isinstance(block, ToolCallContent):
            total += len(block.name) + len(
                json.dumps(block.arguments, ensure_ascii=False)
            )
    return total


def estimate_message_token_units(message: Message) -> int:
    """按与字符数一致的内容片段汇总单条消息的 token 单位数。"""
    total = 0
    for block in message.content:
        if isinstance(block, TextContent):
            total += text_token_units(block.text)
        elif isinstance(block, ToolCallContent):
            total += text_token_units(block.name) + text_token_units(
                json.dumps(block.arguments, ensure_ascii=False)
            )
    return total


DEFAULT_MODEL_CONTEXT_WINDOW = 64_000

_MODEL_CONTEXT_WINDOW_PREFIXES: tuple[tuple[str, int], ...] = (
    ("gpt-4.1", 1_000_000),
    ("gpt-5", 1_000_000),
    ("gemini-", 1_000_000),
    ("claude-", 200_000),
    ("deepseek-", 128_000),
    ("gpt-4o", 128_000),
    ("gpt-4-turbo", 128_000),
    ("o1", 128_000),
    ("o3", 128_000),
    ("o4-", 128_000),
    ("qwen", 128_000),
    ("gpt-4", 32_000),
)


def resolve_model_context_window(model_name: str | None) -> int:
    """按规范化后的模型名前缀解析保守上下文窗口，未知或空名称回退默认值。"""
    if model_name is None:
        return DEFAULT_MODEL_CONTEXT_WINDOW
    normalized = model_name.strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1].strip()
    if not normalized or normalized == "fixture":
        return DEFAULT_MODEL_CONTEXT_WINDOW
    for prefix, window_tokens in _MODEL_CONTEXT_WINDOW_PREFIXES:
        if normalized.startswith(prefix):
            return window_tokens
    return DEFAULT_MODEL_CONTEXT_WINDOW


@dataclass(frozen=True)
class ToolResultPruningPolicy:
    """控制历史工具结果按总上下文高/低水位线触发裁剪的策略参数。"""

    high_watermark_tokens: int = 32_000
    low_watermark_tokens: int = 19_200
    min_result_chars: int = 500

    def __post_init__(self) -> None:
        """校验高低水位与最小字符阈值的合法边界。"""
        if self.high_watermark_tokens <= 0:
            raise ValueError("high_watermark_tokens 必须大于 0。")
        if not (0 <= self.low_watermark_tokens <= self.high_watermark_tokens):
            raise ValueError(
                "low_watermark_tokens 必须位于 [0, high_watermark_tokens] 区间内。"
            )
        if self.min_result_chars < 0:
            raise ValueError("min_result_chars 不能为负数。")

    @classmethod
    def for_context_window(
        cls,
        context_window_tokens: int,
        *,
        high_ratio: float = 0.50,
        low_ratio: float = 0.30,
        max_high_watermark_tokens: int = 128_000,
        min_result_chars: int = 500,
    ) -> ToolResultPruningPolicy:
        """按给定上下文窗口与高低水位比例派生裁剪策略，并对超大窗口封顶后等比缩放。"""
        if context_window_tokens <= 0:
            raise ValueError("context_window_tokens 必须大于 0。")
        if not (0.0 < low_ratio <= high_ratio <= 1.0):
            raise ValueError("必须满足 0 < low_ratio <= high_ratio <= 1.0。")
        if max_high_watermark_tokens <= 0:
            raise ValueError("max_high_watermark_tokens 必须大于 0。")
        if min_result_chars < 0:
            raise ValueError("min_result_chars 不能为负数。")

        high = min(
            max(1, int(context_window_tokens * high_ratio)),
            max_high_watermark_tokens,
        )
        low = min(high, max(0, int(high * (low_ratio / high_ratio))))
        return cls(
            high_watermark_tokens=high,
            low_watermark_tokens=low,
            min_result_chars=min_result_chars,
        )

    @classmethod
    def for_model(
        cls,
        model_name: str | None,
        *,
        context_window_tokens: int | None = None,
        high_ratio: float = 0.50,
        low_ratio: float = 0.30,
        max_high_watermark_tokens: int = 128_000,
        min_result_chars: int = 500,
    ) -> ToolResultPruningPolicy:
        """基于显式上下文窗口覆盖值或模型名解析出的窗口派生裁剪策略。"""
        resolved_window = (
            context_window_tokens
            if context_window_tokens is not None
            else resolve_model_context_window(model_name)
        )
        return cls.for_context_window(
            resolved_window,
            high_ratio=high_ratio,
            low_ratio=low_ratio,
            max_high_watermark_tokens=max_high_watermark_tokens,
            min_result_chars=min_result_chars,
        )


type TriggerTokenSource = Literal["usage_anchor", "estimate"]


@dataclass(frozen=True)
class ToolResultPruningResult:
    """单次运行时上下文回放与增量裁剪的输出副本及统计汇总。"""

    messages: tuple[Message, ...]
    already_pruned_count: int = 0
    newly_pruned_ids: tuple[str, ...] = ()
    pruned_tool_result_count: int = 0
    pruned_chars: int = 0
    before_estimated_tokens: int = 0
    after_replayed_estimated_tokens: int = 0
    after_estimated_tokens: int = 0
    effective_trigger_tokens: int = 0
    trigger_source: TriggerTokenSource = "estimate"
    high_watermark_tokens: int = 0
    low_watermark_tokens: int = 0
    newly_pruned_chars: int = 0


def _format_allowed_metadata(metadata: Mapping[str, object]) -> tuple[str, ...]:
    """按固定顺序从工具结果元数据中提取受控标量白名单键值片段。"""
    parts: list[str] = []

    path = metadata.get("path")
    if isinstance(path, str) and path:
        parts.append(f"path={path}")

    next_offset = metadata.get("next_offset")
    if type(next_offset) is int:
        parts.append(f"next_offset={next_offset}")

    exit_code = metadata.get("exit_code")
    if type(exit_code) is int:
        parts.append(f"exit_code={exit_code}")

    termination = metadata.get("termination")
    if isinstance(termination, str) and termination:
        parts.append(f"termination={termination}")

    if metadata.get("truncated") is True:
        parts.append("truncated=true")

    if metadata.get("cleanup_timed_out") is True:
        parts.append("cleanup_timed_out=true")

    error_type = metadata.get("error_type")
    if isinstance(error_type, str) and error_type:
        parts.append(f"error_type={error_type}")

    characters = metadata.get("characters")
    if type(characters) is int:
        parts.append(f"characters={characters}")

    replacements = metadata.get("replacements")
    if type(replacements) is int:
        parts.append(f"replacements={replacements}")

    return tuple(parts)


def format_pruned_tool_result(message: ToolResultMessage) -> str:
    """基于工具结果属性与受控白名单元数据构造确定性占位文本，不截取原文残片。"""
    original_chars = len(message_text(message))
    metadata_parts = _format_allowed_metadata(message.metadata)
    parts: list[str] = [
        "历史工具输出已省略",
        f"tool={message.name}",
        f"status={'error' if message.is_error else 'ok'}",
        *metadata_parts,
        f"original_chars={original_chars}",
        "如需核对细节可重新调用工具",
    ]
    return f"[{' | '.join(parts)}]"


def _estimate_messages_tokens(
    messages: Sequence[Message],
    *,
    base_token_units: int,
) -> int:
    """汇总基础提示词与给定消息序列的校准估算 token 数。"""
    units = base_token_units + sum(
        estimate_message_token_units(message) for message in messages
    )
    return tokens_from_units(units)


def _resolve_trigger_tokens_with_source(
    replayed: Sequence[Message],
    *,
    base_token_units: int,
    allow_usage_anchor: bool = True,
) -> tuple[int, TriggerTokenSource]:
    """结合最近有效助手用量锚点与合理性校验区间，返回有效触发 token 数与来源。"""
    estimated_tokens = _estimate_messages_tokens(
        replayed, base_token_units=base_token_units
    )

    if not allow_usage_anchor:
        return estimated_tokens, "estimate"

    for index in range(len(replayed) - 1, -1, -1):
        candidate = replayed[index]
        if (
            isinstance(candidate, AssistantMessage)
            and candidate.usage is not None
            and candidate.usage.input_tokens > 0
        ):
            tail_units = sum(
                estimate_message_token_units(message)
                for message in replayed[index + 1 :]
            )
            tail_tokens = tokens_from_units(tail_units)
            anchored = (
                candidate.usage.input_tokens
                + candidate.usage.output_tokens
                + tail_tokens
            )
            if int(estimated_tokens * 0.35) <= anchored <= max(estimated_tokens * 3, 1):
                return anchored, "usage_anchor"
            return estimated_tokens, "estimate"

    return estimated_tokens, "estimate"


def _resolve_trigger_tokens(
    replayed: Sequence[Message],
    *,
    base_token_units: int,
    allow_usage_anchor: bool = True,
) -> int:
    """结合最近有效助手用量锚点与合理性校验区间，计算本轮有效触发 token 数。"""
    tokens, _ = _resolve_trigger_tokens_with_source(
        replayed,
        base_token_units=base_token_units,
        allow_usage_anchor=allow_usage_anchor,
    )
    return tokens


def prune_historical_tool_results(
    messages: Sequence[Message],
    *,
    base_token_units: int,
    already_pruned_ids: frozenset[str] = frozenset(),
    policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
    allow_usage_anchor: bool = True,
) -> ToolResultPruningResult:
    """单调回放已裁剪工具结果，并在达到高水位时按从旧到新裁剪至低水位。"""
    before_estimated_tokens = _estimate_messages_tokens(
        messages, base_token_units=base_token_units
    )
    replayed: list[Message] = list(messages)
    already_pruned_count = 0
    pruned_tool_result_count = 0
    pruned_chars = 0

    for index, msg in enumerate(replayed):
        if isinstance(msg, ToolResultMessage) and msg.message_id in already_pruned_ids:
            original_chars = estimate_message_chars(msg)
            placeholder = format_pruned_tool_result(msg)
            if len(placeholder) < original_chars:
                replayed[index] = msg.model_copy(
                    update={"content": (TextContent(text=placeholder),)}
                )
                already_pruned_count += 1
                pruned_tool_result_count += 1
                pruned_chars += original_chars - len(placeholder)

    after_replayed_estimated_tokens = _estimate_messages_tokens(
        replayed, base_token_units=base_token_units
    )
    trigger_tokens, trigger_source = _resolve_trigger_tokens_with_source(
        replayed,
        base_token_units=base_token_units,
        allow_usage_anchor=allow_usage_anchor,
    )
    last_user_index: int | None = None
    if trigger_tokens >= policy.high_watermark_tokens:
        for index in range(len(replayed) - 1, -1, -1):
            if isinstance(replayed[index], UserMessage):
                last_user_index = index
                break

    newly_pruned_ids: list[str] = []
    newly_pruned_chars = 0
    if last_user_index is not None:
        current_tokens = trigger_tokens
        for index in range(last_user_index):
            if current_tokens <= policy.low_watermark_tokens:
                break
            msg = replayed[index]
            if not isinstance(msg, ToolResultMessage):
                continue
            if msg.message_id in already_pruned_ids:
                continue
            original_chars = estimate_message_chars(msg)
            if original_chars <= policy.min_result_chars:
                continue
            placeholder = format_pruned_tool_result(msg)
            if len(placeholder) >= original_chars:
                continue

            old_units = estimate_message_token_units(msg)
            new_msg = msg.model_copy(
                update={"content": (TextContent(text=placeholder),)}
            )
            new_units = estimate_message_token_units(new_msg)
            replayed[index] = new_msg

            saved_tokens = max(
                0, tokens_from_units(old_units) - tokens_from_units(new_units)
            )
            current_tokens = max(0, current_tokens - saved_tokens)
            newly_pruned_ids.append(msg.message_id)
            pruned_tool_result_count += 1
            char_delta = original_chars - len(placeholder)
            pruned_chars += char_delta
            newly_pruned_chars += char_delta

    after_estimated_tokens = (
        _estimate_messages_tokens(replayed, base_token_units=base_token_units)
        if newly_pruned_ids
        else after_replayed_estimated_tokens
    )
    return ToolResultPruningResult(
        messages=tuple(replayed),
        already_pruned_count=already_pruned_count,
        newly_pruned_ids=tuple(newly_pruned_ids),
        pruned_tool_result_count=pruned_tool_result_count,
        pruned_chars=pruned_chars,
        before_estimated_tokens=before_estimated_tokens,
        after_replayed_estimated_tokens=after_replayed_estimated_tokens,
        after_estimated_tokens=after_estimated_tokens,
        effective_trigger_tokens=trigger_tokens,
        trigger_source=trigger_source,
        high_watermark_tokens=policy.high_watermark_tokens,
        low_watermark_tokens=policy.low_watermark_tokens,
        newly_pruned_chars=newly_pruned_chars,
    )
