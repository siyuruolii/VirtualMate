"""实现单次试验混合评分（确定性 + 隔离 LLM 裁判）与零 SQLite 离线目录重评（grade）。"""

from __future__ import annotations

import json
import math
import os
import statistics
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from virtualmate.agent import RunTrace

from .graders import (
    GraderAggregationSummary,
    JudgeClient,
    JudgeConfig,
    OpenAIJudgeClient,
    aggregate_grader_results,
    grade_rubric_dimension,
    run_deterministic_grader,
)
from .io_utils import atomic_write_text
from .models import (
    CaseStatus,
    CaseSummary,
    CheckResult,
    DistributionStats,
    EvalReport,
    EvalTraceRecord,
    EvalTrack,
    GraderResult,
    GradingMeta,
    HumanReviewStatus,
    OutcomeSnapshot,
    ReliabilityMetric,
    RunMeta,
    TaskPolarity,
    TrialResult,
)
from .spec_models import TaskSpec, load_task_specs_toml

type JudgeMode = Literal["auto", "on", "off"]


def compute_pass_at_k(n: int, c: int, k: int) -> float:
    """计算无偏估计 pass@k = 1 - C(N - c, k) / C(N, k)。"""
    if n <= 0 or k <= 0 or k > n:
        raise ValueError(f"Invalid pass@k parameters: n={n}, c={c}, k={k}.")
    if c <= 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - (math.comb(n - c, k) / math.comb(n, k))


def compute_pass_pow_k(n: int, c: int, k: int) -> float:
    """计算连续可靠性 pass^k = (c / N)^k。"""
    if n <= 0 or k <= 0:
        raise ValueError(f"Invalid pass^k parameters: n={n}, c={c}, k={k}.")
    return float((c / n) ** k)


def compute_distribution(values: Sequence[float | int]) -> DistributionStats | None:
    """计算非空样本的中位数、极值、极差及 N >= 4 时的四分位距（IQR）。"""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    median = float(statistics.median(ordered))
    min_val = ordered[0]
    max_val = ordered[-1]
    spread = max_val - min_val
    iqr: float | None = None
    if len(ordered) >= 4:
        quartiles = statistics.quantiles(ordered, n=4, method="inclusive")
        iqr = quartiles[2] - quartiles[0]
    return DistributionStats(
        median=median,
        min=min_val,
        max=max_val,
        spread=spread,
        iqr=iqr,
    )


def check_to_grader_result(check: CheckResult) -> GraderResult:
    """将传统 CheckResult 桥接为确定性门控 GraderResult。"""
    return GraderResult(
        name=check.name,
        kind="deterministic",
        role="gate",
        verdict="pass" if check.passed else "fail",
        score=1.0 if check.passed else 0.0,
        reason=check.detail,
    )


def grade_trial(
    task: TaskSpec | None,
    outcome: OutcomeSnapshot,
    traces: Sequence[RunTrace],
    *,
    judge_client: JudgeClient | None = None,
    judge_mode: JudgeMode = "auto",
    legacy_checks: Sequence[CheckResult] = (),
    pass_threshold: float | None = None,
) -> tuple[tuple[GraderResult, ...], GraderAggregationSummary]:
    """对单次试验执行确定性评分与可选 LLM Rubric 盲评，并汇总为混合评分摘要。"""
    results: list[GraderResult] = []
    if task is None:
        results.extend(check_to_grader_result(chk) for chk in legacy_checks)
        threshold = 0.75 if pass_threshold is None else pass_threshold
        summary = aggregate_grader_results(
            results,
            pass_threshold=threshold,
            execution_error=outcome.execution_error,
        )
        return tuple(results), summary

    for check_spec in task.deterministic_checks:
        results.append(run_deterministic_grader(check_spec, outcome, traces))

    if task.rubric_dimensions and judge_mode != "off":
        if judge_client is not None:
            for rubric in task.rubric_dimensions:
                results.append(
                    grade_rubric_dimension(task, outcome, rubric, judge_client)
                )
        elif judge_mode == "on":
            for rubric in task.rubric_dimensions:
                results.append(
                    GraderResult(
                        name=f"rubric:{rubric.name}",
                        kind="llm_rubric",
                        role=rubric.role,
                        verdict="unknown",
                        score=None,
                        weight=rubric.weight,
                        dimension=rubric.name,
                        reason="Judge requested (--judge on) without configured JudgeClient.",
                    )
                )

    threshold = task.pass_threshold if pass_threshold is None else pass_threshold
    summary = aggregate_grader_results(
        results,
        pass_threshold=threshold,
        execution_error=outcome.execution_error,
    )
    return tuple(results), summary


