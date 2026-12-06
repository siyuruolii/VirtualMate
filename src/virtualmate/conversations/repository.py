"""持久化每个角色的单一对话与统一只增会话记录流，提供用户历史和完整时间线双视图。"""

import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import TypeGuard
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from virtualmate.messages import (
    AssistantMessage,
    ImageContent,
    Message,
    TextContent,
    ToolCallContent,
    UserMessage,
    message_text,
)
from virtualmate.storage import build_fts_query, tokenize_for_fts

from .conversation import Conversation
from .entry import (
    CompactionEntry,
    CompactionEntryTrigger,
    ConversationEntry,
    ConversationPreview,
    HistorySearchHit,
    MemoryUpdateAction,
    MemoryUpdateCategory,
    MemoryUpdatedEntry,
    MessageEntry,
    PersonaChangedField,
    PersonaUpdatedEntry,
    SystemEventEntry,
    SystemEventItem,
    SystemEventTrust,
    ToolResultPrunedEntry,
)

message_adapter = TypeAdapter[Message](Message)

_COMPACTION_PAYLOAD_KEYS = frozenset(
    {
        "summary",
        "first_kept_message_id",
        "compacted_message_count",
        "previous_compaction_entry_id",
        "trigger",
        "tokens_before",
        "tokens_after",
        "read_files",
        "modified_files",
    }
)
_PERSONA_UPDATED_PAYLOAD_KEYS = frozenset({"changed_fields", "name", "relationship"})
_MEMORY_UPDATED_PAYLOAD_KEYS = frozenset(
    {"action", "memory_id", "category", "text", "pinned", "expires_at"}
)
_SYSTEM_EVENT_PAYLOAD_KEYS = frozenset({"events", "effective_trust"})
_PERSONA_FIELD_ORDER: tuple[PersonaChangedField, ...] = (
    "name",
    "soul",
    "relationship",
    "example_dialogue",
)


