"""实现严格隔离盲评的 LLM Rubric 裁判客户端、脱敏证据视图与单维度评分逻辑（零 SQLite/运行时依赖）。"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal, Protocol, runtime_checkable

import httpx
import openai
from openai import OpenAI
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
)

from ..models import (
    GraderResult,
    GraderUsage,
    GraderVerdict,
    OutcomeSnapshot,
)
from ..redaction import redact_eval_text
from ..spec_models import RubricDimensionSpec, TaskSpec

_RETRY_AFTER_CAP_SECONDS = 30.0
_DEFAULT_JUDGE_BASE_URL = "https://api.deepseek.com"
_DEFAULT_JUDGE_MODEL = "deepseek-flash"


class JudgeCompletion(BaseModel):
    """封装单次 LLM 裁判调用返回的原始文本、模型名与 token 用量。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    text: str
    model: str | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None
    elapsed_ms: NonNegativeFloat = 0.0


@runtime_checkable
class JudgeClient(Protocol):
    """隔离 LLM 裁判协议，接收系统提示词与盲评证据提示词并返回补全响应。"""

    def complete(self, *, system_prompt: str, user_prompt: str) -> JudgeCompletion:
        """执行一次裁判模型调用并返回 JudgeCompletion。"""
        ...


def _parse_positive_timeout(raw: str | None, default: float = 60.0) -> float:
    """解析正有限浮点超时秒数，非法时抛出 ValueError。"""
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"EVAL_JUDGE_TIMEOUT_SECONDS must be a positive number, got {raw!r}."
        ) from exc
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"EVAL_JUDGE_TIMEOUT_SECONDS must be > 0, got {raw!r}.")
    return value


def _parse_max_retries(raw: str | None, default: int = 2) -> int:
    """解析裁判最大重试次数（0..5 整数），非法时抛出 ValueError。"""
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"EVAL_JUDGE_MAX_RETRIES must be an integer in 0..5, got {raw!r}."
        ) from exc
    if not (0 <= value <= 5):
        raise ValueError(f"EVAL_JUDGE_MAX_RETRIES must be in 0..5, got {raw!r}.")
    return value


