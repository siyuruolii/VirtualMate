"""从调用方提供的角色设定、历史和记忆组装单次运行上下文，并可选通过订阅者采集轨迹。"""

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from time import perf_counter
from uuid import uuid4

from virtualmate.adapters.provider import (
    InlineUserNotice,
    Model,
    ModelInput,
    ToolDefinition,
)
from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    ImageAttachment,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)

from .compaction import BudgetRebaseSnapshot, CompactionAttempt, ContextGovernor
from .context import (
    CompactionPolicy,
    CompactionState,
    CompactionTrigger,
    ToolResultPruningPolicy,
    estimate_message_token_units,
    text_token_units,
)
from .events import AgentEndEvent, AgentEvent, RunStatus
from .instructions import RoleProfile, build_instructions
from .loop import run_agent_loop
from .memory import (
    CoreMemoryPolicy,
    Memory,
    MemoryFlushResult,
    MemoryStore,
    format_recalled_memories_section,
    make_pre_compaction_memory_hook,
    select_core_memories,
)
from .permission import (
    ApprovalGate,
    RunPermissionPolicy,
    default_permission_policy,
    extract_user_urls,
    filter_permitted_tools,
    should_expose_tool_search,
)
from .tool import (
    INTERRUPTED,
    Tool,
    failed_tool_result,
    run_subagent_trace_scope,
    with_intent_schema,
)
from .tools.tool_search import TOOL_SEARCH_TOOL, tool_search_tool
from .trace import (
    CompactionRecorded,
    ContextBudget,
    ContextPrepared,
    ErrorType,
    MemoryFlushRecorded,
    RunTrace,
    RunTrigger,
    TraceCaptureConfig,
    TraceObserver,
    advance_utc_iso,
    build_context_budget,
    utc_now_iso,
)


@dataclass(frozen=True)
class _PreparedContextInputs:
    """汇总单次运行前组装好的系统指令、召回片段、工具声明基线与记忆统计。"""

    instructions: str
    recalled_section: str | None
    core_memories: tuple[Memory, ...]
    effective_overflow: tuple[Memory, ...]
    recalled_tuple: tuple[Memory, ...]
    permitted_definitions: tuple[ToolDefinition, ...]
    prompt_base_token_units: int
    tool_definitions_chars: int
    injected_memory_ids: tuple[str, ...]
    memory_chars: int
    resolved_active_total: int


def model_history(messages: Sequence[ContextMessage]) -> tuple[ContextMessage, ...]:
    """标注中断回复，并在模型输入副本中补齐早期历史的悬空工具调用。"""
    history: list[ContextMessage] = []
    pending: dict[str, ToolCallContent] = {}
    for message in messages:
        if isinstance(message, ToolResultMessage):
            if pending.pop(message.tool_call_id, None) is not None:
                history.append(message)
            continue
        history.extend(
            failed_tool_result(call, INTERRUPTED, error_type="interrupted")
            for call in pending.values()
        )
        pending.clear()
        if isinstance(message, AssistantMessage):
            pending.update(
                (block.tool_call_id, block)
                for block in message.content
                if isinstance(block, ToolCallContent)
            )
            if message.finish_reason == "interrupted":
                message = message.model_copy(
                    update={
                        "content": (
                            *message.content,
                            TextContent(text="\n[这条助手回复在此中断。]"),
                        )
                    }
                )
        history.append(message)
    history.extend(
        failed_tool_result(call, INTERRUPTED, error_type="interrupted")
        for call in pending.values()
    )
    return tuple(history)


def _latest_user_text(messages: Sequence[ContextMessage]) -> str | None:
    """提取历史末尾最近一条用户消息的纯文本，无用户消息时返回 None。"""
    for message in reversed(messages):
        if isinstance(message, UserMessage):
            return message_text(message)
    return None