def summarize_case_trials(
    *,
    case_id: str,
    suite: str,
    description: str,
    trials: Sequence[TrialResult],
    repeats: int,
    human_review_prompts: Sequence[str] = (),
    track: EvalTrack = "regression",
    domain: str = "",
    polarity: TaskPolarity = "positive",
    reliability_metric: ReliabilityMetric = "pass_pow_k",
) -> CaseSummary:
    """将某个案的 N 次 TrialResult 聚合成兼顾 v1 统计与 v2 分数/门控/未知率的 CaseSummary。"""
    ordered_trials = tuple(sorted(trials, key=lambda item: item.repeat_index))
    active_trials = [trial for trial in ordered_trials if trial.status != "skipped"]
    skipped_count = sum(1 for trial in ordered_trials if trial.status == "skipped")

    if not active_trials and ordered_trials and skipped_count == len(ordered_trials):
        return CaseSummary(
            case_id=case_id,
            suite=suite,
            description=description,
            status="skipped",
            repeats=repeats,
            passed_count=0,
            skipped_count=skipped_count,
            pass_rate=0.0,
            pass_at_k={"1": 0.0, str(repeats): 0.0},
            pass_pow_k={"1": 0.0, str(repeats): 0.0},
            all_passed=False,
            human_review_prompts=tuple(human_review_prompts),
            trials=ordered_trials,
            track=track,
            domain=domain,
            polarity=polarity,
            reliability_metric=reliability_metric,
        )

    n = len(active_trials)
    c = sum(1 for trial in active_trials if trial.passed)
    pass_rate = c / n if n > 0 else 0.0
    k_str = str(n)
    pass_at_k = {
        "1": compute_pass_at_k(n, c, 1),
        k_str: compute_pass_at_k(n, c, n),
    }
    pass_pow_k = {
        "1": compute_pass_pow_k(n, c, 1),
        k_str: compute_pass_pow_k(n, c, n),
    }
    all_passed = c == n and n == repeats

    failed_check_names: list[str] = []
    seen_failed: set[str] = set()
    for trial in active_trials:
        for check in trial.checks:
            if not check.passed and check.name not in seen_failed:
                seen_failed.add(check.name)
                failed_check_names.append(check.name)
        for gres in trial.grader_results:
            if gres.verdict in ("fail", "unknown") and gres.name not in seen_failed:
                seen_failed.add(gres.name)
                failed_check_names.append(gres.name)

    input_tokens = [
        trial.input_tokens for trial in active_trials if trial.input_tokens is not None
    ]
    output_tokens = [
        trial.output_tokens
        for trial in active_trials
        if trial.output_tokens is not None
    ]
    cached_tokens = [
        trial.cached_tokens
        for trial in active_trials
        if trial.cached_tokens is not None
    ]
    cache_hit_rates = [
        trial.cached_tokens / trial.input_tokens
        for trial in active_trials
        if trial.cached_tokens is not None
        and trial.input_tokens is not None
        and trial.input_tokens > 0
    ]
    ttft_values = [
        trial.ttft_ms for trial in active_trials if trial.ttft_ms is not None
    ]
    peak_context_tokens = [
        trial.peak_context_tokens
        for trial in active_trials
        if trial.peak_context_tokens is not None
    ]

    trial_scores = [trial.score for trial in active_trials if trial.score is not None]
    mean_score = sum(trial_scores) / len(trial_scores) if trial_scores else None
    gate_flags = [
        trial.hard_gates_passed
        for trial in active_trials
        if trial.hard_gates_passed is not None
    ]
    gate_pass_rate = (
        sum(1 for flag in gate_flags if flag) / len(gate_flags) if gate_flags else None
    )

    dim_buckets: dict[str, list[float]] = {}
    total_grader_count = 0
    unknown_grader_count = 0
    for trial in active_trials:
        total_grader_count += len(trial.grader_results)
        unknown_grader_count += trial.unknown_grader_count
        for gres in trial.grader_results:
            if gres.dimension and gres.verdict != "unknown" and gres.score is not None:
                dim_buckets.setdefault(gres.dimension, []).append(gres.score)
    dimension_scores = {
        dim: sum(vals) / len(vals) for dim, vals in sorted(dim_buckets.items())
    }
    unknown_rate = (
        unknown_grader_count / total_grader_count if total_grader_count > 0 else 0.0
    )

    if reliability_metric == "pass_at_k" and track != "regression":
        case_passed = c >= 1
    else:
        case_passed = all_passed
    status: CaseStatus = "passed" if case_passed else "failed"

    return CaseSummary(
        case_id=case_id,
        suite=suite,
        description=description,
        status=status,
        repeats=repeats,
        passed_count=c,
        skipped_count=skipped_count,
        pass_rate=pass_rate,
        pass_at_k=pass_at_k,
        pass_pow_k=pass_pow_k,
        all_passed=all_passed,
        elapsed_ms=compute_distribution([trial.elapsed_ms for trial in active_trials]),
        ttft_ms=compute_distribution(ttft_values),
        peak_context_tokens=compute_distribution(peak_context_tokens),
        input_tokens=compute_distribution(input_tokens),
        output_tokens=compute_distribution(output_tokens),
        cached_tokens=compute_distribution(cached_tokens),
        cache_hit_rate=compute_distribution(cache_hit_rates),
        round_count=compute_distribution(
            [trial.round_count for trial in active_trials]
        ),
        error_count=sum(trial.error_count for trial in active_trials),
        cancelled_count=sum(trial.cancelled_count for trial in active_trials),
        max_requests_count=sum(trial.max_requests_count for trial in active_trials),
        tool_error_count=sum(trial.tool_error_count for trial in active_trials),
        failed_checks=tuple(failed_check_names),
        human_review_prompts=tuple(human_review_prompts),
        trials=ordered_trials,
        track=track,
        domain=domain,
        polarity=polarity,
        reliability_metric=reliability_metric,
        score=mean_score,
        mean_score=mean_score,
        gate_pass_rate=gate_pass_rate,
        dimension_scores=dimension_scores,
        unknown_rate=unknown_rate,
        unknown_grader_count=unknown_grader_count,
    )


