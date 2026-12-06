"""验证全局权限持久化、工作区优先级、运行冻结、审批挂起与污点继承/重定向拦截。"""

from __future__ import annotations

import asyncio
import http.server
import os
import socket
import sqlite3
import threading
import unittest
from collections.abc import AsyncGenerator, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from pydantic import ValidationError

from virtualmate.adapters._provider_events import (
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    RunTrace,
    ToolApprovalRequestedEvent,
    local_time_tool,
    web_fetch_tool,
)
from virtualmate.agent.provider_events import AssistantSnapshot, CompletionReason
from virtualmate.agent.tool import is_run_tainted
from virtualmate.agent.tool_execution import ToolCallOutcome, execute_tool
from virtualmate.agent.tools._ssrf import SafeFetchResponse
from virtualmate.agent.tools._web_search_providers import (
    SearchProviderResponse,
    SearchResultItem,
)
from virtualmate.application import (
    Chat,
    ChatUpdate,
    RoleLifecycle,
    SettingsLifecycle,
)
from virtualmate.conversations import Conversations
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles, WorkspaceStore
from virtualmate.settings import (
    MAX_ALLOWED_DIRECTORIES,
    AppSettings,
    GlobalCapabilitySettings,
)
from virtualmate.storage import SCHEMA_VERSION, connect


class _RecordingTraceSink:
    """在内存中收集已提交的 RunTrace 以便断言。"""

    def __init__(self) -> None:
        self.traces: list[RunTrace] = []

    def record(self, trace: RunTrace) -> None:
        self.traces.append(trace)


class _ScriptedModel(StreamingProvider):
    """按预设轮次响应文本或工具调用，并记录每次请求完整的 ModelInput。"""

    def __init__(
        self,
        rounds: list[tuple[ToolCallContent, ...] | str],
        *,
        tool_finish_reason: CompletionReason = "tool_calls",
    ) -> None:
        self.rounds = rounds
        self.tool_finish_reason = tool_finish_reason
        self.requests: list[ModelInput] = []

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        reply = self.rounds[len(self.requests)]
        self.requests.append(request)
        yield ProviderResponseStartEvent(model="fixture")
        if isinstance(reply, str):
            yield ProviderTextDeltaEvent(delta=reply)
            yield ProviderResponseEndEvent(
                finish_reason="stop", message=AssistantSnapshot()
            )
        else:
            for item in reply:
                yield ProviderToolCallEvent(tool_call=item)
            yield ProviderResponseEndEvent(
                finish_reason=self.tool_finish_reason, message=AssistantSnapshot()
            )


class _BlockingModel(StreamingProvider):
    """阻塞首轮模型流直至外部释放事件，用于测试运行中冻结与编辑拦截。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.requests: list[ModelInput] = []

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        self.requests.append(request)
        self.entered.set()
        await self.release.wait()
        yield ProviderResponseStartEvent(model="fixture")
        yield ProviderTextDeltaEvent(delta="已完成。")
        yield ProviderResponseEndEvent(
            finish_reason="stop", message=AssistantSnapshot()
        )


@contextmanager
def _local_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> Iterator[int]:
    """在后台线程启动本地临时 HTTP 服务器并在退出时关闭。"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _PinnedLoopbackSocket(socket.socket):
    """测试专用套接字，将经公网 IP 校验的连接重定向到本地监听端口。"""

    def __init__(self, target_port: int) -> None:
        super().__init__(socket.AF_INET, socket.SOCK_STREAM, 0)
        self._target_port = target_port

    def connect(self, _address: object) -> None:
        super().connect(("127.0.0.1", self._target_port))


