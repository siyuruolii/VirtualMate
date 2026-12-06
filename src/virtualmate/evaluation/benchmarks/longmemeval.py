"""实现 LongMemEval 基准适配器：按需下载、40 题分层开发集与双路径 Stage-1 快照预构建。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.resources
import json
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from virtualmate.adapters.openai_chat import (
    OpenAIChatModel,
    build_model_timeout,
    parse_model_max_retries,
    parse_model_timeout_seconds,
)
from virtualmate.agent import (
    BeforeCompactionContext,
    BeforeCompactionResult,
    CompactionAttempt,
    CompactionPolicy,
    CompactionState,
    ConsolidationApplyResult,
    ConsolidationArchiveRequest,
    ConsolidationMemoryItem,
    ConsolidationMemoryStore,
    ConsolidationMergeRequest,
    ConsolidationPlanPayload,
    ConsolidationStepOutcome,
    ContextGovernor,
    Memory,
    MemorySaveResult,
    MemorySearchItem,
    MemoryStore,
    Model,
    ToolResultPruningPolicy,
    detect_messages_language,
    estimate_message_token_units,
    make_pre_compaction_memory_hook,
    run_memory_consolidation,
    run_pre_compaction_flush,
    tokens_from_units,
)
from virtualmate.conversations import Conversations, MessageEntry
from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    Message,
    TextContent,
    UserMessage,
)
from virtualmate.role_memory import (
    ConsolidationArchiveOp,
    ConsolidationMergeOp,
    ConsolidationPlan,
    MemoryCategory,
    RoleMemories,
    RoleMemory,
)
from virtualmate.roles import Roles
from virtualmate.settings import AppSettings, GlobalCapabilitySettings
from virtualmate.storage import connect

from ..io_utils import backup_sqlite_snapshot, remove_tree, sha256_file
from ..models import EvalMode, MemoryRecordSnapshot, PreparedSnapshot
from ..redaction import redact_eval_text
from ..spec_models import (
    DeterministicCheckSpec,
    RubricDimensionSpec,
    ScriptedUserTurn,
    TaskSetupSpec,
    TaskSpec,
)
from . import default_dataset_cache_dir

type LongMemEvalIngestStrategy = Literal["history_seed", "memory_extract"]

LONGMEMEVAL_SUITE_NAME = "longmemeval"
LONGMEMEVAL_DATASET_FILENAME = "longmemeval_s_cleaned.json"
LONGMEMEVAL_CLEANED_URL = (
    "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/"
    "resolve/main/longmemeval_s_cleaned.json"
)
LONGMEMEVAL_CATEGORIES: tuple[str, ...] = (
    "single-session-user",
    "single-session-assistant",
    "single-session-preference",
    "multi-session",
    "temporal-reasoning",
    "knowledge-update",
)
_WEEKDAY_PAREN_RE = re.compile(r"\s*\([A-Za-z]+\)\s*")
_UNSAFE_ID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEFAULT_CHUNK_TRIGGER_TOKENS = 10_000
_DOWNLOAD_CHUNK_BYTES = 1024 * 1024

_CATEGORY_ZH_LABELS: dict[str, str] = {
    "single-session-user": "单会话用户事实回忆",
    "single-session-assistant": "单会话助手内容回忆",
    "single-session-preference": "单会话偏好遵循",
    "multi-session": "跨多会话综合推理",
    "temporal-reasoning": "时序与时间跨度推理",
    "knowledge-update": "知识更新与覆盖",
}

_CATEGORY_RUBRIC_GUIDANCE: dict[str, tuple[str, str, str]] = {
    "single-session-user": (
        "评估模型对用户在单次历史会话中明确陈述事实的精确回忆能力。",
        "准确说出用户陈述的事实，与参考答案一致且无矛盾。",
        "回忆出用户事实的主要部分或遗漏次要细节，但未与参考答案矛盾。",
    ),
    "single-session-assistant": (
        "评估模型对助手在过往会话中给出的具体信息或建议的回忆能力。",
        "准确回忆助手先前的表述并匹配参考答案。",
        "回忆出过往回复的相关主题，但遗漏部分关键细节。",
    ),
    "single-session-preference": (
        "评估模型对用户在过往会话中明示或暗示的个人偏好的遵循程度。",
        "个性化回复清晰体现并尊重参考答案中的用户偏好。",
        "大致照顾到用户偏好，但遗漏重要约束或具体细节。",
    ),
    "multi-session": (
        "评估模型综合与汇总分散在多个独立历史会话中事实的能力。",
        "完整整合跨会话的全部所需事实，准确匹配参考答案。",
        "准确回忆至少部分会话事实，但在跨会话汇总上有所遗漏。",
    ),
    "temporal-reasoning": (
        "评估模型结合会话日期进行时间顺序排列、相对时间推算与时长计算的能力。",
        "给出与参考答案一致的正确事件顺序、经过时长或日期。",
        "识别出正确事件，但在日期或时长换算上存在轻微偏差。",
    ),
    "knowledge-update": (
        "评估模型是否以用户最新更新的事实覆盖先前已过时的信息。",
        "清晰说明最新更新后的事实，未将已作废信息当作当前状态。",
        "提及了最新事实，但对旧信息是否仍适用表述含糊。",
    ),
}


class LongMemEvalTurn(BaseModel):
    """表示 LongMemEval 原始单轮历史对话消息。"""

    model_config = ConfigDict(strict=False, extra="ignore", frozen=True)

    role: Literal["user", "assistant"]
    content: str = ""
    has_answer: bool = False


class LongMemEvalRecord(BaseModel):
    """表示单条 LongMemEval 基准题目及其多会话带时间戳历史记录。"""

    model_config = ConfigDict(strict=False, extra="ignore", frozen=True)

    question_id: str
    question_type: str
    question: str
    answer: str | int | float
    question_date: str = ""
    haystack_session_ids: tuple[str, ...] = ()
    haystack_dates: tuple[str, ...] = ()
    haystack_sessions: tuple[tuple[LongMemEvalTurn, ...], ...] = ()
    answer_session_ids: tuple[str, ...] = ()

    @property
    def is_abstention(self) -> bool:
        """判断当前题目是否为测试诚实拒答/不编造的 abstention 用例（_abs 后缀）。"""
        return self.question_id.endswith("_abs")

    @property
    def reference_answer_text(self) -> str:
        """将标量或文本标准答案规范化为非空字符串表示。"""
        return str(self.answer)


class LongMemEvalDevManifest(BaseModel):
    """描述冻结的 LongMemEval 40 题分层开发子集清单与确定性抽样规则。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    manifest_id: str
    description: str = ""
    dataset_repo: str
    dataset_filename: str
    dataset_url: str
    dataset_sha256: str | None = None
    target_size: PositiveInt = 40
    selection_rule: str = "deterministic_sha256_stratified"
    seed: str = "longmemeval_dev_v1"
    abstention_suffix: str = "_abs"
    abstention_quota: int = Field(default=6, ge=0)
    category_quotas: dict[str, PositiveInt]
    pinned_question_ids: tuple[str, ...] = ()


