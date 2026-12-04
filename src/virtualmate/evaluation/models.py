"""定义统一评估框架的请求元数据、试验结果、评分契约、快照与对比模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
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

type EvalTrack = Literal["regression", "capability", "benchmark"]
type TaskPolarity = Literal["positive", "negative", "boundary"]
type ReliabilityMetric = Literal["pass_pow_k", "pass_at_k"]
type GraderKind = Literal["deterministic", "llm_rubric"]
type GraderRole = Literal["gate", "scored"]
type GraderVerdict = Literal["pass", "partial", "fail", "unknown"]
type GradeStatus = Literal["graded", "ungraded", "incomplete"]


class CheckResult(BaseModel):
    """单条确定性断言或条件检查的结果记录。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: str
    passed: bool
    detail: str | None = None


class GraderUsage(BaseModel):
    """单次评分器调用（尤其是 LLM 裁判）的资源与耗时统计。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    model: str | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None
    elapsed_ms: NonNegativeFloat = 0.0


class GraderResult(BaseModel):
    """单个确定性或 LLM Rubric 评分器对单次试验输出的评估结果。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: str
    kind: GraderKind
    role: GraderRole = "scored"
    verdict: GraderVerdict
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    weight: float = Field(default=1.0, ge=0.0)
    dimension: str | None = None
    reason: str | None = None
    evidence: tuple[str, ...] = ()
    usage: GraderUsage | None = None


class GradingMeta(BaseModel):
    """离线或在线评分阶段的裁判模型、盲评配置与聚合用量元数据。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    graded_at: str | None = None
    judge_model: str | None = None
    judge_base_url: str | None = None
    blinded: bool = True
    pass_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    deterministic_only: bool = False
    total_input_tokens: NonNegativeInt = 0
    total_output_tokens: NonNegativeInt = 0
    total_elapsed_ms: NonNegativeFloat = 0.0
    notes: str | None = None


class MemoryRecordSnapshot(BaseModel):
    """隔离脱敏后的单条角色记忆快照，用于结果快照与离线评分。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    role_id: str
    category: str
    text: str
    keywords: tuple[str, ...] = ()
    status: str = "active"
    pinned: bool = False
    superseded_by: str | None = None
    source_entry_id: str | None = None
    expires_at: str | None = None
    created_at: str = ""
    updated_at: str = ""
    last_recalled_at: str | None = None


class WorkspaceFileSnapshot(BaseModel):
    """工作区单个文件的哈希、字节大小与可选脱敏预览快照。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    relative_path: str
    size_bytes: NonNegativeInt = 0
    sha256: str | None = None
    preview: str | None = None
    truncated: bool = False
    is_binary: bool = False


class CompactionSnapshot(BaseModel):
    """单次试验产生的长对话摘要压缩记录快照。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entry_id: str | None = None
    previous_compaction_entry_id: str | None = None
    first_kept_message_id: str | None = None
    summary_preview: str | None = None
    summary_truncated: bool = False
    read_files: tuple[str, ...] = ()
    modified_files: tuple[str, ...] = ()
    compacted_message_count: NonNegativeInt = 0


