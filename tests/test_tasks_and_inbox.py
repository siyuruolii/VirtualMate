import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from virtualmate.inbox import (
    EventInbox,
    InboxEvent,
    StartupInboxReconciliation,
)
from virtualmate.roles import Roles
from virtualmate.storage import connect
from virtualmate.tasks import (
    BackgroundTask,
    BackgroundTaskView,
    StartupTaskReconciliation,
    TaskRegistry,
)


class TaskAndInboxModelsTest(unittest.TestCase):
    """验证 BackgroundTask、BackgroundTaskView 与 InboxEvent 的严格模型约束。"""

    def test_background_task_strict_validation_and_view_projection(self) -> None:
        running = BackgroundTask(
            id="task-1",
            role_id="role-1",
            kind="bash",
            summary="运行构建脚本",
            origin_run_id="run-1",
            origin_tool_call_id="tc-1",
            created_at="2026-12-06T00:00:00+00:00",
            started_at="2026-12-06T00:00:01+00:00",
            updated_at="2026-12-06T00:00:01+00:00",
        )
        self.assertEqual(running.recovery_policy, "ephemeral")
        self.assertEqual(running.status, "running")
        self.assertFalse(running.output_truncated)
        self.assertIsNone(running.ended_at)

        view = BackgroundTaskView.from_task(running)
        self.assertEqual(view.id, running.id)
        self.assertEqual(view.role_id, running.role_id)
        self.assertEqual(view.summary, running.summary)
        self.assertEqual(view.status, "running")

        with self.assertRaises(ValidationError):
            running.status = "succeeded"
        with self.assertRaises(ValidationError):
            BackgroundTask(
                id="task-extra",
                role_id="role-1",
                kind="bash",
                summary="测试",
                created_at="2026-12-06T00:00:00+00:00",
                updated_at="2026-12-06T00:00:00+00:00",
                extra_field=1,  # type: ignore[call-arg]
            )
        with self.assertRaises(ValidationError):
            BackgroundTask(
                id="task-bad-bool",
                role_id="role-1",
                kind="bash",
                status="succeeded",
                summary="测试",
                exit_code=True,
                created_at="2026-12-06T00:00:00+00:00",
                ended_at="2026-12-06T00:00:05+00:00",
                updated_at="2026-12-06T00:00:05+00:00",
            )

        # Active tasks cannot set ended_at; terminal tasks must set ended_at
        for bad_kwargs in (
            {"status": "pending", "ended_at": "2026-12-06T00:00:02+00:00"},
            {"status": "running", "ended_at": "2026-12-06T00:00:02+00:00"},
            {"status": "succeeded", "ended_at": None},
            {"status": "failed", "ended_at": None},
            {"status": "cancelled", "ended_at": None},
            {"status": "timed_out", "ended_at": None},
            {"status": "interrupted", "ended_at": None},
            {"id": "   "},
            {"role_id": ""},
            {"kind": "  \t  "},
            {"summary": "   "},
            {"origin_run_id": "   "},
            {"started_at": ""},
        ):
            payload: dict[str, object] = {
                "id": "task-inv",
                "role_id": "role-1",
                "kind": "bash",
                "summary": "有效摘要",
                "created_at": "2026-12-06T00:00:00+00:00",
                "updated_at": "2026-12-06T00:00:00+00:00",
            }
            payload.update(bad_kwargs)
            with (
                self.subTest(bad_kwargs=bad_kwargs),
                self.assertRaises(ValidationError),
            ):
                BackgroundTask(**payload)  # type: ignore[arg-type]

    def test_inbox_event_strict_validation(self) -> None:
        event = InboxEvent(
            seq=1,
            id="evt-1",
            role_id="role-1",
            source="bash",
            kind="task_completed",
            trust="workspace",
            dedupe_key="task:t1:terminal",
            task_id="t1",
            deliver_on_restart=False,
            payload_json='{"task_id":"t1"}',
            created_at="2026-12-06T00:00:00+00:00",
        )
        self.assertEqual(event.status, "pending")
        self.assertFalse(event.deliver_on_restart)

        with self.assertRaises(ValidationError):
            event.status = "consumed"
        for bad_kwargs in (
            {"seq": 0},
            {"seq": -1},
            {"seq": True},
            {"id": "   "},
            {"role_id": ""},
            {"source": "   "},
            {"kind": "   "},
            {"trust": "untrusted"},
            {"status": "unknown"},
            {"dedupe_key": "   "},
            {"task_id": ""},
            {"consumed_run_id": "   "},
            {"deliver_on_restart": 1},
        ):
            payload: dict[str, object] = {
                "seq": 1,
                "id": "evt-bad",
                "role_id": "role-1",
                "source": "bash",
                "kind": "task_completed",
                "trust": "workspace",
                "created_at": "2026-12-06T00:00:00+00:00",
            }
            payload.update(bad_kwargs)
            with (
                self.subTest(bad_kwargs=bad_kwargs),
                self.assertRaises(ValidationError),
            ):
                InboxEvent(**payload)  # type: ignore[arg-type]


