import asyncio
import json
import unittest
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from virtualmate.adapters.provider import ModelInput
from virtualmate.agent import (
    ConsolidationMemoryItem,
    ConsolidationMemoryStore,
    ConsolidationPlanPayload,
    ConsolidationStepOutcome,
    run_memory_consolidation,
)
from virtualmate.agent.provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantSnapshot,
    AssistantStartEvent,
)
from virtualmate.application import MemoryConsolidationOutcome, RoleMemoryLifecycle
from virtualmate.messages import TextContent, Usage, message_text
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect


class _ScriptedConsolidationModel:
    """按预设响应序列流式返回整理结果的测试模型替身。"""

    def __init__(
        self,
        responses: Sequence[
            str
            | Callable[
                [ModelInput, asyncio.Event], AsyncGenerator[AssistantMessageEvent]
            ]
        ],
    ) -> None:
        self.responses = list(responses)
        self.requests: list[ModelInput] = []

    async def stream_response(
        self, request: ModelInput, stop: asyncio.Event
    ) -> AsyncGenerator[AssistantMessageEvent]:
        self.requests.append(request)
        item = self.responses.pop(0)
        if callable(item):
            async for event in item(request, stop):
                yield event
            return
        partial = AssistantSnapshot(model="mock-consolidation")
        yield AssistantStartEvent(partial=partial)
        done = AssistantSnapshot(
            model="mock-consolidation",
            content=(TextContent(text=item),),
            usage=Usage(input_tokens=20, output_tokens=10),
            finish_reason="stop",
        )
        yield AssistantDoneEvent(reason="stop", message=done)


class _InMemoryConsolidationStore(ConsolidationMemoryStore):
    """验证 run_memory_consolidation 零数据库依赖行为的纯内存存储替身。"""

    def __init__(
        self,
        items: Sequence[ConsolidationMemoryItem],
        *,
        result: ConsolidationStepOutcome | None = None,
    ) -> None:
        self._items = list(items)
        self.applied_plans: list[tuple[ConsolidationPlanPayload, str]] = []
        self._result = result or ConsolidationStepOutcome(status="ok")

    def list_active(self) -> Sequence[ConsolidationMemoryItem]:
        return tuple(self._items)

    def apply_consolidation(
        self, plan: ConsolidationPlanPayload, *, today_local: str
    ) -> ConsolidationStepOutcome:
        self.applied_plans.append((plan, today_local))
        return self._result


class _FakeRunGuard:
    """模拟聊天运行状态以验证记忆整理与聊天互斥。"""

    def __init__(self) -> None:
        self.active: set[str] = set()

    def has_active_run(self, role_id: str) -> bool:
        return role_id in self.active

    def clear_role_state(self, role_id: str) -> None:
        self.active.discard(role_id)


