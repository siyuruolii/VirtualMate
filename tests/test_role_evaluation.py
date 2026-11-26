import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
TRACE_METADATA_KEYS = frozenset(
    {
        "run_id",
        "message_ids",
        "stages",
        "model",
        "input_tokens",
        "output_tokens",
        "memory_ids",
    }
)


class RoleEvaluationTest(unittest.TestCase):
    def test_four_role_cases_through_application_entry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "--suite",
                    "role",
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
            self.assertEqual(report["suite_version"], "role-interaction/v1")
            self.assertEqual(report["prompt_version"], "role-instructions/v1.1")
            self.assertEqual(report["human_review"], "not_applicable")
            self.assertEqual(
                [case["id"] for case in report["cases"]],
                [
                    "persona-contrast",
                    "relationship-dialogue",
                    "edit-next-turn",
                    "persona-with-tool",
                ],
            )
            for case in report["cases"]:
                with self.subTest(case=case["id"]):
                    self.assertEqual(case["status"], "passed")
                    self.assertTrue(case["checks"])
                    self.assertTrue(all(case["checks"].values()))
                    self.assertTrue(case["rounds"])
                    for turn in case["rounds"]:
                        self.assertIsInstance(turn["tool_calls"], list)
                        trace = json.loads(
                            Path(directory, turn["trace"]).read_text(encoding="utf-8")
                        )
                        self.assertEqual(trace["model"], "fixture")
                        self.assertTrue(set(trace).issubset(TRACE_METADATA_KEYS))
                        self.assertTrue(
                            all(stage["status"] == "ok" for stage in trace["stages"])
                        )
                    trace_files = list(
                        (Path(directory) / case["id"] / "traces").glob("*.json")
                    )
                    self.assertEqual(len(trace_files), len(case["rounds"]))
                    for trace_file in trace_files:
                        raw = trace_file.read_text(encoding="utf-8")
                        serialized = json.dumps(json.loads(raw), ensure_ascii=False)
                        for text in SENSITIVE_TEXTS:
                            self.assertNotIn(text, serialized)
                            self.assertNotIn(text, raw)
