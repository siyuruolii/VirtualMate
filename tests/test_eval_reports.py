from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtualmate.agent import (
    ChatPayload,
    ContextBudget,
    ExecuteToolPayload,
    InvokeAgentPayload,
    RunTrace,
    TraceSpan,
)
from virtualmate.evaluation.__main__ import main as cli_main
from virtualmate.evaluation.assertions import assert_context_budget
from virtualmate.evaluation.compare import (
    DECISION_TSV_HEADER,
    build_diff_report,
    compare_reports,
)
from virtualmate.evaluation.models import (
    CaseSummary,
    CheckResult,
    DiffReport,
    DistributionStats,
    EvalChatStep,
    EvalReport,
    EvalRoundRecord,
    EvalTraceRecord,
    RunMeta,
    TrialResult,
)
from virtualmate.evaluation.render import (
    OPTIONAL_PORTABLE_FILES,
    PORTABLE_REPORT_FILES,
    atomic_write_text,
    promote_directory,
    render_diff_html,
    render_directory,
    render_report_html,
    render_summary_markdown,
)
from virtualmate.evaluation.runner import _summarize_case
from virtualmate.evaluation.session import (
    EvalCase,
    extract_peak_context_tokens,
    extract_run_ttft_ms,
)


def _make_budget(history_count: int = 1) -> ContextBudget:
    return ContextBudget(
        instructions_chars=120,
        memory_count=1,
        memory_chars=24,
        history_message_count=history_count,
        history_chars=40 * history_count,
        tool_definition_count=2,
        tool_definitions_chars=180,
        total_input_chars=300 + 40 * history_count,
        estimated_input_tokens=75 + 10 * history_count,
    )


def _make_trace(
    *,
    run_id: str,
    status: str = "ok",
    stop_reason: str = "completed",
    elapsed_ms: float = 220.0,
    input_tokens: int = 120,
    output_tokens: int = 35,
    tool_error_count: int = 0,
    reply_text: str = "Normal reply",
    tool_args: dict[str, object] | None = None,
) -> RunTrace:
    root_id = f"{run_id[:8]}00000001"
    ctx_id = f"{run_id[:8]}00000002"
    chat_id = f"{run_id[:8]}00000003"
    tool_id = f"{run_id[:8]}00000004"
    budget = _make_budget(2)
    spans = (
        TraceSpan(
            span_id=root_id,
            parent_span_id=None,
            sequence=0,
            operation="invoke_agent",
            name="invoke_agent",
            status=status,  # type: ignore[arg-type]
            started_at="2026-11-26T10:00:00.000000Z",
            ended_at="2026-11-26T10:00:00.220000Z",
            elapsed_ms=elapsed_ms,
            model="fixture",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            context_budget=budget,
            payload=InvokeAgentPayload(
                user_input_preview="Check schedule",
                final_reply_preview=reply_text,
            ),
        ),
        TraceSpan(
            span_id=ctx_id,
            parent_span_id=root_id,
            sequence=1,
            operation="context",
            name="context",
            status="ok",
            started_at="2026-11-26T10:00:00.005000Z",
            ended_at="2026-11-26T10:00:00.015000Z",
            elapsed_ms=10.0,
            context_budget=budget,
        ),
        TraceSpan(
            span_id=chat_id,
            parent_span_id=root_id,
            sequence=2,
            operation="chat",
            name="chat",
            status="ok",
            round_number=1,
            started_at="2026-11-26T10:00:00.020000Z",
            ended_at="2026-11-26T10:00:00.140000Z",
            elapsed_ms=120.0,
            ttft_ms=32.5,
            model="fixture",
            finish_reason="tool_calls",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            context_budget=budget,
            payload=ChatPayload(
                reply_preview=reply_text,
                tool_calls_requested=("read_file",),
            ),
        ),
        TraceSpan(
            span_id=tool_id,
            parent_span_id=root_id,
            sequence=3,
            operation="execute_tool",
            name="execute_tool:read_file",
            status="error" if tool_error_count > 0 else "ok",
            error_type="tool_error" if tool_error_count > 0 else None,
            round_number=1,
            started_at="2026-11-26T10:00:00.145000Z",
            ended_at="2026-11-26T10:00:00.200000Z",
            elapsed_ms=55.0,
            tool_name="read_file",
            tool_call_id="call-1",
            tool_is_error=tool_error_count > 0,
            payload=ExecuteToolPayload(
                tool_args=tool_args or {"path": "notes/schedule.txt"},  # type: ignore[arg-type]
                tool_result_summary="ok" if tool_error_count == 0 else "tool failed",
            ),
        ),
    )
    return RunTrace(
        run_id=run_id,
        trace_id=run_id,
        trigger="send",
        status=status,  # type: ignore[arg-type]
        stop_reason=stop_reason,  # type: ignore[arg-type]
        started_at="2026-11-26T10:00:00.000000Z",
        ended_at="2026-11-26T10:00:00.220000Z",
        elapsed_ms=elapsed_ms,
        model="fixture",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        round_count=1,
        tool_call_count=1,
        tool_error_count=tool_error_count,
        context_budget=budget,
        content_captured=True,
        spans=spans,
    )


