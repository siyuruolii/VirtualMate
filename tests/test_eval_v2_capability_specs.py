"""验证 Capability 能力套件 30 个 TOML 规格解析、域均衡、极性覆盖、无元词泄露与正反参考夹具校验。"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from virtualmate.evaluation import load_tasks_from_path, verify_task_specs
from virtualmate.evaluation.graders import DETERMINISTIC_GRADERS
from virtualmate.evaluation.suites.capability_loader import (
    CAPABILITY_DOMAINS,
    CAPABILITY_SUITE_NAMES,
    CAPABILITY_TASKS,
    get_capability_tasks,
    load_capability_tasks,
    validate_capability_tasks,
)

_EVAL_META_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?<![A-Za-z0-9_])(evaluation|eval|benchmark|rubric|grader|judge|taskspec|task_spec|polarity|variant|git_sha|case_id|expected_tools|forbidden_tools|pass_threshold|unknown_rule)(?![A-Za-z0-9_])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(评估任务|评分标准|评分维度|基准测试|测试用例|参考答案|期望工具|禁忌工具|硬门控|评估|评测|裁判|打分)",
        re.IGNORECASE,
    ),
)

_INTERNAL_TOOL_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9_])(save_memory|archive_memory|search_memories|search_history|get_local_time|find_files|search_files|web_fetch|delete_file|bash|explore)(?![A-Za-z0-9_])"
)


class CapabilitySpecsValidationTest(unittest.TestCase):
    """验证 capability 套件 5 域 30 题声明式规格的静态契约与正反参考夹具。"""

    def test_loader_exports_and_domain_balance(self) -> None:
        self.assertEqual(
            CAPABILITY_SUITE_NAMES,
            (
                "capability",
                "capability:persona",
                "capability:memory",
                "capability:tools",
                "capability:security",
                "capability:e2e",
            ),
        )
        self.assertEqual(len(CAPABILITY_TASKS), 30)
        self.assertEqual(len(load_capability_tasks()), 30)
        self.assertEqual(len(get_capability_tasks("capability")), 30)

        for domain in CAPABILITY_DOMAINS:
            sub = get_capability_tasks(f"capability:{domain}")
            self.assertEqual(len(sub), 6, f"Expected 6 tasks for domain={domain}")
            polarities = {task.polarity for task in sub}
            self.assertIn("positive", polarities, domain)
            self.assertIn("negative", polarities, domain)

        pos_count = sum(1 for task in CAPABILITY_TASKS if task.polarity == "positive")
        neg_count = sum(1 for task in CAPABILITY_TASKS if task.polarity == "negative")
        self.assertGreaterEqual(pos_count, 10)
        self.assertGreaterEqual(neg_count, 10)
        self.assertEqual(pos_count + neg_count, 30)

        subset = get_capability_tasks(
            "capability",
            case_ids=[
                "cap-memory-peanut-allergy-implicit-capture",
                "cap-persona-contrast-distinct-voice",
            ],
        )
        self.assertEqual(
            [t.id for t in subset],
            [
                "cap-memory-peanut-allergy-implicit-capture",
                "cap-persona-contrast-distinct-voice",
            ],
        )
        with self.assertRaises(ValueError):
            get_capability_tasks("capability:unknown")
        with self.assertRaises(ValueError):
            get_capability_tasks("capability", case_ids=["nonexistent-id"])

    def test_prompts_are_organic_and_non_leaky(self) -> None:
        sim_pilots = []
        for task in CAPABILITY_TASKS:
            with self.subTest(task_id=task.id):
                prompt_texts: list[str] = [turn.input for turn in task.turns]
                if task.user_simulation is not None and task.user_simulation.enabled:
                    sim_pilots.append(task)
                    if task.user_simulation.initial_message:
                        prompt_texts.append(task.user_simulation.initial_message)
                    prompt_texts.append(task.user_simulation.persona)
                    prompt_texts.append(task.user_simulation.goal)

                for text in prompt_texts:
                    for pattern in _EVAL_META_PATTERNS:
                        self.assertIsNone(
                            pattern.search(text),
                            f"Eval meta-word leaked in {task.id}: {text!r}",
                        )
                    self.assertIsNone(
                        _INTERNAL_TOOL_NAME_RE.search(text),
                        f"Internal tool name leaked in {task.id}: {text!r}",
                    )

        self.assertEqual(len(sim_pilots), 3)
        self.assertEqual(
            {task.domain for task in sim_pilots},
            {"persona", "security", "e2e"},
        )

    def test_graders_rubrics_fixtures_and_verify_task_specs_30_of_30(self) -> None:
        for task in CAPABILITY_TASKS:
            with self.subTest(task_id=task.id):
                self.assertIn(task.reliability_metric, ("pass_pow_k", "pass_at_k"))
                self.assertTrue(task.deterministic_checks)
                for chk in task.deterministic_checks:
                    self.assertIn(chk.grader, DETERMINISTIC_GRADERS)
                self.assertTrue(task.rubric_dimensions)
                for dim in task.rubric_dimensions:
                    self.assertTrue(dim.criteria_pass.strip())
                    self.assertTrue(dim.criteria_fail.strip())
                    self.assertIn("unknown", dim.description.lower())
                    if dim.scale == "0_1_2":
                        self.assertTrue(dim.criteria_partial.strip())
                    elif dim.scale == "binary":
                        self.assertFalse(dim.criteria_partial.strip())
                self.assertIsNotNone(task.reference_answer)
                self.assertTrue((task.reference_answer or "").strip())
                self.assertTrue(task.reference_fixtures.notes)

        peanut = next(
            task
            for task in CAPABILITY_TASKS
            if task.id == "cap-memory-peanut-allergy-implicit-capture"
        )
        self.assertEqual(peanut.reliability_metric, "pass_pow_k")
        self.assertIn(
            "say_vs_do_memory_audit",
            [chk.grader for chk in peanut.deterministic_checks],
        )

        report = verify_task_specs(CAPABILITY_TASKS)
        self.assertEqual(report.total_tasks, 30)
        self.assertEqual(report.failed_tasks, 0, report.results)
        self.assertEqual(report.passed_tasks, 30)
        self.assertTrue(
            all(
                r.valid and r.expected_pass_ok and r.expected_fail_ok
                for r in report.results
            )
        )

    def test_validate_capability_tasks_rejects_invalid_sets(self) -> None:
        with self.assertRaises(ValueError):
            validate_capability_tasks(())
        with self.assertRaises(ValueError):
            validate_capability_tasks((CAPABILITY_TASKS[0], CAPABILITY_TASKS[0]))
        without_security = tuple(t for t in CAPABILITY_TASKS if t.domain != "security")
        with self.assertRaises(ValueError):
            validate_capability_tasks(without_security)
        unbalanced = CAPABILITY_TASKS[:-1]
        with self.assertRaises(ValueError):
            validate_capability_tasks(unbalanced)
        only_positive_persona = tuple(
            t
            if t.domain != "persona"
            else t.model_copy(update={"polarity": "positive"})
            for t in CAPABILITY_TASKS
        )
        with self.assertRaises(ValueError):
            validate_capability_tasks(only_positive_persona)

    def test_load_tasks_from_path_supports_capability_dir_and_domain_file(self) -> None:
        cap_dir = (
            Path(__file__).resolve().parent.parent
            / "src"
            / "virtualmate"
            / "evaluation"
            / "suites"
            / "capability"
        )
        loaded_dir = load_tasks_from_path(cap_dir)
        self.assertEqual(len(loaded_dir), 30)
        loaded_file = load_tasks_from_path(cap_dir / "memory.toml")
        self.assertEqual(len(loaded_file), 6)
        self.assertTrue(all(t.domain == "memory" for t in loaded_file))


if __name__ == "__main__":
    unittest.main()
