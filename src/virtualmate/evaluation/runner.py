"""驱动评估套件执行、重复试验统计、原子检查点与 --resume 断点续跑。"""

from __future__ import annotations

import math
import os
import shutil
import sqlite3
import statistics
import subprocess
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from virtualmate.agent import RunTrace

from .models import (
    CaseStatus,
    CaseSummary,
    CheckResult,
    DistributionStats,
    EvalMode,
    EvalReport,
    EvalTraceRecord,
    HumanReviewStatus,
    RunMeta,
    TrialResult,
)
from .session import (
    EvalCase,
    EvalSession,
    extract_peak_context_tokens,
    extract_trace_ttft_values,
)
from .suites import SUITE_VERSIONS, get_cases


def _atomic_write_text(path: Path, content: str) -> None:
    """先写入同目录临时文件再原子替换目标文件，保证检查点与报告不损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _remove_tree(path: Path) -> None:
    """尽力清理残留工作目录，在 Windows 短暂句柄释放延迟时进行有限重试。"""
    if not path.exists():
        return
    last_error: OSError | None = None
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except OSError as exc:
            last_error = exc
            if attempt < 4:
                time.sleep(0.1 * (attempt + 1))
    if last_error is not None:
        raise last_error


def collect_git_info(cwd: Path | None = None) -> tuple[str, bool]:
    """采集当前仓库的 12 位短 git_sha 与工作区脏状态。"""
    work_dir = cwd or Path.cwd()
    try:
        sha_proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=work_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        git_sha = sha_proc.stdout.strip() or "unknown"
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=work_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        git_dirty = bool(status_proc.stdout.strip())
        return git_sha, git_dirty
    except (OSError, subprocess.CalledProcessError):
        return "unknown", False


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


def _suite_versions_for(cases: Sequence[EvalCase], suite: str) -> dict[str, str]:
    """为所选套件与案例集合生成版本映射字典。"""
    suites = sorted({case.suite for case in cases})
    if not suites and suite in SUITE_VERSIONS:
        suites = [suite]
    return {name: SUITE_VERSIONS[name] for name in suites if name in SUITE_VERSIONS}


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
    _atomic_write_text(jsonl_path, payload)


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


def _summarize_case(
    case: EvalCase,
    trials: Sequence[TrialResult],
    repeats: int,
) -> CaseSummary:
    """将某个案的 N 次 TrialResult 聚合成含 pass@k、pass^k 与分位数的 CaseSummary。"""
    ordered_trials = tuple(sorted(trials, key=lambda item: item.repeat_index))
    active_trials = [trial for trial in ordered_trials if trial.status != "skipped"]
    skipped_count = sum(1 for trial in ordered_trials if trial.status == "skipped")

    if not active_trials and ordered_trials and skipped_count == len(ordered_trials):
        return CaseSummary(
            case_id=case.id,
            suite=case.suite,
            description=case.description,
            status="skipped",
            repeats=repeats,
            passed_count=0,
            skipped_count=skipped_count,
            pass_rate=0.0,
            pass_at_k={"1": 0.0, str(repeats): 0.0},
            pass_pow_k={"1": 0.0, str(repeats): 0.0},
            all_passed=False,
            human_review_prompts=case.human_review_prompts,
            trials=ordered_trials,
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

    status: CaseStatus = "passed" if all_passed else "failed"
    return CaseSummary(
        case_id=case.id,
        suite=case.suite,
        description=case.description,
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
        human_review_prompts=case.human_review_prompts,
        trials=ordered_trials,
    )


def _build_report(
    meta: RunMeta,
    cases: Sequence[EvalCase],
    trials_by_case: dict[str, dict[int, TrialResult]],
) -> EvalReport:
    """基于当前已完成检查点实时构建 EvalReport 汇总模型。"""
    summaries: list[CaseSummary] = []
    for case in cases:
        case_trials = list(trials_by_case.get(case.id, {}).values())
        if case_trials:
            summaries.append(_summarize_case(case, case_trials, meta.repeats))

    passed_cases = sum(1 for item in summaries if item.status == "passed")
    failed_cases = sum(1 for item in summaries if item.status == "failed")
    skipped_cases = sum(1 for item in summaries if item.status == "skipped")
    evaluated_cases = passed_cases + failed_cases
    pass_rate = (passed_cases / evaluated_cases) if evaluated_cases > 0 else 0.0
    human_review: HumanReviewStatus = (
        "pending" if meta.mode == "real" else "not_applicable"
    )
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
    )


def _run_single_trial(
    case: EvalCase,
    repeat_index: int,
    *,
    output: Path,
    meta: RunMeta,
) -> tuple[TrialResult, list[EvalTraceRecord]]:
    """在隔离目录内执行单次试验并提取统计量与 EvalTraceRecord 列表。"""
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
        )

    work_dir = _trial_work_dir(output, case.id, repeat_index)
    _remove_tree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    session = EvalSession(
        work_dir,
        meta.mode,
        output,
        capture_content=meta.capture_content,
        needs_workspace=case.needs_workspace,
    )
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
        session.close()

    checks = tuple(session.checks)
    passed = error is None and bool(checks) and all(check.passed for check in checks)
    traces: tuple[RunTrace, ...] = tuple(session.traces)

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
        rounds=tuple(session.rounds),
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
    return trial, records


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
) -> EvalReport:
    """运行指定评估套件并返回完整 EvalReport，支持重复试验统计与原子断点续跑。"""
    if repeats < 1:
        raise ValueError("--repeat must be >= 1.")
    if mode == "real" and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("Real model evaluation requires OPENAI_API_KEY.")

    resolved_output = output.resolve()
    cases = get_cases(suite, case_ids)
    if not cases:
        raise ValueError("No evaluation cases selected.")

    git_sha, git_dirty = collect_git_info()
    resolved_variant = variant or (f"{git_sha}-dirty" if git_dirty else git_sha)
    requested_model, base_url = _resolve_model_config(mode)
    recorded_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    current_meta = RunMeta(
        git_sha=git_sha,
        git_dirty=git_dirty,
        variant=resolved_variant,
        suite=suite,
        suite_versions=_suite_versions_for(cases, suite),
        mode=mode,
        requested_model=requested_model,
        base_url=base_url,
        capture_content=capture_content,
        repeats=repeats,
        recorded_at=recorded_at,
    )

    meta_path = resolved_output / "run_meta.json"
    jsonl_path = resolved_output / "eval_traces.jsonl"
    report_path = resolved_output / "report.json"

    trials_by_case: dict[str, dict[int, TrialResult]] = {}
    seen_run_ids: set[str] = set()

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
        _atomic_write_text(meta_path, current_meta.model_dump_json(indent=2) + "\n")

        existing_records, seen_run_ids = _load_existing_trace_records(jsonl_path)
        if jsonl_path.is_file():
            _write_trace_records(jsonl_path, existing_records)

        for case in cases:
            trials_by_case[case.id] = {}
            for repeat_idx in range(1, repeats + 1):
                ckpt = _trial_checkpoint_path(resolved_output, case.id, repeat_idx)
                loaded_trial: TrialResult | None = None
                if ckpt.is_file():
                    try:
                        candidate = TrialResult.model_validate_json(
                            ckpt.read_text(encoding="utf-8")
                        )
                        if (
                            candidate.case_id == case.id
                            and candidate.repeat_index == repeat_idx
                        ):
                            loaded_trial = candidate
                    except ValueError:
                        loaded_trial = None
                if loaded_trial is not None:
                    trials_by_case[case.id][repeat_idx] = loaded_trial
                else:
                    _remove_tree(_trial_work_dir(resolved_output, case.id, repeat_idx))
    else:
        if resolved_output.exists() and any(resolved_output.iterdir()):
            raise ValueError(
                f"Output directory must not exist or must be empty: {resolved_output}"
            )
        resolved_output.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(meta_path, current_meta.model_dump_json(indent=2) + "\n")
        _write_trace_records(jsonl_path, ())
        for case in cases:
            trials_by_case[case.id] = {}

    for case in cases:
        for repeat_idx in range(1, repeats + 1):
            if repeat_idx in trials_by_case[case.id]:
                continue
            trial, trace_records = _run_single_trial(
                case,
                repeat_idx,
                output=resolved_output,
                meta=current_meta,
            )
            trials_by_case[case.id][repeat_idx] = trial
            _atomic_write_text(
                _trial_checkpoint_path(resolved_output, case.id, repeat_idx),
                trial.model_dump_json(indent=2) + "\n",
            )
            _append_deduped_traces(jsonl_path, seen_run_ids, trace_records)
            report = _build_report(current_meta, cases, trials_by_case)
            _atomic_write_text(report_path, report.model_dump_json(indent=2) + "\n")
            print(
                f"[{case.suite}] {case.id} trial {repeat_idx}/{repeats}: {trial.status}",
                flush=True,
            )

    final_report = _build_report(current_meta, cases, trials_by_case)
    _atomic_write_text(report_path, final_report.model_dump_json(indent=2) + "\n")
    return final_report
