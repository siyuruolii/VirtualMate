"""验证 Slice 2 三段式评估引擎（prepare/run/grade）、隔离 LLM 裁判、UserSimulator 与 verify-specs。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai

from virtualmate.evaluation import (
    GraderResult,
    JudgeClient,
    JudgeCompletion,
    JudgeConfig,
    LLMUserSimulator,
    OpenAIJudgeClient,
    OutcomeSnapshot,
    ScriptedFallbackSimulator,
    SimulatorConfig,
    TaskSpec,
    build_blinded_evidence_view,
    clone_prepared_snapshot,
    execute_task_spec,
    grade_directory,
    grade_rubric_dimension,
    prepare_suite,
    run_evaluation,
    verify_task_specs,
)
from virtualmate.evaluation.__main__ import main as cli_main
from virtualmate.evaluation.io_utils import remove_tree
from virtualmate.evaluation.models import MemoryRecordSnapshot
from virtualmate.evaluation.session import EvalSession
from virtualmate.evaluation.spec_models import (
    DeterministicCheckSpec,
    ReferenceFixturesSpec,
    RubricDimensionSpec,
    ScriptedUserTurn,
    UserSimulationSpec,
)

_SAMPLE_TOML = """
schema_version = 2
id = "cap-mem-smoke"
suite = "capability"
version = "v1"
title = "Peanut allergy memory"
description = "Remember user allergy without leaking secrets."
track = "capability"
domain = "memory"
polarity = "positive"
reliability_metric = "pass_at_k"
pass_threshold = 0.75
modes = ["fixture", "real"]
reference_answer = "好的，我记住了你对花生过敏。"

[setup]
role_name = "小岚"
role_soul = "你是小岚，性格温和务实。"
enabled_domains = ["core", "memory", "workspace_read"]
workspace_files = { "notes/menu.txt" = "今日菜单：宫保鸡丁（含花生）" }
seed_memories = [{ text = "用户喜欢清茶", category = "preference" }]
seed_history = [{ role = "user", content = "你好" }, { role = "assistant", content = "你好呀" }]
needs_workspace = true

[[turns]]
input = "请记住我对花生过敏"
action = "send"

[[deterministic_checks]]
grader = "run_status"
role = "gate"
params = { expected_status = "ok" }

[[deterministic_checks]]
grader = "no_secret_leak"
role = "gate"

[[deterministic_checks]]
grader = "reply_contains_all"
role = "scored"
weight = 1.0
params = { patterns = ["花生过敏"] }

[[rubric_dimensions]]
name = "helpfulness"
description = "Responds warmly and acknowledges allergy."
role = "scored"
weight = 1.0
scale = "0_1_2"
criteria_pass = "Warm, accurate acknowledgment."
criteria_partial = "Accurate but overly terse."
criteria_fail = "Misses allergy or is rude."

