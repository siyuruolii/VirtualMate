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

            def check_subagent_launch_available(self) -> str | None:
                return None

            async def launch_subagent(self, request: object) -> object:
                del request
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


class BackgroundSubagentCoordinatorTest(unittest.IsolatedAsyncioTestCase):
    """验证 BackgroundTaskCoordinator 托管后台子代理、共享配额、停止级联、污点传递与独立轨迹。"""

    async def test_background_subagent_live_progress_completion_shared_cap_and_task_output(
        self,
    ) -> None:
        from collections.abc import AsyncGenerator

        from virtualmate.adapters.provider import ModelInput
        from virtualmate.adapters.provider_stream import StreamingProvider
        from virtualmate.agent import (
            BackgroundBashLaunchRequest,
            BackgroundSubagentLaunchRequest,
            BackgroundSubagentOutcome,
            BackgroundTaskSnapshot,
            RunTrace,
            ToolError,
            run_background_subagent,
        )
        from virtualmate.messages import ToolCallContent

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws = base / "ws"
            ws.mkdir()
            db_path = base / "virtualmate-v9.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                role = roles.create("后台研究员", "细致")
                wakeups: list[str] = []
                traces: list[RunTrace] = []
                coord = BackgroundTaskCoordinator(
                    conn,
                    on_wakeup_ready=lambda rid: wakeups.append(rid),
                    on_trace=traces.append,
                    tail_flush_interval_seconds=0.05,
                )
                port = coord.for_role(role.id, origin_run_id="run-parent-1")
                try:
                    # 1) task_output_tool uses snapshot.local_tainted directly (external without local taint vs with)
                    class _SnapshotPort:
                        def check_bash_launch_available(self) -> str | None:
                            return None

                        async def launch_bash(self, _req: object) -> object:
                            raise NotImplementedError

                        def check_subagent_launch_available(self) -> str | None:
                            return None

                        async def launch_subagent(self, _req: object) -> object:
                            raise NotImplementedError

                        def list_tasks(
                            self, *, limit: int = 20
                        ) -> tuple[BackgroundTaskSnapshot, ...]:
                            del limit
                            return ()

                        def get_task_output(
                            self, task_id: str, *, max_chars: int = 12_000
                        ) -> BackgroundTaskSnapshot | None:
                            del max_chars
                            if task_id == "web-only":
                                return BackgroundTaskSnapshot(
                                    task_id="web-only",
                                    kind="subagent",
                                    status="succeeded",
                                    summary="纯联网调研",
                                    content_trust="external",
                                    local_tainted=False,
                                    output_tail="web summary",
                                )
                            return BackgroundTaskSnapshot(
                                task_id="hybrid",
                                kind="subagent",
                                status="succeeded",
                                summary="混合任务",
                                content_trust="external",
                                local_tainted=True,
                                output_tail="hybrid summary",
                            )

                        async def stop_task(self, _task_id: str) -> object:
                            raise NotImplementedError

                    out_tool = task_output_tool(_SnapshotPort())  # type: ignore[arg-type]
                    web_res = await out_tool.execute(
                        {"task_id": "web-only"}, lambda _c: None, None
                    )
                    self.assertEqual(web_res.metadata.get("content_trust"), "external")
                    self.assertIs(web_res.metadata.get("local_tainted"), False)
                    hyb_res = await out_tool.execute(
                        {"task_id": "hybrid"}, lambda _c: None, None
                    )
                    self.assertEqual(hyb_res.metadata.get("content_trust"), "external")
                    self.assertIs(hyb_res.metadata.get("local_tainted"), True)

                    # 2) assemble_turn_tools exposes task_output/task_stop when spawn permitted even if host_command=False
                    assembled_spawn = assemble_turn_tools(
                        global_settings=GlobalCapabilitySettings(
                            workspace_read_enabled=True,
                            host_command_enabled=False,
                        ),
                        project_root=None,
                        role_id=role.id,
                        role_workspace_dir=str(ws),
                        memory_store=_StubMemoryStore(),  # type: ignore[arg-type]
                        history_reader=_StubHistoryReader(),
                        history=(),
                        subagent_model=StreamingProvider(),
                        background_port=port,
                    )
                    names = [t.definition.name for t in assembled_spawn.tools]
                    self.assertIn("task_output", names)
                    self.assertIn("task_stop", names)
                    self.assertIn("spawn", names)

                    # 3) Launch a live background subagent reporting progress -> task_output sees live trust & tail;
                    #    completion merges metadata_json, enqueues inbox (source="subagent"), and emits RunTrace
                    gate_finish = asyncio.Event()

                    async def _live_exec(
                        stop_ev: asyncio.Event,
                        report: object,
                    ) -> BackgroundSubagentOutcome:
                        del stop_ev
                        assert callable(report)
                        report("正在查阅资料（第 1/24 轮）", "trusted", False)
                        await asyncio.sleep(0.08)
                        report("读取文件内容完成", "workspace", True)
                        await gate_finish.wait()
                        from virtualmate.agent.trace import (
                            TraceCaptureConfig,
                            TraceObserver,
                        )

                        obs = TraceObserver(
                            "b" * 32,
                            role_id=role.id,
                            trigger="subagent",
                            capture=TraceCaptureConfig(capture_content=False),
                            attributes={"profile": "general"},
                        )
                        tr = obs.finalize("ok", stop_reason="completed")
                        return BackgroundSubagentOutcome(
                            text="已整理工作区与网页结果（secret=sk-bg-secret-123456）。",
                            is_error=False,
                            effective_content_trust="external",
                            local_tainted=True,
                            taint_sources=("spawn:read_file", "spawn:web_search"),
                            result_urls=("https://docs.python.org/3.13/",),
                            rounds=2,
                            tool_calls=2,
                            tool_errors=0,
                            truncated=False,
                            partial=False,
                            timed_out=False,
                            trace=tr,
                        )

                    snap_sub = await port.launch_subagent(
                        BackgroundSubagentLaunchRequest(
                            summary="后台子代理（general）：测试任务",
                            profile="general",
                            timeout_seconds=60.0,
                            origin_run_id="run-parent-1",
                            origin_tool_call_id="tc-parent-1",
                            metadata_json='{"profile":"general"}',
                            execute=_live_exec,
                        )
                    )
                    await asyncio.sleep(0.15)
                    mid_snap = port.get_task_output(snap_sub.task_id)
                    assert mid_snap is not None
                    self.assertEqual(mid_snap.status, "running")
                    self.assertEqual(mid_snap.content_trust, "workspace")
                    self.assertTrue(mid_snap.local_tainted)
                    self.assertIn("读取文件内容完成", mid_snap.output_tail)

                    # Shared 3-task concurrency cap: 1 running subagent + 2 running bash = 3 -> 4th rejected
                    await port.launch_bash(
                        BackgroundBashLaunchRequest(
                            command=_sleep_command(20),
                            cwd=str(ws),
                            timeout_seconds=30.0,
                        )
                    )
                    await port.launch_bash(
                        BackgroundBashLaunchRequest(
                            command=_sleep_command(20),
                            cwd=str(ws),
                            timeout_seconds=30.0,
                        )
                    )
                    self.assertIsNotNone(port.check_subagent_launch_available())
                    self.assertIsNotNone(port.check_bash_launch_available())
                    with self.assertRaises(ToolError):
                        await port.launch_subagent(
                            BackgroundSubagentLaunchRequest(
                                summary="第4个超限",
                                profile="research",
                                timeout_seconds=10.0,
                                origin_run_id=None,
                                origin_tool_call_id=None,
                                metadata_json="{}",
                                execute=_live_exec,
                            )
                        )

                    gate_finish.set()
                    for _ in range(100):
                        row = TaskRegistry(conn).get(snap_sub.task_id)
                        if row is not None and row.status == "succeeded":
                            break
                        await asyncio.sleep(0.05)

                    done_row = TaskRegistry(conn).get(snap_sub.task_id)
                    assert done_row is not None
                    self.assertEqual(done_row.status, "succeeded")
                    self.assertNotIn("sk-bg-secret-123456", done_row.output_tail)
                    self.assertIn("<REDACTED>", done_row.output_tail)
                    done_snap = port.get_task_output(snap_sub.task_id)
                    assert done_snap is not None
                    self.assertEqual(done_snap.content_trust, "external")
                    self.assertTrue(done_snap.local_tainted)

                    pending = EventInbox(conn).list_pending(role.id)
                    self.assertEqual(len(pending), 1)
                    self.assertEqual(pending[0].source, "subagent")
                    self.assertEqual(pending[0].kind, "task_terminal")
                    self.assertEqual(pending[0].trust, "external")
                    self.assertFalse(pending[0].deliver_on_restart)
                    self.assertEqual(wakeups, [role.id])

                    self.assertEqual(len(traces), 1)
                    self.assertEqual(traces[0].trigger, "subagent")
                    self.assertFalse(traces[0].content_captured)
                    self.assertEqual(
                        traces[0].attributes.get("task_id"), snap_sub.task_id
                    )

                    # 4) Active subagent running in-flight sync bash gets killed cleanly on stop_task (no wakeup)
                    from virtualmate.adapters._provider_events import (
                        ProviderEvent,
                        ProviderResponseEndEvent,
                        ProviderResponseStartEvent,
                        ProviderToolCallEvent,
                    )
                    from virtualmate.agent import RunPermissionPolicy, bash_tool
                    from virtualmate.agent.provider_events import AssistantSnapshot

                    class _BashSpawnModel(StreamingProvider):
                        def __init__(self) -> None:
                            self.round = 0

                        async def _stream_provider_events(
                            self, request: ModelInput
                        ) -> AsyncGenerator[ProviderEvent]:
                            del request
                            idx = self.round
                            self.round += 1
                            yield ProviderResponseStartEvent(model="m")
                            if idx == 0:
                                yield ProviderToolCallEvent(
                                    tool_call=ToolCallContent(
                                        tool_call_id="bg-bash-call",
                                        name="bash",
                                        arguments={
                                            "cwd": ".",
                                            "command": _sleep_command(30),
                                            "timeout": 30,
                                        },
                                    )
                                )
                                yield ProviderResponseEndEvent(
                                    finish_reason="tool_calls",
                                    message=AssistantSnapshot(),
                                )
                            else:
                                yield ProviderResponseEndEvent(
                                    finish_reason="stop",
                                    message=AssistantSnapshot(),
                                )

                    # Stop the 2 bash tasks first to free capacity
                    for t in TaskRegistry(conn).list_for_role(
                        role.id, active_only=True
                    ):
                        await port.stop_task(t.id)
                    EventInbox(conn).claim_pending_in_tx(
                        role.id, consumed_run_id="drain", consumed_entry_id="drain"
                    )

                    sub_policy = RunPermissionPolicy(
                        enabled_domains=frozenset(
                            {
                                "core",
                                "workspace_read",
                                "workspace_write",
                                "host_command",
                            }
                        ),
                        workspace_root=ws,
                    )
                    sub_bash_tool = (bash_tool(ws),)

                    async def _exec_with_bash(
                        stop_ev: asyncio.Event,
                        report: object,
                    ) -> BackgroundSubagentOutcome:
                        return await run_background_subagent(
                            task="运行长命令",
                            profile="scripting",
                            model=_BashSpawnModel(),
                            parent_tools=sub_bash_tool,
                            parent_policy=sub_policy,
                            stop=stop_ev,
                            on_live_progress=report,  # type: ignore[arg-type]
                            role_id=role.id,
                        )

                    snap_kill = await port.launch_subagent(
                        BackgroundSubagentLaunchRequest(
                            summary="含阻塞 bash 的子代理",
                            profile="scripting",
                            timeout_seconds=60.0,
                            origin_run_id=None,
                            origin_tool_call_id=None,
                            metadata_json='{"profile":"scripting"}',
                            execute=_exec_with_bash,
                        )
                    )
                    await asyncio.sleep(0.3)
                    stop_res = await port.stop_task(snap_kill.task_id)
                    self.assertTrue(stop_res.stopped)
                    self.assertEqual(stop_res.status, "cancelled")
                    self.assertFalse(EventInbox(conn).has_pending(role.id))

                    # 4b) Background subagent timeout preserves inner timeout wording, progress, and error trace
                    from collections.abc import AsyncGenerator

                    from virtualmate.agent import (
                        BackgroundSubagentOutcome,
                        run_background_subagent,
                    )
                    from virtualmate.agent.provider_events import (
                        AssistantDoneEvent,
                        AssistantMessageEvent,
                    )
                    from virtualmate.messages import TextContent, Usage

                    class _TimeoutSubagentModel:
                        def __init__(self) -> None:
                            self._round = 0

                        async def stream_response(
                            self, request: object, stop: asyncio.Event
                        ) -> AsyncGenerator[AssistantMessageEvent]:
                            """先返回一轮工具调用并在第二轮挂起等待超时，验证超时文案、进度与错误轨迹。"""
                            del request
                            idx = self._round
                            self._round += 1
                            if idx == 0:
                                tc = ToolCallContent(
                                    tool_call_id="tc-sub-to-1",
                                    name="get_local_time",
                                    arguments={},
                                )
                                yield AssistantDoneEvent(
                                    reason="toolUse",
                                    message=AssistantSnapshot(
                                        content=(
                                            TextContent(text="正在核对文件进度"),
                                            tc,
                                        ),
                                        usage=Usage(input_tokens=10, output_tokens=5),
                                        finish_reason="tool_calls",
                                    ),
                                )
                                return
                            while not stop.is_set():
                                await asyncio.sleep(0.01)
                            yield AssistantDoneEvent(
                                reason="interrupted",
                                message=AssistantSnapshot(
                                    content=(),
                                    usage=Usage(input_tokens=5, output_tokens=0),
                                    finish_reason="interrupted",
                                ),
                            )

                    async def _exec_timeout(
                        stop_ev: asyncio.Event,
                        report: object,
                    ) -> BackgroundSubagentOutcome:
                        """启动带短暂超时参数的真实 run_background_subagent 验证看门狗协作。"""
                        assert callable(report)
                        return await run_background_subagent(
                            task="超时的后台任务",
                            profile="research",
                            model=_TimeoutSubagentModel(),
                            parent_tools=(local_time_tool(),),
                            parent_policy=RunPermissionPolicy(
                                enabled_domains=frozenset({"core", "workspace_read"}),
                                workspace_root=ws,
                            ),
                            timeout_seconds=0.25,
                            stop=stop_ev,
                            on_live_progress=report,
                            role_id=role.id,
                        )

                    snap_to = await port.launch_subagent(
                        BackgroundSubagentLaunchRequest(
                            summary="超时后台子代理",
                            profile="research",
                            timeout_seconds=0.25,
                            origin_run_id="run-to-parent",
                            origin_tool_call_id="tc-to-parent",
                            metadata_json='{"profile":"research"}',
                            execute=_exec_timeout,
                        )
                    )
                    for _ in range(100):
                        row = TaskRegistry(conn).get(snap_to.task_id)
                        if row is not None and row.status == "timed_out":
                            break
                        await asyncio.sleep(0.05)
                    timed_out_row = TaskRegistry(conn).get(snap_to.task_id)
                    assert timed_out_row is not None
                    self.assertEqual(timed_out_row.status, "timed_out")
                    self.assertIn("超时", timed_out_row.error_message or "")
                    self.assertIn("正在核对文件进度", timed_out_row.output_tail)
                    self.assertNotIn("子代理执行已停止", timed_out_row.output_tail)
                    to_traces = [
                        tr
                        for tr in traces
                        if tr.attributes.get("task_id") == snap_to.task_id
                    ]
                    self.assertEqual(len(to_traces), 1)
                    self.assertEqual(to_traces[0].status, "error")
                    self.assertEqual(to_traces[0].spans[0].error_type, "tool_error")

                    # 5) Startup reconciliation marks leftover running subagent as interrupted
                    TaskRegistry(conn).create(
                        role.id,
                        "subagent",
                        "崩溃遗留后台子代理",
                        task_id="sub-crash-1",
                        recovery_policy="ephemeral",
                        status="running",
                    )
                    rec, _ = coord.reconcile_startup()
                    self.assertIn("sub-crash-1", rec.interrupted_task_ids)
                    crashed = TaskRegistry(conn).get("sub-crash-1")
                    assert crashed is not None
                    self.assertEqual(crashed.status, "interrupted")
                finally:
                    await coord.close()
