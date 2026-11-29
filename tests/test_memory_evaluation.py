import json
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


class MemoryEvaluationTest(unittest.TestCase):
    def test_memory_v5_cases_default_capture_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "eval-out"
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "memory",
                    "--mode",
                    "fixture",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=600,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)

            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report.meta.suite, "memory")
            self.assertEqual(report.meta.suite_versions.get("memory"), "memory/v5")
            self.assertTrue(report.meta.capture_content)
            self.assertEqual(report.human_review, "not_applicable")
            self.assertEqual(report.total_cases, 12)
            self.assertEqual(report.passed_cases, 12)
            self.assertEqual(report.failed_cases, 0)
            self.assertEqual(
                [case.case_id for case in report.cases],
                [
                    "restart",
                    "isolation",
                    "edit",
                    "delete",
                    "admission-and-noise-guard",
                    "ttl-and-source-trace",
                    "dedup-merge-and-soft-archive",
                    "note-expiry-and-restore",
                    "two-tier-recall-and-overflow",
                    "history-search-across-compaction",
                    "pre-compaction-flush",
                    "controlled-consolidation",
                ],
            )
            for case in report.cases:
                with self.subTest(case=case.case_id):
                    self.assertEqual(case.status, "passed")
                    self.assertTrue(case.all_passed)
                    self.assertEqual(case.pass_rate, 1.0)
                    self.assertEqual(case.pass_at_k, {"1": 1.0})
                    self.assertEqual(case.pass_pow_k, {"1": 1.0})
                    self.assertTrue(case.trials[0].checks)
                    self.assertTrue(all(c.passed for c in case.trials[0].checks))

            records = [
                EvalTraceRecord.model_validate_json(line)
                for line in (out / "eval_traces.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            self.assertTrue(records)
            for record in records:
                self.assertTrue(record.trace.content_captured)

    def test_memory_v5_metadata_only_enforces_zero_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "eval-meta"
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "run",
                    "--suite",
                    "memory",
                    "--mode",
                    "fixture",
                    "--metadata-only",
                    "--output",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=600,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            report = EvalReport.model_validate_json(
                (out / "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report.meta.suite_versions.get("memory"), "memory/v5")
            self.assertFalse(report.meta.capture_content)
            self.assertEqual(report.passed_cases, 12)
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
            for case_id in ("restart", "isolation"):
                case_traces = [r.trace for r in records if r.case_id == case_id]
                db_path = out / "work" / case_id / "trial-1" / "traces.sqlite3"
                assert_metadata_only(
                    db_path,
                    case_traces,
                    ("无糖咖啡", "小岚", "阿衡"),
                )
            raw_meta = json.loads((out / "run_meta.json").read_text(encoding="utf-8"))
            self.assertFalse(raw_meta["capture_content"])
