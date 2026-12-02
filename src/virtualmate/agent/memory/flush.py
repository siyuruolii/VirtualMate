"""提供 Pre-Compaction Flush 计划模型与异步执行器，支持取消零写入与非阻塞降级。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import TextContent, UserMessage

from ..compaction import (
    BeforeCompactionContext,
    BeforeCompactionHook,
    BeforeCompactionResult,
)
from ..context import CompactionTrigger, build_compaction_transcript
from ..provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantSnapshot,
    AssistantStartEvent,
)
from .context import Memory, MemoryCategory
from .store import MemoryStore

type MemoryFlushOutcome = Literal["ok", "cancelled", "error"]
type MemoryFlushErrorType = Literal["interrupted", "model_error", "validation_error"]

_UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def _utc_now_iso() -> str:
    """返回当前 UTC 时间的固定宽度 ISO-8601 字符串。"""
    return datetime.now(UTC).strftime(_UTC_TIMESTAMP_FORMAT)


def _advance_utc_iso(started_at: str, elapsed_ms: float) -> str:
    """按起点时间与非负耗时推算结束时间戳，保证结束时间不早于起点。"""
    start_dt = datetime.strptime(started_at, _UTC_TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    return (start_dt + timedelta(milliseconds=max(0.0, elapsed_ms))).strftime(
        _UTC_TIMESTAMP_FORMAT
    )


def _strip_json_fence(raw_text: str) -> str:
    """剥离模型偶发输出的外层 Markdown JSON 代码围栏。"""
    match = _JSON_FENCE_RE.match(raw_text)
    if match is not None:
        return match.group(1).strip()
    return raw_text.strip()


class FlushOperation(BaseModel):
    """表示 Pre-Compaction Flush 提取的单条保存或归档操作指令。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    action: Literal["save", "archive"] = "save"
    memory_id: str | None = None
    text: str | None = None
    category: MemoryCategory = "preference"
    keywords: tuple[str, ...] = ()
    replaces_ids: tuple[str, ...] = ()
    pinned: bool = False
    expires_at: str | None = None
    ttl_days: int | None = None


