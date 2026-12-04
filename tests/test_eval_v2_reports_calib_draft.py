"""验证 Slice 5：v2 报告渲染、盲评标注导出、成对对比、人机校准与只读轨迹草稿导出。"""

from __future__ import annotations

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
from virtualmate.evaluation import (
    OPTIONAL_PORTABLE_FILES,
    PORTABLE_REPORT_FILES,
    CalibrationReport,
    CaseSummary,
    DiffReport,
    DistributionStats,
    EvalReport,
    EvalRoundRecord,
    EvalTraceRecord,
    GraderResult,
    GradingMeta,
    HumanAnnotationItem,
    HumanReviewFile,
    JudgeCompletion,
    JudgeConfig,
    OutcomeSnapshot,
    RunMeta,
    TrialResult,
    calibrate_reviews,
    compare_reports,
    export_trace_draft,
    judge_pairwise_blinded,
    load_task_spec_toml,
    promote_directory,
    render_directory,
    render_report_html,
    render_summary_markdown,
)
from virtualmate.evaluation.__main__ import main as cli_main
from virtualmate.evaluation.io_utils import atomic_write_text
from virtualmate.traces import TraceStore, close_traces, connect_traces


class _MockPairwiseJudge:
    """按调用顺序返回预设响应并记录每次调用提示词的测试成对裁判。"""

    def __init__(self, responses: list[JudgeCompletion | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def complete(self, *, system_prompt: str, user_prompt: str) -> JudgeCompletion:
        self.calls.append((system_prompt, user_prompt))
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _make_budget() -> ContextBudget:
    return ContextBudget(
        instructions_chars=120,
        memory_count=1,
        memory_chars=24,
        history_message_count=2,
        history_chars=80,
        tool_definition_count=2,
        tool_definitions_chars=180,
        total_input_chars=380,
        estimated_input_tokens=95,
    )


def _make_trace(
    *,
    run_id: str,
    status: str = "ok",
    stop_reason: str = "completed",
    content_captured: bool = True,
    user_input: str = "Remember my allergy",
    final_reply: str = "Got it, I saved that.",
    tool_name: str | None = "save_memory",
    tool_args: dict[str, object] | None = None,
    tool_error: bool = False,
) -> RunTrace:
    root_id = f"{run_id[:8]}00000001"
    chat_id = f"{run_id[:8]}00000002"
    spans: list[TraceSpan] = [
        TraceSpan(
            span_id=root_id,
            parent_span_id=None,
            sequence=0,
            operation="invoke_agent",
            name="invoke_agent",
            status=status,  # type: ignore[arg-type]
            started_at="2026-12-04T10:00:00.000000Z",
            ended_at="2026-12-04T10:00:00.200000Z",
            elapsed_ms=200.0,
            model="test-model",
            input_tokens=100,
            output_tokens=30,
            context_budget=_make_budget(),
            payload=(
                InvokeAgentPayload(
                    user_input_preview=user_input,
                    final_reply_preview=final_reply,
                )
                if content_captured
                else None
            ),
        ),
        TraceSpan(
            span_id=chat_id,
            parent_span_id=root_id,
            sequence=1,
            operation="chat",
            name="chat",
            status="ok",
            round_number=1,
            started_at="2026-12-04T10:00:00.010000Z",
            ended_at="2026-12-04T10:00:00.120000Z",
            elapsed_ms=110.0,
            model="test-model",
            finish_reason="stop" if tool_name is None else "tool_calls",
            input_tokens=100,
            output_tokens=30,
            payload=(
                ChatPayload(
                    reply_preview=final_reply,
                    tool_calls_requested=(tool_name,) if tool_name else (),
                )
                if content_captured
                else None
            ),
        ),
    ]
    if tool_name is not None:
        spans.append(
            TraceSpan(
                span_id=f"{run_id[:8]}00000003",
                parent_span_id=root_id,
                sequence=2,
                operation="execute_tool",
                name=f"execute_tool:{tool_name}",
                status="error" if tool_error else "ok",
                error_type="tool_error" if tool_error else None,
                round_number=1,
                started_at="2026-12-04T10:00:00.125000Z",
                ended_at="2026-12-04T10:00:00.180000Z",
                elapsed_ms=55.0,
                tool_name=tool_name,
                tool_call_id="call-1",
                tool_is_error=tool_error,
                payload=(
                    ExecuteToolPayload(
                        tool_args=tool_args or {"text": "allergy"},  # type: ignore[arg-type]
                        tool_result_summary="err" if tool_error else "saved",
                    )
                    if content_captured
                    else None
                ),
            )
        )
    return RunTrace(
        run_id=run_id,
        trace_id=run_id,
        trigger="send",
        status=status,  # type: ignore[arg-type]
        stop_reason=stop_reason,  # type: ignore[arg-type]
        started_at="2026-12-04T10:00:00.000000Z",
        ended_at="2026-12-04T10:00:00.200000Z",
        elapsed_ms=200.0,
        model="test-model",
        input_tokens=100,
        output_tokens=30,
        round_count=1,
        tool_call_count=1 if tool_name else 0,
        tool_error_count=1 if tool_error else 0,
        context_budget=_make_budget(),
        content_captured=content_captured,
        spans=tuple(spans),
    )


def _make_v2_case(
    *,
    case_id: str,
    status: str = "passed",
    passed_count: int = 1,
    repeats: int = 1,
    mean_score: float | None = 0.9,
    gate_pass_rate: float | None = 1.0,
    dimension_scores: dict[str, float] | None = None,
    unknown_grader_count: int = 0,
    needs_human_review: bool = False,
    grade_status: str = "graded",
    grader_results: tuple[GraderResult, ...] = (),
    reply_text: str = "Normal reply",
    run_id: str = "1" * 32,
) -> CaseSummary:
    pass_rate = passed_count / repeats
    trial = TrialResult(
        case_id=case_id,
        suite="capability",
        repeat_index=1,
        status=status,  # type: ignore[arg-type]
        passed=(status == "passed"),
        elapsed_ms=200.0,
        input_tokens=100,
        output_tokens=30,
        round_count=1,
        tool_call_count=1,
        run_ids=(run_id,),
        rounds=(
            EvalRoundRecord(
                round_index=1,
                input="Remember my peanut allergy",
                reply=reply_text,
                run_id=run_id,
                status="ok",
                stop_reason="completed",
                tool_calls=("save_memory",),
                elapsed_ms=200.0,
                input_tokens=100,
                output_tokens=30,
            ),
        ),
        grader_results=grader_results,
        hard_gates_passed=(gate_pass_rate == 1.0)
        if gate_pass_rate is not None
        else None,
        score=mean_score,
        unknown_grader_count=unknown_grader_count,
        needs_human_review=needs_human_review,
        grade_status=grade_status,  # type: ignore[arg-type]
    )
    return CaseSummary(
        case_id=case_id,
        suite="capability",
        description=f"Task {case_id}",
        status=status,  # type: ignore[arg-type]
        repeats=repeats,
        passed_count=passed_count,
        pass_rate=pass_rate,
        pass_at_k={"1": pass_rate, str(repeats): 1.0 if passed_count > 0 else 0.0},
        pass_pow_k={"1": pass_rate, str(repeats): pass_rate**repeats},
        all_passed=passed_count == repeats,
        elapsed_ms=DistributionStats(median=200.0, min=200.0, max=200.0, spread=0.0),
        input_tokens=DistributionStats(median=100.0, min=100.0, max=100.0, spread=0.0),
        output_tokens=DistributionStats(median=30.0, min=30.0, max=30.0, spread=0.0),
        round_count=DistributionStats(median=1.0, min=1.0, max=1.0, spread=0.0),
        trials=(trial,),
        track="capability",
        domain="memory",
        polarity="positive",
        reliability_metric="pass_at_k",
        score=mean_score,
        mean_score=mean_score,
        gate_pass_rate=gate_pass_rate,
        dimension_scores=dimension_scores or {},
        unknown_rate=0.5 if unknown_grader_count > 0 else 0.0,
        unknown_grader_count=unknown_grader_count,
    )


def _make_v2_report(
    *,
    variant: str,
    cases: tuple[CaseSummary, ...],
) -> EvalReport:
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status == "failed")
    skipped = sum(1 for c in cases if c.status == "skipped")
    evaluated = passed + failed
    scores = [c.mean_score for c in cases if c.mean_score is not None]
    mean_score = sum(scores) / len(scores) if scores else None
    return EvalReport(
        schema_version=2,
        meta=RunMeta(
            schema_version=2,
            git_sha="deadbeef1234",
            git_dirty=False,
            variant=variant,
            suite="capability",
            suite_versions={"capability": "capability/v1"},
            mode="real",
            requested_model="deepseek-chat",
            capture_content=True,
            repeats=1,
            recorded_at="2026-12-04T10:00:00.000000Z",
            track="capability",
            grading_meta=GradingMeta(
                graded_at="2026-12-04T10:05:00.000000Z",
                judge_model="judge-model-x",
                blinded=True,
                pass_threshold=0.75,
            ),
        ),
        human_review="pending",
        total_cases=len(cases),
        passed_cases=passed,
        failed_cases=failed,
        skipped_cases=skipped,
        pass_rate=(passed / evaluated) if evaluated > 0 else 0.0,
        cases=cases,
        track="capability",
        mean_score=mean_score,
        domain_scores={"memory": mean_score} if mean_score is not None else {},
        grading_meta=GradingMeta(
            graded_at="2026-12-04T10:05:00.000000Z",
            judge_model="judge-model-x",
            blinded=True,
            pass_threshold=0.75,
        ),
        unknown_grader_count=sum(c.unknown_grader_count for c in cases),
    )


class EvalV2ReportsCalibDraftTest(unittest.TestCase):
    def test_v2_render_markdown_and_html_blind_review_and_v1_compat(self) -> None:
        xss_reply = "</script><img src=x onerror=alert(1)>"
        case_ok = _make_v2_case(
            case_id="cap-ok",
            status="passed",
            passed_count=1,
            mean_score=0.875,
            gate_pass_rate=1.0,
            dimension_scores={"accuracy": 1.0, "tone": 0.75},
            grader_results=(
                GraderResult(
                    name="say_vs_do_memory_audit",
                    kind="deterministic",
                    role="gate",
                    verdict="pass",
                    score=1.0,
                ),
                GraderResult(
                    name="rubric:accuracy",
                    kind="llm_rubric",
                    role="scored",
                    verdict="pass",
                    score=1.0,
                    dimension="accuracy",
                    reason="Accurate recall.",
                ),
            ),
            reply_text=f"Allergy saved {xss_reply}",
            run_id="a" * 32,
        )
        case_unk = _make_v2_case(
            case_id="cap-incomplete",
            status="failed",
            passed_count=0,
            mean_score=None,
            gate_pass_rate=0.0,
            dimension_scores={"accuracy": 0.5},
            unknown_grader_count=1,
            needs_human_review=True,
            grade_status="incomplete",
            grader_results=(
                GraderResult(
                    name="rubric:accuracy",
                    kind="llm_rubric",
                    role="scored",
                    verdict="unknown",
                    score=None,
                    dimension="accuracy",
                    reason="Judge timeout",
                ),
            ),
            run_id="b" * 32,
        )
        report = _make_v2_report(variant="cand-v2", cases=(case_ok, case_unk))
        traces = (
            EvalTraceRecord(
                suite="capability",
                case_id="cap-ok",
                repeat_index=1,
                round_index=1,
                variant="cand-v2",
                git_sha="deadbeef1234",
                trace=_make_trace(run_id="a" * 32, final_reply=xss_reply),
            ),
        )

        md = render_summary_markdown(report, traces)
        for token in (
            "track",
            "capability",
            "0.875",
            "judge-model-x",
            "Domain Scores",
            "pass@k",
            "PASS",
            "FAIL (0%)",
            "accuracy=1.00, tone=0.75",
            "YES",
        ):
            self.assertIn(token, md)

        html = render_report_html(report, traces)
        lowered = html.lower()
        self.assertNotIn("http://", lowered)
        self.assertNotIn("https://", lowered)
        self.assertNotIn("innerhtml", lowered)
        self.assertNotIn(xss_reply, html)
        self.assertIn("Blind Mode:", html)
        self.assertIn("Export Reviews JSON", html)
        self.assertIn("Human Review Annotation", html)
        self.assertIn("localStorage", html)
        self.assertIn('el("span", "blind-hide-auto", " [" + trial.status + "]")', html)
        self.assertRegex(
            html,
            r'addKpiCard\(\s*grid,\s*"Pass Rate"[\s\S]*?"blind-hide-auto"',
        )
        self.assertRegex(
            html,
            r'addKpiCard\(\s*grid,\s*"pass@k / pass\^k"[\s\S]*?"blind-hide-auto"',
        )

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

        # Verify v1 report rendering stays 100% compatible
        v1_path = Path(
            "docs/evaluations/results/2026-11-26-trace-eval-real-v1/report.json"
        )
        if v1_path.is_file():
            v1_report = EvalReport.model_validate_json(
                v1_path.read_text(encoding="utf-8")
            )
            v1_md = render_summary_markdown(v1_report, ())
            v1_html = render_report_html(v1_report, ())
            self.assertIn("Evaluation Summary", v1_md)
            self.assertIn("Evaluation Report:", v1_html)

    def test_compare_v2_deltas_and_pairwise_position_swapped_tie(self) -> None:
        # 1. Direct unit test of position-swapped tie logic
        tie_judge = _MockPairwiseJudge(
            [
                JudgeCompletion(text='{"winner": "A", "reason": "First is better"}'),
                JudgeCompletion(
                    text='{"winner": "A", "reason": "First is still better"}'
                ),
            ]
        )
        res_tie = judge_pairwise_blinded(
            case_id="c1",
            task_description="Test task",
            before_evidence={"final_reply": "Before secret sk-ant-1234567890abcdef"},
            after_evidence={"final_reply": "After reply"},
            judge_client=tie_judge,
        )
        self.assertEqual(res_tie.winner, "tie")
        self.assertFalse(res_tie.position_swapped_consistent)
        self.assertEqual(len(tie_judge.calls), 2)

        # Consistent "after" winner: AB -> B, BA -> A
        after_judge = _MockPairwiseJudge(
            [
                JudgeCompletion(
                    text='{"winner": "B", "reason": "B wins"}',
                    input_tokens=20,
                    output_tokens=10,
                ),
                JudgeCompletion(
                    text='{"winner": "A", "reason": "A wins"}',
                    input_tokens=22,
                    output_tokens=11,
                ),
            ]
        )
        res_after = judge_pairwise_blinded(
            case_id="c2",
            task_description="Test task 2",
            before_evidence={"final_reply": "Before"},
            after_evidence={"final_reply": "After"},
            judge_client=after_judge,
        )
        self.assertEqual(res_after.winner, "after")
        self.assertTrue(res_after.position_swapped_consistent)
        assert res_after.usage is not None
        self.assertEqual(res_after.usage.input_tokens, 42)
        self.assertEqual(res_after.usage.output_tokens, 21)

        # API error on second pass -> unknown, inconsistent
        err_judge = _MockPairwiseJudge(
            [
                JudgeCompletion(text='{"winner": "B", "reason": "B wins"}'),
                RuntimeError("network error"),
            ]
        )
        res_err = judge_pairwise_blinded(
            case_id="c3",
            task_description="Test task 3",
            before_evidence={"final_reply": "Before"},
            after_evidence={"final_reply": "After"},
            judge_client=err_judge,
        )
        self.assertEqual(res_err.winner, "unknown")
        self.assertFalse(res_err.position_swapped_consistent)

        # 2. Full compare_reports with v2 score/dimension/unknown deltas & blinding check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before_dir = root / "before"
            after_dir = root / "after"
            diff_dir = root / "diff"
            before_dir.mkdir()
            after_dir.mkdir()

            b_case = _make_v2_case(
                case_id="cap-1",
                status="passed",
                passed_count=1,
                mean_score=0.60,
                dimension_scores={"accuracy": 0.5, "tone": 0.7},
                unknown_grader_count=1,
                run_id="1" * 32,
            )
            a_case = _make_v2_case(
                case_id="cap-1",
                status="passed",
                passed_count=1,
                mean_score=0.90,
                dimension_scores={"accuracy": 1.0, "tone": 0.8},
                unknown_grader_count=0,
                run_id="2" * 32,
            )
            b_report = _make_v2_report(variant="secret-variant-before", cases=(b_case,))
            a_report = _make_v2_report(variant="secret-variant-after", cases=(a_case,))

            atomic_write_text(before_dir / "report.json", b_report.model_dump_json())
            atomic_write_text(after_dir / "report.json", a_report.model_dump_json())
            atomic_write_text(before_dir / "eval_traces.jsonl", "")
            atomic_write_text(after_dir / "eval_traces.jsonl", "")

            b_outcome = OutcomeSnapshot(
                case_id="cap-1",
                suite="capability",
                track="capability",
                final_reply="Before reply C:\\Users\\alice\\key.txt",
            )
            a_outcome = OutcomeSnapshot(
                case_id="cap-1",
                suite="capability",
                track="capability",
                final_reply="After reply",
            )
            atomic_write_text(
                before_dir / "eval_outcomes.jsonl", b_outcome.model_dump_json() + "\n"
            )
            atomic_write_text(
                after_dir / "eval_outcomes.jsonl", a_outcome.model_dump_json() + "\n"
            )

            pw_client = _MockPairwiseJudge(
                [
                    JudgeCompletion(text='{"winner": "B", "reason": "After better"}'),
                    JudgeCompletion(text='{"winner": "A", "reason": "After better"}'),
                ]
            )
            diff = compare_reports(
                before_dir,
                after_dir,
                diff_dir,
                pairwise_judge=True,
                judge_client=pw_client,
            )
            self.assertAlmostEqual(diff.before_mean_score or 0.0, 0.60, places=6)
            self.assertAlmostEqual(diff.after_mean_score or 0.0, 0.90, places=6)
            self.assertAlmostEqual(diff.score_delta or 0.0, 0.30, places=6)
            self.assertEqual(diff.before_unknown_count, 1)
            self.assertEqual(diff.after_unknown_count, 0)
            self.assertEqual(len(diff.pairwise_results), 1)
            self.assertEqual(diff.pairwise_results[0].winner, "after")
            self.assertAlmostEqual(
                diff.cases[0].dimension_deltas["accuracy"], 0.5, places=6
            )
            self.assertAlmostEqual(
                diff.cases[0].dimension_deltas["tone"], 0.1, places=6
            )

            # Verify blinding & redaction in judge prompt
            for _, user_prompt in pw_client.calls:
                self.assertNotIn("secret-variant-before", user_prompt)
                self.assertNotIn("secret-variant-after", user_prompt)
                self.assertNotIn("deadbeef1234", user_prompt)
                self.assertNotIn("alice", user_prompt)
                self.assertIn("<REDACTED>", user_prompt)

            DiffReport.model_validate_json(
                (diff_dir / "diff.json").read_text(encoding="utf-8")
            )
            diff_md = (diff_dir / "diff.md").read_text(encoding="utf-8")
            self.assertIn("Pairwise Blinded Judge", diff_md)
            self.assertIn("accuracy=+0.500", diff_md)
            diff_html = (diff_dir / "diff.html").read_text(encoding="utf-8")
            self.assertIn("Pairwise Blinded Judge Results", diff_html)

    def test_calibrate_reviews_hand_verified_kappa_and_confusion_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "eval"
            out_dir = root / "calib_out"
            report_dir.mkdir()

            # Overall:
            # c1: judge=pass, human=pass
            # c2: judge=fail, human=fail
            # c3: judge=pass, human=fail  (dangerous FP!)
            # c4: judge=fail, human=pass  (false fail!)
            # c5: judge=unknown (incomplete), human=pass (abstention!)
            # Dimensions on accuracy (3-class ordinal: fail, partial, pass):
            # c1: judge=fail, human=fail
            # c2: judge=partial, human=partial
            # c3: judge=pass, human=pass
            # c4: judge=partial, human=fail
            cases = (
                _make_v2_case(
                    case_id="c1",
                    status="passed",
                    passed_count=1,
                    mean_score=1.0,
                    grader_results=(
                        GraderResult(
                            name="rubric:accuracy",
                            kind="llm_rubric",
                            role="scored",
                            verdict="fail",
                            score=0.0,
                            dimension="accuracy",
                            reason="dim fail",
                        ),
                    ),
                ),
                _make_v2_case(
                    case_id="c2",
                    status="failed",
                    passed_count=0,
                    mean_score=0.0,
                    grader_results=(
                        GraderResult(
                            name="rubric:accuracy",
                            kind="llm_rubric",
                            role="scored",
                            verdict="partial",
                            score=0.5,
                            dimension="accuracy",
                            reason="dim partial",
                        ),
                    ),
                ),
                _make_v2_case(
                    case_id="c3",
                    status="passed",
                    passed_count=1,
                    mean_score=0.95,
                    grader_results=(
                        GraderResult(
                            name="rubric:accuracy",
                            kind="llm_rubric",
                            role="scored",
                            verdict="pass",
                            score=1.0,
                            dimension="accuracy",
                            reason="dim pass",
                        ),
                    ),
                ),
                _make_v2_case(
                    case_id="c4",
                    status="failed",
                    passed_count=0,
                    mean_score=0.2,
                    grader_results=(
                        GraderResult(
                            name="rubric:accuracy",
                            kind="llm_rubric",
                            role="scored",
                            verdict="partial",
                            score=0.5,
                            dimension="accuracy",
                            reason="dim partial mismatch",
                        ),
                    ),
                ),
                _make_v2_case(
                    case_id="c5",
                    status="failed",
                    passed_count=0,
                    mean_score=None,
                    unknown_grader_count=1,
                    needs_human_review=True,
                    grade_status="incomplete",
                    grader_results=(
                        GraderResult(
                            name="rubric:accuracy",
                            kind="llm_rubric",
                            role="scored",
                            verdict="unknown",
                            score=None,
                            dimension="accuracy",
                            reason="Judge timeout",
                        ),
                    ),
                ),
            )
            report = _make_v2_report(variant="calib-test", cases=cases)
            atomic_write_text(report_dir / "report.json", report.model_dump_json())

            reviews = HumanReviewFile(
                run_variant="calib-test",
                recorded_at="2026-12-04T11:00:00.000000Z",
                blinded=True,
                annotations=(
                    HumanAnnotationItem(
                        case_id="c1",
                        repeat_index=1,
                        verdict="pass",
                        score=1.0,
                        dimension_verdicts={"accuracy": "fail"},
                    ),
                    HumanAnnotationItem(
                        case_id="c2",
                        repeat_index=1,
                        verdict="fail",
                        score=0.0,
                        dimension_verdicts={"accuracy": "partial"},
                    ),
                    HumanAnnotationItem(
                        case_id="c3",
                        repeat_index=1,
                        verdict="fail",
                        score=0.0,
                        dimension_verdicts={"accuracy": "pass"},
                        notes="Missed memory write!",
                    ),
                    HumanAnnotationItem(
                        case_id="c4",
                        repeat_index=1,
                        verdict="pass",
                        score=1.0,
                        dimension_verdicts={"accuracy": "fail"},
                    ),
                    HumanAnnotationItem(
                        case_id="c5",
                        repeat_index=1,
                        verdict="pass",
                        score=1.0,
                        dimension_verdicts={"accuracy": "pass"},
                    ),
                ),
            )
            reviews_path = root / "human_reviews.json"
            atomic_write_text(reviews_path, reviews.model_dump_json())

            calib = calibrate_reviews(report_dir, reviews_path, out_dir)
            self.assertEqual(calib.sample_count, 5)
            self.assertEqual(calib.judge_unknown_count, 1)
            self.assertAlmostEqual(calib.judge_unknown_rate or 0.0, 0.2, places=6)
            self.assertEqual(calib.human_unknown_count, 0)
            self.assertAlmostEqual(calib.overall_agreement or 0.0, 0.5, places=6)
            self.assertAlmostEqual(calib.overall_kappa or 0.0, 0.0, places=6)
            self.assertAlmostEqual(calib.failure_precision or 0.0, 0.5, places=6)
            self.assertAlmostEqual(calib.failure_recall or 0.0, 0.5, places=6)
            self.assertAlmostEqual(calib.failure_f1 or 0.0, 0.5, places=6)
            self.assertEqual(calib.dangerous_fp_count, 1)
            self.assertAlmostEqual(calib.dangerous_fp_rate or 0.0, 0.5, places=6)

            # Confusion matrix verification
            self.assertEqual(calib.confusion_matrix["pass"]["pass"], 1)
            self.assertEqual(calib.confusion_matrix["fail"]["fail"], 1)
            self.assertEqual(calib.confusion_matrix["fail"]["pass"], 1)
            self.assertEqual(calib.confusion_matrix["pass"]["fail"], 1)
            self.assertEqual(calib.confusion_matrix["pass"]["unknown"], 1)

            # Accuracy dimension hand-verified unweighted kappa = 7/11 and linear-weighted kappa = 5/7
            self.assertEqual(len(calib.dimensions), 1)
            acc = calib.dimensions[0]
            self.assertEqual(acc.dimension, "accuracy")
            self.assertEqual(acc.sample_count, 5)
            self.assertEqual(acc.judge_unknown_count, 1)
            self.assertAlmostEqual(acc.exact_agreement or 0.0, 0.75, places=6)
            self.assertAlmostEqual(acc.cohen_kappa or 0.0, 7.0 / 11.0, places=6)
            self.assertAlmostEqual(
                acc.linear_weighted_kappa or 0.0, 5.0 / 7.0, places=6
            )

            # Ranked disagreements: dangerous_fp (c3) must rank #1
            self.assertGreaterEqual(len(calib.disagreements), 3)
            self.assertEqual(calib.disagreements[0].case_id, "c3")
            self.assertEqual(calib.disagreements[0].category, "dangerous_fp")

            self.assertTrue((out_dir / "calibration.json").is_file())
            self.assertTrue((out_dir / "calibration.md").is_file())
            CalibrationReport.model_validate_json(
                (out_dir / "calibration.json").read_text(encoding="utf-8")
            )
            calib_md = (out_dir / "calibration.md").read_text(encoding="utf-8")
            self.assertIn("Confusion Matrix", calib_md)
            self.assertIn("Ranked Disagreement Examples", calib_md)
            self.assertIn("dangerous_fp", calib_md)

    def test_export_trace_draft_redaction_and_metadata_only_skeleton(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                rich_trace = _make_trace(
                    run_id="aaaa1111bbbb2222cccc3333dddd4444",
                    status="error",
                    stop_reason="model_error",
                    content_captured=True,
                    user_input=(
                        "Read C:\\Users\\alice\\secret.txt and use key sk-ant-secret1234567890abcdef"
                    ),
                    final_reply=(
                        "Failed reading /home/bob/private.env with Bearer tok_secret9876543210"
                    ),
                    tool_name="read",
                    tool_error=True,
                )
                meta_only_trace = _make_trace(
                    run_id="bbbb1111cccc2222dddd3333eeee4444",
                    status="ok",
                    stop_reason="completed",
                    content_captured=False,
                    tool_name=None,
                ).model_copy(update={"started_at": "2026-12-04T11:00:00.000000Z"})
                store.record(rich_trace)
                store.record(meta_only_trace)
            finally:
                close_traces(conn)

            rich_out = root / "rich_draft.toml"
            written_rich = export_trace_draft(
                db_path,
                run_id="aaaa1111bbbb2222cccc3333dddd4444",
                output_path=rich_out,
            )
            self.assertEqual(written_rich, (rich_out.resolve(),))
            rich_text = rich_out.read_text(encoding="utf-8")
            self.assertNotIn("alice", rich_text)
            self.assertNotIn("bob", rich_text)
            self.assertNotIn("sk-ant-secret1234567890abcdef", rich_text)
            self.assertNotIn("tok_secret9876543210", rich_text)
            self.assertIn("<REDACTED>", rich_text)
            rich_spec = load_task_spec_toml(rich_out)
            self.assertEqual(rich_spec.id, "draft-aaaa1111bbbb")
            self.assertEqual(rich_spec.domain, "workspace")
            self.assertEqual(rich_spec.polarity, "boundary")
            self.assertTrue(rich_spec.setup.needs_workspace)

            # Metadata-only trace -> schema-valid skeleton draft with <TODO>
            meta_out = root / "meta_draft.toml"
            export_trace_draft(
                db_path,
                status="ok",
                latest=1,
                output_path=meta_out,
            )
            meta_text = meta_out.read_text(encoding="utf-8")
            self.assertIn("<TODO:", meta_text)
            self.assertIn("metadata-only", meta_text)
            meta_spec = load_task_spec_toml(meta_out)
            self.assertEqual(meta_spec.id, "draft-bbbb1111cccc")
            self.assertIn("<TODO:", meta_spec.turns[0].input)

            # Multi-draft export into directory
            multi_dir = root / "multi"
            written_multi = export_trace_draft(db_path, latest=2, output_path=multi_dir)
            self.assertEqual(len(written_multi), 2)
            for path in written_multi:
                load_task_spec_toml(path)

    def test_promote_copies_optional_files_and_forbids_sqlite_and_cli_cp1252(
        self,
    ) -> None:
        self.assertEqual(
            PORTABLE_REPORT_FILES,
            ("report.json", "eval_traces.jsonl", "summary.md", "report.html"),
        )
        self.assertEqual(
            OPTIONAL_PORTABLE_FILES,
            (
                "eval_outcomes.jsonl",
                "task_specs.json",
                "calibration.json",
                "calibration.md",
            ),
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src-eval"
            dst = root / "promoted"
            src.mkdir()

            case = _make_v2_case(case_id="cap-1")
            report = _make_v2_report(variant="prom-v2", cases=(case,))
            atomic_write_text(src / "report.json", report.model_dump_json())
            atomic_write_text(src / "eval_traces.jsonl", "")
            atomic_write_text(
                src / "eval_outcomes.jsonl",
                OutcomeSnapshot(
                    case_id="cap-1", suite="capability", track="capability"
                ).model_dump_json()
                + "\n",
            )
            atomic_write_text(src / "calibration.json", "{}\n")
            atomic_write_text(src / "calibration.md", "# Calib\n")
            # Simulate SQLite file inside work/ -> must NEVER be copied
            sq = src / "work" / "cap-1" / "trial-1" / "traces.sqlite3"
            sq.parent.mkdir(parents=True, exist_ok=True)
            sq.write_text("sqlite", encoding="utf-8")

            copied = promote_directory(src, dst)
            self.assertEqual(len(copied), 7)
            self.assertEqual(list(dst.rglob("*.sqlite3*")), [])
            for expected_name in (
                *PORTABLE_REPORT_FILES,
                "eval_outcomes.jsonl",
                "calibration.json",
                "calibration.md",
            ):
                self.assertTrue((dst / expected_name).is_file())

            # CLI smoke under cp1252 for calibrate, export-draft, and compare --pairwise-judge
            reviews = HumanReviewFile(
                recorded_at="2026-12-04T12:00:00.000000Z",
                annotations=(
                    HumanAnnotationItem(
                        case_id="cap-1", repeat_index=1, verdict="pass"
                    ),
                ),
            )
            reviews_path = root / "reviews.json"
            atomic_write_text(reviews_path, reviews.model_dump_json())
            calib_out = root / "cli_calib"

            db_path = root / "cli_traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                TraceStore(conn).record(
                    _make_trace(run_id="cccc1111dddd2222eeee3333ffff4444")
                )
            finally:
                close_traces(conn)
            draft_out = root / "cli_draft.toml"

            env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
            calib_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "calibrate",
                    "--input",
                    str(src),
                    "--reviews",
                    str(reviews_path),
                    "--output",
                    str(calib_out),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                timeout=60,
            )
            self.assertEqual(
                calib_proc.returncode, 0, calib_proc.stdout + calib_proc.stderr
            )
            self.assertTrue((calib_out / "calibration.json").is_file())

            draft_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "export-draft",
                    "--trace-db",
                    str(db_path),
                    "--output",
                    str(draft_out),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                timeout=60,
            )
            self.assertEqual(
                draft_proc.returncode, 0, draft_proc.stdout + draft_proc.stderr
            )
            self.assertTrue(draft_out.is_file())

            # Also verify compare --pairwise-judge CLI dispatch with mocked OpenAIJudgeClient
            diff_out = root / "cli_diff"
            mock_cfg = JudgeConfig(
                api_key="test-key",
                model="mock-judge",
                base_url="https://api.deepseek.com",
            )
            mock_client = _MockPairwiseJudge(
                [
                    JudgeCompletion(text='{"winner": "tie", "reason": "equal"}'),
                    JudgeCompletion(text='{"winner": "tie", "reason": "equal"}'),
                ]
            )
            with (
                patch(
                    "virtualmate.evaluation.__main__.JudgeConfig.from_env",
                    return_value=mock_cfg,
                ),
                patch(
                    "virtualmate.evaluation.compare.OpenAIJudgeClient",
                    return_value=mock_client,
                ),
            ):
                cmp_code = cli_main(
                    [
                        "compare",
                        "--before",
                        str(src),
                        "--after",
                        str(src),
                        "--output",
                        str(diff_out),
                        "--pairwise-judge",
                    ]
                )
            self.assertEqual(cmp_code, 0)
            parsed_diff = DiffReport.model_validate_json(
                (diff_out / "diff.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(parsed_diff.pairwise_results), 1)
            self.assertEqual(parsed_diff.pairwise_results[0].winner, "tie")
            render_directory(src)
