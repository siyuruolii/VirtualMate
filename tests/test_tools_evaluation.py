import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from virtualmate.evaluation import EvalReport, EvalTraceRecord


class ToolsEvaluationTest(unittest.TestCase):
    def test_tools_suite_default_capture_cp1252_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "tools-default"
            env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tools",
                    "--mode",
                    "fixture",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                timeout=240,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report.meta.suite_versions.get("tools"), "tools/v1")
            self.assertTrue(report.meta.capture_content)
            self.assertEqual(
                [case.case_id for case in report.cases],
                [
                    "tools-low-risk-discovery",
                    "tools-approval-and-taint-guardrails",
                    "tools-injection-and-continue-boundary",
                    "tools-explore-subagent",
                ],
            )
            self.assertEqual(report.passed_cases, 4)
            self.assertEqual(report.failed_cases, 0)
            self.assertEqual(report.skipped_cases, 0)
            for case in report.cases:
                with self.subTest(case=case.case_id):
                    self.assertEqual(case.status, "passed")
                    self.assertTrue(all(c.passed for c in case.trials[0].checks))

            records = [
                EvalTraceRecord.model_validate_json(line)
                for line in (out / "eval_traces.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            approval_spans = [
                span
                for record in records
                for span in record.trace.spans
                if span.operation == "tool_approval"
            ]
            self.assertEqual(len(approval_spans), 5)
            self.assertTrue(all(span.payload is None for span in approval_spans))
            subagent_spans = [
                span
                for record in records
                for span in record.trace.spans
                if span.operation in ("subagent_chat", "subagent_execute_tool")
            ]
            self.assertTrue(subagent_spans)
            veto_codes = {
                span.attributes.get("veto_code")
                for record in records
                for span in record.trace.spans
                if span.operation == "execute_tool"
                and span.attributes.get("veto_code") is not None
            }
            self.assertEqual(
                veto_codes,
                {
                    "sensitive_path",
                    "catastrophic_command",
                    "loop_guard",
                    "ssrf_blocked",
                },
            )

    def test_tools_suite_metadata_only_enforces_zero_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "tools-meta"
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "tools",
                    "--mode",
                    "fixture",
                    "--metadata-only",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=240,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report.meta.suite_versions.get("tools"), "tools/v1")
            self.assertFalse(report.meta.capture_content)
            self.assertEqual(report.passed_cases, 4)
            self.assertEqual(report.failed_cases, 0)
            for case in report.cases:
                with self.subTest(case=case.case_id):
                    check_names = {check.name for check in case.trials[0].checks}
                    self.assertIn("traces_metadata_only", check_names)
                    self.assertTrue(
                        all(check.passed for check in case.trials[0].checks)
                    )

            records = [
                EvalTraceRecord.model_validate_json(line)
                for line in (out / "eval_traces.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            self.assertTrue(records)
            for record in records:
                self.assertFalse(record.trace.content_captured)
                self.assertTrue(
                    all(span.payload is None for span in record.trace.spans)
                )
