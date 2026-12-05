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
from ..context import (
    CompactionTrigger,
    DominantLanguage,
    build_compaction_transcript,
    detect_dominant_language,
    detect_messages_language,
)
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


def _extract_dialogue_from_transcript(transcript: str) -> str:
    """从紧凑中文转写前缀中提取用户与助手对话正文，忽略工具输出以防日志语言干扰检测。"""
    dialogue_lines: list[str] = []
    skipping_tool_body = False
    for line in transcript.splitlines():
        if line.startswith("[工具结果"):
            skipping_tool_body = True
            continue
        if line.startswith("[用户] "):
            skipping_tool_body = False
            dialogue_lines.append(line[len("[用户] ") :])
            continue
        if line.startswith("[助手（已中断）] "):
            skipping_tool_body = False
            rest = line[len("[助手（已中断）] ") :]
            if not rest.startswith("[调用工具 "):
                dialogue_lines.append(rest)
            continue
        if line.startswith("[助手] "):
            skipping_tool_body = False
            rest = line[len("[助手] ") :]
            if not rest.startswith("[调用工具 "):
                dialogue_lines.append(rest)
            continue
        if line.startswith("[调用工具 ") or line in (
            "[助手]",
            "[助手（已中断）]",
            "<existing_memories>",
            "</existing_memories>",
            "<transcript>",
            "</transcript>",
        ):
            continue
        if not skipping_tool_body:
            dialogue_lines.append(line)
    return "\n".join(dialogue_lines)


def build_pre_compaction_flush_prompt(
    *, today_local: str, target_language: DominantLanguage | None = None
) -> str:
    """构造注入本地日期锚点、语种强制绑定、时间锚定与演化合并规则的 Flush 系统提示词。"""
    if target_language == "en":
        return (
            "You are a meticulous long-term memory extractor. The following earlier conversation "
            "prefix will soon move out of the active window after context compaction. Extract "
            "important durable facts or recent situational notes explicitly shared by the user "
            "that are not yet recorded in active memories.\n"
            f"Current local date: {today_local}\n\n"
            "Strictly follow these rules:\n"
            "1. Output ONLY a single valid JSON object in the form: "
            '{"operations": [{"action": "save", "text": "...", "category": "preference|profile|relationship|project|note", '
            '"keywords": ["..."], "replaces_ids": [], "pinned": false, "ttl_days": null, "expires_at": null}]} '
            'or archive stale entries via {"action": "archive", "memory_id": "m_..."}; output {"operations": []} if nothing new.\n'
            "2. Output language MUST be English for all extracted `text` and `keywords`. Preserve "
            "the user's exact proper nouns, product/place names, numbers, and concrete terms without "
            "translating into another language.\n"
            "3. NEVER save one-off microtasks, raw tool logs or stack traces, fleeting mood vents, "
            "or passwords/API keys/secrets.\n"
            "4. Time-bounded states & concrete date anchoring: temporary events or short-term states "
            "must use category='note' with either ttl_days (integer 1..365) or expires_at (YYYY-MM-DD, "
            "mutually exclusive with ttl_days), NOT permanent preference/relationship. Whenever the "
            "user uses relative time expressions (such as 'last month', 'three weeks ago', 'yesterday', "
            f"'next Tuesday'), anchor them to concrete calendar dates or months using {today_local} "
            "(e.g., '2023-04' or '2023-05-01'); NEVER leave bare relative time phrases.\n"
            "5. Keywords & incremental state/count evolution: set pinned=true for health allergies, "
            "dietary restrictions, or hard personal boundaries; provide 2-8 concise English keywords "
            "(combining exact terms and broader topic words). Whenever new dialogue adds to, subtracts "
            "from, or revises an existing quantity, collection, progress, plan, or fact, put the old "
            "ID(s) in `replaces_ids` and write the updated exact total and key details (NEVER drop prior "
            "numbers or write vague 'N+' — e.g. write '38 items total: originally 37, plus newly added ...') "
            "instead of creating an isolated fragment."
        )
    return (
        "你是一位严谨的长期记忆提取器。以下早期对话前缀即将在上下文压缩后移出活跃窗口，"
        "请从中捞出用户明确透露、但尚未记录在现有活跃记忆中的重要长期事实或近期动态便签。\n"
        f"当前本地日期：{today_local}\n\n"
        "严格遵守以下规则：\n"
        "1. 仅输出合法 JSON 对象，格式为 "
        '{"operations": [{"action": "save", "text": "...", "category": "preference|profile|relationship|project|note", '
        '"keywords": ["..."], "replaces_ids": [], "pinned": false, "ttl_days": null, "expires_at": null}]} '
        '或归档失效条目 {"action": "archive", "memory_id": "m_..."}；无遗漏时输出 {"operations": []}。\n'
        "2. 尊重用户的语种与语言习惯：`text` 与 `keywords` 必须使用用户对话所用的主要语种和表达习惯"
        "（例如用户用英文对话则用英文记录并保留英文关键词，用中文对话则用中文记录；中英混杂对话保留用户原话中的核心实体名称、专有名词或原始外文术语），"
        "严禁将原文人工翻译成另一种语言而丢失原文检索词。\n"
        "3. 严禁保存一次性微任务、原始工具日志/报错堆栈、瞬时情绪吐槽、凭据密钥。\n"
        "4. 防过度泛化与时间锚定：带有时间限定、单次心情或阶段性状态的约束（如今天感冒、本周赶工），"
        "一律记入 category='note' 并结合当前本地日期设置 ttl_days（1..365 整数）或 expires_at（YYYY-MM-DD，二者不可同时填），"
        "不得写为永久 preference 或 relationship；对话中的相对时间（如“上个月/last month”“三周前/three weeks ago”“下周二”）"
        f"必须对照当前本地日期（{today_local}）换算并写入具体年月或 YYYY-MM-DD 日期（如 2023-04 或 2023-05-01），禁止只写裸相对时间词。\n"
        "5. 关键词与演进合并：健康禁忌、过敏与核心底线请设 pinned=true；每条补充 2-8 个原语言/上位/场景 keywords（尽量兼顾用户原词与同义上位词）；"
        "当新对话对已有记忆中的数量、清单、进度、地点、计划或事实进行增减、修正或推翻时（如收藏数量新增、计划变更），"
        "必须在 `replaces_ids` 中填入旧记忆 ID，并在新 `text` 中算明并保留准确最新总量与明细（严禁丢弃原数字或只写模糊的“N+”，"
        "例如应写“共 38 枚：原有 37 枚 + 新增 1 枚……”），禁止另建孤立碎片条目。"
    )


