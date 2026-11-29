"""提供角色记忆准入红线、关键词规范化、note 时效换算、去重与整理护栏校验纯函数。"""

import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from .memory import ConsolidationPlan, MemoryCategory, RoleMemory

_PEM_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_BEARER_TOKEN_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]{8,}")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")
_ENV_SECRET_RE = re.compile(
    r"(?i)\b(OPENAI_API_KEY|API_KEY|AUTH_TOKEN|SECRET_KEY|ACCESS_TOKEN|PASSWORD|PASSWD)\s*[=:]\s*\S+"
)
_TRACEBACK_RE = re.compile(
    r"Traceback \(most recent call last\):|"
    r'File "[^"]+", line \d+, in \S+|'
    r"\n\s+at\s+\S+\s+\([^)]+:\d+:\d+\)|"
    r"\b(?:sqlite3\.\w+Error|ValidationError|OperationalError|RuntimeError):\s"
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_KEYWORDS = 8
_MAX_KEYWORD_CHARS = 24
_MAX_MEMORY_CHARS = 500


def _normalize_id(memory_id: str) -> str:
    """去除记忆标识可选的空白与前导井号。"""
    stripped = memory_id.strip()
    return stripped[1:] if stripped.startswith("#") else stripped


def check_admission_redlines(text: str) -> str | None:
    """校验记忆准入红线，命中敏感凭据、错误堆栈或长度越界时返回不回显原文的固定原因。"""
    stripped = text.strip()
    if not stripped:
        return "记忆内容不能为空。"
    if len(stripped) > _MAX_MEMORY_CHARS:
        return "记忆内容过长，最多支持 500 个字符。"
    if (
        _PEM_PRIVATE_KEY_RE.search(text)
        or _BEARER_TOKEN_RE.search(text)
        or _SK_KEY_RE.search(text)
        or _ENV_SECRET_RE.search(text)
    ):
        return "记忆内容包含敏感凭据或密钥，已拒绝保存。"
    if _TRACEBACK_RE.search(text):
        return "记忆内容包含原始错误堆栈或工具日志，请提炼结论后再保存。"
    return None


def normalize_keywords(keywords: Sequence[str]) -> tuple[str, ...]:
    """去空白、过滤空串、执行红线与长度校验，并按忽略大小写去重保序截取前 8 项。"""
    if isinstance(keywords, (str, bytes)):
        raise ValueError("检索关键词必须是字符串序列，不能是单个字符串。")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in keywords:
        cleaned = raw.strip()
        if not cleaned:
            continue
        if len(cleaned) > _MAX_KEYWORD_CHARS:
            raise ValueError("单个检索关键词长度不能超过 24 个字符。")
        reason = check_admission_redlines(cleaned)
        if reason is not None:
            raise ValueError(reason)
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            normalized.append(cleaned)
        if len(normalized) >= _MAX_KEYWORDS:
            break
    return tuple(normalized)


def resolve_note_expires_at(
    *,
    category: MemoryCategory,
    expires_at: str | None,
    ttl_days: int | None,
    today_local: str,
) -> str | None:
    """校验 note 过期参数互斥性与分类边界，并将 ttl_days 确定性换算为 YYYY-MM-DD。"""
    if not _ISO_DATE_RE.match(today_local):
        raise ValueError("基准本地日期格式无效。")
    base_date = date.fromisoformat(today_local)

    if expires_at is not None and ttl_days is not None:
        raise ValueError("expires_at 与 ttl_days 不能同时传入。")
    if category != "note" and (expires_at is not None or ttl_days is not None):
        raise ValueError("仅 note 分类允许设置 expires_at 或 ttl_days。")
    if ttl_days is not None:
        if isinstance(ttl_days, bool) or not (1 <= ttl_days <= 365):
            raise ValueError("ttl_days 必须是 1 到 365 之间的整数。")
        return (base_date + timedelta(days=ttl_days)).isoformat()
    if expires_at is not None:
        if not _ISO_DATE_RE.match(expires_at):
            raise ValueError("expires_at 必须为 YYYY-MM-DD 格式。")
        date.fromisoformat(expires_at)
        return expires_at
    return None


def normalize_for_dedup(text: str) -> str:
    """对文本执行 NFKC 归一化、忽略大小写并移除空白与标点，用于去重比对。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        char for char in normalized if unicodedata.category(char)[0] in ("L", "N")
    )


def is_near_duplicate(a: str, b: str, *, threshold: float = 0.85) -> bool:
    """判断两段记忆是否在归一化精确匹配或字符二元组 Jaccard 相似度上高度重合。"""
    na = normalize_for_dedup(a)
    nb = normalize_for_dedup(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) < 2 or len(nb) < 2:
        return False
    bigrams_a = {na[index : index + 2] for index in range(len(na) - 1)}
    bigrams_b = {nb[index : index + 2] for index in range(len(nb) - 1)}
    union = len(bigrams_a | bigrams_b)
    if union == 0:
        return False
    return (len(bigrams_a & bigrams_b) / union) >= threshold


def _parse_iso_datetime(value: str) -> datetime:
    """解析 ISO 时间字符串；若缺少时区信息则按 UTC 解释。"""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def is_note_expired(
    memory: RoleMemory,
    *,
    today_utc: str,
    now_iso: str,
    stale_days: int = 14,
) -> bool:
    """判断活跃 note 是否已过截止日期或未置顶且超过默认保质期未更新。"""
    if memory.status != "active" or memory.category != "note":
        return False
    if memory.expires_at is not None:
        return memory.expires_at < today_utc
    if memory.pinned:
        return False
    now_dt = _parse_iso_datetime(now_iso)
    updated_dt = _parse_iso_datetime(memory.updated_at)
    return updated_dt < (now_dt - timedelta(days=stale_days))


def validate_consolidation_plan(
    active_memories: Sequence[RoleMemory],
    plan: ConsolidationPlan,
    *,
    today_local: str,
) -> list[str]:
    """执行记忆整理 4 条代码级硬护栏校验，返回所有违规说明列表。"""
    active_by_id = {
        memory.id: memory for memory in active_memories if memory.status == "active"
    }
    errors: list[str] = []
    seen_ids: set[str] = set()
    archived_only_ids: list[str] = []
    merged_source_count = 0

    for op in plan.merges:
        for raw_id in op.replaces_ids:
            rid = _normalize_id(raw_id)
            if rid not in active_by_id:
                errors.append(f"合并操作引用了不存在或非活跃的记忆：{rid}。")
            elif rid in seen_ids:
                errors.append(f"记忆标识 {rid} 在整理计划中重复出现。")
            else:
                seen_ids.add(rid)
        merged_source_count += len(op.replaces_ids)

        redline = check_admission_redlines(op.text)
        if redline is not None:
            errors.append(redline)
        try:
            normalize_keywords(op.keywords)
        except ValueError as exc:
            errors.append(str(exc))
        try:
            resolve_note_expires_at(
                category=op.category,
                expires_at=op.expires_at,
                ttl_days=op.ttl_days,
                today_local=today_local,
            )
        except ValueError as exc:
            errors.append(str(exc))

    for archive_op in plan.archives:
        mid = _normalize_id(archive_op.memory_id)
        if mid not in active_by_id:
            errors.append(f"归档操作引用了不存在或非活跃的记忆：{mid}。")
        elif mid in seen_ids:
            errors.append(f"记忆标识 {mid} 在整理计划中重复出现。")
        else:
            seen_ids.add(mid)
            archived_only_ids.append(mid)
            if active_by_id[mid].pinned:
                errors.append(f"置顶记忆 {mid} 禁止单独归档。")

    total_active = len(active_by_id)
    if total_active >= 4:
        net_removed = len(archived_only_ids) + merged_source_count - len(plan.merges)
        if (
            net_removed > total_active * 0.5
            or len(archived_only_ids) > total_active * 0.5
        ):
            errors.append(
                "整理计划触发 50% 熔断保护：单次整理不得归档或净减少超过半数活跃记忆。"
            )

    return errors