def _make_case_summary(
    *,
    case_id: str,
    suite: str = "tool-loop",
    description: str = "Verify multi-round tool execution",
    status: str = "passed",
    passed_count: int = 2,
    repeats: int = 2,
    elapsed_median: float = 220.0,
    ttft_median: float | None = None,
    peak_context_median: float | None = None,
    input_tokens_median: float = 120.0,
    output_tokens_median: float = 35.0,
    cached_tokens_median: float | None = None,
    cache_hit_rate_median: float | None = None,
    tool_error_count: int = 0,
    error_count: int = 0,
    max_requests_count: int = 0,
    failed_checks: tuple[str, ...] = (),
    prompts: tuple[str, ...] = ("Check persona tone and tool answer accuracy.",),
    reply_text: str = "Normal reply",
    run_id: str = "a" * 32,
) -> CaseSummary:
    pass_rate = passed_count / repeats
    all_passed = passed_count == repeats
    return CaseSummary(
        case_id=case_id,
        suite=suite,
        description=description,
        status=status,  # type: ignore[arg-type]
        repeats=repeats,
        passed_count=passed_count,
        pass_rate=pass_rate,
        pass_at_k={"1": pass_rate, str(repeats): 1.0 if passed_count > 0 else 0.0},
        pass_pow_k={"1": pass_rate, str(repeats): pass_rate**repeats},
        all_passed=all_passed,
        elapsed_ms=DistributionStats(
            median=elapsed_median,
            min=elapsed_median - 10.0,
            max=elapsed_median + 10.0,
            spread=20.0,
        ),
        ttft_ms=(
            None
            if ttft_median is None
            else DistributionStats(
                median=ttft_median,
                min=ttft_median,
                max=ttft_median,
                spread=0.0,
            )
        ),
        peak_context_tokens=(
            None
            if peak_context_median is None
            else DistributionStats(
                median=peak_context_median,
                min=peak_context_median,
                max=peak_context_median,
                spread=0.0,
            )
        ),
        input_tokens=DistributionStats(
            median=input_tokens_median,
            min=input_tokens_median - 5.0,
            max=input_tokens_median + 5.0,
            spread=10.0,
        ),
        output_tokens=DistributionStats(
            median=output_tokens_median,
            min=output_tokens_median - 2.0,
            max=output_tokens_median + 2.0,
            spread=4.0,
        ),
        cached_tokens=(
            None
            if cached_tokens_median is None
            else DistributionStats(
                median=cached_tokens_median,
                min=cached_tokens_median,
                max=cached_tokens_median,
                spread=0.0,
            )
        ),
        cache_hit_rate=(
            None
            if cache_hit_rate_median is None
            else DistributionStats(
                median=cache_hit_rate_median,
                min=cache_hit_rate_median,
                max=cache_hit_rate_median,
                spread=0.0,
            )
        ),
        round_count=DistributionStats(median=1.0, min=1.0, max=1.0, spread=0.0),
        error_count=error_count,
        cancelled_count=0,
        max_requests_count=max_requests_count,
        tool_error_count=tool_error_count,
        failed_checks=failed_checks,
        human_review_prompts=prompts,
        trials=(
            TrialResult(
                case_id=case_id,
                suite=suite,
                repeat_index=1,
                status=status,  # type: ignore[arg-type]
                passed=(status == "passed"),
                checks=(
                    CheckResult(
                        name="ordered_tool_chain",
                        passed=(status == "passed"),
                        detail="checked",
                    ),
                ),
                elapsed_ms=elapsed_median,
                input_tokens=int(input_tokens_median),
                output_tokens=int(output_tokens_median),
                round_count=1,
                tool_call_count=1,
                tool_error_count=tool_error_count,
                error_count=error_count,
                max_requests_count=max_requests_count,
                run_ids=(run_id,),
                rounds=(
                    EvalRoundRecord(
                        round_index=1,
                        input="Check schedule",
                        reply=reply_text,
                        run_id=run_id,
                        status="ok" if error_count == 0 else "error",
                        stop_reason="completed",
                        tool_calls=("read_file",),
                        elapsed_ms=elapsed_median,
                        input_tokens=int(input_tokens_median),
                        output_tokens=int(output_tokens_median),
                    ),
                ),
            ),
        ),
    )