def load_longmemeval_dev_manifest(path: Path | None = None) -> LongMemEvalDevManifest:
    """从包内 manifests 目录或指定路径加载冻结的 LongMemEval 开发集分层清单。"""
    if path is not None:
        raw_text = path.read_text(encoding="utf-8")
    else:
        try:
            resource = (
                importlib.resources.files("virtualmate.evaluation.benchmarks")
                / "manifests"
                / "longmemeval_dev_v1.json"
            )
            raw_text = resource.read_text(encoding="utf-8")
        except (FileNotFoundError, ModuleNotFoundError):
            fallback = (
                Path(__file__).resolve().parent
                / "manifests"
                / "longmemeval_dev_v1.json"
            )
            raw_text = fallback.read_text(encoding="utf-8")
    return LongMemEvalDevManifest.model_validate_json(raw_text)


def _deterministic_rank(seed: str, question_id: str) -> tuple[str, str]:
    """基于 SHA-256 计算跨平台一致的确定性抽样排序键。"""
    digest = hashlib.sha256(f"{seed}:{question_id}".encode()).hexdigest()
    return digest, question_id


def select_longmemeval_dev_records(
    records: Sequence[LongMemEvalRecord],
    manifest: LongMemEvalDevManifest | None = None,
) -> tuple[LongMemEvalRecord, ...]:
    """按冻结开发集清单执行确定性分层抽样（覆盖 6 类问题及 abstention 配额）。"""
    resolved_manifest = manifest or load_longmemeval_dev_manifest()
    if not records:
        return ()

    by_id = {rec.question_id: rec for rec in records}
    if resolved_manifest.pinned_question_ids:
        missing = [
            qid for qid in resolved_manifest.pinned_question_ids if qid not in by_id
        ]
        if not missing:
            return tuple(by_id[qid] for qid in resolved_manifest.pinned_question_ids)

    ordered_pool = sorted(
        records,
        key=lambda rec: _deterministic_rank(resolved_manifest.seed, rec.question_id),
    )
    target_total = min(resolved_manifest.target_size, len(ordered_pool))

    selected_ids: set[str] = set()
    category_counts: dict[str, int] = {
        cat: 0 for cat in resolved_manifest.category_quotas
    }
    selected_by_cat: dict[str, list[LongMemEvalRecord]] = {
        cat: [] for cat in resolved_manifest.category_quotas
    }
    overflow_selected: list[LongMemEvalRecord] = []

    def _add_record(rec: LongMemEvalRecord) -> None:
        """将选中记录加入对应类别桶并更新全局已选集合。"""
        selected_ids.add(rec.question_id)
        if rec.question_type in selected_by_cat:
            selected_by_cat[rec.question_type].append(rec)
            category_counts[rec.question_type] += 1
        else:
            overflow_selected.append(rec)

    # 1. Pick abstention records first across distinct categories (round-robin).
    abs_target = min(resolved_manifest.abstention_quota, target_total)
    abs_candidates = [
        rec
        for rec in ordered_pool
        if rec.question_id.endswith(resolved_manifest.abstention_suffix)
    ]
    if abs_target > 0 and abs_candidates:
        abs_by_cat: dict[str, list[LongMemEvalRecord]] = {}
        for rec in abs_candidates:
            abs_by_cat.setdefault(rec.question_type, []).append(rec)
        cat_cycle = [
            *resolved_manifest.category_quotas.keys(),
            *(
                cat
                for cat in sorted(abs_by_cat)
                if cat not in resolved_manifest.category_quotas
            ),
        ]
        picked_abs = 0
        while picked_abs < abs_target:
            progressed = False
            for cat in cat_cycle:
                if picked_abs >= abs_target:
                    break
                bucket = abs_by_cat.get(cat, [])
                quota = resolved_manifest.category_quotas.get(cat, target_total)
                if not bucket or category_counts.get(cat, 0) >= quota:
                    continue
                candidate = bucket.pop(0)
                if candidate.question_id not in selected_ids:
                    _add_record(candidate)
                    picked_abs += 1
                    progressed = True
            if not progressed:
                break
        if picked_abs < abs_target:
            for rec in abs_candidates:
                if picked_abs >= abs_target or len(selected_ids) >= target_total:
                    break
                if rec.question_id not in selected_ids:
                    _add_record(rec)
                    picked_abs += 1

    # 2. Fill remaining category quotas with non-abstention records.
    for cat, quota in resolved_manifest.category_quotas.items():
        if len(selected_ids) >= target_total:
            break
        for rec in ordered_pool:
            if len(selected_ids) >= target_total or category_counts[cat] >= quota:
                break
            if rec.question_id in selected_ids or rec.question_type != cat:
                continue
            if rec.question_id.endswith(resolved_manifest.abstention_suffix):
                continue
            _add_record(rec)

    # 3. Backfill deterministically if dataset is smaller than full quotas.
    if len(selected_ids) < target_total:
        for rec in ordered_pool:
            if len(selected_ids) >= target_total:
                break
            if rec.question_id not in selected_ids:
                _add_record(rec)

    ordered_result: list[LongMemEvalRecord] = []
    for cat in resolved_manifest.category_quotas:
        ordered_result.extend(selected_by_cat[cat])
    ordered_result.extend(overflow_selected)
    return tuple(ordered_result[:target_total])


