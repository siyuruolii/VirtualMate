import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class MemoryEvaluationTest(unittest.TestCase):
    def test_five_cases_through_application_entry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "--mode",
                    "fixture",
                    "--output",
                    directory,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            report = json.loads(
                Path(directory, "report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["suite_version"], "manual-memory/v3")
            self.assertEqual(
                [case["id"] for case in report["cases"]],
                ["restart", "isolation", "edit", "delete", "chat-no-write"],
            )
            for case in report["cases"]:
                with self.subTest(case=case["id"]):
                    self.assertEqual(case["status"], "passed")
                    self.assertTrue(case["checks"])
                    self.assertTrue(all(case["checks"].values()))
                    self.assertTrue(case["rounds"])
                    for turn in case["rounds"]:
                        trace = json.loads(
                            Path(directory, turn["trace"]).read_text(encoding="utf-8")
                        )
                        self.assertEqual(trace["model"], "fixture")
                        for text in ("无糖咖啡", "低糖豆浆", "茉莉花茶"):
                            self.assertNotIn(
                                text, json.dumps(trace, ensure_ascii=False)
                            )
                        self.assertTrue(
                            all(stage["status"] == "ok" for stage in trace["stages"])
                        )