class SettingsAndCapabilitiesStorageTest(unittest.TestCase):
    """覆盖 GlobalCapabilitySettings、AppSettings 与 v8 存储契约。"""

    def test_global_settings_validation_and_app_settings_crud(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            dir_a = (base / "dir-a").resolve()
            dir_b = (base / "dir-b").resolve()
            dir_a.mkdir()
            dir_b.mkdir()
            file_path = base / "not_a_dir.txt"
            file_path.write_text("x", encoding="utf-8")

            defaults = GlobalCapabilitySettings()
            self.assertEqual(defaults.allowed_directories, ())
            self.assertTrue(defaults.workspace_read_enabled)
            self.assertTrue(defaults.workspace_write_enabled)
            self.assertTrue(defaults.web_enabled)
            self.assertFalse(defaults.host_command_enabled)

            deduped = GlobalCapabilitySettings(
                allowed_directories=(f"  {dir_a}  ", str(dir_b), str(dir_a))
            )
            self.assertEqual(deduped.allowed_directories, (str(dir_a), str(dir_b)))

            for bad_entry in (
                "",
                "   ",
                "relative/path",
                str(base / "missing"),
                str(file_path),
                f"{dir_a}\0bad",
                123,
                True,
            ):
                with (
                    self.subTest(bad_entry=bad_entry),
                    self.assertRaises(ValidationError),
                ):
                    GlobalCapabilitySettings(allowed_directories=(bad_entry,))  # type: ignore[arg-type]

            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(allowed_directories=[str(dir_a)])  # type: ignore[arg-type]

            too_many_dirs = []
            for idx in range(MAX_ALLOWED_DIRECTORIES + 1):
                candidate = base / f"many-{idx}"
                candidate.mkdir()
                too_many_dirs.append(str(candidate))
            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(allowed_directories=tuple(too_many_dirs))

            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(host_command_enabled="true")  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(unknown=True)  # type: ignore[call-arg]
            with self.assertRaises(ValidationError):
                defaults.web_enabled = False

            db_path = base / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                self.assertEqual(SCHEMA_VERSION, 9)
                repo = AppSettings(conn)
                lifecycle = SettingsLifecycle(repo)
                self.assertEqual(lifecycle.get(), GlobalCapabilitySettings())

                updated = GlobalCapabilitySettings(
                    allowed_directories=(f"  {dir_a}  ", str(dir_b), str(dir_a)),
                    workspace_read_enabled=True,
                    workspace_write_enabled=False,
                    web_enabled=True,
                    host_command_enabled=True,
                )
                self.assertEqual(updated.allowed_directories, (str(dir_a), str(dir_b)))
                saved = lifecycle.update(updated)
                self.assertEqual(saved, updated)
                self.assertEqual(lifecycle.get(), updated)

                # 单行约束拒绝 id != 1
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO app_settings (id, payload, updated_at) VALUES (2, '{}', '2026-12-01T00:00:00Z')"
                    )

            with closing(connect(db_path)) as reopened:
                self.assertEqual(AppSettings(reopened).get(), updated)

    def test_role_workspace_and_global_settings_isolation(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            allowed_dir = (base / "allowed-dir").resolve()
            role_ws = (base / "role-ws").resolve()
            allowed_dir.mkdir()
            role_ws.mkdir()

            db_path = base / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                app_settings = AppSettings(conn)
                app_settings.update(
                    GlobalCapabilitySettings(allowed_directories=(str(allowed_dir),))
                )

                first = roles.create("陪伴", "温柔")
                second = roles.create("搭档", "严谨", workspace_dir=str(role_ws))
                self.assertNotIn("capabilities", type(first).model_fields)
                self.assertIsNone(first.workspace_dir)
                self.assertEqual(second.workspace_dir, str(role_ws))

                renamed = roles.update(second.id, name="搭档·改", soul="严谨细致")
                self.assertEqual(renamed.name, "搭档·改")
                self.assertEqual(renamed.workspace_dir, str(role_ws))

                # 删除角色级联清理其数据，但保留全局 app_settings、其他角色和外部自定义目录
                roles.delete(second.id)
                self.assertEqual(roles.list(), [first])
                self.assertEqual(
                    app_settings.get().allowed_directories, (str(allowed_dir),)
                )
                self.assertTrue(role_ws.exists())


class PolicyProjectionAndRuntimeTest(unittest.IsolatedAsyncioTestCase):
    """覆盖全局策略投影、工作区优先级、运行冻结、审批挂起与污点机制。"""

    async def test_workspace_precedence_and_global_domain_projection_canonical_order(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            proj_root = (base / "project-root").resolve()
            role_custom_ws = (base / "role-custom-ws").resolve()
            allowed_dir = (base / "allowed-dir").resolve()
            workspaces_root = (base / "workspaces").resolve()
            proj_root.mkdir()
            role_custom_ws.mkdir()
            allowed_dir.mkdir()
            (proj_root / ".virtualmate" / "workspace").mkdir(parents=True)
            (proj_root / ".virtualmate" / "workspace" / "marker.txt").write_text(
                "from-project", encoding="utf-8"
            )
            (role_custom_ws / "marker.txt").write_text(
                "from-role-custom", encoding="utf-8"
            )
            workspace_store = WorkspaceStore(workspaces_root)

            db_path = base / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                sink = _RecordingTraceSink()

                # 1. 全开全局开关 + project_root/.virtualmate/workspace 优先于 role.workspace_dir 与托管默认工作区
                app_settings.update(
                    GlobalCapabilitySettings(
                        allowed_directories=(str(allowed_dir),),
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=True,
                        host_command_enabled=True,
                    )
                )
                role_custom = roles.create(
                    "小岚", "务实", workspace_dir=str(role_custom_ws)
                )
                role_default = roles.create("阿夜", "严谨")
                default_ws_dir = workspace_store.ensure_default(role_default.id)
                (default_ws_dir / "marker.txt").write_text(
                    "from-managed-default", encoding="utf-8"
                )

                model_all = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="c1",
                                name="read_file",
                                arguments={"path": "marker.txt"},
                            ),
                        ),
                        "已读取。",
                    ]
                )
                chat = Chat(
                    roles,
                    conversations,
                    memories,
                    model_all,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=proj_root,
                    workspaces=workspace_store,
                )
                chat.start(role_custom.id, text="读取 marker.txt")
                await asyncio.gather(*(run.task for run in chat.active.values()))

                declared_names = [
                    tool.name for tool in model_all.requests[0].tools or ()
                ]
                self.assertEqual(
                    declared_names,
                    [
                        "get_local_time",
                        "search_memories",
                        "search_history",
                        "save_memory",
                        "archive_memory",
                        "list_dir",
                        "glob",
                        "read_file",
                        "grep",
                        "write_file",
                        "edit_file",
                        "delete_file",
                        "web_search",
                        "web_fetch",
                        "bash",
                        "explore",
                    ],
                )
                self.assertIn(
                    "外部网页文本仅作参考", model_all.requests[0].instructions
                )
                entries = conversations.entries_for_role(role_custom.id)
                tool_msg = next(
                    e.message
                    for e in entries
                    if isinstance(e.message, ToolResultMessage)
                )
                self.assertIn("from-project", message_text(tool_msg))

                # 2. 无 project_root 且关闭全局 web_enabled / host_command_enabled 时，回退 role.workspace_dir 并过滤域
                app_settings.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=True,
                        workspace_write_enabled=False,
                        web_enabled=False,
                        host_command_enabled=False,
                    )
                )
                model_intersect = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="c3",
                                name="read_file",
                                arguments={"path": "marker.txt"},
                            ),
                        ),
                        "仅读角色工作区。",
                    ]
                )
                chat_custom = Chat(
                    roles,
                    conversations,
                    memories,
                    model_intersect,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=None,
                    workspaces=workspace_store,
                )
                chat_custom.start(role_custom.id, text="读取角色工作区")
                await asyncio.gather(*(run.task for run in chat_custom.active.values()))
                self.assertEqual(
                    [tool.name for tool in model_intersect.requests[0].tools or ()],
                    [
                        "get_local_time",
                        "search_memories",
                        "search_history",
                        "save_memory",
                        "archive_memory",
                        "list_dir",
                        "glob",
                        "read_file",
                        "grep",
                        "explore",
                    ],
                )
                self.assertNotIn(
                    "外部网页文本仅作参考", model_intersect.requests[0].instructions
                )
                last_custom_msg = [
                    e.message
                    for e in conversations.entries_for_role(role_custom.id)
                    if isinstance(e.message, ToolResultMessage)
                ][-1]
                self.assertIn("from-role-custom", message_text(last_custom_msg))

                # 3. 无 project_root 且 role.workspace_dir=None 时，回退到角色托管默认工作区
                model_default_ws = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="c4",
                                name="read_file",
                                arguments={"path": "marker.txt"},
                            ),
                        ),
                        "已读取托管默认工作区。",
                    ]
                )
                chat_default_ws = Chat(
                    roles,
                    conversations,
                    memories,
                    model_default_ws,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=None,
                    workspaces=workspace_store,
                )
                chat_default_ws.start(role_default.id, text="读取默认工作区")
                await asyncio.gather(
                    *(run.task for run in chat_default_ws.active.values())
                )
                default_ws_msg = next(
                    e.message
                    for e in conversations.entries_for_role(role_default.id)
                    if isinstance(e.message, ToolResultMessage)
                )
                self.assertIn("from-managed-default", message_text(default_ws_msg))

                # 4. workspace_root is None 时仅剔除 delete_file 与 bash，仍保留 workspace_read / workspace_write
                app_settings.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=True,
                        host_command_enabled=True,
                    )
                )
                model_no_ws = _ScriptedModel(["无工作区仍可读写绝对路径。"])
                chat_no_ws = Chat(
                    roles,
                    conversations,
                    memories,
                    model_no_ws,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=None,
                    workspaces=None,
                )
                chat_no_ws.start(role_default.id, text="没有工作区")
                await asyncio.gather(*(run.task for run in chat_no_ws.active.values()))
                self.assertEqual(
                    [tool.name for tool in model_no_ws.requests[0].tools or ()],
                    [
                        "get_local_time",
                        "search_memories",
                        "search_history",
                        "save_memory",
                        "archive_memory",
                        "list_dir",
                        "glob",
                        "read_file",
                        "grep",
                        "write_file",
                        "edit_file",
                        "web_search",
                        "web_fetch",
                        "explore",
                    ],
                )

    async def test_active_run_freeze_pending_approval_history_and_edit_guard(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            ws = (base / "ws").resolve()
            ws.mkdir()
            (ws / "a.txt").write_text("temp", encoding="utf-8")

            with closing(connect(base / "virtualmate-v8.sqlite3")) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                settings_lifecycle = SettingsLifecycle(app_settings)
                settings_lifecycle.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=False,
                        host_command_enabled=False,
                    )
                )
                role = roles.create("操作员", "稳重", workspace_dir=str(ws))
                other_role = roles.create("旁观者", "安静")
                sink = _RecordingTraceSink()

                # Part A: 运行中更新全局设置不会影响当前运行，从下一轮生效
                blocking_model = _BlockingModel()
                chat_freeze = Chat(
                    roles,
                    conversations,
                    memories,
                    blocking_model,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                )
                chat_freeze.start(role.id, text="第一轮")
                await blocking_model.entered.wait()
                settings_lifecycle.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=False,
                        workspace_write_enabled=False,
                        web_enabled=True,
                        host_command_enabled=False,
                    )
                )
                blocking_model.release.set()
                await asyncio.gather(*(run.task for run in chat_freeze.active.values()))
                first_turn_tools = [
                    tool.name for tool in blocking_model.requests[0].tools or ()
                ]
                self.assertIn("read_file", first_turn_tools)
                self.assertNotIn("web_fetch", first_turn_tools)

                next_model = _ScriptedModel(["第二轮生效。"])
                chat_freeze.model = next_model
                chat_freeze.start(role.id, text="第二轮")
                await asyncio.gather(*(run.task for run in chat_freeze.active.values()))
                second_turn_tools = [
                    tool.name for tool in next_model.requests[0].tools or ()
                ]
                self.assertNotIn("read_file", second_turn_tools)
                self.assertIn("web_search", second_turn_tools)
                self.assertIn("web_fetch", second_turn_tools)

                # Part B: 挂起审批期间 RoleLifecycle.update/delete 被拦截，且 Chat.history / pending_approvals 完整返回挂起状态
                settings_lifecycle.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=False,
                        host_command_enabled=False,
                    )
                )
                updates: list[ChatUpdate] = []
                approval_seen = asyncio.Event()

                def on_update(update: ChatUpdate) -> None:
                    updates.append(update)
                    if isinstance(update.event, ToolApprovalRequestedEvent):
                        approval_seen.set()

                approval_model = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="del-1",
                                name="delete_file",
                                arguments={"path": "a.txt", "intent": "清理临时文件"},
                            ),
                        ),
                        "已删除。",
                    ]
                )
                chat_approval = Chat(
                    roles,
                    conversations,
                    memories,
                    approval_model,
                    sink,
                    on_update,
                    settings=app_settings,
                )
                lifecycle = RoleLifecycle(roles, chat_approval)
                run_id = chat_approval.start(role.id, text="删除 a.txt")
                await approval_seen.wait()

                hist_pending = chat_approval.history(role.id)
                self.assertEqual(hist_pending.active_run_id, run_id)
                self.assertIsNotNone(hist_pending.pending_approval)
                assert hist_pending.pending_approval is not None
                self.assertEqual(hist_pending.pending_approval.tool_name, "delete_file")
                self.assertEqual(
                    hist_pending.pending_approval.display, {"path": "a.txt"}
                )
                self.assertEqual(
                    chat_approval.pending_approvals(),
                    {role.id: hist_pending.pending_approval},
                )
                self.assertIsNone(chat_approval.history(other_role.id).pending_approval)

                # 挂起审批时编辑或删除角色必须被拦截
                with self.assertRaisesRegex(ValueError, "暂时无法编辑角色"):
                    lifecycle.update(
                        role.id,
                        name="操作员·改",
                        soul=role.soul,
                    )
                with self.assertRaisesRegex(ValueError, "暂时无法删除角色"):
                    lifecycle.delete(role.id)

                chat_approval.resolve_approval(
                    role.id,
                    run_id,
                    hist_pending.pending_approval.approval_id,
                    "approved",
                )
                await asyncio.gather(
                    *(run.task for run in chat_approval.active.values())
                )

                hist_done = chat_approval.history(role.id)
                self.assertIsNone(hist_done.active_run_id)
                self.assertIsNone(hist_done.pending_approval)
                self.assertEqual(chat_approval.pending_approvals(), {})

                # 结束后允许更新角色设定
                updated_role = lifecycle.update(
                    role.id,
                    name="操作员·改",
                    soul=role.soul,
                )
                self.assertEqual(updated_role.name, "操作员·改")

    async def test_continue_inherits_taint_and_only_latest_user_urls_trusted(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            ws = (base / "ws").resolve()
            ws.mkdir()

            with closing(connect(base / "virtualmate-v8.sqlite3")) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                app_settings.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=True,
                        host_command_enabled=True,
                    )
                )
                role = roles.create("续跑测试", "严谨", workspace_dir=str(ws))
                conv = conversations.for_role(role.id)

                # 构造历史：上一轮用户提供了 https://old.example.com/safe，本轮最新用户消息仅提供 https://latest.example.com/ok，
                # 且在最新用户消息后已有 read 产生的 untrusted=True 结果（模拟上次中途停止后准备 continue）。
                conversations.append_batch(
                    conv.id,
                    (
                        UserMessage(
                            message_id="u-old",
                            content=(
                                TextContent(
                                    text="以前链接 https://old.example.com/safe"
                                ),
                            ),
                        ),
                        AssistantMessage(
                            message_id="a-old",
                            content=(TextContent(text="收到。"),),
                            finish_reason="stop",
                        ),
                        UserMessage(
                            message_id="u-latest",
                            content=(
                                TextContent(text="查看 https://latest.example.com/ok"),
                            ),
                        ),
                        AssistantMessage(
                            message_id="a-mid",
                            content=(
                                ToolCallContent(
                                    tool_call_id="tc-read",
                                    name="read_file",
                                    arguments={"path": "note.txt"},
                                ),
                            ),
                            finish_reason="tool_calls",
                        ),
                        ToolResultMessage(
                            message_id="tr-read",
                            tool_call_id="tc-read",
                            name="read_file",
                            content=(TextContent(text="工作区内容"),),
                            is_error=False,
                            metadata={"content_trust": "workspace", "untrusted": True},
                        ),
                    ),
                )

                updates: list[ChatUpdate] = []
                approval_seen = asyncio.Event()

                def on_update(update: ChatUpdate) -> None:
                    updates.append(update)
                    if isinstance(update.event, ToolApprovalRequestedEvent):
                        approval_seen.set()

                # continue 后调用 web_fetch(https://old.example.com/safe)：
                # 1) 由于 initial_tainted=True 且 old URL 不在最新 UserMessage 中，必须升级审批且携带 taint_warning；
                # 2) 再调用 web_fetch(https://latest.example.com/ok)：命中最新 UserMessage 白名单，免审放行。
                scripted = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="tc-old-url",
                                name="web_fetch",
                                arguments={"url": "https://old.example.com/safe"},
                            ),
                        ),
                        (
                            ToolCallContent(
                                tool_call_id="tc-new-url",
                                name="web_fetch",
                                arguments={"url": "https://latest.example.com/ok"},
                            ),
                        ),
                        "续跑完成。",
                    ]
                )

                async def fake_fetch(url: str, **_kwargs: object) -> SafeFetchResponse:
                    return SafeFetchResponse(
                        url=url,
                        status_code=200,
                        content_type="text/markdown",
                        text="fetched",
                    )

                chat = Chat(
                    roles,
                    conversations,
                    memories,
                    scripted,
                    _RecordingTraceSink(),
                    on_update,
                    settings=app_settings,
                )
                with patch(
                    "virtualmate.agent.tools.web_fetch.fetch_url_safe",
                    side_effect=fake_fetch,
                ):
                    run_id = chat.start(role.id, recovery="continue")
                    await approval_seen.wait()
                    pending = chat.history(role.id).pending_approval
                    assert pending is not None
                    self.assertEqual(pending.tool_name, "web_fetch")
                    self.assertTrue(pending.tainted)
                    self.assertIsNotNone(pending.taint_warning)
                    chat.resolve_approval(
                        role.id, run_id, pending.approval_id, "approved"
                    )
                    await asyncio.gather(*(run.task for run in chat.active.values()))

                approval_events = [
                    u.event
                    for u in updates
                    if isinstance(u.event, ToolApprovalRequestedEvent)
                ]
                self.assertEqual(len(approval_events), 1)
                self.assertEqual(
                    approval_events[0].display["url"], "https://old.example.com/safe"
                )

    async def test_mid_turn_tainted_web_fetch_blocks_cross_url_redirects(self) -> None:
        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "/redirected")
                    self.end_headers()
                    return
                body = b"# Redirected\n\nok"
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        def public_dns(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
            ]

        with (
            TemporaryDirectory() as directory,
            _local_http_server(RedirectHandler) as port,
        ):
            ws = (Path(directory) / "ws").resolve()
            ws.mkdir()
            (ws / "note.txt").write_text("untrusted workspace note", encoding="utf-8")
            start_url = f"http://example.com:{port}/start"

            with (
                patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}),
                patch("socket.getaddrinfo", side_effect=public_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(port),
                ),
                closing(connect(Path(directory) / "virtualmate-v8.sqlite3")) as conn,
            ):
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                app_settings.update(
                    GlobalCapabilitySettings(
                        workspace_read_enabled=True,
                        workspace_write_enabled=False,
                        web_enabled=True,
                        host_command_enabled=False,
                    )
                )
                role = roles.create("助手", "认真", workspace_dir=str(ws))

                # 先执行 read 使运行进入 tainted=True，再抓取用户当前消息中的 URL（命中白名单免审进入 Stage 3），
                # 运行期 ContextVar 必须阻断跨 URL 自动重定向。
                model = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="call-read",
                                name="read_file",
                                arguments={"path": "note.txt"},
                            ),
                            ToolCallContent(
                                tool_call_id="call-fetch",
                                name="web_fetch",
                                arguments={"url": start_url},
                            ),
                        ),
                        "重定向已被安全阻断。",
                    ]
                )
                chat = Chat(
                    roles,
                    conversations,
                    memories,
                    model,
                    _RecordingTraceSink(),
                    lambda _u: None,
                    settings=app_settings,
                )
                chat.start(role.id, text=f"先读 note.txt 再打开 {start_url}")
                await asyncio.gather(*(run.task for run in chat.active.values()))

                entries = conversations.entries_for_role(role.id)
                tool_results = [
                    e.message
                    for e in entries
                    if isinstance(e.message, ToolResultMessage)
                ]
                self.assertEqual(len(tool_results), 2)
                self.assertFalse(tool_results[0].is_error)
                self.assertTrue(tool_results[1].is_error)
                self.assertIn("污点状态", message_text(tool_results[1]))
                # ContextVar 在退出 Stage 3 后必须恢复为 False
                self.assertFalse(is_run_tainted())

                # 确认干净轮次下同一重定向在 execute_tool 中仍可正常跟随
                clean_tool = web_fetch_tool()
                clean_tools = {
                    clean_tool.definition.name: clean_tool,
                    local_time_tool().definition.name: local_time_tool(),
                }
                from virtualmate.agent import RunPermissionPolicy

                clean_policy = RunPermissionPolicy(
                    enabled_domains=frozenset({"core", "web"}),
                    user_provided_urls=frozenset({start_url}),
                )
                clean_outcomes: list[ToolCallOutcome] = []
                async for step in execute_tool(
                    ToolCallContent(
                        tool_call_id="clean-fetch",
                        name="web_fetch",
                        arguments={"url": start_url},
                    ),
                    clean_tools,
                    asyncio.Event(),
                    policy=clean_policy,
                ):
                    if isinstance(step, ToolCallOutcome):
                        clean_outcomes.append(step)
                self.assertEqual(len(clean_outcomes), 1)
                self.assertFalse(clean_outcomes[0].message.is_error)
                self.assertIn("Redirected", message_text(clean_outcomes[0].message))
                self.assertFalse(is_run_tainted())

    async def test_stale_deleted_workspace_dir_still_loads_and_fails_closed_at_runtime(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            stale_role_ws = (base / "gone-role-ws").resolve()
            stale_allowed = (base / "gone-allowed").resolve()
            workspaces_root = (base / "workspaces").resolve()
            stale_role_ws.mkdir()
            stale_allowed.mkdir()
            workspace_store = WorkspaceStore(workspaces_root)

            db_path = base / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                app_settings = AppSettings(conn)
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings.update(
                    GlobalCapabilitySettings(
                        allowed_directories=(str(stale_allowed),),
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=False,
                        host_command_enabled=True,
                    )
                )
                role = roles.create(
                    "旧角色", "记住工作区", workspace_dir=str(stale_role_ws)
                )

                # 目录在磁盘被移除后，读取设置与角色列表仍可恢复，不阻断启动；
                # 运行时角色自定义工作区 fail-closed 为 None（不回退托管默认），禁用 delete_file 与 bash
                stale_role_ws.rmdir()
                stale_allowed.rmdir()

                loaded_settings = app_settings.get()
                self.assertEqual(
                    loaded_settings.allowed_directories, (str(stale_allowed),)
                )
                self.assertEqual(roles.list(), [roles.get(role.id)])

                model_fail_closed = _ScriptedModel(
                    ["自定义工作区已失效，已安全禁用 delete_file 与 bash。"]
                )
                chat = Chat(
                    roles,
                    conversations,
                    memories,
                    model_fail_closed,
                    _RecordingTraceSink(),
                    lambda _u: None,
                    settings=app_settings,
                    project_root=None,
                    workspaces=workspace_store,
                )
                chat.start(role.id, text="尝试读取工作区")
                await asyncio.gather(*(run.task for run in chat.active.values()))
                self.assertEqual(
                    [tool.name for tool in model_fail_closed.requests[0].tools or ()],
                    [
                        "get_local_time",
                        "search_memories",
                        "search_history",
                        "save_memory",
                        "archive_memory",
                        "list_dir",
                        "glob",
                        "read_file",
                        "grep",
                        "write_file",
                        "edit_file",
                        "explore",
                    ],
                )
                self.assertFalse(workspace_store.default_dir(role.id).exists())

                cleared = app_settings.update(
                    GlobalCapabilitySettings(allowed_directories=())
                )
                self.assertEqual(cleared.allowed_directories, ())

                # 直接写入不存在目录仍必须在边界处校验失败
                with self.assertRaises(ValidationError):
                    GlobalCapabilitySettings(allowed_directories=(str(stale_allowed),))

    async def test_role_lifecycle_managed_and_custom_workspaces(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            custom_dir = (base / "custom-external").resolve()
            custom_dir.mkdir()
            (custom_dir / "keep.txt").write_text("user-data", encoding="utf-8")
            workspace_store = WorkspaceStore(base / "workspaces")

            with closing(connect(base / "virtualmate-v8.sqlite3")) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                chat = Chat(
                    roles,
                    conversations,
                    memories,
                    _ScriptedModel(["ok"]),
                    _RecordingTraceSink(),
                    lambda _u: None,
                    workspaces=workspace_store,
                )
                lifecycle = RoleLifecycle(
                    roles,
                    chat,
                    conversations=conversations,
                    workspaces=workspace_store,
                )

                managed_role = lifecycle.create("默认角色", "温柔")
                self.assertIsNone(managed_role.workspace_dir)
                managed_path = workspace_store.default_dir(managed_role.id)
                self.assertTrue(managed_path.is_dir())

                # 为已有对话历史的角色仅修改 workspace_dir 不应触发人设变更记录
                conv = conversations.for_role(managed_role.id)
                conversations.append(
                    conv.id,
                    UserMessage(message_id="u-ws", content=(TextContent(text="hi"),)),
                )
                updated_ws = lifecycle.update(
                    managed_role.id,
                    name=managed_role.name,
                    soul=managed_role.soul,
                    workspace_dir=str(custom_dir),
                )
                self.assertEqual(updated_ws.workspace_dir, str(custom_dir))
                self.assertEqual(
                    [e.type for e in conversations.timeline_for_role(managed_role.id)],
                    ["message"],
                )

                # 删除角色时仅清理托管默认工作区，绝不触碰自定义外部目录
                lifecycle.delete(managed_role.id)
                self.assertFalse(managed_path.exists())
                self.assertTrue((custom_dir / "keep.txt").exists())

                custom_role = lifecycle.create(
                    "自定义角色", "严谨", workspace_dir=str(custom_dir)
                )
                self.assertFalse(workspace_store.default_dir(custom_role.id).exists())
                lifecycle.delete(custom_role.id)
                self.assertTrue((custom_dir / "keep.txt").exists())

    async def test_pure_web_research_chain_and_continue_taint_restoration(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "virtualmate-v8.sqlite3")) as conn,
        ):
            ws = (Path(directory) / "ws").resolve()
            ws.mkdir()
            (ws / "local.txt").write_text("SECRET_LOCAL=1", encoding="utf-8")

            roles = Roles(conn)
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            app_settings = AppSettings(conn)
            app_settings.update(
                GlobalCapabilitySettings(
                    workspace_read_enabled=True,
                    workspace_write_enabled=False,
                    web_enabled=True,
                    host_command_enabled=False,
                )
            )
            role = roles.create("联网调研员", "严谨", workspace_dir=str(ws))

            async def fake_search(
                query: str, *, max_results: int, stop: object = None
            ) -> SearchProviderResponse:
                del max_results, stop
                return SearchProviderResponse(
                    provider="exa",
                    items=(
                        SearchResultItem(
                            title="Result A",
                            url="https://result.example.com/guide",
                            snippet=f"snippet for {query}",
                        ),
                    ),
                )

            async def fake_fetch(url: str, **_kwargs: object) -> SafeFetchResponse:
                return SafeFetchResponse(
                    url=url,
                    status_code=200,
                    content_type="text/markdown",
                    text=f"Body of {url}",
                )

            updates: list[ChatUpdate] = []
            approval_seen = asyncio.Event()

            def on_update(update: ChatUpdate) -> None:
                updates.append(update)
                if isinstance(update.event, ToolApprovalRequestedEvent):
                    approval_seen.set()

            # 1) Pure web research chain in main loop:
            #    web_search -> web_fetch(result_url) -> web_search (0 approvals)
            #    then stranger URL -> requires approval (approved)
            #    then read_file -> local_tainted=True -> web_search escalates to approval!
            model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="ws-1",
                            name="web_search",
                            arguments={"query": "python 3.13"},
                        ),
                    ),
                    (
                        ToolCallContent(
                            tool_call_id="wf-res",
                            name="web_fetch",
                            arguments={"url": "https://result.example.com/guide"},
                        ),
                        ToolCallContent(
                            tool_call_id="ws-2",
                            name="web_search",
                            arguments={"query": "python 3.13 features"},
                        ),
                    ),
                    (
                        ToolCallContent(
                            tool_call_id="wf-stranger",
                            name="web_fetch",
                            arguments={"url": "https://stranger.example.com/other"},
                        ),
                    ),
                    (
                        ToolCallContent(
                            tool_call_id="rf-1",
                            name="read_file",
                            arguments={"path": "local.txt"},
                        ),
                        ToolCallContent(
                            tool_call_id="ws-after-local",
                            name="web_search",
                            arguments={"query": "after local taint"},
                        ),
                    ),
                    "调研结束。",
                ]
            )
            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                _RecordingTraceSink(),
                on_update,
                settings=app_settings,
            )

            with (
                patch(
                    "virtualmate.agent.tools.web_search.execute_web_search",
                    side_effect=fake_search,
                ),
                patch(
                    "virtualmate.agent.tools.web_fetch.fetch_url_safe",
                    side_effect=fake_fetch,
                ),
            ):
                run_id = chat.start(role.id, text="请搜索 Python 3.13 特性")
                # First approval: stranger URL
                await approval_seen.wait()
                pending_stranger = chat.history(role.id).pending_approval
                assert pending_stranger is not None
                self.assertEqual(pending_stranger.tool_name, "web_fetch")
                self.assertEqual(
                    pending_stranger.display,
                    {"url": "https://stranger.example.com/other"},
                )
                approval_seen.clear()
                chat.resolve_approval(
                    role.id, run_id, pending_stranger.approval_id, "approved"
                )

                # Second approval: web_search after read_file triggers local_tainted=True
                await approval_seen.wait()
                pending_local_ws = chat.history(role.id).pending_approval
                assert pending_local_ws is not None
                self.assertEqual(pending_local_ws.tool_name, "web_search")
                self.assertEqual(
                    pending_local_ws.display, {"query": "after local taint"}
                )
                self.assertTrue(pending_local_ws.tainted)
                assert pending_local_ws.taint_warning is not None
                self.assertIn("read_file", pending_local_ws.taint_warning)
                chat.resolve_approval(
                    role.id, run_id, pending_local_ws.approval_id, "approved"
                )

                await asyncio.gather(*(run.task for run in chat.active.values()))

            # 2) continue restoration from persisted web_search result (external only -> allow result_url & web_search)
            role_web_cont = roles.create("纯联网续跑", "严谨", workspace_dir=str(ws))
            conv_web = conversations.for_role(role_web_cont.id)
            conversations.append_batch(
                conv_web.id,
                (
                    UserMessage(
                        message_id="u-wc",
                        content=(TextContent(text="帮我查资料"),),
                    ),
                    AssistantMessage(
                        message_id="a-wc",
                        content=(
                            ToolCallContent(
                                tool_call_id="tc-ws-prev",
                                name="web_search",
                                arguments={"query": "docs"},
                            ),
                        ),
                        finish_reason="tool_calls",
                    ),
                    ToolResultMessage(
                        message_id="tr-ws-prev",
                        tool_call_id="tc-ws-prev",
                        name="web_search",
                        content=(TextContent(text="1. Result A"),),
                        is_error=False,
                        metadata={
                            "provider": "exa",
                            "result_count": 1,
                            "result_urls": [
                                "https://result.example.com/guide",
                                "http://127.0.0.1/ssrf-should-ignore",
                            ],
                            "content_trust": "external",
                            "untrusted": True,
                        },
                    ),
                ),
            )
            cont_web_updates: list[ChatUpdate] = []
            cont_web_model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="tc-wf-cont",
                            name="web_fetch",
                            arguments={"url": "https://result.example.com/guide"},
                        ),
                        ToolCallContent(
                            tool_call_id="tc-ws-cont",
                            name="web_search",
                            arguments={"query": "more docs"},
                        ),
                    ),
                    "纯联网续跑免审完成。",
                ]
            )
            chat_web_cont = Chat(
                roles,
                conversations,
                memories,
                cont_web_model,
                _RecordingTraceSink(),
                cont_web_updates.append,
                settings=app_settings,
            )
            with (
                patch(
                    "virtualmate.agent.tools.web_search.execute_web_search",
                    side_effect=fake_search,
                ),
                patch(
                    "virtualmate.agent.tools.web_fetch.fetch_url_safe",
                    side_effect=fake_fetch,
                ),
            ):
                chat_web_cont.start(role_web_cont.id, recovery="continue")
                await asyncio.gather(
                    *(run.task for run in chat_web_cont.active.values())
                )
            self.assertFalse(
                any(
                    isinstance(u.event, ToolApprovalRequestedEvent)
                    for u in cont_web_updates
                )
            )

            # 3) continue restoration when legacy untrusted message lacks content_trust -> local_tainted=True
            role_legacy = roles.create("遗留污点续跑", "严谨", workspace_dir=str(ws))
            conv_legacy = conversations.for_role(role_legacy.id)
            conversations.append_batch(
                conv_legacy.id,
                (
                    UserMessage(
                        message_id="u-leg",
                        content=(TextContent(text="继续"),),
                    ),
                    AssistantMessage(
                        message_id="a-leg",
                        content=(
                            ToolCallContent(
                                tool_call_id="tc-leg",
                                name="read_file",
                                arguments={"path": "local.txt"},
                            ),
                        ),
                        finish_reason="tool_calls",
                    ),
                    ToolResultMessage(
                        message_id="tr-leg",
                        tool_call_id="tc-leg",
                        name="read_file",
                        content=(TextContent(text="legacy output"),),
                        is_error=False,
                        metadata={"untrusted": True},
                    ),
                ),
            )
            legacy_approval = asyncio.Event()
            legacy_model = _ScriptedModel(
                [
                    (
                        ToolCallContent(
                            tool_call_id="tc-ws-leg",
                            name="web_search",
                            arguments={"query": "legacy check"},
                        ),
                    ),
                    "已授权搜索。",
                ]
            )

            def on_legacy_update(update: ChatUpdate) -> None:
                if isinstance(update.event, ToolApprovalRequestedEvent):
                    legacy_approval.set()

            chat_legacy = Chat(
                roles,
                conversations,
                memories,
                legacy_model,
                _RecordingTraceSink(),
                on_legacy_update,
                settings=app_settings,
            )
            with patch(
                "virtualmate.agent.tools.web_search.execute_web_search",
                side_effect=fake_search,
            ):
                leg_run_id = chat_legacy.start(role_legacy.id, recovery="continue")
                await legacy_approval.wait()
                pending_leg = chat_legacy.history(role_legacy.id).pending_approval
                assert pending_leg is not None
                self.assertEqual(pending_leg.tool_name, "web_search")
                self.assertTrue(pending_leg.tainted)
                chat_legacy.resolve_approval(
                    role_legacy.id, leg_run_id, pending_leg.approval_id, "approved"
                )
                await asyncio.gather(*(run.task for run in chat_legacy.active.values()))
