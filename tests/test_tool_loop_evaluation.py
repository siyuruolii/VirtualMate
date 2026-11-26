import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtualmate.evaluation import (
    EvalReport,
    EvalTraceRecord,
    compute_distribution,
    compute_pass_at_k,
    compute_pass_pow_k,
    run_evaluation,
)


class ToolLoopEvaluationTest(unittest.TestCase):
    def test_stats_helpers(self) -> None:
        self.assertAlmostEqual(compute_pass_at_k(4, 2, 1), 0.5)
        self.assertAlmostEqual(compute_pass_at_k(4, 2, 4), 1.0)
        self.assertAlmostEqual(compute_pass_at_k(4, 0, 4), 0.0)
        self.assertAlmostEqual(compute_pass_pow_k(4, 2, 1), 0.5)
        self.assertAlmostEqual(compute_pass_pow_k(4, 2, 4), 0.0625)

        small_dist = compute_distribution([10.0, 20.0, 30.0])
        assert small_dist is not None
        self.assertEqual(small_dist.median, 20.0)
        self.assertEqual(small_dist.spread, 20.0)
        self.assertIsNone(small_dist.iqr)

        large_dist = compute_distribution([10.0, 20.0, 30.0, 40.0])
        assert large_dist is not None
        self.assertEqual(large_dist.median, 25.0)
        self.assertEqual(large_dist.spread, 30.0)
        self.assertIsNotNone(large_dist.iqr)
        assert large_dist.iqr is not None
        self.assertAlmostEqual(large_dist.iqr, 15.0)

    def test_three_tool_loop_cases_cp1252_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "tool-loop"
            env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                timeout=120,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                report.meta.suite_versions.get("tool-loop"), "tool-loop/v1"
            )
            self.assertEqual(
                [case.case_id for case in report.cases],
                [
                    "multi-round-tool-chain",
                    "tool-error-and-recovery",
                    "tool-cancellation-and-cap",
                ],
            )
            self.assertEqual(report.passed_cases, 3)
            self.assertEqual(report.failed_cases, 0)
            self.assertEqual(report.cancelled_count, 1)
            self.assertEqual(report.max_requests_count, 1)
            self.assertEqual(report.error_count, 1)
            self.assertEqual(report.tool_error_count, 5)

            for case in report.cases:
                with self.subTest(case=case.case_id):
                    self.assertEqual(case.status, "passed")
                    self.assertTrue(all(c.passed for c in case.trials[0].checks))

    def test_repeat_and_resume_validation_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "resume-run"
            first = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--cases",
                    "multi-round-tool-chain",
                    "--repeat",
                    "2",
                    "--variant",
                    "test-var",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            report_1 = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report_1.meta.repeats, 2)
            self.assertEqual(report_1.cases[0].pass_at_k, {"1": 1.0, "2": 1.0})
            self.assertEqual(report_1.cases[0].pass_pow_k, {"1": 1.0, "2": 1.0})
            trial_1_run_ids = report_1.cases[0].trials[0].run_ids

            # Non-empty output without --resume must fail
            reject_nonempty = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--cases",
                    "multi-round-tool-chain",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(reject_nonempty.returncode, 0)

            # --resume with mismatched variant must fail
            reject_mismatch = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--cases",
                    "multi-round-tool-chain",
                    "--resume",
                    "--variant",
                    "other-var",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(reject_mismatch.returncode, 0)

            # Simulate interrupted trial-2 and expand repeat from 2 -> 3
            ckpt_2 = out / "state" / "trials" / "multi-round-tool-chain__trial-2.json"
            ckpt_2.unlink()
            residual = out / "work" / "multi-round-tool-chain" / "trial-2" / "stale.tmp"
            residual.write_text("leftover", encoding="utf-8")

            resumed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tool-loop",
                    "--mode",
                    "fixture",
                    "--cases",
                    "multi-round-tool-chain",
                    "--repeat",
                    "3",
                    "--resume",
                    "--variant",
                    "test-var",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertFalse(residual.exists())

            report_2 = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report_2.meta.repeats, 3)
            case = report_2.cases[0]
            self.assertEqual(case.passed_count, 3)
            self.assertEqual(case.pass_at_k, {"1": 1.0, "3": 1.0})
            self.assertEqual(case.pass_pow_k, {"1": 1.0, "3": 1.0})
            self.assertEqual(case.trials[0].run_ids, trial_1_run_ids)

            records = [
                EvalTraceRecord.model_validate_json(line)
                for line in (out / "eval_traces.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            run_ids = [record.trace.run_id for record in records]
            self.assertEqual(len(run_ids), len(set(run_ids)))

    def test_fixture_only_case_is_skipped_in_real_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "real-skip"
            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-dummy-for-skip-test"}):
                report = run_evaluation(
                    suite="tool-loop",
                    mode="real",
                    output=out,
                    case_ids=("tool-cancellation-and-cap",),
                )
            self.assertEqual(report.total_cases, 1)
            self.assertEqual(report.skipped_cases, 1)
            self.assertEqual(report.failed_cases, 0)
            self.assertEqual(report.cases[0].status, "skipped")