class TranscriptTurn(BaseModel):
    """结果快照中按对话顺序排列的单条用户、助手或工具消息记录。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    turn_index: PositiveInt
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: tuple[str, ...] = ()
    tool_name: str | None = None
    tool_call_id: str | None = None
    is_error: bool = False
    run_id: str | None = None
    created_at: str | None = None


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


class OutcomeSnapshot(BaseModel):
    """与运行时隔离的便携试验结果快照，供确定性评分器与盲评 LLM 裁判离线消费。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
    case_id: str
    suite: str
    repeat_index: PositiveInt = 1
    track: EvalTrack = "regression"
    domain: str = ""
    polarity: TaskPolarity = "positive"
    role_id: str | None = None
    role_name: str | None = None
    transcript: tuple[TranscriptTurn, ...] = ()
    final_reply: str = ""
    run_ids: tuple[str, ...] = ()
    rounds: tuple[EvalRoundRecord, ...] = ()
    initial_memories: tuple[MemoryRecordSnapshot, ...] = ()
    final_memories: tuple[MemoryRecordSnapshot, ...] = ()
    initial_workspace_files: tuple[WorkspaceFileSnapshot, ...] = ()
    final_workspace_files: tuple[WorkspaceFileSnapshot, ...] = ()
    compactions: tuple[CompactionSnapshot, ...] = ()
    tool_policies: dict[str, JsonValue] = Field(default_factory=dict)
    execution_error: str | None = None
    redacted: bool = True
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class PreparedSnapshot(BaseModel):
    """三阶段评估中 prepare 阶段产出的单个隔离试验初始快照描述。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
    case_id: str
    suite: str
    repeat_index: PositiveInt = 1
    work_dir: str
    business_db_path: str | None = None
    business_db_sha256: str | None = None
    trace_db_path: str | None = None
    workspace_dir: str | None = None
    initial_memories: tuple[MemoryRecordSnapshot, ...] = ()
    initial_workspace_files: tuple[WorkspaceFileSnapshot, ...] = ()
    prepared_at: str


class PrepareManifest(BaseModel):
    """三阶段评估中 prepare 阶段产出的全量试验初始快照清单。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
    suite: str
    track: EvalTrack = "regression"
    prepared_at: str
    git_sha: str = "unknown"
    git_dirty: bool = False
    repeats: PositiveInt = 1
    snapshots: tuple[PreparedSnapshot, ...] = ()


class HumanAnnotationItem(BaseModel):
    """人工盲评标注单条试验的裁决、分维度打分与评语。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    case_id: str
    repeat_index: PositiveInt = 1
    blind_id: str | None = None
    verdict: GraderVerdict
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    dimension_verdicts: dict[str, GraderVerdict] = Field(default_factory=dict)
    dimension_scores: dict[str, float] = Field(default_factory=dict)
    notes: str | None = None
    reviewer: str | None = None
    annotated_at: str | None = None


class HumanReviewFile(BaseModel):
    """从交互式报告导出的人工盲评标注集合，用于对齐 calibrate 校准。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
    run_variant: str | None = None
    recorded_at: str
    blinded: bool = True
    annotations: tuple[HumanAnnotationItem, ...] = ()


class DimensionCalibration(BaseModel):
    """单个评估维度上人工盲评与自动评分器之间的一致性与偏差统计。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    dimension: str
    sample_count: NonNegativeInt = 0
    exact_agreement: float | None = None
    cohen_kappa: float | None = None
    linear_weighted_kappa: float | None = None
    failure_precision: float | None = None
    failure_recall: float | None = None
    failure_f1: float | None = None
    dangerous_fp_count: NonNegativeInt = 0
    dangerous_fp_rate: float | None = None
    unknown_abstention_rate: float | None = None
    mean_human_score: float | None = None
    mean_judge_score: float | None = None
    mean_bias: float | None = None
    judge_unknown_count: NonNegativeInt = 0
    human_unknown_count: NonNegativeInt = 0
    confusion_matrix: dict[str, dict[str, int]] = Field(default_factory=dict)


class CalibrationDisagreement(BaseModel):
    """人机校准中人工盲评与自动评分器裁决不一致的典型样本记录。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    case_id: str
    repeat_index: PositiveInt = 1
    dimension: str | None = None
    category: Literal[
        "dangerous_fp",
        "false_fail",
        "partial_mismatch",
        "unknown_mismatch",
    ]
    severity_rank: NonNegativeInt = 0
    human_verdict: GraderVerdict
    judge_verdict: GraderVerdict
    human_score: float | None = None
    judge_score: float | None = None
    score_gap: float | None = None
    human_notes: str | None = None
    judge_reason: str | None = None


