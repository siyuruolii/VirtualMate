"""验证 Slice 4 LongMemEval 基准适配器、40 题分层清单、双路径摄取与离线 E2E 流水线。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tempfile
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from virtualmate.adapters.provider import ModelInput
from virtualmate.agent.provider_events import (
    AssistantDoneEvent,
    AssistantMessageEvent,
    AssistantSnapshot,
    AssistantStartEvent,
)
from virtualmate.conversations import CompactionEntry, Conversations
from virtualmate.evaluation import (
    JudgeCompletion,
    JudgeConfig,
    clone_prepared_snapshot,
    grade_directory,
    run_evaluation,
)
from virtualmate.evaluation.__main__ import main as cli_main
from virtualmate.evaluation.benchmarks import (
    DEFAULT_DATASET_CACHE_DIR,
    LONGMEMEVAL_CATEGORIES,
    LongMemEvalAdapter,
    get_benchmark_adapter,
    has_benchmark_adapter,
    load_longmemeval_dev_manifest,
    select_longmemeval_dev_records,
)
from virtualmate.evaluation.io_utils import remove_tree
from virtualmate.messages import TextContent, Usage
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect


class _FakeExtractionModel:
    """实现 Model 协议的离线假模型，分别响应 Pre-Compaction Flush 与滚动摘要请求。"""

    def __init__(self) -> None:
        self.flush_calls = 0
        self.compaction_calls = 0

    async def stream_response(
        self, request: ModelInput, stop: asyncio.Event
    ) -> AsyncGenerator[AssistantMessageEvent]:
        del stop
        yield AssistantStartEvent(
            partial=AssistantSnapshot(
                model="fake-extractor",
                content=(),
                finish_reason=None,
            )
        )
        if (
            "记忆提取器" in request.instructions
            or "FlushPlan" in request.instructions
            or '"operations"' in request.instructions
        ):
            self.flush_calls += 1
            payload = json.dumps(
                {
                    "operations": [
                        {
                            "action": "save",
                            "text": "用户偏爱在周五喝乌龙茶并喜欢慢跑。",
                            "category": "preference",
                            "keywords": ["乌龙茶", "慢跑"],
                            "replaces_ids": [],
                            "pinned": False,
                            "ttl_days": None,
                            "expires_at": None,
                        }
                    ]
                },
                ensure_ascii=False,
            )
        else:
            self.compaction_calls += 1
            payload = (
                "### 互动近况与约定\n用户近期聊过饮品与运动习惯。\n"
                "### 关键事实与用户决策\n用户喜欢乌龙茶和慢跑。\n"
                "### 工作区与工具状态\n无\n"
                "### 当前待续事项\n无"
            )
        yield AssistantDoneEvent(
            reason="stop",
            message=AssistantSnapshot(
                model="fake-extractor",
                content=(TextContent(text=payload),),
                finish_reason="stop",
                usage=Usage(input_tokens=40, output_tokens=20),
            ),
        )


class _RecordingJudgeClient:
    """记录提示词并返回预设 JSON 裁决的离线裁判替身。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def complete(self, *, system_prompt: str, user_prompt: str) -> JudgeCompletion:
        self.calls.append((system_prompt, user_prompt))
        return JudgeCompletion(
            text='{"verdict": "pass", "reason": "Matches reference.", "evidence": ["reference"]}',
            model="mock-judge",
            input_tokens=15,
            output_tokens=8,
            elapsed_ms=2.0,
        )


