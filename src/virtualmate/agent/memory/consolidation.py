"""提供用户可控触发的增量记忆整理编排器与窄存储协议，零持久化与轨迹依赖。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import TextContent, UserMessage

from ..context import DominantLanguage, detect_dominant_language
from ..provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantSnapshot,
    AssistantStartEvent,
)

type ConsolidationCategory = Literal[
    "preference", "profile", "relationship", "project", "note"
]
type ConsolidationStatus = Literal["ok", "cancelled", "error"]
type ConsolidationErrorType = Literal[
    "interrupted", "model_error", "validation_error", "unexpected_error"
]

_CATEGORY_ORDER: tuple[ConsolidationCategory, ...] = (
    "profile",
    "preference",
    "relationship",
    "project",
    "note",
)
_CATEGORY_LABELS: dict[ConsolidationCategory, str] = {
    "profile": "个人事实 (profile)",
    "preference": "偏好 (preference)",
    "relationship": "互动约定 (relationship)",
    "project": "长期事项 (project)",
    "note": "近期便签 (note)",
}
_CATEGORY_LABELS_EN: dict[ConsolidationCategory, str] = {
    "profile": "Profile Facts (profile)",
    "preference": "Preferences (preference)",
    "relationship": "Relationship & Conventions (relationship)",
    "project": "Long-Term Projects (project)",
    "note": "Recent Notes (note)",
}
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)

CONSOLIDATION_SYSTEM_PROMPT_EN_TEMPLATE = """You are a cautious, restrained character long-term memory consolidator. Output ONLY a strict JSON incremental consolidation plan; NEVER rewrite everything from scratch.
Current local date: {today_local}

Review the given active memories for these four tasks:
1. Fragment Merging: Merge scattered memories on the same topic into one clear, concise memory and list the superseded old IDs in `replaces_ids`. Output language MUST be English for all merged `text` and `keywords` (preserving exact proper nouns and original terms).
2. Cross-Category Conflict & Incremental Count Resolution: When resolving old/new conflicts or incremental updates (e.g., additions to a tracked count/collection/list or revised plans), compute and state the exact updated total and breakdown clearly (NEVER drop an existing count/number or rewrite it as a vague "N+" — e.g., merging 37 + 1 added item MUST explicitly state 38 and its breakdown), and preserve concrete calendar date anchors without degrading them to vague relative words.
3. `note` Promotion & Cleanup: Promote `note` entries that represent durable facts/habits/projects to `profile`/`preference`/`project`/`relationship`; place clearly expired, completed, or one-off low-value items into `archives`.
4. Keyword Enrichment: Add 2-8 concise English core/broader-category keywords for long-tail memories lacking search shims (by replacing single items via `merges`).

Strict Constraints:
- Output ONLY a single JSON object in the format: {{"merges": [...], "archives": [...]}} with NO prose or Markdown fences.
- Each item in `merges` must include: `replaces_ids` (non-empty array of IDs), `text` (1-500 chars), `category` (`profile`/`preference`/`relationship`/`project`/`note`), `keywords` (optional, max 8), `pinned` (optional boolean), `expires_at` (optional `YYYY-MM-DD`, only for `note`) or `ttl_days` (optional integer `1..365`, only for `note`, mutually exclusive with `expires_at`).
- Each item in `archives` must include: `memory_id`.
- Any memory not named in `merges` or `archives` is preserved 100% verbatim in code.
- Memories with `pinned: true` must NEVER be placed into `archives` alone; if included in `merges`, pinned status is automatically inherited.
- NEVER write secrets, credentials, raw stack traces, or tool logs into `text` or `keywords`.
- If no changes are needed, output: {{"merges": [], "archives": []}}."""

CONSOLIDATION_SYSTEM_PROMPT_TEMPLATE = """你是一位谨慎、克制的角色长期记忆整理助手，只输出严格 JSON 增量操作计划，绝不全量重写。
当前本地日期：{today_local}