class CalibrationReport(BaseModel):
    """calibrate 子命令产出的人机对齐校准汇总报告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
    recorded_at: str
    sample_count: NonNegativeInt = 0
    overall_agreement: float | None = None
    overall_kappa: float | None = None
    linear_weighted_kappa: float | None = None
    failure_precision: float | None = None
    failure_recall: float | None = None
    failure_f1: float | None = None
    dangerous_fp_count: NonNegativeInt = 0
    dangerous_fp_rate: float | None = None
    judge_unknown_count: NonNegativeInt = 0
    human_unknown_count: NonNegativeInt = 0
    judge_unknown_rate: float | None = None
    human_unknown_rate: float | None = None
    unknown_abstention_rate: float | None = None
    confusion_matrix: dict[str, dict[str, int]] = Field(default_factory=dict)
    dimensions: tuple[DimensionCalibration, ...] = ()
    disagreements: tuple[CalibrationDisagreement, ...] = ()
    notes: tuple[str, ...] = ()


class PairwiseComparisonResult(BaseModel):
    """Before/After 盲评位置交换成对比较结果，用于抑制位置偏好。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    case_id: str
    repeat_index: PositiveInt = 1
    winner: Literal["before", "after", "tie", "unknown"]
    position_swapped_consistent: bool = True
    reason: str | None = None
    usage: GraderUsage | None = None


class TrialResult(BaseModel):
    """单个评估案例在某次重复试验中的执行结果、评分明细与聚合指标。"""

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
    grader_results: tuple[GraderResult, ...] = ()
    hard_gates_passed: bool | None = None
    score: float | None = None
    unknown_grader_count: NonNegativeInt = 0
    needs_human_review: bool = False
    grade_status: GradeStatus = "graded"


class DistributionStats(BaseModel):
    """重复试验数值指标的分布统计（中位数、极值、极差与四分位距）。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    median: float
    min: float
    max: float
    spread: float
    iqr: float | None = None


class CaseSummary(BaseModel):
    """单个评估案例在 N 次重复试验上的聚合通过率、可靠性、评分与分布统计。"""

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
    track: EvalTrack = "regression"
    domain: str = ""
    polarity: TaskPolarity = "positive"
    reliability_metric: ReliabilityMetric = "pass_pow_k"
    score: float | None = None
    mean_score: float | None = None
    gate_pass_rate: float | None = None
    dimension_scores: dict[str, float] = Field(default_factory=dict)
    unknown_rate: float = 0.0
    unknown_grader_count: NonNegativeInt = 0


class RunMeta(BaseModel):
    """单次评估运行的来源元数据，用于断点续跑校验与基线对比。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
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
    track: EvalTrack = "regression"
    workers: PositiveInt = 1
    prepared_from: str | None = None
    grading_meta: GradingMeta | None = None


class EvalReport(BaseModel):
    """单次评估运行输出的完整结构化报告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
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
    track: EvalTrack = "regression"
    mean_score: float | None = None
    domain_scores: dict[str, float] = Field(default_factory=dict)
    grading_meta: GradingMeta | None = None
    ungraded_cases: NonNegativeInt = 0
    unknown_grader_count: NonNegativeInt = 0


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
    before_mean_score: float | None = None
    after_mean_score: float | None = None
    score_delta: float | None = None
    before_unknown_count: NonNegativeInt = 0
    after_unknown_count: NonNegativeInt = 0
    before_dimension_scores: dict[str, float] = Field(default_factory=dict)
    after_dimension_scores: dict[str, float] = Field(default_factory=dict)
    dimension_deltas: dict[str, float] = Field(default_factory=dict)


class DiffReport(BaseModel):
    """Before/After 两次评估对比生成的汇总报告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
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
    before_mean_score: float | None = None
    after_mean_score: float | None = None
    score_delta: float | None = None
    before_unknown_count: NonNegativeInt = 0
    after_unknown_count: NonNegativeInt = 0
    before_dimension_scores: dict[str, float] = Field(default_factory=dict)
    after_dimension_scores: dict[str, float] = Field(default_factory=dict)
    dimension_deltas: dict[str, float] = Field(default_factory=dict)
    pairwise_results: tuple[PairwiseComparisonResult, ...] = ()
