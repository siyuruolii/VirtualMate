import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from virtualmate.evaluation import (
    EvalReport,
    EvalTraceRecord,
    assert_metadata_only,
)

SENSITIVE_TEXTS = (
    "小岚",
    "阿衡",
    "沈清",
    "温和",
    "冷峻",
    "草药",
    "仅界面展示摘要",
    "师兄",
    "师弟",
    "上周去北山采药",
    "我喜欢乌龙茶",
    "前辈",
    "后辈",
    "现在几点",
)


class RoleEvaluationTest(unittest.TestCase):
    def test_four_role_cases_default_capture_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "role-capture"
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "role",
                    "--mode",
                    "fixture",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                report.meta.suite_versions.get("role"), "role-interaction/v2"
            )
            self.assertTrue(report.meta.capture_content)
            self.assertEqual(report.human_review, "not_applicable")
            self.assertEqual(
                [case.case_id for case in report.cases],
                [
                    "persona-contrast",
                    "relationship-dialogue",
                    "edit-next-turn",
                    "persona-with-tool",
                ],
            )
            for case in report.cases:
                with self.subTest(case=case.case_id):
                    self.assertEqual(case.status, "passed")
                    self.assertTrue(case.trials[0].checks)
                    self.assertTrue(all(c.passed for c in case.trials[0].checks))

            records = [
                EvalTraceRecord.model_validate_json(line)
                for line in (out / "eval_traces.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            tool_records = [r for r in records if r.case_id == "persona-with-tool"]
            self.assertEqual(len(tool_records), 1)
            tool_spans = [
                s for s in tool_records[0].trace.spans if s.operation == "execute_tool"
            ]
            self.assertEqual([s.tool_name for s in tool_spans], ["get_local_time"])
            self.assertIsNotNone(tool_spans[0].payload)

    def test_four_role_cases_metadata_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "role-meta"
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "role",
                    "--mode",
                    "fixture",
                    "--metadata-only",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertFalse(report.meta.capture_content)
            self.assertEqual(report.passed_cases, 4)

            records = [
                EvalTraceRecord.model_validate_json(line)
                for line in (out / "eval_traces.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            for case in report.cases:
                case_traces = [r.trace for r in records if r.case_id == case.case_id]
                db_path = out / "work" / case.case_id / "trial-1" / "traces.sqlite3"
                assert_metadata_only(db_path, case_traces, SENSITIVE_TEXTS)