请围绕以下四项任务审视给定记忆：
1. 碎片合并：将同一主题的多条零散记忆合并为更清晰精炼的一条，并在 `replaces_ids` 中列出被替换的旧记忆 ID；合并时尊重原记忆与用户的语种和表达习惯，保留原文核心实体与术语，不得把英文记忆硬译成中文或丢失原文关键词。
2. 跨区冲突消解与数量演进合并：发现同分类或跨分类的新旧冲突、增量更新（例如既有数量/藏品/次数后续又有新增或变动、方案调整）时，必须算明并保留准确的最新总量与构成明细（严禁在合并时丢弃原数值或改写为模糊的“N+”，如原有 37 + 新增 1 须明确写为 38 及构成），并保留具体年月/日期锚点，不得退化为模糊的相对时间词。
3. `note` 升级与清理：将已沉淀为长期事实/习惯/项目的 `note` 升级至 `profile`/`preference`/`project`/`relationship`；将明确过期、已完成或无长期价值的一次性/过度泛化条目放入 `archives`。
4. `keywords` 补强：为缺少检索词垫片的长尾记忆补充 2–8 个原语种及上位/场景 keywords（通过 `merges` 替换单条更新 `keywords`）。

严格约束：
- 仅输出一个 JSON 对象，格式为：{{"merges": [...], "archives": [...]}}，禁止输出任何解释文字或 Markdown。
- `merges` 中每项包含：`replaces_ids`（非空 ID 数组）、`text`（1–500 字符）、`category`（`profile`/`preference`/`relationship`/`project`/`note`）、`keywords`（可选，最多 8 个）、`pinned`（可选布尔值）、`expires_at`（可选 `YYYY-MM-DD`，仅 `note` 可用）或 `ttl_days`（可选 `1..365` 整数，仅 `note` 可用，与 `expires_at` 互斥）。
- `archives` 中每项包含：`memory_id`。
- 凡未在 `merges` 或 `archives` 中点名的记忆，代码层将 100% 原样保留。
- 标有 `pinned: true` 的记忆严禁单独放入 `archives`；若参与 `merges`，新记忆会自动继承置顶。
- 严禁在 `text` 或 `keywords` 中写入密钥、凭据、原始错误堆栈或工具日志。
- 若无需任何调整，输出：{{"merges": [], "archives": []}}。"""


@dataclass(frozen=True)
class ConsolidationMemoryItem:
    """供整理编排器消费的只读活跃记忆快照，隔离仓储模型细节。"""

    id: str
    category: ConsolidationCategory
    text: str
    keywords: tuple[str, ...] = ()
    pinned: bool = False
    created_at: str = ""
    updated_at: str = ""
    expires_at: str | None = None


class ConsolidationMergePayload(BaseModel):
    """描述整理模型生成的单条增量合并或演化替换指令。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    replaces_ids: Annotated[tuple[str, ...], Field(min_length=1)]
    text: str
    category: ConsolidationCategory
    keywords: tuple[str, ...] = ()
    pinned: bool = False
    expires_at: str | None = None
    ttl_days: int | None = None

    @field_validator("replaces_ids")
    @classmethod
    def _validate_replaces_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验合并来源记忆标识均为非空白字符串。"""
        if any(not item.strip() for item in value):
            raise ValueError("合并来源记忆标识不能为空。")
        return value


class ConsolidationArchivePayload(BaseModel):
    """描述整理模型生成的单条软归档指令。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    memory_id: str

    @field_validator("memory_id")
    @classmethod
    def _validate_memory_id(cls, value: str) -> str:
        """校验待归档记忆标识为非空白字符串。"""
        if not value.strip():
            raise ValueError("待归档记忆标识不能为空。")
        return value


