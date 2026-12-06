"""提供 Layer 1 历史工具结果水位线裁剪策略、用量锚定与确定性占位格式化纯函数。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    SystemEventMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)

from .tokens import (
    _estimate_messages_tokens,
    estimate_message_chars,
    estimate_message_token_units,
    resolve_model_context_window,
    tokens_from_units,
)

type TriggerTokenSource = Literal["usage_anchor", "estimate"]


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


@dataclass(frozen=True)
class ToolResultPruningResult:
    """单次运行时上下文回放与增量裁剪的输出副本及统计汇总。"""

    messages: tuple[ContextMessage, ...]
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


def _resolve_trigger_tokens_with_source(
    replayed: Sequence[ContextMessage],
    *,
    base_token_units: int,
    allow_usage_anchor: bool = True,
    usage_anchor_min_index: int = 0,
) -> tuple[int, TriggerTokenSource]:
    """结合最近有效助手用量锚点与合理性校验区间，返回有效触发 token 数与来源。"""
    if usage_anchor_min_index < 0:
        raise ValueError("usage_anchor_min_index 不能为负数。")
    estimated_tokens = _estimate_messages_tokens(
        replayed, base_token_units=base_token_units
    )

    if not allow_usage_anchor:
        return estimated_tokens, "estimate"

    min_index = min(usage_anchor_min_index, len(replayed))
    for index in range(len(replayed) - 1, min_index - 1, -1):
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
    replayed: Sequence[ContextMessage],
    *,
    base_token_units: int,
    allow_usage_anchor: bool = True,
    usage_anchor_min_index: int = 0,
) -> int:
    """结合最近有效助手用量锚点与合理性校验区间，计算本轮有效触发 token 数。"""
    tokens, _ = _resolve_trigger_tokens_with_source(
        replayed,
        base_token_units=base_token_units,
        allow_usage_anchor=allow_usage_anchor,
        usage_anchor_min_index=usage_anchor_min_index,
    )
    return tokens


def _find_latest_tool_batch_index(
    messages: Sequence[ContextMessage],
    *,
    after_index: int,
) -> int | None:
    """定位指定下标之后最后一条包含工具调用的助手消息下标，不存在时返回 None。"""
    for index in range(len(messages) - 1, after_index, -1):
        candidate = messages[index]
        if isinstance(candidate, AssistantMessage) and any(
            isinstance(block, ToolCallContent) for block in candidate.content
        ):
            return index
    return None


def _prune_tool_result_range(
    replayed: list[ContextMessage],
    *,
    start: int,
    stop: int,
    already_pruned_ids: frozenset[str],
    min_result_chars: int,
    low_watermark_tokens: int,
    current_tokens: int,
    newly_pruned_ids: list[str],
) -> tuple[int, int, int]:
    """按从旧到新顺序裁剪给定下标区间内的超大工具结果，返回更新后的当前 token 与增量统计。"""
    pruned_count_delta = 0
    pruned_chars_delta = 0
    for index in range(start, stop):
        if current_tokens <= low_watermark_tokens:
            break
        msg = replayed[index]
        if not isinstance(msg, ToolResultMessage):
            continue
        if msg.message_id in already_pruned_ids:
            continue
        original_chars = estimate_message_chars(msg)
        if original_chars <= min_result_chars:
            continue
        placeholder = format_pruned_tool_result(msg)
        if len(placeholder) >= original_chars:
            continue

        old_units = estimate_message_token_units(msg)
        new_msg = msg.model_copy(update={"content": (TextContent(text=placeholder),)})
        new_units = estimate_message_token_units(new_msg)
        replayed[index] = new_msg

        saved_tokens = max(
            0, tokens_from_units(old_units) - tokens_from_units(new_units)
        )
        current_tokens = max(0, current_tokens - saved_tokens)
        newly_pruned_ids.append(msg.message_id)
        pruned_count_delta += 1
        pruned_chars_delta += original_chars - len(placeholder)
    return current_tokens, pruned_count_delta, pruned_chars_delta


def prune_historical_tool_results(
    messages: Sequence[ContextMessage],
    *,
    base_token_units: int,
    already_pruned_ids: frozenset[str] = frozenset(),
    policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
    allow_usage_anchor: bool = True,
    usage_anchor_min_index: int = 0,
    allow_intra_turn_earlier_batches: bool = False,
) -> ToolResultPruningResult:
    """单调回放已裁剪工具结果，并在达到高水位时按从旧到新裁剪至低水位。"""
    before_estimated_tokens = _estimate_messages_tokens(
        messages, base_token_units=base_token_units
    )
    replayed: list[ContextMessage] = list(messages)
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
        usage_anchor_min_index=usage_anchor_min_index,
    )
    last_user_index: int | None = None
    if trigger_tokens >= policy.high_watermark_tokens:
        for index in range(len(replayed) - 1, -1, -1):
            if isinstance(replayed[index], (UserMessage, SystemEventMessage)):
                last_user_index = index
                break

    newly_pruned_ids: list[str] = []
    newly_pruned_chars = 0
    if last_user_index is not None:
        current_tokens, count_delta, chars_delta = _prune_tool_result_range(
            replayed,
            start=0,
            stop=last_user_index,
            already_pruned_ids=already_pruned_ids,
            min_result_chars=policy.min_result_chars,
            low_watermark_tokens=policy.low_watermark_tokens,
            current_tokens=trigger_tokens,
            newly_pruned_ids=newly_pruned_ids,
        )
        pruned_tool_result_count += count_delta
        pruned_chars += chars_delta
        newly_pruned_chars += chars_delta

        if (
            allow_intra_turn_earlier_batches
            and current_tokens > policy.low_watermark_tokens
        ):
            latest_tool_batch_idx = _find_latest_tool_batch_index(
                replayed, after_index=last_user_index
            )
            if latest_tool_batch_idx is not None:
                _, intra_count_delta, intra_chars_delta = _prune_tool_result_range(
                    replayed,
                    start=last_user_index + 1,
                    stop=latest_tool_batch_idx,
                    already_pruned_ids=already_pruned_ids,
                    min_result_chars=policy.min_result_chars,
                    low_watermark_tokens=policy.low_watermark_tokens,
                    current_tokens=current_tokens,
                    newly_pruned_ids=newly_pruned_ids,
                )
                pruned_tool_result_count += intra_count_delta
                pruned_chars += intra_chars_delta
                newly_pruned_chars += intra_chars_delta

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