def _assemble_context_inputs(
    role: RoleProfile,
    *,
    memories: Sequence[Memory],
    overflow_memories: Sequence[Memory],
    recalled_memories: Sequence[Memory],
    inline_notices: Sequence[InlineUserNotice],
    active_memory_total: int | None,
    tools: tuple[Tool, ...],
    policy: RunPermissionPolicy,
) -> _PreparedContextInputs:
    """挑选双层记忆、构建系统指令并计算工具声明与记忆基线统计。"""
    if overflow_memories:
        core_memories = tuple(memories)
        effective_overflow = tuple(overflow_memories)
    else:
        core_memories, effective_overflow = select_core_memories(
            memories, CoreMemoryPolicy()
        )
    recalled_tuple = tuple(recalled_memories)
    recalled_section = format_recalled_memories_section(recalled_tuple)
    permitted_tools = filter_permitted_tools(tools, policy)
    if should_expose_tool_search(permitted_tools):
        if (
            not any(
                tool.definition.name == TOOL_SEARCH_TOOL for tool in permitted_tools
            )
            and "core" in policy.enabled_domains
        ):
            permitted_tools = filter_permitted_tools(
                (*permitted_tools, tool_search_tool()), policy
            )
        visible_tools = tuple(
            tool for tool in permitted_tools if tool.metadata.always_on
        )
    else:
        visible_tools = tuple(
            tool for tool in permitted_tools if tool.definition.name != TOOL_SEARCH_TOOL
        )
    permitted_definitions = tuple(
        with_intent_schema(tool.definition) for tool in visible_tools
    )
    instructions = build_instructions(
        role,
        memories=core_memories,
        overflow_memories=effective_overflow,
        has_tools=bool(permitted_definitions),
        tool_names=tuple(definition.name for definition in permitted_definitions),
        tool_metadata=tuple(tool.metadata for tool in visible_tools),
    )
    recalled_units = text_token_units(recalled_section) if recalled_section else 0
    inline_notice_units = sum(
        text_token_units(notice.content) for notice in inline_notices
    )
    prompt_base_token_units = (
        text_token_units(instructions)
        + recalled_units
        + inline_notice_units
        + sum(
            text_token_units(definition.name)
            + text_token_units(definition.description)
            + text_token_units(json.dumps(definition.parameters, ensure_ascii=False))
            for definition in permitted_definitions
        )
    )
    tool_definitions_chars = sum(
        len(definition.name)
        + len(definition.description)
        + len(json.dumps(definition.parameters, ensure_ascii=False))
        for definition in permitted_definitions
    )
    seen_memories = {memory.id: memory for memory in (*core_memories, *recalled_tuple)}
    injected_memory_ids = tuple(seen_memories)
    memory_chars = sum(len(memory.text) for memory in seen_memories.values())
    resolved_active_total = (
        active_memory_total
        if active_memory_total is not None
        else len(core_memories) + len(effective_overflow)
    )
    return _PreparedContextInputs(
        instructions=instructions,
        recalled_section=recalled_section,
        core_memories=core_memories,
        effective_overflow=effective_overflow,
        recalled_tuple=recalled_tuple,
        permitted_definitions=permitted_definitions,
        prompt_base_token_units=prompt_base_token_units,
        tool_definitions_chars=tool_definitions_chars,
        injected_memory_ids=injected_memory_ids,
        memory_chars=memory_chars,
        resolved_active_total=resolved_active_total,
    )


def _build_budget_from_stats(
    inputs: _PreparedContextInputs,
    updated_messages: Sequence[ContextMessage],
    *,
    base_token_units: int,
    total_dropped_message_count: int,
    total_compacted_message_count: int,
    pruned_tool_result_count: int,
    pruned_chars: int,
    summary_chars: int,
) -> ContextBudget:
    """基于基础输入统计与最新上下文消息列表重算 ContextBudget。"""
    messages_units = sum(
        estimate_message_token_units(message) for message in updated_messages
    )
    effective_base_units = max(0, base_token_units - messages_units)
    return build_context_budget(
        instructions_chars=len(inputs.instructions),
        memory_count=len(inputs.injected_memory_ids),
        memory_chars=inputs.memory_chars,
        messages=updated_messages,
        tool_definition_count=len(inputs.permitted_definitions),
        tool_definitions_chars=inputs.tool_definitions_chars,
        base_token_units=effective_base_units,
        compaction_applied=(
            pruned_tool_result_count > 0
            or total_compacted_message_count > 0
            or total_dropped_message_count > 0
        ),
        dropped_message_count=total_dropped_message_count,
        pruned_tool_result_count=pruned_tool_result_count,
        pruned_chars=pruned_chars,
        compacted_message_count=total_compacted_message_count,
        summary_chars=summary_chars,
    )


