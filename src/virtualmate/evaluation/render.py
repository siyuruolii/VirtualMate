"""渲染统一评估报告为 Markdown 摘要、零外部依赖交互式 HTML 与便携归档目录。"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Sequence
from pathlib import Path

from virtualmate.agent import RunTrace

from .models import (
    CaseSummary,
    DiffReport,
    DistributionStats,
    EvalReport,
    EvalTraceRecord,
)

PORTABLE_REPORT_FILES: tuple[str, ...] = (
    "report.json",
    "eval_traces.jsonl",
    "summary.md",
    "report.html",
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


def _build_checklist_items(
    cases: Sequence[CaseSummary],
) -> list[tuple[str, str]]:
    """收集全部案例的人工评审提示，若均为空则补充默认确认项。"""
    items: list[tuple[str, str]] = []
    for case in cases:
        for prompt in case.human_review_prompts:
            items.append((case.case_id, prompt))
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
    """渲染单次评估的 Markdown 摘要（元信息、KPI 表、逐案例统计与人工复核清单）。"""
    meta = report.meta
    trace_stats = _trace_summary_by_case(traces)
    lines: list[str] = [
        f"# Evaluation Summary: {meta.suite} ({meta.mode})",
        "",
        "## Run Metadata",
        "",
        f"- **suite**: `{meta.suite}` (versions: `{json.dumps(meta.suite_versions, ensure_ascii=False, sort_keys=True)}`)",
        f"- **mode**: `{meta.mode}`",
        f"- **requested_model**: `{meta.requested_model}`",
        f"- **variant**: `{meta.variant}`",
        f"- **git_sha**: `{meta.git_sha}` (dirty: `{meta.git_dirty}`)",
        f"- **repeats**: `{meta.repeats}`",
        f"- **recorded_at**: `{meta.recorded_at}`",
        f"- **capture_content**: `{meta.capture_content}`",
        f"- **human_review**: `{report.human_review}`",
        f"- **trace_records**: `{len(traces)}`",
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
        "",
        "## Per-Case Results",
        "",
        (
            "| case_id | suite | status | pass_rate | pass@1 | pass@k | pass^1 | pass^k "
            "| elapsed_ms (med/min..max/spread) | ttft_ms (med/min..max/spread) "
            "| input_tokens (med/min..max/spread) | output_tokens (med/min..max/spread) "
            "| peak_ctx_tokens (med/min..max/spread) | traces (tools) | failed_checks |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for case in report.cases:
        p_at_1 = case.pass_at_k.get("1", 0.0)
        p_at_k = _lookup_k_metric(case.pass_at_k, case.repeats)
        p_pow_1 = case.pass_pow_k.get("1", 0.0)
        p_pow_k = _lookup_k_metric(case.pass_pow_k, case.repeats)
        failed_text = ", ".join(case.failed_checks) if case.failed_checks else "-"
        trace_count, tool_count = trace_stats.get(case.case_id, (0, 0))
        lines.append(
            f"| {md_cell(case.case_id)} "
            f"| {md_cell(case.suite)} "
            f"| {md_cell(case.status)} "
            f"| {case.pass_rate:.1%} ({case.passed_count}/{case.repeats}) "
            f"| {p_at_1:.3f} "
            f"| {p_at_k:.3f} "
            f"| {p_pow_1:.3f} "
            f"| {p_pow_k:.3f} "
            f"| {md_cell(_format_distribution(case.elapsed_ms, precision=1))} "
            f"| {md_cell(_format_distribution(case.ttft_ms, precision=1))} "
            f"| {md_cell(_format_distribution(case.input_tokens, precision=0))} "
            f"| {md_cell(_format_distribution(case.output_tokens, precision=0))} "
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


_HTML_STYLE = """
:root {
  color-scheme: light dark;
  --bg: #0f1419;
  --surface: #182028;
  --surface-alt: #1f2933;
  --border: #2e3b48;
  --text: #e6edf3;
  --muted: #93a4b5;
  --ok: #2ea043;
  --fail: #f85149;
  --warn: #d29922;
  --info: #58a6ff;
  --purple: #a371f7;
  --teal: #2dd4bf;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f6f8fa;
    --surface: #ffffff;
    --surface-alt: #f0f4f8;
    --border: #d0d7de;
    --text: #1f2328;
    --muted: #59636e;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px;
  font-family: var(--sans);
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}
.container { max-width: 1320px; margin: 0 auto; }
header.page-header {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 18px 22px;
  margin-bottom: 18px;
}
h1 { margin: 0 0 8px 0; font-size: 1.35rem; }
h2 { margin: 22px 0 10px 0; font-size: 1.1rem; }
h3 { margin: 12px 0 6px 0; font-size: 0.96rem; }
.meta-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 0.84rem;
  color: var(--muted);
}
.meta-pill {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 2px 10px;
  font-family: var(--mono);
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}
.kpi-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px 16px;
}
.kpi-label { font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
.kpi-value { font-size: 1.45rem; font-weight: 700; margin-top: 4px; font-family: var(--mono); }
.kpi-sub { font-size: 0.82rem; color: var(--muted); margin-top: 4px; font-family: var(--mono); }
.toolbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
}
.tabs { display: flex; flex-wrap: wrap; gap: 6px; }
button.tab-btn, button.action-btn {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 6px 12px;
  cursor: pointer;
  font-size: 0.86rem;
}
button.tab-btn.active {
  background: var(--info);
  color: #0b1117;
  border-color: var(--info);
  font-weight: 600;
}
button.action-btn:hover, button.tab-btn:hover { border-color: var(--info); }
.search-input {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 6px 10px;
  min-width: 220px;
  font-size: 0.86rem;
}
details.case-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  margin-bottom: 12px;
  overflow: hidden;
}
details.case-card > summary {
  list-style: none;
  cursor: pointer;
  padding: 14px 18px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  background: var(--surface);
}
details.case-card > summary:hover { background: var(--surface-alt); }
.case-title-wrap { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.case-id { font-weight: 700; font-family: var(--mono); font-size: 0.96rem; }
.case-metrics-inline {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-family: var(--mono);
  font-size: 0.82rem;
  color: var(--muted);
}
.badge {
  display: inline-block;
  border-radius: 999px;
  padding: 2px 9px;
  font-size: 0.76rem;
  font-weight: 600;
  font-family: var(--mono);
  border: 1px solid transparent;
}
.badge-passed, .badge-improved, .badge-ok { color: #fff; background: var(--ok); }
.badge-failed, .badge-regressed, .badge-error { color: #fff; background: var(--fail); }
.badge-skipped, .badge-unchanged, .badge-cancelled { color: #111; background: var(--warn); }
.badge-added { color: #0b1117; background: var(--teal); }
.badge-removed { color: #fff; background: var(--muted); }
.badge-suite { background: var(--surface-alt); color: var(--text); border-color: var(--border); }
.case-body { padding: 14px 18px 18px 18px; border-top: 1px solid var(--border); }
.case-desc { margin: 0 0 10px 0; color: var(--muted); font-size: 0.9rem; }
table.data-table {
  width: 100%;
  border-collapse: collapse;
  margin: 8px 0 14px 0;
  font-size: 0.84rem;
}
table.data-table th, table.data-table td {
  border: 1px solid var(--border);
  padding: 6px 8px;
  text-align: left;
  vertical-align: top;
}
table.data-table th { background: var(--surface-alt); color: var(--muted); font-weight: 600; }
.mono { font-family: var(--mono); }
.waterfall-box {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  margin: 10px 0;
  background: var(--surface-alt);
}
.waterfall-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  font-size: 0.82rem;
  font-family: var(--mono);
  margin-bottom: 8px;
}
.span-row {
  display: grid;
  grid-template-columns: 205px minmax(110px, 1fr) 245px 76px;
  align-items: center;
  gap: 10px;
  padding: 4px 6px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 0.82rem;
}
@media (max-width: 820px) {
  .span-row {
    grid-template-columns: 160px 1fr 140px 64px;
    gap: 6px;
  }
}
.span-row:hover { background: var(--surface); }
.span-label {
  font-family: var(--mono);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.span-delta {
  font-family: var(--mono);
  font-size: 0.76rem;
  color: var(--muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: right;
}
.span-delta.delta-down { color: var(--teal); }
.span-delta.delta-up { color: var(--info); }
.span-delta.delta-warn { color: var(--warn); }
.span-track {
  position: relative;
  height: 18px;
  background: rgba(128, 128, 128, 0.16);
  border-radius: 4px;
  overflow: hidden;
}
.span-bar {
  position: absolute;
  top: 2px;
  bottom: 2px;
  border-radius: 3px;
  min-width: 3px;
}
.op-invoke_agent { background: #6e7681; }
.op-user_persistence { background: #2dd4bf; }
.op-context { background: #a371f7; }
.op-chat { background: #58a6ff; }
.op-execute_tool { background: #d29922; }
.op-persistence { background: #3fb950; }
.status-error { outline: 2px solid var(--fail); background: var(--fail); }
.status-cancelled { outline: 2px dashed var(--warn); }
.ttft-marker {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 2px;
  background: #ffffff;
  box-shadow: 0 0 2px #000000;
}
.span-time { font-family: var(--mono); text-align: right; color: var(--muted); }
.span-detail {
  margin: 4px 0 8px 14px;
  padding: 10px 12px;
  border-left: 3px solid var(--info);
  background: var(--surface);
  border-radius: 6px;
  font-size: 0.82rem;
}
.state-banner {
  margin-top: 6px;
  padding: 6px 10px;
  border-radius: 6px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  font-family: var(--mono);
  font-size: 0.78rem;
  color: var(--text);
}
.comp-bar-wrap {
  margin-top: 8px;
}
.comp-bar {
  display: flex;
  height: 10px;
  border-radius: 999px;
  overflow: hidden;
  background: var(--surface-alt);
  border: 1px solid var(--border);
}
.comp-seg { height: 100%; min-width: 2px; }
.comp-seg-inst { background: var(--purple); }
.comp-seg-tools { background: var(--warn); }
.comp-seg-hist { background: var(--info); }
.comp-legend {
  margin-top: 4px;
  font-family: var(--mono);
  font-size: 0.75rem;
  color: var(--muted);
}
.detail-pre {
  margin: 6px 0 0 0;
  padding: 8px;
  background: var(--surface-alt);
  border-radius: 6px;
  font-family: var(--mono);
  font-size: 0.78rem;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-x: auto;
}
.diff-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
  gap: 14px;
  margin-top: 10px;
}
.diff-pane {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  background: var(--surface-alt);
}
.round-card {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 10px;
  margin-top: 8px;
  background: var(--surface);
  font-size: 0.83rem;
}
.check-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 8px 0 4px 0;
}
.check-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 0.75rem;
  font-family: var(--mono);
  border: 1px solid var(--border);
}
.check-badge.ok {
  background: rgba(46, 160, 67, 0.16);
  border-color: rgba(46, 160, 67, 0.45);
  color: var(--text);
}
.check-badge.fail {
  background: rgba(248, 81, 73, 0.2);
  border-color: var(--fail);
  color: var(--text);
  font-weight: 600;
}
.check-detail-list {
  margin: 4px 0 8px 0;
  padding: 6px 10px;
  border-left: 3px solid var(--fail);
  background: rgba(248, 81, 73, 0.1);
  border-radius: 4px;
  font-family: var(--mono);
  font-size: 0.78rem;
}
.round-item {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 10px;
  margin-top: 8px;
  background: var(--surface-alt);
}
.round-hdr {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-family: var(--mono);
  font-size: 0.8rem;
}
.round-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.jump-btn {
  background: var(--surface);
  color: var(--info);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 2px 8px;
  cursor: pointer;
  font-family: var(--mono);
  font-size: 0.75rem;
}
.jump-btn:hover { border-color: var(--info); }
.round-step {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px dashed var(--border);
}
.round-step-hdr {
  font-family: var(--mono);
  font-size: 0.76rem;
  color: var(--muted);
}
.wf-highlight {
  outline: 2px solid var(--info);
  box-shadow: 0 0 0 3px rgba(88, 166, 255, 0.25);
}
.chart-panel {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
  margin: 10px 0 12px 0;
  background: var(--surface-alt);
}
.chart-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-family: var(--mono);
  font-size: 0.8rem;
  margin-bottom: 8px;
}
.chart-wrap {
  position: relative;
  width: 100%;
  height: 210px;
}
.chart-canvas {
  display: block;
  width: 100%;
  height: 100%;
}
.chart-tooltip {
  position: absolute;
  pointer-events: none;
  background: var(--surface);
  border: 1px solid var(--info);
  border-radius: 6px;
  padding: 6px 8px;
  font-family: var(--mono);
  font-size: 0.75rem;
  white-space: pre-line;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.28);
  z-index: 5;
}
.chart-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 6px;
  font-family: var(--mono);
  font-size: 0.75rem;
  color: var(--muted);
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.legend-swatch {
  display: inline-block;
  width: 12px;
  height: 3px;
  border-radius: 2px;
}
.checklist-panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px 20px;
  margin-top: 20px;
}
.checklist-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 6px 0;
  border-bottom: 1px solid var(--border);
}
.checklist-item:last-child { border-bottom: none; }
.checklist-note {
  margin-left: auto;
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 4px 8px;
  min-width: 180px;
  font-size: 0.82rem;
}
.glossary-panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px 20px;
  margin-top: 16px;
}
.glossary-panel h2 {
  margin: 0 0 10px 0;
  font-size: 1rem;
}
.glossary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 10px 20px;
}
.glossary-item {
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 0.8rem;
  padding: 6px 0;
  border-bottom: 1px dashed var(--border);
}
.glossary-term {
  font-family: var(--mono);
  font-weight: 600;
  color: var(--info);
  word-break: break-word;
}
.glossary-desc {
  color: var(--muted);
  line-height: 1.4;
}
.hidden { display: none; }
.empty-state { padding: 18px; text-align: center; color: var(--muted); }
"""

_HTML_SCRIPT = """
(function () {
  "use strict";

  var dataEl = document.getElementById("eval-data");
  var data = JSON.parse(dataEl ? dataEl.textContent : "{}");
  var root = document.getElementById("app-root");
  var activeFilter = "all";
  var searchQuery = "";

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function fmtNum(val, digits) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    return Number(val).toFixed(digits === undefined ? 1 : digits);
  }

  function fmtTok(val) {
    if (!isFiniteNum(val)) {
      return "-";
    }
    var n = Math.round(Number(val));
    if (Math.abs(n) >= 1000) {
      return (n / 1000).toFixed(1) + "k";
    }
    return String(n);
  }

  function fmtSignedTok(val) {
    if (!isFiniteNum(val)) {
      return "-";
    }
    var n = Math.round(Number(val));
    var prefix = n > 0 ? "+" : "";
    if (Math.abs(n) >= 1000) {
      return prefix + (n / 1000).toFixed(1) + "k";
    }
    return prefix + String(n);
  }

  function fmtPct(val) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    return (Number(val) * 100).toFixed(1) + "%";
  }

  function fmtDeltaPct(val) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    var pct = (Number(val) * 100).toFixed(1);
    return (Number(val) > 0 ? "+" : "") + pct + "%";
  }

  function fmtDeltaNum(val, digits) {
    if (val === null || val === undefined || Number.isNaN(val)) {
      return "-";
    }
    var num = Number(val);
    return (num > 0 ? "+" : "") + num.toFixed(digits === undefined ? 1 : digits);
  }

  function fmtDist(dist, digits) {
    if (!dist) {
      return "-";
    }
    return (
      fmtNum(dist.median, digits) +
      " (" +
      fmtNum(dist.min, digits) +
      ".." +
      fmtNum(dist.max, digits) +
      ", spread=" +
      fmtNum(dist.spread, digits) +
      ")"
    );
  }

  function lookupK(mapObj, repeats) {
    if (!mapObj) {
      return null;
    }
    var key = String(repeats);
    if (Object.prototype.hasOwnProperty.call(mapObj, key)) {
      return mapObj[key];
    }
    var keys = Object.keys(mapObj).filter(function (k) {
      return /^\\d+$/.test(k);
    });
    keys.sort(function (a, b) {
      return Number(a) - Number(b);
    });
    if (keys.length > 0) {
      return mapObj[keys[keys.length - 1]];
    }
    return Object.prototype.hasOwnProperty.call(mapObj, "1") ? mapObj["1"] : null;
  }

  function createBadge(text, kind) {
    return el("span", "badge badge-" + (kind || "suite"), text);
  }

  function buildMetaPill(label, value) {
    return el("span", "meta-pill", label + ": " + (value === null || value === undefined ? "-" : String(value)));
  }

  function renderHeader() {
    var header = el("header", "page-header");
    if (data.kind === "diff") {
      var diff = data.diff;
      header.appendChild(el("h1", "", "Eval Comparison: " + diff.before.suite + " -> " + diff.after.suite));
      var rowBefore = el("div", "meta-row");
      rowBefore.appendChild(buildMetaPill("before.variant", diff.before.variant));
      rowBefore.appendChild(buildMetaPill("before.sha", diff.before.git_sha));
      rowBefore.appendChild(buildMetaPill("before.mode", diff.before.mode));
      rowBefore.appendChild(buildMetaPill("before.model", diff.before.requested_model));
      rowBefore.appendChild(buildMetaPill("before.repeats", diff.before.repeats));
      header.appendChild(rowBefore);
      var rowAfter = el("div", "meta-row");
      rowAfter.style.marginTop = "6px";
      rowAfter.appendChild(buildMetaPill("after.variant", diff.after.variant));
      rowAfter.appendChild(buildMetaPill("after.sha", diff.after.git_sha));
      rowAfter.appendChild(buildMetaPill("after.mode", diff.after.mode));
      rowAfter.appendChild(buildMetaPill("after.model", diff.after.requested_model));
      rowAfter.appendChild(buildMetaPill("after.repeats", diff.after.repeats));
      rowAfter.appendChild(buildMetaPill("recorded_at", diff.recorded_at));
      header.appendChild(rowAfter);
      return header;
    }

    var meta = data.report.meta;
    header.appendChild(el("h1", "", "Evaluation Report: " + meta.suite + " (" + meta.mode + ")"));
    var row = el("div", "meta-row");
    row.appendChild(buildMetaPill("model", meta.requested_model));
    row.appendChild(buildMetaPill("variant", meta.variant));
    row.appendChild(buildMetaPill("git_sha", meta.git_sha + (meta.git_dirty ? "-dirty" : "")));
    row.appendChild(buildMetaPill("repeats", meta.repeats));
    row.appendChild(buildMetaPill("capture_content", meta.capture_content));
    row.appendChild(buildMetaPill("human_review", data.report.human_review));
    row.appendChild(buildMetaPill("recorded_at", meta.recorded_at));
    header.appendChild(row);
    return header;
  }

  function addKpiCard(grid, label, value, sub) {
    var card = el("div", "kpi-card");
    card.appendChild(el("div", "kpi-label", label));
    card.appendChild(el("div", "kpi-value", value));
    if (sub) {
      card.appendChild(el("div", "kpi-sub", sub));
    }
    grid.appendChild(card);
  }

  function renderKpis() {
    var grid = el("section", "kpi-grid");
    if (data.kind === "diff") {
      var diff = data.diff;
      var beforeLat = [];
      var afterLat = [];
      var beforeTok = [];
      var afterTok = [];
      var beforeErr = 0;
      var afterErr = 0;
      var beforeMaxReq = 0;
      var afterMaxReq = 0;
      var beforeToolErr = 0;
      var afterToolErr = 0;
      diff.cases.forEach(function (c) {
        if (c.before_median_elapsed_ms !== null) { beforeLat.push(c.before_median_elapsed_ms); }
        if (c.after_median_elapsed_ms !== null) { afterLat.push(c.after_median_elapsed_ms); }
        if (c.before_median_input_tokens !== null) { beforeTok.push(c.before_median_input_tokens); }
        if (c.after_median_input_tokens !== null) { afterTok.push(c.after_median_input_tokens); }
        beforeErr += c.before_error_count || 0;
        afterErr += c.after_error_count || 0;
        beforeMaxReq += c.before_max_requests_count || 0;
        afterMaxReq += c.after_max_requests_count || 0;
        beforeToolErr += c.before_tool_error_count || 0;
        afterToolErr += c.after_tool_error_count || 0;
      });
      var medBeforeLat = median(beforeLat);
      var medAfterLat = median(afterLat);
      var latDelta = medBeforeLat !== null && medAfterLat !== null ? medAfterLat - medBeforeLat : null;
      var medBeforeTok = median(beforeTok);
      var medAfterTok = median(afterTok);
      var tokDelta = medBeforeTok !== null && medAfterTok !== null ? medAfterTok - medBeforeTok : null;

      addKpiCard(
        grid,
        "Pass Rate",
        fmtPct(diff.after_pass_rate) + " (" + fmtDeltaPct(diff.pass_rate_delta) + ")",
        "before=" + fmtPct(diff.before_pass_rate) + " -> after=" + fmtPct(diff.after_pass_rate)
      );
      addKpiCard(
        grid,
        "Case Diff Counts",
        "+" + diff.improved_count + " / -" + diff.regressed_count + " / =" + diff.unchanged_count,
        "added=" + diff.added_count + ", removed=" + diff.removed_count
      );
      addKpiCard(
        grid,
        "Median Latency & Tokens",
        fmtNum(medAfterLat, 1) + " ms (" + fmtDeltaNum(latDelta, 1) + ")",
        "in_tok=" + fmtNum(medAfterTok, 0) + " (" + fmtDeltaNum(tokDelta, 0) + ")"
      );
      addKpiCard(
        grid,
        "Errors / Max Requests",
        afterErr + " / " + afterMaxReq,
        "before=" + beforeErr + "/" + beforeMaxReq + ", tool_err=" + beforeToolErr + "->" + afterToolErr
      );
      return grid;
    }

    var report = data.report;
    var activeCases = report.cases.filter(function (c) { return c.status !== "skipped"; });
    var passAt1Vals = activeCases.map(function (c) { return c.pass_at_k["1"]; }).filter(isFiniteNum);
    var passAtKVals = activeCases.map(function (c) { return lookupK(c.pass_at_k, c.repeats); }).filter(isFiniteNum);
    var passPowKVals = activeCases.map(function (c) { return lookupK(c.pass_pow_k, c.repeats); }).filter(isFiniteNum);
    var latVals = activeCases.map(function (c) { return c.elapsed_ms ? c.elapsed_ms.median : null; }).filter(isFiniteNum);
    var tokVals = activeCases.map(function (c) { return c.input_tokens ? c.input_tokens.median : null; }).filter(isFiniteNum);

    addKpiCard(
      grid,
      "Pass Rate",
      fmtPct(report.pass_rate),
      report.passed_cases + " passed, " + report.failed_cases + " failed, " + report.skipped_cases + " skipped"
    );
    addKpiCard(
      grid,
      "pass@k / pass^k",
      fmtNum(mean(passAtKVals), 3) + " / " + fmtNum(mean(passPowKVals), 3),
      "mean pass@1=" + fmtNum(mean(passAt1Vals), 3) + " across " + activeCases.length + " cases"
    );
    addKpiCard(
      grid,
      "Median Latency & Tokens",
      fmtNum(median(latVals), 1) + " ms",
      "median input_tokens=" + fmtNum(median(tokVals), 0)
    );
    addKpiCard(
      grid,
      "Errors & Limits",
      report.error_count + " err / " + report.max_requests_count + " max_req",
      "cancelled=" + report.cancelled_count + ", tool_errors=" + report.tool_error_count
    );
    return grid;
  }

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function median(arr) {
    if (!arr || arr.length === 0) {
      return null;
    }
    var sorted = arr.slice().sort(function (a, b) { return a - b; });
    var mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
  }

  function mean(arr) {
    if (!arr || arr.length === 0) {
      return null;
    }
    var sum = arr.reduce(function (acc, item) { return acc + item; }, 0);
    return sum / arr.length;
  }

  function getSpanDeltaSummary(span) {
    var attrs = span.attributes || {};
    if (span.operation === "context") {
      var beforeCtx = attrs.before_estimated_tokens;
      var afterCtx = attrs.after_estimated_tokens;
      var newPruned = isFiniteNum(attrs.newly_pruned_count) ? attrs.newly_pruned_count : 0;
      var replayed = isFiniteNum(attrs.replayed_pruned_count) ? attrs.replayed_pruned_count : 0;
      if (isFiniteNum(beforeCtx) && isFiniteNum(afterCtx)) {
        if (afterCtx !== beforeCtx) {
          var text = "ctx " + fmtTok(beforeCtx) + " -> " + fmtTok(afterCtx) +
            " (" + fmtSignedTok(afterCtx - beforeCtx) + ")";
          if (newPruned > 0) { text += " | pruned +" + newPruned; }
          return { text: text, cls: afterCtx < beforeCtx ? "delta-down" : "delta-up" };
        }
        if (replayed > 0) {
          return { text: "ctx " + fmtTok(afterCtx) + " | replayed " + replayed, cls: "delta-down" };
        }
        if (isFiniteNum(attrs.high_watermark_tokens)) {
          return { text: "ctx " + fmtTok(afterCtx) + " / hw " + fmtTok(attrs.high_watermark_tokens), cls: "" };
        }
        return { text: "ctx " + fmtTok(afterCtx), cls: "" };
      }
      if (span.context_budget) {
        var prunedCnt = span.context_budget.pruned_tool_result_count || 0;
        return {
          text: "ctx " + fmtTok(span.context_budget.estimated_input_tokens) +
            (prunedCnt > 0 ? " | pruned " + prunedCnt : ""),
          cls: prunedCnt > 0 ? "delta-down" : ""
        };
      }
      return null;
    }
    if (span.operation === "chat") {
      var parts = [];
      if (isFiniteNum(span.input_tokens) || isFiniteNum(span.output_tokens)) {
        parts.push("tok " + (isFiniteNum(span.input_tokens) ? span.input_tokens : "-") +
          "/" + (isFiniteNum(span.output_tokens) ? span.output_tokens : "-"));
      }
      if (isFiniteNum(attrs.before_estimated_tokens) && isFiniteNum(attrs.after_estimated_tokens)) {
        var dTok = attrs.after_estimated_tokens - attrs.before_estimated_tokens;
        parts.push("ctx " + fmtTok(attrs.before_estimated_tokens) + " -> " +
          fmtTok(attrs.after_estimated_tokens) + " (" + fmtSignedTok(dTok) + ")");
      } else if (span.context_budget) {
        parts.push("est " + fmtTok(span.context_budget.estimated_input_tokens));
      }
      return parts.length > 0 ? { text: parts.join(" | "), cls: "" } : null;
    }
    if (span.operation === "execute_tool") {
      if (attrs.skipped) {
        return {
          text: "skipped (" + fmtTok(attrs.result_chars || 0) + " ch)",
          cls: "delta-warn"
        };
      }
      if (isFiniteNum(attrs.delta_estimated_tokens) && isFiniteNum(attrs.result_chars)) {
        return {
          text: fmtSignedTok(attrs.delta_estimated_tokens) + " tok (+" + fmtTok(attrs.result_chars) + " ch)",
          cls: attrs.delta_estimated_tokens > 0 ? "delta-up" : ""
        };
      }
      if (span.tool_is_error) {
        return { text: "tool_error", cls: "delta-warn" };
      }
      return null;
    }
    if (span.operation === "persistence" || span.operation === "user_persistence") {
      var kind = attrs.persistence_kind || span.operation;
      var cnt = isFiniteNum(attrs.saved_count) ? attrs.saved_count : 0;
      return {
        text: kind + (cnt > 0 ? " (" + cnt + ")" : ""),
        cls: kind === "tool_result_pruned" ? "delta-down" : ""
      };
    }
    return null;
  }

  function buildSpanStateBanner(span) {
    var attrs = span.attributes || {};
    var lines = [];
    if (span.operation === "context" && isFiniteNum(attrs.before_estimated_tokens) && isFiniteNum(attrs.after_estimated_tokens)) {
      var deltaCtx = attrs.after_estimated_tokens - attrs.before_estimated_tokens;
      var line = "Context Transition: " + attrs.before_estimated_tokens + " -> " +
        attrs.after_estimated_tokens + " tokens (" + (deltaCtx >= 0 ? "+" : "") + deltaCtx + ")";
      if (isFiniteNum(attrs.raw_estimated_tokens) && attrs.raw_estimated_tokens !== attrs.before_estimated_tokens) {
        line += " | raw=" + attrs.raw_estimated_tokens;
      }
      lines.push(line);
      var meta = [];
      if (isFiniteNum(attrs.effective_trigger_tokens)) {
        meta.push("trigger=" + attrs.effective_trigger_tokens + (attrs.trigger_source ? " (" + attrs.trigger_source + ")" : ""));
      }
      if (isFiniteNum(attrs.low_watermark_tokens) && isFiniteNum(attrs.high_watermark_tokens)) {
        meta.push("watermark=" + attrs.low_watermark_tokens + ".." + attrs.high_watermark_tokens);
      }
      if (isFiniteNum(attrs.replayed_pruned_count) || isFiniteNum(attrs.newly_pruned_count)) {
        meta.push("pruned: replayed=" + (attrs.replayed_pruned_count || 0) +
          ", new=" + (attrs.newly_pruned_count || 0) +
          (isFiniteNum(attrs.newly_pruned_chars) && attrs.newly_pruned_chars > 0 ? " (-" + attrs.newly_pruned_chars + " chars)" : ""));
      }
      if (meta.length > 0) { lines.push(meta.join(" | ")); }
    } else if (span.operation === "chat") {
      var chatParts = [];
      if (isFiniteNum(span.input_tokens) || isFiniteNum(span.output_tokens)) {
        chatParts.push("Provider Usage: in=" + (isFiniteNum(span.input_tokens) ? span.input_tokens : "-") +
          ", out=" + (isFiniteNum(span.output_tokens) ? span.output_tokens : "-"));
      }
      if (isFiniteNum(attrs.before_estimated_tokens) && isFiniteNum(attrs.after_estimated_tokens)) {
        var dChat = attrs.after_estimated_tokens - attrs.before_estimated_tokens;
        chatParts.push("After Reply Ctx: " + attrs.before_estimated_tokens + " -> " +
          attrs.after_estimated_tokens + " (" + (dChat >= 0 ? "+" : "") + dChat + " tok, +" +
          (attrs.history_delta_chars || 0) + " ch)");
      }
      if (chatParts.length > 0) { lines.push(chatParts.join(" | ")); }
    } else if (span.operation === "execute_tool" && isFiniteNum(attrs.result_chars)) {
      var toolLine = "Tool Output: " + attrs.result_chars + " chars";
      if (isFiniteNum(attrs.before_estimated_tokens) && isFiniteNum(attrs.after_estimated_tokens)) {
        var dTool = attrs.after_estimated_tokens - attrs.before_estimated_tokens;
        toolLine += " | Ctx: " + attrs.before_estimated_tokens + " -> " +
          attrs.after_estimated_tokens + " (" + (dTool >= 0 ? "+" : "") + dTool + " tok)";
      }
      lines.push(toolLine);
    }
    if (lines.length === 0) {
      return null;
    }
    return el("div", "state-banner", lines.join("\\n"));
  }

  function renderCompositionBar(budget) {
    if (!budget) {
      return null;
    }
    var inst = Number(budget.instructions_chars || 0);
    var tools = Number(budget.tool_definitions_chars || 0);
    var hist = Number(budget.history_chars || 0);
    var total = Math.max(1, inst + tools + hist);
    var instPct = (inst / total) * 100;
    var toolsPct = (tools / total) * 100;
    var histPct = (hist / total) * 100;

    var wrap = el("div", "comp-bar-wrap");
    var bar = el("div", "comp-bar");
    if (inst > 0) {
      var s1 = el("div", "comp-seg comp-seg-inst");
      s1.style.width = instPct.toFixed(1) + "%";
      s1.title = "Instructions: " + inst + " chars";
      bar.appendChild(s1);
    }
    if (tools > 0) {
      var s2 = el("div", "comp-seg comp-seg-tools");
      s2.style.width = toolsPct.toFixed(1) + "%";
      s2.title = "Tool Definitions: " + tools + " chars";
      bar.appendChild(s2);
    }
    if (hist > 0) {
      var s3 = el("div", "comp-seg comp-seg-hist");
      s3.style.width = histPct.toFixed(1) + "%";
      s3.title = "History: " + hist + " chars";
      bar.appendChild(s3);
    }
    wrap.appendChild(bar);
    var memNote = budget.memory_chars > 0 ? ", mem " + budget.memory_chars + " ch" : "";
    wrap.appendChild(el("div", "comp-legend",
      "Composition (" + total + " chars): Instructions " + instPct.toFixed(0) + "% (" + inst + " ch" + memNote + ")" +
      " | Tools " + toolsPct.toFixed(0) + "% (" + tools + " ch)" +
      " | History " + histPct.toFixed(0) + "% (" + hist + " ch)"
    ));
    return wrap;
  }

  function buildContextTrajectory(traceRecords) {
    var sorted = (traceRecords || []).slice().sort(function (a, b) {
      return (a.round_index || 0) - (b.round_index || 0);
    });
    var points = [];
    var highWm = null;
    var lowWm = null;
    sorted.forEach(function (rec) {
      var rIdx = rec.round_index || 1;
      var spans = (rec.trace.spans || []).slice().sort(function (a, b) {
        return a.sequence - b.sequence;
      });
      var lastChat = null;
      spans.forEach(function (sp) {
        var attrs = sp.attributes || {};
        if (sp.operation === "context") {
          if (isFiniteNum(attrs.high_watermark_tokens)) { highWm = attrs.high_watermark_tokens; }
          if (isFiniteNum(attrs.low_watermark_tokens)) { lowWm = attrs.low_watermark_tokens; }
          if (isFiniteNum(attrs.before_estimated_tokens) && isFiniteNum(attrs.after_estimated_tokens) &&
              attrs.after_estimated_tokens !== attrs.before_estimated_tokens) {
            points.push({
              label: "R" + rIdx + " pre-prune",
              est: attrs.before_estimated_tokens,
              real: null,
              kind: "pre_prune",
              prunedCount: 0,
              delta: 0
            });
            points.push({
              label: "R" + rIdx + " pruned",
              est: attrs.after_estimated_tokens,
              real: null,
              kind: "pruned",
              prunedCount: attrs.newly_pruned_count || 0,
              delta: attrs.after_estimated_tokens - attrs.before_estimated_tokens
            });
          } else if (sp.context_budget) {
            points.push({
              label: "R" + rIdx + " ctx",
              est: sp.context_budget.estimated_input_tokens,
              real: null,
              kind: "context",
              prunedCount: 0,
              delta: 0
            });
          }
        } else if (sp.operation === "chat") {
          lastChat = sp;
          var estChat = sp.context_budget ? sp.context_budget.estimated_input_tokens : null;
          if (isFiniteNum(estChat) || isFiniteNum(sp.input_tokens)) {
            points.push({
              label: "R" + rIdx + ".c" + (sp.round_number || 1),
              est: estChat,
              real: isFiniteNum(sp.input_tokens) ? sp.input_tokens : null,
              outTok: isFiniteNum(sp.output_tokens) ? sp.output_tokens : null,
              kind: "chat",
              prunedCount: 0,
              delta: 0
            });
          }
        } else if (sp.operation === "execute_tool") {
          if (isFiniteNum(attrs.after_estimated_tokens)) {
            points.push({
              label: "R" + rIdx + " " + (sp.tool_name || "tool"),
              est: attrs.after_estimated_tokens,
              real: null,
              kind: "tool",
              prunedCount: 0,
              delta: isFiniteNum(attrs.delta_estimated_tokens) ? attrs.delta_estimated_tokens : 0
            });
          }
        }
      });
      if (lastChat && lastChat.attributes &&
          isFiniteNum(lastChat.attributes.after_estimated_tokens) &&
          isFiniteNum(lastChat.attributes.history_delta_tokens) &&
          lastChat.attributes.history_delta_tokens !== 0) {
        points.push({
          label: "R" + rIdx + " end",
          est: lastChat.attributes.after_estimated_tokens,
          real: null,
          kind: "chat_end",
          prunedCount: 0,
          delta: lastChat.attributes.history_delta_tokens
        });
      }
    });
    return { points: points, highWm: highWm, lowWm: lowWm };
  }

  function renderContextChart(traceRecords, titleLabel) {
    var traj = buildContextTrajectory(traceRecords);
    var points = traj.points;
    if (points.length < 2) {
      return null;
    }
    var panel = el("div", "chart-panel");
    var hdr = el("div", "chart-header");
    hdr.appendChild(el("span", "", titleLabel || "Context Window Trajectory (tokens)"));
    var statsParts = [points.length + " checkpoints"];
    if (isFiniteNum(traj.highWm) && isFiniteNum(traj.lowWm)) {
      statsParts.push("watermark=" + fmtTok(traj.lowWm) + ".." + fmtTok(traj.highWm));
    }
    hdr.appendChild(el("span", "mono", statsParts.join(" | ")));
    panel.appendChild(hdr);

    var wrap = el("div", "chart-wrap");
    var canvas = el("canvas", "chart-canvas");
    var tooltip = el("div", "chart-tooltip hidden");
    wrap.appendChild(canvas);
    wrap.appendChild(tooltip);
    panel.appendChild(wrap);

    var legend = el("div", "chart-legend");
    [
      ["#58a6ff", "Estimated ctx tokens"],
      ["#a371f7", "Provider input_tokens"],
      ["#2dd4bf", "Pruned drop"],
      ["#d29922", "High/Low watermark"]
    ].forEach(function (spec) {
      var item = el("span", "legend-item");
      var sw = el("span", "legend-swatch");
      sw.style.background = spec[0];
      item.appendChild(sw);
      item.appendChild(document.createTextNode(spec[1]));
      legend.appendChild(item);
    });
    panel.appendChild(legend);

    var renderedCoords = [];
    function draw() {
      var rect = wrap.getBoundingClientRect();
      var w = Math.max(320, Math.floor(rect.width || wrap.clientWidth || 640));
      var h = Math.max(180, Math.floor(rect.height || 210));
      var dpr = window.devicePixelRatio || 1;
      canvas.width = w * dpr;
      canvas.height = h * dpr;
      var ctx = canvas.getContext("2d");
      if (!ctx) { return; }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      var cs = getComputedStyle(document.documentElement);
      var mutedColor = cs.getPropertyValue("--muted").trim() || "#93a4b5";
      var borderColor = cs.getPropertyValue("--border").trim() || "#2e3b48";
      var infoColor = cs.getPropertyValue("--info").trim() || "#58a6ff";
      var purpleColor = cs.getPropertyValue("--purple").trim() || "#a371f7";
      var tealColor = cs.getPropertyValue("--teal").trim() || "#2dd4bf";
      var warnColor = cs.getPropertyValue("--warn").trim() || "#d29922";

      var padL = 54;
      var padR = 16;
      var padT = 16;
      var padB = 34;
      var plotW = Math.max(40, w - padL - padR);
      var plotH = Math.max(40, h - padT - padB);

      var maxY = 100;
      points.forEach(function (pt) {
        if (isFiniteNum(pt.est)) { maxY = Math.max(maxY, pt.est); }
        if (isFiniteNum(pt.real)) { maxY = Math.max(maxY, pt.real); }
      });
      if (isFiniteNum(traj.highWm)) { maxY = Math.max(maxY, traj.highWm * 1.05); }
      maxY = Math.ceil(maxY * 1.1);

      function xFor(idx) {
        if (points.length <= 1) { return padL + plotW / 2; }
        return padL + (idx / (points.length - 1)) * plotW;
      }
      function yFor(val) {
        return padT + plotH - (Math.max(0, val) / maxY) * plotH;
      }

      ctx.font = "11px ui-monospace, Menlo, Consolas, monospace";
      ctx.lineWidth = 1;
      for (var g = 0; g <= 4; g += 1) {
        var val = (maxY / 4) * g;
        var gy = yFor(val);
        ctx.strokeStyle = borderColor;
        ctx.beginPath();
        ctx.moveTo(padL, gy);
        ctx.lineTo(w - padR, gy);
        ctx.stroke();
        ctx.fillStyle = mutedColor;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(fmtTok(val), padL - 6, gy);
      }

      if (isFiniteNum(traj.highWm)) {
        var hy = yFor(traj.highWm);
        ctx.save();
        ctx.setLineDash([5, 4]);
        ctx.strokeStyle = warnColor;
        ctx.beginPath();
        ctx.moveTo(padL, hy);
        ctx.lineTo(w - padR, hy);
        ctx.stroke();
        ctx.fillStyle = warnColor;
        ctx.textAlign = "left";
        ctx.fillText("HW " + fmtTok(traj.highWm), padL + 4, Math.max(padT + 8, hy - 8));
        ctx.restore();
      }
      if (isFiniteNum(traj.lowWm)) {
        var ly = yFor(traj.lowWm);
        ctx.save();
        ctx.setLineDash([3, 4]);
        ctx.strokeStyle = tealColor;
        ctx.beginPath();
        ctx.moveTo(padL, ly);
        ctx.lineTo(w - padR, ly);
        ctx.stroke();
        ctx.fillStyle = tealColor;
        ctx.textAlign = "left";
        ctx.fillText("LW " + fmtTok(traj.lowWm), padL + 4, Math.min(padT + plotH - 8, ly + 9));
        ctx.restore();
      }

      // Estimated tokens line
      ctx.strokeStyle = infoColor;
      ctx.lineWidth = 2;
      ctx.beginPath();
      var startedEst = false;
      renderedCoords = [];
      points.forEach(function (pt, idx) {
        var px = xFor(idx);
        var py = isFiniteNum(pt.est) ? yFor(pt.est) : null;
        if (py !== null) {
          if (!startedEst) {
            ctx.moveTo(px, py);
            startedEst = true;
          } else {
            ctx.lineTo(px, py);
          }
        }
        renderedCoords.push({
          x: px,
          y: py !== null ? py : (isFiniteNum(pt.real) ? yFor(pt.real) : padT + plotH),
          pt: pt
        });
      });
      ctx.stroke();

      // Provider real input_tokens dashed overlay
      var realPts = [];
      points.forEach(function (pt, idx) {
        if (isFiniteNum(pt.real)) {
          realPts.push({ x: xFor(idx), y: yFor(pt.real), val: pt.real });
        }
      });
      if (realPts.length >= 2) {
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = purpleColor;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        realPts.forEach(function (rp, i) {
          if (i === 0) { ctx.moveTo(rp.x, rp.y); } else { ctx.lineTo(rp.x, rp.y); }
        });
        ctx.stroke();
        ctx.restore();
      }
      realPts.forEach(function (rp) {
        ctx.fillStyle = purpleColor;
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, 4, 0, Math.PI * 2);
        ctx.fill();
      });

      // Estimated checkpoint dots & X labels (collision-guarded)
      var labelStep = Math.max(1, Math.ceil(points.length / 8));
      var lastLabelRight = -Infinity;
      renderedCoords.forEach(function (rc, idx) {
        var pt = rc.pt;
        if (isFiniteNum(pt.est)) {
          ctx.fillStyle = pt.kind === "pruned" ? tealColor : infoColor;
          ctx.beginPath();
          ctx.arc(rc.x, rc.y, pt.kind === "pruned" ? 5 : 3.5, 0, Math.PI * 2);
          ctx.fill();
        }
        if (idx % labelStep === 0 || idx === points.length - 1 || pt.kind === "pruned") {
          var lw = ctx.measureText(pt.label).width;
          var cx = Math.max(padL + lw / 2, Math.min(w - padR - lw / 2, rc.x));
          var leftEdge = cx - lw / 2;
          if (leftEdge >= lastLabelRight + 8) {
            ctx.fillStyle = mutedColor;
            ctx.textAlign = "center";
            ctx.textBaseline = "top";
            ctx.fillText(pt.label, cx, padT + plotH + 8);
            lastLabelRight = cx + lw / 2;
          }
        }
      });
    }

    canvas.addEventListener("mousemove", function (ev) {
      if (renderedCoords.length === 0) { return; }
      var rect = canvas.getBoundingClientRect();
      var mx = ev.clientX - rect.left;
      var best = null;
      var bestDist = Infinity;
      renderedCoords.forEach(function (rc) {
        var d = Math.abs(rc.x - mx);
        if (d < bestDist) {
          bestDist = d;
          best = rc;
        }
      });
      if (!best || bestDist > 42) {
        tooltip.classList.add("hidden");
        return;
      }
      var pt = best.pt;
      var lines = [pt.label];
      if (isFiniteNum(pt.est)) { lines.push("estimated_ctx: " + pt.est + " tok"); }
      if (isFiniteNum(pt.real)) {
        lines.push("provider_in: " + pt.real + " tok" + (isFiniteNum(pt.outTok) ? " (out: " + pt.outTok + ")" : ""));
      }
      if (isFiniteNum(pt.delta) && pt.delta !== 0) {
        lines.push("delta: " + (pt.delta > 0 ? "+" : "") + pt.delta + " tok");
      }
      if (pt.prunedCount > 0) {
        lines.push("newly_pruned: " + pt.prunedCount);
      }
      tooltip.textContent = lines.join("\\n");
      tooltip.classList.remove("hidden");
      var leftPx = Math.min(Math.max(8, best.x + 10), Math.max(8, rect.width - 210));
      var topPx = Math.max(6, Math.min(best.y - 12, Math.max(6, rect.height - 76)));
      tooltip.style.left = leftPx + "px";
      tooltip.style.top = topPx + "px";
    });
    canvas.addEventListener("mouseleave", function () {
      tooltip.classList.add("hidden");
    });

    if (typeof ResizeObserver === "function") {
      var ro = new ResizeObserver(function () { draw(); });
      ro.observe(wrap);
    } else {
      window.addEventListener("resize", draw);
    }
    requestAnimationFrame(draw);
    return panel;
  }

  function renderCheckBadges(checks) {
    if (!checks || checks.length === 0) {
      return null;
    }
    var ordered = checks.slice().sort(function (a, b) {
      if (Boolean(a.passed) === Boolean(b.passed)) { return 0; }
      return a.passed ? 1 : -1;
    });
    var wrap = el("div", "");
    var row = el("div", "check-badges");
    var failedDetails = [];
    ordered.forEach(function (chk) {
      var badge = el("span", "check-badge " + (chk.passed ? "ok" : "fail"),
        (chk.passed ? "[OK] " : "[FAIL] ") + chk.name);
      if (chk.detail) {
        badge.title = chk.detail;
      }
      row.appendChild(badge);
      if (!chk.passed && chk.detail) {
        failedDetails.push(chk.name + ": " + chk.detail);
      }
    });
    wrap.appendChild(row);
    if (failedDetails.length > 0) {
      wrap.appendChild(el("div", "check-detail-list", failedDetails.join("\\n")));
    }
    return wrap;
  }

  function resolveRoundSteps(rnd, matchedTrace) {
    if (rnd.steps && rnd.steps.length > 0) {
      return rnd.steps;
    }
    if (!matchedTrace || !matchedTrace.trace || !matchedTrace.trace.spans) {
      return [];
    }
    var chatSpans = matchedTrace.trace.spans.filter(function (sp) {
      return sp.operation === "chat";
    }).sort(function (a, b) {
      return a.sequence - b.sequence;
    });
    return chatSpans.map(function (sp, idx) {
      var pl = sp.payload || {};
      return {
        step_index: idx + 1,
        finish_reason: sp.finish_reason || null,
        reply: pl.reply_preview || "",
        tool_calls: pl.tool_calls_requested || [],
        input_tokens: sp.input_tokens,
        output_tokens: sp.output_tokens
      };
    });
  }

  function buildWaterfallId(runId, labelPrefix) {
    var safePrefix = labelPrefix ? labelPrefix.toLowerCase().replace(/[^a-z0-9]+/g, "-") + "-" : "";
    return "wf-" + safePrefix + runId;
  }

  function renderRoundCard(rnd, matchedTrace, wfPrefix) {
    var card = el("div", "round-item");
    var hdr = el("div", "round-hdr");
    var left = el("div", "round-meta");
    left.appendChild(el("strong", "", "Round #" + rnd.round_index));
    left.appendChild(createBadge(rnd.status + "/" + rnd.stop_reason, rnd.status === "ok" ? "ok" : (rnd.status === "cancelled" ? "cancelled" : "error")));
    if (rnd.tool_calls && rnd.tool_calls.length > 0) {
      left.appendChild(el("span", "meta-pill", "tools=[" + rnd.tool_calls.join(", ") + "]"));
    }
    hdr.appendChild(left);

    var right = el("div", "round-meta");
    var inTok = isFiniteNum(rnd.input_tokens) ? rnd.input_tokens : (matchedTrace ? matchedTrace.trace.input_tokens : null);
    var outTok = isFiniteNum(rnd.output_tokens) ? rnd.output_tokens : (matchedTrace ? matchedTrace.trace.output_tokens : null);
    if (isFiniteNum(inTok) || isFiniteNum(outTok)) {
      right.appendChild(el("span", "meta-pill", "tok=" + (inTok !== null ? inTok : "-") + "/" + (outTok !== null ? outTok : "-")));
    }
    if (isFiniteNum(rnd.peak_context_tokens)) {
      right.appendChild(el("span", "meta-pill", "peak_ctx=" + rnd.peak_context_tokens));
    }
    if (matchedTrace && matchedTrace.trace.context_budget && matchedTrace.trace.context_budget.pruned_tool_result_count > 0) {
      right.appendChild(el("span", "meta-pill", "pruned=" + matchedTrace.trace.context_budget.pruned_tool_result_count));
    }
    right.appendChild(el("span", "meta-pill", fmtNum(rnd.elapsed_ms, 1) + " ms"));
    if (matchedTrace) {
      var jumpBtn = el("button", "jump-btn", "Waterfall");
      jumpBtn.type = "button";
      var targetId = buildWaterfallId(rnd.run_id, wfPrefix);
      jumpBtn.addEventListener("click", function () {
        var targetEl = document.getElementById(targetId);
        if (targetEl) {
          targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
          targetEl.classList.add("wf-highlight");
          setTimeout(function () { targetEl.classList.remove("wf-highlight"); }, 1800);
        }
      });
      right.appendChild(jumpBtn);
    }
    hdr.appendChild(right);
    card.appendChild(hdr);

    card.appendChild(el("pre", "detail-pre", "Input: " + rnd.input));
    var steps = resolveRoundSteps(rnd, matchedTrace);
    if (steps.length > 1) {
      steps.forEach(function (st) {
        var stWrap = el("div", "round-step");
        var stMeta = ["Step #" + st.step_index + (st.finish_reason ? " [" + st.finish_reason + "]" : "")];
        if (st.tool_calls && st.tool_calls.length > 0) {
          stMeta.push("calls=[" + st.tool_calls.join(", ") + "]");
        }
        if (isFiniteNum(st.input_tokens) || isFiniteNum(st.output_tokens)) {
          stMeta.push("tok=" + (st.input_tokens !== null && st.input_tokens !== undefined ? st.input_tokens : "-") +
            "/" + (st.output_tokens !== null && st.output_tokens !== undefined ? st.output_tokens : "-"));
        }
        stWrap.appendChild(el("div", "round-step-hdr", stMeta.join(" | ")));
        stWrap.appendChild(el("pre", "detail-pre", st.reply || "<no text output>"));
        card.appendChild(stWrap);
      });
    } else {
      card.appendChild(el("pre", "detail-pre", "Reply: " + (rnd.reply || "<empty>")));
    }
    return card;
  }

  function renderWaterfall(traceRecord, labelPrefix) {
    var trace = traceRecord.trace;
    var box = el("div", "waterfall-box");
    box.id = buildWaterfallId(trace.run_id, labelPrefix);
    var hdr = el("div", "waterfall-header");
    var titleText = (labelPrefix ? labelPrefix + " | " : "") +
      "trial #" + traceRecord.repeat_index + " round #" + traceRecord.round_index +
      " | run_id=" + trace.run_id.slice(0, 12) +
      " | status=" + trace.status + " (" + trace.stop_reason + ")";
    hdr.appendChild(el("span", "", titleText));
    var prunedMeta = trace.context_budget && trace.context_budget.pruned_tool_result_count > 0
      ? " | pruned=" + trace.context_budget.pruned_tool_result_count
      : "";
    hdr.appendChild(el("span", "", fmtNum(trace.elapsed_ms, 1) + " ms | tok=" +
      (trace.input_tokens === null ? "-" : trace.input_tokens) + "/" +
      (trace.output_tokens === null ? "-" : trace.output_tokens) + prunedMeta));
    box.appendChild(hdr);

    var spans = (trace.spans || []).slice().sort(function (a, b) {
      return a.sequence - b.sequence;
    });
    var rootStartMs = Date.parse(trace.started_at);
    var totalMs = Math.max(trace.elapsed_ms || 0, 1);
    spans.forEach(function (sp) {
      var spEnd = Date.parse(sp.ended_at);
      if (!Number.isNaN(rootStartMs) && !Number.isNaN(spEnd)) {
        totalMs = Math.max(totalMs, spEnd - rootStartMs);
      }
      totalMs = Math.max(totalMs, sp.elapsed_ms || 0);
    });

    spans.forEach(function (span) {
      var row = el("div", "span-row");
      var label = el("div", "span-label", "#" + span.sequence + " " + span.name);
      var track = el("div", "span-track");
      var spStartMs = Date.parse(span.started_at);
      var offsetMs = (!Number.isNaN(rootStartMs) && !Number.isNaN(spStartMs))
        ? Math.max(0, spStartMs - rootStartMs)
        : 0;
      var durMs = Math.max(0, span.elapsed_ms || 0);
      var leftPct = Math.min(98, (offsetMs / totalMs) * 100);
      var widthPct = Math.max(1.5, Math.min(100 - leftPct, (durMs / totalMs) * 100));

      var barClass = "span-bar op-" + span.operation;
      if (span.status === "error") {
        barClass += " status-error";
      } else if (span.status === "cancelled") {
        barClass += " status-cancelled";
      }
      var bar = el("div", barClass);
      bar.style.left = leftPct.toFixed(2) + "%";
      bar.style.width = widthPct.toFixed(2) + "%";

      if (span.operation === "chat" && span.ttft_ms !== null && span.ttft_ms !== undefined && durMs > 0) {
        var ttftPct = Math.min(100, Math.max(0, (span.ttft_ms / durMs) * 100));
        var marker = el("div", "ttft-marker");
        marker.style.left = ttftPct.toFixed(2) + "%";
        marker.title = "TTFT: " + fmtNum(span.ttft_ms, 1) + " ms";
        bar.appendChild(marker);
      }
      track.appendChild(bar);

      var deltaInfo = getSpanDeltaSummary(span);
      var deltaEl = el("div", "span-delta" + (deltaInfo && deltaInfo.cls ? " " + deltaInfo.cls : ""),
        deltaInfo ? deltaInfo.text : "");
      if (deltaInfo) { deltaEl.title = deltaInfo.text; }

      var timeEl = el("div", "span-time", fmtNum(durMs, 1) + " ms");
      row.appendChild(label);
      row.appendChild(track);
      row.appendChild(deltaEl);
      row.appendChild(timeEl);

      var detail = el("div", "span-detail hidden");
      var metaParts = [
        "operation=" + span.operation,
        "status=" + span.status,
        "round=" + (span.round_number === null ? "-" : span.round_number),
        "span_id=" + span.span_id,
      ];
      if (span.error_type) { metaParts.push("error_type=" + span.error_type); }
      if (span.ttft_ms !== null && span.ttft_ms !== undefined) { metaParts.push("ttft_ms=" + fmtNum(span.ttft_ms, 1)); }
      if (span.model) { metaParts.push("model=" + span.model); }
      if (span.finish_reason) { metaParts.push("finish_reason=" + span.finish_reason); }
      if (span.input_tokens !== null && span.input_tokens !== undefined) { metaParts.push("input_tokens=" + span.input_tokens); }
      if (span.output_tokens !== null && span.output_tokens !== undefined) { metaParts.push("output_tokens=" + span.output_tokens); }
      if (span.tool_name) { metaParts.push("tool=" + span.tool_name + " (err=" + Boolean(span.tool_is_error) + ")"); }
      detail.appendChild(el("div", "mono", metaParts.join(" | ")));

      var stateBanner = buildSpanStateBanner(span);
      if (stateBanner) {
        detail.appendChild(stateBanner);
      }

      if (span.context_budget) {
        var compBar = renderCompositionBar(span.context_budget);
        if (compBar) { detail.appendChild(compBar); }
        detail.appendChild(el("div", "", "ContextBudget:"));
        detail.appendChild(el("pre", "detail-pre", JSON.stringify(span.context_budget, null, 2)));
      }
      if (span.payload) {
        detail.appendChild(el("div", "", "Redacted SpanPayload:"));
        detail.appendChild(el("pre", "detail-pre", JSON.stringify(span.payload, null, 2)));
      } else {
        detail.appendChild(el("div", "mono", "SpanPayload: Not captured (metadata-only)"));
      }
      if (span.attributes && Object.keys(span.attributes).length > 0) {
        detail.appendChild(el("div", "", "Attributes:"));
        detail.appendChild(el("pre", "detail-pre", JSON.stringify(span.attributes, null, 2)));
      }

      row.addEventListener("click", function () {
        detail.classList.toggle("hidden");
      });
      box.appendChild(row);
      box.appendChild(detail);
    });
    return box;
  }

  function renderDistributionTable(caseObj) {
    var table = el("table", "data-table");
    var thead = el("thead");
    var hr = el("tr");
    ["Metric", "Median", "Min", "Max", "Spread", "IQR"].forEach(function (h) {
      hr.appendChild(el("th", "", h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);

    var tbody = el("tbody");
    [
      ["elapsed_ms (trial sum)", caseObj.elapsed_ms, 1],
      ["ttft_ms (median)", caseObj.ttft_ms, 1],
      ["peak_context_tokens (single-req peak)", caseObj.peak_context_tokens, 0],
      ["input_tokens (trial sum)", caseObj.input_tokens, 0],
      ["output_tokens (trial sum)", caseObj.output_tokens, 0],
      ["round_count (trial sum)", caseObj.round_count, 1],
    ].forEach(function (rowSpec) {
      var stats = rowSpec[1];
      var digits = rowSpec[2];
      var tr = el("tr");
      tr.appendChild(el("td", "mono", rowSpec[0]));
      if (stats) {
        tr.appendChild(el("td", "mono", fmtNum(stats.median, digits)));
        tr.appendChild(el("td", "mono", fmtNum(stats.min, digits)));
        tr.appendChild(el("td", "mono", fmtNum(stats.max, digits)));
        tr.appendChild(el("td", "mono", fmtNum(stats.spread, digits)));
        tr.appendChild(el("td", "mono", stats.iqr === null ? "-" : fmtNum(stats.iqr, digits)));
      } else {
        for (var i = 0; i < 5; i += 1) {
          tr.appendChild(el("td", "mono", "-"));
        }
      }
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    return table;
  }

  function renderSideBySidePane(title, caseSummary, traceList) {
    var pane = el("div", "diff-pane");
    pane.appendChild(el("h3", "", title));
    if (!caseSummary && traceList.length === 0) {
      pane.appendChild(el("div", "empty-state", "No case data in this run."));
      return pane;
    }
    var traceByRunId = {};
    var tracesByRepeat = {};
    traceList.forEach(function (rec) {
      traceByRunId[rec.trace.run_id] = rec;
      var repKey = String(rec.repeat_index || 1);
      if (!Object.prototype.hasOwnProperty.call(tracesByRepeat, repKey)) {
        tracesByRepeat[repKey] = [];
      }
      tracesByRepeat[repKey].push(rec);
    });

    if (caseSummary) {
      pane.appendChild(el("div", "mono",
        "status=" + caseSummary.status +
        " | pass_rate=" + fmtPct(caseSummary.pass_rate) +
        " | tool_err=" + caseSummary.tool_error_count
      ));
      (caseSummary.trials || []).forEach(function (trial) {
        var card = el("div", "round-card");
        card.appendChild(el("div", "mono",
          "Trial #" + trial.repeat_index + " [" + trial.status + "] elapsed=" + fmtNum(trial.elapsed_ms, 1) + "ms"
        ));
        var chkBadges = renderCheckBadges(trial.checks);
        if (chkBadges) { card.appendChild(chkBadges); }
        var chart = renderContextChart(
          tracesByRepeat[String(trial.repeat_index)] || [],
          title + " Trial #" + trial.repeat_index + " Context Trajectory"
        );
        if (chart) { card.appendChild(chart); }
        (trial.rounds || []).forEach(function (rnd) {
          card.appendChild(renderRoundCard(rnd, traceByRunId[rnd.run_id] || null, title));
        });
        pane.appendChild(card);
      });
    }
    traceList.forEach(function (rec) {
      pane.appendChild(renderWaterfall(rec, title));
    });
    return pane;
  }

  function groupTracesByCase(traceRecords) {
    var map = {};
    (traceRecords || []).forEach(function (rec) {
      if (!Object.prototype.hasOwnProperty.call(map, rec.case_id)) {
        map[rec.case_id] = [];
      }
      map[rec.case_id].push(rec);
    });
    return map;
  }

  function groupCasesById(caseList) {
    var map = {};
    (caseList || []).forEach(function (item) {
      map[item.case_id] = item;
    });
    return map;
  }

  function caseMatchesFilter(item) {
    if (searchQuery) {
      var hay = (item.case_id + " " + item.suite + " " + (item.description || "")).toLowerCase();
      if (hay.indexOf(searchQuery) === -1) {
        return false;
      }
    }
    if (activeFilter === "all") {
      return true;
    }
    if (data.kind === "diff") {
      if (activeFilter === "failed") {
        return item.after_status === "failed" || item.before_status === "failed";
      }
      return item.classification === activeFilter;
    }
    if (activeFilter === "failed") {
      return item.status === "failed";
    }
    return false;
  }

  function renderCaseCards(container) {
    clearNode(container);
    if (data.kind === "diff") {
      var diff = data.diff;
      var beforeMap = groupTracesByCase(data.before_traces);
      var afterMap = groupTracesByCase(data.after_traces);
      var beforeCaseMap = groupCasesById(data.before_cases);
      var afterCaseMap = groupCasesById(data.after_cases);
      var visible = diff.cases.filter(caseMatchesFilter);
      if (visible.length === 0) {
        container.appendChild(el("div", "empty-state", "No cases match current filter."));
        return;
      }
      visible.forEach(function (c) {
        var details = el("details", "case-card");
        if (c.classification === "regressed" || c.after_status === "failed") {
          details.open = true;
        }
        var summary = el("summary");
        var left = el("div", "case-title-wrap");
        left.appendChild(el("span", "case-id", c.case_id));
        left.appendChild(createBadge(c.suite, "suite"));
        left.appendChild(createBadge(c.classification, c.classification));
        if (c.before_status) { left.appendChild(createBadge("before:" + c.before_status, c.before_status)); }
        if (c.after_status) { left.appendChild(createBadge("after:" + c.after_status, c.after_status)); }
        summary.appendChild(left);

        var right = el("div", "case-metrics-inline");
        right.appendChild(el("span", "", "pass=" + fmtDeltaPct(c.pass_rate_delta)));
        right.appendChild(el("span", "", "lat=" + fmtDeltaNum(c.elapsed_ms_delta, 1) + "ms"));
        right.appendChild(el("span", "", "in_tok=" + fmtDeltaNum(c.input_tokens_delta, 0)));
        right.appendChild(el("span", "", "tool_err=" + (c.tool_error_delta > 0 ? "+" : "") + c.tool_error_delta));
        summary.appendChild(right);
        details.appendChild(summary);

        var body = el("div", "case-body");
        if (c.reasons && c.reasons.length > 0) {
          body.appendChild(el("div", "mono", "Reasons: " + c.reasons.join("; ")));
        }
        var grid = el("div", "diff-grid");
        grid.appendChild(renderSideBySidePane(
          "Before",
          beforeCaseMap[c.case_id] || null,
          beforeMap[c.case_id] || []
        ));
        grid.appendChild(renderSideBySidePane(
          "After",
          afterCaseMap[c.case_id] || null,
          afterMap[c.case_id] || []
        ));
        body.appendChild(grid);
        details.appendChild(body);
        container.appendChild(details);
      });
      return;
    }

    var traceMap = groupTracesByCase(data.traces);
    var visibleCases = data.report.cases.filter(caseMatchesFilter);
    if (visibleCases.length === 0) {
      container.appendChild(el("div", "empty-state", "No cases match current filter."));
      return;
    }
    visibleCases.forEach(function (c) {
      var details = el("details", "case-card");
      if (c.status === "failed") {
        details.open = true;
      }
      var summary = el("summary");
      var left = el("div", "case-title-wrap");
      left.appendChild(el("span", "case-id", c.case_id));
      left.appendChild(createBadge(c.suite, "suite"));
      left.appendChild(createBadge(c.status, c.status));
      summary.appendChild(left);

      var right = el("div", "case-metrics-inline");
      right.appendChild(el("span", "", "pass=" + fmtPct(c.pass_rate) + " (" + c.passed_count + "/" + c.repeats + ")"));
      right.appendChild(el("span", "", "pass@1=" + fmtNum(c.pass_at_k["1"], 3)));
      right.appendChild(el("span", "", "pass@k=" + fmtNum(lookupK(c.pass_at_k, c.repeats), 3)));
      right.appendChild(el("span", "", "pass^k=" + fmtNum(lookupK(c.pass_pow_k, c.repeats), 3)));
      right.appendChild(el("span", "", "med=" + (c.elapsed_ms ? fmtNum(c.elapsed_ms.median, 1) + "ms" : "-")));
      summary.appendChild(right);
      details.appendChild(summary);

      var body = el("div", "case-body");
      body.appendChild(el("p", "case-desc", c.description));
      if (c.failed_checks && c.failed_checks.length > 0) {
        body.appendChild(el("div", "mono", "Failed checks: " + c.failed_checks.join(", ")));
      }
      body.appendChild(renderDistributionTable(c));

      var caseTraces = traceMap[c.case_id] || [];
      var caseTraceByRunId = {};
      var caseTracesByRepeat = {};
      caseTraces.forEach(function (rec) {
        caseTraceByRunId[rec.trace.run_id] = rec;
        var repKey = String(rec.repeat_index || 1);
        if (!Object.prototype.hasOwnProperty.call(caseTracesByRepeat, repKey)) {
          caseTracesByRepeat[repKey] = [];
        }
        caseTracesByRepeat[repKey].push(rec);
      });

      if (c.trials && c.trials.length > 0) {
        body.appendChild(el("h3", "", "Trials & Rounds"));
        c.trials.forEach(function (trial) {
          var tCard = el("div", "round-card");
          tCard.appendChild(el("div", "mono",
            "Trial #" + trial.repeat_index + " [" + trial.status + "]" +
            " elapsed=" + fmtNum(trial.elapsed_ms, 1) + "ms" +
            " rounds=" + trial.round_count +
            " tool_calls=" + trial.tool_call_count +
            " tool_errors=" + trial.tool_error_count +
            (isFiniteNum(trial.peak_context_tokens) ? " peak_ctx=" + trial.peak_context_tokens : "") +
            (isFiniteNum(trial.input_tokens) ? " in_tok=" + trial.input_tokens : "") +
            (trial.error ? " error=" + trial.error : "")
          ));
          var chkBadges = renderCheckBadges(trial.checks);
          if (chkBadges) { tCard.appendChild(chkBadges); }
          var chart = renderContextChart(
            caseTracesByRepeat[String(trial.repeat_index)] || [],
            "Trial #" + trial.repeat_index + " Context Window Trajectory (tokens)"
          );
          if (chart) { tCard.appendChild(chart); }
          (trial.rounds || []).forEach(function (rnd) {
            tCard.appendChild(renderRoundCard(rnd, caseTraceByRunId[rnd.run_id] || null, ""));
          });
          body.appendChild(tCard);
        });
      }

      if (caseTraces.length > 0) {
        body.appendChild(el("h3", "", "Span Waterfall"));
        caseTraces.forEach(function (rec) {
          body.appendChild(renderWaterfall(rec, ""));
        });
      }
      details.appendChild(body);
      container.appendChild(details);
    });
  }

  function renderChecklist() {
    var panel = el("section", "checklist-panel");
    var header = el("div", "toolbar");
    header.appendChild(el("h2", "", "Human Review Checklist"));
    var copyBtn = el("button", "action-btn", "Copy as Markdown");
    copyBtn.type = "button";
    var statusSpan = el("span", "mono", "");
    var controls = el("div", "tabs");
    controls.appendChild(copyBtn);
    controls.appendChild(statusSpan);
    header.appendChild(controls);
    panel.appendChild(header);

    var listWrap = el("div", "");
    var items = data.checklist || [];
    var rowRefs = [];
    items.forEach(function (item) {
      var row = el("div", "checklist-item");
      var cb = document.createElement("input");
      cb.type = "checkbox";
      var label = el("label", "", "[" + item.case_id + "] " + item.prompt);
      var note = document.createElement("input");
      note.type = "text";
      note.className = "checklist-note";
      note.placeholder = "Optional review note...";
      row.appendChild(cb);
      row.appendChild(label);
      row.appendChild(note);
      listWrap.appendChild(row);
      rowRefs.push({ cb: cb, item: item, note: note });
    });
    panel.appendChild(listWrap);

    copyBtn.addEventListener("click", function () {
      var md = rowRefs.map(function (ref) {
        var mark = ref.cb.checked ? "x" : " ";
        var extra = ref.note.value.trim() ? " -- " + ref.note.value.trim() : "";
        return "- [" + mark + "] [" + ref.item.case_id + "] " + ref.item.prompt + extra;
      }).join("\\n");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(md).then(function () {
          statusSpan.textContent = "Copied Markdown!";
        }, function () {
          statusSpan.textContent = "Clipboard blocked; see preview below.";
        });
      } else {
        var ta = document.createElement("textarea");
        ta.value = md;
        panel.appendChild(ta);
        ta.select();
        try {
          document.execCommand("copy");
          statusSpan.textContent = "Copied Markdown!";
        } catch (_err) {
          statusSpan.textContent = "Copy manually from box.";
        }
      }
    });
    return panel;
  }

  function renderGlossary() {
    var footer = el("footer", "glossary-panel");
    footer.appendChild(el("h2", "", "Abbreviations & Glossary"));
    var grid = el("div", "glossary-grid");
    [
      ["tok", "token(s)，词元数；tok=in/out 表示真实输入/输出 token"],
      ["in_tok / out_tok", "provider 返回的输入/输出 token 总量（Metric 表为整次 Trial 累加值）"],
      ["ctx", "context window，上下文窗口占用（单位 token）"],
      ["est", "estimated，本地估算 token（ASCII 1/4 tok，非 ASCII 1 tok）"],
      ["peak_ctx", "single-req peak，单次请求发往模型的上下文估算 token 峰值（不跨轮累加）"],
      ["ch / chars", "character(s)，字符数（如 +12.0k ch 表示新增约 12,000 字符）"],
      ["mem", "RoleMemory，注入系统指令的角色记忆字符数"],
      ["HW / LW", "High Watermark / Low Watermark，历史裁剪触发高水位 / 回收目标低水位"],
      ["TTFT", "Time To First Token，首字延迟（单位 ms，图中以白线标在 chat 条上）"],
      ["med / Spread / IQR", "中位数 / 极差（Max - Min）/ 四分位距（重复试验 N >= 4 时计算）"],
      ["pass@k / pass^k", "k 次试验至少成功 1 次的概率 / 连续 k 次全部成功的概率"],
      ["R1 / R1.c2", "第 1 轮用户输入（Round #1）/ 第 1 轮内的第 2 次模型请求（chat round）"],
      ["pruned / replayed", "已省略为占位符的历史工具结果条数 / 重启或续聊时从记录重放的已裁剪条数"],
      ["err / max_req / lat", "错误次数 / 触达单轮最大请求上限次数 / 耗时延迟（ms）"]
    ].forEach(function (pair) {
      var item = el("div", "glossary-item");
      item.appendChild(el("span", "glossary-term", pair[0]));
      item.appendChild(el("span", "glossary-desc", pair[1]));
      grid.appendChild(item);
    });
    footer.appendChild(grid);
    return footer;
  }

  function renderApp() {
    var container = el("div", "container");
    container.appendChild(renderHeader());
    container.appendChild(renderKpis());

    var casesContainer = el("section", "");
    var toolbar = el("div", "toolbar");
    var tabs = el("div", "tabs");
    var filterDefs = [
      ["all", "All"],
      ["improved", "Improved"],
      ["regressed", "Regressed"],
      ["unchanged", "Unchanged"],
      ["failed", "Failed"],
    ];

    function countFor(key) {
      if (data.kind === "diff") {
        if (key === "all") { return data.diff.cases.length; }
        if (key === "failed") {
          return data.diff.cases.filter(function (c) {
            return c.after_status === "failed" || c.before_status === "failed";
          }).length;
        }
        return data.diff.cases.filter(function (c) { return c.classification === key; }).length;
      }
      if (key === "all") { return data.report.cases.length; }
      if (key === "failed") {
        return data.report.cases.filter(function (c) { return c.status === "failed"; }).length;
      }
      return 0;
    }

    var tabButtons = [];
    filterDefs.forEach(function (pair) {
      var btn = el("button", "tab-btn" + (pair[0] === activeFilter ? " active" : ""),
        pair[1] + " (" + countFor(pair[0]) + ")");
      btn.type = "button";
      btn.addEventListener("click", function () {
        activeFilter = pair[0];
        tabButtons.forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
        renderCaseCards(casesContainer);
      });
      tabButtons.push(btn);
      tabs.appendChild(btn);
    });
    toolbar.appendChild(tabs);

    var rightTools = el("div", "tabs");
    var search = document.createElement("input");
    search.type = "search";
    search.className = "search-input";
    search.placeholder = "Filter by case_id or suite...";
    search.addEventListener("input", function () {
      searchQuery = search.value.trim().toLowerCase();
      renderCaseCards(casesContainer);
    });
    var expandAll = el("button", "action-btn", "Expand All");
    expandAll.type = "button";
    expandAll.addEventListener("click", function () {
      casesContainer.querySelectorAll("details.case-card").forEach(function (d) { d.open = true; });
    });
    var collapseAll = el("button", "action-btn", "Collapse All");
    collapseAll.type = "button";
    collapseAll.addEventListener("click", function () {
      casesContainer.querySelectorAll("details.case-card").forEach(function (d) { d.open = false; });
    });
    rightTools.appendChild(search);
    rightTools.appendChild(expandAll);
    rightTools.appendChild(collapseAll);
    toolbar.appendChild(rightTools);

    container.appendChild(toolbar);
    renderCaseCards(casesContainer);
    container.appendChild(casesContainer);
    container.appendChild(renderChecklist());
    container.appendChild(renderGlossary());

    clearNode(root);
    root.appendChild(container);
  }

  renderApp();
}());
"""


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
            f"<style>{_HTML_STYLE}</style>",
            "</head>",
            "<body>",
            '<div id="app-root"></div>',
            f'<script id="eval-data" type="application/json">{embedded_json}</script>',
            f"<script>{_HTML_SCRIPT}</script>",
            "</body>",
            "</html>",
            "",
        ]
    )


def render_report_html(
    report: EvalReport,
    traces: Sequence[EvalTraceRecord],
) -> str:
    """渲染单次评估的零外部依赖单文件交互 HTML 报告。"""
    payload: dict[str, object] = {
        "kind": "report",
        "report": report.model_dump(mode="json"),
        "traces": _traces_payload(traces),
        "checklist": _extract_case_prompts_from_report(report),
        "trace_digests": [_trace_digest(rec.trace) for rec in traces],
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
    """读取目录内的 report.json 与 eval_traces.jsonl 并生成 summary.md 与 report.html。"""
    resolved = input_dir.resolve()
    report, traces = load_report_directory(resolved)
    summary_path = resolved / "summary.md"
    html_path = resolved / "report.html"
    atomic_write_text(summary_path, render_summary_markdown(report, traces))
    atomic_write_text(html_path, render_report_html(report, traces))
    return summary_path, html_path


def promote_directory(source: Path, destination: Path) -> tuple[Path, ...]:
    """将评估目录中的便携报告文件归档到空目标目录，并强制校验零 .sqlite3 文件。"""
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

    sqlite_files = list(dst_dir.rglob("*.sqlite3*"))
    if sqlite_files:
        for leftover in sqlite_files:
            leftover.unlink(missing_ok=True)
        raise RuntimeError(
            f"Forbidden SQLite artifact found in promoted directory: {sqlite_files}"
        )
    return tuple(copied)