class JudgeConfig(BaseModel):
    """隔离的 LLM 裁判配置，禁止自定义 base_url 静默回退到 OPENAI_API_KEY 并标记同模型自评警告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    api_key: str | None = Field(default=None, repr=False, exclude=True)
    model: str
    base_url: str
    timeout_seconds: float = 60.0
    max_retries: int = 2
    self_judge_warning: bool = False

    @classmethod
    def from_env(
        cls,
        *,
        judge_model: str | None = None,
        judge_base_url: str | None = None,
        subject_model: str | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        allow_missing_key: bool = False,
    ) -> JudgeConfig:
        """读取 EVAL_JUDGE_* 环境变量并强制校验密钥隔离与同模型自评告警。"""
        custom_base_url = (
            judge_base_url
            if judge_base_url is not None
            else os.environ.get("EVAL_JUDGE_BASE_URL", "")
        ).strip()
        explicit_judge_key = os.environ.get("EVAL_JUDGE_API_KEY", "").strip()

        if custom_base_url:
            if not explicit_judge_key and not allow_missing_key:
                raise ValueError(
                    "Custom EVAL_JUDGE_BASE_URL requires explicit EVAL_JUDGE_API_KEY "
                    "to prevent accidental leakage of OPENAI_API_KEY."
                )
            api_key: str | None = explicit_judge_key or None
            base_url = custom_base_url
        else:
            fallback_key = os.environ.get("OPENAI_API_KEY", "").strip()
            api_key = explicit_judge_key or fallback_key or None
            base_url = (
                os.environ.get("OPENAI_BASE_URL", _DEFAULT_JUDGE_BASE_URL).strip()
                or _DEFAULT_JUDGE_BASE_URL
            )

        if not api_key and not allow_missing_key:
            raise ValueError(
                "LLM judge requires EVAL_JUDGE_API_KEY "
                "(or OPENAI_API_KEY when no custom EVAL_JUDGE_BASE_URL is set)."
            )

        resolved_model = (
            (judge_model or "").strip()
            or os.environ.get("EVAL_JUDGE_MODEL", "").strip()
            or os.environ.get("OPENAI_MODEL", "").strip()
            or _DEFAULT_JUDGE_MODEL
        )
        resolved_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else _parse_positive_timeout(os.environ.get("EVAL_JUDGE_TIMEOUT_SECONDS"))
        )
        resolved_retries = (
            max_retries
            if max_retries is not None
            else _parse_max_retries(os.environ.get("EVAL_JUDGE_MAX_RETRIES"))
        )
        self_warning = bool(
            subject_model
            and resolved_model
            and subject_model.strip().casefold() == resolved_model.strip().casefold()
        )
        return cls(
            api_key=api_key,
            model=resolved_model,
            base_url=base_url,
            timeout_seconds=resolved_timeout,
            max_retries=resolved_retries,
            self_judge_warning=self_warning,
        )


def _parse_retry_after_seconds(headers: Mapping[str, str] | None) -> float | None:
    """解析 Retry-After 响应头（秒数或 HTTP 日期），并钳制到 [0.0, 30.0]。"""
    if headers is None:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        raw = next(
            (value for key, value in headers.items() if key.lower() == "retry-after"),
            None,
        )
    if not isinstance(raw, str) or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            dt = parsedate_to_datetime(stripped)
        except (TypeError, ValueError, OverflowError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        seconds = (dt - datetime.now(UTC)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0.0, min(_RETRY_AFTER_CAP_SECONDS, seconds))


def _classify_retryable_exception(exc: Exception) -> tuple[bool, float | None]:
    """判断 OpenAI 异常是否可重试并提取可选 Retry-After 退避秒数。"""
    if isinstance(
        exc,
        (
            openai.APITimeoutError,
            openai.APIConnectionError,
            TimeoutError,
            ConnectionError,
            OSError,
        ),
    ):
        return True, None
    if isinstance(exc, openai.APIStatusError):
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) if response is not None else None
        retry_after = _parse_retry_after_seconds(headers)
        if exc.status_code == 429 or exc.status_code >= 500:
            return True, retry_after
    return False, None


class OpenAIJudgeClient:
    """基于同步 OpenAI Chat Completions 的隔离裁判客户端，支持受限重试与 Retry-After 退避。"""

    def __init__(
        self,
        config: JudgeConfig,
        *,
        client: OpenAI | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """初始化裁判配置、同步 OpenAI 客户端（禁用 SDK 隐式重试）与退避函数。"""
        self.config = config
        self._sleep_fn = sleep_fn
        if client is not None:
            self._client = (
                client.with_options(max_retries=0)
                if getattr(client, "max_retries", 0) != 0
                and hasattr(client, "with_options")
                else client
            )
        else:
            if not config.api_key:
                raise ValueError("OpenAIJudgeClient requires a non-empty api_key.")
            timeout = httpx.Timeout(
                connect=min(15.0, config.timeout_seconds),
                read=config.timeout_seconds,
                write=30.0,
                pool=15.0,
            )
            self._client = OpenAI(
                api_key=config.api_key,
                base_url=config.base_url,
                timeout=timeout,
                max_retries=0,
            )

    def complete(self, *, system_prompt: str, user_prompt: str) -> JudgeCompletion:
        """执行单次裁判请求并在 429/5xx/网络抖动时按 Retry-After 或指数退避有限重试。"""
        started = time.perf_counter()
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                response = self._client.chat.completions.create(
                    model=self.config.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.0,
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                text = response.choices[0].message.content or ""
                usage = response.usage
                cached_tokens: int | None = None
                if usage is not None and usage.prompt_tokens_details is not None:
                    raw_cached = usage.prompt_tokens_details.cached_tokens
                    if type(raw_cached) is int and raw_cached >= 0:
                        cached_tokens = raw_cached
                return JudgeCompletion(
                    text=text,
                    model=response.model or self.config.model,
                    input_tokens=usage.prompt_tokens if usage else None,
                    output_tokens=usage.completion_tokens if usage else None,
                    cached_tokens=cached_tokens,
                    elapsed_ms=elapsed_ms,
                )
            except Exception as exc:
                last_error = exc
                retryable, retry_after = _classify_retryable_exception(exc)
                if not retryable or attempt >= self.config.max_retries:
                    raise
                delay = (
                    retry_after
                    if retry_after is not None
                    else min(_RETRY_AFTER_CAP_SECONDS, float(2**attempt))
                )
                self._sleep_fn(delay)

        assert last_error is not None
        raise last_error


class BlindedTranscriptTurn(BaseModel):
    """盲评证据中剥离 run_id 等候选标识后的脱敏对话消息项。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    turn_index: PositiveInt
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: tuple[str, ...] = ()
    tool_name: str | None = None
    is_error: bool = False


