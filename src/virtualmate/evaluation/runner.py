"""驱动评估套件并发执行、Prepared 快照克隆、单写者原子检查点与 --resume 断点续跑。"""

from __future__ import annotations

import json
import os
import sqlite3
import statistics
import threading
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from virtualmate.agent import RunTrace
from virtualmate.storage import DB_FILENAME

from .benchmarks import (
    BenchmarkAdapter,
    get_benchmark_adapter,
    has_benchmark_adapter,
)
from .grader import (
    JudgeMode,
    build_eval_report,
    build_grading_meta_from_trials,
    check_to_grader_result,
    grade_trial,
    resolve_judge_for_grading,
    summarize_case_trials,
)
from .grader import (
    compute_distribution as compute_distribution,
)
from .grader import (
    compute_pass_at_k as compute_pass_at_k,
)
from .grader import (
    compute_pass_pow_k as compute_pass_pow_k,
)
from .graders import JudgeClient, JudgeConfig
from .io_utils import atomic_write_text, backup_sqlite_snapshot, remove_tree
from .io_utils import collect_git_info as collect_git_info
from .models import (
    CaseSummary,
    CheckResult,
    EvalMode,
    EvalReport,
    EvalTraceRecord,
    EvalTrack,
    GraderResult,
    GradeStatus,
    GradingMeta,
    OutcomeSnapshot,
    PrepareManifest,
    RunMeta,
    TranscriptTurn,
    TrialResult,
)
from .prepare import (
    clone_prepared_snapshot,
    load_prepare_manifest,
    load_tasks_from_path,
    task_needs_workspace,
)
from .redaction import redact_eval_text
from .session import (
    EvalCase,
    EvalSession,
    extract_peak_context_tokens,
    extract_trace_ttft_values,
)
from .simulator import UserSimulator
from .spec_models import TaskSpec
from .suites import (
    CAPABILITY_SUITE_NAMES,
    SUITE_VERSIONS,
    get_capability_tasks,
    get_cases,
)
from .task_executor import execute_task_spec, sanitize_rounds

_atomic_write_text = atomic_write_text
_remove_tree = remove_tree


def _trial_checkpoint_path(output: Path, case_id: str, repeat_index: int) -> Path:
    """构造单次试验原子检查点 JSON 文件路径。"""
    return output / "state" / "trials" / f"{case_id}__trial-{repeat_index}.json"


def _trial_work_dir(output: Path, case_id: str, repeat_index: int) -> Path:
    """构造单次试验隔离的桌面数据目录路径。"""
    return output / "work" / case_id / f"trial-{repeat_index}"


def _resolve_model_config(mode: EvalMode) -> tuple[str, str | None]:
    """根据运行模式确定期望模型名和基址（fixture 模式下 base_url 为空）。"""
    if mode == "fixture":
        return "fixture", None
    return (
        os.environ.get("OPENAI_MODEL", "deepseek-flash"),
        os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com"),
    )


def _suite_versions_for(
    cases: Sequence[EvalCase],
    tasks: Sequence[TaskSpec],
    suite: str,
) -> dict[str, str]:
    """为所选回归案例或 TaskSpec 集合生成套件版本映射字典。"""
    versions: dict[str, str] = {}
    suites = sorted({case.suite for case in cases})
    if not suites and not tasks and suite in SUITE_VERSIONS:
        suites = [suite]
    for name in suites:
        if name in SUITE_VERSIONS:
            versions[name] = SUITE_VERSIONS[name]
    for task in tasks:
        versions.setdefault(
            task.suite,
            SUITE_VERSIONS.get(task.suite, f"{task.suite}/{task.version}"),
        )
    return versions


def _load_existing_trace_records(
    jsonl_path: Path,
) -> tuple[list[EvalTraceRecord], set[str]]:
    """读取并按 run_id 去重既有 eval_traces.jsonl，自动忽略残缺末尾行。"""
    if not jsonl_path.is_file():
        return [], set()
    records: list[EvalTraceRecord] = []
    seen_run_ids: set[str] = set()
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = EvalTraceRecord.model_validate_json(line)
        except ValueError:
            continue
        if record.trace.run_id in seen_run_ids:
            continue
        seen_run_ids.add(record.trace.run_id)
        records.append(record)
    return records, seen_run_ids


