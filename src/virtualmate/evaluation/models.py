"""定义统一评估框架的请求元数据、试验结果、统计分布、轨迹记录与对比模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
)

from virtualmate.agent import RunTrace, StopReason, TraceStatus

type EvalMode = Literal["fixture", "real"]
type CaseStatus = Literal["passed", "failed", "skipped"]
type HumanReviewStatus = Literal["not_applicable", "pending", "reviewed"]
type DiffClassification = Literal[
    "improved", "regressed", "unchanged", "added", "removed"
]


class CheckResult(BaseModel):
    """单条确定性断言或条件检查的结果记录。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: str
    passed: bool
    detail: str | None = None


class EvalChatStep(BaseModel):
    """单次 run 内单轮模型交互产生的助手回复、工具调用与用量明细。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    step_index: PositiveInt
    finish_reason: str | None = None
    reply: str = ""
    tool_calls: tuple[str, ...] = ()
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None


class EvalRoundRecord(BaseModel):
    """单次试验中某一轮对话或恢复执行的输入、回复、工具及轨迹摘要。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    round_index: PositiveInt
    input: str
    reply: str
    run_id: str
    status: TraceStatus
    stop_reason: StopReason
    tool_calls: tuple[str, ...] = ()
    elapsed_ms: NonNegativeFloat = 0.0
    ttft_ms: NonNegativeFloat | None = None
    peak_context_tokens: NonNegativeInt | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None
    steps: tuple[EvalChatStep, ...] = ()


class TrialResult(BaseModel):
    """单个评估案例在某次重复试验中的执行结果与聚合指标。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    case_id: str
    suite: str
    repeat_index: PositiveInt
    status: CaseStatus
    passed: bool
    checks: tuple[CheckResult, ...] = ()
    error: str | None = None
    elapsed_ms: NonNegativeFloat = 0.0
    ttft_ms: NonNegativeFloat | None = None
    peak_context_tokens: NonNegativeInt | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None
    round_count: NonNegativeInt = 0
    tool_call_count: NonNegativeInt = 0
    tool_error_count: NonNegativeInt = 0
    error_count: NonNegativeInt = 0
    cancelled_count: NonNegativeInt = 0
    max_requests_count: NonNegativeInt = 0
    run_ids: tuple[str, ...] = ()
    rounds: tuple[EvalRoundRecord, ...] = ()


class DistributionStats(BaseModel):
    """重复试验数值指标的分布统计（中位数、极值、极差与四分位距）。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    median: float
    min: float
    max: float
    spread: float
    iqr: float | None = None


class CaseSummary(BaseModel):
    """单个评估案例在 N 次重复试验上的聚合通过率、可靠性与分布统计。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    case_id: str
    suite: str
    description: str
    status: CaseStatus
    repeats: PositiveInt
    passed_count: NonNegativeInt
    skipped_count: NonNegativeInt = 0
    pass_rate: float
    pass_at_k: dict[str, float]
    pass_pow_k: dict[str, float]
    all_passed: bool
    elapsed_ms: DistributionStats | None = None
    ttft_ms: DistributionStats | None = None
    peak_context_tokens: DistributionStats | None = None
    input_tokens: DistributionStats | None = None
    output_tokens: DistributionStats | None = None
    cached_tokens: DistributionStats | None = None
    cache_hit_rate: DistributionStats | None = None
    round_count: DistributionStats | None = None
    error_count: NonNegativeInt = 0
    cancelled_count: NonNegativeInt = 0
    max_requests_count: NonNegativeInt = 0
    tool_error_count: NonNegativeInt = 0
    failed_checks: tuple[str, ...] = ()
    human_review_prompts: tuple[str, ...] = ()
    trials: tuple[TrialResult, ...] = ()


class RunMeta(BaseModel):
    """单次评估运行的来源元数据，用于断点续跑校验与基线对比。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    git_sha: str
    git_dirty: bool
    variant: str
    suite: str
    suite_versions: dict[str, str]
    mode: EvalMode
    requested_model: str
    base_url: str | None = None
    capture_content: bool
    repeats: PositiveInt
    recorded_at: str


class EvalReport(BaseModel):
    """单次评估运行输出的完整结构化报告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    meta: RunMeta
    human_review: HumanReviewStatus
    total_cases: NonNegativeInt
    passed_cases: NonNegativeInt
    failed_cases: NonNegativeInt
    skipped_cases: NonNegativeInt = 0
    pass_rate: float
    error_count: NonNegativeInt = 0
    cancelled_count: NonNegativeInt = 0
    max_requests_count: NonNegativeInt = 0
    tool_error_count: NonNegativeInt = 0
    cases: tuple[CaseSummary, ...] = ()


class EvalTraceRecord(BaseModel):
    """写入 eval_traces.jsonl 的单条结构化运行轨迹索引记录。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    suite: str
    case_id: str
    repeat_index: PositiveInt
    round_index: PositiveInt
    variant: str
    git_sha: str
    trace: RunTrace


class CaseDiff(BaseModel):
    """Before/After 两次评估中单个案例的指标变化与退化分类。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    case_id: str
    suite: str
    classification: DiffClassification
    before_status: CaseStatus | None = None
    after_status: CaseStatus | None = None
    before_pass_rate: float | None = None
    after_pass_rate: float | None = None
    pass_rate_delta: float | None = None
    before_median_elapsed_ms: float | None = None
    after_median_elapsed_ms: float | None = None
    elapsed_ms_delta: float | None = None
    before_median_ttft_ms: float | None = None
    after_median_ttft_ms: float | None = None
    ttft_ms_delta: float | None = None
    before_median_peak_context_tokens: float | None = None
    after_median_peak_context_tokens: float | None = None
    peak_context_tokens_delta: float | None = None
    before_median_input_tokens: float | None = None
    after_median_input_tokens: float | None = None
    input_tokens_delta: float | None = None
    before_median_output_tokens: float | None = None
    after_median_output_tokens: float | None = None
    output_tokens_delta: float | None = None
    before_median_cached_tokens: float | None = None
    after_median_cached_tokens: float | None = None
    cached_tokens_delta: float | None = None
    before_median_cache_hit_rate: float | None = None
    after_median_cache_hit_rate: float | None = None
    cache_hit_rate_delta: float | None = None
    before_tool_error_count: NonNegativeInt = 0
    after_tool_error_count: NonNegativeInt = 0
    tool_error_delta: int = 0
    before_error_count: NonNegativeInt = 0
    after_error_count: NonNegativeInt = 0
    before_max_requests_count: NonNegativeInt = 0
    after_max_requests_count: NonNegativeInt = 0
    reasons: tuple[str, ...] = ()


class DiffReport(BaseModel):
    """Before/After 两次评估对比生成的汇总报告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    before: RunMeta
    after: RunMeta
    recorded_at: str
    improved_count: NonNegativeInt = 0
    regressed_count: NonNegativeInt = 0
    unchanged_count: NonNegativeInt = 0
    added_count: NonNegativeInt = 0
    removed_count: NonNegativeInt = 0
    before_pass_rate: float
    after_pass_rate: float
    pass_rate_delta: float
    cases: tuple[CaseDiff, ...] = ()