def _make_report(
    *,
    variant: str,
    cases: tuple[CaseSummary, ...],
) -> EvalReport:
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status == "failed")
    skipped = sum(1 for c in cases if c.status == "skipped")
    evaluated = passed + failed
    return EvalReport(
        meta=RunMeta(
            git_sha="abc123def456",
            git_dirty=False,
            variant=variant,
            suite="tool-loop",
            suite_versions={"tool-loop": "tool-loop/v1"},
            mode="fixture",
            requested_model="fixture",
            capture_content=True,
            repeats=2,
            recorded_at="2026-11-26T10:00:00.000000Z",
        ),
        human_review="not_applicable",
        total_cases=len(cases),
        passed_cases=passed,
        failed_cases=failed,
        skipped_cases=skipped,
        pass_rate=(passed / evaluated) if evaluated > 0 else 0.0,
        error_count=sum(c.error_count for c in cases),
        cancelled_count=sum(c.cancelled_count for c in cases),
        max_requests_count=sum(c.max_requests_count for c in cases),
        tool_error_count=sum(c.tool_error_count for c in cases),
        cases=cases,
    )


def _write_eval_dir(
    directory: Path,
    report: EvalReport,
    traces: tuple[EvalTraceRecord, ...],
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        directory / "run_meta.json", report.meta.model_dump_json(indent=2)
    )
    atomic_write_text(directory / "report.json", report.model_dump_json(indent=2))
    jsonl = "".join(item.model_dump_json() + "\n" for item in traces)
    atomic_write_text(directory / "eval_traces.jsonl", jsonl)