def _write_trace_records(jsonl_path: Path, records: Sequence[EvalTraceRecord]) -> None:
    """原子重写去重后的 eval_traces.jsonl。"""
    payload = "".join(record.model_dump_json() + "\n" for record in records)
    atomic_write_text(jsonl_path, payload)


def _append_deduped_traces(
    jsonl_path: Path,
    seen_run_ids: set[str],
    new_records: Sequence[EvalTraceRecord],
) -> None:
    """按 run_id 去重后将新轨迹记录追加到 eval_traces.jsonl 并立即刷新。"""
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    to_append = [
        record for record in new_records if record.trace.run_id not in seen_run_ids
    ]
    if not to_append:
        return
    with jsonl_path.open("a", encoding="utf-8") as handle:
        for record in to_append:
            handle.write(record.model_dump_json() + "\n")
            seen_run_ids.add(record.trace.run_id)
        handle.flush()


def _load_existing_outcomes(
    jsonl_path: Path,
) -> tuple[list[OutcomeSnapshot], set[tuple[str, int]]]:
    """读取并按 (case_id, repeat_index) 去重既有 eval_outcomes.jsonl，自动忽略残缺末尾行。"""
    if not jsonl_path.is_file():
        return [], set()
    records: list[OutcomeSnapshot] = []
    seen_keys: set[tuple[str, int]] = set()
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            snap = OutcomeSnapshot.model_validate_json(line)
        except ValueError:
            continue
        key = (snap.case_id, snap.repeat_index)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        records.append(snap)
    return records, seen_keys


def _write_outcome_records(
    jsonl_path: Path, records: Sequence[OutcomeSnapshot]
) -> None:
    """原子重写去重后的 eval_outcomes.jsonl。"""
    payload = "".join(record.model_dump_json() + "\n" for record in records)
    atomic_write_text(jsonl_path, payload)


def _append_deduped_outcomes(
    jsonl_path: Path,
    seen_keys: set[tuple[str, int]],
    outcome: OutcomeSnapshot | None,
) -> None:
    """按 (case_id, repeat_index) 去重后将单条 OutcomeSnapshot 追加到 eval_outcomes.jsonl。"""
    if outcome is None:
        return
    key = (outcome.case_id, outcome.repeat_index)
    if key in seen_keys:
        return
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("a", encoding="utf-8") as handle:
        handle.write(outcome.model_dump_json() + "\n")
        handle.flush()
    seen_keys.add(key)


def _summarize_case(
    case: EvalCase,
    trials: Sequence[TrialResult],
    repeats: int,
) -> CaseSummary:
    """将某个案的 N 次 TrialResult 聚合成含 pass@k、pass^k 与分位数的 CaseSummary。"""
    return summarize_case_trials(
        case_id=case.id,
        suite=case.suite,
        description=case.description,
        trials=trials,
        repeats=repeats,
        human_review_prompts=case.human_review_prompts,
        track="regression",
        domain=case.suite,
        polarity="positive",
        reliability_metric="pass_pow_k",
    )


def _build_report(
    meta: RunMeta,
    items: Sequence[EvalCase | TaskSpec],
    trials_by_case: dict[str, dict[int, TrialResult]],
    *,
    judge_config: JudgeConfig | None = None,
    deterministic_only: bool = True,
    no_grade: bool = False,
) -> EvalReport:
    """基于当前已完成检查点实时构建兼顾 v1/v2 字段的 EvalReport 汇总模型。"""
    summaries: list[CaseSummary] = []
    all_trials: list[TrialResult] = []
    for item in items:
        case_trials = list(trials_by_case.get(item.id, {}).values())
        if not case_trials:
            continue
        all_trials.extend(case_trials)
        if isinstance(item, EvalCase):
            summaries.append(_summarize_case(item, case_trials, meta.repeats))
        else:
            summaries.append(
                summarize_case_trials(
                    case_id=item.id,
                    suite=item.suite,
                    description=item.description,
                    trials=case_trials,
                    repeats=meta.repeats,
                    human_review_prompts=item.human_review_prompts,
                    track=item.track,
                    domain=item.domain,
                    polarity=item.polarity,
                    reliability_metric=item.reliability_metric,
                )
            )

    grading_meta: GradingMeta | None = None
    if (
        no_grade
        or judge_config is not None
        or any(isinstance(item, TaskSpec) for item in items)
    ):
        grading_meta = build_grading_meta_from_trials(
            all_trials,
            judge_config=judge_config,
            deterministic_only=deterministic_only or no_grade,
            extra_notes="no_grade=True" if no_grade else None,
        )
    return build_eval_report(
        meta,
        summaries,
        track=meta.track,
        grading_meta=grading_meta,
    )


