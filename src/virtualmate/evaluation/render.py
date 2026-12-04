"""渲染统一评估报告为 Markdown 摘要、零外部依赖交互式 HTML 与便携归档目录。"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Sequence
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from virtualmate.agent import RunTrace

from .models import (
    CaseSummary,
    DiffReport,
    DistributionStats,
    EvalReport,
    EvalTraceRecord,
)
from .spec_models import TaskSpec

PORTABLE_REPORT_FILES: tuple[str, ...] = (
    "report.json",
    "eval_traces.jsonl",
    "summary.md",
    "report.html",
)
OPTIONAL_PORTABLE_FILES: tuple[str, ...] = (
    "eval_outcomes.jsonl",
    "task_specs.json",
    "calibration.json",
    "calibration.md",
)


def atomic_write_text(path: Path, content: str) -> None:
    """以 UTF-8 先写入同目录临时文件再原子替换目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def load_eval_traces(jsonl_path: Path) -> tuple[EvalTraceRecord, ...]:
    """从 eval_traces.jsonl 读取并校验全部结构化运行轨迹记录。"""
    if not jsonl_path.is_file():
        return ()
    records: list[EvalTraceRecord] = []
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        records.append(EvalTraceRecord.model_validate_json(line))
    return tuple(records)


def load_report_directory(
    input_dir: Path,
) -> tuple[EvalReport, tuple[EvalTraceRecord, ...]]:
    """从评估输出目录加载 report.json 与 eval_traces.jsonl。"""
    resolved = input_dir.resolve()
    report_path = resolved / "report.json"
    if not report_path.is_file():
        raise FileNotFoundError(f"Missing report.json in {resolved}")
    report = EvalReport.model_validate_json(report_path.read_text(encoding="utf-8"))
    traces = load_eval_traces(resolved / "eval_traces.jsonl")
    return report, traces


def md_cell(value: object) -> str:
    """将任意值格式化为单行且转义竖线的 Markdown 表格单元格文本。"""
    text = str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|").strip() or "-"


def _format_distribution(
    stats: DistributionStats | None,
    *,
    precision: int = 1,
) -> str:
    """将分布统计格式化为 median (min..max, spread=...) 紧凑字符串。"""
    if stats is None:
        return "-"
    fmt = f"{{:.{precision}f}}"
    med = fmt.format(stats.median)
    lo = fmt.format(stats.min)
    hi = fmt.format(stats.max)
    spr = fmt.format(stats.spread)
    return f"{med} ({lo}..{hi}, spread={spr})"


def _format_percent_distribution(
    stats: DistributionStats | None,
    *,
    precision: int = 1,
) -> str:
    """将比例分布统计格式化为百分比 median (min..max, spread=...) 紧凑字符串。"""
    if stats is None:
        return "-"
    fmt = f"{{:.{precision}f}}%"
    med = fmt.format(stats.median * 100.0)
    lo = fmt.format(stats.min * 100.0)
    hi = fmt.format(stats.max * 100.0)
    spr = fmt.format(stats.spread * 100.0)
    return f"{med} ({lo}..{hi}, spread={spr})"


def _lookup_k_metric(mapping: dict[str, float], repeats: int) -> float:
    """从 pass_at_k / pass_pow_k 字典提取 k=repeats 或最大 k 对应值。"""
    key = str(repeats)
    if key in mapping:
        return mapping[key]
    numeric_keys = sorted((int(k), v) for k, v in mapping.items() if k.isdigit())
    if numeric_keys:
        return numeric_keys[-1][1]
    return mapping.get("1", 0.0)


def _trace_summary_by_case(
    traces: Sequence[EvalTraceRecord],
) -> dict[str, tuple[int, int]]:
    """按 case_id 聚合轨迹条数与工具调用总数，用于摘要表辅助展示。"""
    counts: dict[str, list[int]] = {}
    for record in traces:
        bucket = counts.setdefault(record.case_id, [0, 0])
        bucket[0] += 1
        bucket[1] += record.trace.tool_call_count
    return {case_id: (vals[0], vals[1]) for case_id, vals in counts.items()}


def _case_score(case: CaseSummary) -> float | None:
    """提取单个案例的连续得分（优先 mean_score，回退 score）。"""
    return case.mean_score if case.mean_score is not None else case.score


