import asyncio
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from virtualmate.agent import (
    SUBAGENT_READ_ONLY_TOOLS,
    ApprovalDetails,
    ApprovalResolution,
    BackgroundTaskPort,
    RequireApproval,
    RoleProfile,
    RunPermissionPolicy,
    StopSignal,
    build_instructions,
    default_permission_policy,
    filter_subagent_tools,
    local_time_tool,
    task_output_tool,
    task_stop_tool,
)
from virtualmate.agent.permission import ApprovalGate, evaluate_decision
from virtualmate.agent.tool import build_tool_parameters
from virtualmate.agent.tool_execution import (
    ToolApprovalPending,
    ToolCallOutcome,
    execute_tool,
)
from virtualmate.agent.tools import bash_tool
from virtualmate.application import RoleLifecycle, RoleRunGuard
from virtualmate.application._tasks import BackgroundTaskCoordinator
from virtualmate.application._tool_assembly import assemble_turn_tools
from virtualmate.conversations import Conversations
from virtualmate.inbox import EventInbox
from virtualmate.messages import ToolCallContent, message_text
from virtualmate.roles import Roles, WorkspaceStore
from virtualmate.settings import GlobalCapabilitySettings
from virtualmate.storage import connect
from virtualmate.tasks import BackgroundTaskView, TaskRegistry


class _RecordingApprovalGate(ApprovalGate):
    """记录审批请求并在测试预设决策下立即返回。"""

    def __init__(self, decision: ApprovalResolution) -> None:
        self._decision = decision
        self.opened: list[ApprovalDetails] = []
        self.closed: list[str] = []

    def open_request(self, details: ApprovalDetails) -> None:
        self.opened.append(details)

    async def wait_decision(
        self, approval_id: str, stop: StopSignal
    ) -> ApprovalResolution:
        del approval_id, stop
        return self._decision

    def close_request(self, approval_id: str) -> None:
        self.closed.append(approval_id)


class _DummyRunGuard(RoleRunGuard):
    """满足 RoleRunGuard 协议的空闲测试桩。"""

    def __init__(self) -> None:
        self.cleared: list[str] = []

    def has_active_run(self, role_id: str) -> bool:
        del role_id
        return False

    def clear_role_state(self, role_id: str) -> None:
        self.cleared.append(role_id)


class _StubMemoryStore:
    """最小记忆存储测试桩，仅用于 assemble_turn_tools 测试。"""

    def list_active(self) -> tuple[()]:
        return ()

    def active_count(self) -> int:
        return 0

    def save(self, **kwargs: object) -> object:
        del kwargs
        raise NotImplementedError

    def archive(self, memory_id: str) -> str:
        del memory_id
        raise NotImplementedError

    def search(self, *args: object, **kwargs: object) -> tuple[()]:
        del args, kwargs
        return ()

    def apply_consolidation(self, **kwargs: object) -> object:
        del kwargs
        raise NotImplementedError


class _StubHistoryReader:
    """最小历史检索测试桩，仅用于 assemble_turn_tools 测试。"""

    def search_history(self, *args: object, **kwargs: object) -> tuple[()]:
        del args, kwargs
        return ()


def _sleep_command(seconds: float, *, prefix: str = "") -> str:
    """构造跨平台非交互睡眠并可附带前缀输出的命令。"""
    code = (
        f"import sys, time; "
        f"print({prefix!r}, flush=True) if {prefix!r} else None; "
        f"time.sleep({seconds})"
    )
    py = sys.executable
    if sys.platform == "win32":
        return f'& "{py}" -c "{code}"'
    return f'"{py}" -c "{code}"'


def _print_and_exit_command(text: str, *, exit_code: int = 0) -> str:
    """构造跨平台输出文本并以指定退出码结束的命令。"""
    code = f"import sys; print({text!r}, flush=True); sys.exit({exit_code})"
    py = sys.executable
    if sys.platform == "win32":
        return f'& "{py}" -c "{code}"'
    return f'"{py}" -c "{code}"'