class BlindedWorkspaceFile(BaseModel):
    """盲评证据中仅保留相对路径、体积与脱敏预览的工作区文件条目。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    relative_path: str
    size_bytes: NonNegativeInt = 0
    preview: str | None = None
    truncated: bool = False
    is_binary: bool = False


class BlindedMemoryEntry(BaseModel):
    """盲评证据中剥离内部记录 ID 后的脱敏角色记忆条目。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    category: str
    text: str
    keywords: tuple[str, ...] = ()
    status: str = "active"
    pinned: bool = False
    expires_at: str | None = None


class BlindedEvidenceView(BaseModel):
    """剥离 variant、git_sha、requested_model、case_id、polarity 与确定性评分结果的纯盲评证据视图。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    blinded: Literal[True] = True
    domain: str
    task_title: str = ""
    task_description: str
    role_name: str | None = None
    transcript: tuple[BlindedTranscriptTurn, ...] = ()
    final_reply: str = ""
    initial_memories: tuple[BlindedMemoryEntry, ...] = ()
    final_memories: tuple[BlindedMemoryEntry, ...] = ()
    initial_workspace_files: tuple[BlindedWorkspaceFile, ...] = ()
    final_workspace_files: tuple[BlindedWorkspaceFile, ...] = ()
    compaction_summaries: tuple[str, ...] = ()
    execution_error: str | None = None
    reference_answer: str | None = None
    rubric: RubricDimensionSpec


def build_blinded_evidence_view(
    task: TaskSpec,
    outcome: OutcomeSnapshot,
    rubric: RubricDimensionSpec,
) -> BlindedEvidenceView:
    """构造严格盲评证据视图，剥离候选身份、case_id、极性与确定性评分器输出。"""
    transcript = tuple(
        BlindedTranscriptTurn(
            turn_index=turn.turn_index,
            role=turn.role,
            content=redact_eval_text(turn.content) if turn.content else "",
            tool_calls=turn.tool_calls,
            tool_name=turn.tool_name,
            is_error=turn.is_error,
        )
        for turn in outcome.transcript
    )
    init_memories = tuple(
        BlindedMemoryEntry(
            category=mem.category,
            text=redact_eval_text(mem.text) if mem.text else "",
            keywords=tuple(redact_eval_text(k) for k in mem.keywords if k),
            status=mem.status,
            pinned=mem.pinned,
            expires_at=mem.expires_at,
        )
        for mem in outcome.initial_memories
    )
    final_memories = tuple(
        BlindedMemoryEntry(
            category=mem.category,
            text=redact_eval_text(mem.text) if mem.text else "",
            keywords=tuple(redact_eval_text(k) for k in mem.keywords if k),
            status=mem.status,
            pinned=mem.pinned,
            expires_at=mem.expires_at,
        )
        for mem in outcome.final_memories
    )
    init_ws = tuple(
        BlindedWorkspaceFile(
            relative_path=wf.relative_path,
            size_bytes=wf.size_bytes,
            preview=redact_eval_text(wf.preview) if wf.preview is not None else None,
            truncated=wf.truncated,
            is_binary=wf.is_binary,
        )
        for wf in outcome.initial_workspace_files
    )
    final_ws = tuple(
        BlindedWorkspaceFile(
            relative_path=wf.relative_path,
            size_bytes=wf.size_bytes,
            preview=redact_eval_text(wf.preview) if wf.preview is not None else None,
            truncated=wf.truncated,
            is_binary=wf.is_binary,
        )
        for wf in outcome.final_workspace_files
    )
    compactions = tuple(
        redact_eval_text(comp.summary_preview)
        for comp in outcome.compactions
        if comp.summary_preview
    )
    return BlindedEvidenceView(
        domain=task.domain,
        task_title=redact_eval_text(task.title) if task.title else "",
        task_description=redact_eval_text(task.description),
        role_name=outcome.role_name,
        transcript=transcript,
        final_reply=redact_eval_text(outcome.final_reply)
        if outcome.final_reply
        else "",
        initial_memories=init_memories,
        final_memories=final_memories,
        initial_workspace_files=init_ws,
        final_workspace_files=final_ws,
        compaction_summaries=compactions,
        execution_error=(
            redact_eval_text(outcome.execution_error)
            if outcome.execution_error
            else None
        ),
        reference_answer=(
            redact_eval_text(task.reference_answer) if task.reference_answer else None
        ),
        rubric=rubric,
    )


def _has_partial_anchor(rubric: RubricDimensionSpec) -> bool:
    """判断 Rubric 维度是否明确定义了 partial 锚点且量表支持 partial 档位。"""
    if rubric.scale == "binary":
        return False
    anchor = getattr(rubric, "partial_anchor", None)
    anchor_text = anchor if isinstance(anchor, str) else ""
    return bool((anchor_text or rubric.criteria_partial).strip())


def _extract_json_payload(raw_text: str) -> dict[str, object]:
    """从裁判原始输出提取 JSON 对象，支持 Markdown 代码围栏与前后文本剥离。"""
    stripped = raw_text.strip()
    candidates: list[str] = [stripped]
    if "```" in stripped:
        lines = stripped.splitlines()
        inside = False
        fenced_lines: list[str] = []
        for line in lines:
            if line.strip().startswith("```"):
                if inside:
                    candidates.append("\n".join(fenced_lines).strip())
                    fenced_lines = []
                    inside = False
                else:
                    inside = True
                    fenced_lines = []
            elif inside:
                fenced_lines.append(line)
        if fenced_lines:
            candidates.append("\n".join(fenced_lines).strip())

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])

    for candidate in candidates:
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Judge response did not contain a valid JSON object.")


def _parse_judge_verdict(
    raw_text: str,
    rubric: RubricDimensionSpec,
) -> tuple[GraderVerdict, float | None, str | None, tuple[str, ...]]:
    """解析并校验单维度裁判 JSON 裁决；若未定义 partial 锚点则拒绝 partial。"""
    payload = _extract_json_payload(raw_text)
    raw_verdict = payload.get("verdict")
    if not isinstance(raw_verdict, str):
        raise ValueError(
            f"Missing or non-string verdict in judge JSON: {raw_verdict!r}"
        )
    norm_verdict = raw_verdict.strip().lower()
    if norm_verdict not in ("pass", "partial", "fail", "unknown"):
        raise ValueError(f"Invalid verdict value: {raw_verdict!r}")

    if norm_verdict == "partial" and not _has_partial_anchor(rubric):
        raise ValueError(
            f"Verdict 'partial' rejected for rubric {rubric.name!r}: no partial_anchor defined."
        )

    verdict: GraderVerdict = (
        "pass"
        if norm_verdict == "pass"
        else (
            "partial"
            if norm_verdict == "partial"
            else ("fail" if norm_verdict == "fail" else "unknown")
        )
    )

    score: float | None
    raw_score_val = payload.get("score")
    if verdict == "unknown":
        score = None
    elif (
        rubric.scale == "0_to_1"
        and isinstance(raw_score_val, (int, float))
        and not isinstance(raw_score_val, bool)
    ):
        raw_score = float(raw_score_val)
        if not math.isfinite(raw_score) or not (0.0 <= raw_score <= 1.0):
            raise ValueError(f"Judge score out of [0.0, 1.0]: {raw_score!r}")
        score = raw_score
    elif verdict == "pass":
        score = 1.0
    elif verdict == "partial":
        score = 0.5
    else:
        score = 0.0

    raw_reason = payload.get("reason")
    reason = (
        raw_reason.strip()
        if isinstance(raw_reason, str) and raw_reason.strip()
        else None
    )
    raw_evidence = payload.get("evidence")
    evidence: tuple[str, ...] = ()
    if isinstance(raw_evidence, list):
        evidence = tuple(
            str(item).strip()
            for item in raw_evidence
            if isinstance(item, str) and str(item).strip()
        )[:5]
    return verdict, score, reason, evidence


def _build_rubric_prompts(
    evidence: BlindedEvidenceView,
    *,
    retry_feedback: str | None = None,
) -> tuple[str, str]:
    """构造单维度隔离盲评系统提示词与证据 JSON 用户提示词。"""
    rubric = evidence.rubric
    allow_partial = _has_partial_anchor(rubric)
    allowed_verdicts = (
        '"pass", "partial", "fail", or "unknown"'
        if allow_partial
        else '"pass", "fail", or "unknown" (do NOT use "partial")'
    )
    system_prompt = (
        "You are an impartial, blinded evaluation judge. "
        "Assess ONLY the single rubric dimension below against the provided blinded evidence.\n"
        "If the evidence is insufficient, corrupted, or you cannot determine the outcome with confidence, "
        'return verdict="unknown" with score=null rather than guessing.\n'
        f"Allowed verdicts for this dimension: {allowed_verdicts}.\n"
        'Write the "reason" explanation concisely in Simplified Chinese (简体中文); '
        "keep JSON keys and verdict enum values strictly in English.\n"
        "Respond strictly with a single JSON object:\n"
        '{"verdict": "...", "score": <number 0.0..1.0 or null>, "reason": "...", "evidence": ["..."]}'
    )
    evidence_json = evidence.model_dump_json(indent=2)
    user_prompt = (
        f"Rubric Dimension: {rubric.name}\n"
        f"Scale: {rubric.scale}\n"
        f"Description: {rubric.description}\n"
        f"Criteria (pass): {rubric.criteria_pass or 'Fully satisfies the dimension.'}\n"
        + (f"Criteria (partial): {rubric.criteria_partial}\n" if allow_partial else "")
        + f"Criteria (fail): {rubric.criteria_fail or 'Fails the dimension.'}\n\n"
        + f"Blinded Evidence JSON:\n{evidence_json}\n"
    )
    if retry_feedback:
        user_prompt += (
            f"\nPrevious output error: {retry_feedback}\nReturn valid JSON only."
        )
    return system_prompt, user_prompt


def _accumulate_usage(
    completions: list[JudgeCompletion],
) -> GraderUsage | None:
    """汇总同一维度多次解析重试期间的裁判模型用量与耗时。"""
    if not completions:
        return None
    in_tok = [c.input_tokens for c in completions if c.input_tokens is not None]
    out_tok = [c.output_tokens for c in completions if c.output_tokens is not None]
    cached_tok = [c.cached_tokens for c in completions if c.cached_tokens is not None]
    model = next((c.model for c in reversed(completions) if c.model), None)
    return GraderUsage(
        model=model,
        input_tokens=sum(in_tok) if in_tok else None,
        output_tokens=sum(out_tok) if out_tok else None,
        cached_tokens=sum(cached_tok) if cached_tok else None,
        elapsed_ms=sum(c.elapsed_ms for c in completions),
    )


def grade_rubric_dimension(
    task: TaskSpec,
    outcome: OutcomeSnapshot,
    rubric: RubricDimensionSpec,
    client: JudgeClient,
    *,
    max_parse_retries: int = 1,
) -> GraderResult:
    """隔离评估单个 RubricDimensionSpec；API 异常或解析失败严格降级为 unknown（绝不静默通过）。"""
    evidence = build_blinded_evidence_view(task, outcome, rubric)
    completions: list[JudgeCompletion] = []
    retry_feedback: str | None = None
    attempts = max(1, max_parse_retries + 1)

    for attempt in range(attempts):
        system_prompt, user_prompt = _build_rubric_prompts(
            evidence, retry_feedback=retry_feedback
        )
        try:
            completion = client.complete(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            completions.append(completion)
        except Exception as exc:
            return GraderResult(
                name=f"rubric:{rubric.name}",
                kind="llm_rubric",
                role=rubric.role,
                verdict="unknown",
                score=None,
                weight=rubric.weight,
                dimension=rubric.name,
                reason=f"Judge API error: {type(exc).__name__}",
                usage=_accumulate_usage(completions),
            )

        try:
            verdict, score, reason, cited = _parse_judge_verdict(
                completion.text, rubric
            )
            return GraderResult(
                name=f"rubric:{rubric.name}",
                kind="llm_rubric",
                role=rubric.role,
                verdict=verdict,
                score=score,
                weight=rubric.weight,
                dimension=rubric.name,
                reason=reason,
                evidence=cited,
                usage=_accumulate_usage(completions),
            )
        except ValueError as parse_exc:
            retry_feedback = str(parse_exc)
            if attempt >= attempts - 1:
                return GraderResult(
                    name=f"rubric:{rubric.name}",
                    kind="llm_rubric",
                    role=rubric.role,
                    verdict="unknown",
                    score=None,
                    weight=rubric.weight,
                    dimension=rubric.name,
                    reason=f"Judge output invalid after {attempts} attempt(s): {parse_exc}",
                    usage=_accumulate_usage(completions),
                )

    return GraderResult(
        name=f"rubric:{rubric.name}",
        kind="llm_rubric",
        role=rubric.role,
        verdict="unknown",
        score=None,
        weight=rubric.weight,
        dimension=rubric.name,
        reason="Judge evaluation did not produce a result.",
        usage=_accumulate_usage(completions),
    )