def build_grading_meta_from_trials(
    trials: Sequence[TrialResult],
    *,
    judge_config: JudgeConfig | None = None,
    deterministic_only: bool = False,
    pass_threshold: float = 0.75,
    extra_notes: str | None = None,
) -> GradingMeta:
    """从全部试验的 GraderResult 用量统计与裁判配置汇总 GradingMeta。"""
    total_in = 0
    total_out = 0
    total_ms = 0.0
    for trial in trials:
        for gres in trial.grader_results:
            if gres.usage is not None:
                if gres.usage.input_tokens is not None:
                    total_in += gres.usage.input_tokens
                if gres.usage.output_tokens is not None:
                    total_out += gres.usage.output_tokens
                total_ms += gres.usage.elapsed_ms

    notes_parts: list[str] = []
    if judge_config is not None and judge_config.self_judge_warning:
        notes_parts.append("self_judge_warning=True (judge_model == subject_model)")
    if extra_notes:
        notes_parts.append(extra_notes)

    return GradingMeta(
        graded_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        judge_model=judge_config.model if judge_config is not None else None,
        judge_base_url=judge_config.base_url if judge_config is not None else None,
        blinded=True,
        pass_threshold=pass_threshold,
        deterministic_only=deterministic_only,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_elapsed_ms=total_ms,
        notes="; ".join(notes_parts) if notes_parts else None,
    )


