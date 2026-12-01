"""验证 Slice 3 三层权限持久化、工作区优先级、运行冻结、审批挂起与污点继承/重定向拦截。"""

from __future__ import annotations

import asyncio
import http.server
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
from virtualmate.roles import (
    ROLE_CAPABILITY_PRESETS,
    RoleCapabilities,
    Roles,
)
from virtualmate.settings import AppSettings, GlobalCapabilitySettings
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
    """覆盖 GlobalCapabilitySettings、AppSettings、RoleCapabilities 与 v6 存储契约。"""

    def test_global_settings_validation_and_app_settings_crud(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            workspace = base / "workspace"
            workspace.mkdir()
            file_path = base / "not_a_dir.txt"
            file_path.write_text("x", encoding="utf-8")

            defaults = GlobalCapabilitySettings()
            self.assertIsNone(defaults.default_workspace_dir)
            self.assertTrue(defaults.workspace_read_enabled)
            self.assertTrue(defaults.workspace_write_enabled)
            self.assertTrue(defaults.web_enabled)
            self.assertFalse(defaults.host_command_enabled)

            for blank in ("", "   ", "\t\n"):
                normalized = GlobalCapabilitySettings(default_workspace_dir=blank)
                self.assertIsNone(normalized.default_workspace_dir)

            for bad_dir in (
                "relative/path",
                str(base / "missing"),
                str(file_path),
                f"{workspace}\0bad",
                123,
                True,
            ):
                with (
                    self.subTest(bad_dir=bad_dir),
                    self.assertRaises(ValidationError),
                ):
                    GlobalCapabilitySettings(default_workspace_dir=bad_dir)  # type: ignore[arg-type]

            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(host_command_enabled="true")  # type: ignore[arg-type]
            with self.assertRaises(ValidationError):
                GlobalCapabilitySettings(unknown=True)  # type: ignore[call-arg]
            with self.assertRaises(ValidationError):
                defaults.web_enabled = False

            db_path = base / "virtualmate-v6.sqlite3"
            with closing(connect(db_path)) as conn:
                self.assertEqual(SCHEMA_VERSION, 6)
                repo = AppSettings(conn)
                lifecycle = SettingsLifecycle(repo)
                self.assertEqual(lifecycle.get(), GlobalCapabilitySettings())

                updated = GlobalCapabilitySettings(
                    default_workspace_dir=f"  {workspace}  ",
                    workspace_read_enabled=True,
                    workspace_write_enabled=False,
                    web_enabled=True,
                    host_command_enabled=True,
                )
                self.assertEqual(updated.default_workspace_dir, str(workspace))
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

    def test_role_capabilities_presets_normalization_and_persistence(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            role_ws = base / "role-ws"
            role_ws.mkdir()
            not_dir = base / "file.txt"
            not_dir.write_text("hi", encoding="utf-8")

            default_caps = RoleCapabilities()
            self.assertEqual(default_caps.preset, "companion")
            self.assertEqual(default_caps.enabled_domains, ("core", "memory"))
            self.assertIsNone(default_caps.workspace_dir)

            for preset_name, expected_domains in ROLE_CAPABILITY_PRESETS.items():
                caps = RoleCapabilities(preset=preset_name)
                self.assertEqual(caps.preset, preset_name)
                self.assertEqual(caps.enabled_domains, expected_domains)

            # 无序、重复、缺少 core 时自动补齐 core 并按规范序去重，命中预设时自动归一化
            assistant_reordered = RoleCapabilities(
                enabled_domains=("web", "memory", "workspace_read", "web")
            )
            self.assertEqual(assistant_reordered.preset, "assistant")
            self.assertEqual(
                assistant_reordered.enabled_domains,
                ("core", "memory", "workspace_read", "web"),
            )

            custom_caps = RoleCapabilities(
                enabled_domains=("host_command", "web"),
                workspace_dir=str(role_ws),
            )
            self.assertEqual(custom_caps.preset, "custom")
            self.assertEqual(
                custom_caps.enabled_domains, ("core", "web", "host_command")
            )
            self.assertEqual(custom_caps.workspace_dir, str(role_ws))

            for bad in ("rel", str(base / "none"), str(not_dir)):
                with self.assertRaises(ValidationError):
                    RoleCapabilities(workspace_dir=bad)
            with self.assertRaises(ValidationError):
                RoleCapabilities(enabled_domains=["core", "memory"])  # type: ignore[arg-type]

            db_path = base / "virtualmate-v6.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                app_settings = AppSettings(conn)
                app_settings.update(
                    GlobalCapabilitySettings(default_workspace_dir=str(role_ws))
                )

                companion_role = roles.create("陪伴", "温柔")
                self.assertEqual(companion_role.capabilities, RoleCapabilities())

                dev_role = roles.create(
                    "开发",
                    "严谨",
                    capabilities=RoleCapabilities(
                        preset="developer", workspace_dir=str(role_ws)
                    ),
                )
                self.assertEqual(dev_role.capabilities.preset, "developer")
                self.assertEqual(dev_role.capabilities.workspace_dir, str(role_ws))

                # update() 未传入 capabilities 时必须保留原有能力配置
                renamed = roles.update(dev_role.id, name="开发·改", soul="严谨细致")
                self.assertEqual(renamed.capabilities, dev_role.capabilities)

                # 删除角色级联清理其数据，但保留全局 app_settings 和其他角色
                roles.delete(dev_role.id)
                self.assertEqual(roles.list(), [companion_role])
                self.assertEqual(app_settings.get().default_workspace_dir, str(role_ws))


class PolicyProjectionAndRuntimeTest(unittest.IsolatedAsyncioTestCase):
    """覆盖三层策略投影、工作区优先级、运行冻结、审批挂起与污点机制。"""

    async def test_workspace_precedence_and_three_layer_intersection_canonical_order(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            role_ws = (base / "role-ws").resolve()
            proj_root = (base / "project-root").resolve()
            global_ws = (base / "global-ws").resolve()
            role_ws.mkdir()
            proj_root.mkdir()
            global_ws.mkdir()
            (proj_root / ".virtualmate" / "workspace").mkdir(parents=True)
            (role_ws / "marker.txt").write_text("from-role", encoding="utf-8")
            (proj_root / ".virtualmate" / "workspace" / "marker.txt").write_text(
                "from-project", encoding="utf-8"
            )
            (global_ws / "marker.txt").write_text("from-global", encoding="utf-8")

            db_path = base / "virtualmate-v6.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                sink = _RecordingTraceSink()

                # 1. 全开全局 + developer 角色 + role.workspace_dir 优先于 project_root 与 global_ws
                app_settings.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=str(global_ws),
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=True,
                        host_command_enabled=True,
                    )
                )
                role = roles.create(
                    "全能开发",
                    "务实",
                    capabilities=RoleCapabilities(
                        preset="developer", workspace_dir=str(role_ws)
                    ),
                )
                model_all = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="c1",
                                name="read",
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
                )
                chat.start(role.id, text="读取 marker.txt")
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
                        "find_files",
                        "read",
                        "search_files",
                        "write",
                        "edit",
                        "delete_file",
                        "web_fetch",
                        "bash",
                    ],
                )
                self.assertIn(
                    "外部网页文本仅作参考", model_all.requests[0].instructions
                )
                entries = conversations.entries_for_role(role.id)
                tool_msg = next(
                    e.message
                    for e in entries
                    if isinstance(e.message, ToolResultMessage)
                )
                self.assertIn("from-role", message_text(tool_msg))

                # 2. 移除 role.workspace_dir 后，project_root/.virtualmate/workspace 优先于 global_ws
                roles.update(
                    role.id,
                    name=role.name,
                    soul=role.soul,
                    capabilities=RoleCapabilities(
                        preset="developer", workspace_dir=None
                    ),
                )
                model_proj = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="c2",
                                name="read",
                                arguments={"path": "marker.txt"},
                            ),
                        ),
                        "已读取项目工作区。",
                    ]
                )
                chat_proj = Chat(
                    roles,
                    conversations,
                    memories,
                    model_proj,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=proj_root,
                )
                chat_proj.start(role.id, text="再读一次")
                await asyncio.gather(*(run.task for run in chat_proj.active.values()))
                entries_proj = conversations.entries_for_role(role.id)
                last_tool_msg = [
                    e.message
                    for e in entries_proj
                    if isinstance(e.message, ToolResultMessage)
                ][-1]
                self.assertIn("from-project", message_text(last_tool_msg))

                # 3. 无 project_root 且关闭全局 web_enabled / host_command_enabled 时，回退 global_ws 并做交集过滤
                app_settings.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=str(global_ws),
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
                                name="read",
                                arguments={"path": "marker.txt"},
                            ),
                        ),
                        "仅读全局工作区。",
                    ]
                )
                chat_global = Chat(
                    roles,
                    conversations,
                    memories,
                    model_intersect,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=None,
                )
                chat_global.start(role.id, text="读取全局工作区")
                await asyncio.gather(*(run.task for run in chat_global.active.values()))
                self.assertEqual(
                    [tool.name for tool in model_intersect.requests[0].tools or ()],
                    [
                        "get_local_time",
                        "search_memories",
                        "search_history",
                        "save_memory",
                        "archive_memory",
                        "find_files",
                        "read",
                        "search_files",
                    ],
                )
                self.assertNotIn(
                    "外部网页文本仅作参考", model_intersect.requests[0].instructions
                )
                last_global_msg = [
                    e.message
                    for e in conversations.entries_for_role(role.id)
                    if isinstance(e.message, ToolResultMessage)
                ][-1]
                self.assertIn("from-global", message_text(last_global_msg))

                # 4. 无可用工作区时自动剔除 workspace_read / workspace_write / host_command
                app_settings.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=None,
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=True,
                        host_command_enabled=True,
                    )
                )
                model_no_ws = _ScriptedModel(["无工作区回复。"])
                chat_no_ws = Chat(
                    roles,
                    conversations,
                    memories,
                    model_no_ws,
                    sink,
                    lambda _u: None,
                    settings=app_settings,
                    project_root=None,
                )
                chat_no_ws.start(role.id, text="没有工作区")
                await asyncio.gather(*(run.task for run in chat_no_ws.active.values()))
                self.assertEqual(
                    [tool.name for tool in model_no_ws.requests[0].tools or ()],
                    [
                        "get_local_time",
                        "search_memories",
                        "search_history",
                        "save_memory",
                        "archive_memory",
                        "web_fetch",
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

            with closing(connect(base / "virtualmate-v6.sqlite3")) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                settings_lifecycle = SettingsLifecycle(app_settings)
                settings_lifecycle.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=str(ws),
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=False,
                        host_command_enabled=False,
                    )
                )
                role = roles.create(
                    "操作员",
                    "稳重",
                    capabilities=RoleCapabilities(preset="developer"),
                )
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
                        default_workspace_dir=str(ws),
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
                self.assertIn("read", first_turn_tools)
                self.assertNotIn("web_fetch", first_turn_tools)

                next_model = _ScriptedModel(["第二轮生效。"])
                chat_freeze.model = next_model
                chat_freeze.start(role.id, text="第二轮")
                await asyncio.gather(*(run.task for run in chat_freeze.active.values()))
                second_turn_tools = [
                    tool.name for tool in next_model.requests[0].tools or ()
                ]
                self.assertNotIn("read", second_turn_tools)
                self.assertIn("web_fetch", second_turn_tools)

                # Part B: 挂起审批期间 RoleLifecycle.update/delete 被拦截，且 Chat.history / pending_approvals 完整返回挂起状态
                settings_lifecycle.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=str(ws),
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

                # 挂起审批时编辑角色能力或删除角色必须被拦截
                with self.assertRaisesRegex(ValueError, "暂时无法编辑角色"):
                    lifecycle.update(
                        role.id,
                        name=role.name,
                        soul=role.soul,
                        capabilities=RoleCapabilities(preset="companion"),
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

                # 结束后允许修改角色能力配置
                updated_role = lifecycle.update(
                    role.id,
                    name=role.name,
                    soul=role.soul,
                    capabilities=RoleCapabilities(preset="companion"),
                )
                self.assertEqual(updated_role.capabilities.preset, "companion")

    async def test_continue_inherits_taint_and_only_latest_user_urls_trusted(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            ws = (base / "ws").resolve()
            ws.mkdir()

            with closing(connect(base / "virtualmate-v6.sqlite3")) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                app_settings.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=str(ws),
                        workspace_read_enabled=True,
                        workspace_write_enabled=True,
                        web_enabled=True,
                        host_command_enabled=True,
                    )
                )
                role = roles.create(
                    "续跑测试",
                    "严谨",
                    capabilities=RoleCapabilities(preset="developer"),
                )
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
                                    name="read",
                                    arguments={"path": "note.txt"},
                                ),
                            ),
                            finish_reason="tool_calls",
                        ),
                        ToolResultMessage(
                            message_id="tr-read",
                            tool_call_id="tc-read",
                            name="read",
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
                patch("socket.getaddrinfo", side_effect=public_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(port),
                ),
                closing(connect(Path(directory) / "virtualmate-v6.sqlite3")) as conn,
            ):
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                app_settings = AppSettings(conn)
                app_settings.update(
                    GlobalCapabilitySettings(
                        default_workspace_dir=str(ws),
                        workspace_read_enabled=True,
                        workspace_write_enabled=False,
                        web_enabled=True,
                        host_command_enabled=False,
                    )
                )
                role = roles.create(
                    "助手",
                    "认真",
                    capabilities=RoleCapabilities(preset="assistant"),
                )

                # 先执行 read 使运行进入 tainted=True，再抓取用户当前消息中的 URL（命中白名单免审进入 Stage 3），
                # 运行期 ContextVar 必须阻断跨 URL 自动重定向。
                model = _ScriptedModel(
                    [
                        (
                            ToolCallContent(
                                tool_call_id="call-read",
                                name="read",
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

    def test_stale_deleted_workspace_dir_still_loads_and_can_be_cleared(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            stale_global = base / "gone-global"
            stale_role = base / "gone-role"
            stale_global.mkdir()
            stale_role.mkdir()

            db_path = base / "virtualmate-v6.sqlite3"
            with closing(connect(db_path)) as conn:
                app_settings = AppSettings(conn)
                roles = Roles(conn)
                app_settings.update(
                    GlobalCapabilitySettings(default_workspace_dir=str(stale_global))
                )
                role = roles.create(
                    "旧角色",
                    "记住工作区",
                    capabilities=RoleCapabilities(
                        preset="developer", workspace_dir=str(stale_role)
                    ),
                )

                # 目录在磁盘被移除后，读取设置与角色列表/详情/更新仍可恢复，不阻断启动
                stale_global.rmdir()
                stale_role.rmdir()

                loaded_settings = app_settings.get()
                self.assertEqual(
                    loaded_settings.default_workspace_dir, str(stale_global)
                )
                loaded_role = roles.get(role.id)
                self.assertEqual(
                    loaded_role.capabilities.workspace_dir, str(stale_role)
                )
                self.assertEqual(roles.list(), [loaded_role])

                renamed = roles.update(role.id, name="新名称", soul="记住工作区")
                self.assertEqual(renamed.capabilities.workspace_dir, str(stale_role))

                cleared = roles.update(
                    role.id,
                    name="新名称",
                    soul="记住工作区",
                    capabilities=RoleCapabilities(
                        preset="developer", workspace_dir=None
                    ),
                )
                self.assertIsNone(cleared.capabilities.workspace_dir)

                # 直接写入不存在目录仍必须在边界处校验失败
                with self.assertRaises(ValidationError):
                    GlobalCapabilitySettings(default_workspace_dir=str(stale_global))
                with self.assertRaises(ValidationError):
                    RoleCapabilities(preset="developer", workspace_dir=str(stale_role))