class ConsolidationPlanPayload(BaseModel):
    """承载单批次或合并后的增量记忆整理 JSON 计划。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    merges: tuple[ConsolidationMergePayload, ...] = ()
    archives: tuple[ConsolidationArchivePayload, ...] = ()


@dataclass(frozen=True)
class ConsolidationStepOutcome:
    """记录记忆整理编排执行的终态、计数统计、熔断状态与提示信息。"""

    status: ConsolidationStatus
    merged_source_count: int = 0
    created_count: int = 0
    archived_count: int = 0
    created_ids: tuple[str, ...] = ()
    archived_ids: tuple[str, ...] = ()
    circuit_breaker_tripped: bool = False
    message: str | None = None
    error_type: ConsolidationErrorType | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None


class ConsolidationMemoryStore(Protocol):
    """供记忆整理编排器读取活跃记忆并单事务提交增量计划的窄协议。"""

    def list_active(self) -> Sequence[ConsolidationMemoryItem]:
        """返回待整理角色当前全部活跃记忆条目。"""
        ...

    def apply_consolidation(
        self, plan: ConsolidationPlanPayload, *, today_local: str
    ) -> ConsolidationStepOutcome:
        """在单事务内执行硬护栏校验并原子提交增量合并与归档计划。"""
        ...


def _build_consolidation_batches(
    memories: Sequence[ConsolidationMemoryItem], *, batch_size: int
) -> list[list[ConsolidationMemoryItem]]:
    """按固定分类顺序分组记忆；超限时按分类切分并分批，避免跨批重复。"""
    grouped: dict[ConsolidationCategory, list[ConsolidationMemoryItem]] = {
        cat: [] for cat in _CATEGORY_ORDER
    }
    for item in memories:
        grouped[item.category].append(item)

    if len(memories) <= batch_size:
        combined: list[ConsolidationMemoryItem] = []
        for cat in _CATEGORY_ORDER:
            combined.extend(grouped[cat])
        return [combined] if combined else []

    batches: list[list[ConsolidationMemoryItem]] = []
    for cat in _CATEGORY_ORDER:
        items = grouped[cat]
        for start in range(0, len(items), batch_size):
            batches.append(items[start : start + batch_size])
    return batches


def _format_batch_prompt(
    batch: Sequence[ConsolidationMemoryItem],
    *,
    target_language: DominantLanguage | None = None,
) -> str:
    """将单批活跃记忆按分类标题与结构化 JSON 行格式化为整理输入。"""
    grouped: dict[ConsolidationCategory, list[ConsolidationMemoryItem]] = {
        cat: [] for cat in _CATEGORY_ORDER
    }
    for item in batch:
        grouped[item.category].append(item)

    labels = _CATEGORY_LABELS_EN if target_language == "en" else _CATEGORY_LABELS
    header = (
        "Review the following active memories and generate an incremental consolidation plan:"
        if target_language == "en"
        else "以下是需要你审查并生成增量整理计划的活跃记忆："
    )
    sections: list[str] = [header]
    for cat in _CATEGORY_ORDER:
        items = grouped[cat]
        if not items:
            continue
        sections.append(f"\n### {labels[cat]}")
        for item in items:
            record: dict[str, object] = {
                "id": item.id,
                "category": item.category,
                "text": item.text,
                "keywords": list(item.keywords),
                "pinned": item.pinned,
            }
            if item.expires_at is not None:
                record["expires_at"] = item.expires_at
            if item.created_at:
                record["created_at"] = item.created_at[:10]
            sections.append(json.dumps(record, ensure_ascii=False))
    return "\n".join(sections)


def _snapshot_text(snapshot: AssistantSnapshot) -> str:
    """拼接助手终态快照中的全部文本内容块。"""
    return "".join(
        block.text for block in snapshot.content if isinstance(block, TextContent)
    )


def _parse_plan_json(raw_text: str) -> ConsolidationPlanPayload:
    """剥离可选 Markdown 代码块围栏并严格校验增量整理计划 JSON。"""
    stripped = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(stripped)
    candidate = fence_match.group(1).strip() if fence_match is not None else stripped
    return ConsolidationPlanPayload.model_validate_json(candidate)


def _format_success_message(outcome: ConsolidationStepOutcome) -> str:
    """根据合并与归档统计生成可读的整理结果回显文案。"""
    if outcome.message:
        return outcome.message
    standalone_archived = max(0, outcome.archived_count - outcome.merged_source_count)
    if outcome.created_count == 0 and outcome.archived_count == 0:
        return "记忆整理完成，当前记忆已足够精炼，无需调整。"
    parts: list[str] = []
    if outcome.merged_source_count > 0 or outcome.created_count > 0:
        parts.append(
            f"已将 {outcome.merged_source_count} 条记忆合并为 {outcome.created_count} 条"
        )
    if standalone_archived > 0:
        parts.append(f"归档 {standalone_archived} 条记录")
    summary = "，".join(parts) if parts else f"已更新 {outcome.archived_count} 条记录"
    return f"{summary}，可在「已归档」随时恢复。"


async def run_memory_consolidation(
    model: Model,
    stop: asyncio.Event,
    *,
    store: ConsolidationMemoryStore,
    today_local: str,
    batch_size: int = 25,
) -> ConsolidationStepOutcome:
    """执行分批增量记忆整理，流式结束后拦截取消并单事务提交 4 条硬护栏校验。"""
    if batch_size < 1:
        raise ValueError("batch_size 必须为正整数。")
    if stop.is_set():
        return ConsolidationStepOutcome(
            status="cancelled",
            message="记忆整理已取消，未写入任何变更。",
            error_type="interrupted",
        )

    active_memories = list(store.list_active())
    if len(active_memories) <= 1:
        return ConsolidationStepOutcome(
            status="ok",
            message="当前记忆条目较少，无需整理。",
        )

    batches = _build_consolidation_batches(active_memories, batch_size=batch_size)
    system_prompt = CONSOLIDATION_SYSTEM_PROMPT_TEMPLATE.format(today_local=today_local)
    all_merges: list[ConsolidationMergePayload] = []
    all_archives: list[ConsolidationArchivePayload] = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_tokens = 0
    has_usage = False
    has_cached_usage = False
    last_model: str | None = None

    for batch in batches:
        if stop.is_set():
            return ConsolidationStepOutcome(
                status="cancelled",
                message="记忆整理已取消，未写入任何变更。",
                error_type="interrupted",
                model=last_model,
                input_tokens=total_input_tokens if has_usage else None,
                output_tokens=total_output_tokens if has_usage else None,
                cached_tokens=total_cached_tokens if has_cached_usage else None,
            )

        batch_lang = detect_dominant_language("\n".join(item.text for item in batch))
        batch_instructions = (
            CONSOLIDATION_SYSTEM_PROMPT_EN_TEMPLATE.format(today_local=today_local)
            if batch_lang == "en"
            else system_prompt
        )
        request = ModelInput(
            instructions=batch_instructions,
            messages=(
                UserMessage(
                    message_id=uuid4().hex,
                    content=(
                        TextContent(
                            text=_format_batch_prompt(batch, target_language=batch_lang)
                        ),
                    ),
                ),
            ),
            tools=(),
        )

        terminal: AssistantSnapshot | None = None
        saw_error_event = False
        failed_exception = False
        async with aclosing(model.stream_response(request, stop)) as stream:
            try:
                async for event in stream:
                    match event:
                        case AssistantStartEvent(partial=partial):
                            last_model = partial.model or last_model
                        case AssistantDoneEvent(message=message):
                            terminal = message
                            break
                        case AssistantErrorEvent(error=message):
                            terminal = message
                            saw_error_event = True
                            break
                        case _:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception:
                failed_exception = True

        if terminal is not None:
            last_model = terminal.model or last_model
            if terminal.usage is not None:
                total_input_tokens += terminal.usage.input_tokens
                total_output_tokens += terminal.usage.output_tokens
                has_usage = True
                if terminal.usage.cached_tokens is not None:
                    total_cached_tokens += terminal.usage.cached_tokens
                    has_cached_usage = True

        if stop.is_set() or (
            terminal is not None and terminal.finish_reason == "interrupted"
        ):
            return ConsolidationStepOutcome(
                status="cancelled",
                message="记忆整理已取消，未写入任何变更。",
                error_type="interrupted",
                model=last_model,
                input_tokens=total_input_tokens if has_usage else None,
                output_tokens=total_output_tokens if has_usage else None,
                cached_tokens=total_cached_tokens if has_cached_usage else None,
            )

        if (
            failed_exception
            or saw_error_event
            or terminal is None
            or terminal.finish_reason == "error"
        ):
            return ConsolidationStepOutcome(
                status="error",
                message="记忆整理模型调用失败，未写入任何变更。",
                error_type="model_error",
                model=last_model,
                input_tokens=total_input_tokens if has_usage else None,
                output_tokens=total_output_tokens if has_usage else None,
                cached_tokens=total_cached_tokens if has_cached_usage else None,
            )

        try:
            batch_plan = _parse_plan_json(_snapshot_text(terminal))
        except (ValidationError, ValueError):
            return ConsolidationStepOutcome(
                status="error",
                message="记忆整理返回的计划格式无效，未写入任何变更。",
                error_type="validation_error",
                model=last_model,
                input_tokens=total_input_tokens if has_usage else None,
                output_tokens=total_output_tokens if has_usage else None,
                cached_tokens=total_cached_tokens if has_cached_usage else None,
            )

        all_merges.extend(batch_plan.merges)
        all_archives.extend(batch_plan.archives)

    if stop.is_set():
        return ConsolidationStepOutcome(
            status="cancelled",
            message="记忆整理已取消，未写入任何变更。",
            error_type="interrupted",
            model=last_model,
            input_tokens=total_input_tokens if has_usage else None,
            output_tokens=total_output_tokens if has_usage else None,
            cached_tokens=total_cached_tokens if has_cached_usage else None,
        )

    combined_plan = ConsolidationPlanPayload(
        merges=tuple(all_merges),
        archives=tuple(all_archives),
    )
    try:
        applied = store.apply_consolidation(combined_plan, today_local=today_local)
    except ValueError as exc:
        return ConsolidationStepOutcome(
            status="error",
            message=str(exc),
            error_type="validation_error",
            model=last_model,
            input_tokens=total_input_tokens if has_usage else None,
            output_tokens=total_output_tokens if has_usage else None,
            cached_tokens=total_cached_tokens if has_cached_usage else None,
        )

    resolved_input = total_input_tokens if has_usage else applied.input_tokens
    resolved_output = total_output_tokens if has_usage else applied.output_tokens
    resolved_cached = total_cached_tokens if has_cached_usage else applied.cached_tokens
    resolved_model = last_model or applied.model

    if applied.circuit_breaker_tripped or applied.status == "error":
        return ConsolidationStepOutcome(
            status="error",
            merged_source_count=0,
            created_count=0,
            archived_count=0,
            created_ids=(),
            archived_ids=(),
            circuit_breaker_tripped=applied.circuit_breaker_tripped,
            message=applied.message or "记忆整理触发保护限制，未写入任何变更。",
            error_type=applied.error_type or "validation_error",
            model=resolved_model,
            input_tokens=resolved_input,
            output_tokens=resolved_output,
            cached_tokens=resolved_cached,
        )

    return ConsolidationStepOutcome(
        status="ok",
        merged_source_count=applied.merged_source_count,
        created_count=applied.created_count,
        archived_count=applied.archived_count,
        created_ids=applied.created_ids,
        archived_ids=applied.archived_ids,
        circuit_breaker_tripped=False,
        message=_format_success_message(applied),
        model=resolved_model,
        input_tokens=resolved_input,
        output_tokens=resolved_output,
        cached_tokens=resolved_cached,
    )