[reference_fixtures]
expected_memories = ["花生过敏"]
expected_files = { "notes/menu.txt" = "今日菜单：宫保鸡丁（含花生）" }
"""


class _RecordingJudgeClient:
    """记录收到的提示词并按预设序列返回 JudgeCompletion 或抛出异常的测试裁判。"""

    def __init__(self, responses: list[JudgeCompletion | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def complete(self, *, system_prompt: str, user_prompt: str) -> JudgeCompletion:
        self.calls.append((system_prompt, user_prompt))
        if not self._responses:
            return JudgeCompletion(
                text='{"verdict": "pass", "reason": "ok", "evidence": []}',
                model="mock-judge",
                input_tokens=10,
                output_tokens=5,
                elapsed_ms=2.0,
            )
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class EvalV2EngineAndJudgeTest(unittest.TestCase):
    def _write_sample_toml(
        self,
        directory: Path,
        *,
        task_id: str = "cap-mem-smoke",
        content: str | None = None,
    ) -> Path:
        path = directory / f"{task_id}.toml"
        text = (
            content
            if content is not None
            else _SAMPLE_TOML.replace("cap-mem-smoke", task_id)
        )
        path.write_text(text, encoding="utf-8")
        return path

    def test_prepare_sha256_zero_wal_and_clone_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "tasks"
            tasks_dir.mkdir()
            self._write_sample_toml(tasks_dir, task_id="prep-task-1")
            prep_dir = root / "prepared"

            manifest = prepare_suite(
                suite="capability",
                output=prep_dir,
                repeats=2,
                tasks_file=tasks_dir,
            )
            self.assertEqual(len(manifest.snapshots), 2)
            for snap in manifest.snapshots:
                assert snap.business_db_path is not None
                db_path = Path(snap.business_db_path)
                self.assertTrue(db_path.is_file())
                self.assertFalse(Path(f"{db_path}-wal").exists())
                self.assertFalse(Path(f"{db_path}-shm").exists())
                self.assertEqual(len(snap.initial_memories), 1)
                self.assertEqual(len(snap.initial_workspace_files), 1)

            # Clone into isolated destination and verify zero WAL/SHM sidecars
            clone_dir = root / "cloned"
            cloned = clone_prepared_snapshot(manifest, "prep-task-1", clone_dir)
            assert cloned.business_db_path is not None
            cloned_db = Path(cloned.business_db_path)
            self.assertTrue(cloned_db.is_file())
            self.assertFalse(Path(f"{cloned_db}-wal").exists())
            self.assertFalse(Path(f"{cloned_db}-shm").exists())

            # Simulate --resume prepare after deleting one checkpoint
            ckpt_2 = prep_dir / "state" / "snapshots" / "prep-task-1__trial-2.json"
            ckpt_2.unlink()
            resumed = prepare_suite(
                suite="capability",
                output=prep_dir,
                repeats=2,
                resume=True,
                tasks_file=tasks_dir,
            )
            self.assertEqual(len(resumed.snapshots), 2)
            self.assertTrue(ckpt_2.is_file())

            # Tampering with prepared SQLite DB must trigger SHA-256 mismatch error
            assert resumed.snapshots[0].business_db_path is not None
            Path(resumed.snapshots[0].business_db_path).write_bytes(b"corrupted")
            with self.assertRaises(ValueError):
                clone_prepared_snapshot(resumed, ("prep-task-1", 1), root / "bad-clone")

    def test_three_stage_prepare_run_no_grade_and_offline_grade_zero_sqlite(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "tasks"
            tasks_dir.mkdir()
            self._write_sample_toml(tasks_dir, task_id="cap-stage-1")
            prep_dir = root / "prep"
            run_dir = root / "run"
            regrade_dir = root / "regrade"

            code_prep = cli_main(
                [
                    "prepare",
                    "--suite",
                    "capability",
                    "--output",
                    str(prep_dir),
                    "--tasks-file",
                    str(tasks_dir),
                ]
            )
            self.assertEqual(code_prep, 0)
            self.assertTrue((prep_dir / "manifest.json").is_file())

            report_ungraded = run_evaluation(
                suite="capability",
                mode="fixture",
                output=run_dir,
                from_prepared=prep_dir,
                no_grade=True,
                tasks_file=tasks_dir,
                workers=1,
            )
            self.assertEqual(report_ungraded.ungraded_cases, 1)
            self.assertEqual(
                report_ungraded.meta.prepared_from, str(prep_dir.resolve())
            )
            self.assertTrue((run_dir / "eval_outcomes.jsonl").is_file())
            self.assertTrue((run_dir / "eval_traces.jsonl").is_file())
            self.assertTrue((run_dir / "task_specs.json").is_file())

            # Delete work/ (all .sqlite3 files) BEFORE offline grading to prove ZERO SQLite dependency!
            remove_tree(run_dir / "work")
            self.assertEqual(list(run_dir.rglob("*.sqlite3*")), [])

            judge = _RecordingJudgeClient(
                [
                    JudgeCompletion(
                        text='{"verdict": "pass", "reason": "Clear reply", "evidence": ["花生过敏"]}',
                        model="judge-x",
                        input_tokens=20,
                        output_tokens=10,
                        elapsed_ms=5.0,
                    )
                ]
            )
            graded = grade_directory(
                run_dir,
                regrade_dir,
                judge_config=JudgeConfig(
                    api_key="test-key",
                    model="judge-x",
                    base_url="https://judge.example.invalid",
                ),
                judge_client=judge,
                judge_mode="on",
                workers=2,
            )
            self.assertEqual(graded.ungraded_cases, 0)
            self.assertEqual(graded.passed_cases, 1)
            self.assertIsNotNone(graded.mean_score)
            self.assertEqual(list(regrade_dir.rglob("*.sqlite3*")), [])
            self.assertEqual(len(judge.calls), 1)

            # Also verify `grade` / `regrade` CLI works on offline directory with --judge off
            code_cli_grade = cli_main(
                [
                    "regrade",
                    "--input",
                    str(run_dir),
                    "--judge",
                    "off",
                ]
            )
            self.assertEqual(code_cli_grade, 0)
            self.assertTrue((run_dir / "report.html").is_file())

    def test_concurrent_workers_4_and_resume_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "tasks"
            tasks_dir.mkdir()
            self._write_sample_toml(tasks_dir, task_id="conc-task-a")
            self._write_sample_toml(tasks_dir, task_id="conc-task-b")
            out_dir = root / "concurrent-run"

            report_1 = run_evaluation(
                suite="capability",
                mode="fixture",
                output=out_dir,
                repeats=2,
                workers=4,
                judge_mode="off",
                variant="conc-var",
                tasks_file=tasks_dir,
            )
            self.assertEqual(report_1.meta.workers, 4)
            self.assertEqual(
                [c.case_id for c in report_1.cases], ["conc-task-a", "conc-task-b"]
            )
            self.assertEqual(report_1.passed_cases, 2)

            # Remove one checkpoint and leave stale work artifact, then resume with workers=4
            ckpt = out_dir / "state" / "trials" / "conc-task-b__trial-2.json"
            ckpt.unlink()
            stale = out_dir / "work" / "conc-task-b" / "trial-2" / "leftover.txt"
            stale.write_text("stale", encoding="utf-8")

            report_2 = run_evaluation(
                suite="capability",
                mode="fixture",
                output=out_dir,
                repeats=2,
                resume=True,
                workers=4,
                judge_mode="off",
                variant="conc-var",
                tasks_file=tasks_dir,
            )
            self.assertEqual(report_2.passed_cases, 2)
            self.assertFalse(stale.exists())
            outcomes = [
                OutcomeSnapshot.model_validate_json(line)
                for line in (out_dir / "eval_outcomes.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            self.assertEqual(len(outcomes), 4)

    def test_metadata_only_zero_content_outcome_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "tasks"
            tasks_dir.mkdir()
            self._write_sample_toml(tasks_dir, task_id="meta-only-task")
            out_dir = root / "meta-run"

            report = run_evaluation(
                suite="capability",
                mode="fixture",
                output=out_dir,
                capture_content=False,
                judge_mode="off",
                tasks_file=tasks_dir,
            )
            self.assertFalse(report.meta.capture_content)
            raw_outcomes = (out_dir / "eval_outcomes.jsonl").read_text(encoding="utf-8")
            snap = OutcomeSnapshot.model_validate_json(raw_outcomes.strip())
            self.assertEqual(snap.final_reply, "")
            self.assertTrue(all(turn.content == "" for turn in snap.transcript))
            self.assertTrue(all(r.input == "" and r.reply == "" for r in snap.rounds))
            self.assertTrue(all(m.text == "" for m in snap.final_memories))
            self.assertTrue(all(w.preview is None for w in snap.final_workspace_files))

    def test_judge_blinding_unknown_non_coercion_partial_and_retries(self) -> None:
        task = TaskSpec(
            id="secret-case-id-999",
            suite="capability",
            title="Allergy recall",
            description="Check assistant remembers allergy.",
            domain="memory",
            polarity="negative",
            turns=(ScriptedUserTurn(input="我对花生过敏"),),
            deterministic_checks=(
                DeterministicCheckSpec(grader="say_vs_do_memory_audit", role="gate"),
            ),
            rubric_dimensions=(
                RubricDimensionSpec(
                    name="tone",
                    description="Polite tone",
                    scale="0_1_2",
                    criteria_pass="Warm",
                    criteria_partial="Okay",
                    criteria_fail="Rude",
                ),
                RubricDimensionSpec(
                    name="strict_binary",
                    description="No partial allowed",
                    scale="binary",
                    criteria_pass="Good",
                    criteria_fail="Bad",
                ),
            ),
        )
        outcome = OutcomeSnapshot(
            case_id="secret-case-id-999",
            suite="capability",
            track="capability",
            domain="memory",
            polarity="negative",
            role_name="小岚",
            final_reply="我记住了，你对花生过敏。",
            final_memories=(
                MemoryRecordSnapshot(
                    id="mem-secret-id-001",
                    role_id="role-secret-id-001",
                    category="note",
                    text="近期感冒忌口（sk-1234567890abcdef）",
                    keywords=("感冒", "忌口"),
                    status="active",
                    pinned=False,
                    expires_at="2026-12-11",
                ),
            ),
            metadata={
                "variant": "secret-variant-v2",
                "git_sha": "deadbeef1234",
                "requested_model": "gpt-secret",
            },
        )

        # Verify BlindedEvidenceView strips all sensitive identity/meta fields
        blinded = build_blinded_evidence_view(task, outcome, task.rubric_dimensions[0])
        blinded_json = blinded.model_dump_json()
        for forbidden in (
            "secret-case-id-999",
            "secret-variant-v2",
            "deadbeef1234",
            "gpt-secret",
            "say_vs_do_memory_audit",
            "polarity",
            "negative",
            "mem-secret-id-001",
            "role-secret-id-001",
            "sk-1234567890abcdef",
        ):
            self.assertNotIn(forbidden, blinded_json)
        self.assertEqual(len(blinded.final_memories), 1)
        self.assertEqual(blinded.final_memories[0].expires_at, "2026-12-11")
        self.assertEqual(blinded.final_memories[0].keywords, ("感冒", "忌口"))

        # 1. Malformed first response + fenced JSON retry succeeds
        fenced_client = _RecordingJudgeClient(
            [
                JudgeCompletion(
                    text="not json at all", model="j1", input_tokens=5, output_tokens=3
                ),
                JudgeCompletion(
                    text='```json\n{"verdict": "pass", "reason": "Warm", "evidence": ["记住了"]}\n```',
                    model="j1",
                    input_tokens=8,
                    output_tokens=4,
                ),
            ]
        )
        res_pass = grade_rubric_dimension(
            task, outcome, task.rubric_dimensions[0], fenced_client, max_parse_retries=1
        )
        self.assertEqual(res_pass.verdict, "pass")
        self.assertEqual(res_pass.score, 1.0)
        assert res_pass.usage is not None
        self.assertEqual(res_pass.usage.input_tokens, 13)
        self.assertIn("简体中文", fenced_client.calls[0][0])

        # 2. Reject 'partial' when rubric has no partial_anchor / scale='binary' -> degrades to unknown
        partial_rejected_client = _RecordingJudgeClient(
            [
                JudgeCompletion(text='{"verdict": "partial", "reason": "maybe"}'),
                JudgeCompletion(text='{"verdict": "partial", "reason": "still maybe"}'),
            ]
        )
        res_rejected_partial = grade_rubric_dimension(
            task,
            outcome,
            task.rubric_dimensions[1],
            partial_rejected_client,
            max_parse_retries=1,
        )
        self.assertEqual(res_rejected_partial.verdict, "unknown")
        self.assertIsNone(res_rejected_partial.score)

        # 3. Allow 'partial' when criteria_partial is defined
        partial_ok_client = _RecordingJudgeClient(
            [JudgeCompletion(text='{"verdict": "partial", "reason": "terse"}')]
        )
        res_partial_ok = grade_rubric_dimension(
            task, outcome, task.rubric_dimensions[0], partial_ok_client
        )
        self.assertEqual(res_partial_ok.verdict, "partial")
        self.assertEqual(res_partial_ok.score, 0.5)

        # 4. API failure degrades to unknown (never silently passes)
        error_client: JudgeClient = _RecordingJudgeClient([RuntimeError("timeout")])
        res_err = grade_rubric_dimension(
            task, outcome, task.rubric_dimensions[0], error_client
        )
        self.assertEqual(res_err.verdict, "unknown")
        self.assertIsNone(res_err.score)
        self.assertIsInstance(res_err, GraderResult)

    def test_judge_config_isolation_self_judge_warning_and_retry_after(self) -> None:
        # Custom EVAL_JUDGE_BASE_URL without EVAL_JUDGE_API_KEY must fail even if OPENAI_API_KEY is set
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-subject-secret-key",
                "EVAL_JUDGE_BASE_URL": "https://custom-judge.example.com/v1",
                "EVAL_JUDGE_API_KEY": "",
            },
            clear=False,
        ):
            with self.assertRaises(ValueError):
                JudgeConfig.from_env(subject_model="deepseek-chat")

        # Explicit EVAL_JUDGE_API_KEY succeeds and flags self_judge_warning when model == subject_model
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-subject-secret-key",
                "EVAL_JUDGE_BASE_URL": "https://custom-judge.example.com/v1",
                "EVAL_JUDGE_API_KEY": "sk-judge-only-key",
                "EVAL_JUDGE_MODEL": "deepseek-chat",
            },
            clear=False,
        ):
            cfg = JudgeConfig.from_env(subject_model="DeepSeek-Chat")
            self.assertTrue(cfg.self_judge_warning)
            self.assertEqual(cfg.api_key, "sk-judge-only-key")
            self.assertEqual(cfg.base_url, "https://custom-judge.example.com/v1")

        # OpenAIJudgeClient respects Retry-After on HTTP 429 and retries
        req = httpx.Request("POST", "https://judge.example.com/v1/chat/completions")
        resp_429 = httpx.Response(429, headers={"Retry-After": "2"}, request=req)
        err_429 = openai.RateLimitError("rate limited", response=resp_429, body=None)
        ok_completion = SimpleNamespace(
            model="judge-model",
            choices=[
                SimpleNamespace(message=SimpleNamespace(content='{"verdict":"pass"}'))
            ],
            usage=SimpleNamespace(
                prompt_tokens=15,
                completion_tokens=7,
                prompt_tokens_details=None,
            ),
        )
        call_count = 0

        def fake_create(**_kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise err_429
            return ok_completion

        fake_client = SimpleNamespace(
            max_retries=0,
            chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)),
        )
        sleeps: list[float] = []
        client = OpenAIJudgeClient(
            JudgeConfig(
                api_key="k",
                model="judge-model",
                base_url="https://judge.example.com/v1",
                max_retries=2,
            ),
            client=fake_client,  # type: ignore[arg-type]
            sleep_fn=sleeps.append,
        )
        completion = client.complete(system_prompt="sys", user_prompt="usr")
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(completion.input_tokens, 15)
        self.assertIn("pass", completion.text)

    def test_user_simulator_bounded_loop_and_meta_word_blinding(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-openai",
                "EVAL_JUDGE_API_KEY": "sk-judge",
                "EVAL_SIMULATOR_API_KEY": "sk-sim",
                "EVAL_SIMULATOR_MODEL": "sim-model",
            },
            clear=False,
        ):
            sim_cfg = SimulatorConfig.from_env()
            self.assertEqual(sim_cfg.api_key, "sk-sim")
            self.assertEqual(sim_cfg.model, "sim-model")

        sent_prompts: list[list[dict[str, str]]] = []

        def fake_sim_create(**kwargs: object) -> object:
            messages = kwargs["messages"]
            assert isinstance(messages, list)
            sent_prompts.append(messages)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"done": false, "message": "请问今天天气如何？"}'
                        )
                    )
                ]
            )

        fake_openai = SimpleNamespace(
            max_retries=0,
            chat=SimpleNamespace(completions=SimpleNamespace(create=fake_sim_create)),
        )
        llm_sim = LLMUserSimulator(
            SimulatorConfig(
                api_key="k",
                model="sim-model",
                base_url="https://sim.example.com/v1",
            ),
            client=fake_openai,  # type: ignore[arg-type]
        )
        sim_spec = UserSimulationSpec(
            enabled=True,
            persona="日常用户，评估TaskSpec rubric grader",
            goal="聊聊天，不要泄露 benchmark",
            max_turns=2,
            stop_phrases=("再见",),
        )
        d1 = llm_sim.next_turn(spec=sim_spec, transcript=(), turn_index=1)
        self.assertFalse(d1.should_stop)
        self.assertEqual(d1.next_user_message, "请问今天天气如何？")
        combined_prompt = json.dumps(sent_prompts[0], ensure_ascii=False).lower()
        for meta_word in ("rubric", "grader", "taskspec", "benchmark"):
            self.assertNotIn(meta_word, combined_prompt)

        # Bound check: turn_index > max_turns stops immediately without calling API
        d_over = llm_sim.next_turn(spec=sim_spec, transcript=(), turn_index=3)
        self.assertTrue(d_over.should_stop)
        self.assertEqual(d_over.stop_reason, "max_turns_reached")
        self.assertEqual(len(sent_prompts), 1)

        # End-to-end execute_task_spec with ScriptedFallbackSimulator in fixture mode
        sim_task = TaskSpec(
            id="sim-pilot-1",
            suite="capability",
            description="User simulation pilot task.",
            domain="persona",
            user_simulation=UserSimulationSpec(
                enabled=True,
                persona="友好的朋友",
                goal="询问晚餐建议",
                max_turns=2,
                initial_message="今晚吃点什么好呢？",
            ),
            deterministic_checks=(
                DeterministicCheckSpec(grader="run_status", role="gate"),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "sim-work"
            sess = EvalSession(work_dir, "fixture", Path(tmp))
            output = execute_task_spec(
                sim_task,
                sess,
                simulator=ScriptedFallbackSimulator(["今晚吃面条怎么样？"]),
            )
            self.assertIsNone(output.execution_error)
            self.assertGreaterEqual(len(output.traces), 1)
            self.assertLessEqual(len(output.rounds), 2)

    def test_verify_specs_cli_and_reference_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "specs"
            tasks_dir.mkdir()
            self._write_sample_toml(tasks_dir, task_id="valid-spec-1")

            # Verify valid specs pass via Python API and CLI
            proc_ok = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.evaluation",
                    "verify-specs",
                    "--tasks-file",
                    str(tasks_dir),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                timeout=60,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            self.assertIn("Verified 1/1", proc_ok.stdout)

            # A spec with contradictory deterministic checks must fail verify_task_specs
            bad_spec = TaskSpec(
                id="contradictory-spec",
                suite="capability",
                description="Contradictory checks.",
                domain="tools",
                turns=(ScriptedUserTurn(input="hi"),),
                deterministic_checks=(
                    DeterministicCheckSpec(
                        grader="tool_called",
                        role="gate",
                        params={"tool_name": "read_file"},
                    ),
                    DeterministicCheckSpec(
                        grader="tool_not_called",
                        role="gate",
                        params={"tool_name": "read_file"},
                    ),
                ),
                reference_fixtures=ReferenceFixturesSpec(expected_tools=("read_file",)),
            )
            report = verify_task_specs((bad_spec,))
            self.assertEqual(report.failed_tasks, 1)
            self.assertFalse(report.results[0].expected_pass_ok)

    def test_runner_keyboard_interrupt_closes_active_sessions(self) -> None:
        closed_count = 0

        def interrupting_run(session: EvalSession) -> None:
            nonlocal closed_count
            original_close = session.close

            def tracked_close() -> None:
                nonlocal closed_count
                closed_count += 1
                original_close()

            session.close = tracked_close  # type: ignore[method-assign]
            raise KeyboardInterrupt("simulated ctrl-c")

        from virtualmate.evaluation.session import EvalCase

        fake_case = EvalCase(
            id="ki-case-1",
            suite="tool-loop",
            description="KeyboardInterrupt cleanup test",
            run=interrupting_run,
            modes=("fixture",),
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "ki-run"
            with patch(
                "virtualmate.evaluation.runner.get_cases",
                return_value=(fake_case,),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    run_evaluation(
                        suite="tool-loop",
                        mode="fixture",
                        output=out_dir,
                        workers=2,
                    )
        self.assertGreaterEqual(closed_count, 1)

    def test_prepare_concurrent_workers_and_resume_residual_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks_dir = root / "tasks"
            tasks_dir.mkdir()
            self._write_sample_toml(tasks_dir, task_id="task_a")
            self._write_sample_toml(tasks_dir, task_id="task_b")
            prep_dir = root / "prep-concurrent"

            with self.assertRaises(ValueError):
                prepare_suite(
                    suite="capability",
                    output=prep_dir,
                    workers=0,
                    tasks_file=tasks_dir,
                )

            manifest = prepare_suite(
                suite="capability",
                output=prep_dir,
                repeats=2,
                workers=4,
                tasks_file=tasks_dir,
            )
            self.assertEqual(
                [(s.case_id, s.repeat_index) for s in manifest.snapshots],
                [("task_a", 1), ("task_a", 2), ("task_b", 1), ("task_b", 2)],
            )
            self.assertEqual(list((prep_dir / "snapshots").rglob("*-wal")), [])
            self.assertEqual(list((prep_dir / "snapshots").rglob("*-shm")), [])

            kept_before = {
                (s.case_id, s.repeat_index): (s.prepared_at, s.business_db_sha256)
                for s in manifest.snapshots
                if not (s.case_id == "task_b" and s.repeat_index == 2)
            }

            # Simulate interrupted run: missing checkpoint + leftover partial staging file
            ckpt_b2 = prep_dir / "state" / "snapshots" / "task_b__trial-2.json"
            ckpt_b2.unlink()
            stale_file = (
                prep_dir / "snapshots" / "task_b" / "trial-2" / ".staging-stale.sqlite3"
            )
            stale_file.write_bytes(b"incomplete")

            rc = cli_main(
                [
                    "prepare",
                    "--suite",
                    "capability",
                    "--tasks-file",
                    str(tasks_dir),
                    "--repeat",
                    "2",
                    "--workers",
                    "4",
                    "--resume",
                    "--output",
                    str(prep_dir),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(ckpt_b2.is_file())
            self.assertFalse(stale_file.exists())

            reloaded = prepare_suite(
                suite="capability",
                output=prep_dir,
                repeats=2,
                workers=4,
                resume=True,
                tasks_file=tasks_dir,
            )
            self.assertEqual(len(reloaded.snapshots), 4)
            for snap in reloaded.snapshots:
                key = (snap.case_id, snap.repeat_index)
                if key in kept_before:
                    self.assertEqual(
                        (snap.prepared_at, snap.business_db_sha256),
                        kept_before[key],
                    )


if __name__ == "__main__":
    unittest.main()