def build_eval_report(
    meta: RunMeta,
    summaries: Sequence[CaseSummary],
    *,
    track: EvalTrack | None = None,
    grading_meta: GradingMeta | None = None,
) -> EvalReport:
    """从 RunMeta 与 CaseSummary 序列构建 v2 EvalReport。"""
    passed_cases = sum(1 for item in summaries if item.status == "passed")
    failed_cases = sum(1 for item in summaries if item.status == "failed")
    skipped_cases = sum(1 for item in summaries if item.status == "skipped")
    evaluated_cases = passed_cases + failed_cases
    pass_rate = (passed_cases / evaluated_cases) if evaluated_cases > 0 else 0.0

    needs_review = any(
        trial.needs_human_review for item in summaries for trial in item.trials
    )
    human_review: HumanReviewStatus = (
        "pending" if (meta.mode == "real" or needs_review) else "not_applicable"
    )

    resolved_track: EvalTrack = track or meta.track
    case_scores = [item.mean_score for item in summaries if item.mean_score is not None]
    mean_score = sum(case_scores) / len(case_scores) if case_scores else None

    domain_buckets: dict[str, list[float]] = {}
    for item in summaries:
        if item.domain and item.mean_score is not None:
            domain_buckets.setdefault(item.domain, []).append(item.mean_score)
    domain_scores = {
        dom: sum(vals) / len(vals) for dom, vals in sorted(domain_buckets.items())
    }

    ungraded_cases = sum(
        1
        for item in summaries
        if any(trial.grade_status == "ungraded" for trial in item.trials)
    )
    unknown_grader_count = sum(item.unknown_grader_count for item in summaries)

    return EvalReport(
        meta=meta,
        human_review=human_review,
        total_cases=len(summaries),
        passed_cases=passed_cases,
        failed_cases=failed_cases,
        skipped_cases=skipped_cases,
        pass_rate=pass_rate,
        error_count=sum(item.error_count for item in summaries),
        cancelled_count=sum(item.cancelled_count for item in summaries),
        max_requests_count=sum(item.max_requests_count for item in summaries),
        tool_error_count=sum(item.tool_error_count for item in summaries),
        cases=tuple(summaries),
        track=resolved_track,
        mean_score=mean_score,
        domain_scores=domain_scores,
        grading_meta=grading_meta,
        ungraded_cases=ungraded_cases,
        unknown_grader_count=unknown_grader_count,
    )


def resolve_judge_for_grading(
    *,
    judge_mode: JudgeMode,
    judge_config: JudgeConfig | None,
    judge_client: JudgeClient | None,
    has_rubrics: bool,
    run_mode: str,
    subject_model: str,
) -> tuple[JudgeConfig | None, JudgeClient | None, bool]:
    """根据 judge_mode 与环境密钥隔离契约解析裁判配置与客户端，返回 (config, client, deterministic_only)。"""
    if judge_mode == "off" or not has_rubrics:
        return None, None, True
    if judge_client is not None:
        cfg = judge_config
        if cfg is None and hasattr(judge_client, "config"):
            maybe_cfg = getattr(judge_client, "config")
            if isinstance(maybe_cfg, JudgeConfig):
                cfg = maybe_cfg
        return cfg, judge_client, False
    if judge_config is not None:
        return judge_config, OpenAIJudgeClient(judge_config), False
    if judge_mode == "on":
        cfg = JudgeConfig.from_env(subject_model=subject_model)
        return cfg, OpenAIJudgeClient(cfg), False

    # judge_mode == "auto"
    has_custom_url = bool(os.environ.get("EVAL_JUDGE_BASE_URL", "").strip())
    has_judge_key = bool(os.environ.get("EVAL_JUDGE_API_KEY", "").strip())
    has_openai_key = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    if has_custom_url or has_judge_key or (run_mode != "fixture" and has_openai_key):
        cfg = JudgeConfig.from_env(subject_model=subject_model)
        return cfg, OpenAIJudgeClient(cfg), False
    return None, None, True


def _load_outcomes_jsonl(jsonl_path: Path) -> list[OutcomeSnapshot]:
    """从 eval_outcomes.jsonl 加载并按 (case_id, repeat_index) 去重保序返回快照列表。"""
    if not jsonl_path.is_file():
        raise FileNotFoundError(f"Missing eval_outcomes.jsonl in {jsonl_path.parent}")
    ordered: list[OutcomeSnapshot] = []
    seen: set[tuple[str, int]] = set()
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            snap = OutcomeSnapshot.model_validate_json(line)
        except ValueError:
            continue
        key = (snap.case_id, snap.repeat_index)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(snap)
    return ordered