def _prepare_trial_workdir(
    *,
    work_dir: Path,
    case_id: str,
    repeat_index: int,
    prepared_manifest: PrepareManifest | None,
) -> None:
    """清理目标试验工作目录，若提供 prepared 清单则校验 SHA-256 并克隆零 WAL 快照。"""
    if prepared_manifest is not None:
        try:
            clone_prepared_snapshot(
                prepared_manifest, (case_id, repeat_index), work_dir
            )
        except KeyError:
            clone_prepared_snapshot(prepared_manifest, case_id, work_dir)
    else:
        remove_tree(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)


def _legacy_outcome_snapshot(
    *,
    case: EvalCase,
    repeat_index: int,
    session: EvalSession,
    traces: Sequence[RunTrace],
    execution_error: str | None,
    capture_content: bool,
) -> OutcomeSnapshot:
    """为传统 EvalCase 生成脱敏便携 OutcomeSnapshot，确保评估目录兼容离线 grade。"""
    sanitized_rounds = sanitize_rounds(session.rounds, capture_content=capture_content)
    turns: list[TranscriptTurn] = []
    turn_idx = 0
    for rec in sanitized_rounds:
        turn_idx += 1
        turns.append(
            TranscriptTurn(
                turn_index=turn_idx,
                role="user",
                content=rec.input,
                run_id=rec.run_id,
            )
        )
        turn_idx += 1
        turns.append(
            TranscriptTurn(
                turn_index=turn_idx,
                role="assistant",
                content=rec.reply,
                tool_calls=rec.tool_calls,
                run_id=rec.run_id,
            )
        )
    final_reply = sanitized_rounds[-1].reply if sanitized_rounds else ""
    return OutcomeSnapshot(
        case_id=case.id,
        suite=case.suite,
        repeat_index=repeat_index,
        track="regression",
        domain=case.suite,
        polarity="positive",
        transcript=tuple(turns),
        final_reply=final_reply if capture_content else "",
        run_ids=tuple(trace.run_id for trace in traces),
        rounds=sanitized_rounds,
        execution_error=(
            redact_eval_text(execution_error) if execution_error else None
        ),
        redacted=True,
    )