def _translate_flush_fact(
    run_id: str,
    trigger: CompactionTrigger,
    round_number: int | None,
    result: MemoryFlushResult,
) -> MemoryFlushRecorded:
    """将记忆冲刷结果翻译为只读零正文 MemoryFlushRecorded 边界事实。"""
    mapped_error: ErrorType | None = result.error_type
    return MemoryFlushRecorded(
        run_id=run_id,
        trigger=trigger,
        outcome=result.outcome,
        started_at=result.started_at,
        ended_at=result.ended_at,
        elapsed_ms=result.elapsed_ms,
        round_number=round_number,
        saved_count=result.saved_count,
        archived_count=result.archived_count,
        deduplicated_count=result.deduplicated_count,
        rejected_count=result.rejected_count,
        skipped_count=result.skipped_count,
        written_memory_ids=result.written_memory_ids,
        error_type=mapped_error,
        model=result.model,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cached_tokens=result.cached_tokens,
    )


def _translate_compaction_fact(
    run_id: str,
    inputs: _PreparedContextInputs,
    attempt: CompactionAttempt,
) -> CompactionRecorded:
    """将压缩治理器尝试事实翻译为只读 CompactionRecorded 边界事实。"""
    updated_budget: ContextBudget | None = None
    if attempt.updated_messages is not None:
        updated_budget = _build_budget_from_stats(
            inputs,
            attempt.updated_messages,
            base_token_units=attempt.base_token_units,
            total_dropped_message_count=attempt.total_dropped_message_count,
            total_compacted_message_count=attempt.total_compacted_message_count,
            pruned_tool_result_count=attempt.pruned_tool_result_count,
            pruned_chars=attempt.pruned_chars,
            summary_chars=attempt.summary_chars,
        )
    return CompactionRecorded(
        run_id=run_id,
        trigger=attempt.trigger,
        outcome=attempt.outcome,
        started_at=attempt.started_at,
        ended_at=attempt.ended_at,
        elapsed_ms=attempt.elapsed_ms,
        round_number=attempt.round_number,
        newly_compacted_message_count=attempt.newly_compacted_message_count,
        total_compacted_message_count=attempt.total_compacted_message_count,
        kept_message_count=attempt.kept_message_count,
        dropped_message_count=attempt.dropped_message_count,
        read_file_count=len(attempt.read_files),
        modified_file_count=len(attempt.modified_files),
        first_kept_message_id=attempt.first_kept_message_id,
        previous_compaction_entry_id=attempt.previous_compaction_entry_id,
        compaction_entry_id=attempt.compaction_entry_id,
        summary_chars=attempt.summary_chars,
        before_estimated_tokens=attempt.before_estimated_tokens,
        after_estimated_tokens=attempt.after_estimated_tokens,
        rolling=attempt.rolling,
        rejected_reason=attempt.rejected_reason,
        error_type=attempt.error_type,
        model=attempt.model,
        input_tokens=attempt.input_tokens,
        output_tokens=attempt.output_tokens,
        cached_tokens=attempt.cached_tokens,
        summary_text=attempt.summary,
        updated_context_budget=updated_budget,
        updated_base_token_units=attempt.base_token_units,
    )