class BashModesApprovalAndSchemaTest(unittest.TestCase):
    """验证 bash 双模参数校验、审批卡片模式展示、pre-approval 并发拦截与工具 Schema。"""

    def test_bash_input_validation_and_approval_display_modes(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tool = bash_tool(ws)
            model = tool.input_model
            assert model is not None

            # Sync mode requires timeout <= 600 and rejects missing or >600 timeout (no auto-promote)
            with self.assertRaises(ValidationError):
                model.model_validate({"cwd": ".", "command": "echo hi"})
            with self.assertRaises(ValidationError):
                model.model_validate({"cwd": ".", "command": "echo hi", "timeout": 601})
            sync_req = model.model_validate(
                {"cwd": ".", "command": "echo hi", "timeout": 10}
            )
            self.assertFalse(getattr(sync_req, "background"))
            self.assertEqual(getattr(sync_req, "timeout"), 10.0)

            # Background mode defaults timeout to 1800 and allows up to 1800
            bg_default = model.model_validate(
                {"cwd": ".", "command": "echo hi", "background": True}
            )
            self.assertTrue(getattr(bg_default, "background"))
            self.assertEqual(getattr(bg_default, "timeout"), 1800.0)
            with self.assertRaises(ValidationError):
                model.model_validate(
                    {
                        "cwd": ".",
                        "command": "echo hi",
                        "background": True,
                        "timeout": 1801,
                    }
                )

            policy = default_permission_policy((tool,))
            sync_decision, _ = evaluate_decision(
                "bash",
                "tc-sync",
                {"cwd": ".", "command": "echo hello", "timeout": 15},
                {"bash": tool},
                policy,
            )
            self.assertIsInstance(sync_decision, RequireApproval)
            assert isinstance(sync_decision, RequireApproval)
            self.assertTrue(sync_decision.details.summary.startswith("执行本机命令："))
            self.assertNotIn("background", sync_decision.details.display)

            bg_decision, _ = evaluate_decision(
                "bash",
                "tc-bg",
                {"cwd": ".", "command": "echo hello", "background": True},
                {"bash": tool},
                policy,
            )
            self.assertIsInstance(bg_decision, RequireApproval)
            assert isinstance(bg_decision, RequireApproval)
            self.assertTrue(
                bg_decision.details.summary.startswith("在后台启动本机命令：")
            )
            self.assertIs(bg_decision.details.display.get("background"), True)
            self.assertEqual(
                bg_decision.details.display.get("mode"), "后台异步（不阻塞对话）"
            )
            self.assertEqual(bg_decision.details.display.get("timeout"), 1800.0)

    def test_task_tools_schema_contracts_and_subagent_isolation(self) -> None:
        class _DummyPort:
            def check_bash_launch_available(self) -> str | None:
                return None

            async def launch_bash(self, request: object) -> object:
                del request
                raise NotImplementedError

            def list_tasks(self, *, limit: int = 20) -> tuple[()]:
                del limit
                return ()

            def get_task_output(self, task_id: str, *, max_chars: int = 12_000) -> None:
                del task_id, max_chars
                return None

            async def stop_task(self, task_id: str) -> object:
                del task_id
                raise NotImplementedError

        port: BackgroundTaskPort = _DummyPort()  # type: ignore[assignment]
        t_out = task_output_tool(port)
        t_stop = task_stop_tool(port)
        for tool in (t_out, t_stop):
            self.assertEqual(tool.metadata.domain, "core")
            self.assertTrue(tool.metadata.always_on)
            self.assertFalse(tool.metadata.requires_approval_always)
            self.assertEqual(tool.metadata.content_trust, "trusted")
            self.assertLessEqual(len(tool.definition.description), 160)
            assert tool.input_model is not None
            self.assertEqual(
                tool.definition.parameters,
                build_tool_parameters(tool.input_model),
            )

        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            all_tools = (
                local_time_tool(),
                bash_tool(ws, background_port=port),
                t_out,
                t_stop,
            )
            parent_policy = RunPermissionPolicy(
                enabled_domains=frozenset({"core", "workspace_read", "host_command"}),
                workspace_root=ws,
            )
            sub_tools = filter_subagent_tools(all_tools, parent_policy)
            self.assertEqual(
                [t.definition.name for t in sub_tools],
                ["get_local_time"],
            )
            self.assertNotIn("bash", SUBAGENT_READ_ONLY_TOOLS)
            self.assertNotIn("task_output", SUBAGENT_READ_ONLY_TOOLS)
            self.assertNotIn("task_stop", SUBAGENT_READ_ONLY_TOOLS)

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "virtualmate-v9.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                role = roles.create("小岚", "温和")
                ws = Path(tmp) / "ws"
                ws.mkdir()
                coord = BackgroundTaskCoordinator(conn)
                port_a = coord.for_role(role.id)

                # Even when host_command_enabled=False, existing task unlocks task_output/task_stop
                TaskRegistry(conn).create(role.id, "bash", "历史任务", task_id="t-old")
                assembled = assemble_turn_tools(
                    global_settings=GlobalCapabilitySettings(
                        host_command_enabled=False
                    ),
                    project_root=None,
                    memory_store=_StubMemoryStore(),  # type: ignore[arg-type]
                    history_reader=_StubHistoryReader(),
                    history=(),
                    role_id=role.id,
                    role_workspace_dir=str(ws),
                    background_port=port_a,
                )
                names = [t.definition.name for t in assembled.tools]
                self.assertIn("task_output", names)
                self.assertIn("task_stop", names)
                self.assertNotIn("bash", names)

                instructions = build_instructions(
                    RoleProfile(name="小岚", soul="温和"),
                    tool_names=("bash", "task_output", "task_stop"),
                    tool_metadata=tuple(t.metadata for t in all_tools),
                )
                self.assertIn("background=true", instructions)
                self.assertIn("task_output", instructions)


class BackgroundTaskCoordinatorLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """验证 BackgroundTaskCoordinator 真实进程树生命周期、并发上限、去重唤醒、污点与角色删除释放句柄。"""

    async def test_pre_approval_concurrency_cap_skips_approval_gate(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = base / "ws"
            ws.mkdir()
            with closing(connect(base / "virtualmate-v9.sqlite3")) as conn:
                role = Roles(conn).create("小岚", "温和")
                coord = BackgroundTaskCoordinator(conn, max_concurrent_per_role=3)
                port = coord.for_role(role.id)
                registry = TaskRegistry(conn)
                for i in range(3):
                    registry.create(
                        role.id, "bash", f"占位任务 {i}", task_id=f"busy-{i}"
                    )

                tool = bash_tool(ws, background_port=port)
                policy = default_permission_policy((tool,))
                gate = _RecordingApprovalGate(ApprovalResolution(decision="approved"))

                # Background call must fail BEFORE opening ApprovalGate
                steps: list[object] = []
                async for step in execute_tool(
                    ToolCallContent(
                        tool_call_id="tc-bg-cap",
                        name="bash",
                        arguments={
                            "cwd": ".",
                            "command": "echo hi",
                            "background": True,
                        },
                    ),
                    {"bash": tool},
                    asyncio.Event(),
                    policy=policy,
                    approval_gate=gate,
                ):
                    steps.append(step)

                self.assertEqual(gate.opened, [])
                self.assertFalse(any(isinstance(s, ToolApprovalPending) for s in steps))
                outcome = next(s for s in steps if isinstance(s, ToolCallOutcome))
                self.assertTrue(outcome.message.is_error)
                self.assertEqual(outcome.message.metadata.get("error_type"), "denied")
                self.assertIn("上限", message_text(outcome.message))

                # Sync bash still reaches approval gate normally
                sync_gate = _RecordingApprovalGate(
                    ApprovalResolution(decision="rejected", reason="test")
                )
                sync_steps: list[object] = []
                async for step in execute_tool(
                    ToolCallContent(
                        tool_call_id="tc-sync-ok",
                        name="bash",
                        arguments={"cwd": ".", "command": "echo hi", "timeout": 10},
                    ),
                    {"bash": tool},
                    asyncio.Event(),
                    policy=policy,
                    approval_gate=sync_gate,
                ):
                    sync_steps.append(step)
                self.assertEqual(len(sync_gate.opened), 1)

    async def test_background_completion_scrubs_secrets_enqueues_once_and_taints_task_output(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = base / "ws"
            ws.mkdir()
            with closing(connect(base / "virtualmate-v9.sqlite3")) as conn:
                roles = Roles(conn)
                role_a = roles.create("角色甲", "细心")
                role_b = roles.create("角色乙", "干练")
                wakeups: list[str] = []
                updates: list[BackgroundTaskView] = []
                coord = BackgroundTaskCoordinator(
                    conn,
                    on_task_updated=lambda _r, view: updates.append(view),
                    on_wakeup_ready=lambda rid: wakeups.append(rid),
                )
                try:
                    port_a = coord.for_role(role_a.id, origin_run_id="run-origin-1")
                    port_b = coord.for_role(role_b.id)
                    bash = bash_tool(ws, background_port=port_a)
                    t_out_a = task_output_tool(port_a)
                    t_out_b = task_output_tool(port_b)
                    policy = RunPermissionPolicy(
                        enabled_domains=frozenset({"core", "host_command"}),
                        workspace_root=ws,
                    )
                    gate = _RecordingApprovalGate(
                        ApprovalResolution(decision="approved")
                    )

                    secret = "sk-ant-verysecret1234567890"
                    cmd = _print_and_exit_command(f"hello-bg {secret}", exit_code=0)
                    launch_steps: list[object] = []
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="tc-launch",
                            name="bash",
                            arguments={"cwd": ".", "command": cmd, "background": True},
                        ),
                        {"bash": bash, "task_output": t_out_a},
                        asyncio.Event(),
                        policy=policy,
                        approval_gate=gate,
                    ):
                        launch_steps.append(step)

                    launch_outcome = next(
                        s for s in launch_steps if isinstance(s, ToolCallOutcome)
                    )
                    self.assertFalse(launch_outcome.message.is_error)
                    self.assertIs(
                        launch_outcome.message.metadata.get("background"), True
                    )
                    task_id = str(launch_outcome.message.metadata["task_id"])

                    # Wait for task to finish naturally
                    for _ in range(100):
                        row = TaskRegistry(conn).get(task_id)
                        if row is not None and row.status == "succeeded":
                            break
                        await asyncio.sleep(0.05)

                    finished = TaskRegistry(conn).get(task_id)
                    assert finished is not None
                    self.assertEqual(finished.status, "succeeded")
                    self.assertEqual(finished.exit_code, 0)
                    self.assertEqual(finished.origin_run_id, "run-origin-1")
                    self.assertEqual(finished.origin_tool_call_id, "tc-launch")
                    self.assertIn("hello-bg", finished.output_tail)
                    self.assertNotIn(secret, finished.output_tail)
                    self.assertIn("<REDACTED>", finished.output_tail)

                    # Exactly 1 wakeup event enqueued in inbox
                    pending = EventInbox(conn).list_pending(role_a.id)
                    self.assertEqual(len(pending), 1)
                    self.assertEqual(pending[0].task_id, task_id)
                    self.assertEqual(pending[0].trust, "workspace")
                    self.assertFalse(pending[0].deliver_on_restart)
                    self.assertEqual(wakeups, [role_a.id])
                    self.assertGreaterEqual(len(updates), 2)

                    # task_output list mode (no task_id) stays trusted (no taint)
                    list_steps: list[object] = []
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="tc-list", name="task_output", arguments={}
                        ),
                        {"task_output": t_out_a},
                        asyncio.Event(),
                        policy=policy,
                    ):
                        list_steps.append(step)
                    list_outcome = next(
                        s for s in list_steps if isinstance(s, ToolCallOutcome)
                    )
                    self.assertFalse(list_outcome.message.is_error)
                    self.assertFalse(list_outcome.security.tainted)
                    self.assertEqual(
                        list_outcome.message.metadata.get("content_trust"), "trusted"
                    )

                    # task_output with task_id propagates workspace + local_tainted=True
                    read_steps: list[object] = []
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="tc-read",
                            name="task_output",
                            arguments={"task_id": task_id, "max_chars": 500},
                        ),
                        {"task_output": t_out_a},
                        asyncio.Event(),
                        policy=policy,
                    ):
                        read_steps.append(step)
                    read_outcome = next(
                        s for s in read_steps if isinstance(s, ToolCallOutcome)
                    )
                    self.assertFalse(read_outcome.message.is_error)
                    self.assertTrue(read_outcome.security.tainted)
                    self.assertTrue(read_outcome.security.local_tainted)
                    self.assertEqual(
                        read_outcome.message.metadata.get("content_trust"), "workspace"
                    )
                    self.assertIs(
                        read_outcome.message.metadata.get("local_tainted"), True
                    )
                    self.assertNotIn(secret, message_text(read_outcome.message))

                    # Cross-role task_output is denied cleanly without taint
                    cross_steps: list[object] = []
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="tc-cross",
                            name="task_output",
                            arguments={"task_id": task_id},
                        ),
                        {"task_output": t_out_b},
                        asyncio.Event(),
                        policy=policy,
                    ):
                        cross_steps.append(step)
                    cross_outcome = next(
                        s for s in cross_steps if isinstance(s, ToolCallOutcome)
                    )
                    self.assertTrue(cross_outcome.message.is_error)
                    self.assertEqual(
                        cross_outcome.message.metadata.get("error_type"), "not_found"
                    )
                    self.assertFalse(cross_outcome.security.tainted)
                finally:
                    await coord.close()

    async def test_background_timeout_and_stop_task_idempotency_without_wakeup(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = base / "ws"
            ws.mkdir()
            with closing(connect(base / "virtualmate-v9.sqlite3")) as conn:
                roles = Roles(conn)
                role = roles.create("小岚", "温和")
                role_other = roles.create("阿夜", "冷静")
                wakeups: list[str] = []
                coord = BackgroundTaskCoordinator(
                    conn,
                    on_wakeup_ready=lambda rid: wakeups.append(rid),
                    tail_flush_interval_seconds=0.1,
                )
                try:
                    port = coord.for_role(role.id)
                    port_other = coord.for_role(role_other.id)
                    t_stop = task_stop_tool(port)
                    policy = RunPermissionPolicy(
                        enabled_domains=frozenset({"core", "host_command"}),
                        workspace_root=ws,
                    )

                    # 1) Stop running task via task_stop -> cancelled, NO inbox wakeup, idempotent repeat
                    from virtualmate.agent import BackgroundBashLaunchRequest

                    snap_stop = await port.launch_bash(
                        BackgroundBashLaunchRequest(
                            command=_sleep_command(30, prefix="running-before-stop"),
                            cwd=str(ws),
                            timeout_seconds=60.0,
                        )
                    )
                    live_out = None
                    for _ in range(100):
                        live_out = port.get_task_output(snap_stop.task_id)
                        if (
                            live_out is not None
                            and "running-before-stop" in live_out.output_tail
                        ):
                            break
                        await asyncio.sleep(0.05)
                    assert live_out is not None
                    self.assertIn("running-before-stop", live_out.output_tail)

                    # Cross-role stop fails cleanly
                    other_stop = await port_other.stop_task(snap_stop.task_id)
                    self.assertFalse(other_stop.found)
                    self.assertFalse(other_stop.stopped)

                    stop_steps: list[object] = []
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="tc-stop-1",
                            name="task_stop",
                            arguments={"task_id": snap_stop.task_id},
                        ),
                        {"task_stop": t_stop},
                        asyncio.Event(),
                        policy=policy,
                    ):
                        stop_steps.append(step)
                    stop_outcome = next(
                        s for s in stop_steps if isinstance(s, ToolCallOutcome)
                    )
                    self.assertFalse(stop_outcome.message.is_error)
                    self.assertIs(stop_outcome.message.metadata.get("stopped"), True)
                    self.assertEqual(
                        stop_outcome.message.metadata.get("status"), "cancelled"
                    )

                    # Idempotent second stop
                    repeat_stop = await port.stop_task(snap_stop.task_id)
                    self.assertTrue(repeat_stop.found)
                    self.assertFalse(repeat_stop.stopped)
                    self.assertEqual(repeat_stop.status, "cancelled")

                    # No inbox wakeup for stopped task!
                    self.assertFalse(EventInbox(conn).has_pending(role.id))
                    self.assertEqual(wakeups, [])

                    # 2) Background timeout -> timed_out + inbox wakeup
                    snap_to = await port.launch_bash(
                        BackgroundBashLaunchRequest(
                            command=_sleep_command(30, prefix="will-timeout"),
                            cwd=str(ws),
                            timeout_seconds=0.4,
                        )
                    )
                    for _ in range(100):
                        row = TaskRegistry(conn).get(snap_to.task_id)
                        if row is not None and row.status == "timed_out":
                            break
                        await asyncio.sleep(0.05)
                    timed_row = TaskRegistry(conn).get(snap_to.task_id)
                    assert timed_row is not None
                    self.assertEqual(timed_row.status, "timed_out")
                    self.assertTrue(EventInbox(conn).has_pending(role.id))
                    self.assertEqual(wakeups, [role.id])
                finally:
                    await coord.close()

    async def test_role_delete_async_releases_windows_cwd_and_close_interrupts_without_wakeup(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "workspaces"
            workspaces = WorkspaceStore(ws_root)
            with closing(connect(base / "virtualmate-v9.sqlite3")) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                wakeups: list[str] = []
                coord = BackgroundTaskCoordinator(
                    conn,
                    on_wakeup_ready=lambda rid: wakeups.append(rid),
                )
                try:
                    run_guard = _DummyRunGuard()
                    lifecycle = RoleLifecycle(
                        roles,
                        run_guard,
                        conversations=conversations,
                        workspaces=workspaces,
                        tasks=coord,
                    )

                    r_del = lifecycle.create("待删除角色", "温和")
                    r_close = lifecycle.create("关闭测试角色", "冷静")
                    del_ws = workspaces.ensure_default(r_del.id)
                    close_ws = workspaces.ensure_default(r_close.id)

                    from virtualmate.agent import BackgroundBashLaunchRequest

                    await coord.for_role(r_del.id).launch_bash(
                        BackgroundBashLaunchRequest(
                            command=_sleep_command(30, prefix="hold-cwd"),
                            cwd=str(del_ws),
                            timeout_seconds=60.0,
                        )
                    )
                    await asyncio.sleep(0.2)

                    # delete_async must stop process tree and release cwd handle before deleting managed workspace
                    await lifecycle.delete_async(r_del.id)
                    self.assertFalse(del_ws.exists())
                    self.assertEqual(TaskRegistry(conn).list_for_role(r_del.id), [])
                    self.assertFalse(EventInbox(conn).has_pending(r_del.id))

                    # Launch task on survivor role, then close() coordinator
                    snap_close = await coord.for_role(r_close.id).launch_bash(
                        BackgroundBashLaunchRequest(
                            command=_sleep_command(30, prefix="hold-close"),
                            cwd=str(close_ws),
                            timeout_seconds=60.0,
                        )
                    )
                    await asyncio.sleep(0.2)
                    await coord.close()

                    interrupted = TaskRegistry(conn).get(snap_close.task_id)
                    assert interrupted is not None
                    self.assertEqual(interrupted.status, "interrupted")
                    self.assertFalse(EventInbox(conn).has_pending(r_close.id))
                    self.assertEqual(wakeups, [])

                    # Startup reconciliation hook fires for resumable tasks
                    TaskRegistry(conn).create(
                        r_close.id,
                        "subagent",
                        "可恢复任务",
                        task_id="resumable-1",
                        recovery_policy="resumable",
                        status="running",
                    )
                    resumed: list[tuple[str, ...]] = []
                    task_rec, _ = coord.reconcile_startup(
                        on_resumable=lambda ids: resumed.append(ids)
                    )
                    self.assertEqual(task_rec.resumable_task_ids, ("resumable-1",))
                    self.assertEqual(resumed, [("resumable-1",)])
                finally:
                    await coord.close()
