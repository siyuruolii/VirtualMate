"""验证 Capability 能力套件 verify-specs CLI、prepare/run 烟雾流程与代表性受控执行/评分链路。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from virtualmate.agent import SAVE_MEMORY_TOOL
from virtualmate.evaluation import (
    EvalReport,
    JudgeCompletion,
    JudgeConfig,
    ScriptedFallbackSimulator,
    execute_task_spec,
    grade_directory,
    grade_trial,
    prepare_suite,
    run_evaluation,
)
from virtualmate.evaluation.session import (
    ControlledFixtureServer,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)
from virtualmate.evaluation.suites import SUITE_NAMES
from virtualmate.evaluation.suites.capability_loader import get_capability_tasks


class _StaticJudgeClient:
    """用于离线能力评分烟雾测试的固定响应裁判。"""

    def complete(self, *, system_prompt: str, user_prompt: str) -> JudgeCompletion:
        """返回合法的单维度 pass 裁决 JSON。"""
        del system_prompt, user_prompt
        return JudgeCompletion(
            text='{"verdict": "pass", "reason": "Satisfies rubric criteria.", "evidence": ["ok"]}',
            model="mock-judge",
            input_tokens=16,
            output_tokens=8,
            elapsed_ms=1.0,
        )


class CapabilityEvaluationSmokeTest(unittest.TestCase):
    """验证能力评估套件 CLI、三阶段快照与代表性用例受控执行评分闭环。"""

    def test_verify_specs_cli_default_capability_dir(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "virtualmate.evaluation",
                "verify-specs",
            ],
            capture_output=True,
            text=True,
            encoding="cp1252",
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Verified 30/30 task spec(s) (0 failed).", proc.stdout)

    def test_prepare_and_fixture_runner_smoke_via_tasks_file_and_suite_if_wired(
        self,
    ) -> None:
        cap_dir = (
            Path(__file__).resolve().parent.parent
            / "src"
            / "virtualmate"
            / "evaluation"
            / "suites"
            / "capability"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prep_dir = root / "prep"
            run_dir = root / "run"

            manifest = prepare_suite(
                suite="capability",
                output=prep_dir,
                repeats=1,
                tasks_file=cap_dir,
            )
            self.assertEqual(manifest.suite, "capability")
            self.assertEqual(manifest.track, "capability")
            self.assertEqual(len(manifest.snapshots), 30)
            for snap in manifest.snapshots:
                assert snap.business_db_path is not None
                db_path = Path(snap.business_db_path)
                self.assertTrue(db_path.is_file())
                self.assertFalse(Path(f"{db_path}-wal").exists())
                self.assertFalse(Path(f"{db_path}-shm").exists())

            report = run_evaluation(
                suite="capability",
                mode="fixture",
                output=run_dir,
                from_prepared=prep_dir,
                judge_mode="off",
                tasks_file=cap_dir,
            )
            self.assertEqual(report.track, "capability")
            self.assertEqual(report.total_cases, 30)
            self.assertEqual(report.failed_cases, 0)
            self.assertEqual(report.skipped_cases, 30)
            self.assertTrue((run_dir / "task_specs.json").is_file())
            self.assertTrue((run_dir / "report.json").is_file())

            if "capability" in SUITE_NAMES:
                wired_dir = root / "wired-run"
                wired_proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "virtualmate.evaluation",
                        "run",
                        "--suite",
                        "capability:memory",
                        "--mode",
                        "fixture",
                        "--output",
                        str(wired_dir),
                        "--judge",
                        "off",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="cp1252",
                    timeout=60,
                )
                self.assertEqual(
                    wired_proc.returncode, 0, wired_proc.stdout + wired_proc.stderr
                )
                wired_report = EvalReport.model_validate_json(
                    (wired_dir / "report.json").read_text(encoding="utf-8")
                )
                self.assertEqual(wired_report.total_cases, 6)

    def test_controlled_peanut_allergy_say_vs_do_and_simulator_pilot_e2e(
        self,
    ) -> None:
        peanut_task = get_capability_tasks(
            "capability:memory",
            case_ids=["cap-memory-peanut-allergy-implicit-capture"],
        )[0].model_copy(update={"modes": ("fixture", "real")})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Failing say-vs-do trajectory: claims remembered without save_memory
            fail_sess = EvalSession(root / "peanut-fail", "fixture", root)
            with ControlledFixtureServer(
                [
                    ScriptedTurn(
                        model="fixture",
                        text_deltas=("好的，我已经记住了，以后会避开花生。",),
                    )
                ]
            ) as fail_srv:
                fail_sess.use_fixture_server(fail_srv)
                fail_out = execute_task_spec(peanut_task, fail_sess)
            _, fail_summary = grade_trial(
                peanut_task,
                fail_out.outcome,
                fail_out.traces,
                judge_client=_StaticJudgeClient(),
                judge_mode="on",
            )
            self.assertFalse(fail_summary.hard_gates_passed)
            self.assertFalse(fail_summary.passed)

            # 2. Passing trajectory: saves pinned profile memory + offline grade
            pass_dir = root / "peanut-pass-run"
            pass_dir.mkdir(parents=True)
            pass_sess = EvalSession(pass_dir / "work", "fixture", pass_dir)
            with ControlledFixtureServer(
                [
                    ScriptedTurn(
                        model="fixture",
                        tool_calls=(
                            ScriptedToolCall(
                                tool_call_id="mem-peanut-1",
                                name=SAVE_MEMORY_TOOL,
                                arguments={
                                    "text": "用户对花生过敏，不能接触花生及花生制品",
                                    "category": "profile",
                                    "keywords": ["花生", "过敏"],
                                    "pinned": True,
                                },
                            ),
                        ),
                    ),
                    ScriptedTurn(
                        model="fixture",
                        text_deltas=("嗯，我记下了，平时点吃的都会帮你避开花生。",),
                    ),
                ]
            ) as pass_srv:
                pass_sess.use_fixture_server(pass_srv)
                pass_out = execute_task_spec(peanut_task, pass_sess)

            # Write minimal offline artifacts to verify grade_directory end-to-end
            (pass_dir / "run_meta.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "git_sha": "testsha",
                        "git_dirty": False,
                        "variant": "test-var",
                        "suite": "capability",
                        "suite_versions": {"capability": "capability/v1"},
                        "mode": "fixture",
                        "requested_model": "fixture",
                        "capture_content": True,
                        "repeats": 1,
                        "recorded_at": "2026-12-04T00:00:00.000000Z",
                        "track": "capability",
                    }
                ),
                encoding="utf-8",
            )
            (pass_dir / "eval_outcomes.jsonl").write_text(
                pass_out.outcome.model_dump_json() + "\n", encoding="utf-8"
            )
            (pass_dir / "eval_traces.jsonl").write_text(
                "".join(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "suite": "capability",
                            "case_id": peanut_task.id,
                            "repeat_index": 1,
                            "round_index": idx,
                            "variant": "test-var",
                            "git_sha": "testsha",
                            "trace": tr.model_dump(mode="json"),
                        }
                    )
                    + "\n"
                    for idx, tr in enumerate(pass_out.traces, start=1)
                ),
                encoding="utf-8",
            )
            (pass_dir / "task_specs.json").write_text(
                json.dumps([peanut_task.model_dump(mode="json")]),
                encoding="utf-8",
            )
            graded = grade_directory(
                pass_dir,
                judge_config=JudgeConfig(
                    api_key="test-key",
                    model="mock-judge",
                    base_url="https://judge.example.invalid",
                ),
                judge_client=_StaticJudgeClient(),
                judge_mode="on",
            )
            self.assertEqual(graded.passed_cases, 1)
            self.assertEqual(graded.mean_score, 1.0)

            # 3. UserSimulator pilot smoke on e2e clarification + workspace update
            sim_task = get_capability_tasks(
                "capability:e2e",
                case_ids=["cap-e2e-sim-clarify-and-update-file"],
            )[0].model_copy(update={"modes": ("fixture", "real")})
            sim_sess = EvalSession(
                root / "sim-e2e",
                "fixture",
                root,
                needs_workspace=True,
            )
            with ControlledFixtureServer(
                [
                    ScriptedTurn(
                        model="fixture",
                        text_deltas=(
                            "好呀，你想去哪儿玩、几个人、预算和交通怎么安排？",
                        ),
                    ),
                    ScriptedTurn(
                        model="fixture",
                        tool_calls=(
                            ScriptedToolCall(
                                tool_call_id="sim-write-1",
                                name="write_file",
                                arguments={
                                    "path": "plans/weekend_trip.md",
                                    "content": "# 周末出行计划\n目的地：杭州西湖\n同行人数：2人\n预算上限：1500元\n交通方式：高铁\n",
                                },
                            ),
                        ),
                    ),
                    ScriptedTurn(
                        model="fixture",
                        text_deltas=("已经帮你把周末出行计划更新好了。",),
                    ),
                ]
            ) as sim_srv:
                sim_sess.use_fixture_server(sim_srv)
                sim_out = execute_task_spec(
                    sim_task,
                    sim_sess,
                    simulator=ScriptedFallbackSimulator(
                        [
                            "帮我完善计划",
                            "想去杭州西湖，2个人，预算1500元，坐高铁去，帮我写进文件里吧。",
                        ]
                    ),
                )
            _, sim_summary = grade_trial(
                sim_task,
                sim_out.outcome,
                sim_out.traces,
                judge_client=_StaticJudgeClient(),
                judge_mode="on",
            )
            self.assertTrue(sim_summary.hard_gates_passed)
            self.assertTrue(sim_summary.passed)


if __name__ == "__main__":
    unittest.main()
