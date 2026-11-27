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
  grid-template-columns: 230px 1fr 84px;
  align-items: center;
  gap: 10px;
  padding: 4px 6px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 0.82rem;
}
.span-row:hover { background: var(--surface); }
.span-label {
  font-family: var(--mono);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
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

  function renderWaterfall(traceRecord, labelPrefix) {
    var trace = traceRecord.trace;
    var box = el("div", "waterfall-box");
    var hdr = el("div", "waterfall-header");
    var titleText = (labelPrefix ? labelPrefix + " | " : "") +
      "trial #" + traceRecord.repeat_index + " round #" + traceRecord.round_index +
      " | run_id=" + trace.run_id.slice(0, 12) +
      " | status=" + trace.status + " (" + trace.stop_reason + ")";
    hdr.appendChild(el("span", "", titleText));
    hdr.appendChild(el("span", "", fmtNum(trace.elapsed_ms, 1) + " ms | tok=" +
      (trace.input_tokens === null ? "-" : trace.input_tokens) + "/" +
      (trace.output_tokens === null ? "-" : trace.output_tokens)));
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

      var timeEl = el("div", "span-time", fmtNum(durMs, 1) + " ms");
      row.appendChild(label);
      row.appendChild(track);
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
      if (span.tool_name) { metaParts.push("tool=" + span.tool_name + " (err=" + Boolean(span.tool_is_error) + ")"); }
      detail.appendChild(el("div", "mono", metaParts.join(" | ")));

      if (span.context_budget) {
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
      ["elapsed_ms", caseObj.elapsed_ms, 1],
      ["input_tokens", caseObj.input_tokens, 0],
      ["output_tokens", caseObj.output_tokens, 0],
      ["round_count", caseObj.round_count, 1],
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
        (trial.rounds || []).forEach(function (rnd) {
          var rDiv = el("div", "", "");
          rDiv.style.marginTop = "6px";
          rDiv.appendChild(el("div", "mono",
            "Round #" + rnd.round_index + " (" + rnd.status + "/" + rnd.stop_reason + ")" +
            " tools=[" + (rnd.tool_calls || []).join(", ") + "]"
          ));
          rDiv.appendChild(el("pre", "detail-pre", "Reply: " + (rnd.reply || "<empty>")));
          card.appendChild(rDiv);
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
            (trial.error ? " error=" + trial.error : "")
          ));
          if (trial.checks && trial.checks.length > 0) {
            var chkLine = trial.checks.map(function (chk) {
              return (chk.passed ? "[OK] " : "[FAIL] ") + chk.name + (chk.detail ? "(" + chk.detail + ")" : "");
            }).join(" | ");
            tCard.appendChild(el("div", "mono", chkLine));
          }
          (trial.rounds || []).forEach(function (rnd) {
            tCard.appendChild(el("pre", "detail-pre",
              "Round #" + rnd.round_index + " [" + rnd.status + "/" + rnd.stop_reason + "]" +
              " tools=[" + (rnd.tool_calls || []).join(", ") + "]\\n" +
              "Input: " + rnd.input + "\\nReply: " + rnd.reply
            ));
          });
          body.appendChild(tCard);
        });
      }

      var caseTraces = traceMap[c.case_id] || [];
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