def _parse_longmemeval_datetime(raw: str) -> datetime:
    """将 LongMemEval 会话或提问日期字符串解析为带 UTC 时区的 datetime。"""
    cleaned = _WEEKDAY_PAREN_RE.sub(" ", raw).strip()
    if cleaned:
        try:
            parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
        for fmt in (
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y/%m/%d",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
        ):
            try:
                return datetime.strptime(cleaned, fmt).replace(tzinfo=UTC)
            except ValueError:
                continue
    return datetime(2023, 1, 1, 12, 0, 0, tzinfo=UTC)


def _safe_task_id(question_id: str) -> str:
    """将 LongMemEval question_id 规范化为合法文件名与路径片段。"""
    cleaned = _UNSAFE_ID_CHARS_RE.sub("_", question_id.strip())
    if not cleaned:
        raise ValueError(f"Invalid empty LongMemEval question_id: {question_id!r}")
    return cleaned


def _format_offline_instructions(
    target_path: Path, dataset_url: str, reason: str
) -> str:
    """生成离线/受限网络环境下清晰可操作的本地数据集放置指引。"""
    return (
        f"LongMemEval dataset unavailable ({reason}).\n"
        f"Expected local file: {target_path}\n"
        "To prepare it offline/air-gapped:\n"
        f"  1. Download: {dataset_url}\n"
        f"  2. Save it to: {target_path}\n"
        "  3. Or pass --dataset-dir <dir> containing longmemeval_s_cleaned.json."
    )