class TaskRegistryAndEventInboxStorageTest(unittest.TestCase):
    """验证 SQLite v9 任务注册表与事件收件箱的仓储契约、约束、原子事务、冷启动对账与级联删除。"""

    def test_ddl_check_constraints_reject_invalid_rows(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v9.sqlite3"
            with closing(connect(db_path)) as conn:
                role = Roles(conn).create("小岚", "温和")

                invalid_task_sqls = (
                    f"INSERT INTO task_registry (id, role_id, kind, status, summary, created_at, updated_at) "
                    f"VALUES ('   ', '{role.id}', 'bash', 'running', 's', 't', 't')",
                    f"INSERT INTO task_registry (id, role_id, kind, status, summary, created_at, updated_at) "
                    f"VALUES ('t1', '{role.id}', '   ', 'running', 's', 't', 't')",
                    f"INSERT INTO task_registry (id, role_id, kind, status, summary, created_at, updated_at) "
                    f"VALUES ('t2', '{role.id}', 'bash', 'running', '   ', 't', 't')",
                    f"INSERT INTO task_registry (id, role_id, kind, recovery_policy, status, summary, created_at, updated_at) "
                    f"VALUES ('t3', '{role.id}', 'bash', 'bad', 'running', 's', 't', 't')",
                    f"INSERT INTO task_registry (id, role_id, kind, status, summary, created_at, ended_at, updated_at) "
                    f"VALUES ('t4', '{role.id}', 'bash', 'running', 's', 't', 't', 't')",
                    f"INSERT INTO task_registry (id, role_id, kind, status, summary, created_at, ended_at, updated_at) "
                    f"VALUES ('t5', '{role.id}', 'bash', 'succeeded', 's', 't', NULL, 't')",
                    "INSERT INTO task_registry (id, role_id, kind, status, summary, created_at, updated_at) "
                    "VALUES ('t6', 'missing-role', 'bash', 'running', 's', 't', 't')",
                )
                for sql in invalid_task_sqls:
                    with (
                        self.subTest(sql=sql),
                        self.assertRaises(sqlite3.IntegrityError),
                    ):
                        conn.execute(sql)

                invalid_inbox_sqls = (
                    f"INSERT INTO inbox (id, role_id, source, kind, trust, created_at) "
                    f"VALUES ('   ', '{role.id}', 'bash', 'done', 'workspace', 't')",
                    f"INSERT INTO inbox (id, role_id, source, kind, trust, created_at) "
                    f"VALUES ('e1', '{role.id}', '   ', 'done', 'workspace', 't')",
                    f"INSERT INTO inbox (id, role_id, source, kind, trust, created_at) "
                    f"VALUES ('e2', '{role.id}', 'bash', '   ', 'workspace', 't')",
                    f"INSERT INTO inbox (id, role_id, source, kind, trust, created_at) "
                    f"VALUES ('e3', '{role.id}', 'bash', 'done', 'untrusted', 't')",
                    f"INSERT INTO inbox (id, role_id, source, kind, trust, status, created_at) "
                    f"VALUES ('e4', '{role.id}', 'bash', 'done', 'workspace', 'bad', 't')",
                    f"INSERT INTO inbox (id, role_id, source, kind, trust, task_id, created_at) "
                    f"VALUES ('e5', '{role.id}', 'bash', 'done', 'workspace', 'missing-task', 't')",
                )
                for sql in invalid_inbox_sqls:
                    with (
                        self.subTest(sql=sql),
                        self.assertRaises(sqlite3.IntegrityError),
                    ):
                        conn.execute(sql)

    def test_task_registry_lifecycle_scoping_and_idempotent_completion(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v9.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                role_a = roles.create("角色甲", "细心")
                role_b = roles.create("角色乙", "干练")
                registry = TaskRegistry(conn)

                t_pending = registry.create(
                    role_a.id,
                    "subagent",
                    "等待中的子任务",
                    task_id="t-pending",
                    recovery_policy="resumable",
                    status="pending",
                    now="2026-12-06T00:00:01+00:00",
                )
                self.assertIsNone(t_pending.started_at)
                self.assertEqual(t_pending.status, "pending")

                t_run1 = registry.create(
                    role_a.id,
                    "bash",
                    "执行测试套件",
                    task_id="t-run-1",
                    origin_run_id="run-100",
                    origin_tool_call_id="tc-100",
                    metadata_json='{"command":"pytest"}',
                    now="2026-12-06T00:00:02+00:00",
                )
                self.assertEqual(t_run1.started_at, "2026-12-06T00:00:02+00:00")
                self.assertEqual(registry.count_active_for_role(role_a.id), 2)
                self.assertEqual(registry.count_active_for_role(role_b.id), 0)

                # Role-scoped get prevents cross-role access
                self.assertIsNotNone(registry.get("t-run-1"))
                self.assertIsNotNone(registry.get("t-run-1", role_id=role_a.id))
                self.assertIsNone(registry.get("t-run-1", role_id=role_b.id))
                self.assertIsNone(registry.get("   "))

                # Update output tail on active task
                updated = registry.update_output_tail(
                    "t-run-1",
                    "line 1\nline 2\n",
                    output_truncated=True,
                    now="2026-12-06T00:00:03+00:00",
                )
                assert updated is not None
                self.assertEqual(updated.output_tail, "line 1\nline 2\n")
                self.assertTrue(updated.output_truncated)
                self.assertEqual(updated.updated_at, "2026-12-06T00:00:03+00:00")

                # Complete task and verify idempotency (second complete returns None)
                completed = registry.complete(
                    "t-run-1",
                    "succeeded",
                    exit_code=0,
                    now="2026-12-06T00:00:04+00:00",
                )
                assert completed is not None
                self.assertEqual(completed.status, "succeeded")
                self.assertEqual(completed.exit_code, 0)
                self.assertEqual(completed.ended_at, "2026-12-06T00:00:04+00:00")
                # Preserves existing output_tail when omitted on complete()
                self.assertEqual(completed.output_tail, "line 1\nline 2\n")
                self.assertTrue(completed.output_truncated)
                self.assertEqual(registry.count_active_for_role(role_a.id), 1)

                # Late update_output_tail or second complete on terminal task returns None
                self.assertIsNone(
                    registry.update_output_tail(
                        "t-run-1",
                        "late output",
                        now="2026-12-06T00:00:05+00:00",
                    )
                )
                self.assertIsNone(
                    registry.complete(
                        "t-run-1",
                        "failed",
                        exit_code=1,
                        error_message="late fail",
                        now="2026-12-06T00:00:06+00:00",
                    )
                )
                persisted = registry.get("t-run-1")
                assert persisted is not None
                self.assertEqual(persisted.status, "succeeded")
                self.assertEqual(persisted.output_tail, "line 1\nline 2\n")

                # Invalid complete inputs rejected
                with self.assertRaises(ValueError):
                    registry.complete("t-pending", "running")
                with self.assertRaises(ValueError):
                    registry.complete("t-pending", "succeeded", exit_code=True)

                # list_for_role places active tasks first, then recent terminal tasks
                t_run2 = registry.create(
                    role_a.id,
                    "schedule",
                    "活跃定时任务",
                    task_id="t-run-2",
                    now="2026-12-06T00:00:07+00:00",
                )
                all_tasks = registry.list_for_role(role_a.id)
                self.assertEqual(
                    [t.id for t in all_tasks],
                    [t_run2.id, t_pending.id, completed.id],
                )
                active_tasks = registry.list_for_role(role_a.id, active_only=True)
                self.assertEqual(
                    [t.id for t in active_tasks], [t_run2.id, t_pending.id]
                )
                self.assertEqual(registry.list_for_role(role_a.id, limit=0), [])

    def test_inbox_dedupe_fifo_claim_and_atomic_completion_tx(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v9.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                role_a = roles.create("角色甲", "细心")
                role_b = roles.create("角色乙", "干练")
                registry = TaskRegistry(conn)
                inbox = EventInbox(conn)

                t1 = registry.create(
                    role_a.id,
                    "bash",
                    "后台脚本 1",
                    task_id="task-a1",
                    now="2026-12-06T00:00:01+00:00",
                )

                # Atomic task completion + inbox enqueue in single transaction (including optional metadata_json merge)
                with conn:
                    done = registry.complete_in_tx(
                        t1.id,
                        "succeeded",
                        output_tail="ok",
                        exit_code=0,
                        metadata_json='{"exit_code":0,"content_trust":"workspace"}',
                        now="2026-12-06T00:00:02+00:00",
                    )
                    assert done is not None
                    self.assertEqual(
                        done.metadata_json,
                        '{"exit_code":0,"content_trust":"workspace"}',
                    )
                    e1 = inbox.enqueue_in_tx(
                        role_a.id,
                        source="bash",
                        kind="task_completed",
                        trust="workspace",
                        dedupe_key=f"task:{t1.id}:terminal",
                        task_id=t1.id,
                        payload_json='{"status":"succeeded"}',
                        now="2026-12-06T00:00:02+00:00",
                    )
                    dup = inbox.enqueue_in_tx(
                        role_a.id,
                        source="bash",
                        kind="task_completed",
                        trust="workspace",
                        dedupe_key=f"task:{t1.id}:terminal",
                        task_id=t1.id,
                        payload_json='{"status":"succeeded"}',
                        now="2026-12-06T00:00:03+00:00",
                    )
                self.assertIsNotNone(e1)
                self.assertIsNone(dup)

                # Different roles can share the same dedupe_key; NULL dedupe_key allows multiple events
                e_role_b = inbox.enqueue(
                    role_b.id,
                    source="webhook",
                    kind="webhook_received",
                    trust="external",
                    dedupe_key=f"task:{t1.id}:terminal",
                    deliver_on_restart=True,
                    now="2026-12-06T00:00:04+00:00",
                )
                e2 = inbox.enqueue(
                    role_a.id,
                    source="schedule",
                    kind="cron_fired",
                    trust="trusted",
                    dedupe_key=None,
                    now="2026-12-06T00:00:05+00:00",
                )
                e3 = inbox.enqueue(
                    role_a.id,
                    source="schedule",
                    kind="cron_fired",
                    trust="trusted",
                    dedupe_key=None,
                    now="2026-12-06T00:00:06+00:00",
                )
                assert (
                    e1 is not None
                    and e2 is not None
                    and e3 is not None
                    and e_role_b is not None
                )

                self.assertTrue(inbox.has_pending(role_a.id))
                self.assertEqual(
                    [ev.id for ev in inbox.list_pending(role_a.id)],
                    [e1.id, e2.id, e3.id],
                )
                self.assertEqual(
                    [ev.id for ev in inbox.list_pending(role_a.id, limit=2)],
                    [e1.id, e2.id],
                )
                self.assertEqual(inbox.list_pending(role_a.id, limit=0), [])

                # Atomic FIFO claim consumes only target role's pending events
                with conn:
                    claimed = inbox.claim_pending_in_tx(
                        role_a.id,
                        consumed_run_id="run-wakeup-1",
                        consumed_entry_id="entry-wakeup-1",
                        now="2026-12-06T00:00:07+00:00",
                    )
                self.assertEqual([ev.id for ev in claimed], [e1.id, e2.id, e3.id])
                self.assertTrue(all(ev.status == "consumed" for ev in claimed))
                self.assertTrue(
                    all(ev.consumed_run_id == "run-wakeup-1" for ev in claimed)
                )
                self.assertTrue(
                    all(ev.consumed_entry_id == "entry-wakeup-1" for ev in claimed)
                )
                self.assertFalse(inbox.has_pending(role_a.id))
                self.assertEqual(inbox.list_pending(role_a.id), [])
                # Role B remains untouched
                self.assertTrue(inbox.has_pending(role_b.id))

                with conn:
                    second_claim = inbox.claim_pending_in_tx(role_a.id)
                self.assertEqual(second_claim, [])

                # Rollback inside caller transaction rolls back both task completion and inbox insert
                t2 = registry.create(
                    role_a.id,
                    "bash",
                    "将回滚的任务",
                    task_id="task-rollback",
                    now="2026-12-06T00:00:08+00:00",
                )
                with self.assertRaises(RuntimeError):
                    with conn:
                        registry.complete_in_tx(
                            t2.id,
                            "failed",
                            exit_code=1,
                            now="2026-12-06T00:00:09+00:00",
                        )
                        inbox.enqueue_in_tx(
                            role_a.id,
                            source="bash",
                            kind="task_completed",
                            trust="workspace",
                            task_id=t2.id,
                            now="2026-12-06T00:00:09+00:00",
                        )
                        raise RuntimeError("boom")
                persisted_t2 = registry.get(t2.id)
                assert persisted_t2 is not None
                self.assertEqual(persisted_t2.status, "running")
                self.assertFalse(inbox.has_pending(role_a.id))

    def test_startup_reconciliation_and_role_delete_cascade(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v9.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                role_target = roles.create("删除角色", "温和")
                role_survivor = roles.create("保留角色", "冷静")
                registry = TaskRegistry(conn)
                inbox = EventInbox(conn)

                t_eph_run = registry.create(
                    role_target.id,
                    "bash",
                    "未完成的临时命令",
                    task_id="t-eph-run",
                    recovery_policy="ephemeral",
                    status="running",
                    now="2026-12-06T00:00:01+00:00",
                )
                t_eph_pend = registry.create(
                    role_survivor.id,
                    "bash",
                    "排队中的临时命令",
                    task_id="t-eph-pend",
                    recovery_policy="ephemeral",
                    status="pending",
                    now="2026-12-06T00:00:02+00:00",
                )
                t_resumable = registry.create(
                    role_survivor.id,
                    "subagent",
                    "可恢复的长任务",
                    task_id="t-resumable",
                    recovery_policy="resumable",
                    status="running",
                    now="2026-12-06T00:00:03+00:00",
                )
                t_done = registry.create(
                    role_target.id,
                    "bash",
                    "已完成的任务",
                    task_id="t-done",
                    now="2026-12-06T00:00:04+00:00",
                )
                registry.complete(
                    t_done.id,
                    "succeeded",
                    exit_code=0,
                    now="2026-12-06T00:00:05+00:00",
                )

                ev_ephemeral = inbox.enqueue(
                    role_target.id,
                    source="bash",
                    kind="task_completed",
                    trust="workspace",
                    task_id=t_done.id,
                    deliver_on_restart=False,
                    event_id="evt-ephemeral",
                    now="2026-12-06T00:00:05+00:00",
                )
                ev_restartable = inbox.enqueue(
                    role_survivor.id,
                    source="webhook",
                    kind="webhook_received",
                    trust="external",
                    deliver_on_restart=True,
                    event_id="evt-restartable",
                    now="2026-12-06T00:00:06+00:00",
                )
                assert ev_ephemeral is not None and ev_restartable is not None

                with conn:
                    task_rec = registry.reconcile_startup_in_tx(
                        now="2026-12-06T00:01:00+00:00"
                    )
                    inbox_rec = inbox.expire_non_restartable_in_tx()

                self.assertIsInstance(task_rec, StartupTaskReconciliation)
                self.assertEqual(
                    task_rec.interrupted_task_ids, (t_eph_run.id, t_eph_pend.id)
                )
                self.assertEqual(task_rec.resumable_task_ids, (t_resumable.id,))

                interrupted_run = registry.get(t_eph_run.id)
                assert interrupted_run is not None
                self.assertEqual(interrupted_run.status, "interrupted")
                self.assertEqual(interrupted_run.ended_at, "2026-12-06T00:01:00+00:00")
                self.assertIsNotNone(interrupted_run.error_message)

                # Resumable task remains running, and completed task stays succeeded
                resumable_after = registry.get(t_resumable.id)
                assert resumable_after is not None
                self.assertEqual(resumable_after.status, "running")
                done_after = registry.get(t_done.id)
                assert done_after is not None
                self.assertEqual(done_after.status, "succeeded")

                self.assertIsInstance(inbox_rec, StartupInboxReconciliation)
                self.assertEqual(inbox_rec.expired_event_ids, (ev_ephemeral.id,))
                self.assertEqual(inbox_rec.retained_pending_count, 1)
                self.assertFalse(inbox.has_pending(role_target.id))
                self.assertEqual(
                    [ev.id for ev in inbox.list_pending(role_survivor.id)],
                    [ev_restartable.id],
                )

                # Deleting target role cascades only its tasks & inbox rows
                roles.delete(role_target.id)
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM task_registry WHERE role_id = ?",
                        (role_target.id,),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM inbox WHERE role_id = ?",
                        (role_target.id,),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(len(registry.list_for_role(role_survivor.id)), 2)
                self.assertEqual(len(inbox.list_pending(role_survivor.id)), 1)