def _make_synthetic_dataset(total_per_category: int = 10) -> list[dict[str, object]]:
    """构造覆盖全部 6 类 LongMemEval 题型与 _abs 拒答题的合成数据集。"""
    items: list[dict[str, object]] = []
    for cat_idx, cat in enumerate(LONGMEMEVAL_CATEGORIES):
        for idx in range(total_per_category):
            is_abs = idx < 2
            suffix = "_abs" if is_abs else ""
            qid = f"syn_{cat_idx}_{idx}{suffix}"
            needle_fact = (
                f"fact-{cat_idx}-{idx}: user enjoys oolong tea and jogging on Fridays"
            )
            filler = " ".join(
                f"We discussed topic {n} in detail during our earlier chat about travel and books."
                for n in range(18)
            )
            items.append(
                {
                    "question_id": qid,
                    "question_type": cat,
                    "question": (
                        "What secret passport number did I tell you?"
                        if is_abs
                        else f"What drink and Friday hobby do I enjoy ({qid})?"
                    ),
                    "answer": (
                        "The conversation history does not mention any passport number; abstain."
                        if is_abs
                        else "Oolong tea and jogging on Fridays."
                    ),
                    "question_date": "2023/06/01 (Thu) 10:00",
                    "haystack_session_ids": [f"s_{qid}_1", f"s_{qid}_2", f"s_{qid}_3"],
                    "haystack_dates": [
                        "2023/04/10 (Mon) 09:30",
                        "2023/05/05 (Fri) 14:15",
                        "2023/05/28 (Sun) 20:00",
                    ],
                    "haystack_sessions": [
                        [
                            {
                                "role": "user",
                                "content": f"Session 1 note ({needle_fact}). {filler}",
                                "has_answer": not is_abs,
                            },
                            {
                                "role": "assistant",
                                "content": f"Got it, noted your thoughts! {filler}",
                                "has_answer": False,
                            },
                        ],
                        [
                            {
                                "role": "user",
                                "content": f"Session 2 follow-up on weekend routine. {filler}",
                                "has_answer": False,
                            },
                            {
                                "role": "assistant",
                                "content": f"Sounds like a great weekend plan. {filler}",
                                "has_answer": False,
                            },
                        ],
                        [
                            {
                                "role": "user",
                                "content": "Session 3 quick check-in: how is everything going today?",
                                "has_answer": False,
                            },
                            {
                                "role": "assistant",
                                "content": "Everything is going smoothly!",
                                "has_answer": False,
                            },
                        ],
                    ],
                    "answer_session_ids": [] if is_abs else [f"s_{qid}_1"],
                }
            )
    return items