def _case_hard_gate_label(case: CaseSummary) -> str:
    """格式化单个案例的硬门控通过状态摘要。"""
    if case.gate_pass_rate is not None:
        if case.gate_pass_rate >= 1.0 - 1e-9:
            return "PASS"
        return f"FAIL ({case.gate_pass_rate:.0%})"
    gate_flags = [
        t.hard_gates_passed for t in case.trials if t.hard_gates_passed is not None
    ]
    if not gate_flags:
        return "-"
    passed_cnt = sum(1 for flag in gate_flags if flag)
    if passed_cnt == len(gate_flags):
        return "PASS"
    return f"FAIL ({passed_cnt}/{len(gate_flags)})"


def _case_needs_review(case: CaseSummary) -> bool:
    """判断单个案例的任一试验是否触发人工复核标记。"""
    return any(trial.needs_human_review for trial in case.trials)


def _build_checklist_items(
    cases: Sequence[CaseSummary],
) -> list[tuple[str, str]]:
    """收集全部案例的人工评审提示，若均为空则补充默认确认项。"""
    items: list[tuple[str, str]] = []
    for case in cases:
        for prompt in case.human_review_prompts:
            items.append((case.case_id, prompt))
        if not case.human_review_prompts and _case_needs_review(case):
            items.append(
                (
                    case.case_id,
                    "Review incomplete/unknown grader outcomes and verify trial evidence.",
                )
            )
    if not items:
        items.append(
            (
                "overall",
                "Confirm automated check outcomes and trace metadata match expectations.",
            )
        )
    return items