def _run_single_legacy_trial(
    case: EvalCase,
    repeat_index: int,
    *,
    output: Path,
    meta: RunMeta,
    prepared_manifest: PrepareManifest | None,
    no_grade: bool,
    active_sessions: set[EvalSession],
    active_lock: threading.Lock,
) -> tuple[TrialResult, list[EvalTraceRecord], OutcomeSnapshot | None]:
    """在隔离目录内执行单次传统 EvalCase 试验并桥接 GraderResult 与 OutcomeSnapshot。"""
    if meta.mode not in case.modes:
        return (
            TrialResult(
                case_id=case.id,
                suite=case.suite,
                repeat_index=repeat_index,
                status="skipped",
                passed=False,
                checks=(
                    CheckResult(
                        name="mode_supported",
                        passed=True,
                        detail=f"Skipped in mode={meta.mode}.",
                    ),
                ),
            ),
            [],
            None,
        )

    work_dir = _trial_work_dir(output, case.id, repeat_index)
    _prepare_trial_workdir(
        work_dir=work_dir,
        case_id=case.id,
        repeat_index=repeat_index,
        prepared_manifest=prepared_manifest,
    )

    session = EvalSession(
        work_dir,
        meta.mode,
        output,
        capture_content=meta.capture_content,
        needs_workspace=case.needs_workspace,
    )
    with active_lock:
        active_sessions.add(session)
    error: str | None = None
    try:
        case.run(session)
    except (
        AssertionError,
        ValueError,
        RuntimeError,
        OSError,
        sqlite3.Error,
    ) as failure:
        error = (
            str(failure)
            if isinstance(failure, (AssertionError, ValueError, RuntimeError))
            else type(failure).__name__
        )
    finally:
        try:
            session.close()
        finally:
            with active_lock:
                active_sessions.discard(session)

    checks = tuple(session.checks)
    traces: tuple[RunTrace, ...] = tuple(session.traces)
    outcome = _legacy_outcome_snapshot(
        case=case,
        repeat_index=repeat_index,
        session=session,
        traces=traces,
        execution_error=error,
        capture_content=meta.capture_content,
    )

    grader_results: tuple[GraderResult, ...]
    grade_status: GradeStatus
    if no_grade:
        passed = error is None
        grader_results = ()
        grade_status = "ungraded"
        hard_gates_passed: bool | None = None
    else:
        passed = (
            error is None and bool(checks) and all(check.passed for check in checks)
        )
        grader_results = tuple(check_to_grader_result(check) for check in checks)
        grade_status = "graded"
        hard_gates_passed = passed

    in_tokens = [
        trace.input_tokens for trace in traces if trace.input_tokens is not None
    ]
    out_tokens = [
        trace.output_tokens for trace in traces if trace.output_tokens is not None
    ]
    cached_tokens = [
        trace.cached_tokens for trace in traces if trace.cached_tokens is not None
    ]
    ttft_values = [
        value for trace in traces for value in extract_trace_ttft_values(trace)
    ]
    peak_context_values = [
        peak
        for trace in traces
        if (peak := extract_peak_context_tokens(trace)) is not None
    ]

    trial = TrialResult(
        case_id=case.id,
        suite=case.suite,
        repeat_index=repeat_index,
        status="passed" if passed else "failed",
        passed=passed,
        checks=checks,
        error=error,
        elapsed_ms=sum(trace.elapsed_ms for trace in traces),
        ttft_ms=(None if not ttft_values else float(statistics.median(ttft_values))),
        peak_context_tokens=(
            None if not peak_context_values else max(peak_context_values)
        ),
        input_tokens=sum(in_tokens) if in_tokens else None,
        output_tokens=sum(out_tokens) if out_tokens else None,
        cached_tokens=sum(cached_tokens) if cached_tokens else None,
        round_count=sum(trace.round_count for trace in traces),
        tool_call_count=sum(trace.tool_call_count for trace in traces),
        tool_error_count=sum(trace.tool_error_count for trace in traces),
        error_count=sum(1 for trace in traces if trace.status == "error"),
        cancelled_count=sum(1 for trace in traces if trace.status == "cancelled"),
        max_requests_count=sum(
            1 for trace in traces if trace.stop_reason == "max_requests"
        ),
        run_ids=tuple(trace.run_id for trace in traces),
        rounds=outcome.rounds,
        grader_results=grader_results,
        hard_gates_passed=hard_gates_passed,
        score=1.0 if (not no_grade and passed) else (0.0 if not no_grade else None),
        grade_status=grade_status,
    )

    records = [
        EvalTraceRecord(
            suite=case.suite,
            case_id=case.id,
            repeat_index=repeat_index,
            round_index=idx,
            variant=meta.variant,
            git_sha=meta.git_sha,
            trace=trace,
        )
        for idx, trace in enumerate(traces, start=1)
    ]
    return trial, records, outcome