def _format_flush_user_prompt(
    *,
    active_memories: Sequence[Memory],
    transcript: str,
    today_local: str,
    target_language: DominantLanguage | None = None,
) -> str:
    """组装包含本地日期、已有活跃记忆清单与待压缩对话前缀的用户提示词。"""
    memory_lines = [
        f"- [{memory.id}] ({memory.category}) {memory.text}"
        for memory in active_memories
    ]
    if target_language == "en":
        existing_block = (
            "\n".join(memory_lines) if memory_lines else "(no active memories yet)"
        )
        return (
            f"Current local date: {today_local}\n"
            f"<existing_memories>\n{existing_block}\n</existing_memories>\n\n"
            f"<transcript>\n{transcript}\n</transcript>"
        )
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
    target_language: DominantLanguage | None = None,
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

    resolved_language = target_language or detect_dominant_language(
        _extract_dialogue_from_transcript(transcript)
    )
    flush_request = ModelInput(
        instructions=build_pre_compaction_flush_prompt(
            today_local=today_local, target_language=resolved_language
        ),
        messages=(
            UserMessage(
                message_id=uuid4().hex,
                content=(
                    TextContent(
                        text=_format_flush_user_prompt(
                            active_memories=active_memories,
                            transcript=transcript,
                            today_local=today_local,
                            target_language=resolved_language,
                        )
                    ),
                ),
            ),
        ),
        tools=(),
        ephemeral_tool_images=(),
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

        prefix_language = detect_messages_language(ctx.prefix)
        flush_result = await run_pre_compaction_flush(
            ctx.model,
            ctx.stop,
            memory_store=memory_store,
            active_memories=memory_store.list_active(),
            transcript=flush_transcript,
            today_local=resolved_today,
            source_entry_id=flush_source_entry_id,
            target_language=prefix_language,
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