async def run_turn(
    role: RoleProfile,
    messages: Sequence[ContextMessage],
    *,
    model: Model,
    memories: Sequence[Memory] = (),
    overflow_memories: Sequence[Memory] = (),
    recalled_memories: Sequence[Memory] = (),
    inline_notices: Sequence[InlineUserNotice] = (),
    ephemeral_user_images: Sequence[tuple[str, tuple[ImageAttachment, ...]]] = (),
    prepare_context: Callable[[ModelInput, asyncio.Event], Awaitable[ModelInput]]
    | None = None,
    active_memory_total: int | None = None,
    expired_note_count: int = 0,
    memory_store: MemoryStore | None = None,
    today_local: str | None = None,
    consolidate_overflow_threshold: int = 30,
    entry_ids_by_message_id: Mapping[str, str] | None = None,
    stop: asyncio.Event | None = None,
    run_id: str | None = None,
    tools: tuple[Tool, ...] = (),
    policy: RunPermissionPolicy | None = None,
    approval_gate: ApprovalGate | None = None,
    initial_tainted: bool = False,
    initial_local_tainted: bool = False,
    initial_search_result_urls: frozenset[str] = frozenset(),
    max_model_requests: int | None = None,
    has_steering: Callable[[], bool] | None = None,
    consume_steering: Callable[[], Sequence[UserMessage]] | None = None,
    already_pruned_ids: frozenset[str] = frozenset(),
    pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
    compaction_policy: CompactionPolicy = CompactionPolicy(),
    allow_usage_anchor: bool = True,
    initial_compaction: CompactionState | None = None,
    on_context: Callable[[ContextPrepared], None] | None = None,
    on_pruned: Callable[[tuple[str, ...], int], None] | None = None,
    on_persist_compaction: Callable[[CompactionAttempt], str | None] | None = None,
    on_compaction: Callable[[CompactionRecorded], None] | None = None,
    on_memory_flush: Callable[[MemoryFlushRecorded], None] | None = None,
    on_overflow_consolidation: Callable[
        [MemoryStore, Model, asyncio.Event, str], Awaitable[None]
    ]
    | None = None,
    on_context_budget_updated: Callable[[ContextBudget, int], None] | None = None,
    on_refresh_memories: Callable[[], tuple[Sequence[Memory], Sequence[Memory]]]
    | None = None,
) -> AsyncGenerator[AgentEvent]:
    """组装模型请求并托管两层上下文治理与记忆冲刷，可选发出边界事实并透传运行循环事件。"""
    resolved_run_id = run_id or uuid4().hex
    resolved_stop = stop if stop is not None else asyncio.Event()
    resolved_policy = (
        policy
        if policy is not None
        else default_permission_policy(
            tools,
            user_provided_urls=extract_user_urls(_latest_user_text(messages) or ""),
        )
    )
    started_at = utc_now_iso()
    started_perf = perf_counter()

    current_inputs = _assemble_context_inputs(
        role,
        memories=memories,
        overflow_memories=overflow_memories,
        recalled_memories=recalled_memories,
        inline_notices=inline_notices,
        active_memory_total=active_memory_total,
        tools=tools,
        policy=resolved_policy,
    )

    def handle_flush_result(
        trigger: CompactionTrigger,
        round_number: int | None,
        result: MemoryFlushResult,
    ) -> None:
        """转发记忆冲刷边界事实给外部观察回调。"""
        if on_memory_flush is not None:
            on_memory_flush(
                _translate_flush_fact(resolved_run_id, trigger, round_number, result)
            )

    def handle_budget_rebased(snapshot: BudgetRebaseSnapshot) -> None:
        """在轮间仅执行 Layer 1 裁剪时同步重算并下发最新上下文预算。"""
        if on_context_budget_updated is None:
            return
        updated_budget = _build_budget_from_stats(
            current_inputs,
            snapshot.updated_messages,
            base_token_units=snapshot.base_token_units,
            total_dropped_message_count=snapshot.total_dropped_message_count,
            total_compacted_message_count=snapshot.total_compacted_message_count,
            pruned_tool_result_count=snapshot.pruned_tool_result_count,
            pruned_chars=snapshot.pruned_chars,
            summary_chars=snapshot.summary_chars,
        )
        on_context_budget_updated(updated_budget, snapshot.base_token_units)

    def handle_compaction_attempt(attempt: CompactionAttempt) -> None:
        """转发压缩尝试事实给外部观察回调。"""
        if on_compaction is not None:
            on_compaction(
                _translate_compaction_fact(resolved_run_id, current_inputs, attempt)
            )

    def refresh_instructions() -> str:
        """在压缩后基于最新记忆快照重建系统指令并同步更新当前上下文基线统计。"""
        nonlocal current_inputs
        assert on_refresh_memories is not None
        next_memories, next_overflow = on_refresh_memories()
        refreshed_inputs = _assemble_context_inputs(
            role,
            memories=next_memories,
            overflow_memories=next_overflow,
            recalled_memories=recalled_memories,
            inline_notices=inline_notices,
            active_memory_total=active_memory_total,
            tools=tools,
            policy=resolved_policy,
        )
        current_inputs = refreshed_inputs
        return refreshed_inputs.instructions

    before_compaction = (
        make_pre_compaction_memory_hook(
            memory_store=memory_store,
            today_local=today_local,
            consolidate_overflow_threshold=consolidate_overflow_threshold,
            entry_ids_by_message_id=entry_ids_by_message_id,
            on_flush_recorded=handle_flush_result,
            on_overflow_consolidation=on_overflow_consolidation,
        )
        if memory_store is not None
        else None
    )

    governor = ContextGovernor(
        already_pruned_ids=already_pruned_ids,
        pruning_policy=pruning_policy,
        compaction_policy=compaction_policy,
        allow_usage_anchor=allow_usage_anchor,
        initial_compaction=initial_compaction,
        prompt_base_token_units=current_inputs.prompt_base_token_units,
        on_pruned=on_pruned,
        on_compaction=on_persist_compaction,
        on_compaction_recorded=handle_compaction_attempt,
        on_budget_updated=handle_budget_rebased,
        before_compaction=before_compaction,
        on_refresh_instructions=(
            refresh_instructions if on_refresh_memories is not None else None
        ),
    )
    initial = governor.prepare_initial_context(
        current_inputs.instructions,
        model_history(messages),
        recalled_memories=current_inputs.recalled_section,
        inline_notices=inline_notices,
        ephemeral_user_images=ephemeral_user_images,
    )
    context = initial.context
    pruned = initial.pruning

    if on_context is not None:
        budget = _build_budget_from_stats(
            current_inputs,
            context.messages,
            base_token_units=initial.base_token_units,
            total_dropped_message_count=0,
            total_compacted_message_count=initial.compacted_message_count,
            pruned_tool_result_count=pruned.pruned_tool_result_count,
            pruned_chars=pruned.pruned_chars,
            summary_chars=initial.summary_chars,
        )
        elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
        on_context(
            ContextPrepared(
                run_id=resolved_run_id,
                started_at=started_at,
                ended_at=advance_utc_iso(started_at, elapsed_ms),
                elapsed_ms=elapsed_ms,
                message_ids=tuple(message.message_id for message in context.messages),
                memory_ids=current_inputs.injected_memory_ids,
                context_budget=budget,
                instructions=current_inputs.instructions,
                latest_user_text=_latest_user_text(messages),
                base_token_units=initial.base_token_units,
                newly_pruned_tool_result_ids=pruned.newly_pruned_ids,
                attributes={
                    "raw_estimated_tokens": pruned.before_estimated_tokens,
                    "before_estimated_tokens": pruned.after_replayed_estimated_tokens,
                    "after_estimated_tokens": pruned.after_estimated_tokens,
                    "delta_tokens": (
                        pruned.after_estimated_tokens
                        - pruned.after_replayed_estimated_tokens
                    ),
                    "effective_trigger_tokens": pruned.effective_trigger_tokens,
                    "trigger_source": pruned.trigger_source,
                    "high_watermark_tokens": pruned.high_watermark_tokens,
                    "low_watermark_tokens": pruned.low_watermark_tokens,
                    "replayed_pruned_count": pruned.already_pruned_count,
                    "newly_pruned_count": len(pruned.newly_pruned_ids),
                    "newly_pruned_chars": pruned.newly_pruned_chars,
                    "core_memory_count": len(current_inputs.core_memories),
                    "recalled_memory_count": len(current_inputs.recalled_tuple),
                    "overflow_memory_count": len(current_inputs.effective_overflow),
                    "active_memory_total": current_inputs.resolved_active_total,
                    "expired_note_count": expired_note_count,
                },
            )
        )

    async with aclosing(
        run_agent_loop(
            context,
            model,
            resolved_run_id,
            resolved_stop,
            tools,
            compactor=governor,
            policy=resolved_policy,
            approval_gate=approval_gate,
            initial_tainted=initial_tainted,
            initial_local_tainted=initial_local_tainted,
            initial_search_result_urls=initial_search_result_urls,
            max_model_requests=max_model_requests,
            has_steering=has_steering,
            consume_steering=consume_steering,
            prepare_context=prepare_context,
        )
    ) as events:
        async for event in events:
            yield event