def _load_traces_grouped(
    jsonl_path: Path,
) -> tuple[list[EvalTraceRecord], dict[tuple[str, int], list[RunTrace]]]:
    """从 eval_traces.jsonl 加载去重轨迹，并按 (case_id, repeat_index) 分组。"""
    if not jsonl_path.is_file():
        return [], {}
    records: list[EvalTraceRecord] = []
    grouped: dict[tuple[str, int], list[RunTrace]] = {}
    seen_run_ids: set[str] = set()
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = EvalTraceRecord.model_validate_json(line)
        except ValueError:
            continue
        if rec.trace.run_id in seen_run_ids:
            continue
        seen_run_ids.add(rec.trace.run_id)
        records.append(rec)
        grouped.setdefault((rec.case_id, rec.repeat_index), []).append(rec.trace)
    return records, grouped


def _load_task_specs_map(
    input_dir: Path, tasks_file: Path | None
) -> dict[str, TaskSpec]:
    """从 task_specs.json 及可选 tasks_file 加载任务规格映射（按 id 索引）。"""
    specs: dict[str, TaskSpec] = {}
    spec_json_path = input_dir / "task_specs.json"
    if spec_json_path.is_file():
        raw = json.loads(spec_json_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            for item in raw:
                task = TaskSpec.model_validate_json(json.dumps(item))
                specs[task.id] = task
    if tasks_file is not None:
        resolved = tasks_file.resolve()
        if resolved.is_dir():
            for path in sorted(resolved.glob("*.toml")):
                for task in load_task_specs_toml(path):
                    specs[task.id] = task
        elif resolved.suffix.lower() == ".json":
            raw_list = json.loads(resolved.read_text(encoding="utf-8"))
            if isinstance(raw_list, list):
                for item in raw_list:
                    task = TaskSpec.model_validate_json(json.dumps(item))
                    specs[task.id] = task
        else:
            for task in load_task_specs_toml(resolved):
                specs[task.id] = task
    return specs


def _grade_checkpoint_path(output_dir: Path, case_id: str, repeat_index: int) -> Path:
    """构造离线重评单条试验的原子检查点路径。"""
    return output_dir / "state" / "grades" / f"{case_id}__trial-{repeat_index}.json"


def _build_graded_trial_result(
    *,
    outcome: OutcomeSnapshot,
    traces: Sequence[RunTrace],
    task: TaskSpec | None,
    previous_trial: TrialResult | None,
    judge_client: JudgeClient | None,
    judge_mode: JudgeMode,
) -> TrialResult:
    """结合快照、轨迹与 TaskSpec 执行混合评分并产出更新后的 TrialResult。"""
    legacy_checks = previous_trial.checks if previous_trial is not None else ()
    grader_results, summary = grade_trial(
        task,
        outcome,
        traces,
        judge_client=judge_client,
        judge_mode=judge_mode,
        legacy_checks=legacy_checks,
    )
    in_tokens = [t.input_tokens for t in traces if t.input_tokens is not None]
    out_tokens = [t.output_tokens for t in traces if t.output_tokens is not None]
    cached_tokens = [t.cached_tokens for t in traces if t.cached_tokens is not None]
    ttft_vals = [
        float(span.ttft_ms)
        for t in traces
        for span in t.spans
        if span.operation == "chat" and span.ttft_ms is not None
    ]
    peak_vals = [
        val
        for t in traces
        for val in (
            [t.context_budget.estimated_input_tokens] if t.context_budget else []
        )
        + [
            span.context_budget.estimated_input_tokens
            for span in t.spans
            if span.context_budget is not None
        ]
    ]
    return TrialResult(
        case_id=outcome.case_id,
        suite=outcome.suite,
        repeat_index=outcome.repeat_index,
        status="passed" if summary.passed else "failed",
        passed=summary.passed,
        checks=legacy_checks,
        error=outcome.execution_error,
        elapsed_ms=sum(t.elapsed_ms for t in traces),
        ttft_ms=(
            float(statistics.median(ttft_vals))
            if ttft_vals
            else (previous_trial.ttft_ms if previous_trial else None)
        ),
        peak_context_tokens=(
            max(peak_vals)
            if peak_vals
            else (previous_trial.peak_context_tokens if previous_trial else None)
        ),
        input_tokens=(
            sum(in_tokens)
            if in_tokens
            else (previous_trial.input_tokens if previous_trial else None)
        ),
        output_tokens=(
            sum(out_tokens)
            if out_tokens
            else (previous_trial.output_tokens if previous_trial else None)
        ),
        cached_tokens=(
            sum(cached_tokens)
            if cached_tokens
            else (previous_trial.cached_tokens if previous_trial else None)
        ),
        round_count=sum(t.round_count for t in traces) or len(outcome.rounds),
        tool_call_count=sum(t.tool_call_count for t in traces),
        tool_error_count=sum(t.tool_error_count for t in traces),
        error_count=sum(1 for t in traces if t.status == "error"),
        cancelled_count=sum(1 for t in traces if t.status == "cancelled"),
        max_requests_count=sum(1 for t in traces if t.stop_reason == "max_requests"),
        run_ids=outcome.run_ids,
        rounds=outcome.rounds,
        grader_results=grader_results,
        hard_gates_passed=summary.hard_gates_passed,
        score=summary.score,
        unknown_grader_count=summary.unknown_count,
        needs_human_review=summary.needs_human_review,
        grade_status=summary.grade_status,
    )


def grade_directory(
    input_dir: Path,
    output_dir: Path | None = None,
    *,
    judge_config: JudgeConfig | None = None,
    judge_client: JudgeClient | None = None,
    judge_mode: JudgeMode = "auto",
    workers: int = 1,
    resume: bool = False,
    tasks_file: Path | None = None,
) -> EvalReport:
    """纯离线重评目录（零 .sqlite3 依赖）：读取 eval_outcomes.jsonl + eval_traces.jsonl + task_specs.json 并写入报告。"""
    if workers < 1:
        raise ValueError("--workers must be >= 1.")
    resolved_in = input_dir.resolve()
    resolved_out = (output_dir if output_dir is not None else input_dir).resolve()
    meta_path = resolved_in / "run_meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"Missing run_meta.json in {resolved_in}")

    meta = RunMeta.model_validate_json(meta_path.read_text(encoding="utf-8"))
    outcomes = _load_outcomes_jsonl(resolved_in / "eval_outcomes.jsonl")
    trace_records, traces_by_key = _load_traces_grouped(
        resolved_in / "eval_traces.jsonl"
    )
    specs_by_id = _load_task_specs_map(resolved_in, tasks_file)

    previous_trials_by_key: dict[tuple[str, int], TrialResult] = {}
    existing_report_path = resolved_in / "report.json"
    if existing_report_path.is_file():
        prev_report = EvalReport.model_validate_json(
            existing_report_path.read_text(encoding="utf-8")
        )
        for case_summary in prev_report.cases:
            for trial in case_summary.trials:
                previous_trials_by_key[(trial.case_id, trial.repeat_index)] = trial

    has_rubrics = any(
        (task := specs_by_id.get(outcome.case_id)) is not None
        and bool(task.rubric_dimensions)
        for outcome in outcomes
    )
    resolved_cfg, resolved_client, det_only = resolve_judge_for_grading(
        judge_mode=judge_mode,
        judge_config=judge_config,
        judge_client=judge_client,
        has_rubrics=has_rubrics,
        run_mode=meta.mode,
        subject_model=meta.requested_model,
    )

    if resolved_out != resolved_in:
        resolved_out.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            resolved_out / "eval_outcomes.jsonl",
            "".join(o.model_dump_json() + "\n" for o in outcomes),
        )
        atomic_write_text(
            resolved_out / "eval_traces.jsonl",
            "".join(r.model_dump_json() + "\n" for r in trace_records),
        )
        if specs_by_id:
            atomic_write_text(
                resolved_out / "task_specs.json",
                json.dumps(
                    [spec.model_dump(mode="json") for spec in specs_by_id.values()],
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
            )

    trials_by_key: dict[tuple[str, int], TrialResult] = {}
    if resume:
        for outcome in outcomes:
            ckpt = _grade_checkpoint_path(
                resolved_out, outcome.case_id, outcome.repeat_index
            )
            if not ckpt.is_file():
                continue
            try:
                loaded = TrialResult.model_validate_json(
                    ckpt.read_text(encoding="utf-8")
                )
            except ValueError:
                continue
            if (
                loaded.case_id == outcome.case_id
                and loaded.repeat_index == outcome.repeat_index
            ):
                trials_by_key[(outcome.case_id, outcome.repeat_index)] = loaded

    pending = [
        outcome
        for outcome in outcomes
        if (outcome.case_id, outcome.repeat_index) not in trials_by_key
    ]

    def _grade_one(outcome: OutcomeSnapshot) -> TrialResult:
        """在工作线程中执行单条试验离线评分，绝不写入共享输出文件。"""
        key = (outcome.case_id, outcome.repeat_index)
        return _build_graded_trial_result(
            outcome=outcome,
            traces=traces_by_key.get(key, ()),
            task=specs_by_id.get(outcome.case_id),
            previous_trial=previous_trials_by_key.get(key),
            judge_client=resolved_client,
            judge_mode=judge_mode,
        )

    def _commit_graded_trial(trial: TrialResult) -> None:
        """由单写者主协调线程原子落盘检查点并更新内存映射。"""
        trials_by_key[(trial.case_id, trial.repeat_index)] = trial
        atomic_write_text(
            _grade_checkpoint_path(resolved_out, trial.case_id, trial.repeat_index),
            trial.model_dump_json(indent=2) + "\n",
        )

    if pending:
        if workers == 1:
            for outcome in pending:
                _commit_graded_trial(_grade_one(outcome))
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures: dict[Future[TrialResult], OutcomeSnapshot] = {
                    executor.submit(_grade_one, outcome): outcome for outcome in pending
                }
                for future in as_completed(futures):
                    _commit_graded_trial(future.result())

    ordered_case_ids: list[str] = []
    seen_case_ids: set[str] = set()
    outcome_by_case: dict[str, OutcomeSnapshot] = {}
    for outcome in outcomes:
        outcome_by_case.setdefault(outcome.case_id, outcome)
        if outcome.case_id not in seen_case_ids:
            seen_case_ids.add(outcome.case_id)
            ordered_case_ids.append(outcome.case_id)

    all_trials = list(trials_by_key.values())
    summaries: list[CaseSummary] = []
    for cid in ordered_case_ids:
        case_trials = [
            trials_by_key[(cid, o.repeat_index)]
            for o in outcomes
            if o.case_id == cid and (cid, o.repeat_index) in trials_by_key
        ]
        if not case_trials:
            continue
        spec = specs_by_id.get(cid)
        sample_outcome = outcome_by_case[cid]
        summaries.append(
            summarize_case_trials(
                case_id=cid,
                suite=spec.suite if spec else sample_outcome.suite,
                description=spec.description if spec else cid,
                trials=case_trials,
                repeats=meta.repeats,
                human_review_prompts=spec.human_review_prompts if spec else (),
                track=spec.track if spec else sample_outcome.track,
                domain=spec.domain if spec else sample_outcome.domain,
                polarity=spec.polarity if spec else sample_outcome.polarity,
                reliability_metric=(
                    spec.reliability_metric
                    if spec
                    else (
                        "pass_pow_k"
                        if sample_outcome.track == "regression"
                        else "pass_at_k"
                    )
                ),
            )
        )

    grading_meta = build_grading_meta_from_trials(
        all_trials,
        judge_config=resolved_cfg,
        deterministic_only=det_only,
    )
    updated_meta = meta.model_copy(update={"grading_meta": grading_meta})
    atomic_write_text(
        resolved_out / "run_meta.json",
        updated_meta.model_dump_json(indent=2) + "\n",
    )
    report = build_eval_report(
        updated_meta,
        summaries,
        track=meta.track,
        grading_meta=grading_meta,
    )
    atomic_write_text(
        resolved_out / "report.json",
        report.model_dump_json(indent=2) + "\n",
    )
    return report