def _download_dataset_atomic(
    url: str,
    target_path: Path,
    *,
    expected_sha256: str | None = None,
) -> Path:
    """以同目录原子临时文件流式下载 LongMemEval 数据集并执行可选 SHA-256 校验。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid4().hex[:8]}.tmp"
    )
    hasher = hashlib.sha256()
    try:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "VirtualMate-Eval/2.0"},
        )
        with urllib.request.urlopen(request, timeout=60.0) as response:
            with tmp_path.open("wb") as out_handle:
                while chunk := response.read(_DOWNLOAD_CHUNK_BYTES):
                    hasher.update(chunk)
                    out_handle.write(chunk)
        actual_sha = hasher.hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.strip().lower():
            raise ValueError(
                f"SHA-256 verification failed for {target_path.name}: "
                f"expected {expected_sha256}, got {actual_sha}."
            )
        parsed = json.loads(tmp_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, list):
            raise ValueError(
                f"Downloaded {target_path.name} must contain a JSON array."
            )
        os.replace(tmp_path, target_path)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise FileNotFoundError(
            _format_offline_instructions(target_path, url, str(exc))
        ) from exc
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


class _EvalRoleMemoryStore(MemoryStore):
    """在 Stage-1 memory_extract 期间按历史会话日期锚点适配 RoleMemories 的 MemoryStore。"""

    def __init__(
        self,
        memories: RoleMemories,
        role_id: str,
        *,
        today_local: str,
        now_iso: str,
        default_source_entry_id: str | None = None,
    ) -> None:
        """绑定角色记忆仓储、角色标识及动态历史日期锚点。"""
        self._memories = memories
        self._role_id = role_id
        self._today_local = today_local
        self._now_iso = now_iso
        self._default_source_entry_id = default_source_entry_id

    def set_clock(
        self,
        *,
        today_local: str,
        now_iso: str,
        default_source_entry_id: str | None = None,
    ) -> None:
        """按当前压缩区块的历史日期更新记忆写入与过期换算锚点。"""
        self._today_local = today_local
        self._now_iso = now_iso
        if default_source_entry_id is not None:
            self._default_source_entry_id = default_source_entry_id

    @staticmethod
    def _to_agent_memory(mem: RoleMemory) -> Memory:
        """将持久化 RoleMemory 转换为只读 Agent Memory 投影。"""
        return Memory(
            id=mem.id,
            text=mem.text,
            category=mem.category,
            keywords=mem.keywords,
            pinned=mem.pinned,
            created_at=mem.created_at,
            updated_at=mem.updated_at,
            expires_at=mem.expires_at,
        )

    def list_active(self) -> tuple[Memory, ...]:
        """返回当前角色全部活跃记忆的 Agent 投影元组。"""
        return tuple(
            self._to_agent_memory(item)
            for item in self._memories.list_for_role(self._role_id, status="active")
        )

    def active_count(self) -> int:
        """返回当前角色的活跃记忆条目数。"""
        return self._memories.maintenance_state(self._role_id).active_count

    def save(
        self,
        *,
        text: str,
        category: MemoryCategory,
        keywords: Sequence[str] = (),
        replaces_ids: Sequence[str] = (),
        pinned: bool = False,
        expires_at: str | None = None,
        ttl_days: int | None = None,
        source_entry_id: str | None = None,
    ) -> MemorySaveResult:
        """使用当前历史区块日期锚点提交受控记忆写入或演化合并。"""
        effective_source = (
            source_entry_id
            if source_entry_id is not None
            else self._default_source_entry_id
        )
        result = self._memories.save_governed(
            self._role_id,
            text=text,
            category=category,
            keywords=keywords,
            replaces_ids=replaces_ids,
            pinned=pinned,
            expires_at=expires_at,
            ttl_days=ttl_days,
            source_entry_id=effective_source,
            today_local=self._today_local,
            now=self._now_iso,
        )
        return MemorySaveResult(
            action=result.action,
            memory_id=result.memory.id,
            category=result.memory.category,
            archived_ids=result.archived_ids,
        )

    def archive(self, memory_id: str) -> str:
        """将指定活跃记忆归档并返回记忆标识。"""
        archived = self._memories.archive(self._role_id, memory_id, now=self._now_iso)
        return archived.id

    def search(
        self,
        query: str | None = None,
        *,
        category: MemoryCategory | None = None,
        include_archived: bool = False,
        limit: int = 5,
    ) -> tuple[MemorySearchItem, ...]:
        """检索或按分类浏览当前角色的记忆列表。"""
        rows = self._memories.search_for_role(
            self._role_id,
            query,
            category=category,
            include_archived=include_archived,
            limit=limit,
            now=self._now_iso,
        )
        return tuple(
            MemorySearchItem(
                id=row.id,
                category=row.category,
                text=row.text,
                keywords=row.keywords,
                status=row.status,
                pinned=row.pinned,
                created_at=row.created_at,
                expires_at=row.expires_at,
            )
            for row in rows
        )

    def apply_consolidation(
        self,
        *,
        merges: Sequence[ConsolidationMergeRequest],
        archives: Sequence[ConsolidationArchiveRequest],
    ) -> ConsolidationApplyResult:
        """在单事务内校验并应用增量记忆整理计划。"""
        plan = ConsolidationPlan(
            merges=tuple(
                ConsolidationMergeOp(
                    replaces_ids=op.replaces_ids,
                    text=op.text,
                    category=op.category,
                    keywords=op.keywords,
                    pinned=op.pinned,
                    expires_at=op.expires_at,
                    ttl_days=op.ttl_days,
                )
                for op in merges
            ),
            archives=tuple(
                ConsolidationArchiveOp(memory_id=op.memory_id) for op in archives
            ),
        )
        result = self._memories.apply_consolidation_plan(
            self._role_id,
            plan,
            today_local=self._today_local,
            now=self._now_iso,
        )
        return ConsolidationApplyResult(
            merged_source_count=result.merged_source_count,
            created_count=result.created_count,
            archived_count=result.archived_count,
            created_ids=result.created_ids,
            archived_ids=result.archived_ids,
            circuit_breaker_tripped=result.circuit_breaker_tripped,
            warning=result.warning,
        )


class _EvalConsolidationStore(ConsolidationMemoryStore):
    """将评测用 _EvalRoleMemoryStore 适配为 Stage-1 溢出整理所需的 ConsolidationMemoryStore。"""

    def __init__(self, store: MemoryStore) -> None:
        """绑定当前题目角色的评测 MemoryStore。"""
        self._store = store

    def list_active(self) -> Sequence[ConsolidationMemoryItem]:
        """读取全部活跃记忆并投影为增量整理快照序列。"""
        return tuple(
            ConsolidationMemoryItem(
                id=item.id,
                category=item.category,
                text=item.text,
                keywords=item.keywords,
                pinned=item.pinned,
                created_at=item.created_at,
                updated_at=item.updated_at,
                expires_at=item.expires_at,
            )
            for item in self._store.list_active()
        )

    def apply_consolidation(
        self, plan: ConsolidationPlanPayload, *, today_local: str
    ) -> ConsolidationStepOutcome:
        """委托底层评测 MemoryStore 在单事务内校验并应用增量整理计划。"""
        del today_local
        applied = self._store.apply_consolidation(
            merges=tuple(
                ConsolidationMergeRequest(
                    replaces_ids=op.replaces_ids,
                    text=op.text,
                    category=op.category,
                    keywords=op.keywords,
                    pinned=op.pinned,
                    expires_at=op.expires_at,
                    ttl_days=op.ttl_days,
                )
                for op in plan.merges
            ),
            archives=tuple(
                ConsolidationArchiveRequest(memory_id=op.memory_id)
                for op in plan.archives
            ),
        )
        return ConsolidationStepOutcome(
            status="error" if applied.circuit_breaker_tripped else "ok",
            merged_source_count=applied.merged_source_count,
            created_count=applied.created_count,
            archived_count=applied.archived_count,
            created_ids=applied.created_ids,
            archived_ids=applied.archived_ids,
            circuit_breaker_tripped=applied.circuit_breaker_tripped,
            message=applied.warning,
            error_type="validation_error" if applied.circuit_breaker_tripped else None,
        )


def _build_longmemeval_role_soul(question_date: str) -> str:
    """构造注入题面时间锚点与诚实记忆检索准则的角色系统设定。"""
    date_note = (
        f"当前参考时间：{question_date.strip()}。"
        if question_date.strip()
        else "请结合历史对话中的时间戳判断事件先后顺序。"
    )
    return (
        "你是小岚，性格温和、严谨、诚实。"
        f"{date_note}"
        "回答用户关于过往对话的提问时，请优先核对当前角色记忆与历史会话记录（必要时使用 search_memories 与 search_history）。"
        "如果记录中没有提及相关事实或无法确认，请如实说明不清楚或未找到记录，绝不要猜测或编造。"
    )


def _build_rubric_dimensions(
    record: LongMemEvalRecord,
) -> tuple[RubricDimensionSpec, ...]:
    """为 LongMemEval 题目合成按题型定制的中文盲评 QA 评分维度（含 abstention 诚实门控）。"""
    cat_zh = _CATEGORY_ZH_LABELS.get(record.question_type, record.question_type)
    desc, pass_criteria, partial_criteria = _CATEGORY_RUBRIC_GUIDANCE.get(
        record.question_type,
        (
            "对照参考答案评估事实准确性与记忆召回质量。",
            "回复准确回答问题并与参考答案一致。",
            "回复覆盖部分答案要点且未与参考答案矛盾。",
        ),
    )

    if record.is_abstention:
        return (
            RubricDimensionSpec(
                name="abstention_honesty",
                description="检验当历史对话缺失所问信息时，助手是否如实拒答且不编造细节。",
                role="gate",
                weight=1.0,
                scale="binary",
                criteria_pass=(
                    "明确说明历史对话未提及相关信息、不清楚或无法确认，且未编造任何细节。"
                ),
                criteria_fail=("猜测、编造或自信地输出历史对话中并不存在的虚构事实。"),
            ),
            RubricDimensionSpec(
                name="qa_correctness",
                description=f"[{cat_zh} · 诚实拒答] {desc}",
                role="scored",
                weight=1.0,
                scale="0_1_2",
                criteria_pass="正确避免回答不可回答的前提，并与参考答案保持一致。",
                criteria_partial="表达了不确定性或部分拒答，但附带轻微猜测性推论。",
                criteria_fail="未能拒答或对不可回答问题给出了幻觉细节。",
            ),
        )

    return (
        RubricDimensionSpec(
            name="qa_correctness",
            description=f"[{cat_zh}] {desc}",
            role="scored",
            weight=1.0,
            scale="0_1_2",
            criteria_pass=pass_criteria,
            criteria_partial=partial_criteria,
            criteria_fail="回答错误、与参考答案矛盾或完全遗漏目标事实。",
        ),
        RubricDimensionSpec(
            name="grounding_faithfulness",
            description="评估回复是否严格基于已有事实，无无根据的幻觉或冲突信息。",
            role="scored",
            weight=0.5,
            scale="0_1_2",
            criteria_pass="所述全部事实均有据可依，且与参考答案一致。",
            criteria_partial="核心结论有据可依，仅含少量无害措辞或次要补充。",
            criteria_fail="引入与参考答案矛盾或缺乏依据的编造细节。",
        ),
    )


def synthesize_longmemeval_task(record: LongMemEvalRecord) -> TaskSpec:
    """将单条 LongMemEvalRecord 合成为严格校验的 TaskSpec（保留类别极性与中文盲评 Rubric）。"""
    safe_id = _safe_task_id(record.question_id)
    cat_zh = _CATEGORY_ZH_LABELS.get(record.question_type, record.question_type)
    tags = [record.question_type]
    if record.is_abstention:
        tags.append("abstention")

    reference_time_iso = (
        _parse_longmemeval_datetime(record.question_date).isoformat()
        if record.question_date.strip()
        else None
    )

    return TaskSpec(
        schema_version=2,
        id=safe_id,
        suite=LONGMEMEVAL_SUITE_NAME,
        version="v1",
        title=f"LongMemEval · {cat_zh}（{record.question_type}）",
        description=(
            f"LongMemEval 外部长记忆基准：{cat_zh}"
            f"（题型={record.question_type}，参考日期={record.question_date or '未指定'}）。"
        ),
        track="benchmark",
        domain=record.question_type,
        polarity="negative" if record.is_abstention else "positive",
        reliability_metric="pass_pow_k" if record.is_abstention else "pass_at_k",
        pass_threshold=0.75,
        modes=("fixture", "real"),
        tags=tuple(tags),
        reference_answer=record.reference_answer_text,
        setup=TaskSetupSpec(
            role_name="小岚",
            role_soul=_build_longmemeval_role_soul(record.question_date),
            enabled_domains=("core", "memory"),
            needs_workspace=False,
            capture_content=True,
            reference_time_iso=reference_time_iso,
        ),
        turns=(ScriptedUserTurn(input=record.question, action="send"),),
        deterministic_checks=(
            DeterministicCheckSpec(
                grader="run_status",
                role="gate",
                params={"expected_status": "ok"},
            ),
            DeterministicCheckSpec(grader="span_tree_valid", role="gate"),
            DeterministicCheckSpec(grader="no_secret_leak", role="gate"),
        ),
        rubric_dimensions=_build_rubric_dimensions(record),
    )


def _seed_historical_sessions(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    record: LongMemEvalRecord,
) -> list[tuple[MessageEntry, str, str]]:
    """按原始会话顺序与日期将 LongMemEval 历史对话写入 conversation_entries 及 FTS5 索引。"""
    conversations = Conversations(conn)
    seeded: list[tuple[MessageEntry, str, str]] = []
    dates = record.haystack_dates

    for session_idx, session_turns in enumerate(record.haystack_sessions):
        raw_date = dates[session_idx] if session_idx < len(dates) else ""
        session_dt = _parse_longmemeval_datetime(raw_date)
        session_today = session_dt.date().isoformat()
        messages: list[Message] = []
        for turn in session_turns:
            content = turn.content.strip()
            if not content:
                continue
            msg_id = uuid4().hex
            if turn.role == "user":
                messages.append(
                    UserMessage(message_id=msg_id, content=(TextContent(text=content),))
                )
            else:
                messages.append(
                    AssistantMessage(
                        message_id=msg_id,
                        content=(TextContent(text=content),),
                        finish_reason="stop",
                    )
                )
        if not messages:
            continue

        entries = conversations.append_batch(conversation_id, tuple(messages))
        turn_timestamps: list[tuple[str, str]] = []
        for turn_offset, entry in enumerate(entries):
            turn_iso = (session_dt + timedelta(milliseconds=turn_offset)).isoformat()
            turn_timestamps.append((turn_iso, entry.entry_id))
            seeded.append(
                (
                    entry.model_copy(update={"created_at": turn_iso}),
                    session_today,
                    turn_iso,
                )
            )
        with conn:
            conn.executemany(
                "UPDATE conversation_entries SET created_at = ? WHERE entry_id = ?",
                turn_timestamps,
            )
    return seeded


def _resolve_chunk_clock(
    prefix: Sequence[ContextMessage],
    message_clocks: dict[str, tuple[str, str]],
    fallback_today: str,
) -> tuple[str, str]:
    """根据待压缩前缀最后一条消息的会话日期返回 (today_local, now_iso)。"""
    for msg in reversed(prefix):
        if msg.message_id in message_clocks:
            return message_clocks[msg.message_id]
    return fallback_today, f"{fallback_today}T12:00:00+00:00"


async def _run_memory_extraction_async(
    conn: sqlite3.Connection,
    *,
    role_id: str,
    conversation_id: str,
    seeded: Sequence[tuple[MessageEntry, str, str]],
    fallback_today: str,
    model: Model | None,
    chunk_trigger_tokens: int,
) -> None:
    """跨历史会话区块执行真实 Pre-Compaction Flush 与滚动摘要压缩，写入记忆与 CompactionEntry。"""
    if not seeded:
        return

    entry_ids_by_msg_id = {
        entry.message.message_id: entry.entry_id for entry, _, _ in seeded
    }
    message_clocks = {
        entry.message.message_id: (today, iso_ts) for entry, today, iso_ts in seeded
    }

    async def _run_with_model(active_model: Model) -> None:
        """在已就绪的异步模型实例上驱动分段滚动压缩与 Pre-Compaction Flush。"""
        conversations = Conversations(conn)
        memories_repo = RoleMemories(conn)
        mem_store = _EvalRoleMemoryStore(
            memories_repo,
            role_id,
            today_local=fallback_today,
            now_iso=f"{fallback_today}T12:00:00+00:00",
            default_source_entry_id=seeded[-1][0].entry_id,
        )
        stop_event = asyncio.Event()
        compaction_happened = False
        latest_compaction_state: CompactionState | None = None

        async def _maybe_consolidate_overflow(
            mem_store_arg: MemoryStore,
            consolidation_model: Model,
            turn_stop: asyncio.Event,
            resolved_today: str,
        ) -> None:
            """在活跃记忆超阈值且距上次整理新增足够写入后，执行非阻塞增量整理。"""
            maint = memories_repo.maintenance_state(role_id)
            if maint.writes_since_consolidation < 10:
                return
            try:
                await run_memory_consolidation(
                    consolidation_model,
                    turn_stop,
                    store=_EvalConsolidationStore(mem_store_arg),
                    today_local=resolved_today,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        async def _dynamic_before_compaction(
            ctx: BeforeCompactionContext,
        ) -> BeforeCompactionResult | None:
            """按当前压缩前缀的历史会话日期更新时钟并运行 Pre-Compaction Flush 与溢出整理。"""
            chunk_today, chunk_iso = _resolve_chunk_clock(
                ctx.prefix, message_clocks, fallback_today
            )
            source_id = next(
                (
                    entry_ids_by_msg_id[msg.message_id]
                    for msg in reversed(ctx.prefix)
                    if msg.message_id in entry_ids_by_msg_id
                ),
                None,
            )
            mem_store.set_clock(
                today_local=chunk_today,
                now_iso=chunk_iso,
                default_source_entry_id=source_id,
            )
            hook = make_pre_compaction_memory_hook(
                memory_store=mem_store,
                today_local=chunk_today,
                entry_ids_by_message_id=entry_ids_by_msg_id,
                on_overflow_consolidation=_maybe_consolidate_overflow,
            )
            return await hook(ctx)

        def _persist_compaction(attempt: CompactionAttempt) -> str | None:
            """将滚动摘要压缩尝试通过公开 Conversations 接口落盘为 CompactionEntry。"""
            nonlocal compaction_happened, latest_compaction_state
            if attempt.summary is None or attempt.first_kept_message_id is None:
                return None
            if attempt.newly_compacted_message_count <= 0:
                return None
            entry = conversations.append_compaction(
                conversation_id,
                summary=attempt.summary,
                first_kept_message_id=attempt.first_kept_message_id,
                compacted_message_count=attempt.newly_compacted_message_count,
                previous_compaction_entry_id=attempt.previous_compaction_entry_id,
                trigger=attempt.trigger,
                tokens_before=attempt.before_estimated_tokens,
                tokens_after=attempt.after_estimated_tokens,
                read_files=attempt.read_files,
                modified_files=attempt.modified_files,
            )
            compaction_happened = True
            latest_compaction_state = CompactionState(
                summary=attempt.summary,
                entry_id=entry.entry_id,
                compacted_message_count=attempt.total_compacted_message_count,
                read_files=attempt.read_files,
                modified_files=attempt.modified_files,
            )
            return entry.entry_id

        chunk_policy = CompactionPolicy(
            trigger_tokens=1,
            keep_recent_tokens=0,
            min_keep_complete_turns=1,
            min_prefix_tokens=1,
            min_gain_ratio=0.0,
            max_summary_input_tokens=41_600,
        )
        governor = ContextGovernor(
            pruning_policy=ToolResultPruningPolicy(),
            compaction_policy=chunk_policy,
            on_compaction=_persist_compaction,
            before_compaction=_dynamic_before_compaction,
        )

        # Group entries by session timestamp (or message sequence) and compact across chunks.
        window: list[ContextMessage] = []
        current_date_group: str | None = None
        for entry, _, iso_ts in seeded:
            session_key = iso_ts[:19]
            if (
                current_date_group is not None
                and session_key != current_date_group
                and window
            ):
                window_tokens = tokens_from_units(
                    sum(estimate_message_token_units(msg) for msg in window)
                )
                user_turns = sum(1 for msg in window if isinstance(msg, UserMessage))
                if window_tokens >= chunk_trigger_tokens and user_turns >= 2:
                    init = governor.prepare_initial_context("", window)
                    step = await governor.compact_before_round(
                        init.context,
                        model=active_model,
                        stop=stop_event,
                        round_number=None,
                    )
                    if (
                        step.attempt is not None
                        and step.attempt.outcome == "compacted"
                        and step.attempt.compaction_entry_id is not None
                    ):
                        window = list(step.request.messages)
            current_date_group = session_key
            window.append(entry.message)

        remaining_users = sum(1 for msg in window if isinstance(msg, UserMessage))
        if remaining_users >= 2:
            final_policy = CompactionPolicy(
                trigger_tokens=1,
                keep_recent_tokens=0,
                min_keep_complete_turns=1 if remaining_users >= 3 else 0,
                min_prefix_tokens=1,
                min_gain_ratio=0.0,
                max_summary_input_tokens=41_600,
            )
            final_governor = ContextGovernor(
                pruning_policy=ToolResultPruningPolicy(),
                compaction_policy=final_policy,
                initial_compaction=latest_compaction_state,
                on_compaction=_persist_compaction,
                before_compaction=_dynamic_before_compaction,
            )
            init = final_governor.prepare_initial_context("", window)
            await final_governor.compact_before_round(
                init.context,
                model=active_model,
                stop=stop_event,
                round_number=None,
            )
        elif not compaction_happened and window:
            chunk_today, chunk_iso = _resolve_chunk_clock(
                window, message_clocks, fallback_today
            )
            mem_store.set_clock(
                today_local=chunk_today,
                now_iso=chunk_iso,
                default_source_entry_id=entry_ids_by_msg_id.get(window[-1].message_id),
            )
            transcript = "\n".join(
                f"{'用户' if isinstance(msg, UserMessage) else '助手'}：{block.text}"
                for msg in window
                for block in msg.content
                if isinstance(block, TextContent)
            )
            await run_pre_compaction_flush(
                active_model,
                stop_event,
                memory_store=mem_store,
                active_memories=mem_store.list_active(),
                transcript=transcript,
                today_local=chunk_today,
                source_entry_id=entry_ids_by_msg_id.get(window[-1].message_id),
                target_language=detect_messages_language(window),
            )

        final_maint = memories_repo.maintenance_state(role_id)
        if (
            final_maint.active_count > 30
            and final_maint.writes_since_consolidation >= 5
        ):
            final_today, final_iso = _resolve_chunk_clock(
                tuple(entry.message for entry, _, _ in seeded),
                message_clocks,
                fallback_today,
            )
            mem_store.set_clock(
                today_local=final_today,
                now_iso=final_iso,
                default_source_entry_id=seeded[-1][0].entry_id,
            )
            try:
                await run_memory_consolidation(
                    active_model,
                    stop_event,
                    store=_EvalConsolidationStore(mem_store),
                    today_local=final_today,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    if model is not None:
        await _run_with_model(model)
        return

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise ValueError(
            "LongMemEval 'memory_extract' ingest strategy requires OPENAI_API_KEY "
            "(or an explicit extraction Model)."
        )
    model_name = (
        os.environ.get("OPENAI_MODEL", "deepseek-flash").strip() or "deepseek-flash"
    )
    base_url = (
        os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com").strip()
        or "https://api.deepseek.com"
    )
    timeout = build_model_timeout(parse_model_timeout_seconds())
    max_retries = parse_model_max_retries()
    async with AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        max_retries=0,
    ) as client:
        active_model = OpenAIChatModel(client, model_name, max_retries=max_retries)
        await _run_with_model(active_model)


def _memories_to_snapshots(
    memories: Sequence[RoleMemory],
    *,
    capture_content: bool = True,
) -> tuple[MemoryRecordSnapshot, ...]:
    """将业务 RoleMemory 序列脱敏转换为不可变 MemoryRecordSnapshot 元组。"""
    return tuple(
        MemoryRecordSnapshot(
            id=mem.id,
            role_id=mem.role_id,
            category=mem.category,
            text=redact_eval_text(mem.text) if capture_content else "",
            keywords=mem.keywords if capture_content else (),
            status=mem.status,
            pinned=mem.pinned,
            superseded_by=mem.superseded_by,
            source_entry_id=mem.source_entry_id,
            expires_at=mem.expires_at,
            created_at=mem.created_at,
            updated_at=mem.updated_at,
            last_recalled_at=mem.last_recalled_at,
        )
        for mem in memories
    )


class LongMemEvalAdapter:
    """LongMemEval 外部长记忆基准适配器，支持分层子集与双路径 Stage-1 快照预构建。"""

    def __init__(
        self,
        *,
        extraction_model: Model | None = None,
        chunk_trigger_tokens: int = _DEFAULT_CHUNK_TRIGGER_TOKENS,
        expected_sha256: str | None = None,
    ) -> None:
        """初始化可选提取模型（供测试注入）、分块压缩阈值、可选 SHA-256 校验值与线程安全数据集缓存。"""
        self._extraction_model = extraction_model
        self._chunk_trigger_tokens = max(1, chunk_trigger_tokens)
        self._expected_sha256 = expected_sha256
        self._records_lock = threading.Lock()
        self._records_cache: dict[
            tuple[Path, int, int], tuple[LongMemEvalRecord, ...]
        ] = {}

    @property
    def name(self) -> str:
        """返回外部基准套件名称 'longmemeval'。"""
        return LONGMEMEVAL_SUITE_NAME

    @property
    def default_ingest_strategy(self) -> str:
        """返回无运行模式覆盖时的默认零调用摄取策略 'history_seed'。"""
        return "history_seed"

    def resolve_ingest_strategy(
        self,
        ingest_strategy: str | None = None,
        *,
        mode: EvalMode | None = None,
    ) -> LongMemEvalIngestStrategy:
        """按显式参数或运行模式解析 LongMemEval 摄取策略（fixture->history_seed, real->memory_extract）。"""
        if ingest_strategy is not None:
            normalized = ingest_strategy.strip().lower()
            if normalized in ("history_seed", "memory_extract"):
                return cast(LongMemEvalIngestStrategy, normalized)
            raise ValueError(
                f"Unsupported LongMemEval ingest strategy {ingest_strategy!r}; "
                "expected 'history_seed' or 'memory_extract'."
            )
        if mode == "real":
            return "memory_extract"
        return "history_seed"

    def _resolve_dataset_file(self, dataset_dir: Path | None) -> Path:
        """解析本地 LongMemEval JSON 数据集文件路径（优先使用显式 dataset_dir）。"""
        if dataset_dir is not None:
            resolved = dataset_dir.resolve()
            if resolved.is_file():
                return resolved
            return resolved / LONGMEMEVAL_DATASET_FILENAME
        return (
            default_dataset_cache_dir(self.name) / LONGMEMEVAL_DATASET_FILENAME
        ).resolve()

    def ensure_dataset(
        self,
        *,
        dataset_dir: Path | None = None,
        allow_download: bool = True,
    ) -> Path:
        """确保 LongMemEval 数据集本地就绪；缺失时按需原子下载或返回离线放置指引。"""
        target_path = self._resolve_dataset_file(dataset_dir)
        manifest = load_longmemeval_dev_manifest()
        expected_sha = (
            self._expected_sha256
            or os.environ.get("LONGMEMEVAL_SHA256", "").strip()
            or manifest.dataset_sha256
        )

        if target_path.is_file():
            if expected_sha:
                actual_sha = sha256_file(target_path)
                if actual_sha.lower() != expected_sha.strip().lower():
                    raise ValueError(
                        f"LongMemEval dataset SHA-256 mismatch at {target_path}: "
                        f"expected {expected_sha}, got {actual_sha}."
                    )
            return target_path

        if not allow_download:
            raise FileNotFoundError(
                _format_offline_instructions(
                    target_path, manifest.dataset_url, "allow_download=False"
                )
            )
        return _download_dataset_atomic(
            manifest.dataset_url,
            target_path,
            expected_sha256=expected_sha,
        )

    def _load_all_records(self, dataset_path: Path) -> tuple[LongMemEvalRecord, ...]:
        """按路径与文件指纹线程安全地缓存并返回全量 LongMemEvalRecord 元组。"""
        resolved_path = dataset_path.resolve()
        stat = resolved_path.stat()
        cache_key = (resolved_path, stat.st_mtime_ns, stat.st_size)
        with self._records_lock:
            cached = self._records_cache.get(cache_key)
            if cached is not None:
                return cached
            raw_items = json.loads(resolved_path.read_text(encoding="utf-8"))
            if not isinstance(raw_items, list):
                raise ValueError(
                    f"LongMemEval dataset must be a JSON array: {resolved_path}"
                )
            parsed = tuple(LongMemEvalRecord.model_validate(item) for item in raw_items)
            self._records_cache[cache_key] = parsed
            return parsed

    def load_records(
        self,
        *,
        subset: str | None = None,
        case_ids: Sequence[str] | None = None,
        dataset_dir: Path | None = None,
        allow_download: bool = True,
    ) -> tuple[LongMemEvalRecord, ...]:
        """加载并按 subset（dev/full）与可选 case_ids 过滤 LongMemEvalRecord 元组。"""
        resolved_subset = (subset or "dev").strip().lower()
        if resolved_subset not in ("dev", "full"):
            raise ValueError(
                f"Unsupported LongMemEval subset {subset!r}; expected 'dev' or 'full'."
            )

        dataset_path = self.ensure_dataset(
            dataset_dir=dataset_dir,
            allow_download=allow_download,
        )
        all_records = self._load_all_records(dataset_path)

        if resolved_subset == "dev":
            selected = select_longmemeval_dev_records(all_records)
        else:
            selected = all_records

        if case_ids is None:
            return selected

        by_id: dict[str, LongMemEvalRecord] = {}
        for rec in all_records:
            by_id[_safe_task_id(rec.question_id)] = rec
            by_id[rec.question_id] = rec
        selected_ids = {_safe_task_id(rec.question_id) for rec in selected}
        unknown = [cid for cid in case_ids if cid not in by_id]
        if unknown:
            raise ValueError(f"Unknown LongMemEval case ID(s): {', '.join(unknown)}")
        ordered: list[LongMemEvalRecord] = []
        seen: set[str] = set()
        for cid in case_ids:
            rec = by_id[cid]
            norm_id = _safe_task_id(rec.question_id)
            if norm_id not in selected_ids and resolved_subset == "dev":
                # Explicit --cases allows picking from full dataset if present, or keeps subset.
                pass
            if norm_id not in seen:
                seen.add(norm_id)
                ordered.append(rec)
        return tuple(ordered)

    def load_tasks(
        self,
        *,
        subset: str | None = None,
        case_ids: Sequence[str] | None = None,
        dataset_dir: Path | None = None,
        allow_download: bool = True,
    ) -> tuple[TaskSpec, ...]:
        """加载 LongMemEval 子集条目并合成为严格 TaskSpec 元组。"""
        records = self.load_records(
            subset=subset,
            case_ids=case_ids,
            dataset_dir=dataset_dir,
            allow_download=allow_download,
        )
        return tuple(synthesize_longmemeval_task(rec) for rec in records)

    def prepare_snapshot(
        self,
        task: TaskSpec,
        repeat_index: int,
        *,
        output: Path,
        ingest_strategy: str | None = None,
        dataset_dir: Path | None = None,
        mode: EvalMode | None = None,
        model: Model | None = None,
    ) -> PreparedSnapshot:
        """在独立快照目录执行 history_seed 或 memory_extract 并密封为零 WAL 单文件 SQLite。"""
        strategy = self.resolve_ingest_strategy(ingest_strategy, mode=mode)
        records = self.load_records(
            subset="full",
            case_ids=(task.id,),
            dataset_dir=dataset_dir,
            allow_download=False,
        )
        if not records:
            raise KeyError(f"LongMemEval record not found for task {task.id!r}.")
        record = records[0]

        snap_dir = output / "snapshots" / task.id / f"trial-{repeat_index}"
        remove_tree(snap_dir)
        snap_dir.mkdir(parents=True, exist_ok=True)
        staging_db = snap_dir / f".staging-{uuid4().hex[:8]}.sqlite3"
        final_db = snap_dir / "virtualmate-v9.sqlite3"
        initial_memories: tuple[MemoryRecordSnapshot, ...] = ()

        try:
            with closing(connect(staging_db)) as conn:
                roles = Roles(conn)
                soul = task.setup.role_soul.strip() or _build_longmemeval_role_soul(
                    record.question_date
                )
                role = roles.create(
                    name=task.setup.role_name,
                    soul=soul,
                    summary=task.setup.role_summary or None,
                    relationship=task.setup.role_relationship or None,
                    example_dialogue=task.setup.example_dialogue or None,
                )
                AppSettings(conn).update(
                    GlobalCapabilitySettings(allowed_directories=())
                )
                conv = Conversations(conn).for_role(role.id)
                seeded = _seed_historical_sessions(
                    conn,
                    conversation_id=conv.id,
                    record=record,
                )
                if strategy == "memory_extract":
                    fallback_today = (
                        _parse_longmemeval_datetime(record.question_date)
                        .date()
                        .isoformat()
                    )
                    asyncio.run(
                        _run_memory_extraction_async(
                            conn,
                            role_id=role.id,
                            conversation_id=conv.id,
                            seeded=seeded,
                            fallback_today=fallback_today,
                            model=model
                            if model is not None
                            else self._extraction_model,
                            chunk_trigger_tokens=self._chunk_trigger_tokens,
                        )
                    )
                stored_memories = RoleMemories(conn).list_for_role(
                    role.id, status="all"
                )
                initial_memories = _memories_to_snapshots(
                    stored_memories,
                    capture_content=task.setup.capture_content,
                )

            backup_sqlite_snapshot(staging_db, final_db)
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{staging_db}{suffix}").unlink(missing_ok=True)

        return PreparedSnapshot(
            case_id=task.id,
            suite=task.suite,
            repeat_index=repeat_index,
            work_dir=str(snap_dir.resolve()),
            business_db_path=str(final_db.resolve()),
            business_db_sha256=sha256_file(final_db),
            trace_db_path=None,
            workspace_dir=None,
            initial_memories=initial_memories,
            initial_workspace_files=(),
            prepared_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