class TestEvalV2LongMemEval(unittest.TestCase):
    """覆盖 LongMemEval 分层清单、双摄取策略与端到端评估管线的离线测试套件。"""

    def setUp(self) -> None:
        self._scratch_existed_before = DEFAULT_DATASET_CACHE_DIR.exists()

    def tearDown(self) -> None:
        if not self._scratch_existed_before:
            self.assertFalse(
                DEFAULT_DATASET_CACHE_DIR.exists(),
                ".scratch/eval-datasets/ must never be created in repo root during tests!",
            )

    def test_adapter_registration_and_stratified_40_dev_manifest(self) -> None:
        self.assertTrue(has_benchmark_adapter("longmemeval"))
        adapter = get_benchmark_adapter("longmemeval")
        self.assertEqual(adapter.name, "longmemeval")

        manifest = load_longmemeval_dev_manifest()
        self.assertEqual(manifest.target_size, 40)
        self.assertEqual(sum(manifest.category_quotas.values()), 40)
        self.assertEqual(manifest.abstention_quota, 6)

        with tempfile.TemporaryDirectory() as tmp:
            dataset_dir = Path(tmp) / "dataset"
            dataset_dir.mkdir()
            raw_items = _make_synthetic_dataset(total_per_category=14)
            (dataset_dir / "longmemeval_s_cleaned.json").write_text(
                json.dumps(raw_items, ensure_ascii=False),
                encoding="utf-8",
            )

            records_a = LongMemEvalAdapter().load_records(
                subset="dev", dataset_dir=dataset_dir, allow_download=False
            )
            records_b = select_longmemeval_dev_records(
                LongMemEvalAdapter().load_records(
                    subset="full", dataset_dir=dataset_dir, allow_download=False
                )
            )
            self.assertEqual(len(records_a), 40)
            self.assertEqual(
                [r.question_id for r in records_a],
                [r.question_id for r in records_b],
            )

            counts_by_cat: dict[str, int] = {}
            abs_count = 0
            for rec in records_a:
                counts_by_cat[rec.question_type] = (
                    counts_by_cat.get(rec.question_type, 0) + 1
                )
                if rec.is_abstention:
                    abs_count += 1
            self.assertEqual(counts_by_cat, dict(manifest.category_quotas))
            self.assertEqual(abs_count, manifest.abstention_quota)

            tasks = adapter.load_tasks(
                subset="dev", dataset_dir=dataset_dir, allow_download=False
            )
            self.assertEqual(len(tasks), 40)
            abs_tasks = [t for t in tasks if t.id.endswith("_abs")]
            self.assertEqual(len(abs_tasks), 6)
            for abs_task in abs_tasks:
                self.assertEqual(abs_task.polarity, "negative")
                self.assertEqual(abs_task.reliability_metric, "pass_pow_k")
                self.assertIn(
                    "abstention_honesty",
                    [dim.name for dim in abs_task.rubric_dimensions],
                )
                self.assertIn("外部长记忆基准", abs_task.description)
                self.assertIn("诚实拒答", abs_task.rubric_dimensions[1].description)
            non_abs_tasks = [t for t in tasks if not t.id.endswith("_abs")]
            self.assertTrue(non_abs_tasks)
            self.assertIn("LongMemEval ·", non_abs_tasks[0].title)
            self.assertIn("外部长记忆基准", non_abs_tasks[0].description)

    def test_offline_instructions_and_atomic_sha256_download(self) -> None:
        adapter = LongMemEvalAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "empty-ds"
            missing_dir.mkdir()
            with self.assertRaises(FileNotFoundError) as ctx:
                adapter.ensure_dataset(dataset_dir=missing_dir, allow_download=False)
            msg = str(ctx.exception)
            self.assertIn("huggingface.co", msg)
            self.assertIn("--dataset-dir", msg)
            self.assertIn("longmemeval_s_cleaned.json", msg)

            payload = json.dumps(_make_synthetic_dataset(1)[:2]).encode("utf-8")
            good_sha = hashlib.sha256(payload).hexdigest()

            def _fake_urlopen(_req: object, timeout: float = 60.0) -> io.BytesIO:
                del timeout
                return io.BytesIO(payload)

            with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                bad_adapter = LongMemEvalAdapter(expected_sha256="0" * 64)
                with self.assertRaises(ValueError):
                    bad_adapter.ensure_dataset(
                        dataset_dir=missing_dir, allow_download=True
                    )
                self.assertFalse((missing_dir / "longmemeval_s_cleaned.json").exists())
                self.assertEqual(list(missing_dir.glob("*.tmp")), [])

                good_adapter = LongMemEvalAdapter(expected_sha256=good_sha)
                downloaded = good_adapter.ensure_dataset(
                    dataset_dir=missing_dir, allow_download=True
                )
                self.assertTrue(downloaded.is_file())
                self.assertEqual(list(missing_dir.glob("*.tmp")), [])

    def test_history_seed_and_memory_extract_snapshot_sealing_and_e2e_pipeline(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_dir = root / "mini-dataset"
            dataset_dir.mkdir()
            mini_items = _make_synthetic_dataset(total_per_category=1)
            # Keep 2 representative items: 1 normal multi-session + 1 abstention
            selected_mini = [
                {**mini_items[3], "question_id": "mini_multi_0"},
                {**mini_items[0], "question_id": "mini_user_0_abs"},
            ]
            (dataset_dir / "longmemeval_s_cleaned.json").write_text(
                json.dumps(selected_mini, ensure_ascii=False),
                encoding="utf-8",
            )

            # 1. Test memory_extract with fake Model -> populates role_memories & CompactionEntry + zero WAL
            fake_model = _FakeExtractionModel()
            extract_adapter = LongMemEvalAdapter(
                extraction_model=fake_model,
                chunk_trigger_tokens=50,
            )
            extract_tasks = extract_adapter.load_tasks(
                subset="full", dataset_dir=dataset_dir, allow_download=False
            )
            self.assertEqual(len(extract_tasks), 2)
            extract_out = root / "prep-extract"
            snap_extract = extract_adapter.prepare_snapshot(
                extract_tasks[0],
                1,
                output=extract_out,
                ingest_strategy="memory_extract",
                dataset_dir=dataset_dir,
            )
            assert snap_extract.business_db_path is not None
            extract_db = Path(snap_extract.business_db_path)
            self.assertTrue(extract_db.is_file())
            self.assertFalse(Path(f"{extract_db}-wal").exists())
            self.assertFalse(Path(f"{extract_db}-shm").exists())
            self.assertGreaterEqual(fake_model.flush_calls, 1)
            self.assertGreaterEqual(fake_model.compaction_calls, 1)
            self.assertGreaterEqual(len(snap_extract.initial_memories), 1)
            self.assertIn("乌龙茶", snap_extract.initial_memories[0].text)

            with closing(connect(extract_db)) as conn:
                role = Roles(conn).list()[0]
                memories = RoleMemories(conn).list_for_role(role.id, status="all")
                self.assertGreaterEqual(len(memories), 1)
                self.assertTrue(
                    any(m.created_at.startswith("2023-") for m in memories),
                    f"Expected historical created_at on extracted memory, got {memories}",
                )
                timeline = Conversations(conn).timeline_for_role(role.id)
                self.assertTrue(
                    any(isinstance(entry, CompactionEntry) for entry in timeline),
                    "Expected CompactionEntry persisted during memory_extract.",
                )

            # 2. Test history_seed via CLI prepare -> FTS5 & historical dates -> clone -> run --from-prepared -> offline grade
            prep_dir = root / "prep-history"
            prep_code = cli_main(
                [
                    "prepare",
                    "--suite",
                    "longmemeval",
                    "--subset",
                    "dev",
                    "--ingest-strategy",
                    "history_seed",
                    "--dataset-dir",
                    str(dataset_dir),
                    "--output",
                    str(prep_dir),
                ]
            )
            self.assertEqual(prep_code, 0)
            self.assertTrue((prep_dir / "manifest.json").is_file())
            self.assertTrue((prep_dir / "task_specs.json").is_file())

            # Check zero WAL/SHM and real FTS5 search with original session date
            cloned_dir = root / "cloned-check"
            cloned = clone_prepared_snapshot(prep_dir, "mini_multi_0", cloned_dir)
            assert cloned.business_db_path is not None
            cloned_db = Path(cloned.business_db_path)
            self.assertTrue(cloned_db.is_file())
            self.assertFalse(Path(f"{cloned_db}-wal").exists())
            self.assertFalse(Path(f"{cloned_db}-shm").exists())
            with closing(connect(cloned_db)) as conn:
                role = Roles(conn).list()[0]
                hits = Conversations(conn).search_history_for_role(role.id, "oolong")
                self.assertGreaterEqual(len(hits), 1)
                self.assertTrue(
                    any(h.created_at.startswith("2023-04-10") for h in hits),
                    f"Expected original session date 2023-04-10, got {hits}",
                )

            # 3. Run --from-prepared in fixture mode with --no-grade, delete work/, then offline grade
            run_dir = root / "run-out"
            ungraded = run_evaluation(
                suite="longmemeval",
                mode="fixture",
                output=run_dir,
                from_prepared=prep_dir,
                no_grade=True,
                dataset_dir=dataset_dir,
            )
            self.assertEqual(ungraded.track, "benchmark")
            self.assertEqual(ungraded.ungraded_cases, 2)
            self.assertTrue((run_dir / "eval_outcomes.jsonl").is_file())
            self.assertTrue((run_dir / "eval_traces.jsonl").is_file())

            remove_tree(run_dir / "work")
            self.assertEqual(list(run_dir.rglob("*.sqlite3*")), [])

            judge = _RecordingJudgeClient()
            regrade_dir = root / "regrade-out"
            graded = grade_directory(
                run_dir,
                regrade_dir,
                judge_config=JudgeConfig(
                    api_key="test-key",
                    model="mock-judge",
                    base_url="https://judge.example.invalid",
                ),
                judge_client=judge,
                judge_mode="on",
            )
            self.assertEqual(graded.track, "benchmark")
            self.assertEqual(graded.total_cases, 2)
            self.assertEqual(graded.passed_cases, 2)
            self.assertEqual(graded.ungraded_cases, 0)
            self.assertGreater(len(judge.calls), 0)
            self.assertIn("multi-session", graded.domain_scores)
            self.assertIn("single-session-user", graded.domain_scores)

    def test_concurrent_prepare_workers_and_dataset_cache_reuse(self) -> None:
        from virtualmate.evaluation import prepare_suite

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_dir = root / "dataset"
            dataset_dir.mkdir()
            raw_items = _make_synthetic_dataset(total_per_category=1)[:4]
            dataset_file = dataset_dir / "longmemeval_s_cleaned.json"
            dataset_file.write_text(
                json.dumps(raw_items, ensure_ascii=False),
                encoding="utf-8",
            )

            adapter = LongMemEvalAdapter(expected_sha256="")
            parse_calls = 0
            real_json_loads = json.loads

            def tracked_loads(payload: str) -> object:
                nonlocal parse_calls
                parse_calls += 1
                return real_json_loads(payload)

            prep_dir = root / "prep-concurrent"
            with (
                patch(
                    "virtualmate.evaluation.prepare.get_benchmark_adapter",
                    return_value=adapter,
                ),
                patch(
                    "virtualmate.evaluation.benchmarks.longmemeval.json.loads",
                    side_effect=tracked_loads,
                ),
            ):
                manifest = prepare_suite(
                    suite="longmemeval",
                    subset="full",
                    ingest_strategy="history_seed",
                    dataset_dir=dataset_dir,
                    workers=3,
                    output=prep_dir,
                )

            self.assertEqual(parse_calls, 1)
            self.assertEqual(len(manifest.snapshots), 4)
            self.assertEqual(
                [s.case_id for s in manifest.snapshots],
                [item["question_id"] for item in raw_items],
            )
            self.assertEqual(list((prep_dir / "snapshots").rglob("*-wal")), [])
            self.assertEqual(list((prep_dir / "snapshots").rglob("*-shm")), [])
            for snap in manifest.snapshots:
                assert snap.business_db_path is not None
                cloned = clone_prepared_snapshot(
                    manifest,
                    (snap.case_id, snap.repeat_index),
                    root / f"clone-{snap.case_id}",
                )
                self.assertIsNotNone(cloned.business_db_path)

    def test_synthesize_task_sets_reference_time_iso(self) -> None:
        from virtualmate.evaluation.benchmarks.longmemeval import (
            LongMemEvalRecord,
            synthesize_longmemeval_task,
        )

        with_date = LongMemEvalRecord(
            question_id="q_dated",
            question_type="temporal-reasoning",
            question="When did I visit?",
            answer="May 2023",
            question_date="2023/05/31 (Wed) 06:48",
        )
        task_dated = synthesize_longmemeval_task(with_date)
        self.assertEqual(
            task_dated.setup.reference_time_iso, "2023-05-31T06:48:00+00:00"
        )

        without_date = LongMemEvalRecord(
            question_id="q_undated",
            question_type="single-session-user",
            question="What tea?",
            answer="oolong",
            question_date="",
        )
        task_undated = synthesize_longmemeval_task(without_date)
        self.assertIsNone(task_undated.setup.reference_time_iso)

    def test_memory_extract_retains_uncompacted_window_when_chunk_compaction_fails(
        self,
    ) -> None:
        from virtualmate.agent.provider_events import AssistantErrorEvent
        from virtualmate.evaluation.benchmarks.longmemeval import (
            LongMemEvalRecord,
            LongMemEvalTurn,
            synthesize_longmemeval_task,
        )

        test_case = self

        class _FlakyCompactionModel:
            def __init__(self) -> None:
                self.compaction_calls = 0

            async def stream_response(
                self, request: ModelInput, stop: asyncio.Event
            ) -> AsyncGenerator[AssistantMessageEvent]:
                del stop
                test_case.assertIsNone(request.max_output_tokens)
                yield AssistantStartEvent(
                    partial=AssistantSnapshot(
                        model="flaky-extractor", content=(), finish_reason=None
                    )
                )
                if (
                    "记忆提取器" in request.instructions
                    or "FlushPlan" in request.instructions
                    or '"operations"' in request.instructions
                ):
                    yield AssistantDoneEvent(
                        reason="stop",
                        message=AssistantSnapshot(
                            model="flaky-extractor",
                            content=(TextContent(text='{"operations": []}'),),
                            finish_reason="stop",
                        ),
                    )
                    return

                self.compaction_calls += 1
                if self.compaction_calls == 1:
                    yield AssistantErrorEvent(
                        reason="error",
                        error=AssistantSnapshot(
                            model="flaky-extractor", content=(), finish_reason="error"
                        ),
                        error_kind="provider_error",
                    )
                    return

                yield AssistantDoneEvent(
                    reason="stop",
                    message=AssistantSnapshot(
                        model="flaky-extractor",
                        content=(
                            TextContent(
                                text=(
                                    "### 互动近况与约定\n历史对话摘要。\n"
                                    "### 关键事实与用户决策\n保留事实-1 与 事实-2。\n"
                                    "### 工作区与工具状态\n无\n"
                                    "### 当前待续事项\n无"
                                )
                            ),
                        ),
                        finish_reason="stop",
                    ),
                )

        record = LongMemEvalRecord(
            question_id="flaky_extract_1",
            question_type="multi-session",
            question="What happened?",
            answer="fact-1 and fact-2",
            question_date="2023/05/31 (Wed) 06:48",
            haystack_session_ids=("s1", "s2", "s3"),
            haystack_dates=(
                "2023/05/01 (Mon) 10:00",
                "2023/05/10 (Wed) 10:00",
                "2023/05/20 (Sat) 10:00",
            ),
            haystack_sessions=(
                (
                    LongMemEvalTurn(
                        role="user", content="Session 1 fact-1 " + ("detail " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Got session 1."),
                    LongMemEvalTurn(
                        role="user", content="More on session 1 " + ("info " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Noted."),
                    LongMemEvalTurn(
                        role="user", content="Extra on session 1 " + ("note " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Saved."),
                ),
                (
                    LongMemEvalTurn(
                        role="user", content="Session 2 fact-2 " + ("detail " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Got session 2."),
                    LongMemEvalTurn(
                        role="user", content="More on session 2 " + ("info " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Noted."),
                ),
                (
                    LongMemEvalTurn(
                        role="user", content="Session 3 fact-3 " + ("detail " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Got session 3."),
                    LongMemEvalTurn(
                        role="user", content="More on session 3 " + ("info " * 40)
                    ),
                    LongMemEvalTurn(role="assistant", content="Noted."),
                ),
            ),
        )
        task = synthesize_longmemeval_task(record)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_dir = root / "ds"
            dataset_dir.mkdir()
            (dataset_dir / "longmemeval_s_cleaned.json").write_text(
                json.dumps([record.model_dump()]), encoding="utf-8"
            )
            flaky_model = _FlakyCompactionModel()
            adapter = LongMemEvalAdapter(
                extraction_model=flaky_model,
                chunk_trigger_tokens=50,
            )
            snap = adapter.prepare_snapshot(
                task,
                1,
                output=root / "prep",
                ingest_strategy="memory_extract",
                dataset_dir=dataset_dir,
            )
            assert snap.business_db_path is not None
            with closing(connect(Path(snap.business_db_path))) as conn:
                role = Roles(conn).list()[0]
                timeline = Conversations(conn).timeline_for_role(role.id)
                compactions = [e for e in timeline if isinstance(e, CompactionEntry)]
                self.assertEqual(len(compactions), 2)
                self.assertEqual(
                    sum(c.compacted_message_count for c in compactions), 10
                )
                self.assertEqual(
                    compactions[1].previous_compaction_entry_id, compactions[0].entry_id
                )
                self.assertEqual(flaky_model.compaction_calls, 3)

    def test_memory_extract_triggers_overflow_consolidation_with_cooldown(self) -> None:
        from virtualmate.agent.provider_events import AssistantStartEvent
        from virtualmate.evaluation.benchmarks.longmemeval import (
            LongMemEvalRecord,
            LongMemEvalTurn,
            synthesize_longmemeval_task,
        )
        from virtualmate.role_memory import RoleMemories

        class _OverflowConsolidationModel:
            def __init__(self) -> None:
                self.flush_calls = 0
                self.consolidation_calls = 0

            async def stream_response(
                self, request: ModelInput, stop: asyncio.Event
            ) -> AsyncGenerator[AssistantMessageEvent]:
                del stop
                yield AssistantStartEvent(
                    partial=AssistantSnapshot(
                        model="mock-lme", content=(), finish_reason=None
                    )
                )
                if '"operations"' in request.instructions:
                    self.flush_calls += 1
                    idx = self.flush_calls
                    subjects = (
                        ("alpaca", "wool", "knitting", "loom", "merino", "felting"),
                        ("espresso", "arabica", "burr", "crema", "tamping", "roasting"),
                        ("violin", "sonata", "rosin", "vibrato", "spiccato", "cello"),
                        (
                            "nebula",
                            "telescope",
                            "quasar",
                            "pulsar",
                            "aperture",
                            "spectroscopy",
                        ),
                        ("stoneware", "kiln", "celadon", "porcelain", "glaze", "wheel"),
                        (
                            "orchid",
                            "bromeliad",
                            "moss",
                            "terrarium",
                            "sphagnum",
                            "canopy",
                        ),
                    )
                    row = subjects[(idx - 1) % len(subjects)]
                    ops = [
                        {
                            "action": "save",
                            "text": (
                                f"Chunk-{idx} hobby-{i}: collects vintage {row[i]} specimens "
                                f"and studies {row[(i + 1) % 6]} techniques weekly"
                            ),
                            "category": "preference",
                            "keywords": [row[i], f"tag_{idx}_{i}"],
                            "replaces_ids": [],
                            "pinned": False,
                            "ttl_days": None,
                            "expires_at": None,
                        }
                        for i in range(6)
                    ]
                    text = json.dumps({"operations": ops}, ensure_ascii=False)
                elif '"merges"' in request.instructions:
                    self.consolidation_calls += 1
                    import re

                    from virtualmate.messages import message_text

                    m = re.findall(
                        r'"id":\s*"(m_[0-9a-f]+)"', message_text(request.messages[0])
                    )
                    if len(m) >= 2:
                        text = json.dumps(
                            {
                                "merges": [
                                    {
                                        "replaces_ids": [m[0], m[1]],
                                        "text": "Consolidated fact pair",
                                        "category": "preference",
                                        "keywords": ["consolidated"],
                                        "pinned": False,
                                    }
                                ],
                                "archives": [],
                            },
                            ensure_ascii=False,
                        )
                    else:
                        text = '{"merges": [], "archives": []}'
                else:
                    text = "### 互动近况与约定\n无\n### 关键事实与用户决策\n已记录。\n### 工作区与工具状态\n无\n### 当前待续事项\n无"
                yield AssistantDoneEvent(
                    reason="stop",
                    message=AssistantSnapshot(
                        model="mock-lme",
                        content=(TextContent(text=text),),
                        finish_reason="stop",
                    ),
                )

        def _session_turns(idx: int) -> tuple[LongMemEvalTurn, ...]:
            return (
                LongMemEvalTurn(
                    role="user", content=f"Session {idx} topic " + ("alpha " * 35)
                ),
                LongMemEvalTurn(role="assistant", content="Understood."),
                LongMemEvalTurn(
                    role="user", content=f"More detail {idx} " + ("beta " * 35)
                ),
                LongMemEvalTurn(role="assistant", content="Noted."),
            )

        record = LongMemEvalRecord(
            question_id="lme_consolidation_test",
            question_type="knowledge-update",
            question="What changed?",
            answer="Consolidated",
            question_date="2023/05/30 (Tue) 10:00",
            haystack_session_ids=tuple(f"s{i}" for i in range(1, 8)),
            haystack_dates=tuple(f"2023/05/0{i} (Mon) 09:00" for i in range(1, 8)),
            haystack_sessions=tuple(_session_turns(i) for i in range(1, 8)),
        )
        task = synthesize_longmemeval_task(record)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_dir = root / "ds"
            dataset_dir.mkdir()
            (dataset_dir / "longmemeval_s_cleaned.json").write_text(
                json.dumps([record.model_dump()]), encoding="utf-8"
            )
            fake_model = _OverflowConsolidationModel()
            adapter = LongMemEvalAdapter(
                extraction_model=fake_model,
                chunk_trigger_tokens=50,
            )
            snap = adapter.prepare_snapshot(
                task,
                1,
                output=root / "prep",
                ingest_strategy="memory_extract",
                dataset_dir=dataset_dir,
            )
            assert snap.business_db_path is not None
            self.assertGreaterEqual(fake_model.flush_calls, 6)
            self.assertGreaterEqual(fake_model.consolidation_calls, 1)
            self.assertLessEqual(fake_model.consolidation_calls, 3)
            with closing(connect(Path(snap.business_db_path))) as conn:
                role = Roles(conn).list()[0]
                memories_repo = RoleMemories(conn)
                archived = memories_repo.list_for_role(role.id, status="archived")
                self.assertGreaterEqual(len(archived), 2)
                maint = memories_repo.maintenance_state(role.id)
                self.assertEqual(maint.writes_since_consolidation, 0)

    def test_memory_extract_tail_fallback_flush_routes_english_short_sessions(
        self,
    ) -> None:
        from virtualmate.evaluation.benchmarks.longmemeval import (
            LongMemEvalRecord,
            LongMemEvalTurn,
            synthesize_longmemeval_task,
        )

        flush_instructions: list[str] = []

        class _CaptureFlushLangModel:
            async def stream_response(
                self, request: ModelInput, stop: asyncio.Event
            ) -> AsyncGenerator[AssistantMessageEvent]:
                del stop
                yield AssistantStartEvent(
                    partial=AssistantSnapshot(
                        model="mock-lme", content=(), finish_reason=None
                    )
                )
                if (
                    "FlushPlan" in request.instructions
                    or '"operations"' in request.instructions
                ):
                    flush_instructions.append(request.instructions)
                    text = '{"operations": []}'
                else:
                    text = '{"merges": [], "archives": []}'
                yield AssistantDoneEvent(
                    reason="stop",
                    message=AssistantSnapshot(
                        model="mock-lme",
                        content=(TextContent(text=text),),
                        finish_reason="stop",
                    ),
                )

        record = LongMemEvalRecord(
            question_id="lme_fallback_en",
            question_type="single-session-user",
            question="What color do I like?",
            answer="blue",
            question_date="2023/05/30 (Tue) 10:00",
            haystack_session_ids=("s1",),
            haystack_dates=("2023/05/28 (Sun) 09:00",),
            haystack_sessions=(
                (
                    LongMemEvalTurn(role="user", content="My favorite color is blue."),
                    LongMemEvalTurn(role="assistant", content="Got it, blue!"),
                ),
            ),
        )
        task = synthesize_longmemeval_task(record)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_dir = root / "ds"
            dataset_dir.mkdir()
            (dataset_dir / "longmemeval_s_cleaned.json").write_text(
                json.dumps([record.model_dump()]), encoding="utf-8"
            )
            adapter = LongMemEvalAdapter(
                extraction_model=_CaptureFlushLangModel(),
                chunk_trigger_tokens=50_000,
            )
            adapter.prepare_snapshot(
                task,
                1,
                output=root / "prep",
                ingest_strategy="memory_extract",
                dataset_dir=dataset_dir,
            )
        self.assertEqual(len(flush_instructions), 1)
        self.assertIn("Output language MUST be English", flush_instructions[0])


if __name__ == "__main__":
    unittest.main()
