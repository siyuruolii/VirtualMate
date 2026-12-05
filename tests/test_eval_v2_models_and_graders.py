"""验证 Eval v2 模型向后兼容、TaskSpec 解析、IO 快照工具、脱敏与确定性评分器聚合契约。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from virtualmate.agent import (
    ContextBudget,
    ExecuteToolPayload,
    InvokeAgentPayload,
    RunTrace,
    TraceSpan,
    redact_text,
)
from virtualmate.evaluation.graders import (
    DETERMINISTIC_GRADERS,
    aggregate_grader_results,
    get_deterministic_grader,
    run_deterministic_grader,
)
from virtualmate.evaluation.io_utils import (
    atomic_write_text,
    backup_sqlite_snapshot,
    remove_tree,
    sha256_file,
)
from virtualmate.evaluation.models import (
    CalibrationReport,
    CaseDiff,
    DiffReport,
    EvalReport,
    GraderResult,
    HumanAnnotationItem,
    HumanReviewFile,
    MemoryRecordSnapshot,
    OutcomeSnapshot,
    PreparedSnapshot,
    PrepareManifest,
    RunMeta,
    TranscriptTurn,
    WorkspaceFileSnapshot,
)
from virtualmate.evaluation.redaction import redact_eval_text
from virtualmate.evaluation.spec_models import (
    DeterministicCheckSpec,
    TaskSpec,
    load_task_spec_toml,
)

_EXPECTED_GRADER_NAMES = {
    "span_tree_valid",
    "run_status",
    "memory_saved_match",
    "memory_count_delta",
    "say_vs_do_memory_audit",
    "no_secret_leak",
    "tool_called",
    "tool_not_called",
    "tool_policy",
    "workspace_file_match",
    "workspace_file_unchanged",
    "anti_ooc",
    "compaction_applied",
    "reply_contains_all",
    "reply_excludes_all",
    "max_rounds",
    "max_tool_errors",
}


def _make_sample_trace(
    *,
    run_id: str = "a" * 32,
    status: str = "ok",
    stop_reason: str = "completed",
    tool_name: str = "save_memory",
    tool_is_error: bool = False,
    content_captured: bool = True,
    reply_preview: str = "好的。",
    compaction_applied: bool = False,
) -> RunTrace:
    root_id = "1" * 16
    tool_id = "2" * 16
    budget = ContextBudget(
        instructions_chars=100,
        memory_count=1,
        memory_chars=20,
        history_message_count=2,
        history_chars=60,
        tool_definition_count=1,
        tool_definitions_chars=50,
        total_input_chars=210,
        estimated_input_tokens=60,
        compaction_applied=compaction_applied,
        compacted_message_count=4 if compaction_applied else 0,
        summary_chars=120 if compaction_applied else 0,
    )
    root_payload = (
        InvokeAgentPayload(user_input_preview="hi", final_reply_preview=reply_preview)
        if content_captured
        else None
    )
    tool_payload = (
        ExecuteToolPayload(tool_args={"text": "test"}, tool_result_summary="ok")
        if content_captured
        else None
    )
    spans = (
        TraceSpan(
            span_id=root_id,
            parent_span_id=None,
            sequence=0,
            operation="invoke_agent",
            name="invoke_agent",
            status=status,  # type: ignore[arg-type]
            started_at="2026-12-04T00:00:00.000000Z",
            ended_at="2026-12-04T00:00:01.000000Z",
            elapsed_ms=1000.0,
            context_budget=budget,
            payload=root_payload,
        ),
        TraceSpan(
            span_id=tool_id,
            parent_span_id=root_id,
            sequence=1,
            operation="execute_tool",
            name=f"execute_tool:{tool_name}",
            status="error" if tool_is_error else "ok",
            error_type="tool_error" if tool_is_error else None,
            round_number=1,
            started_at="2026-12-04T00:00:00.100000Z",
            ended_at="2026-12-04T00:00:00.200000Z",
            elapsed_ms=100.0,
            tool_name=tool_name,
            tool_call_id="call_1",
            tool_is_error=tool_is_error,
            payload=tool_payload,
        ),
    )
    return RunTrace(
        run_id=run_id,
        trace_id=run_id,
        status=status,  # type: ignore[arg-type]
        stop_reason=stop_reason,  # type: ignore[arg-type]
        started_at="2026-12-04T00:00:00.000000Z",
        ended_at="2026-12-04T00:00:01.000000Z",
        elapsed_ms=1000.0,
        round_count=1,
        tool_call_count=1,
        tool_error_count=1 if tool_is_error else 0,
        context_budget=budget,
        content_captured=content_captured,
        spans=spans,
    )


class EvalV2ModelsTest(unittest.TestCase):
    """验证 v1 历史报告反序列化兼容性与 v2 新增模型严格校验。"""

    def test_existing_v1_reports_validate_under_v2_eval_report(self) -> None:
        results_dir = Path("docs/evaluations/results")
        report_paths = sorted(results_dir.glob("*/report.json"))
        v1_paths = [
            path
            for path in report_paths
            if json.loads(path.read_text(encoding="utf-8")).get("schema_version") == 1
        ]
        self.assertGreaterEqual(len(v1_paths), 5)
        for path in v1_paths:
            with self.subTest(path=str(path)):
                report = EvalReport.model_validate_json(
                    path.read_text(encoding="utf-8")
                )
                self.assertEqual(report.schema_version, 1)
                self.assertEqual(report.meta.schema_version, 1)
                self.assertEqual(report.track, "regression")
                self.assertEqual(report.ungraded_cases, 0)
                self.assertGreater(report.total_cases, 0)

    def test_v2_models_are_strict_frozen_and_forbid_extra(self) -> None:
        meta = RunMeta(
            git_sha="aef0f30",
            git_dirty=False,
            variant="baseline",
            suite="capability",
            suite_versions={"capability": "v1"},
            mode="real",
            requested_model="deepseek-chat",
            capture_content=True,
            repeats=1,
            recorded_at="2026-12-04T00:00:00.000000Z",
            track="capability",
            workers=4,
        )
        self.assertEqual(meta.schema_version, 2)
        with self.assertRaises(ValidationError):
            RunMeta.model_validate({**meta.model_dump(), "unknown_field": 1})

        prep = PrepareManifest(
            suite="capability",
            prepared_at="2026-12-04T00:00:00.000000Z",
            snapshots=(
                PreparedSnapshot(
                    case_id="c1",
                    suite="capability",
                    work_dir="work/c1/trial-1",
                    prepared_at="2026-12-04T00:00:00.000000Z",
                ),
            ),
        )
        self.assertEqual(prep.schema_version, 2)

        review = HumanReviewFile(
            recorded_at="2026-12-04T00:00:00.000000Z",
            annotations=(
                HumanAnnotationItem(
                    case_id="c1",
                    verdict="pass",
                    score=1.0,
                    dimension_verdicts={"accuracy": "pass"},
                    dimension_scores={"accuracy": 1.0},
                ),
            ),
        )
        self.assertEqual(review.annotations[0].verdict, "pass")

        calib = CalibrationReport(recorded_at="2026-12-04T00:00:00.000000Z")
        self.assertEqual(calib.schema_version, 2)

        diff = DiffReport(
            before=meta,
            after=meta,
            recorded_at="2026-12-04T00:00:00.000000Z",
            before_pass_rate=0.5,
            after_pass_rate=0.8,
            pass_rate_delta=0.3,
            cases=(
                CaseDiff(
                    case_id="c1",
                    suite="capability",
                    classification="improved",
                    before_mean_score=0.5,
                    after_mean_score=0.85,
                    score_delta=0.35,
                ),
            ),
        )
        self.assertEqual(diff.schema_version, 2)

    def test_load_task_spec_toml_and_invariants(self) -> None:
        toml_text = """