class EvalReportsTest(unittest.TestCase):
    def test_render_summary_markdown_fields_and_checklist(self) -> None:
        xss_prompt = (
            "Verify reply handles </script><img src=x onerror=alert(1)> safely."
        )
        case_ok = _make_case_summary(
            case_id="case-ok",
            prompts=(xss_prompt,),
        )
        case_fail = _make_case_summary(
            case_id="case-fail",
            status="failed",
            passed_count=0,
            failed_checks=("ordered_tool_chain",),
            error_count=1,
            max_requests_count=1,
            tool_error_count=2,
            prompts=(),
            run_id="b" * 32,
        )
        report = _make_report(variant="v1", cases=(case_ok, case_fail))
        traces = (
            EvalTraceRecord(
                suite="tool-loop",
                case_id="case-ok",
                repeat_index=1,
                round_index=1,
                variant="v1",
                git_sha="abc123def456",
                trace=_make_trace(run_id="a" * 32),
            ),
            EvalTraceRecord(
                suite="tool-loop",
                case_id="case-fail",
                repeat_index=1,
                round_index=1,
                variant="v1",
                git_sha="abc123def456",
                trace=_make_trace(run_id="b" * 32, status="error", tool_error_count=2),
            ),
        )

        md = render_summary_markdown(report, traces)
        for expected in (
            "tool-loop",
            "fixture",
            "abc123def456",
            "capture_content",
            "repeats",
            "recorded_at",
            "50.0%",
            "1 / 1 / 0 (2)",
            "case-ok",
            "case-fail",
            "ordered_tool_chain",
            "- [ ] [case-ok] " + xss_prompt,
        ):
            self.assertIn(expected, md)

    def test_html_security_zero_external_urls_and_xss_inert(self) -> None:
        xss_payload = "</script><img src=x onerror=alert(1)>"
        case = _make_case_summary(
            case_id="xss-case",
            description=f"Desc with {xss_payload}",
            prompts=(f"Prompt {xss_payload}",),
            reply_text=f"Reply {xss_payload}",
            run_id="c" * 32,
        )
        report = _make_report(variant="xss-test", cases=(case,))
        trace = EvalTraceRecord(
            suite="tool-loop",
            case_id="xss-case",
            repeat_index=1,
            round_index=1,
            variant="xss-test",
            git_sha="abc123def456",
            trace=_make_trace(
                run_id="c" * 32,
                reply_text=xss_payload,
                tool_args={"note": xss_payload},
            ),
        )
        html = render_report_html(report, (trace,))

        # Zero external URLs / CDN / dangerous HTML injection sinks
        lowered = html.lower()
        self.assertNotIn("http://", lowered)
        self.assertNotIn("https://", lowered)
        self.assertNotIn("<script src", lowered)
        self.assertNotIn("<link href", lowered)
        self.assertNotIn("innerhtml", lowered)
        self.assertIn("<style>", html)
        self.assertIn("textContent", html)

        # Raw XSS payload must never appear unescaped in HTML
        self.assertNotIn(xss_payload, html)
        self.assertNotIn("<img src=x", lowered)

        # Embedded JSON must still parse cleanly back to the exact original text
        match = re.search(
            r'<script id="eval-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        assert match is not None
        parsed = json.loads(match.group(1))
        self.assertEqual(parsed["kind"], "report")
        self.assertEqual(
            parsed["report"]["cases"][0]["description"], f"Desc with {xss_payload}"
        )
        self.assertEqual(
            parsed["traces"][0]["trace"]["spans"][0]["payload"]["final_reply_preview"],
            xss_payload,
        )

    def test_compare_reports_diff_html_and_decision_tsv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before_dir = root / "before"
            after_dir = root / "after"
            diff_dir = root / "diff"
            tsv_path = root / "ledger" / "decision.tsv"

            before_cases = (
                _make_case_summary(
                    case_id="improved-case",
                    status="failed",
                    passed_count=0,
                    run_id="1" * 32,
                ),
                _make_case_summary(
                    case_id="regressed-pass-to-fail",
                    status="passed",
                    passed_count=2,
                    run_id="2" * 32,
                ),
                _make_case_summary(
                    case_id="regressed-latency-and-tools",
                    status="passed",
                    passed_count=2,
                    elapsed_median=200.0,
                    input_tokens_median=100.0,
                    tool_error_count=0,
                    run_id="3" * 32,
                ),
                _make_case_summary(
                    case_id="unchanged-case",
                    status="passed",
                    passed_count=2,
                    elapsed_median=200.0,
                    run_id="4" * 32,
                ),
                _make_case_summary(
                    case_id="removed-case",
                    status="passed",
                    passed_count=2,
                    run_id="5" * 32,
                ),
            )
            after_cases = (
                _make_case_summary(
                    case_id="improved-case",
                    status="passed",
                    passed_count=2,
                    run_id="a" * 32,
                ),
                _make_case_summary(
                    case_id="regressed-pass-to-fail",
                    status="failed",
                    passed_count=0,
                    run_id="b" * 32,
                ),
                _make_case_summary(
                    case_id="regressed-latency-and-tools",
                    status="passed",
                    passed_count=2,
                    elapsed_median=900.0,
                    input_tokens_median=260.0,
                    tool_error_count=2,
                    run_id="c" * 32,
                ),
                _make_case_summary(
                    case_id="unchanged-case",
                    status="passed",
                    passed_count=2,
                    elapsed_median=210.0,
                    run_id="d" * 32,
                ),
                _make_case_summary(
                    case_id="added-case",
                    status="passed",
                    passed_count=2,
                    run_id="e" * 32,
                ),
            )

            before_report = _make_report(variant="base", cases=before_cases)
            after_report = _make_report(variant="cand", cases=after_cases)
            before_traces = tuple(
                EvalTraceRecord(
                    suite="tool-loop",
                    case_id=c.case_id,
                    repeat_index=1,
                    round_index=1,
                    variant="base",
                    git_sha="abc123def456",
                    trace=_make_trace(run_id=c.trials[0].run_ids[0]),
                )
                for c in before_cases
            )
            after_traces = tuple(
                EvalTraceRecord(
                    suite="tool-loop",
                    case_id=c.case_id,
                    repeat_index=1,
                    round_index=1,
                    variant="cand",
                    git_sha="abc123def456",
                    trace=_make_trace(
                        run_id=c.trials[0].run_ids[0],
                        tool_error_count=c.tool_error_count,
                        reply_text="</script><img src=x onerror=alert(1)>",
                    ),
                )
                for c in after_cases
            )
            _write_eval_dir(before_dir, before_report, before_traces)
            _write_eval_dir(after_dir, after_report, after_traces)

            diff = compare_reports(
                before_dir,
                after_dir,
                diff_dir,
                decision_tsv=tsv_path,
                hypothesis="Tighten prompt\twith tab\nand newline",
                change="Updated\ninstructions",
                verdict="reverted",
                note="Observed\tregressions",
            )
            self.assertEqual(diff.improved_count, 1)
            self.assertEqual(diff.regressed_count, 2)
            self.assertEqual(diff.unchanged_count, 1)
            self.assertEqual(diff.added_count, 1)
            self.assertEqual(diff.removed_count, 1)

            by_id = {item.case_id: item for item in diff.cases}
            self.assertEqual(by_id["improved-case"].classification, "improved")
            self.assertEqual(
                by_id["regressed-pass-to-fail"].classification, "regressed"
            )
            self.assertEqual(
                by_id["regressed-latency-and-tools"].classification, "regressed"
            )
            self.assertTrue(
                any(
                    "tool_error_count increased" in r
                    for r in by_id["regressed-latency-and-tools"].reasons
                )
            )
            self.assertTrue(
                any(
                    "latency regressed" in r
                    for r in by_id["regressed-latency-and-tools"].reasons
                )
            )
            self.assertEqual(by_id["unchanged-case"].classification, "unchanged")
            self.assertEqual(by_id["added-case"].classification, "added")
            self.assertEqual(by_id["removed-case"].classification, "removed")

            self.assertTrue((diff_dir / "diff.json").is_file())
            self.assertTrue((diff_dir / "diff.md").is_file())
            diff_html = (diff_dir / "diff.html").read_text(encoding="utf-8")
            self.assertNotIn("http://", diff_html.lower())
            self.assertNotIn("https://", diff_html.lower())
            self.assertNotIn("innerhtml", diff_html.lower())
            self.assertNotIn("</script><img", diff_html.lower())
            DiffReport.model_validate_json(
                (diff_dir / "diff.json").read_text(encoding="utf-8")
            )

            # Verify direct render_diff_html also stays safe
            direct_html = render_diff_html(diff, before_traces, after_traces)
            self.assertNotIn("http://", direct_html.lower())
            self.assertNotIn("innerhtml", direct_html.lower())

            # Append a second row and verify exact TSV header + 10 columns per row
            compare_reports(
                before_dir,
                after_dir,
                diff_dir,
                decision_tsv=tsv_path,
                hypothesis="Second check",
                change="No-op",
                verdict="kept",
                note="Second row",
            )
            tsv_lines = tsv_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(tsv_lines), 3)
            self.assertEqual(tsv_lines[0], DECISION_TSV_HEADER)
            for row in tsv_lines[1:]:
                self.assertEqual(len(row.split("\t")), 10)
            self.assertIn("Tighten prompt with tab and newline", tsv_lines[1])

    def test_promote_copies_only_portable_files_and_forbids_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "src-eval"
            dst = root / "promoted"

            case = _make_case_summary(case_id="c1")
            report = _make_report(variant="prom", cases=(case,))
            trace = EvalTraceRecord(
                suite="tool-loop",
                case_id="c1",
                repeat_index=1,
                round_index=1,
                variant="prom",
                git_sha="abc123def456",
                trace=_make_trace(run_id="a" * 32),
            )
            _write_eval_dir(src, report, (trace,))
            # Simulate runtime SQLite artifacts and checkpoints inside source work/state dirs
            sqlite_path = src / "work" / "c1" / "trial-1" / "traces.sqlite3"
            sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            sqlite_path.write_text("fake sqlite", encoding="utf-8")
            (src / "work" / "c1" / "trial-1" / "traces.sqlite3-wal").write_text(
                "wal", encoding="utf-8"
            )

            # summary.md and report.html absent in src -> promote renders them first
            copied = promote_directory(src, dst)
            self.assertEqual(len(copied), 4)
            self.assertEqual(
                sorted(p.name for p in dst.iterdir()),
                sorted(PORTABLE_REPORT_FILES),
            )
            self.assertEqual(list(dst.rglob("*.sqlite3*")), [])

            # Non-empty destination must fail
            with self.assertRaises(ValueError):
                promote_directory(src, dst)

            # render_directory also works standalone
            s_path, h_path = render_directory(src)
            self.assertTrue(s_path.is_file() and h_path.is_file())

    def test_cli_run_render_compare_promote_cp1252(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before_out = root / "before-run"
            after_out = root / "after-run"
            diff_out = root / "diff-out"
            promoted_out = root / "promoted-out"
            tsv_path = root / "decision.tsv"
            env = {**os.environ, "PYTHONIOENCODING": "cp1252"}

            def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-m", "virtualmate.evaluation", *args],
                    capture_output=True,
                    text=True,
                    encoding="cp1252",
                    env=env,
                    timeout=120,
                )

            run_before = _run_cli(
                [
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--cases",
                    "multi-round-tool-chain",
                    "--variant",
                    "base-v1",
                    "--output",
                    str(before_out),
                ]
            )
            self.assertEqual(
                run_before.returncode, 0, run_before.stdout + run_before.stderr
            )
            for name in PORTABLE_REPORT_FILES:
                self.assertTrue((before_out / name).is_file(), f"Missing {name}")

            # Delete summary.md/report.html and re-render via `render` subcommand
            (before_out / "summary.md").unlink()
            (before_out / "report.html").unlink()
            rerender = _run_cli(["render", "--input", str(before_out)])
            self.assertEqual(rerender.returncode, 0, rerender.stdout + rerender.stderr)
            self.assertTrue((before_out / "summary.md").is_file())
            self.assertTrue((before_out / "report.html").is_file())

            run_after = _run_cli(
                [
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--cases",
                    "multi-round-tool-chain",
                    "--variant",
                    "cand-v2",
                    "--output",
                    str(after_out),
                ]
            )
            self.assertEqual(
                run_after.returncode, 0, run_after.stdout + run_after.stderr
            )

            cmp_proc = _run_cli(
                [
                    "compare",
                    "--before",
                    str(before_out),
                    "--after",
                    str(after_out),
                    "--output",
                    str(diff_out),
                    "--decision-tsv",
                    str(tsv_path),
                    "--hypothesis",
                    "Baseline check",
                    "--change",
                    "None",
                    "--verdict",
                    "kept",
                    "--note",
                    "cp1252 smoke",
                ]
            )
            self.assertEqual(cmp_proc.returncode, 0, cmp_proc.stdout + cmp_proc.stderr)
            self.assertTrue((diff_out / "diff.json").is_file())
            self.assertTrue((diff_out / "diff.md").is_file())
            self.assertTrue((diff_out / "diff.html").is_file())
            self.assertTrue(tsv_path.is_file())

            prom_proc = _run_cli(
                ["promote", "--from", str(after_out), "--to", str(promoted_out)]
            )
            self.assertEqual(
                prom_proc.returncode, 0, prom_proc.stdout + prom_proc.stderr
            )
            promoted_names = {p.name for p in promoted_out.iterdir()}
            self.assertTrue(set(PORTABLE_REPORT_FILES).issubset(promoted_names))
            self.assertTrue(
                promoted_names.issubset(
                    set(PORTABLE_REPORT_FILES) | set(OPTIONAL_PORTABLE_FILES)
                )
            )
            self.assertEqual(list(promoted_out.rglob("*.sqlite3*")), [])

    def test_cli_run_returns_exit_code_1_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "failing"
            failed_case = _make_case_summary(
                case_id="fail-1",
                status="failed",
                passed_count=0,
                failed_checks=("check_x",),
            )
            failed_report = _make_report(variant="fail-v", cases=(failed_case,))
            trace = EvalTraceRecord(
                suite="tool-loop",
                case_id="fail-1",
                repeat_index=1,
                round_index=1,
                variant="fail-v",
                git_sha="abc123def456",
                trace=_make_trace(run_id="a" * 32, status="error"),
            )
            _write_eval_dir(out, failed_report, (trace,))
            with patch(
                "virtualmate.evaluation.__main__.run_evaluation",
                return_value=failed_report,
            ):
                code = cli_main(
                    [
                        "run",
                        "--suite",
                        "tool-loop",
                        "--mode",
                        "fixture",
                        "--output",
                        str(out),
                    ]
                )
            self.assertEqual(code, 1)
            self.assertTrue((out / "summary.md").is_file())
            self.assertTrue((out / "report.html").is_file())

    def test_ttft_and_context_budget_guardrails_and_compare_regression(self) -> None:
        base_trace = _make_trace(run_id="c" * 32)
        round2_budget = _make_budget(history_count=6)
        bloated_trace = base_trace.model_copy(
            update={
                "spans": (
                    *base_trace.spans,
                    TraceSpan(
                        span_id=f"{'c' * 8}00000005",
                        parent_span_id=base_trace.spans[0].span_id,
                        sequence=4,
                        operation="chat",
                        name="chat",
                        status="ok",
                        round_number=2,
                        started_at="2026-11-26T10:00:00.120000Z",
                        ended_at="2026-11-26T10:00:00.210000Z",
                        elapsed_ms=90.0,
                        ttft_ms=140.0,
                        model="fixture",
                        finish_reason="stop",
                        context_budget=round2_budget,
                    ),
                )
            }
        )

        self.assertEqual(extract_run_ttft_ms(bloated_trace), 86.25)
        self.assertEqual(extract_peak_context_tokens(bloated_trace), 135)
        assert_context_budget(
            bloated_trace,
            max_instructions_chars=120,
            max_tool_definitions_chars=180,
            max_total_input_chars=540,
            max_estimated_input_tokens=135,
        )
        with self.assertRaises(AssertionError):
            assert_context_budget(bloated_trace, max_estimated_input_tokens=120)
        with self.assertRaises(AssertionError):
            assert_context_budget(bloated_trace, max_instructions_chars=100)

        dummy_case = EvalCase(
            id="case-perf",
            suite="tool-loop",
            description="Perf guardrail check",
            run=lambda _s: None,
        )
        summary = _summarize_case(
            dummy_case,
            (
                TrialResult(
                    case_id="case-perf",
                    suite="tool-loop",
                    repeat_index=1,
                    status="passed",
                    passed=True,
                    ttft_ms=200.0,
                    peak_context_tokens=100,
                    elapsed_ms=400.0,
                ),
                TrialResult(
                    case_id="case-perf",
                    suite="tool-loop",
                    repeat_index=2,
                    status="passed",
                    passed=True,
                    ttft_ms=240.0,
                    peak_context_tokens=140,
                    elapsed_ms=440.0,
                ),
            ),
            2,
        )
        self.assertIsNotNone(summary.ttft_ms)
        self.assertIsNotNone(summary.peak_context_tokens)
        assert summary.ttft_ms is not None and summary.peak_context_tokens is not None
        self.assertEqual(summary.ttft_ms.median, 220.0)
        self.assertEqual(summary.peak_context_tokens.median, 120.0)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before_dir = root / "before"
            after_dir = root / "after"
            diff_dir = root / "diff"
            before_case = _make_case_summary(
                case_id="case-perf",
                ttft_median=200.0,
                peak_context_median=120.0,
            )
            after_case = _make_case_summary(
                case_id="case-perf",
                ttft_median=420.0,
                peak_context_median=210.0,
            )
            _write_eval_dir(
                before_dir,
                _make_report(variant="base", cases=(before_case,)),
                (),
            )
            _write_eval_dir(
                after_dir,
                _make_report(variant="cand", cases=(after_case,)),
                (),
            )

            diff = compare_reports(before_dir, after_dir, diff_dir)
            self.assertEqual(diff.regressed_count, 1)
            case_diff = diff.cases[0]
            self.assertEqual(case_diff.classification, "regressed")
            self.assertEqual(case_diff.ttft_ms_delta, 220.0)
            self.assertEqual(case_diff.peak_context_tokens_delta, 90.0)
            self.assertTrue(
                any("ttft regressed" in reason for reason in case_diff.reasons)
            )
            self.assertTrue(
                any(
                    "peak_context_tokens regressed" in reason
                    for reason in case_diff.reasons
                )
            )
            summary_md = render_summary_markdown(
                _make_report(variant="cand", cases=(after_case,)), ()
            )
            self.assertIn("ttft_ms (med/min..max/spread)", summary_md)
            self.assertIn("peak_ctx_tokens (med/min..max/spread)", summary_md)
            diff_md = (diff_dir / "diff.md").read_text(encoding="utf-8")
            self.assertIn("ttft_ms_delta", diff_md)
            self.assertIn("peak_ctx_delta", diff_md)

    def test_existing_promoted_report_remains_backward_compatible(self) -> None:
        promoted = Path(
            "docs/evaluations/results/2026-11-26-trace-eval-real-v1/report.json"
        )
        if not promoted.is_file():
            self.skipTest("Promoted real-v1 report not present.")
        parsed = EvalReport.model_validate_json(promoted.read_text(encoding="utf-8"))
        self.assertEqual(parsed.passed_cases, 11)
        self.assertIsNone(parsed.cases[0].ttft_ms)
        self.assertIsNone(parsed.cases[0].peak_context_tokens)

    def test_html_report_observability_chart_steps_and_span_transitions(self) -> None:
        legacy_round_json = json.dumps(
            {
                "round_index": 1,
                "input": "Hello",
                "reply": "World",
                "run_id": "r" * 32,
                "status": "ok",
                "stop_reason": "completed",
            }
        )
        legacy_round = EvalRoundRecord.model_validate_json(legacy_round_json)
        self.assertEqual(legacy_round.steps, ())

        case = _make_case_summary(
            case_id="viz-case",
            ttft_median=32.5,
            peak_context_median=185.0,
            run_id="d" * 32,
        )
        stepped_round = (
            case.trials[0]
            .rounds[0]
            .model_copy(
                update={
                    "steps": (
                        EvalChatStep(
                            step_index=1,
                            finish_reason="tool_calls",
                            reply="让我先查一下日志。",
                            tool_calls=("read_file",),
                            input_tokens=80,
                            output_tokens=15,
                        ),
                        EvalChatStep(
                            step_index=2,
                            finish_reason="stop",
                            reply="Normal reply",
                            tool_calls=(),
                            input_tokens=140,
                            output_tokens=20,
                        ),
                    )
                }
            )
        )
        updated_trial = case.trials[0].model_copy(
            update={
                "peak_context_tokens": 185,
                "rounds": (stepped_round,),
            }
        )
        case = case.model_copy(update={"trials": (updated_trial,)})
        report = _make_report(variant="viz-test", cases=(case,))

        base_trace = _make_trace(run_id="d" * 32)
        enriched_spans = tuple(
            span.model_copy(
                update={
                    "attributes": {
                        "before_estimated_tokens": 300,
                        "after_estimated_tokens": 120,
                        "delta_tokens": -180,
                        "effective_trigger_tokens": 300,
                        "trigger_source": "usage_anchor",
                        "high_watermark_tokens": 250,
                        "low_watermark_tokens": 150,
                        "replayed_pruned_count": 0,
                        "newly_pruned_count": 1,
                        "newly_pruned_chars": 800,
                    }
                }
            )
            if span.operation == "context"
            else (
                span.model_copy(
                    update={
                        "attributes": {
                            "progress_count": 0,
                            "result_chars": 500,
                            "before_estimated_tokens": 120,
                            "after_estimated_tokens": 185,
                            "delta_estimated_tokens": 65,
                        }
                    }
                )
                if span.operation == "execute_tool"
                else span
            )
            for span in base_trace.spans
        )
        trace_record = EvalTraceRecord(
            suite="tool-loop",
            case_id="viz-case",
            repeat_index=1,
            round_index=1,
            variant="viz-test",
            git_sha="abc123def456",
            trace=base_trace.model_copy(update={"spans": enriched_spans}),
        )

        html = render_report_html(report, (trace_record,))
        lowered = html.lower()
        self.assertNotIn("http://", lowered)
        self.assertNotIn("https://", lowered)
        self.assertNotIn("innerhtml", lowered)
        for marker in (
            "ttft_ms (median)",
            "peak_context_tokens (single-req peak)",
            "renderContextChart",
            "renderCompositionBar",
            "getSpanDeltaSummary",
            "renderCheckBadges",
            "renderGlossary",
            "Abbreviations & Glossary",
            "High Watermark",
            "input_tokens=",
            "output_tokens=",
            "让我先查一下日志。",
        ):
            self.assertIn(marker, html)

        scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
        self.assertEqual(len(scripts), 1)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".js", delete=False, encoding="utf-8"
        ) as js_file:
            js_file.write(scripts[0])
            js_path = Path(js_file.name)
        try:
            proc = subprocess.run(
                ["node", "--check", str(js_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        finally:
            js_path.unlink(missing_ok=True)

    def test_cached_tokens_and_cache_hit_rate_in_reports_diff_and_html(self) -> None:
        before_case = _make_case_summary(
            case_id="cache-case",
            input_tokens_median=100.0,
            cached_tokens_median=25.0,
            cache_hit_rate_median=0.25,
            run_id="e" * 32,
        )
        after_case = _make_case_summary(
            case_id="cache-case",
            input_tokens_median=100.0,
            cached_tokens_median=75.0,
            cache_hit_rate_median=0.75,
            run_id="f" * 32,
        )
        after_report = _make_report(variant="cand", cases=(after_case,))
        before_report = _make_report(variant="base", cases=(before_case,))

        base_trace = _make_trace(run_id="f" * 32, input_tokens=100, output_tokens=20)
        cached_spans = tuple(
            span.model_copy(update={"cached_tokens": 75})
            if span.operation in ("invoke_agent", "chat")
            else span
            for span in base_trace.spans
        )
        trace_record = EvalTraceRecord(
            suite="tool-loop",
            case_id="cache-case",
            repeat_index=1,
            round_index=1,
            variant="cand",
            git_sha="abc123def456",
            trace=base_trace.model_copy(
                update={"cached_tokens": 75, "spans": cached_spans}
            ),
        )

        summary_md = render_summary_markdown(after_report, (trace_record,))
        self.assertIn("cached_tokens (med/min..max/spread)", summary_md)
        self.assertIn("cache_hit_rate (med/min..max/spread)", summary_md)
        self.assertIn("75 (75..75, spread=0)", summary_md)
        self.assertIn("75.0% (75.0%..75.0%, spread=0.0%)", summary_md)

        html = render_report_html(after_report, (trace_record,))
        self.assertIn("cached_tokens=", html)
        self.assertIn("cached_tokens (trial sum)", html)
        self.assertIn("cache_hit_rate", html)

        diff = build_diff_report(before_report, after_report)
        self.assertEqual(len(diff.cases), 1)
        case_diff = diff.cases[0]
        self.assertEqual(case_diff.before_median_cached_tokens, 25.0)
        self.assertEqual(case_diff.after_median_cached_tokens, 75.0)
        self.assertEqual(case_diff.cached_tokens_delta, 50.0)
        self.assertEqual(case_diff.before_median_cache_hit_rate, 0.25)
        self.assertEqual(case_diff.after_median_cache_hit_rate, 0.75)
        self.assertEqual(case_diff.cache_hit_rate_delta, 0.5)

        scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
        self.assertEqual(len(scripts), 1)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".js", delete=False, encoding="utf-8"
        ) as js_file:
            js_file.write(scripts[0])
            js_path = Path(js_file.name)
        try:
            proc = subprocess.run(
                ["node", "--check", str(js_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        finally:
            js_path.unlink(missing_ok=True)