def render_summary_markdown(
    report: EvalReport,
    traces: Sequence[EvalTraceRecord],
) -> str:
    """渲染单次评估的 Markdown 摘要（元信息、KPI 表、v2 评分/维度统计与人工复核清单）。"""
    meta = report.meta
    trace_stats = _trace_summary_by_case(traces)
    needs_review_cases = sum(1 for case in report.cases if _case_needs_review(case))
    has_v2_signals = (
        report.track != "regression"
        or report.mean_score is not None
        or bool(report.domain_scores)
        or report.grading_meta is not None
        or report.ungraded_cases > 0
        or report.unknown_grader_count > 0
        or any(
            _case_score(case) is not None
            or bool(case.dimension_scores)
            or case.gate_pass_rate is not None
            or case.unknown_grader_count > 0
            for case in report.cases
        )
    )

    lines: list[str] = [
        f"# Evaluation Summary: {meta.suite} ({meta.mode})",
        "",
        "## Run Metadata",
        "",
        f"- **suite**: `{meta.suite}` (versions: `{json.dumps(meta.suite_versions, ensure_ascii=False, sort_keys=True)}`)",
        f"- **track**: `{report.track}`",
        f"- **mode**: `{meta.mode}`",
        f"- **requested_model**: `{meta.requested_model}`",
        f"- **variant**: `{meta.variant}`",
        f"- **git_sha**: `{meta.git_sha}` (dirty: `{meta.git_dirty}`)",
        f"- **repeats**: `{meta.repeats}`",
        f"- **recorded_at**: `{meta.recorded_at}`",
        f"- **capture_content**: `{meta.capture_content}`",
        f"- **human_review**: `{report.human_review}`",
        f"- **trace_records**: `{len(traces)}`",
    ]
    if report.mean_score is not None:
        lines.append(f"- **mean_score**: `{report.mean_score:.3f}`")
    if report.grading_meta is not None:
        gm = report.grading_meta
        lines.append(
            f"- **grading_meta**: judge_model=`{gm.judge_model or '-'}`, "
            f"pass_threshold=`{gm.pass_threshold:.2f}`, "
            f"blinded=`{gm.blinded}`, deterministic_only=`{gm.deterministic_only}`"
        )
    if report.ungraded_cases > 0 or report.unknown_grader_count > 0:
        lines.append(
            f"- **grading_flags**: ungraded_cases=`{report.ungraded_cases}`, "
            f"unknown_grader_count=`{report.unknown_grader_count}`, "
            f"needs_human_review_cases=`{needs_review_cases}`"
        )

    lines.extend(
        [
            "",
            "## Suite KPI",
            "",
            "| pass_rate | passed / failed / skipped (total) | error_count | cancelled_count | max_requests_count | tool_error_count |",
            "| --- | --- | --- | --- | --- | --- |",
            (
                f"| {report.pass_rate:.1%} "
                f"| {report.passed_cases} / {report.failed_cases} / {report.skipped_cases} ({report.total_cases}) "
                f"| {report.error_count} "
                f"| {report.cancelled_count} "
                f"| {report.max_requests_count} "
                f"| {report.tool_error_count} |"
            ),
        ]
    )

    if has_v2_signals:
        mean_score_str = (
            "-" if report.mean_score is None else f"{report.mean_score:.3f}"
        )
        lines.extend(
            [
                "",
                "## Score & Grading Summary",
                "",
                "| track | mean_score | ungraded_cases | unknown_grader_count | needs_human_review_cases |",
                "| --- | --- | --- | --- | --- |",
                (
                    f"| {md_cell(report.track)} "
                    f"| {mean_score_str} "
                    f"| {report.ungraded_cases} "
                    f"| {report.unknown_grader_count} "
                    f"| {needs_review_cases} |"
                ),
            ]
        )

    if report.domain_scores:
        lines.extend(
            [
                "",
                "## Domain Scores",
                "",
                "| domain | mean_score |",
                "| --- | --- |",
            ]
        )
        for dom, dom_score in sorted(report.domain_scores.items()):
            lines.append(f"| {md_cell(dom)} | {dom_score:.3f} |")

    lines.extend(
        [
            "",
            "## Per-Case Results",
            "",
            (
                "| case_id | suite | status | metric | pass_rate | score | hard_gates "
                "| unknown | needs_review | dimensions | pass@1 | pass@k | pass^1 | pass^k "
                "| elapsed_ms (med/min..max/spread) | ttft_ms (med/min..max/spread) "
                "| input_tokens (med/min..max/spread) | output_tokens (med/min..max/spread) "
                "| cached_tokens (med/min..max/spread) | cache_hit_rate (med/min..max/spread) "
                "| peak_ctx_tokens (med/min..max/spread) | traces (tools) | failed_checks |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for case in report.cases:
        p_at_1 = case.pass_at_k.get("1", 0.0)
        p_at_k = _lookup_k_metric(case.pass_at_k, case.repeats)
        p_pow_1 = case.pass_pow_k.get("1", 0.0)
        p_pow_k = _lookup_k_metric(case.pass_pow_k, case.repeats)
        failed_text = ", ".join(case.failed_checks) if case.failed_checks else "-"
        trace_count, tool_count = trace_stats.get(case.case_id, (0, 0))
        case_score = _case_score(case)
        score_text = "-" if case_score is None else f"{case_score:.3f}"
        metric_label = "pass@k" if case.reliability_metric == "pass_at_k" else "pass^k"
        gate_label = _case_hard_gate_label(case)
        unknown_label = (
            f"{case.unknown_grader_count} ({case.unknown_rate:.0%})"
            if case.unknown_grader_count > 0
            else "0"
        )
        review_label = "YES" if _case_needs_review(case) else "-"
        dims_label = (
            ", ".join(
                f"{dim}={val:.2f}" for dim, val in sorted(case.dimension_scores.items())
            )
            if case.dimension_scores
            else "-"
        )
        lines.append(
            f"| {md_cell(case.case_id)} "
            f"| {md_cell(case.suite)} "
            f"| {md_cell(case.status)} "
            f"| {md_cell(metric_label)} "
            f"| {case.pass_rate:.1%} ({case.passed_count}/{case.repeats}) "
            f"| {md_cell(score_text)} "
            f"| {md_cell(gate_label)} "
            f"| {md_cell(unknown_label)} "
            f"| {md_cell(review_label)} "
            f"| {md_cell(dims_label)} "
            f"| {p_at_1:.3f} "
            f"| {p_at_k:.3f} "
            f"| {p_pow_1:.3f} "
            f"| {p_pow_k:.3f} "
            f"| {md_cell(_format_distribution(case.elapsed_ms, precision=1))} "
            f"| {md_cell(_format_distribution(case.ttft_ms, precision=1))} "
            f"| {md_cell(_format_distribution(case.input_tokens, precision=0))} "
            f"| {md_cell(_format_distribution(case.output_tokens, precision=0))} "
            f"| {md_cell(_format_distribution(case.cached_tokens, precision=0))} "
            f"| {md_cell(_format_percent_distribution(case.cache_hit_rate, precision=1))} "
            f"| {md_cell(_format_distribution(case.peak_context_tokens, precision=0))} "
            f"| {trace_count} ({tool_count}) "
            f"| {md_cell(failed_text)} |"
        )

    lines.extend(["", "## Human Review Checklist", ""])
    for case_id, prompt in _build_checklist_items(report.cases):
        lines.append(f"- [ ] [{case_id}] {prompt}")
    lines.append("")
    return "\n".join(lines)


def _serialize_json_for_html(payload: dict[str, object]) -> str:
    """将 JSON 载荷安全转义以便嵌入 HTML <script type='application/json'> 标签。"""
    raw = json.dumps(payload, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _traces_payload(traces: Sequence[EvalTraceRecord]) -> list[dict[str, object]]:
    """将 EvalTraceRecord 序列转换为纯 JSON 兼容列表，保留完整 Span 与脱敏载荷。"""
    return [record.model_dump(mode="json") for record in traces]


def _extract_case_prompts_from_report(report: EvalReport) -> list[dict[str, str]]:
    """从单次 EvalReport 提取全部案例的人工复核清单项。"""
    return [
        {"case_id": case_id, "prompt": prompt}
        for case_id, prompt in _build_checklist_items(report.cases)
    ]


def _extract_case_prompts_from_traces(
    diff: DiffReport,
    before_traces: Sequence[EvalTraceRecord],
    after_traces: Sequence[EvalTraceRecord],
) -> list[dict[str, str]]:
    """为对比报告生成按案例对齐的复核清单项（标明退化与变更重点）。"""
    items: list[dict[str, str]] = []
    after_ids = {rec.case_id for rec in after_traces}
    before_ids = {rec.case_id for rec in before_traces}
    for case in diff.cases:
        if case.classification == "regressed":
            reason_text = (
                "; ".join(case.reasons) if case.reasons else "status/metric regression"
            )
            items.append(
                {
                    "case_id": case.case_id,
                    "prompt": f"Review regression ({reason_text}) across before/after traces.",
                }
            )
        elif case.classification == "improved":
            items.append(
                {
                    "case_id": case.case_id,
                    "prompt": "Confirm improvement is genuine and check reply/tool trajectory quality.",
                }
            )
    if not items:
        all_ids = sorted(after_ids | before_ids)
        suffix = f" ({len(all_ids)} cases traced)" if all_ids else ""
        items.append(
            {
                "case_id": "overall",
                "prompt": f"Confirm before/after comparison verdict and trace invariants{suffix}.",
            }
        )
    return items


def _median_of(values: Sequence[float]) -> float | None:
    """计算非空浮点序列的中位数，空序列返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _trace_digest(trace: RunTrace) -> dict[str, object]:
    """提取单条 RunTrace 的关键摘要字段用于 HTML 侧栏展示。"""
    return {
        "run_id": trace.run_id,
        "status": trace.status,
        "stop_reason": trace.stop_reason,
        "elapsed_ms": trace.elapsed_ms,
        "input_tokens": trace.input_tokens,
        "output_tokens": trace.output_tokens,
        "round_count": trace.round_count,
        "tool_call_count": trace.tool_call_count,
        "tool_error_count": trace.tool_error_count,
    }


@lru_cache(maxsize=2)
def _load_asset(filename: str) -> str:
    """从 evaluation/assets 目录加载离线 HTML 渲染所需的静态样式或脚本。"""
    return (
        files("virtualmate.evaluation")
        .joinpath("assets", filename)
        .read_text(encoding="utf-8")
    )


def _render_html_shell(title: str, payload: dict[str, object]) -> str:
    """将转义 JSON 载荷、内联 CSS 与无 XSS 的 DOM 脚本组装为单文件离线 HTML。"""
    escaped_title = (
        title.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    embedded_json = _serialize_json_for_html(payload)
    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>{escaped_title}</title>",
            f"<style>{_load_asset('report.css')}</style>",
            "</head>",
            "<body>",
            '<div id="app-root"></div>',
            f'<script id="eval-data" type="application/json">{embedded_json}</script>',
            f"<script>{_load_asset('report.js')}</script>",
            "</body>",
            "</html>",
            "",
        ]
    )


def _load_optional_task_specs(input_dir: Path) -> dict[str, dict[str, object]]:
    """从可选 task_specs.json 提取只读规格摘要（供离线报告盲评抽屉展示 Rubric）。"""
    spec_path = input_dir / "task_specs.json"
    if not spec_path.is_file():
        return {}
    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, list):
        return {}
    specs: dict[str, dict[str, object]] = {}
    for item in raw:
        try:
            task = TaskSpec.model_validate_json(json.dumps(item))
        except ValueError:
            continue
        specs[task.id] = {
            "id": task.id,
            "title": task.title,
            "description": task.description,
            "domain": task.domain,
            "polarity": task.polarity,
            "reference_answer": task.reference_answer,
            "rubric_dimensions": [
                {
                    "name": dim.name,
                    "description": dim.description,
                    "role": dim.role,
                    "scale": dim.scale,
                    "criteria_pass": dim.criteria_pass,
                    "criteria_partial": dim.criteria_partial,
                    "criteria_fail": dim.criteria_fail,
                }
                for dim in task.rubric_dimensions
            ],
        }
    return specs


def render_report_html(
    report: EvalReport,
    traces: Sequence[EvalTraceRecord],
    *,
    task_specs: dict[str, dict[str, object]] | None = None,
) -> str:
    """渲染单次评估的零外部依赖单文件交互 HTML 报告。"""
    payload: dict[str, object] = {
        "kind": "report",
        "report": report.model_dump(mode="json"),
        "traces": _traces_payload(traces),
        "checklist": _extract_case_prompts_from_report(report),
        "trace_digests": [_trace_digest(rec.trace) for rec in traces],
        "task_specs": task_specs or {},
    }
    title = f"Eval Report - {report.meta.suite} ({report.meta.mode})"
    return _render_html_shell(title, payload)


def render_diff_html(
    diff: DiffReport,
    before_traces: Sequence[EvalTraceRecord],
    after_traces: Sequence[EvalTraceRecord],
    *,
    before_report: EvalReport | None = None,
    after_report: EvalReport | None = None,
) -> str:
    """渲染 Before/After 对比的零外部依赖单文件交互 HTML 报告（含并排轨迹与瀑布图）。"""
    payload: dict[str, object] = {
        "kind": "diff",
        "diff": diff.model_dump(mode="json"),
        "before_cases": (
            [case.model_dump(mode="json") for case in before_report.cases]
            if before_report is not None
            else []
        ),
        "after_cases": (
            [case.model_dump(mode="json") for case in after_report.cases]
            if after_report is not None
            else []
        ),
        "before_traces": _traces_payload(before_traces),
        "after_traces": _traces_payload(after_traces),
        "checklist": _extract_case_prompts_from_traces(
            diff, before_traces, after_traces
        ),
    }
    title = f"Eval Diff - {diff.before.variant} vs {diff.after.variant}"
    return _render_html_shell(title, payload)


def render_directory(input_dir: Path) -> tuple[Path, Path]:
    """读取目录内的 report.json、eval_traces.jsonl 及可选 task_specs.json 并生成 summary.md 与 report.html。"""
    resolved = input_dir.resolve()
    report, traces = load_report_directory(resolved)
    task_specs = _load_optional_task_specs(resolved)
    summary_path = resolved / "summary.md"
    html_path = resolved / "report.html"
    atomic_write_text(summary_path, render_summary_markdown(report, traces))
    atomic_write_text(
        html_path, render_report_html(report, traces, task_specs=task_specs)
    )
    return summary_path, html_path


def promote_directory(source: Path, destination: Path) -> tuple[Path, ...]:
    """将评估目录中的便携报告与可选校准产物归档到空目标目录，并强制校验零 .sqlite3 文件。"""
    src_dir = source.resolve()
    dst_dir = destination.resolve()
    if not src_dir.is_dir():
        raise ValueError(f"Source directory does not exist: {src_dir}")
    for required_name in ("report.json", "eval_traces.jsonl"):
        if not (src_dir / required_name).is_file():
            raise ValueError(
                f"Source directory is missing required artifact {required_name}: {src_dir}"
            )
    if dst_dir.exists():
        if not dst_dir.is_dir():
            raise ValueError(f"Destination exists and is not a directory: {dst_dir}")
        if any(dst_dir.iterdir()):
            raise ValueError(
                f"Destination directory must be empty before promote: {dst_dir}"
            )

    if (
        not (src_dir / "summary.md").is_file()
        or not (src_dir / "report.html").is_file()
    ):
        render_directory(src_dir)

    dst_dir.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for filename in PORTABLE_REPORT_FILES:
        src_file = src_dir / filename
        dst_file = dst_dir / filename
        shutil.copy2(src_file, dst_file)
        copied.append(dst_file)
    for filename in OPTIONAL_PORTABLE_FILES:
        src_file = src_dir / filename
        if src_file.is_file():
            dst_file = dst_dir / filename
            shutil.copy2(src_file, dst_file)
            copied.append(dst_file)

    sqlite_files = list(dst_dir.rglob("*.sqlite3*"))
    if sqlite_files:
        for leftover in sqlite_files:
            leftover.unlink(missing_ok=True)
        raise RuntimeError(
            f"Forbidden SQLite artifact found in promoted directory: {sqlite_files}"
        )
    return tuple(copied)