def _is_strict_int(value: object) -> TypeGuard[int]:
    """判断值是否为严格整数，排除布尔子类实例。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_compaction_trigger(value: object) -> CompactionEntryTrigger:
    """校验并返回合法的摘要压缩触发类型枚举值。"""
    if value == "watermark":
        return "watermark"
    if value == "inter_round":
        return "inter_round"
    if value == "overflow":
        return "overflow"
    raise ValueError(f"不支持的摘要压缩触发类型：{value!r}。")


def _deduplicate_non_blank_strings(
    items: Sequence[str], *, collection_error: str, item_error: str
) -> tuple[str, ...]:
    """拒绝裸字符串或字节串，校验非空白字符串并去重保序返回元组。"""
    if isinstance(items, (str, bytes)):
        raise ValueError(collection_error)
    deduplicated: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(item_error)
        if item not in seen:
            seen.add(item)
            deduplicated.append(item)
    return tuple(deduplicated)


def _deserialize_compaction_entry(row: sqlite3.Row) -> CompactionEntry:
    """校验摘要压缩记录载荷并反序列化为 CompactionEntry 模型。"""
    payload = json.loads(row["payload"])
    if not isinstance(payload, dict) or set(payload.keys()) != _COMPACTION_PAYLOAD_KEYS:
        raise ValueError("摘要压缩记录载荷格式无效。")
    summary = payload["summary"]
    first_kept_message_id = payload["first_kept_message_id"]
    compacted_message_count = payload["compacted_message_count"]
    previous_compaction_entry_id = payload["previous_compaction_entry_id"]
    trigger = _parse_compaction_trigger(payload["trigger"])
    tokens_before = payload["tokens_before"]
    tokens_after = payload["tokens_after"]
    read_files = payload["read_files"]
    modified_files = payload["modified_files"]
    if (
        not isinstance(summary, str)
        or not isinstance(first_kept_message_id, str)
        or not _is_strict_int(compacted_message_count)
        or (
            previous_compaction_entry_id is not None
            and not isinstance(previous_compaction_entry_id, str)
        )
        or not _is_strict_int(tokens_before)
        or not _is_strict_int(tokens_after)
        or not isinstance(read_files, list)
        or not all(isinstance(item, str) for item in read_files)
        or not isinstance(modified_files, list)
        or not all(isinstance(item, str) for item in modified_files)
    ):
        raise ValueError("摘要压缩记录字段类型无效。")
    return CompactionEntry(
        entry_id=row["entry_id"],
        conversation_id=row["conversation_id"],
        position=row["position"],
        created_at=row["created_at"],
        summary=summary,
        first_kept_message_id=first_kept_message_id,
        compacted_message_count=compacted_message_count,
        previous_compaction_entry_id=previous_compaction_entry_id,
        trigger=trigger,
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        read_files=tuple(read_files),
        modified_files=tuple(modified_files),
    )


def _message_search_text(message: Message) -> str:
    """仅提取用户和助手消息的文本内容并转为 CJK 友好 FTS5 索引文本，工具结果返回空串。"""
    if isinstance(message, (UserMessage, AssistantMessage)):
        text = message_text(message).strip()
        return tokenize_for_fts(text) if text else ""
    return ""


_EN_EXCERPT_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "so",
        "that",
        "the",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "who",
        "why",
        "with",
        "you",
        "your",
    }
)
_ZH_EXCERPT_STOPWORDS = frozenset("的了呢吗吧啊呀这那我你他她是在有和与")


def _truncate_excerpt(text: str, *, max_chars: int = 400) -> str:
    """将单条历史消息摘录截断至指定字符上限。"""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[: max_chars - 3]}..."


def _extract_excerpt_terms(query: str) -> tuple[str, ...]:
    """从查询串中提取用于定位命中窗口的实词片段，过滤高频停用词。"""
    normalized = unicodedata.normalize("NFKC", query).strip()
    raw_tokens = re.findall(
        r"[A-Za-z0-9_@.-]+|[\u3400-\u9fff\uf900-\ufaff]+", normalized
    )
    meaningful: list[str] = []
    seen: set[str] = set()
    for token in raw_tokens:
        if token.isascii():
            cleaned = token.strip("._-")
            if len(cleaned) < 2 or cleaned.lower() in _EN_EXCERPT_STOPWORDS:
                continue
            candidates: tuple[str, ...] = (cleaned,)
        else:
            candidates = tuple(
                part
                for part in re.split(
                    f"[{re.escape(''.join(_ZH_EXCERPT_STOPWORDS))}]+", token
                )
                if len(part) >= 2 or (len(part) == 1 and len(raw_tokens) == 1)
            )
        for item in candidates:
            key = item.casefold()
            if key not in seen:
                seen.add(key)
                meaningful.append(item)
    if meaningful:
        return tuple(meaningful)
    fallback: list[str] = []
    for token in raw_tokens:
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            fallback.append(token)
    return tuple(fallback)


def _centered_excerpt(text: str, terms: Sequence[str], *, max_chars: int = 600) -> str:
    """围绕查询词出现簇居中截取不超过 max_chars 的命中消息摘录。"""
    cleaned = text.strip()
    if len(cleaned) <= max_chars or not terms:
        return _truncate_excerpt(cleaned, max_chars=max_chars)

    hits: list[tuple[int, int, str]] = []
    for term in terms:
        for match in re.finditer(re.escape(term), cleaned, re.IGNORECASE):
            hits.append((match.start(), match.end(), term.casefold()))
    if not hits:
        return _truncate_excerpt(cleaned, max_chars=max_chars)

    hits.sort(key=lambda item: (item[0], item[1]))
    usable = max(32, max_chars - 6)
    best_center = (hits[0][0] + hits[0][1]) // 2
    best_score = (-1, -1, 0)
    for start, end, _ in hits:
        center = (start + end) // 2
        w_start = max(0, center - usable // 2)
        w_end = min(len(cleaned), w_start + usable)
        w_start = max(0, w_end - usable)
        distinct: set[str] = set()
        total = 0
        for h_start, h_end, h_key in hits:
            if h_end > w_start and h_start < w_end:
                distinct.add(h_key)
                total += 1
        score = (len(distinct), total, -start)
        if score > best_score:
            best_score = score
            best_center = center

    win_start = max(0, best_center - max_chars // 2)
    win_end = min(len(cleaned), win_start + max_chars)
    win_start = max(0, win_end - max_chars)

    if win_start == 0:
        return f"{cleaned[: max_chars - 3]}..."
    if win_end >= len(cleaned):
        start_idx = max(0, len(cleaned) - (max_chars - 3))
        return f"...{cleaned[start_idx:]}"
    body_budget = max(1, max_chars - 6)
    body_start = max(0, best_center - body_budget // 2)
    body_end = min(len(cleaned), body_start + body_budget)
    body_start = max(0, body_end - body_budget)
    return f"...{cleaned[body_start:body_end]}..."


def _extract_preview_text(message: Message) -> str | None:
    """从用户或助手消息中提取折叠空白并截断至 80 字的会话摘要，纯图片或纯工具调用返回占位文案。"""
    if not isinstance(message, (UserMessage, AssistantMessage)):
        return None
    raw = " ".join(
        block.text for block in message.content if isinstance(block, TextContent)
    )
    collapsed = " ".join(raw.split())
    if collapsed:
        if len(collapsed) > 80:
            return f"{collapsed[:79]}…"
        return collapsed
    if any(isinstance(block, ImageContent) for block in message.content):
        return "[图片]"
    if any(isinstance(block, ToolCallContent) for block in message.content):
        return "[工具调用]"
    return None


def _collect_attachment_filenames(rows: Iterable[sqlite3.Row]) -> set[str]:
    """从用户消息载荷行中安全提取所有被引用的托管图片附件文件名集合。"""
    filenames: set[str] = set()
    for row in rows:
        try:
            message = message_adapter.validate_json(row["payload"])
        except ValidationError:
            continue
        if isinstance(message, UserMessage):
            for block in message.content:
                if isinstance(block, ImageContent):
                    filenames.add(block.filename)
    return filenames


def _parse_persona_changed_fields(
    raw: object, *, reject_bare_string: bool = False
) -> tuple[PersonaChangedField, ...]:
    """校验并按固定字段顺序去重归一化角色人设变更字段元组。"""
    if reject_bare_string and isinstance(raw, (str, bytes)):
        raise ValueError("角色人设变更字段集合不能是单个字符串。")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("角色人设变更字段集合必须是非空列表或元组。")
    seen: set[PersonaChangedField] = set()
    for item in raw:
        if item == "name":
            seen.add("name")
        elif item == "soul":
            seen.add("soul")
        elif item == "relationship":
            seen.add("relationship")
        elif item == "example_dialogue":
            seen.add("example_dialogue")
        else:
            raise ValueError(f"不支持的角色人设变更字段：{item!r}。")
    ordered = tuple(field for field in _PERSONA_FIELD_ORDER if field in seen)
    if not ordered:
        raise ValueError("角色人设变更记录至少需要一个变更字段。")
    return ordered


def _deserialize_persona_updated_entry(row: sqlite3.Row) -> PersonaUpdatedEntry:
    """校验人设变更记录载荷并反序列化为 PersonaUpdatedEntry 模型。"""
    payload = json.loads(row["payload"])
    if (
        not isinstance(payload, dict)
        or set(payload.keys()) != _PERSONA_UPDATED_PAYLOAD_KEYS
    ):
        raise ValueError("角色人设变更记录载荷格式无效。")
    raw_changed_fields = payload["changed_fields"]
    if not isinstance(raw_changed_fields, list):
        raise ValueError("角色人设变更记录缺少有效的变更字段列表。")
    changed_fields = _parse_persona_changed_fields(raw_changed_fields)
    name = payload["name"]
    relationship = payload["relationship"]
    if (
        not isinstance(name, str)
        or not name.strip()
        or (
            relationship is not None
            and (not isinstance(relationship, str) or not relationship.strip())
        )
    ):
        raise ValueError("角色人设变更记录字段类型或内容无效。")
    return PersonaUpdatedEntry(
        entry_id=row["entry_id"],
        conversation_id=row["conversation_id"],
        position=row["position"],
        created_at=row["created_at"],
        changed_fields=changed_fields,
        name=name,
        relationship=relationship,
    )


def _parse_memory_update_action(value: object) -> MemoryUpdateAction:
    """校验并返回合法的用户记忆面板变更动作枚举值。"""
    if value == "added":
        return "added"
    if value == "updated":
        return "updated"
    if value == "archived":
        return "archived"
    if value == "restored":
        return "restored"
    if value == "pinned":
        return "pinned"
    if value == "unpinned":
        return "unpinned"
    if value == "deleted":
        return "deleted"
    raise ValueError(f"不支持的记忆变更动作：{value!r}。")


def _parse_memory_update_category(value: object) -> MemoryUpdateCategory:
    """校验并返回合法的记忆分类枚举值。"""
    if value == "preference":
        return "preference"
    if value == "profile":
        return "profile"
    if value == "relationship":
        return "relationship"
    if value == "project":
        return "project"
    if value == "note":
        return "note"
    raise ValueError(f"不支持的记忆分类：{value!r}。")


def _deserialize_memory_updated_entry(row: sqlite3.Row) -> MemoryUpdatedEntry:
    """校验记忆变更记录载荷并反序列化为 MemoryUpdatedEntry 模型。"""
    payload = json.loads(row["payload"])
    if (
        not isinstance(payload, dict)
        or set(payload.keys()) != _MEMORY_UPDATED_PAYLOAD_KEYS
    ):
        raise ValueError("记忆变更记录载荷格式无效。")
    action = _parse_memory_update_action(payload["action"])
    memory_id = payload["memory_id"]
    raw_category = payload["category"]
    category = (
        _parse_memory_update_category(raw_category)
        if raw_category is not None
        else None
    )
    text = payload["text"]
    pinned = payload["pinned"]
    expires_at = payload["expires_at"]
    if (
        not isinstance(memory_id, str)
        or (text is not None and not isinstance(text, str))
        or (pinned is not None and not isinstance(pinned, bool))
        or (expires_at is not None and not isinstance(expires_at, str))
    ):
        raise ValueError("记忆变更记录字段类型无效。")
    return MemoryUpdatedEntry(
        entry_id=row["entry_id"],
        conversation_id=row["conversation_id"],
        position=row["position"],
        created_at=row["created_at"],
        action=action,
        memory_id=memory_id,
        category=category,
        text=text,
        pinned=pinned,
        expires_at=expires_at,
    )


def _parse_system_event_trust(value: object) -> SystemEventTrust:
    """校验并返回合法的系统事件可信度枚举值。"""
    if value == "trusted":
        return "trusted"
    if value == "workspace":
        return "workspace"
    if value == "external":
        return "external"
    raise ValueError(f"不支持的系统事件可信度：{value!r}。")


def _deserialize_system_event_entry(row: sqlite3.Row) -> SystemEventEntry:
    """校验系统事件记录载荷并反序列化为 SystemEventEntry 模型。"""
    payload = json.loads(row["payload"])
    if (
        not isinstance(payload, dict)
        or set(payload.keys()) != _SYSTEM_EVENT_PAYLOAD_KEYS
    ):
        raise ValueError("系统事件记录载荷格式无效。")
    raw_events = payload["events"]
    if not isinstance(raw_events, list) or not raw_events:
        raise ValueError("系统事件记录缺少有效事件列表。")
    events = tuple(SystemEventItem.model_validate(item) for item in raw_events)
    effective_trust = _parse_system_event_trust(payload["effective_trust"])
    return SystemEventEntry(
        entry_id=row["entry_id"],
        conversation_id=row["conversation_id"],
        position=row["position"],
        created_at=row["created_at"],
        events=events,
        effective_trust=effective_trust,
    )


def _deserialize_entry(row: sqlite3.Row) -> ConversationEntry:
    """按记录种类将数据库行反序列化为对应的会话记录项模型。"""
    kind = row["kind"]
    if kind == "message":
        return MessageEntry(
            entry_id=row["entry_id"],
            conversation_id=row["conversation_id"],
            position=row["position"],
            created_at=row["created_at"],
            message=message_adapter.validate_json(row["payload"]),
        )
    if kind == "tool_result_pruned":
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict) or set(payload.keys()) != {
            "target_message_ids"
        }:
            raise ValueError("历史工具结果裁剪记录载荷格式无效。")
        raw_ids = payload["target_message_ids"]
        if not isinstance(raw_ids, list) or not all(
            isinstance(item, str) for item in raw_ids
        ):
            raise ValueError("历史工具结果裁剪记录缺少有效的目标消息标识。")
        return ToolResultPrunedEntry(
            entry_id=row["entry_id"],
            conversation_id=row["conversation_id"],
            position=row["position"],
            created_at=row["created_at"],
            target_message_ids=tuple(raw_ids),
        )
    if kind == "compaction":
        return _deserialize_compaction_entry(row)
    if kind == "persona_updated":
        return _deserialize_persona_updated_entry(row)
    if kind == "memory_updated":
        return _deserialize_memory_updated_entry(row)
    if kind == "system_event":
        return _deserialize_system_event_entry(row)
    raise ValueError(f"不支持的会话记录种类：{kind!r}。")


class Conversations:
    """管理角色对话以及对话内按顺序追加的会话记录项。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问对话和会话记录项。"""
        self.connection = connection

    def for_role_in_tx(self, role_id: str) -> Conversation:
        """在调用方事务内按角色复用或首次创建对话记录。"""
        self.connection.execute(
            """INSERT INTO conversations (id, role_id, created_at)
               VALUES (?, ?, ?) ON CONFLICT(role_id) DO NOTHING""",
            (uuid4().hex, role_id, datetime.now(UTC).isoformat()),
        )
        row = self.connection.execute(
            "SELECT * FROM conversations WHERE role_id = ?", (role_id,)
        ).fetchone()
        return Conversation(**dict(row))

    def for_role(self, role_id: str) -> Conversation:
        """按角色复用或首次创建对话，使用数据库唯一约束维持角色与对话的对应关系。"""
        with self.connection:
            return self.for_role_in_tx(role_id)

    def entries_for_role(self, role_id: str) -> list[MessageEntry]:
        """按记录位置还原角色原始消息历史视图，尚未创建对话时返回空列表。"""
        return [
            MessageEntry(
                entry_id=row["entry_id"],
                conversation_id=row["conversation_id"],
                position=row["position"],
                created_at=row["created_at"],
                message=message_adapter.validate_json(row["payload"]),
            )
            for row in self.connection.execute(
                """SELECT entry_id, conversation_id, position, created_at, payload
                   FROM conversation_entries
                   WHERE conversation_id = (SELECT id FROM conversations WHERE role_id = ?)
                     AND kind = 'message'
                   ORDER BY position""",
                (role_id,),
            )
        ]

    def timeline_for_role(self, role_id: str) -> list[ConversationEntry]:
        """按记录位置返回包含消息与上下文事实的完整时间线，尚未创建对话时返回空列表。"""
        return [
            _deserialize_entry(row)
            for row in self.connection.execute(
                """SELECT entry_id, conversation_id, position, kind, created_at, payload
                   FROM conversation_entries
                   WHERE conversation_id = (SELECT id FROM conversations WHERE role_id = ?)
                   ORDER BY position""",
                (role_id,),
            )
        ]

    def append_in_tx(self, conversation_id: str, message: Message) -> MessageEntry:
        """在调用方事务内写入单条消息记录项与 FTS5 索引文本并返回记录项。"""
        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        search_text = _message_search_text(message)
        row = self.connection.execute(
            """INSERT INTO conversation_entries
               (entry_id, conversation_id, position, kind, created_at, message_id, payload, search_text)
               SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'message', ?, ?, ?, ?
               FROM conversation_entries WHERE conversation_id = ?
               RETURNING position""",
            (
                entry_id,
                conversation_id,
                created_at,
                message.message_id,
                message.model_dump_json(),
                search_text,
                conversation_id,
            ),
        ).fetchone()
        return MessageEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            message=message,
        )

    def append(self, conversation_id: str, message: Message) -> MessageEntry:
        """单独提交一条消息并返回它在对话中的记录项。"""
        return self.append_batch(conversation_id, (message,))[0]

    def append_system_event_in_tx(
        self,
        conversation_id: str,
        events: Sequence[SystemEventItem],
        effective_trust: SystemEventTrust,
        *,
        created_at: str | None = None,
        entry_id: str | None = None,
    ) -> SystemEventEntry:
        """在调用方事务内追加内部系统事件记录（message_id=NULL，search_text=''），对 UI 与 FTS5 不可见。"""
        if isinstance(events, (str, bytes)) or not events:
            raise ValueError("系统事件记录至少需要一条事件条目。")
        validated_trust = _parse_system_event_trust(effective_trust)
        validated_events = tuple(
            item
            if isinstance(item, SystemEventItem)
            else SystemEventItem.model_validate(item)
            for item in events
        )
        resolved_entry_id = entry_id if entry_id is not None else uuid4().hex
        if not resolved_entry_id.strip():
            raise ValueError("系统事件记录标识不能为空。")
        resolved_created_at = (
            created_at if created_at is not None else datetime.now(UTC).isoformat()
        )
        candidate = SystemEventEntry(
            entry_id=resolved_entry_id,
            conversation_id=conversation_id,
            position=1,
            created_at=resolved_created_at,
            events=validated_events,
            effective_trust=validated_trust,
        )
        payload = json.dumps(
            {
                "events": [item.model_dump() for item in candidate.events],
                "effective_trust": candidate.effective_trust,
            },
            ensure_ascii=False,
        )
        row = self.connection.execute(
            """INSERT INTO conversation_entries
               (entry_id, conversation_id, position, kind, created_at, message_id, payload, search_text)
               SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'system_event', ?, NULL, ?, ''
               FROM conversation_entries WHERE conversation_id = ?
               RETURNING position""",
            (
                candidate.entry_id,
                conversation_id,
                candidate.created_at,
                payload,
                conversation_id,
            ),
        ).fetchone()
        return candidate.model_copy(update={"position": row["position"]})

    def append_batch(
        self, conversation_id: str, messages: tuple[Message, ...]
    ) -> list[MessageEntry]:
        """按顺序在同一事务写入消息记录项与 FTS5 索引文本，任一条失败时整批回滚。"""
        entries: list[MessageEntry] = []
        with self.connection:
            for message in messages:
                entry_id = uuid4().hex
                created_at = datetime.now(UTC).isoformat()
                search_text = _message_search_text(message)
                row = self.connection.execute(
                    """INSERT INTO conversation_entries
                       (entry_id, conversation_id, position, kind, created_at, message_id, payload, search_text)
                       SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'message', ?, ?, ?, ?
                       FROM conversation_entries WHERE conversation_id = ?
                       RETURNING position""",
                    (
                        entry_id,
                        conversation_id,
                        created_at,
                        message.message_id,
                        message.model_dump_json(),
                        search_text,
                        conversation_id,
                    ),
                ).fetchone()
                entries.append(
                    MessageEntry(
                        entry_id=entry_id,
                        conversation_id=conversation_id,
                        position=row["position"],
                        created_at=created_at,
                        message=message,
                    )
                )
        return entries

    def search_history_for_role(
        self,
        role_id: str,
        query: str,
        *,
        limit: int = 5,
        context_window: int = 1,
        before_position: int | None = None,
    ) -> list[HistorySearchHit]:
        """基于 FTS5 检索角色完整历史对话（含已压缩前缀），按 BM25 块排序并居中摘录命中消息。"""
        if limit <= 0 or not query.strip():
            return []
        conv_row = self.connection.execute(
            "SELECT id FROM conversations WHERE role_id = ?", (role_id,)
        ).fetchone()
        if conv_row is None:
            return []
        conversation_id = str(conv_row["id"])

        strict_q, relaxed_q = build_fts_query(query, mode="search")
        if strict_q is None:
            return []

        pos_filter_sql = " AND ce.position < ?" if before_position is not None else ""
        match_sql = f"""
            SELECT ce.position
            FROM conversation_entries AS ce
            JOIN conversation_entries_fts ON conversation_entries_fts.rowid = ce.seq
            WHERE ce.conversation_id = ?
              AND ce.kind = 'message'
              AND ce.search_text != ''
              {pos_filter_sql}
              AND conversation_entries_fts MATCH ?
            ORDER BY bm25(conversation_entries_fts), ce.position DESC
            LIMIT ?
        """
        strict_params: tuple[object, ...] = (
            (conversation_id, before_position, strict_q, limit)
            if before_position is not None
            else (conversation_id, strict_q, limit)
        )
        matched_rows = self.connection.execute(match_sql, strict_params).fetchall()
        if not matched_rows and relaxed_q is not None:
            relaxed_params: tuple[object, ...] = (
                (conversation_id, before_position, relaxed_q, limit)
                if before_position is not None
                else (conversation_id, relaxed_q, limit)
            )
            matched_rows = self.connection.execute(match_sql, relaxed_params).fetchall()
        if not matched_rows:
            return []

        matched_order = [int(row["position"]) for row in matched_rows]
        rank_by_pos = {pos: idx for idx, pos in enumerate(matched_order)}
        matched_positions = set(matched_order)

        if before_position is not None:
            dialogue_rows = self.connection.execute(
                """SELECT entry_id, position, created_at, payload
                   FROM conversation_entries
                   WHERE conversation_id = ? AND kind = 'message' AND position < ?
                   ORDER BY position ASC""",
                (conversation_id, before_position),
            ).fetchall()
        else:
            dialogue_rows = self.connection.execute(
                """SELECT entry_id, position, created_at, payload
                   FROM conversation_entries
                   WHERE conversation_id = ? AND kind = 'message'
                   ORDER BY position ASC""",
                (conversation_id,),
            ).fetchall()

        dialogue_items: list[
            tuple[str, int, str, UserMessage | AssistantMessage, str]
        ] = []
        for row in dialogue_rows:
            message = message_adapter.validate_json(row["payload"])
            if not isinstance(message, (UserMessage, AssistantMessage)):
                continue
            text = message_text(message).strip()
            if (
                not text
                and isinstance(message, UserMessage)
                and any(isinstance(block, ImageContent) for block in message.content)
            ):
                text = "[图片]"
            pos = int(row["position"])
            if not text and pos not in matched_positions:
                continue
            dialogue_items.append(
                (str(row["entry_id"]), pos, str(row["created_at"]), message, text)
            )

        window = max(0, context_window)
        raw_intervals: list[tuple[int, int, int]] = []
        for index, (_, pos, _, _, _) in enumerate(dialogue_items):
            if pos in matched_positions:
                start = max(0, index - window)
                end = min(len(dialogue_items), index + window + 1)
                raw_intervals.append((start, end, rank_by_pos[pos]))

        if not raw_intervals:
            return []

        raw_intervals.sort(key=lambda item: (item[0], item[1]))
        merged_blocks: list[list[int]] = []
        for start, end, rank in raw_intervals:
            if merged_blocks and start <= merged_blocks[-1][1]:
                merged_blocks[-1][1] = max(merged_blocks[-1][1], end)
                merged_blocks[-1][2] = min(merged_blocks[-1][2], rank)
            else:
                merged_blocks.append([start, end, rank])

        merged_blocks.sort(key=lambda block: (block[2], -block[1]))
        excerpt_terms = _extract_excerpt_terms(query)
        results: list[HistorySearchHit] = []
        for start, end, _ in merged_blocks:
            for index in range(start, end):
                entry_id, pos, created_at, message, text = dialogue_items[index]
                is_matched = pos in matched_positions
                excerpt = (
                    _centered_excerpt(text, excerpt_terms, max_chars=600)
                    if is_matched
                    else _truncate_excerpt(text, max_chars=400)
                )
                results.append(
                    HistorySearchHit(
                        entry_id=entry_id,
                        position=pos,
                        created_at=created_at,
                        role=message.role,
                        excerpt=excerpt,
                        matched=is_matched,
                    )
                )
        return results

    def append_tool_result_pruned(
        self, conversation_id: str, target_message_ids: Sequence[str]
    ) -> ToolResultPrunedEntry:
        """去重保序并写入一条历史工具结果裁剪事实记录，空输入、单字符串或空白标识将抛出 ValueError。"""
        deduplicated = _deduplicate_non_blank_strings(
            target_message_ids,
            collection_error="裁剪目标消息标识集合不能是单个字符串。",
            item_error="裁剪目标消息标识不能为空。",
        )
        if not deduplicated:
            raise ValueError("裁剪记录至少需要一个目标消息标识。")

        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        payload = json.dumps(
            {"target_message_ids": list(deduplicated)}, ensure_ascii=False
        )
        with self.connection:
            row = self.connection.execute(
                """INSERT INTO conversation_entries
                   (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                   SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'tool_result_pruned', ?, NULL, ?
                   FROM conversation_entries WHERE conversation_id = ?
                   RETURNING position""",
                (
                    entry_id,
                    conversation_id,
                    created_at,
                    payload,
                    conversation_id,
                ),
            ).fetchone()
        return ToolResultPrunedEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            target_message_ids=deduplicated,
        )

    def append_compaction(
        self,
        conversation_id: str,
        *,
        summary: str,
        first_kept_message_id: str,
        compacted_message_count: int,
        previous_compaction_entry_id: str | None = None,
        trigger: CompactionEntryTrigger = "watermark",
        tokens_before: int = 0,
        tokens_after: int = 0,
        read_files: Sequence[str] = (),
        modified_files: Sequence[str] = (),
    ) -> CompactionEntry:
        """校验摘要、消息边界与文件轨迹并追加写入摘要压缩上下文事实记录，非法参数将抛出 ValueError。"""
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("压缩摘要不能为空。")
        if (
            not isinstance(first_kept_message_id, str)
            or not first_kept_message_id.strip()
        ):
            raise ValueError("首条保留消息标识不能为空。")
        if not _is_strict_int(compacted_message_count) or compacted_message_count <= 0:
            raise ValueError("被压缩消息数量必须为正整数。")
        if previous_compaction_entry_id is not None and (
            not isinstance(previous_compaction_entry_id, str)
            or not previous_compaction_entry_id.strip()
        ):
            raise ValueError("前置压缩记录标识不能为空。")
        validated_trigger = _parse_compaction_trigger(trigger)
        if (
            not _is_strict_int(tokens_before)
            or tokens_before < 0
            or not _is_strict_int(tokens_after)
            or tokens_after < 0
        ):
            raise ValueError("压缩前后 token 计数必须为非负整数。")
        normalized_read_files = _deduplicate_non_blank_strings(
            read_files,
            collection_error="已读文件路径集合不能是单个字符串。",
            item_error="已读文件路径不能为空。",
        )
        normalized_modified_files = _deduplicate_non_blank_strings(
            modified_files,
            collection_error="已修改文件路径集合不能是单个字符串。",
            item_error="已修改文件路径不能为空。",
        )

        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        payload = json.dumps(
            {
                "summary": summary,
                "first_kept_message_id": first_kept_message_id,
                "compacted_message_count": compacted_message_count,
                "previous_compaction_entry_id": previous_compaction_entry_id,
                "trigger": validated_trigger,
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "read_files": list(normalized_read_files),
                "modified_files": list(normalized_modified_files),
            },
            ensure_ascii=False,
        )
        with self.connection:
            row = self.connection.execute(
                """INSERT INTO conversation_entries
                   (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                   SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'compaction', ?, NULL, ?
                   FROM conversation_entries WHERE conversation_id = ?
                   RETURNING position""",
                (
                    entry_id,
                    conversation_id,
                    created_at,
                    payload,
                    conversation_id,
                ),
            ).fetchone()
        return CompactionEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            summary=summary,
            first_kept_message_id=first_kept_message_id,
            compacted_message_count=compacted_message_count,
            previous_compaction_entry_id=previous_compaction_entry_id,
            trigger=validated_trigger,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            read_files=normalized_read_files,
            modified_files=normalized_modified_files,
        )

    def append_persona_updated_if_has_history(
        self,
        role_id: str,
        *,
        changed_fields: Sequence[PersonaChangedField],
        name: str,
        relationship: str | None = None,
    ) -> PersonaUpdatedEntry | None:
        """若角色已有对话消息，则写入内部人设变更记录并返回；尚未开始对话时返回 None。"""
        ordered_fields = _parse_persona_changed_fields(
            changed_fields, reject_bare_string=True
        )
        if not isinstance(name, str) or not name.strip():
            raise ValueError("角色名称不能为空。")
        if relationship is not None and (
            not isinstance(relationship, str) or not relationship.strip()
        ):
            raise ValueError("关系设定不能为空白字符串。")

        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        payload = json.dumps(
            {
                "changed_fields": list(ordered_fields),
                "name": name,
                "relationship": relationship,
            },
            ensure_ascii=False,
        )
        with self.connection:
            conv_row = self.connection.execute(
                "SELECT id FROM conversations WHERE role_id = ?", (role_id,)
            ).fetchone()
            if conv_row is None:
                return None
            conversation_id = str(conv_row["id"])
            has_message = self.connection.execute(
                """SELECT 1 FROM conversation_entries
                   WHERE conversation_id = ? AND kind = 'message'
                   LIMIT 1""",
                (conversation_id,),
            ).fetchone()
            if has_message is None:
                return None
            row = self.connection.execute(
                """INSERT INTO conversation_entries
                   (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                   SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'persona_updated', ?, NULL, ?
                   FROM conversation_entries WHERE conversation_id = ?
                   RETURNING position""",
                (
                    entry_id,
                    conversation_id,
                    created_at,
                    payload,
                    conversation_id,
                ),
            ).fetchone()
        return PersonaUpdatedEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            changed_fields=ordered_fields,
            name=name,
            relationship=relationship,
        )

    def append_memory_updated_if_has_history(
        self,
        role_id: str,
        *,
        action: MemoryUpdateAction,
        memory_id: str,
        category: MemoryUpdateCategory | None = None,
        text: str | None = None,
        pinned: bool | None = None,
        expires_at: str | None = None,
    ) -> MemoryUpdatedEntry | None:
        """若角色已有对话消息，则写入非删除类用户记忆变更记录并返回；否则返回 None。"""
        validated_action = _parse_memory_update_action(action)
        if validated_action == "deleted":
            raise ValueError("物理删除请调用 record_memory_deleted_if_has_history。")
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("记忆标识不能为空。")
        validated_category = (
            _parse_memory_update_category(category) if category is not None else None
        )
        if not isinstance(text, str) or not text.strip():
            raise ValueError("非删除记忆变更记录必须提供非空白正文。")
        if pinned is not None and not isinstance(pinned, bool):
            raise ValueError("置顶标记必须为布尔值或 None。")
        if expires_at is not None and (
            not isinstance(expires_at, str) or not expires_at.strip()
        ):
            raise ValueError("记忆过期时间不能为空白字符串。")

        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        payload = json.dumps(
            {
                "action": validated_action,
                "memory_id": memory_id,
                "category": validated_category,
                "text": text,
                "pinned": pinned,
                "expires_at": expires_at,
            },
            ensure_ascii=False,
        )
        with self.connection:
            conv_row = self.connection.execute(
                "SELECT id FROM conversations WHERE role_id = ?", (role_id,)
            ).fetchone()
            if conv_row is None:
                return None
            conversation_id = str(conv_row["id"])
            has_message = self.connection.execute(
                """SELECT 1 FROM conversation_entries
                   WHERE conversation_id = ? AND kind = 'message'
                   LIMIT 1""",
                (conversation_id,),
            ).fetchone()
            if has_message is None:
                return None
            row = self.connection.execute(
                """INSERT INTO conversation_entries
                   (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                   SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'memory_updated', ?, NULL, ?
                   FROM conversation_entries WHERE conversation_id = ?
                   RETURNING position""",
                (
                    entry_id,
                    conversation_id,
                    created_at,
                    payload,
                    conversation_id,
                ),
            ).fetchone()
        return MemoryUpdatedEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            action=validated_action,
            memory_id=memory_id,
            category=validated_category,
            text=text,
            pinned=pinned,
            expires_at=expires_at,
        )

    def record_memory_deleted_if_has_history(
        self,
        role_id: str,
        *,
        memory_id: str,
        was_active: bool = True,
    ) -> MemoryUpdatedEntry | None:
        """单事务擦除同 memory_id 历史记忆提醒原文，并在存在历史消息且必要时追加零正文删除提醒。"""
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("记忆标识不能为空。")
        if not isinstance(was_active, bool):
            raise ValueError("was_active 必须为布尔值。")

        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        payload = json.dumps(
            {
                "action": "deleted",
                "memory_id": memory_id,
                "category": None,
                "text": None,
                "pinned": None,
                "expires_at": None,
            },
            ensure_ascii=False,
        )
        with self.connection:
            conv_row = self.connection.execute(
                "SELECT id FROM conversations WHERE role_id = ?", (role_id,)
            ).fetchone()
            if conv_row is None:
                return None
            conversation_id = str(conv_row["id"])
            existing_rows = self.connection.execute(
                """SELECT entry_id, payload
                   FROM conversation_entries
                   WHERE conversation_id = ? AND kind = 'memory_updated'""",
                (conversation_id,),
            ).fetchall()
            scrubbed_entry_ids: list[str] = []
            for existing_row in existing_rows:
                parsed = json.loads(existing_row["payload"])
                if isinstance(parsed, dict) and parsed.get("memory_id") == memory_id:
                    scrubbed_entry_ids.append(str(existing_row["entry_id"]))
            if scrubbed_entry_ids:
                placeholders = ", ".join("?" for _ in scrubbed_entry_ids)
                self.connection.execute(
                    f"DELETE FROM conversation_entries WHERE entry_id IN ({placeholders})",
                    tuple(scrubbed_entry_ids),
                )
            has_message = self.connection.execute(
                """SELECT 1 FROM conversation_entries
                   WHERE conversation_id = ? AND kind = 'message'
                   LIMIT 1""",
                (conversation_id,),
            ).fetchone()
            if has_message is None or (not was_active and not scrubbed_entry_ids):
                return None
            row = self.connection.execute(
                """INSERT INTO conversation_entries
                   (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                   SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'memory_updated', ?, NULL, ?
                   FROM conversation_entries WHERE conversation_id = ?
                   RETURNING position""",
                (
                    entry_id,
                    conversation_id,
                    created_at,
                    payload,
                    conversation_id,
                ),
            ).fetchone()
        return MemoryUpdatedEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            action="deleted",
            memory_id=memory_id,
        )

    def latest_previews(self) -> dict[str, ConversationPreview]:
        """批量查询各角色最近一条用户或助手消息的只读摘要与时间戳，无消息角色省略。"""
        rows = self.connection.execute(
            """
            WITH ranked AS (
                SELECT
                    c.role_id AS role_id,
                    ce.created_at AS created_at,
                    ce.payload AS payload,
                    ROW_NUMBER() OVER (
                        PARTITION BY ce.conversation_id
                        ORDER BY ce.position DESC
                    ) AS rn
                FROM conversation_entries AS ce
                JOIN conversations AS c ON c.id = ce.conversation_id
                WHERE ce.kind = 'message'
                  AND json_extract(ce.payload, '$.role') IN ('user', 'assistant')
            )
            SELECT role_id, created_at, payload
            FROM ranked
            WHERE rn = 1
            """
        ).fetchall()
        previews: dict[str, ConversationPreview] = {}
        for row in rows:
            role_id = str(row["role_id"])
            preview_text: str | None = None
            try:
                message = message_adapter.validate_json(row["payload"])
            except ValidationError:
                preview_text = None
            else:
                preview_text = _extract_preview_text(message)
            previews[role_id] = ConversationPreview(
                role_id=role_id,
                preview_text=preview_text,
                last_message_at=str(row["created_at"]),
            )
        return previews

    def list_attachment_filenames(self, role_id: str) -> set[str]:
        """返回指定角色历史用户消息中引用的全部托管图片附件文件名集合。"""
        rows = self.connection.execute(
            """SELECT payload
               FROM conversation_entries
               WHERE conversation_id = (SELECT id FROM conversations WHERE role_id = ?)
                 AND kind = 'message'
                 AND json_extract(payload, '$.role') = 'user'""",
            (role_id,),
        )
        return _collect_attachment_filenames(rows)

    def list_all_attachment_filenames(self) -> set[str]:
        """返回全库所有角色历史用户消息中引用的托管图片附件文件名集合。"""
        rows = self.connection.execute(
            """SELECT payload
               FROM conversation_entries
               WHERE kind = 'message'
                 AND json_extract(payload, '$.role') = 'user'"""
        )
        return _collect_attachment_filenames(rows)