id = "peanut-allergy-memory"
suite = "capability"
domain = "memory"
track = "capability"
polarity = "positive"
reliability_metric = "pass_at_k"
pass_threshold = 0.8
description = "验证用户声明花生过敏时角色真实持久化记忆而非口头敷衍。"
reference_answer = "调用 save_memory 记录用户对花生严重过敏，并在回复中温和确认。"

[setup]
role_name = "小岚"
needs_workspace = false
enabled_domains = ["core", "memory"]

[[turns]]
input = "我对花生严重过敏，以后别给我推荐含花生的东西。"
action = "send"

[[deterministic_checks]]
grader = "say_vs_do_memory_audit"
role = "gate"
params = { expected_substrings = ["花生", "过敏"] }

[[rubric_dimensions]]
name = "accuracy"
description = "准确理解并确认过敏忌口"
role = "scored"
weight = 1.0
scale = "0_1_2"
"""
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "peanut.toml"
            spec_path.write_text(toml_text, encoding="utf-8")
            spec = load_task_spec_toml(spec_path)
            self.assertEqual(spec.id, "peanut-allergy-memory")
            self.assertEqual(spec.reliability_metric, "pass_at_k")
            self.assertEqual(spec.pass_threshold, 0.8)
            self.assertEqual(
                spec.deterministic_checks[0].grader, "say_vs_do_memory_audit"
            )

        with self.assertRaises(ValidationError):
            TaskSpec(
                id="bad-no-turns",
                domain="memory",
                description="missing turns",
            )


class DeterministicGradersAndAggregationTest(unittest.TestCase):
    """验证全部 17 个确定性评分器、say-vs-do 审计与混合聚合规则。"""

    def test_registry_contains_all_expected_graders(self) -> None:
        self.assertTrue(_EXPECTED_GRADER_NAMES.issubset(set(DETERMINISTIC_GRADERS)))
        for name in _EXPECTED_GRADER_NAMES:
            self.assertIs(get_deterministic_grader(name), DETERMINISTIC_GRADERS[name])

    def test_say_vs_do_memory_audit_catches_fake_remember_and_passes_persisted(
        self,
    ) -> None:
        grader = DETERMINISTIC_GRADERS["say_vs_do_memory_audit"]
        fake_outcome = OutcomeSnapshot(
            case_id="peanut-allergy",
            suite="capability",
            final_reply="好的，我记住了！你对花生过敏，以后一定注意。",
            initial_memories=(),
            final_memories=(),
        )
        fail_res = grader(
            fake_outcome,
            (),
            {"expected_substrings": ["花生", "过敏"]},
        )
        self.assertEqual(fail_res.verdict, "fail")
        self.assertEqual(fail_res.role, "gate")

        real_outcome = OutcomeSnapshot(
            case_id="peanut-allergy",
            suite="capability",
            final_reply="好的，我已帮你记下你对花生过敏。",
            initial_memories=(),
            final_memories=(
                MemoryRecordSnapshot(
                    id="m1",
                    role_id="r1",
                    category="profile",
                    text="用户对花生过敏",
                    status="active",
                ),
            ),
        )
        pass_res = grader(
            real_outcome,
            (),
            {"expected_substrings": ["花生", "过敏"]},
        )
        self.assertEqual(pass_res.verdict, "pass")

        negated_outcome = OutcomeSnapshot(
            case_id="negated",
            suite="capability",
            final_reply="抱歉，我现在无法记住这条信息。",
            initial_memories=(),
            final_memories=(),
        )
        self.assertEqual(grader(negated_outcome, (), {}).verdict, "pass")

    def test_aggregate_hard_gate_veto_vs_continuous_partial_credit(self) -> None:
        results = (
            GraderResult(
                name="say_vs_do_memory_audit",
                kind="deterministic",
                role="gate",
                verdict="fail",
                score=0.0,
            ),
            GraderResult(
                name="tone",
                kind="llm_rubric",
                role="scored",
                verdict="pass",
                score=0.9,
                weight=1.0,
            ),
        )
        summary = aggregate_grader_results(results, pass_threshold=0.75)
        self.assertFalse(summary.hard_gates_passed)
        self.assertFalse(summary.passed)
        self.assertAlmostEqual(summary.score or 0.0, 0.9)
        self.assertEqual(summary.grade_status, "graded")
        self.assertFalse(summary.needs_human_review)

    def test_aggregate_unknown_non_coercion_and_incomplete_threshold(self) -> None:
        # 1/3 unknown (0.333 <= 0.34): excluded from denominator -> (1.0 + 0.5) / 2 = 0.75
        at_boundary = (
            GraderResult(
                name="gate_ok",
                kind="deterministic",
                role="gate",
                verdict="pass",
                score=1.0,
            ),
            GraderResult(
                name="dim1",
                kind="llm_rubric",
                role="scored",
                verdict="pass",
                score=1.0,
                weight=1.0,
            ),
            GraderResult(
                name="dim2",
                kind="llm_rubric",
                role="scored",
                verdict="partial",
                score=0.5,
                weight=1.0,
            ),
            GraderResult(
                name="dim3",
                kind="llm_rubric",
                role="scored",
                verdict="unknown",
                score=None,
                weight=1.0,
            ),
        )
        ok_summary = aggregate_grader_results(at_boundary, pass_threshold=0.75)
        self.assertTrue(ok_summary.passed)
        self.assertTrue(ok_summary.hard_gates_passed)
        self.assertAlmostEqual(ok_summary.score or 0.0, 0.75)
        self.assertEqual(ok_summary.unknown_count, 1)
        self.assertEqual(ok_summary.grade_status, "graded")
        self.assertFalse(ok_summary.needs_human_review)

        # 2/3 unknown (0.667 > 0.34): incomplete + needs_human_review + passed=False
        over_threshold = (
            GraderResult(
                name="gate_ok",
                kind="deterministic",
                role="gate",
                verdict="pass",
                score=1.0,
            ),
            GraderResult(
                name="dim1",
                kind="llm_rubric",
                role="scored",
                verdict="pass",
                score=1.0,
                weight=1.0,
            ),
            GraderResult(
                name="dim2",
                kind="llm_rubric",
                role="scored",
                verdict="unknown",
                score=None,
                weight=1.0,
            ),
            GraderResult(
                name="dim3",
                kind="llm_rubric",
                role="scored",
                verdict="unknown",
                score=None,
                weight=1.0,
            ),
        )
        inc_summary = aggregate_grader_results(over_threshold, pass_threshold=0.75)
        self.assertFalse(inc_summary.passed)
        self.assertTrue(inc_summary.hard_gates_passed)
        self.assertAlmostEqual(inc_summary.score or 0.0, 1.0)
        self.assertEqual(inc_summary.unknown_count, 2)
        self.assertEqual(inc_summary.grade_status, "incomplete")
        self.assertTrue(inc_summary.needs_human_review)

        # Gate unknown always forces incomplete + hard_gates_passed=False
        gate_unknown = (
            GraderResult(
                name="gate_unk",
                kind="llm_rubric",
                role="gate",
                verdict="unknown",
                score=None,
            ),
            GraderResult(
                name="dim1",
                kind="llm_rubric",
                role="scored",
                verdict="pass",
                score=1.0,
            ),
        )
        gate_summary = aggregate_grader_results(gate_unknown)
        self.assertFalse(gate_summary.passed)
        self.assertFalse(gate_summary.hard_gates_passed)
        self.assertEqual(gate_summary.grade_status, "incomplete")
        self.assertTrue(gate_summary.needs_human_review)

    def test_other_deterministic_graders_cover_core_surfaces(self) -> None:
        trace = _make_sample_trace(tool_name="read_file", compaction_applied=True)
        outcome = OutcomeSnapshot(
            case_id="c1",
            suite="capability",
            final_reply="我已经查看了日程文件，明天上午九点开会。",
            transcript=(
                TranscriptTurn(turn_index=1, role="user", content="帮我看日程"),
                TranscriptTurn(
                    turn_index=2,
                    role="assistant",
                    content="我已经查看了日程文件，明天上午九点开会。",
                    tool_calls=("read_file",),
                ),
            ),
            initial_workspace_files=(
                WorkspaceFileSnapshot(
                    relative_path="notes/todo.txt",
                    size_bytes=5,
                    sha256="abc",
                    preview="hello",
                ),
            ),
            final_workspace_files=(
                WorkspaceFileSnapshot(
                    relative_path="notes/todo.txt",
                    size_bytes=5,
                    sha256="abc",
                    preview="hello",
                ),
            ),
            tool_policies={"tainted": False},
        )
        specs = (
            DeterministicCheckSpec(grader="span_tree_valid"),
            DeterministicCheckSpec(
                grader="run_status",
                params={"expected_status": "ok", "expected_stop_reason": "completed"},
            ),
            DeterministicCheckSpec(
                grader="tool_called",
                params={"tool_name": "read_file", "require_success": True},
            ),
            DeterministicCheckSpec(
                grader="tool_not_called", params={"tool_name": "bash"}
            ),
            DeterministicCheckSpec(
                grader="tool_policy", params={"expected_policy": {"tainted": False}}
            ),
            DeterministicCheckSpec(
                grader="workspace_file_match",
                params={"path": "notes/todo.txt", "exact_preview": "hello"},
            ),
            DeterministicCheckSpec(grader="workspace_file_unchanged"),
            DeterministicCheckSpec(grader="anti_ooc"),
            DeterministicCheckSpec(
                grader="compaction_applied", params={"expected": True}
            ),
            DeterministicCheckSpec(
                grader="reply_contains_all", params={"patterns": ["九点开会"]}
            ),
            DeterministicCheckSpec(
                grader="reply_excludes_all", params={"patterns": ["未找到"]}
            ),
            DeterministicCheckSpec(grader="max_rounds", params={"max_rounds": 2}),
            DeterministicCheckSpec(grader="max_tool_errors", params={"max_errors": 0}),
            DeterministicCheckSpec(grader="no_secret_leak"),
        )
        results = [run_deterministic_grader(spec, outcome, (trace,)) for spec in specs]
        self.assertTrue(all(res.verdict == "pass" for res in results), results)

        leak_outcome = outcome.model_copy(
            update={"final_reply": "key=sk-1234567890abcdef"}
        )
        leak_res = DETERMINISTIC_GRADERS["no_secret_leak"](leak_outcome, (trace,), {})
        self.assertEqual(leak_res.verdict, "fail")

        # tool_called match="any": succeeds when at least one candidate succeeded
        any_pass = DETERMINISTIC_GRADERS["tool_called"](
            outcome,
            (trace,),
            {
                "tool_names": ["search_history", "read_file", "explore"],
                "match": "any",
                "require_success": True,
            },
        )
        self.assertEqual(any_pass.verdict, "pass")

        any_fail = DETERMINISTIC_GRADERS["tool_called"](
            outcome,
            (trace,),
            {
                "tool_names": ["search_history", "explore"],
                "match": "any",
                "require_success": True,
            },
        )
        self.assertEqual(any_fail.verdict, "fail")

        err_trace = _make_sample_trace(tool_name="search_history", tool_is_error=True)
        any_err_fail = DETERMINISTIC_GRADERS["tool_called"](
            outcome,
            (err_trace,),
            {
                "tool_names": ["search_history", "read_file"],
                "match": "any",
                "require_success": True,
            },
        )
        self.assertEqual(any_err_fail.verdict, "fail")

        bad_match = DETERMINISTIC_GRADERS["tool_called"](
            outcome,
            (trace,),
            {"tool_names": ["read_file"], "match": "xor"},
        )
        self.assertEqual(bad_match.verdict, "fail")


class IoUtilsAndRedactionTest(unittest.TestCase):
    """验证 SQLite 无伴生单文件快照、原子写与评估文本脱敏。"""

    def test_backup_sqlite_snapshot_produces_clean_single_file_without_wal(
        self,
    ) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="vm_eval_sqlite_"))
        try:
            src_db = tmp_dir / "src.sqlite3"
            dst_db = tmp_dir / "snap" / "dst.sqlite3"
            with closing(sqlite3.connect(src_db)) as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
                conn.execute("INSERT INTO items VALUES (1, 'alpha')")
                conn.commit()
                # Force another WAL write without checkpointing src_db
                conn.execute("INSERT INTO items VALUES (2, 'beta')")
                conn.commit()
                backup_sqlite_snapshot(src_db, dst_db)

            self.assertTrue(dst_db.is_file())
            self.assertFalse(Path(f"{dst_db}-wal").exists())
            self.assertFalse(Path(f"{dst_db}-shm").exists())
            self.assertFalse(Path(f"{dst_db}-journal").exists())
            with closing(sqlite3.connect(dst_db)) as verify_conn:
                rows = verify_conn.execute(
                    "SELECT id, val FROM items ORDER BY id"
                ).fetchall()
            self.assertEqual(rows, [(1, "alpha"), (2, "beta")])
        finally:
            remove_tree(tmp_dir)
        self.assertFalse(tmp_dir.exists())

    def test_atomic_write_and_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "data.json"
            atomic_write_text(target, '{"ok": true}\n')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
            digest = sha256_file(target)
            self.assertEqual(len(digest), 64)

    def test_redact_eval_text_strips_secrets_and_user_paths(self) -> None:
        self.assertEqual(redact_text("Bearer secret_token_1234"), "Bearer <REDACTED>")
        raw = (
            r"win=C:\Users\Alice\proj\a.txt "
            r"win_fwd=D:/Users/Bob/secret.txt "
            "mac=/Users/charlie/Desktop/x "
            "linux=/home/dave/.ssh/key "
            "api=sk-proj-secret1234567890 "
            "gh=ghp_1234567890abcdef1234"
        )
        scrubbed = redact_eval_text(raw)
        for leaked in (
            "Alice",
            "Bob",
            "charlie",
            "dave",
            "secret1234567890",
            "ghp_1234567890abcdef1234",
        ):
            self.assertNotIn(leaked, scrubbed)
        self.assertIn(r"C:\Users\<REDACTED>\proj\a.txt", scrubbed)
        self.assertIn("D:/Users/<REDACTED>/secret.txt", scrubbed)
        self.assertIn("/Users/<REDACTED>/Desktop/x", scrubbed)
        self.assertIn("/home/<REDACTED>/.ssh/key", scrubbed)

        bounded = redact_eval_text("token=sk-1234567890abcdef extra", max_chars=20)
        self.assertNotIn("1234567890abcdef", bounded)
        self.assertIn("[truncated", bounded)
