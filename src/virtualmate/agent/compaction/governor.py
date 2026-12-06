"""提供统一托管 Layer 1 历史裁剪与 Layer 2 滚动摘要压缩的 ContextGovernor 状态机。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import replace
from time import perf_counter

from virtualmate.adapters.provider import InlineUserNotice, Model, ModelInput
from virtualmate.messages import (
    ContextMessage,
    ImageAttachment,
    ToolResultMessage,
    UserMessage,
)

from ..context import (
    CompactionPolicy,
    CompactionSplit,
    CompactionState,
    CompactionTrigger,
    ToolResultPruningPolicy,
    ToolResultPruningResult,
    WorkspaceFileTracks,
    _resolve_trigger_tokens,
    estimate_ephemeral_images_tokens,
    estimate_message_chars,
    estimate_message_token_units,
    extract_workspace_file_tracks,
    format_compaction_summary_section,
    prune_historical_tool_results,
    select_compaction_split,
    text_token_units,
    tokens_from_units,
    truncate_for_compaction_fallback,
)
from .models import (
    BeforeCompactionContext,
    BeforeCompactionHook,
    BudgetRebaseSnapshot,
    CompactionAttempt,
    CompactionAttemptErrorType,
    CompactionStepResult,
    InitialContextResult,
    _advance_utc_iso,
    _utc_now_iso,
)
from .summarizer import generate_compaction_summary

_FALLBACK_ERROR_WARNING = "早期对话摘要压缩失败，本次已临时省略更早消息以继续回复。"
_FALLBACK_GAIN_WARNING = (
    "早期对话摘要压缩未达到精简预期，本次已临时省略更早消息以继续回复。"
)
_OVERFLOW_UNRECOVERABLE_ERROR = "当前单轮上下文已超出模型长度限制，无法继续自动压缩。"
_OVERFLOW_COMPACTION_FAILED_ERROR = (
    "当前上下文已超出模型长度限制，应急摘要压缩失败，请重试。"
)


def _retain_inline_notices(
    request: ModelInput, kept: Sequence[ContextMessage]
) -> tuple[InlineUserNotice, ...]:
    """仅当内联提醒锚定的消息位于 kept[1:]（仍有变更前消息保留）时才继续保留。"""
    if not request.inline_notices:
        return ()
    retained_target_ids = {msg.message_id for msg in kept[1:]}
    return tuple(
        notice
        for notice in request.inline_notices
        if notice.target_message_id in retained_target_ids
    )


def _retain_ephemeral_images(
    ephemeral_tool_images: Sequence[tuple[str, tuple[ImageAttachment, ...]]],
    kept: Sequence[ContextMessage],
    *,
    excluded_call_ids: frozenset[str] = frozenset(),
) -> tuple[tuple[str, tuple[ImageAttachment, ...]], ...]:
    """仅保留 tool_call_id 仍存在于 kept 且未被裁剪的工具结果瞬态图片。"""
    if not ephemeral_tool_images:
        return ()
    kept_call_ids = {
        msg.tool_call_id
        for msg in kept
        if isinstance(msg, ToolResultMessage) and not msg.is_error
    } - excluded_call_ids
    return tuple(
        (call_id, images)
        for call_id, images in ephemeral_tool_images
        if call_id in kept_call_ids and images
    )


def _retain_ephemeral_user_images(
    ephemeral_user_images: Sequence[tuple[str, tuple[ImageAttachment, ...]]],
    kept: Sequence[ContextMessage],
) -> tuple[tuple[str, tuple[ImageAttachment, ...]], ...]:
    """仅保留 message_id 仍存在于 kept 中的用户消息瞬态图片。"""
    if not ephemeral_user_images:
        return ()
    kept_user_ids = {msg.message_id for msg in kept if isinstance(msg, UserMessage)}
    return tuple(
        (message_id, images)
        for message_id, images in ephemeral_user_images
        if message_id in kept_user_ids and images
    )


class ContextGovernor:
    """统一托管 Layer 1 历史裁剪与 Layer 2 滚动摘要压缩的运行期治理器。"""

    def __init__(
        self,
        *,
        already_pruned_ids: frozenset[str] = frozenset(),
        pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
        compaction_policy: CompactionPolicy = CompactionPolicy(),
        allow_usage_anchor: bool = True,
        initial_compaction: CompactionState | None = None,
        prompt_base_token_units: int | None = None,
        on_pruned: Callable[[tuple[str, ...], int], None] | None = None,
        on_compaction: Callable[[CompactionAttempt], str | None] | None = None,
        on_compaction_recorded: Callable[[CompactionAttempt], None] | None = None,
        on_budget_updated: Callable[[BudgetRebaseSnapshot], None] | None = None,
        before_compaction: BeforeCompactionHook | None = None,
        on_refresh_instructions: Callable[[], str] | None = None,
    ) -> None:
        """初始化基线摘要状态、已裁剪集合、双层策略、前置钩子与持久化/轨迹回调。"""
        self._already_pruned_ids = already_pruned_ids
        self._pruning_policy = pruning_policy
        self._compaction_policy = compaction_policy
        self._allow_usage_anchor = allow_usage_anchor
        self._active_state = initial_compaction
        self._prompt_base_token_units = prompt_base_token_units
        self._on_pruned = on_pruned
        self._on_compaction = on_compaction
        self._on_compaction_recorded = on_compaction_recorded
        self._on_budget_updated = on_budget_updated
        self._before_compaction = before_compaction
        self._on_refresh_instructions = on_refresh_instructions

        self._summary_section: str | None = None
        self._summary_token_units = 0
        self._usage_anchor_min_index = 0
        self._pruned_saved_chars_by_id: dict[str, int] = {}
        self._pruned_tool_result_count = 0
        self._pruned_chars = 0
        self._dropped_message_count = 0
        self._overflow_recovery_count = 0
        self._overflow_pending_success = False

    def _effective_prompt_base_units(self) -> int:
        """返回系统指令与工具声明的基准 token 单位数。"""
        return (
            self._prompt_base_token_units
            if self._prompt_base_token_units is not None
            else 0
        )

    def _effective_base_token_units(self) -> int:
        """返回包含系统指令、工具声明与当前活跃摘要段的基准 token 单位数。"""
        return self._effective_prompt_base_units() + self._summary_token_units

    def _refresh_after_context_shift(
        self, request: ModelInput, kept: Sequence[ContextMessage]
    ) -> tuple[str, tuple[InlineUserNotice, ...]]:
        """在压缩切分或尾部截断后清理失效内联提醒、可选重建系统指令并按精确差值更新基线单位数。"""
        retained_notices = _retain_inline_notices(request, kept)
        next_instructions = (
            self._on_refresh_instructions()
            if self._on_refresh_instructions is not None
            else request.instructions
        )
        if self._prompt_base_token_units is not None:
            old_notice_units = sum(
                text_token_units(notice.content) for notice in request.inline_notices
            )
            new_notice_units = sum(
                text_token_units(notice.content) for notice in retained_notices
            )
            delta_units = (
                text_token_units(next_instructions)
                - text_token_units(request.instructions)
            ) + (new_notice_units - old_notice_units)
            self._prompt_base_token_units = max(
                0, self._prompt_base_token_units + delta_units
            )
        return next_instructions, retained_notices

    def _estimate_request_tokens(
        self,
        messages: Sequence[ContextMessage],
        *,
        summary_units: int,
        ephemeral_image_tokens: int = 0,
    ) -> int:
        """计算系统指令、工具声明、摘要段、消息列表与在途瞬态图片的校准估算 token 数。"""
        units = (
            self._effective_prompt_base_units()
            + summary_units
            + sum(estimate_message_token_units(msg) for msg in messages)
        )
        return tokens_from_units(units) + ephemeral_image_tokens

    def _capture_newly_pruned_chars(
        self,
        before_messages: Sequence[ContextMessage],
        after_messages: Sequence[ContextMessage],
        pruned_ids: Sequence[str],
    ) -> None:
        """缓存本轮新裁剪或回放裁剪消息节省的字符数，供后续收缩后精确重算。"""
        target_set = set(pruned_ids)
        if not target_set:
            return
        for orig, updated in zip(before_messages, after_messages, strict=True):
            if (
                isinstance(orig, ToolResultMessage)
                and orig.message_id in target_set
                and orig != updated
            ):
                saved = estimate_message_chars(orig) - estimate_message_chars(updated)
                if saved > 0:
                    self._pruned_saved_chars_by_id[orig.message_id] = saved

    def _refresh_pruned_stats(self, messages: Sequence[ContextMessage]) -> None:
        """基于当前仍保留在上下文中的消息重新汇总有效已裁剪工具结果数与字符数。"""
        active_ids = [
            msg.message_id
            for msg in messages
            if isinstance(msg, ToolResultMessage)
            and msg.message_id in self._pruned_saved_chars_by_id
        ]
        self._pruned_tool_result_count = len(active_ids)
        self._pruned_chars = sum(
            self._pruned_saved_chars_by_id[mid] for mid in active_ids
        )

    def _current_compacted_count(self) -> int:
        """返回当前活跃摘要已覆盖的历史消息总数。"""
        return (
            self._active_state.compacted_message_count
            if self._active_state is not None
            else 0
        )

    def _current_file_tracks(self) -> WorkspaceFileTracks:
        """返回当前活跃摘要记录的确定性工作区文件轨迹。"""
        if self._active_state is None:
            return WorkspaceFileTracks()
        return WorkspaceFileTracks(
            read_files=self._active_state.read_files,
            modified_files=self._active_state.modified_files,
        )

    def _record_attempt(self, attempt: CompactionAttempt) -> None:
        """向上层观察回调发送单次摘要压缩尝试事实。"""
        if self._on_compaction_recorded is not None:
            self._on_compaction_recorded(attempt)

    def _total_token_units(
        self, messages: Sequence[ContextMessage], *, extra_token_units: int = 0
    ) -> int:
        """计算包含指令、工具声明、当前摘要段、给定消息列表与额外视觉负载的总 token 单位数。"""
        return (
            self._effective_base_token_units()
            + extra_token_units
            + sum(estimate_message_token_units(msg) for msg in messages)
        )

    def _emit_budget_rebased(
        self, messages: tuple[ContextMessage, ...], *, extra_token_units: int = 0
    ) -> None:
        """在未发出完整 compaction 跨度的轮间裁剪后同步重算预算基准。"""
        if self._on_budget_updated is None:
            return
        self._on_budget_updated(
            BudgetRebaseSnapshot(
                updated_messages=messages,
                base_token_units=self._total_token_units(
                    messages, extra_token_units=extra_token_units
                ),
                total_dropped_message_count=self._dropped_message_count,
                total_compacted_message_count=self._current_compacted_count(),
                pruned_tool_result_count=self._pruned_tool_result_count,
                pruned_chars=self._pruned_chars,
                summary_chars=len(self._summary_section or ""),
            )
        )

    def _apply_pruned_result(
        self,
        before_messages: Sequence[ContextMessage],
        pruned: ToolResultPruningResult,
        *,
        round_number: int,
    ) -> tuple[ContextMessage, ...]:
        """应用增量工具结果裁剪并更新节省字符缓存、已裁剪集合及落盘回调。"""
        self._capture_newly_pruned_chars(
            before_messages, pruned.messages, pruned.newly_pruned_ids
        )
        self._already_pruned_ids = self._already_pruned_ids | frozenset(
            pruned.newly_pruned_ids
        )
        self._usage_anchor_min_index = len(pruned.messages)
        self._refresh_pruned_stats(pruned.messages)
        if self._on_pruned is not None:
            self._on_pruned(pruned.newly_pruned_ids, round_number)
        return pruned.messages

    def _build_cancelled_attempt(
        self,
        *,
        trigger: CompactionTrigger,
        started_at: str,
        ended_at: str,
        elapsed_ms: float,
        round_number: int | None,
        kept_message_count: int,
        tracks: WorkspaceFileTracks,
        first_kept_message_id: str | None,
        previous_entry_id: str | None,
        before_tokens: int,
        rolling: bool,
        input_tokens: int | None,
        output_tokens: int | None,
        cached_tokens: int | None,
        resolved_model: str | None,
    ) -> CompactionAttempt:
        """构造中断取消场景下的标准化 CompactionAttempt 事实。"""
        return CompactionAttempt(
            trigger=trigger,
            outcome="cancelled",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            round_number=round_number,
            total_compacted_message_count=self._current_compacted_count(),
            kept_message_count=kept_message_count,
            total_dropped_message_count=self._dropped_message_count,
            read_files=tracks.read_files,
            modified_files=tracks.modified_files,
            first_kept_message_id=first_kept_message_id,
            previous_compaction_entry_id=previous_entry_id,
            summary_chars=len(self._summary_section or ""),
            before_estimated_tokens=before_tokens,
            after_estimated_tokens=before_tokens,
            rolling=rolling,
            rejected_reason="cancelled",
            error_type="interrupted",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            model=resolved_model,
            pruned_tool_result_count=self._pruned_tool_result_count,
            pruned_chars=self._pruned_chars,
        )

    def prepare_initial_context(
        self,
        instructions: str,
        normalized_messages: Sequence[ContextMessage],
        *,
        recalled_memories: str | None = None,
        inline_notices: Sequence[InlineUserNotice] = (),
        ephemeral_user_images: Sequence[tuple[str, tuple[ImageAttachment, ...]]] = (),
    ) -> InitialContextResult:
        """包装既有摘要、内联提醒、瞬态用户图片与按需召回记忆，并执行轮前 Layer 1 历史裁剪。"""
        notices_tuple = tuple(inline_notices)
        user_images_tuple = tuple(ephemeral_user_images)
        if self._prompt_base_token_units is None:
            self._prompt_base_token_units = text_token_units(instructions) + sum(
                text_token_units(notice.content) for notice in notices_tuple
            )

        if self._active_state is not None:
            summary_section = format_compaction_summary_section(
                self._active_state.summary,
                read_files=self._active_state.read_files,
                modified_files=self._active_state.modified_files,
            )
            self._summary_section = summary_section
            self._summary_token_units = text_token_units(summary_section)
            summary_chars = len(summary_section)
            compacted_message_count = self._active_state.compacted_message_count
        else:
            self._summary_section = None
            self._summary_token_units = 0
            summary_chars = 0
            compacted_message_count = 0

        effective_base_units = self._effective_base_token_units()
        user_image_units = estimate_ephemeral_images_tokens(user_images_tuple) * 4
        pruned = prune_historical_tool_results(
            normalized_messages,
            base_token_units=effective_base_units + user_image_units,
            already_pruned_ids=self._already_pruned_ids,
            policy=self._pruning_policy,
            allow_usage_anchor=self._allow_usage_anchor,
            usage_anchor_min_index=self._usage_anchor_min_index,
            allow_intra_turn_earlier_batches=False,
        )

        self._capture_newly_pruned_chars(
            normalized_messages,
            pruned.messages,
            (*self._already_pruned_ids, *pruned.newly_pruned_ids),
        )
        if pruned.newly_pruned_ids:
            self._already_pruned_ids = self._already_pruned_ids | frozenset(
                pruned.newly_pruned_ids
            )
            self._usage_anchor_min_index = len(pruned.messages)
        self._pruned_tool_result_count = pruned.pruned_tool_result_count
        self._pruned_chars = pruned.pruned_chars

        context = ModelInput(
            instructions=instructions,
            messages=pruned.messages,
            compaction_summary=self._summary_section,
            recalled_memories=recalled_memories,
            inline_notices=notices_tuple,
            ephemeral_user_images=user_images_tuple,
        )
        total_units = (
            effective_base_units
            + user_image_units
            + sum(estimate_message_token_units(msg) for msg in pruned.messages)
        )
        return InitialContextResult(
            context=context,
            pruning=pruned,
            compacted_message_count=compacted_message_count,
            summary_chars=summary_chars,
            base_token_units=total_units,
        )

    def _should_trigger_active_compaction(
        self, messages: Sequence[ContextMessage], effective_tokens: int
    ) -> bool:
        """判断是否达到 Layer 2 水位且存在满足最小前缀门槛的安全切分。"""
        if effective_tokens < self._compaction_policy.trigger_tokens:
            return False
        split = select_compaction_split(
            messages, policy=self._compaction_policy, relax_tail=False
        )
        return (
            split is not None
            and split.prefix_tokens >= self._compaction_policy.min_prefix_tokens
        )

    def prepare_before_round(
        self, request: ModelInput, *, round_number: int
    ) -> tuple[ModelInput, bool]:
        """按轮次执行轮间 Layer 1 裁剪并判定是否需要触发 Layer 2 摘要压缩。"""
        image_units = (
            estimate_ephemeral_images_tokens(
                request.ephemeral_tool_images, request.ephemeral_user_images
            )
            * 4
        )
        if round_number <= 1:
            effective_tokens = _resolve_trigger_tokens(
                request.messages,
                base_token_units=self._effective_base_token_units() + image_units,
                allow_usage_anchor=self._allow_usage_anchor,
                usage_anchor_min_index=self._usage_anchor_min_index,
            )
            return request, self._should_trigger_active_compaction(
                request.messages, effective_tokens
            )

        pruned = prune_historical_tool_results(
            request.messages,
            base_token_units=self._effective_base_token_units() + image_units,
            already_pruned_ids=self._already_pruned_ids,
            policy=self._pruning_policy,
            allow_usage_anchor=self._allow_usage_anchor,
            usage_anchor_min_index=self._usage_anchor_min_index,
            allow_intra_turn_earlier_batches=True,
        )
        if pruned.newly_pruned_ids:
            updated_messages = self._apply_pruned_result(
                request.messages, pruned, round_number=round_number
            )
            pruned_id_set = frozenset(pruned.newly_pruned_ids)
            pruned_call_ids = frozenset(
                msg.tool_call_id
                for msg in updated_messages
                if isinstance(msg, ToolResultMessage)
                and msg.message_id in pruned_id_set
            )
            retained_images = _retain_ephemeral_images(
                request.ephemeral_tool_images,
                updated_messages,
                excluded_call_ids=pruned_call_ids,
            )
            retained_image_units = (
                estimate_ephemeral_images_tokens(
                    retained_images, request.ephemeral_user_images
                )
                * 4
            )
            request = replace(
                request,
                messages=updated_messages,
                ephemeral_tool_images=retained_images,
            )
            self._emit_budget_rebased(
                updated_messages, extra_token_units=retained_image_units
            )
            effective_tokens = (
                pruned.after_estimated_tokens
                if retained_image_units == image_units
                else self._estimate_request_tokens(
                    updated_messages,
                    summary_units=self._summary_token_units,
                    ephemeral_image_tokens=retained_image_units // 4,
                )
            )
        else:
            effective_tokens = pruned.effective_trigger_tokens

        return request, self._should_trigger_active_compaction(
            request.messages, effective_tokens
        )

    async def compact_before_round(
        self,
        request: ModelInput,
        *,
        model: Model,
        stop: asyncio.Event,
        round_number: int | None,
    ) -> CompactionStepResult:
        """在轮前或轮间执行主动摘要压缩，遇到取消或异常时按策略收敛。"""
        trigger: CompactionTrigger = (
            "watermark" if round_number is None else "inter_round"
        )
        split = select_compaction_split(
            request.messages, policy=self._compaction_policy, relax_tail=False
        )
        if split is None:
            return CompactionStepResult(request=request, event_status="ok")
        return await self._execute_compaction(
            request,
            model=model,
            stop=stop,
            trigger=trigger,
            round_number=round_number,
            split=split,
        )

    def can_recover_overflow(self, request: ModelInput, *, round_number: int) -> bool:
        """限制单次运行最多 2 次超限恢复且不允许连续无进展重试。"""
        return self._overflow_recovery_count < 2 and not self._overflow_pending_success

    def on_round_succeeded(self) -> None:
        """在模型轮次成功完成后清除连续超限恢复标记。"""
        self._overflow_pending_success = False

    async def recover_overflow(
        self,
        request: ModelInput,
        *,
        model: Model,
        stop: asyncio.Event,
        round_number: int,
    ) -> CompactionStepResult:
        """先执行强制 Layer 1 放宽裁剪，再按需以放宽尾部约束发起应急摘要压缩。"""
        self._overflow_recovery_count += 1
        self._overflow_pending_success = True
        started_at = _utc_now_iso()
        started_perf = perf_counter()
        image_tokens = estimate_ephemeral_images_tokens(
            request.ephemeral_tool_images, request.ephemeral_user_images
        )
        image_units = image_tokens * 4
        before_tokens = self._estimate_request_tokens(
            request.messages,
            summary_units=self._summary_token_units,
            ephemeral_image_tokens=image_tokens,
        )

        forced_policy = ToolResultPruningPolicy(
            high_watermark_tokens=1,
            low_watermark_tokens=0,
            min_result_chars=self._pruning_policy.min_result_chars,
        )
        pruned = prune_historical_tool_results(
            request.messages,
            base_token_units=self._effective_base_token_units() + image_units,
            already_pruned_ids=self._already_pruned_ids,
            policy=forced_policy,
            allow_usage_anchor=False,
            usage_anchor_min_index=self._usage_anchor_min_index,
            allow_intra_turn_earlier_batches=True,
        )
        if pruned.newly_pruned_ids:
            updated_messages = self._apply_pruned_result(
                request.messages, pruned, round_number=round_number
            )
            pruned_id_set = frozenset(pruned.newly_pruned_ids)
            pruned_call_ids = frozenset(
                msg.tool_call_id
                for msg in updated_messages
                if isinstance(msg, ToolResultMessage)
                and msg.message_id in pruned_id_set
            )
            retained_images = _retain_ephemeral_images(
                request.ephemeral_tool_images,
                updated_messages,
                excluded_call_ids=pruned_call_ids,
            )
            request = replace(
                request,
                messages=updated_messages,
                ephemeral_tool_images=retained_images,
            )

        split = select_compaction_split(
            request.messages, policy=self._compaction_policy, relax_tail=True
        )
        if split is not None:
            return await self._execute_compaction(
                request,
                model=model,
                stop=stop,
                trigger="overflow",
                round_number=round_number,
                split=split,
            )

        elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
        ended_at = _advance_utc_iso(started_at, elapsed_ms)
        tracks = self._current_file_tracks()
        previous_entry_id = (
            self._active_state.entry_id if self._active_state is not None else None
        )

        if pruned.newly_pruned_ids:
            after_image_tokens = estimate_ephemeral_images_tokens(
                request.ephemeral_tool_images, request.ephemeral_user_images
            )
            after_tokens = self._estimate_request_tokens(
                request.messages,
                summary_units=self._summary_token_units,
                ephemeral_image_tokens=after_image_tokens,
            )
            attempt = CompactionAttempt(
                trigger="overflow",
                outcome="compacted",
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                round_number=round_number,
                newly_compacted_message_count=0,
                total_compacted_message_count=self._current_compacted_count(),
                kept_message_count=len(request.messages),
                dropped_message_count=0,
                total_dropped_message_count=self._dropped_message_count,
                read_files=tracks.read_files,
                modified_files=tracks.modified_files,
                first_kept_message_id=(
                    request.messages[0].message_id if request.messages else None
                ),
                previous_compaction_entry_id=previous_entry_id,
                summary_chars=len(self._summary_section or ""),
                before_estimated_tokens=before_tokens,
                after_estimated_tokens=after_tokens,
                rolling=self._active_state is not None,
                updated_messages=request.messages,
                base_token_units=self._total_token_units(
                    request.messages, extra_token_units=after_image_tokens * 4
                ),
                pruned_tool_result_count=self._pruned_tool_result_count,
                pruned_chars=self._pruned_chars,
            )
            self._record_attempt(attempt)
            return CompactionStepResult(
                request=request, event_status="ok", attempt=attempt
            )

        attempt = CompactionAttempt(
            trigger="overflow",
            outcome="error",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            round_number=round_number,
            total_compacted_message_count=self._current_compacted_count(),
            kept_message_count=len(request.messages),
            total_dropped_message_count=self._dropped_message_count,
            read_files=tracks.read_files,
            modified_files=tracks.modified_files,
            previous_compaction_entry_id=previous_entry_id,
            summary_chars=len(self._summary_section or ""),
            before_estimated_tokens=before_tokens,
            after_estimated_tokens=before_tokens,
            rolling=self._active_state is not None,
            rejected_reason="no_safe_split",
            error_type="context_overflow",
            pruned_tool_result_count=self._pruned_tool_result_count,
            pruned_chars=self._pruned_chars,
        )
        self._record_attempt(attempt)
        return CompactionStepResult(
            request=request,
            event_status="error",
            error=_OVERFLOW_UNRECOVERABLE_ERROR,
            attempt=attempt,
        )

    async def _execute_compaction(
        self,
        request: ModelInput,
        *,
        model: Model,
        stop: asyncio.Event,
        trigger: CompactionTrigger,
        round_number: int | None,
        split: CompactionSplit,
    ) -> CompactionStepResult:
        """执行前置压缩钩子、双模摘要调用、取消二次拦截、净收益门控与落盘/降级。"""
        started_at = _utc_now_iso()
        started_perf = perf_counter()
        before_tokens = self._estimate_request_tokens(
            request.messages,
            summary_units=self._summary_token_units,
            ephemeral_image_tokens=estimate_ephemeral_images_tokens(
                request.ephemeral_tool_images, request.ephemeral_user_images
            ),
        )
        previous_state = self._active_state
        previous_summary = (
            previous_state.summary if previous_state is not None else None
        )
        previous_entry_id = (
            previous_state.entry_id if previous_state is not None else None
        )
        rolling = previous_summary is not None
        previous_tracks = (
            WorkspaceFileTracks(
                read_files=previous_state.read_files,
                modified_files=previous_state.modified_files,
            )
            if previous_state is not None
            else None
        )
        tracks = extract_workspace_file_tracks(split.prefix, previous=previous_tracks)

        if (
            trigger in ("watermark", "inter_round")
            and self._before_compaction is not None
        ):
            hook_result = await self._before_compaction(
                BeforeCompactionContext(
                    trigger=trigger,
                    round_number=round_number,
                    prefix=split.prefix,
                    max_input_tokens=self._compaction_policy.max_summary_input_tokens,
                    model=model,
                    stop=stop,
                )
            )
            if (hook_result is not None and hook_result.cancelled) or stop.is_set():
                hook_elapsed = max(0.0, (perf_counter() - started_perf) * 1000.0)
                attempt = self._build_cancelled_attempt(
                    trigger=trigger,
                    started_at=started_at,
                    ended_at=_advance_utc_iso(started_at, hook_elapsed),
                    elapsed_ms=hook_elapsed,
                    round_number=round_number,
                    kept_message_count=len(request.messages),
                    tracks=tracks,
                    first_kept_message_id=split.first_kept_message_id,
                    previous_entry_id=previous_entry_id,
                    before_tokens=before_tokens,
                    rolling=rolling,
                    input_tokens=hook_result.input_tokens if hook_result else None,
                    output_tokens=hook_result.output_tokens if hook_result else None,
                    cached_tokens=hook_result.cached_tokens if hook_result else None,
                    resolved_model=hook_result.model if hook_result else None,
                )
                self._record_attempt(attempt)
                return CompactionStepResult(
                    request=request,
                    event_status="cancelled",
                    attempt=attempt,
                )

        summary_result = await generate_compaction_summary(
            prefix=split.prefix,
            previous_summary=previous_summary,
            previous_summary_token_units=self._summary_token_units,
            prefix_tokens=split.prefix_tokens,
            tracks=tracks,
            policy=self._compaction_policy,
            trigger=trigger,
            model=model,
            stop=stop,
        )

        elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
        ended_at = _advance_utc_iso(started_at, elapsed_ms)

        if summary_result.cancelled or stop.is_set():
            attempt = self._build_cancelled_attempt(
                trigger=trigger,
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                round_number=round_number,
                kept_message_count=len(request.messages),
                tracks=tracks,
                first_kept_message_id=split.first_kept_message_id,
                previous_entry_id=previous_entry_id,
                before_tokens=before_tokens,
                rolling=rolling,
                input_tokens=summary_result.input_tokens,
                output_tokens=summary_result.output_tokens,
                cached_tokens=summary_result.cached_tokens,
                resolved_model=summary_result.resolved_model,
            )
            self._record_attempt(attempt)
            return CompactionStepResult(
                request=request,
                event_status="cancelled",
                attempt=attempt,
            )

        if summary_result.rejected_reason is not None:
            return self._handle_rejected_compaction(
                request,
                trigger=trigger,
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                round_number=round_number,
                split=split,
                previous_entry_id=previous_entry_id,
                before_tokens=before_tokens,
                rolling=rolling,
                rejected_reason=summary_result.rejected_reason,
                input_tokens=summary_result.input_tokens,
                output_tokens=summary_result.output_tokens,
                cached_tokens=summary_result.cached_tokens,
                resolved_model=summary_result.resolved_model,
            )

        kept = split.kept
        retained_images = _retain_ephemeral_images(request.ephemeral_tool_images, kept)
        retained_user_images = _retain_ephemeral_user_images(
            request.ephemeral_user_images, kept
        )
        retained_image_tokens = estimate_ephemeral_images_tokens(
            retained_images, retained_user_images
        )
        newly_compacted = len(split.prefix)
        total_compacted = self._current_compacted_count() + newly_compacted
        after_tokens = self._estimate_request_tokens(
            kept,
            summary_units=summary_result.summary_token_units,
            ephemeral_image_tokens=retained_image_tokens,
        )
        total_units = (
            self._effective_prompt_base_units()
            + summary_result.summary_token_units
            + retained_image_tokens * 4
            + sum(estimate_message_token_units(msg) for msg in kept)
        )
        self._refresh_pruned_stats(kept)

        base_attempt = CompactionAttempt(
            trigger=trigger,
            outcome="compacted",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            round_number=round_number,
            newly_compacted_message_count=newly_compacted,
            total_compacted_message_count=total_compacted,
            kept_message_count=len(kept),
            dropped_message_count=0,
            total_dropped_message_count=self._dropped_message_count,
            read_files=tracks.read_files,
            modified_files=tracks.modified_files,
            first_kept_message_id=split.first_kept_message_id,
            previous_compaction_entry_id=previous_entry_id,
            summary=summary_result.summary_text,
            summary_chars=len(summary_result.summary_section),
            before_estimated_tokens=before_tokens,
            after_estimated_tokens=after_tokens,
            rolling=rolling,
            input_tokens=summary_result.input_tokens,
            output_tokens=summary_result.output_tokens,
            cached_tokens=summary_result.cached_tokens,
            model=summary_result.resolved_model,
            updated_messages=kept,
            base_token_units=total_units,
            pruned_tool_result_count=self._pruned_tool_result_count,
            pruned_chars=self._pruned_chars,
        )
        persisted_entry_id = (
            self._on_compaction(base_attempt)
            if self._on_compaction is not None
            else None
        )
        next_entry_id = (
            persisted_entry_id if persisted_entry_id is not None else previous_entry_id
        )
        self._active_state = CompactionState(
            summary=summary_result.summary_text,
            entry_id=next_entry_id,
            compacted_message_count=total_compacted,
            read_files=tracks.read_files,
            modified_files=tracks.modified_files,
        )
        self._summary_section = summary_result.summary_section
        self._summary_token_units = summary_result.summary_token_units
        self._usage_anchor_min_index = len(kept)

        next_instructions, retained_notices = self._refresh_after_context_shift(
            request, kept
        )
        after_tokens = self._estimate_request_tokens(
            kept,
            summary_units=summary_result.summary_token_units,
            ephemeral_image_tokens=retained_image_tokens,
        )
        total_units = (
            self._effective_prompt_base_units()
            + summary_result.summary_token_units
            + retained_image_tokens * 4
            + sum(estimate_message_token_units(msg) for msg in kept)
        )

        final_attempt = replace(
            base_attempt,
            compaction_entry_id=persisted_entry_id,
            after_estimated_tokens=after_tokens,
            base_token_units=total_units,
        )
        self._record_attempt(final_attempt)
        return CompactionStepResult(
            request=replace(
                request,
                instructions=next_instructions,
                messages=kept,
                compaction_summary=summary_result.summary_section,
                inline_notices=retained_notices,
                ephemeral_tool_images=retained_images,
                ephemeral_user_images=retained_user_images,
            ),
            event_status="ok",
            attempt=final_attempt,
        )

    def _handle_rejected_compaction(
        self,
        request: ModelInput,
        *,
        trigger: CompactionTrigger,
        started_at: str,
        ended_at: str,
        elapsed_ms: float,
        round_number: int | None,
        split: CompactionSplit,
        previous_entry_id: str | None,
        before_tokens: int,
        rolling: bool,
        rejected_reason: str,
        input_tokens: int | None,
        output_tokens: int | None,
        cached_tokens: int | None,
        resolved_model: str | None,
    ) -> CompactionStepResult:
        """在摘要失败或净收益未达标时按触发来源返回超限错误或安全尾部截断降级。"""
        current_tracks = self._current_file_tracks()
        if trigger == "overflow":
            overflow_error_type: CompactionAttemptErrorType = (
                "context_overflow"
                if rejected_reason == "context_overflow"
                else "compaction_error"
            )
            attempt = CompactionAttempt(
                trigger=trigger,
                outcome="error",
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                round_number=round_number,
                total_compacted_message_count=self._current_compacted_count(),
                kept_message_count=len(request.messages),
                total_dropped_message_count=self._dropped_message_count,
                read_files=current_tracks.read_files,
                modified_files=current_tracks.modified_files,
                first_kept_message_id=split.first_kept_message_id,
                previous_compaction_entry_id=previous_entry_id,
                summary_chars=len(self._summary_section or ""),
                before_estimated_tokens=before_tokens,
                after_estimated_tokens=before_tokens,
                rolling=rolling,
                rejected_reason=rejected_reason,
                error_type=overflow_error_type,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                model=resolved_model,
                pruned_tool_result_count=self._pruned_tool_result_count,
                pruned_chars=self._pruned_chars,
            )
            self._record_attempt(attempt)
            return CompactionStepResult(
                request=request,
                event_status="error",
                error=_OVERFLOW_COMPACTION_FAILED_ERROR,
                attempt=attempt,
            )

        kept, dropped_count = truncate_for_compaction_fallback(split)
        retained_images = _retain_ephemeral_images(request.ephemeral_tool_images, kept)
        retained_user_images = _retain_ephemeral_user_images(
            request.ephemeral_user_images, kept
        )
        retained_image_tokens = estimate_ephemeral_images_tokens(
            retained_images, retained_user_images
        )
        self._usage_anchor_min_index = len(kept)
        self._dropped_message_count += dropped_count
        self._refresh_pruned_stats(kept)
        next_instructions, retained_notices = self._refresh_after_context_shift(
            request, kept
        )
        after_tokens = self._estimate_request_tokens(
            kept,
            summary_units=self._summary_token_units,
            ephemeral_image_tokens=retained_image_tokens,
        )
        total_units = (
            self._effective_base_token_units()
            + retained_image_tokens * 4
            + sum(estimate_message_token_units(msg) for msg in kept)
        )
        warning = (
            _FALLBACK_GAIN_WARNING
            if rejected_reason == "no_net_gain"
            else _FALLBACK_ERROR_WARNING
        )
        attempt = CompactionAttempt(
            trigger=trigger,
            outcome="fallback_truncated",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            round_number=round_number,
            newly_compacted_message_count=0,
            total_compacted_message_count=self._current_compacted_count(),
            kept_message_count=len(kept),
            dropped_message_count=dropped_count,
            total_dropped_message_count=self._dropped_message_count,
            read_files=current_tracks.read_files,
            modified_files=current_tracks.modified_files,
            first_kept_message_id=split.first_kept_message_id,
            previous_compaction_entry_id=previous_entry_id,
            summary_chars=len(self._summary_section or ""),
            before_estimated_tokens=before_tokens,
            after_estimated_tokens=after_tokens,
            rolling=rolling,
            rejected_reason=rejected_reason,
            error_type="compaction_error",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            model=resolved_model,
            updated_messages=kept,
            base_token_units=total_units,
            pruned_tool_result_count=self._pruned_tool_result_count,
            pruned_chars=self._pruned_chars,
            warning=warning,
        )
        self._record_attempt(attempt)
        return CompactionStepResult(
            request=replace(
                request,
                instructions=next_instructions,
                messages=kept,
                inline_notices=retained_notices,
                ephemeral_tool_images=retained_images,
                ephemeral_user_images=retained_user_images,
            ),
            event_status="fallback",
            warning=warning,
            attempt=attempt,
        )
