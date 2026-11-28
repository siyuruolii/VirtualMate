import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from virtualmate.evaluation import EvalReport


class ContextEvaluationTest(unittest.TestCase):
    def test_context_suite_default_capture_cp1252_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "context-default"
            # Verify leaked host VIRTUALMATE_MODEL_CONTEXT_WINDOW does not break EvalSession determinism
            env = {
                **os.environ,
                "PYTHONIOENCODING": "cp1252",
                "VIRTUALMATE_MODEL_CONTEXT_WINDOW": "200000",
            }
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "context",
                    "--mode",
                    "fixture",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                timeout=480,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report.meta.suite_versions.get("context"), "context/v2")
            self.assertEqual(
                [case.case_id for case in report.cases],
                [
                    "tool-pruning-below-watermark",
                    "tool-pruning-watermark-reclaim",
                    "compaction-after-pruning-escalation",
                    "compaction-chained-rolling-and-restart",
                    "compaction-overflow-recovery",
                    "compaction-failure-fallback-and-cancel",
                ],
            )
            self.assertEqual(report.passed_cases, 6)
            self.assertEqual(report.failed_cases, 0)
            self.assertEqual(report.skipped_cases, 0)
            for case in report.cases:
                with self.subTest(case=case.case_id):
                    self.assertEqual(case.status, "passed")
                    self.assertTrue(all(c.passed for c in case.trials[0].checks))

    def test_context_suite_metadata_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "context-meta"
            env = {**os.environ, "VIRTUALMATE_MODEL_CONTEXT_WINDOW": "200000"}
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "context",
                    "--mode",
                    "fixture",
                    "--metadata-only",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=480,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report.meta.suite_versions.get("context"), "context/v2")
            self.assertFalse(report.meta.capture_content)
            self.assertEqual(report.passed_cases, 6)
            self.assertEqual(report.failed_cases, 0)
            for case in report.cases:
                with self.subTest(case=case.case_id):
                    check_names = {check.name for check in case.trials[0].checks}
                    self.assertIn("traces_metadata_only", check_names)
                    self.assertTrue(
                        all(check.passed for check in case.trials[0].checks)
                    )