class ConsolidationOrchestratorTest(unittest.IsolatedAsyncioTestCase):
    async def test_short_circuits_when_active_memories_at_most_one(self) -> None:
        store = _InMemoryConsolidationStore(
            [
                ConsolidationMemoryItem(
                    id="m_00000001",
                    category="preference",
                    text="喜欢无糖美式",
                )
            ]
        )
        model = _ScriptedConsolidationModel([])
        stop = asyncio.Event()
        outcome = await run_memory_consolidation(
            model, stop, store=store, today_local="2026-11-28"
        )
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(model.requests, [])
        self.assertEqual(store.applied_plans, [])

    async def test_batches_by_category_injects_date_and_merges_incremental_plans(
        self,
    ) -> None:
        items = [
            ConsolidationMemoryItem(
                id="m_00000001", category="preference", text="喜欢美式"
            ),
            ConsolidationMemoryItem(
                id="m_00000002", category="preference", text="不加糖"
            ),
            ConsolidationMemoryItem(
                id="m_00000003", category="preference", text="早上喝"
            ),
            ConsolidationMemoryItem(
                id="m_00000004", category="note", text="今天有点困"
            ),
        ]
        store = _InMemoryConsolidationStore(
            items,
            result=ConsolidationStepOutcome(
                status="ok",
                merged_source_count=2,
                created_count=1,
                archived_count=3,
                created_ids=("m_new1",),
                archived_ids=("m_00000001", "m_00000002", "m_00000004"),
            ),
        )
        plan_1 = json.dumps(
            {
                "merges": [
                    {
                        "replaces_ids": ["m_00000001", "m_00000002"],
                        "text": "喜欢无糖美式咖啡",
                        "category": "preference",
                        "keywords": ["咖啡", "饮品"],
                        "pinned": False,
                    }
                ],
                "archives": [],
            },
            ensure_ascii=False,
        )
        plan_2 = json.dumps({"merges": [], "archives": []}, ensure_ascii=False)
        plan_3 = (
            "```json\n"
            + json.dumps(
                {"merges": [], "archives": [{"memory_id": "m_00000004"}]},
                ensure_ascii=False,
            )
            + "\n```"
        )
        model = _ScriptedConsolidationModel([plan_1, plan_2, plan_3])
        outcome = await run_memory_consolidation(
            model,
            asyncio.Event(),
            store=store,
            today_local="2026-11-28",
            batch_size=2,
        )
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(outcome.merged_source_count, 2)
        self.assertEqual(outcome.created_count, 1)
        self.assertEqual(outcome.archived_count, 3)
        self.assertEqual(outcome.input_tokens, 60)
        self.assertEqual(outcome.output_tokens, 30)
        self.assertIn("2 条记忆合并为 1 条", outcome.message or "")
        self.assertIn("归档 1 条记录", outcome.message or "")

        # Total 4 items > batch_size=2 -> 2 batches for preference (2 + 1), 1 batch for note (1)
        self.assertEqual(len(model.requests), 3)
        for req in model.requests:
            self.assertEqual(req.tools, ())
            self.assertIsNone(req.max_retries_override)
            self.assertIn("当前本地日期：2026-11-28", req.instructions)
            self.assertIn("碎片合并", req.instructions)
            self.assertIn("跨区冲突消解", req.instructions)
            self.assertIn("note", req.instructions)
            self.assertIn("keywords", req.instructions)
        self.assertIn("m_00000001", message_text(model.requests[0].messages[0]))
        self.assertIn("m_00000003", message_text(model.requests[1].messages[0]))
        self.assertIn("m_00000004", message_text(model.requests[2].messages[0]))

        self.assertEqual(len(store.applied_plans), 1)
        combined_plan, applied_today = store.applied_plans[0]
        self.assertEqual(applied_today, "2026-11-28")
        self.assertEqual(len(combined_plan.merges), 1)
        self.assertEqual(len(combined_plan.archives), 1)

    async def test_cancel_mid_stream_writes_nothing(self) -> None:
        items = [
            ConsolidationMemoryItem(id="m_1", category="preference", text="A"),
            ConsolidationMemoryItem(id="m_2", category="preference", text="B"),
        ]
        store = _InMemoryConsolidationStore(items)
        stop = asyncio.Event()

        async def interrupted_stream(
            _req: ModelInput, stop_ev: asyncio.Event
        ) -> AsyncGenerator[AssistantMessageEvent]:
            stop_ev.set()
            yield AssistantDoneEvent(
                reason="interrupted",
                message=AssistantSnapshot(
                    model="mock",
                    content=(
                        TextContent(
                            text='{"merges":[],"archives":[{"memory_id":"m_1"}]}'
                        ),
                    ),
                    finish_reason="interrupted",
                ),
            )

        model = _ScriptedConsolidationModel([interrupted_stream])
        outcome = await run_memory_consolidation(
            model, stop, store=store, today_local="2026-11-28"
        )
        self.assertEqual(outcome.status, "cancelled")
        self.assertEqual(store.applied_plans, [])

    async def test_invalid_json_and_model_error_write_nothing(self) -> None:
        items = [
            ConsolidationMemoryItem(id="m_1", category="preference", text="A"),
            ConsolidationMemoryItem(id="m_2", category="preference", text="B"),
        ]
        store = _InMemoryConsolidationStore(items)

        bad_json_model = _ScriptedConsolidationModel(["not valid json"])
        bad_outcome = await run_memory_consolidation(
            bad_json_model, asyncio.Event(), store=store, today_local="2026-11-28"
        )
        self.assertEqual(bad_outcome.status, "error")
        self.assertEqual(store.applied_plans, [])

        async def error_stream(
            _req: ModelInput, _stop: asyncio.Event
        ) -> AsyncGenerator[AssistantMessageEvent]:
            yield AssistantErrorEvent(
                reason="error",
                error=AssistantSnapshot(model="mock", finish_reason="error"),
                error_kind="provider_error",
            )

        err_model = _ScriptedConsolidationModel([error_stream])
        err_outcome = await run_memory_consolidation(
            err_model, asyncio.Event(), store=store, today_local="2026-11-28"
        )
        self.assertEqual(err_outcome.status, "error")
        self.assertEqual(store.applied_plans, [])