def _run_single_task_trial(
    task: TaskSpec,
    repeat_index: int,
    *,
    output: Path,
    meta: RunMeta,
    prepared_manifest: PrepareManifest | None,
    no_grade: bool,
    judge_client: JudgeClient | None,
    judge_mode: JudgeMode,
    simulator: UserSimulator | None,
    active_sessions: set[EvalSession],
    active_lock: threading.Lock,
    benchmark_adapter: BenchmarkAdapter | None = None,
    ingest_strategy: str | None = None,
    dataset_dir: Path | None = None,
) -> tuple[TrialResult, list[EvalTraceRecord], OutcomeSnapshot | None]:
    """在隔离目录内执行单次 TaskSpec 试验、捕获脱敏快照并按需执行混合评分。"""
    if meta.mode not in task.modes:
        return (
            TrialResult(
                case_id=task.id,
                suite=task.suite,
                repeat_index=repeat_index,
                status="skipped",
                passed=False,
                checks=(
                    CheckResult(
                        name="mode_supported",
                        passed=True,
                        detail=f"Skipped in mode={meta.mode}.",
                    ),
                ),
            ),
            [],
            None,
        )

    work_dir = _trial_work_dir(output, task.id, repeat_index)
    if prepared_manifest is None and benchmark_adapter is not None:
        remove_tree(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        inline_prep_dir = work_dir / ".inline-prep"
        inline_snap = benchmark_adapter.prepare_snapshot(
            task,
            repeat_index,
            output=inline_prep_dir,
            ingest_strategy=ingest_strategy,
            dataset_dir=dataset_dir,
            mode=meta.mode,
        )
        if inline_snap.business_db_path is not None:
            backup_sqlite_snapshot(
                Path(inline_snap.business_db_path),
                work_dir / DB_FILENAME,
            )
        remove_tree(inline_prep_dir)
    else:
        _prepare_trial_workdir(
            work_dir=work_dir,
            case_id=task.id,
            repeat_index=repeat_index,
            prepared_manifest=prepared_manifest,
        )

    session = EvalSession(
        work_dir,
        meta.mode,
        output,
        capture_content=bool(meta.capture_content and task.setup.capture_content),
        needs_workspace=task_needs_workspace(task.setup),
    )
    with active_lock:
        active_sessions.add(session)
    try:
        exec_output = execute_task_spec(
            task,
            session,
            simulator=simulator,
            repeat_index=repeat_index,
        )
    finally:
        try:
            session.close()
        finally:
            with active_lock:
                active_sessions.discard(session)

    traces = exec_output.traces
    outcome = exec_output.outcome
    error = exec_output.execution_error

    grader_results: tuple[GraderResult, ...]
    grade_status: GradeStatus
    if no_grade:
        grader_results = ()
        passed = error is None
        hard_gates_passed: bool | None = None
        score: float | None = None
        unknown_count = 0
        needs_human_review = error is not None
        grade_status = "ungraded"
    else:
        grader_results, summary = grade_trial(
            task,
            outcome,
            traces,
            judge_client=judge_client,
            judge_mode=judge_mode,
        )
        passed = summary.passed
        hard_gates_passed = summary.hard_gates_passed
        score = summary.score
        unknown_count = summary.unknown_count
        needs_human_review = summary.needs_human_review
        grade_status = summary.grade_status

    in_tokens = [t.input_tokens for t in traces if t.input_tokens is not None]
    out_tokens = [t.output_tokens for t in traces if t.output_tokens is not None]
    cached_tokens = [t.cached_tokens for t in traces if t.cached_tokens is not None]
    ttft_values = [
        value for trace in traces for value in extract_trace_ttft_values(trace)
    ]
    peak_context_values = [
        peak
        for trace in traces
        if (peak := extract_peak_context_tokens(trace)) is not None
    ]

    trial = TrialResult(
        case_id=task.id,
        suite=task.suite,
        repeat_index=repeat_index,
        status="passed" if passed else "failed",
        passed=passed,
        checks=(),
        error=error,
        elapsed_ms=sum(trace.elapsed_ms for trace in traces),
        ttft_ms=(None if not ttft_values else float(statistics.median(ttft_values))),
        peak_context_tokens=(
            None if not peak_context_values else max(peak_context_values)
        ),
        input_tokens=sum(in_tokens) if in_tokens else None,
        output_tokens=sum(out_tokens) if out_tokens else None,
        cached_tokens=sum(cached_tokens) if cached_tokens else None,
        round_count=sum(trace.round_count for trace in traces) or len(outcome.rounds),
        tool_call_count=sum(trace.tool_call_count for trace in traces),
        tool_error_count=sum(trace.tool_error_count for trace in traces),
        error_count=sum(1 for trace in traces if trace.status == "error"),
        cancelled_count=sum(1 for trace in traces if trace.status == "cancelled"),
        max_requests_count=sum(
            1 for trace in traces if trace.stop_reason == "max_requests"
        ),
        run_ids=outcome.run_ids,
        rounds=outcome.rounds,
        grader_results=grader_results,
        hard_gates_passed=hard_gates_passed,
        score=score,
        unknown_grader_count=unknown_count,
        needs_human_review=needs_human_review,
        grade_status=grade_status,
    )

    records = [
        EvalTraceRecord(
            suite=task.suite,
            case_id=task.id,
            repeat_index=repeat_index,
            round_index=idx,
            variant=meta.variant,
            git_sha=meta.git_sha,
            trace=trace,
        )
        for idx, trace in enumerate(traces, start=1)
    ]
    return trial, records, outcome


def _validate_resume_meta(existing: RunMeta, current: RunMeta) -> None:
    """严格校验 --resume 续跑目标的套件、模式、模型、正文开关、变体与重复次数。"""
    mismatches: list[str] = []
    for field_name in (
        "suite",
        "mode",
        "requested_model",
        "capture_content",
        "variant",
    ):
        old_val = getattr(existing, field_name)
        new_val = getattr(current, field_name)
        if old_val != new_val:
            mismatches.append(f"{field_name}: {old_val!r} != {new_val!r}")
    if current.repeats < existing.repeats:
        mismatches.append(
            f"repeats: cannot shrink from {existing.repeats} to {current.repeats}"
        )
    if mismatches:
        raise ValueError(
            "Cannot --resume with mismatched run configuration: "
            + "; ".join(mismatches)
        )


def run_evaluation(
    *,
    suite: str,
    mode: EvalMode,
    output: Path,
    repeats: int = 1,
    resume: bool = False,
    variant: str | None = None,
    case_ids: Sequence[str] | None = None,
    capture_content: bool = True,
    from_prepared: Path | None = None,
    workers: int = 1,
    judge_mode: JudgeMode = "auto",
    judge_config: JudgeConfig | None = None,
    judge_client: JudgeClient | None = None,
    no_grade: bool = False,
    tasks_file: Path | None = None,
    subset: str | None = None,
    ingest_strategy: str | None = None,
    dataset_dir: Path | None = None,
    simulator: UserSimulator | None = None,
) -> EvalReport:
    """运行回归案例或 TaskSpec 套件并返回完整 EvalReport，支持并发执行、Prepared 快照与断点续跑。"""
    if repeats < 1:
        raise ValueError("--repeat must be >= 1.")
    if workers < 1:
        raise ValueError("--workers must be >= 1.")
    if mode == "real" and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("Real model evaluation requires OPENAI_API_KEY.")

    resolved_output = output.resolve()
    tasks: tuple[TaskSpec, ...] = ()
    legacy_cases: tuple[EvalCase, ...] = ()
    benchmark_adapter: BenchmarkAdapter | None = None
    if tasks_file is not None:
        tasks = load_tasks_from_path(tasks_file, case_ids=case_ids)
        if not tasks:
            raise ValueError("No evaluation tasks selected.")
        items: tuple[EvalCase | TaskSpec, ...] = tasks
        track: EvalTrack = tasks[0].track
        effective_suite = suite if suite != "all" else tasks[0].suite
    elif suite in CAPABILITY_SUITE_NAMES:
        tasks = get_capability_tasks(suite, case_ids=case_ids)
        if not tasks:
            raise ValueError("No evaluation tasks selected.")
        items = tasks
        track = "capability"
        effective_suite = suite
    elif has_benchmark_adapter(suite):
        benchmark_adapter = get_benchmark_adapter(suite)
        prep_specs_file: Path | None = None
        if from_prepared is not None:
            resolved_prep = from_prepared.resolve()
            candidate_specs = (
                resolved_prep.parent if resolved_prep.is_file() else resolved_prep
            ) / "task_specs.json"
            if candidate_specs.is_file():
                prep_specs_file = candidate_specs
        if prep_specs_file is not None and dataset_dir is None:
            tasks = load_tasks_from_path(prep_specs_file, case_ids=case_ids)
        else:
            benchmark_adapter.ensure_dataset(dataset_dir=dataset_dir)
            tasks = benchmark_adapter.load_tasks(
                subset=subset,
                case_ids=case_ids,
                dataset_dir=dataset_dir,
            )
        if not tasks:
            raise ValueError("No evaluation tasks selected.")
        items = tasks
        track = "benchmark"
        effective_suite = benchmark_adapter.name
    else:
        legacy_cases = get_cases(suite, case_ids)
        if not legacy_cases:
            raise ValueError("No evaluation cases selected.")
        items = legacy_cases
        track = "regression"
        effective_suite = suite

    prepared_manifest: PrepareManifest | None = None
    prepared_from_str: str | None = None
    if from_prepared is not None:
        prepared_manifest = load_prepare_manifest(from_prepared)
        prepared_from_str = str(from_prepared.resolve())

    git_sha, git_dirty = collect_git_info()
    resolved_variant = variant or (f"{git_sha}-dirty" if git_dirty else git_sha)
    requested_model, base_url = _resolve_model_config(mode)
    recorded_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    has_rubrics = any(
        isinstance(item, TaskSpec) and bool(item.rubric_dimensions) for item in items
    )
    resolved_judge_cfg: JudgeConfig | None = None
    resolved_judge_client: JudgeClient | None = None
    deterministic_only = True
    if not no_grade:
        resolved_judge_cfg, resolved_judge_client, deterministic_only = (
            resolve_judge_for_grading(
                judge_mode=judge_mode,
                judge_config=judge_config,
                judge_client=judge_client,
                has_rubrics=has_rubrics,
                run_mode=mode,
                subject_model=requested_model,
            )
        )

    current_meta = RunMeta(
        git_sha=git_sha,
        git_dirty=git_dirty,
        variant=resolved_variant,
        suite=effective_suite,
        suite_versions=_suite_versions_for(legacy_cases, tasks, effective_suite),
        mode=mode,
        requested_model=requested_model,
        base_url=base_url,
        capture_content=capture_content,
        repeats=repeats,
        recorded_at=recorded_at,
        track=track,
        workers=workers,
        prepared_from=prepared_from_str,
    )

    meta_path = resolved_output / "run_meta.json"
    jsonl_path = resolved_output / "eval_traces.jsonl"
    outcomes_path = resolved_output / "eval_outcomes.jsonl"
    task_specs_path = resolved_output / "task_specs.json"
    report_path = resolved_output / "report.json"

    trials_by_case: dict[str, dict[int, TrialResult]] = {}
    seen_run_ids: set[str] = set()
    seen_outcome_keys: set[tuple[str, int]] = set()

    if resume:
        if not meta_path.is_file():
            raise ValueError(f"Cannot --resume: missing {meta_path}.")
        existing_meta = RunMeta.model_validate_json(
            meta_path.read_text(encoding="utf-8")
        )
        _validate_resume_meta(existing_meta, current_meta)
        current_meta = current_meta.model_copy(
            update={
                "git_sha": existing_meta.git_sha,
                "git_dirty": existing_meta.git_dirty,
                "base_url": existing_meta.base_url,
            }
        )
        atomic_write_text(meta_path, current_meta.model_dump_json(indent=2) + "\n")

        existing_records, seen_run_ids = _load_existing_trace_records(jsonl_path)
        if jsonl_path.is_file():
            _write_trace_records(jsonl_path, existing_records)

        existing_outcomes, seen_outcome_keys = _load_existing_outcomes(outcomes_path)
        if outcomes_path.is_file():
            _write_outcome_records(outcomes_path, existing_outcomes)

        for item in items:
            trials_by_case[item.id] = {}
            for repeat_idx in range(1, repeats + 1):
                ckpt = _trial_checkpoint_path(resolved_output, item.id, repeat_idx)
                loaded_trial: TrialResult | None = None
                if ckpt.is_file():
                    try:
                        candidate = TrialResult.model_validate_json(
                            ckpt.read_text(encoding="utf-8")
                        )
                        if (
                            candidate.case_id == item.id
                            and candidate.repeat_index == repeat_idx
                        ):
                            loaded_trial = candidate
                    except ValueError:
                        loaded_trial = None
                if loaded_trial is not None:
                    trials_by_case[item.id][repeat_idx] = loaded_trial
                else:
                    remove_tree(_trial_work_dir(resolved_output, item.id, repeat_idx))
    else:
        if resolved_output.exists() and any(resolved_output.iterdir()):
            raise ValueError(
                f"Output directory must not exist or must be empty: {resolved_output}"
            )
        resolved_output.mkdir(parents=True, exist_ok=True)
        atomic_write_text(meta_path, current_meta.model_dump_json(indent=2) + "\n")
        _write_trace_records(jsonl_path, ())
        _write_outcome_records(outcomes_path, ())
        for item in items:
            trials_by_case[item.id] = {}

    atomic_write_text(
        task_specs_path,
        json.dumps(
            [task.model_dump(mode="json") for task in tasks],
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
    )

    pending: list[tuple[EvalCase | TaskSpec, int]] = [
        (item, repeat_idx)
        for item in items
        for repeat_idx in range(1, repeats + 1)
        if repeat_idx not in trials_by_case[item.id]
    ]

    active_sessions: set[EvalSession] = set()
    active_lock = threading.Lock()

    def _execute_item(
        item: EvalCase | TaskSpec,
        repeat_idx: int,
    ) -> tuple[TrialResult, list[EvalTraceRecord], OutcomeSnapshot | None]:
        """在工作线程或单线程中执行单次试验，仅返回不可变结果而不写共享文件。"""
        if isinstance(item, EvalCase):
            return _run_single_legacy_trial(
                item,
                repeat_idx,
                output=resolved_output,
                meta=current_meta,
                prepared_manifest=prepared_manifest,
                no_grade=no_grade,
                active_sessions=active_sessions,
                active_lock=active_lock,
            )
        return _run_single_task_trial(
            item,
            repeat_idx,
            output=resolved_output,
            meta=current_meta,
            prepared_manifest=prepared_manifest,
            no_grade=no_grade,
            judge_client=resolved_judge_client,
            judge_mode=judge_mode,
            simulator=simulator,
            active_sessions=active_sessions,
            active_lock=active_lock,
            benchmark_adapter=benchmark_adapter,
            ingest_strategy=ingest_strategy,
            dataset_dir=dataset_dir,
        )

    def _commit_result(
        item: EvalCase | TaskSpec,
        repeat_idx: int,
        trial: TrialResult,
        trace_records: Sequence[EvalTraceRecord],
        outcome_snap: OutcomeSnapshot | None,
    ) -> None:
        """由主协调线程单写者落盘试验检查点、轨迹、快照与实时报告。"""
        trials_by_case[item.id][repeat_idx] = trial
        atomic_write_text(
            _trial_checkpoint_path(resolved_output, item.id, repeat_idx),
            trial.model_dump_json(indent=2) + "\n",
        )
        _append_deduped_traces(jsonl_path, seen_run_ids, trace_records)
        _append_deduped_outcomes(outcomes_path, seen_outcome_keys, outcome_snap)
        report = _build_report(
            current_meta,
            items,
            trials_by_case,
            judge_config=resolved_judge_cfg,
            deterministic_only=deterministic_only,
            no_grade=no_grade,
        )
        atomic_write_text(report_path, report.model_dump_json(indent=2) + "\n")
        print(
            f"[{item.suite}] {item.id} trial {repeat_idx}/{repeats}: {trial.status}",
            flush=True,
        )

    if pending:
        if workers == 1:
            try:
                for item, repeat_idx in pending:
                    trial, trace_records, outcome_snap = _execute_item(item, repeat_idx)
                    _commit_result(item, repeat_idx, trial, trace_records, outcome_snap)
            except KeyboardInterrupt:
                with active_lock:
                    to_close = list(active_sessions)
                for sess in to_close:
                    with suppress(Exception):
                        sess.close()
                raise
        else:
            executor = ThreadPoolExecutor(max_workers=workers)
            futures: dict[
                Future[
                    tuple[TrialResult, list[EvalTraceRecord], OutcomeSnapshot | None]
                ],
                tuple[EvalCase | TaskSpec, int],
            ] = {}
            try:
                futures = {
                    executor.submit(_execute_item, item, repeat_idx): (item, repeat_idx)
                    for item, repeat_idx in pending
                }
                for future in as_completed(futures):
                    item, repeat_idx = futures[future]
                    trial, trace_records, outcome_snap = future.result()
                    _commit_result(item, repeat_idx, trial, trace_records, outcome_snap)
            except KeyboardInterrupt:
                for future in futures:
                    future.cancel()
                with active_lock:
                    to_close = list(active_sessions)
                for sess in to_close:
                    with suppress(Exception):
                        sess.close()
                executor.shutdown(wait=True, cancel_futures=True)
                raise
            finally:
                executor.shutdown(wait=True)

    final_report = _build_report(
        current_meta,
        items,
        trials_by_case,
        judge_config=resolved_judge_cfg,
        deterministic_only=deterministic_only,
        no_grade=no_grade,
    )
    if final_report.grading_meta is not None:
        current_meta = current_meta.model_copy(
            update={"grading_meta": final_report.grading_meta}
        )
        atomic_write_text(meta_path, current_meta.model_dump_json(indent=2) + "\n")
    atomic_write_text(report_path, final_report.model_dump_json(indent=2) + "\n")
    return final_report
