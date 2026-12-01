"""实现评估报告 Before/After 成对对比引擎、Diff 渲染及 decision.tsv 台账追加。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from .models import (
    CaseDiff,
    CaseSummary,
    DiffClassification,
    DiffReport,
    DistributionStats,
    EvalReport,
)
from .render import (
    atomic_write_text,
    load_report_directory,
    md_cell,
    render_diff_html,
)

DECISION_TSV_HEADER = (
    "id\thypothesis\tchange\tbefore\tafter\tdelta\terrors\tregression\tverdict\tnote"
)

_LATENCY_RATIO_THRESHOLD = 0.25
_LATENCY_ABS_THRESHOLD_MS = 250.0
_TTFT_RATIO_THRESHOLD = 0.25
_TTFT_ABS_THRESHOLD_MS = 150.0
_TOKEN_RATIO_THRESHOLD = 0.20
_TOKEN_ABS_THRESHOLD = 50.0
_CONTEXT_TOKENS_RATIO_THRESHOLD = 0.20
_CONTEXT_TOKENS_ABS_THRESHOLD = 50.0


def _median_value(stats: DistributionStats | None) -> float | None:
    """提取分布统计中的 median 浮点值，空统计返回 None。"""
    return None if stats is None else stats.median


def _delta_value(before: float | None, after: float | None) -> float | None:
    """在前后值均存在时计算 after - before 差值。"""
    if before is None or after is None:
        return None
    return after - before


def _is_significant_increase(
    before: float | None,
    after: float | None,
    *,
    ratio_threshold: float,
    abs_threshold: float,
) -> bool:
    """判断数值指标是否同时超过相对比例与绝对阈值，避免小样本噪声误报退化。"""
    if before is None or after is None:
        return False
    delta = after - before
    if delta < abs_threshold:
        return False
    baseline = max(abs(before), 1.0)
    return (delta / baseline) >= ratio_threshold


def _is_significant_decrease(
    before: float | None,
    after: float | None,
    *,
    ratio_threshold: float,
    abs_threshold: float,
) -> bool:
    """判断数值指标是否出现超过相对比例与绝对阈值的显著改善。"""
    if before is None or after is None:
        return False
    delta = before - after
    if delta < abs_threshold:
        return False
    baseline = max(abs(before), 1.0)
    return (delta / baseline) >= ratio_threshold


def _record_metric_shift(
    label: str,
    before: float | None,
    after: float | None,
    *,
    ratio_threshold: float,
    abs_threshold: float,
    unit: str,
    precision: int,
    reg_reasons: list[str],
    imp_reasons: list[str],
) -> None:
    """判定单个数值指标是否发生显著退化或改善，并追加到原因列表。"""
    if _is_significant_increase(
        before,
        after,
        ratio_threshold=ratio_threshold,
        abs_threshold=abs_threshold,
    ):
        assert before is not None and after is not None
        suffix = f" {unit}" if unit else ""
        reg_reasons.append(
            f"{label} regressed ({before:.{precision}f} -> {after:.{precision}f}{suffix})"
        )
    elif _is_significant_decrease(
        before,
        after,
        ratio_threshold=ratio_threshold,
        abs_threshold=abs_threshold,
    ):
        assert before is not None and after is not None
        suffix = f" {unit}" if unit else ""
        imp_reasons.append(
            f"{label} improved ({before:.{precision}f} -> {after:.{precision}f}{suffix})"
        )


def _diff_single_case(
    before_case: CaseSummary | None,
    after_case: CaseSummary | None,
) -> CaseDiff:
    """对齐单个案例的前后汇总指标并判定 improved/regressed/unchanged/added/removed。"""
    if before_case is None:
        assert after_case is not None
        return CaseDiff(
            case_id=after_case.case_id,
            suite=after_case.suite,
            classification="added",
            after_status=after_case.status,
            after_pass_rate=after_case.pass_rate,
            after_median_elapsed_ms=_median_value(after_case.elapsed_ms),
            after_median_ttft_ms=_median_value(after_case.ttft_ms),
            after_median_peak_context_tokens=_median_value(
                after_case.peak_context_tokens
            ),
            after_median_input_tokens=_median_value(after_case.input_tokens),
            after_median_output_tokens=_median_value(after_case.output_tokens),
            after_median_cached_tokens=_median_value(after_case.cached_tokens),
            after_median_cache_hit_rate=_median_value(after_case.cache_hit_rate),
            after_tool_error_count=after_case.tool_error_count,
            tool_error_delta=after_case.tool_error_count,
            after_error_count=after_case.error_count,
            after_max_requests_count=after_case.max_requests_count,
            reasons=("Case added in after report.",),
        )

    if after_case is None:
        return CaseDiff(
            case_id=before_case.case_id,
            suite=before_case.suite,
            classification="removed",
            before_status=before_case.status,
            before_pass_rate=before_case.pass_rate,
            before_median_elapsed_ms=_median_value(before_case.elapsed_ms),
            before_median_ttft_ms=_median_value(before_case.ttft_ms),
            before_median_peak_context_tokens=_median_value(
                before_case.peak_context_tokens
            ),
            before_median_input_tokens=_median_value(before_case.input_tokens),
            before_median_output_tokens=_median_value(before_case.output_tokens),
            before_median_cached_tokens=_median_value(before_case.cached_tokens),
            before_median_cache_hit_rate=_median_value(before_case.cache_hit_rate),
            before_tool_error_count=before_case.tool_error_count,
            tool_error_delta=-before_case.tool_error_count,
            before_error_count=before_case.error_count,
            before_max_requests_count=before_case.max_requests_count,
            reasons=("Case removed in after report.",),
        )

    before_lat = _median_value(before_case.elapsed_ms)
    after_lat = _median_value(after_case.elapsed_ms)
    before_ttft = _median_value(before_case.ttft_ms)
    after_ttft = _median_value(after_case.ttft_ms)
    before_peak_ctx = _median_value(before_case.peak_context_tokens)
    after_peak_ctx = _median_value(after_case.peak_context_tokens)
    before_in_tok = _median_value(before_case.input_tokens)
    after_in_tok = _median_value(after_case.input_tokens)
    before_out_tok = _median_value(before_case.output_tokens)
    after_out_tok = _median_value(after_case.output_tokens)
    before_cached_tok = _median_value(before_case.cached_tokens)
    after_cached_tok = _median_value(after_case.cached_tokens)
    before_hit_rate = _median_value(before_case.cache_hit_rate)
    after_hit_rate = _median_value(after_case.cache_hit_rate)

    pass_rate_delta = after_case.pass_rate - before_case.pass_rate
    lat_delta = _delta_value(before_lat, after_lat)
    ttft_delta = _delta_value(before_ttft, after_ttft)
    peak_ctx_delta = _delta_value(before_peak_ctx, after_peak_ctx)
    in_tok_delta = _delta_value(before_in_tok, after_in_tok)
    out_tok_delta = _delta_value(before_out_tok, after_out_tok)
    cached_tok_delta = _delta_value(before_cached_tok, after_cached_tok)
    hit_rate_delta = _delta_value(before_hit_rate, after_hit_rate)
    tool_error_delta = after_case.tool_error_count - before_case.tool_error_count

    reg_reasons: list[str] = []
    imp_reasons: list[str] = []

    if before_case.status == "passed" and after_case.status == "failed":
        reg_reasons.append("status regressed from passed to failed")
    elif pass_rate_delta < -1e-9:
        reg_reasons.append(f"pass_rate dropped by {pass_rate_delta:+.1%}")

    if before_case.status == "failed" and after_case.status == "passed":
        imp_reasons.append("status improved from failed to passed")
    elif pass_rate_delta > 1e-9:
        imp_reasons.append(f"pass_rate improved by {pass_rate_delta:+.1%}")

    if tool_error_delta > 0:
        reg_reasons.append(f"tool_error_count increased (+{tool_error_delta})")
    elif tool_error_delta < 0:
        imp_reasons.append(f"tool_error_count decreased ({tool_error_delta})")

    if after_case.error_count > before_case.error_count:
        reg_reasons.append(
            f"error_count increased ({before_case.error_count} -> {after_case.error_count})"
        )
    elif after_case.error_count < before_case.error_count:
        imp_reasons.append(
            f"error_count decreased ({before_case.error_count} -> {after_case.error_count})"
        )

    if after_case.max_requests_count > before_case.max_requests_count:
        reg_reasons.append(
            f"max_requests_count increased ({before_case.max_requests_count} -> {after_case.max_requests_count})"
        )
    elif after_case.max_requests_count < before_case.max_requests_count:
        imp_reasons.append(
            f"max_requests_count decreased ({before_case.max_requests_count} -> {after_case.max_requests_count})"
        )

    for label, b_val, a_val, ratio_th, abs_th, unit, prec in (
        (
            "latency",
            before_lat,
            after_lat,
            _LATENCY_RATIO_THRESHOLD,
            _LATENCY_ABS_THRESHOLD_MS,
            "ms",
            1,
        ),
        (
            "ttft",
            before_ttft,
            after_ttft,
            _TTFT_RATIO_THRESHOLD,
            _TTFT_ABS_THRESHOLD_MS,
            "ms",
            1,
        ),
        (
            "input_tokens",
            before_in_tok,
            after_in_tok,
            _TOKEN_RATIO_THRESHOLD,
            _TOKEN_ABS_THRESHOLD,
            "",
            0,
        ),
        (
            "output_tokens",
            before_out_tok,
            after_out_tok,
            _TOKEN_RATIO_THRESHOLD,
            _TOKEN_ABS_THRESHOLD,
            "",
            0,
        ),
        (
            "peak_context_tokens",
            before_peak_ctx,
            after_peak_ctx,
            _CONTEXT_TOKENS_RATIO_THRESHOLD,
            _CONTEXT_TOKENS_ABS_THRESHOLD,
            "",
            0,
        ),
    ):
        _record_metric_shift(
            label,
            b_val,
            a_val,
            ratio_threshold=ratio_th,
            abs_threshold=abs_th,
            unit=unit,
            precision=prec,
            reg_reasons=reg_reasons,
            imp_reasons=imp_reasons,
        )

    classification: DiffClassification
    if (
        before_case.status == "passed" and after_case.status == "failed"
    ) or pass_rate_delta < -1e-9:
        classification = "regressed"
    elif (
        before_case.status == "failed" and after_case.status == "passed"
    ) or pass_rate_delta > 1e-9:
        classification = "improved"
    elif reg_reasons:
        classification = "regressed"
    elif imp_reasons:
        classification = "improved"
    else:
        classification = "unchanged"

    reasons = tuple(reg_reasons + imp_reasons)
    return CaseDiff(
        case_id=after_case.case_id,
        suite=after_case.suite,
        classification=classification,
        before_status=before_case.status,
        after_status=after_case.status,
        before_pass_rate=before_case.pass_rate,
        after_pass_rate=after_case.pass_rate,
        pass_rate_delta=pass_rate_delta,
        before_median_elapsed_ms=before_lat,
        after_median_elapsed_ms=after_lat,
        elapsed_ms_delta=lat_delta,
        before_median_ttft_ms=before_ttft,
        after_median_ttft_ms=after_ttft,
        ttft_ms_delta=ttft_delta,
        before_median_peak_context_tokens=before_peak_ctx,
        after_median_peak_context_tokens=after_peak_ctx,
        peak_context_tokens_delta=peak_ctx_delta,
        before_median_input_tokens=before_in_tok,
        after_median_input_tokens=after_in_tok,
        input_tokens_delta=in_tok_delta,
        before_median_output_tokens=before_out_tok,
        after_median_output_tokens=after_out_tok,
        output_tokens_delta=out_tok_delta,
        before_median_cached_tokens=before_cached_tok,
        after_median_cached_tokens=after_cached_tok,
        cached_tokens_delta=cached_tok_delta,
        before_median_cache_hit_rate=before_hit_rate,
        after_median_cache_hit_rate=after_hit_rate,
        cache_hit_rate_delta=hit_rate_delta,
        before_tool_error_count=before_case.tool_error_count,
        after_tool_error_count=after_case.tool_error_count,
        tool_error_delta=tool_error_delta,
        before_error_count=before_case.error_count,
        after_error_count=after_case.error_count,
        before_max_requests_count=before_case.max_requests_count,
        after_max_requests_count=after_case.max_requests_count,
        reasons=reasons,
    )


def build_diff_report(
    before_report: EvalReport,
    after_report: EvalReport,
    *,
    recorded_at: str | None = None,
) -> DiffReport:
    """按 case_id 对齐前后两份 EvalReport 并汇总生成 DiffReport。"""
    before_by_id = {case.case_id: case for case in before_report.cases}
    after_by_id = {case.case_id: case for case in after_report.cases}
    ordered_ids: list[str] = [case.case_id for case in before_report.cases]
    for case in after_report.cases:
        if case.case_id not in before_by_id:
            ordered_ids.append(case.case_id)

    case_diffs = tuple(
        _diff_single_case(before_by_id.get(case_id), after_by_id.get(case_id))
        for case_id in ordered_ids
    )
    return DiffReport(
        before=before_report.meta,
        after=after_report.meta,
        recorded_at=recorded_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        improved_count=sum(
            1 for item in case_diffs if item.classification == "improved"
        ),
        regressed_count=sum(
            1 for item in case_diffs if item.classification == "regressed"
        ),
        unchanged_count=sum(
            1 for item in case_diffs if item.classification == "unchanged"
        ),
        added_count=sum(1 for item in case_diffs if item.classification == "added"),
        removed_count=sum(1 for item in case_diffs if item.classification == "removed"),
        before_pass_rate=before_report.pass_rate,
        after_pass_rate=after_report.pass_rate,
        pass_rate_delta=after_report.pass_rate - before_report.pass_rate,
        cases=case_diffs,
    )


def render_diff_markdown(diff: DiffReport) -> str:
    """将 DiffReport 渲染为人类可读的 Markdown 对比报告。"""
    lines: list[str] = [
        f"# Evaluation Diff: {diff.before.variant} -> {diff.after.variant}",
        "",
        "## Comparison Metadata",
        "",
        f"- **before**: suite=`{diff.before.suite}`, mode=`{diff.before.mode}`, model=`{diff.before.requested_model}`, variant=`{diff.before.variant}`, sha=`{diff.before.git_sha}`, repeats=`{diff.before.repeats}`",
        f"- **after**: suite=`{diff.after.suite}`, mode=`{diff.after.mode}`, model=`{diff.after.requested_model}`, variant=`{diff.after.variant}`, sha=`{diff.after.git_sha}`, repeats=`{diff.after.repeats}`",
        f"- **recorded_at**: `{diff.recorded_at}`",
        "",
        "## Summary KPI",
        "",
        "| before_pass_rate | after_pass_rate | delta | improved | regressed | unchanged | added | removed |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        (
            f"| {diff.before_pass_rate:.1%} "
            f"| {diff.after_pass_rate:.1%} "
            f"| {diff.pass_rate_delta:+.1%} "
            f"| {diff.improved_count} "
            f"| {diff.regressed_count} "
            f"| {diff.unchanged_count} "
            f"| {diff.added_count} "
            f"| {diff.removed_count} |"
        ),
        "",
        "## Case Diffs",
        "",
        (
            "| case_id | suite | classification | before -> after | pass_rate_delta "
            "| elapsed_ms_delta | ttft_ms_delta | input_tokens_delta "
            "| peak_ctx_delta | tool_error_delta | reasons |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for case in diff.cases:
        lat_str = (
            "-" if case.elapsed_ms_delta is None else f"{case.elapsed_ms_delta:+.1f} ms"
        )
        ttft_str = (
            "-" if case.ttft_ms_delta is None else f"{case.ttft_ms_delta:+.1f} ms"
        )
        tok_str = (
            "-"
            if case.input_tokens_delta is None
            else f"{case.input_tokens_delta:+.0f}"
        )
        ctx_str = (
            "-"
            if case.peak_context_tokens_delta is None
            else f"{case.peak_context_tokens_delta:+.0f}"
        )
        pass_delta_str = (
            "-" if case.pass_rate_delta is None else f"{case.pass_rate_delta:+.1%}"
        )
        status_pair = f"{case.before_status or '-'} -> {case.after_status or '-'}"
        reasons_text = "; ".join(case.reasons) if case.reasons else "-"
        lines.append(
            f"| {md_cell(case.case_id)} "
            f"| {md_cell(case.suite)} "
            f"| {md_cell(case.classification)} "
            f"| {md_cell(status_pair)} "
            f"| {md_cell(pass_delta_str)} "
            f"| {md_cell(lat_str)} "
            f"| {md_cell(ttft_str)} "
            f"| {md_cell(tok_str)} "
            f"| {md_cell(ctx_str)} "
            f"| {case.tool_error_delta:+d} "
            f"| {md_cell(reasons_text)} |"
        )
    lines.append("")
    return "\n".join(lines)


def _sanitize_tsv_cell(value: object) -> str:
    """清洗 TSV 单元格中的制表符与换行符，保证每行严格保持十列。"""
    return " ".join(str(value).replace("\t", " ").splitlines()).strip()


def append_decision_tsv(
    tsv_path: Path,
    *,
    diff: DiffReport,
    before_report: EvalReport,
    after_report: EvalReport,
    hypothesis: str = "",
    change: str = "",
    verdict: str = "",
    note: str = "",
) -> None:
    """创建缺失台账与 ry-eval 表头，并原子追加一行对比记录（UTF-8）。"""
    resolved = tsv_path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)

    regressed_cases = [
        item.case_id for item in diff.cases if item.classification == "regressed"
    ]
    regression_cell = (
        "none"
        if not regressed_cases
        else f"regressed:{len(regressed_cases)} ({','.join(regressed_cases)})"
    )
    resolved_verdict = verdict.strip() or (
        "reverted"
        if diff.regressed_count > 0
        else ("kept" if diff.improved_count > 0 else "unchanged")
    )
    row_id = f"{diff.after.suite}:{diff.after.variant}@{diff.recorded_at}"
    before_cell = (
        f"{diff.before_pass_rate:.1%} "
        f"({before_report.passed_cases}/{before_report.total_cases})"
    )
    after_cell = (
        f"{diff.after_pass_rate:.1%} "
        f"({after_report.passed_cases}/{after_report.total_cases})"
    )
    delta_cell = f"{diff.pass_rate_delta:+.1%}"
    errors_cell = (
        f"err={after_report.error_count},"
        f"max_req={after_report.max_requests_count},"
        f"tool_err={after_report.tool_error_count}"
    )
    cells = [
        _sanitize_tsv_cell(row_id),
        _sanitize_tsv_cell(hypothesis or "-"),
        _sanitize_tsv_cell(change or "-"),
        _sanitize_tsv_cell(before_cell),
        _sanitize_tsv_cell(after_cell),
        _sanitize_tsv_cell(delta_cell),
        _sanitize_tsv_cell(errors_cell),
        _sanitize_tsv_cell(regression_cell),
        _sanitize_tsv_cell(resolved_verdict),
        _sanitize_tsv_cell(note or "-"),
    ]
    row_line = "\t".join(cells) + "\n"

    existing_text = ""
    if resolved.is_file() and resolved.stat().st_size > 0:
        existing_text = resolved.read_text(encoding="utf-8")
        if existing_text and not existing_text.endswith("\n"):
            existing_text += "\n"
        payload = existing_text + row_line
    else:
        payload = DECISION_TSV_HEADER + "\n" + row_line
    atomic_write_text(resolved, payload)


def compare_reports(
    before_dir: Path,
    after_dir: Path,
    output_dir: Path,
    *,
    decision_tsv: Path | None = None,
    hypothesis: str = "",
    change: str = "",
    verdict: str = "",
    note: str = "",
) -> DiffReport:
    """对比 Before/After 评估目录，输出 diff.json/diff.md/diff.html 并可选记录 decision.tsv。"""
    before_report, before_traces = load_report_directory(before_dir)
    after_report, after_traces = load_report_directory(after_dir)
    diff = build_diff_report(before_report, after_report)

    resolved_output = output_dir.resolve()
    resolved_output.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        resolved_output / "diff.json", diff.model_dump_json(indent=2) + "\n"
    )
    atomic_write_text(resolved_output / "diff.md", render_diff_markdown(diff))
    atomic_write_text(
        resolved_output / "diff.html",
        render_diff_html(
            diff,
            before_traces,
            after_traces,
            before_report=before_report,
            after_report=after_report,
        ),
    )
    if decision_tsv is not None:
        append_decision_tsv(
            decision_tsv,
            diff=diff,
            before_report=before_report,
            after_report=after_report,
            hypothesis=hypothesis,
            change=change,
            verdict=verdict,
            note=note,
        )
    return diff