class RoleMemoryLifecycleConsolidationTest(unittest.IsolatedAsyncioTestCase):
    async def test_async_consolidation_lifecycle_guard_cancel_and_breaker(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "lifecycle-cons.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            guard = _FakeRunGuard()
            role = roles.create("小岚", "温和")

            m_pinned = memories.add(
                role.id, "对芒果严重过敏", category="profile", pinned=True
            )
            m_frag1 = memories.add(role.id, "喜欢喝冰美式", category="preference")
            m_frag2 = memories.add(role.id, "喝咖啡不加糖", category="preference")
            m_note = memories.add(role.id, "昨天临时加班", category="note")
            m_keep = memories.add(role.id, "养了一只蓝猫", category="profile")

            events: list[str] = []
            outcomes: list[tuple[MemoryConsolidationOutcome, bool]] = []
            outcome_ready = asyncio.Event()
            stream_entered = asyncio.Event()
            release_stream = asyncio.Event()

            async def cancellable_stream(
                _req: ModelInput, stop_ev: asyncio.Event
            ) -> AsyncGenerator[AssistantMessageEvent]:
                stream_entered.set()
                while not stop_ev.is_set() and not release_stream.is_set():
                    await asyncio.sleep(0.01)
                if stop_ev.is_set():
                    yield AssistantDoneEvent(
                        reason="interrupted",
                        message=AssistantSnapshot(
                            model="mock",
                            content=(
                                TextContent(
                                    text=json.dumps(
                                        {
                                            "merges": [],
                                            "archives": [{"memory_id": m_note.id}],
                                        }
                                    )
                                ),
                            ),
                            finish_reason="interrupted",
                        ),
                    )
                    return
                yield AssistantDoneEvent(
                    reason="stop",
                    message=AssistantSnapshot(
                        model="mock",
                        content=(
                            TextContent(
                                text=json.dumps(
                                    {
                                        "merges": [
                                            {
                                                "replaces_ids": [
                                                    m_frag1.id,
                                                    m_frag2.id,
                                                ],
                                                "text": "喜欢喝无糖冰美式咖啡",
                                                "category": "preference",
                                                "keywords": ["咖啡", "饮品"],
                                            }
                                        ],
                                        "archives": [{"memory_id": m_note.id}],
                                    },
                                    ensure_ascii=False,
                                )
                            ),
                        ),
                        finish_reason="stop",
                    ),
                )

            breaker_json = json.dumps(
                {
                    "merges": [],
                    "archives": [
                        {"memory_id": m_frag1.id},
                        {"memory_id": m_frag2.id},
                        {"memory_id": m_note.id},
                    ],
                }
            )
            model = _ScriptedConsolidationModel(
                [cancellable_stream, cancellable_stream, breaker_json]
            )

            def on_started(rid: str, run_id: str) -> None:
                events.append(f"start:{rid}:{run_id}")

            def on_finished(rid: str, run_id: str) -> None:
                events.append(f"finish:{rid}:{run_id}")

            def on_outcome(outcome: MemoryConsolidationOutcome, changed: bool) -> None:
                outcomes.append((outcome, changed))
                events.append(f"outcome:{outcome.status}:{changed}")
                outcome_ready.set()

            lifecycle = RoleMemoryLifecycle(
                roles,
                memories,
                guard,
                model=model,
                on_run_started=on_started,
                on_run_finished=on_finished,
                on_consolidation=on_outcome,
            )

            # 1) Chat running blocks start_consolidation
            guard.active.add(role.id)
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.start_consolidation(role.id)
            guard.active.remove(role.id)

            # 2) Start consolidation & cancel mid-stream -> zero DB writes
            run_1 = lifecycle.start_consolidation(role.id)
            await stream_entered.wait()
            self.assertTrue(lifecycle.has_active_run(role.id))
            self.assertTrue(lifecycle.has_active_consolidation(role.id))
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.add(role.id, "并发新增")
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.start_consolidation(role.id)
            self.assertEqual(len(lifecycle.list(role.id)), 5)

            lifecycle.cancel_consolidation(run_1)
            await outcome_ready.wait()
            self.assertFalse(lifecycle.has_active_run(role.id))
            self.assertEqual(outcomes[-1][0].status, "cancelled")
            self.assertFalse(outcomes[-1][1])
            self.assertEqual(len(lifecycle.list(role.id)), 5)
            self.assertEqual(
                lifecycle.maintenance_state(role.id).writes_since_consolidation, 5
            )
            self.assertEqual(
                events[:3],
                [
                    f"start:{role.id}:{run_1}",
                    f"finish:{role.id}:{run_1}",
                    "outcome:cancelled:False",
                ],
            )

            # 3) Successful consolidation merges & archives atomically, keeps untouched
            outcome_ready.clear()
            stream_entered.clear()
            release_stream.set()
            run_2 = lifecycle.start_consolidation(role.id)
            await outcome_ready.wait()
            outcome_2, changed_2 = outcomes[-1]
            self.assertEqual(outcome_2.run_id, run_2)
            self.assertEqual(outcome_2.status, "ok")
            self.assertTrue(changed_2)
            self.assertEqual(outcome_2.merged_source_count, 2)
            self.assertEqual(outcome_2.created_count, 1)
            self.assertEqual(outcome_2.archived_count, 3)

            active = lifecycle.list(role.id)
            self.assertEqual(len(active), 3)
            self.assertIn(m_pinned, active)
            self.assertIn(m_keep, active)
            self.assertEqual(
                lifecycle.maintenance_state(role.id).writes_since_consolidation, 0
            )

            # 4) Circuit breaker trips on >50% archive -> error outcome, zero writes
            outcome_ready.clear()
            # Re-seed 1 memory so active has >= 4 items (m_pinned, m_keep, merged, extra)
            extra = lifecycle.add(role.id, "周末逛书店")
            # Override model response for breaker test using active IDs
            model.responses = [
                json.dumps(
                    {
                        "merges": [],
                        "archives": [
                            {"memory_id": m_keep.id},
                            {"memory_id": extra.id},
                            {
                                "memory_id": next(
                                    m.id
                                    for m in active
                                    if m.id not in (m_pinned.id, m_keep.id)
                                )
                            },
                        ],
                    }
                )
            ]
            lifecycle.start_consolidation(role.id)
            await outcome_ready.wait()
            outcome_3, changed_3 = outcomes[-1]
            self.assertEqual(outcome_3.status, "error")
            self.assertTrue(outcome_3.circuit_breaker_tripped)
            self.assertFalse(changed_3)
            self.assertEqual(len(lifecycle.list(role.id)), 4)

            await lifecycle.close()

    async def test_close_stops_in_flight_consolidation(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "close-cons.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            guard = _FakeRunGuard()
            role = roles.create("小岚", "温和")
            memories.add(role.id, "记忆1")
            memories.add(role.id, "记忆2")

            started = asyncio.Event()
            outcomes: list[MemoryConsolidationOutcome] = []

            async def slow_stream(
                _req: ModelInput, stop_ev: asyncio.Event
            ) -> AsyncGenerator[AssistantMessageEvent]:
                started.set()
                await stop_ev.wait()
                yield AssistantDoneEvent(
                    reason="interrupted",
                    message=AssistantSnapshot(
                        model="mock", finish_reason="interrupted"
                    ),
                )

            lifecycle = RoleMemoryLifecycle(
                roles,
                memories,
                guard,
                model=_ScriptedConsolidationModel([slow_stream]),
                on_consolidation=lambda out, _chg: outcomes.append(out),
            )
            lifecycle.start_consolidation(role.id)
            await started.wait()
            await lifecycle.close()
            self.assertFalse(lifecycle.has_active_run(role.id))
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0].status, "cancelled")

    async def test_english_batch_selects_english_consolidation_prompt(self) -> None:
        items = [
            ConsolidationMemoryItem(
                id="m_1",
                category="preference",
                text="Collects 37 pre-1920 American coins in albums.",
                keywords=("coins", "collection"),
            ),
            ConsolidationMemoryItem(
                id="m_2",
                category="note",
                text="Added a 1915-S Barber quarter to the American coin collection.",
                keywords=("coins", "quarter"),
            ),
        ]
        store = _InMemoryConsolidationStore(items)
        model = _ScriptedConsolidationModel(['{"merges": [], "archives": []}'])
        outcome = await run_memory_consolidation(
            model,
            asyncio.Event(),
            store=store,
            today_local="2023-05-31",
        )
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(len(model.requests), 1)
        req = model.requests[0]
        self.assertIn("Output language MUST be English", req.instructions)
        self.assertIn("Current local date: 2023-05-31", req.instructions)
        self.assertIn(
            "Review the following active memories", message_text(req.messages[0])
        )
