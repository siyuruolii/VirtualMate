"""提供统一会话时间线的运行时窗口投影与中断/失败恢复动作判定。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from virtualmate.agent import (
    CompactionState,
    SystemEventNoticeItem,
    check_url_ssrf_precheck,
    format_system_events_section,
)
from virtualmate.conversations import (
    CompactionEntry,
    ConversationEntry,
    MemoryUpdatedEntry,
    MessageEntry,
    PersonaChangedField,
    PersonaUpdatedEntry,
    SystemEventEntry,
    ToolResultPrunedEntry,
)
from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    Message,
    SystemEventMessage,
    TextContent,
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

    full_history: tuple[ContextMessage, ...]
    active_history: tuple[ContextMessage, ...]
    already_pruned_ids: frozenset[str]
    allow_usage_anchor: bool
    initial_compaction: CompactionState | None = None
    persona_update: _TimelinePersonaUpdate | None = None
    memory_updates: tuple[_TimelineMemoryUpdateGroup, ...] = ()


def _parse_system_event_payload(payload_json: str) -> dict[str, object]:
    """安全解析系统事件载荷 JSON，非对象或损坏时返回空字典。"""
    try:
        parsed = json.loads(payload_json)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _payload_str(payload: dict[str, object], key: str) -> str | None:
    """读取系统事件载荷中的非空字符串字段。"""
    value = payload.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _payload_int(payload: dict[str, object], key: str) -> int | None:
    """读取系统事件载荷中的整数字段（排除布尔值）。"""
    value = payload.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _project_system_event_message(entry: SystemEventEntry) -> SystemEventMessage:
    """将已持久化的系统事件时间线条目投影为模型上下文可读的 SystemEventMessage。"""
    notice_items: list[SystemEventNoticeItem] = []
    sources: list[str] = []
    seen_sources: set[str] = set()
    local_tainted = entry.effective_trust == "workspace"
    result_urls: list[str] = []
    seen_urls: set[str] = set()
    for item in entry.events:
        if item.source not in seen_sources:
            seen_sources.add(item.source)
            sources.append(item.source)
        if item.trust == "workspace":
            local_tainted = True
        payload = _parse_system_event_payload(item.payload_json)
        if payload.get("local_tainted") is True:
            local_tainted = True
        raw_urls = payload.get("result_urls")
        if isinstance(raw_urls, list):
            for raw_url in raw_urls:
                if isinstance(raw_url, str):
                    normalized_url, ssrf_error = check_url_ssrf_precheck(raw_url)
                    if (
                        ssrf_error is None
                        and normalized_url is not None
                        and normalized_url not in seen_urls
                    ):
                        seen_urls.add(normalized_url)
                        result_urls.append(normalized_url)
        raw_tail = payload.get("output_tail")
        output_tail = raw_tail if isinstance(raw_tail, str) else ""
        task_id = item.task_id or _payload_str(payload, "task_id")
        notice_items.append(
            SystemEventNoticeItem(
                source=item.source,
                kind=item.kind,
                trust=item.trust,
                summary=item.summary,
                task_id=task_id,
                output_tail=output_tail,
                output_truncated=bool(payload.get("output_truncated", False)),
                exit_code=_payload_int(payload, "exit_code"),
                status=_payload_str(payload, "status"),
                error_message=_payload_str(payload, "error_message"),
                payload_summary=_payload_str(payload, "payload_summary"),
            )
        )
    formatted = format_system_events_section(notice_items, entry.effective_trust) or ""
    return SystemEventMessage(
        message_id=entry.entry_id,
        content=(TextContent(text=formatted),),
        trust=entry.effective_trust,
        sources=tuple(sources),
        local_tainted=local_tainted,
        result_urls=tuple(result_urls),
    )


def _project_runtime_timeline(
    timeline: Sequence[ConversationEntry],
) -> _RuntimeTimelineProjection:
    """将统一会话记录时间线投影为无损恢复全集与从最新压缩点起步的活跃模型窗口。"""
    projected_entries: list[tuple[MessageEntry | SystemEventEntry, ContextMessage]] = []
    for entry in timeline:
        if isinstance(entry, MessageEntry):
            projected_entries.append((entry, entry.message))
        elif isinstance(entry, SystemEventEntry):
            projected_entries.append((entry, _project_system_event_message(entry)))
    projected_tuple = tuple(projected_entries)
    full_history = tuple(msg for _, msg in projected_tuple)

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
                for index, (_, msg) in enumerate(projected_tuple)
                if msg.message_id == latest_compaction.first_kept_message_id
            ),
            None,
        )
        if cut_index is not None:
            active_pairs = projected_tuple[cut_index:]
            compacted_count = cut_index
        else:
            active_pairs = tuple(
                pair
                for pair in projected_tuple
                if pair[0].position > latest_compaction.position
            )
            compacted_count = len(projected_tuple) - len(active_pairs)
        active_history = tuple(msg for _, msg in active_pairs)
        initial_compaction: CompactionState | None = CompactionState(
            summary=latest_compaction.summary,
            entry_id=latest_compaction.entry_id,
            compacted_message_count=compacted_count,
            read_files=latest_compaction.read_files,
            modified_files=latest_compaction.modified_files,
        )
    else:
        active_pairs = projected_tuple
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
        and isinstance(msg, AssistantMessage)
        and msg.usage is not None
        and msg.usage.input_tokens > 0
        for entry, msg in projected_tuple
    )

    first_active_pos = active_pairs[0][0].position if active_pairs else None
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
                    for entry, _ in active_pairs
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
            first_stimulus_after = next(
                (
                    msg
                    for entry, msg in active_pairs
                    if entry.position > latest_persona.position
                    and isinstance(msg, (UserMessage, SystemEventMessage))
                ),
                None,
            )
            persona_update = _TimelinePersonaUpdate(
                changed_fields=merged_fields,
                name=latest_persona.name,
                relationship=latest_persona.relationship,
                target_message_id=(
                    first_stimulus_after.message_id
                    if first_stimulus_after is not None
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
                first_stimulus_after = next(
                    (
                        msg
                        for entry, msg in active_pairs
                        if entry.position > mem_entry.position
                        and isinstance(msg, (UserMessage, SystemEventMessage))
                    ),
                    None,
                )
                target_id = (
                    first_stimulus_after.message_id
                    if first_stimulus_after is not None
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


def recovery_for_timeline(timeline: Sequence[ConversationEntry]) -> Recovery | None:
    """从完整会话时间线末尾的可见消息或系统事件条目推断恢复动作。"""
    latest_entry: MessageEntry | SystemEventEntry | None = None
    latest_key: tuple[int, int] | None = None
    for index, entry in enumerate(timeline):
        if not isinstance(entry, (MessageEntry, SystemEventEntry)):
            continue
        key = (entry.position, index)
        if latest_key is None or key > latest_key:
            latest_key = key
            latest_entry = entry
    if latest_entry is None:
        return None
    if isinstance(latest_entry, SystemEventEntry):
        return "retry"
    return recovery_for(latest_entry.message)