async def run_observed_turn(
    role: RoleProfile,
    messages: Sequence[ContextMessage],
    *,
    model: Model,
    memories: Sequence[Memory] = (),
    overflow_memories: Sequence[Memory] = (),
    recalled_memories: Sequence[Memory] = (),
    inline_notices: Sequence[InlineUserNotice] = (),
    ephemeral_user_images: Sequence[tuple[str, tuple[ImageAttachment, ...]]] = (),
    prepare_context: Callable[[ModelInput, asyncio.Event], Awaitable[ModelInput]]
    | None = None,
    active_memory_total: int | None = None,
    expired_note_count: int = 0,
    memory_store: MemoryStore | None = None,
    today_local: str | None = None,
    consolidate_overflow_threshold: int = 30,
    entry_ids_by_message_id: Mapping[str, str] | None = None,
    stop: asyncio.Event | None = None,
    run_id: str | None = None,
    tools: tuple[Tool, ...] = (),
    policy: RunPermissionPolicy | None = None,
    approval_gate: ApprovalGate | None = None,
    initial_tainted: bool = False,
    initial_local_tainted: bool = False,
    initial_search_result_urls: frozenset[str] = frozenset(),
    max_model_requests: int | None = None,
    has_steering: Callable[[], bool] | None = None,
    consume_steering: Callable[[], Sequence[UserMessage]] | None = None,
    already_pruned_ids: frozenset[str] = frozenset(),
    pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
    compaction_policy: CompactionPolicy = CompactionPolicy(),
    allow_usage_anchor: bool = True,
    initial_compaction: CompactionState | None = None,
    role_id: str | None = None,
    conversation_id: str | None = None,
    trigger: RunTrigger = "direct",
    capture: TraceCaptureConfig | None = None,
    on_event: Callable[[AgentEvent], None] | None = None,
    on_refresh_memories: Callable[[], tuple[Sequence[Memory], Sequence[Memory]]]
    | None = None,
) -> RunTrace:
    """装配 TraceObserver 执行单次运行，透传事件回调并返回完整 RunTrace。"""
    resolved_run_id = run_id or uuid4().hex
    observer = TraceObserver(
        resolved_run_id,
        role_id=role_id,
        conversation_id=conversation_id,
        trigger=trigger,
        capture=capture,
    )
    terminal: AgentEndEvent | None = None
    with run_subagent_trace_scope(observer.on_subagent, capture=capture):
        async with aclosing(
            run_turn(
                role,
                messages,
                model=model,
                memories=memories,
                overflow_memories=overflow_memories,
                recalled_memories=recalled_memories,
                inline_notices=inline_notices,
                ephemeral_user_images=ephemeral_user_images,
                prepare_context=prepare_context,
                active_memory_total=active_memory_total,
                expired_note_count=expired_note_count,
                memory_store=memory_store,
                today_local=today_local,
                consolidate_overflow_threshold=consolidate_overflow_threshold,
                entry_ids_by_message_id=entry_ids_by_message_id,
                stop=stop,
                run_id=resolved_run_id,
                tools=tools,
                policy=policy,
                approval_gate=approval_gate,
                initial_tainted=initial_tainted,
                initial_local_tainted=initial_local_tainted,
                initial_search_result_urls=initial_search_result_urls,
                max_model_requests=max_model_requests,
                has_steering=has_steering,
                consume_steering=consume_steering,
                already_pruned_ids=already_pruned_ids,
                pruning_policy=pruning_policy,
                compaction_policy=compaction_policy,
                allow_usage_anchor=allow_usage_anchor,
                initial_compaction=initial_compaction,
                on_context=observer.on_context,
                on_compaction=observer.on_compaction,
                on_memory_flush=observer.on_memory_flush,
                on_context_budget_updated=observer.rebase_context_budget,
                on_refresh_memories=on_refresh_memories,
            )
        ) as events:
            async for event in events:
                observer.on_event(event)
                if on_event is not None:
                    on_event(event)
                if isinstance(event, AgentEndEvent):
                    terminal = event

    status: RunStatus = terminal.status if terminal is not None else "error"
    return observer.finalize(status)