class FlushPlan(BaseModel):
    """表示 Pre-Compaction Flush 模型输出的严格 JSON 操作集合。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    operations: tuple[FlushOperation, ...] = ()


@dataclass(frozen=True)
class MemoryFlushResult:
    """汇总 Pre-Compaction Flush 阶段执行状态、计数与仅元数据标识。"""

    outcome: MemoryFlushOutcome
    started_at: str
    ended_at: str
    elapsed_ms: float
    saved_count: int = 0
    archived_count: int = 0
    deduplicated_count: int = 0
    rejected_count: int = 0
    skipped_count: int = 0
    written_memory_ids: tuple[str, ...] = ()
    error_type: MemoryFlushErrorType | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None


def build_pre_compaction_flush_prompt(*, today_local: str) -> str:
    """构造注入本地日期锚点与防过度泛化规则的 Pre-Compaction Flush 系统提示词。"""
    return (
        "你是一位严谨的长期记忆提取器。以下早期对话前缀即将在上下文压缩后移出活跃窗口，"
        "请从中捞出用户明确透露、但尚未记录在现有活跃记忆中的重要长期事实或近期动态便签。\n"
        f"当前本地日期：{today_local}\n\n"
        "严格遵守以下规则：\n"
        "1. 仅输出合法 JSON 对象，格式为 "
        '{"operations": [{"action": "save", "text": "...", "category": "preference|profile|relationship|project|note", '
        '"keywords": ["..."], "replaces_ids": [], "pinned": false, "ttl_days": null, "expires_at": null}]} '
        '或归档失效条目 {"action": "archive", "memory_id": "m_..."}；无遗漏时输出 {"operations": []}。\n'
        "2. 严禁保存一次性微任务、原始工具日志/报错堆栈、瞬时情绪吐槽、凭据密钥。\n"
        "3. 防过度泛化：带有时间限定、单次心情或阶段性状态的约束（如今天感冒、本周赶工），"
        "一律记入 category='note' 并结合当前本地日期设置 ttl_days（1..365 整数）或 expires_at（YYYY-MM-DD，二者不可同时填），"
        "不得写为永久 preference 或 relationship。\n"
        "4. 健康禁忌、过敏与核心底线请设 pinned=true；每条补充 2-5 个上位/场景 keywords；"
        "若推翻或演进已有记忆，请在 replaces_ids 中填入旧 ID。"
    )


def _format_flush_user_prompt(
    *,
    active_memories: Sequence[Memory],
    transcript: str,
    today_local: str,
) -> str:
    """组装包含本地日期、已有活跃记忆清单与待压缩对话前缀的用户提示词。"""
    memory_lines = [
        f"- [{memory.id}] ({memory.category}) {memory.text}"
        for memory in active_memories
    ]
    existing_block = "\n".join(memory_lines) if memory_lines else "（当前暂无活跃记忆）"
    return (
        f"当前本地日期：{today_local}\n"
        f"<existing_memories>\n{existing_block}\n</existing_memories>\n\n"
        f"<transcript>\n{transcript}\n</transcript>"
    )


async def run_pre_compaction_flush(
    model: Model,
    stop: asyncio.Event,
    *,
    memory_store: MemoryStore,
    active_memories: Sequence[Memory],
    transcript: str,
    today_local: str,
    source_entry_id: str | None = None,
    max_ops: int = 8,
) -> MemoryFlushResult:
    """在主动压缩前捞取遗漏记忆；取消零写入，模型报错或非法 JSON 非阻塞降级。"""
    started_at = _utc_now_iso()
    started_perf = perf_counter()

    if stop.is_set():
        return MemoryFlushResult(
            outcome="cancelled",
            started_at=started_at,
            ended_at=started_at,
            elapsed_ms=0.0,
            error_type="interrupted",
        )

    flush_request = ModelInput(
        instructions=build_pre_compaction_flush_prompt(today_local=today_local),
        messages=(
            UserMessage(
                message_id=uuid4().hex,
                content=(
                    TextContent(
                        text=_format_flush_user_prompt(
                            active_memories=active_memories,
                            transcript=transcript,
                            today_local=today_local,
                        )
                    ),
                ),
            ),
        ),
        tools=(),
        max_output_tokens=800,
        max_retries_override=1,
    )

    terminal: AssistantSnapshot | None = None
    model_name: str | None = None
    failed_exception = False
    async with aclosing(model.stream_response(flush_request, stop)) as stream:
        try:
            async for event in stream:
                match event:
                    case AssistantStartEvent(partial=partial):
                        model_name = partial.model or model_name
                    case AssistantDoneEvent(message=message):
                        terminal = message
                        break
                    case AssistantErrorEvent(error=message):
                        terminal = message
                        break
                    case _:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:
            failed_exception = True

    elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
    ended_at = _advance_utc_iso(started_at, elapsed_ms)
    usage = terminal.usage if terminal is not None else None
    input_tokens = usage.input_tokens if usage is not None else None
    output_tokens = usage.output_tokens if usage is not None else None
    cached_tokens = usage.cached_tokens if usage is not None else None
    resolved_model = (terminal.model if terminal is not None else None) or model_name

    if stop.is_set() or (
        terminal is not None and terminal.finish_reason == "interrupted"
    ):
        return MemoryFlushResult(
            outcome="cancelled",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            error_type="interrupted",
            model=resolved_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )

    if (
        failed_exception
        or terminal is None
        or terminal.finish_reason in (None, "error")
    ):
        return MemoryFlushResult(
            outcome="error",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            error_type="model_error",
            model=resolved_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )

    raw_output = "".join(
        block.text for block in terminal.content if isinstance(block, TextContent)
    ).strip()
    if not raw_output:
        return MemoryFlushResult(
            outcome="error",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            error_type="validation_error",
            model=resolved_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )

    try:
        plan = FlushPlan.model_validate_json(_strip_json_fence(raw_output))
    except (ValidationError, json.JSONDecodeError, ValueError):
        return MemoryFlushResult(
            outcome="error",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            error_type="validation_error",
            model=resolved_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )

    if stop.is_set():
        return MemoryFlushResult(
            outcome="cancelled",
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            error_type="interrupted",
            model=resolved_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )

    saved_count = 0
    archived_count = 0
    deduplicated_count = 0
    rejected_count = 0
    allowed_limit = max(0, max_ops)
    selected_ops = plan.operations[:allowed_limit]
    skipped_count = max(0, len(plan.operations) - len(selected_ops))
    written_ids: list[str] = []

    for op in selected_ops:
        if stop.is_set():
            return MemoryFlushResult(
                outcome="cancelled",
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                saved_count=saved_count,
                archived_count=archived_count,
                deduplicated_count=deduplicated_count,
                rejected_count=rejected_count,
                skipped_count=skipped_count,
                written_memory_ids=tuple(written_ids),
                error_type="interrupted",
                model=resolved_model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
            )
        if op.action == "save":
            if op.text is None or not op.text.strip():
                rejected_count += 1
                continue
            try:
                result = memory_store.save(
                    text=op.text,
                    category=op.category,
                    keywords=op.keywords,
                    replaces_ids=op.replaces_ids,
                    pinned=op.pinned,
                    expires_at=op.expires_at,
                    ttl_days=op.ttl_days,
                    source_entry_id=source_entry_id,
                )
            except ValueError:
                rejected_count += 1
                continue
            if result.action == "deduplicated":
                deduplicated_count += 1
            else:
                saved_count += 1
            if result.memory_id not in written_ids:
                written_ids.append(result.memory_id)
        else:
            if op.memory_id is None or not op.memory_id.strip():
                rejected_count += 1
                continue
            try:
                archived_id = memory_store.archive(op.memory_id)
            except ValueError:
                rejected_count += 1
                continue
            archived_count += 1
            if archived_id not in written_ids:
                written_ids.append(archived_id)

    final_elapsed_ms = max(elapsed_ms, (perf_counter() - started_perf) * 1000.0)
    return MemoryFlushResult(
        outcome="ok",
        started_at=started_at,
        ended_at=_advance_utc_iso(started_at, final_elapsed_ms),
        elapsed_ms=final_elapsed_ms,
        saved_count=saved_count,
        archived_count=archived_count,
        deduplicated_count=deduplicated_count,
        rejected_count=rejected_count,
        skipped_count=skipped_count,
        written_memory_ids=tuple(written_ids),
        model=resolved_model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
    )


def make_pre_compaction_memory_hook(
    *,
    memory_store: MemoryStore,
    today_local: str | None = None,
    consolidate_overflow_threshold: int = 30,
    entry_ids_by_message_id: Mapping[str, str] | None = None,
    on_flush_recorded: Callable[
        [CompactionTrigger, int | None, MemoryFlushResult], None
    ]
    | None = None,
    on_overflow_consolidation: Callable[
        [MemoryStore, Model, asyncio.Event, str], Awaitable[None]
    ]
    | None = None,
) -> BeforeCompactionHook:
    """构造在主动摘要压缩前执行记忆冲刷与超阈值溢出整理的钩子函数。"""

    async def hook(ctx: BeforeCompactionContext) -> BeforeCompactionResult:
        """提取待压缩前缀中的遗漏记忆，并在活跃记忆超阈值时触发非阻塞整理。"""
        resolved_today = today_local or datetime.now().date().isoformat()
        flush_transcript = build_compaction_transcript(
            ctx.prefix,
            previous_summary=None,
            max_input_tokens=ctx.max_input_tokens,
        )
        flush_source_entry_id: str | None = None
        if entry_ids_by_message_id:
            for msg in reversed(ctx.prefix):
                found_entry_id = entry_ids_by_message_id.get(msg.message_id)
                if found_entry_id is not None:
                    flush_source_entry_id = found_entry_id
                    break

        flush_result = await run_pre_compaction_flush(
            ctx.model,
            ctx.stop,
            memory_store=memory_store,
            active_memories=memory_store.list_active(),
            transcript=flush_transcript,
            today_local=resolved_today,
            source_entry_id=flush_source_entry_id,
        )
        if on_flush_recorded is not None:
            on_flush_recorded(ctx.trigger, ctx.round_number, flush_result)

        if flush_result.outcome == "cancelled" or ctx.stop.is_set():
            return BeforeCompactionResult(
                cancelled=True,
                input_tokens=flush_result.input_tokens,
                output_tokens=flush_result.output_tokens,
                cached_tokens=flush_result.cached_tokens,
                model=flush_result.model,
            )

        if (
            flush_result.outcome == "ok"
            and on_overflow_consolidation is not None
            and memory_store.active_count() > consolidate_overflow_threshold
        ):
            try:
                await on_overflow_consolidation(
                    memory_store, ctx.model, ctx.stop, resolved_today
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            if ctx.stop.is_set():
                return BeforeCompactionResult(cancelled=True)

        return BeforeCompactionResult(cancelled=False)

    return hook
