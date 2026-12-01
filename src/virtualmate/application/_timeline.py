"""提供统一会话时间线的运行时窗口投影与中断/失败恢复动作判定。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from virtualmate.agent import CompactionState
from virtualmate.conversations import (
    CompactionEntry,
    ConversationEntry,
    MemoryUpdatedEntry,
    MessageEntry,
    PersonaChangedField,
    PersonaUpdatedEntry,
    ToolResultPrunedEntry,
)
from virtualmate.messages import (
    AssistantMessage,
    Message,
    ToolResultMessage,
    UserMessage,
)

type Recovery = Literal["continue", "retry"]

_PERSONA_FIELD_ORDER: tuple[PersonaChangedField, ...] = (
    "name",
    "soul",
    "relationship",
    "example_dialogue",
)


@dataclass(frozen=True)
class _TimelinePersonaUpdate:
    """汇总当前活跃窗口内最新的人设过渡边界及已锚定的首条用户消息标识。"""

    changed_fields: tuple[PersonaChangedField, ...]
    name: str
    relationship: str | None = None
    target_message_id: str | None = None


@dataclass(frozen=True)
class _TimelineMemoryUpdateGroup:
    """汇总锚定到同一目标用户消息的一组活跃窗口记忆变更记录。"""

    entries: tuple[MemoryUpdatedEntry, ...]
    target_message_id: str | None = None


@dataclass(frozen=True)
class _RuntimeTimelineProjection:
    """从完整会话时间线投影出的运行时活跃历史、裁剪集合、摘要状态、过渡提醒与用量锚点可用性。"""

    full_history: tuple[Message, ...]
    active_history: tuple[Message, ...]
    already_pruned_ids: frozenset[str]
    allow_usage_anchor: bool
    initial_compaction: CompactionState | None = None
    persona_update: _TimelinePersonaUpdate | None = None
    memory_updates: tuple[_TimelineMemoryUpdateGroup, ...] = ()


def _project_runtime_timeline(
    timeline: Sequence[ConversationEntry],
) -> _RuntimeTimelineProjection:
    """将统一会话记录时间线投影为无损恢复全集与从最新压缩点起步的活跃模型窗口。"""
    message_entries = tuple(
        entry for entry in timeline if isinstance(entry, MessageEntry)
    )
    full_history = tuple(entry.message for entry in message_entries)

    compaction_entries = [
        entry for entry in timeline if isinstance(entry, CompactionEntry)
    ]
    latest_compaction = (
        max(compaction_entries, key=lambda entry: entry.position)
        if compaction_entries
        else None
    )

    if latest_compaction is not None:
        cut_index = next(
            (
                index
                for index, entry in enumerate(message_entries)
                if entry.message.message_id == latest_compaction.first_kept_message_id
            ),
            None,
        )
        if cut_index is not None:
            active_entries = message_entries[cut_index:]
            compacted_count = cut_index
        else:
            active_entries = tuple(
                entry
                for entry in message_entries
                if entry.position > latest_compaction.position
            )
            compacted_count = len(message_entries) - len(active_entries)
        active_history = tuple(entry.message for entry in active_entries)
        initial_compaction: CompactionState | None = CompactionState(
            summary=latest_compaction.summary,
            entry_id=latest_compaction.entry_id,
            compacted_message_count=compacted_count,
            read_files=latest_compaction.read_files,
            modified_files=latest_compaction.modified_files,
        )
    else:
        active_entries = message_entries
        active_history = full_history
        initial_compaction = None

    active_ids = {msg.message_id for msg in active_history}
    already_pruned_ids = frozenset(
        message_id
        for entry in timeline
        if isinstance(entry, ToolResultPrunedEntry)
        for message_id in entry.target_message_ids
        if message_id in active_ids
    )

    latest_transform_pos = max(
        (
            entry.position
            for entry in timeline
            if isinstance(
                entry,
                (
                    ToolResultPrunedEntry,
                    CompactionEntry,
                    PersonaUpdatedEntry,
                    MemoryUpdatedEntry,
                ),
            )
        ),
        default=0,
    )
    allow_usage_anchor = latest_transform_pos == 0 or any(
        entry.position > latest_transform_pos
        and isinstance(entry.message, AssistantMessage)
        and entry.message.usage is not None
        and entry.message.usage.input_tokens > 0
        for entry in message_entries
    )

    first_active_pos = active_entries[0].position if active_entries else None
    persona_update: _TimelinePersonaUpdate | None = None
    memory_updates: tuple[_TimelineMemoryUpdateGroup, ...] = ()
    if first_active_pos is not None:
        active_persona_entries = [
            entry
            for entry in timeline
            if isinstance(entry, PersonaUpdatedEntry)
            and entry.position > first_active_pos
        ]
        if active_persona_entries:
            latest_persona = max(
                active_persona_entries, key=lambda entry: entry.position
            )
            last_msg_before_latest = max(
                (
                    entry.position
                    for entry in active_entries
                    if entry.position < latest_persona.position
                ),
                default=first_active_pos,
            )
            merged_fields_set: set[PersonaChangedField] = set()
            for entry in active_persona_entries:
                if entry.position > last_msg_before_latest:
                    merged_fields_set.update(entry.changed_fields)
            merged_fields = tuple(
                field for field in _PERSONA_FIELD_ORDER if field in merged_fields_set
            )
            first_user_after = next(
                (
                    entry
                    for entry in active_entries
                    if entry.position > latest_persona.position
                    and isinstance(entry.message, UserMessage)
                ),
                None,
            )
            persona_update = _TimelinePersonaUpdate(
                changed_fields=merged_fields,
                name=latest_persona.name,
                relationship=latest_persona.relationship,
                target_message_id=(
                    first_user_after.message.message_id
                    if first_user_after is not None
                    else None
                ),
            )

        active_memory_entries = sorted(
            (
                entry
                for entry in timeline
                if isinstance(entry, MemoryUpdatedEntry)
                and entry.position > first_active_pos
            ),
            key=lambda entry: entry.position,
        )
        if active_memory_entries:
            grouped_memory_entries: dict[str | None, list[MemoryUpdatedEntry]] = {}
            for mem_entry in active_memory_entries:
                first_user_after = next(
                    (
                        msg_entry
                        for msg_entry in active_entries
                        if msg_entry.position > mem_entry.position
                        and isinstance(msg_entry.message, UserMessage)
                    ),
                    None,
                )
                target_id = (
                    first_user_after.message.message_id
                    if first_user_after is not None
                    else None
                )
                grouped_memory_entries.setdefault(target_id, []).append(mem_entry)
            ordered_groups: list[_TimelineMemoryUpdateGroup] = [
                _TimelineMemoryUpdateGroup(
                    entries=tuple(group_entries),
                    target_message_id=target_id,
                )
                for target_id, group_entries in grouped_memory_entries.items()
                if target_id is not None
            ]
            if None in grouped_memory_entries:
                ordered_groups.append(
                    _TimelineMemoryUpdateGroup(
                        entries=tuple(grouped_memory_entries[None]),
                        target_message_id=None,
                    )
                )
            memory_updates = tuple(ordered_groups)

    return _RuntimeTimelineProjection(
        full_history=full_history,
        active_history=active_history,
        already_pruned_ids=already_pruned_ids,
        allow_usage_anchor=allow_usage_anchor,
        initial_compaction=initial_compaction,
        persona_update=persona_update,
        memory_updates=memory_updates,
    )


def recovery_for(message: Message | None) -> Recovery | None:
    """从历史末尾判断重试原输入，还是使用已有助手内容或工具结果继续。"""
    if isinstance(message, UserMessage):
        return "retry"
    if isinstance(message, ToolResultMessage):
        return "continue"
    if isinstance(message, AssistantMessage) and message.finish_reason in (
        "interrupted",
        "error",
        "length",
        "content_filter",
        "tool_calls",
    ):
        return "continue"
    return None
