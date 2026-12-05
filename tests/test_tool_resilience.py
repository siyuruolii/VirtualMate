"""Slice 3 工具三态幂等门控、瞬时重试、退避中断、SSRF/文件锁/SQLite 分类与自愈错误单测。"""

from __future__ import annotations

import asyncio
import errno
import http.client
import http.server
import os
import socket
import sqlite3
import ssl
import threading
import unittest
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from pydantic import JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.agent import (
    ApprovalDetails,
    ApprovalResolution,
    HistoryReader,
    MemoryStore,
    RunPermissionPolicy,
    SideEffectState,
    StopSignal,
    Tool,
    ToolError,
    ToolIdempotency,
    ToolMetadata,
    TransientToolError,
    bash_tool,
    local_time_tool,
    memory_tools,
    web_fetch_tool,
    web_tools,
    workspace_read_tools,
    workspace_write_tools,
)
from virtualmate.agent.tool import INTERRUPTED, ToolProgress
from virtualmate.agent.tool_execution import (
    ToolCallOutcome,
    ToolProgressSnapshot,
    execute_tool,
)
from virtualmate.agent.tools._file_io import (
    delete_regular_file,
    read_text,
    replace_text,
)
from virtualmate.agent.tools._ssrf import MAX_RESPONSE_BYTES, fetch_url_safe
from virtualmate.application._memory_adapters import (
    _RoleHistoryReaderAdapter,
    _RoleMemoryStoreAdapter,
)
from virtualmate.conversations import Conversations
from virtualmate.messages import (
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect


class _DummyMemoryStore:
    """仅用于检查 13 个内置工具元数据的最小 MemoryStore 替身。"""

    def list_active(self) -> tuple[Any, ...]:
        return ()

    def active_count(self) -> int:
        return 0

    def save(self, **_kwargs: object) -> Any:
        raise NotImplementedError

    def archive(self, _memory_id: str) -> str:
        raise NotImplementedError

    def search(self, *_args: object, **_kwargs: object) -> tuple[Any, ...]:
        return ()

    def apply_consolidation(self, **_kwargs: object) -> Any:
        raise NotImplementedError


class _DummyHistoryReader:
    """仅用于检查 13 个内置工具元数据的最小 HistoryReader 替身。"""

    def search_history(self, *_args: object, **_kwargs: object) -> tuple[Any, ...]:
        return ()


class _TrackingApprovalGate:
    """记录审批打开/关闭次数并按预设决议放行的门控替身。"""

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


@contextmanager
def _local_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> Iterator[int]:
    """启动本地 HTTP 测试服务器并在退出时清理。"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _LoopbackPinnedSocket:
    """将已校验公网测试 IP 的连接重定向到本地测试服务器端口。"""

    def __init__(self, real_port: int) -> None:
        self._real_port = real_port
        self._inner = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    def settimeout(self, value: float | None) -> None:
        self._inner.settimeout(value)

    def connect(self, _address: object) -> None:
        self._inner.connect(("127.0.0.1", self._real_port))

    def sendall(self, data: bytes) -> None:
        self._inner.sendall(data)

    def makefile(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.makefile(*args, **kwargs)

    def shutdown(self, how: int) -> None:
        self._inner.shutdown(how)

    def close(self) -> None:
        self._inner.close()


class _FakeErrnoError(OSError):
    """构造带固定 errno 与 winerror 属性的跨平台测试 OSError。"""

    def __init__(
        self,
        message: str,
        *,
        err_no: int | None = None,
        win_err: int | None = None,
    ) -> None:
        super().__init__(err_no, message)
        if win_err is not None:
            self.winerror = win_err


def _make_stub_tool(
    name: str,
    idempotency: ToolIdempotency,
    execute_fn: Any,
    *,
    domain: Any = "core",
    requires_approval_always: bool = False,
) -> Tool:
    """构造供 execute_tool 单测使用的最小 Tool 实例。"""
    return Tool(
        definition=ToolDefinition(
            name=name,
            description=name,
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        ),
        execute=execute_fn,
        metadata=ToolMetadata(
            domain=domain,
            risk_level="L0",
            requires_approval_always=requires_approval_always,
            idempotency=idempotency,
        ),
    )


async def _run_execute_tool(
    call: ToolCallContent,
    tools: dict[str, Tool],
    stop: asyncio.Event,
    *,
    policy: RunPermissionPolicy,
    approval_gate: _TrackingApprovalGate | None = None,
    sleep_log: list[float] | None = None,
) -> tuple[ToolResultMessage, list[str], int]:
    """运行 execute_tool 并收集进度消息文本、审批打开次数与最终结果。"""
    progress_texts: list[str] = []
    outcome: ToolCallOutcome | None = None

    async def zero_sleep(delay: float) -> None:
        if sleep_log is not None:
            sleep_log.append(delay)
        await asyncio.sleep(0)

    async for step in execute_tool(
        call,
        tools,
        stop,
        policy=policy,
        approval_gate=approval_gate,
        retry_sleep=zero_sleep,
    ):
        if isinstance(step, ToolProgressSnapshot):
            progress_texts.append("".join(block.text for block in step.content))
        elif isinstance(step, ToolCallOutcome):
            outcome = step
    assert outcome is not None
    opened_count = len(approval_gate.opened) if approval_gate is not None else 0
    return outcome.message, progress_texts, opened_count


class ToolResilienceUnitTest(unittest.IsolatedAsyncioTestCase):
    """覆盖三态幂等矩阵、退避/中断、SSRF/文件/SQLite 瞬时分类与 bash 超时上限。"""

    def test_builtin_tool_idempotency_annotations_and_metadata_default(self) -> None:
        default_meta = ToolMetadata(domain="core", risk_level="L0")
        self.assertEqual(default_meta.idempotency, "non_idempotent")

        store: MemoryStore = _DummyMemoryStore()
        reader: HistoryReader = _DummyHistoryReader()
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            all_tools = (
                local_time_tool(),
                *workspace_read_tools(ws),
                *workspace_write_tools(ws),
                *web_tools(),
                *memory_tools(store, reader),
                bash_tool(ws),
            )

        by_name = {
            tool.definition.name: tool.metadata.idempotency for tool in all_tools
        }
        self.assertEqual(
            by_name,
            {
                "get_local_time": "read_only",
                "list_dir": "read_only",
                "glob": "read_only",
                "read_file": "read_only",
                "grep": "read_only",
                "search_memories": "read_only",
                "search_history": "read_only",
                "web_search": "read_only",
                "web_fetch": "read_only",
                "write_file": "idempotent_write",
                "edit_file": "idempotent_write",
                "delete_file": "idempotent_write",
                "save_memory": "idempotent_write",
                "archive_memory": "idempotent_write",
                "bash": "non_idempotent",
            },
        )

    async def test_idempotency_by_side_effect_state_matrix(self) -> None:
        policy = RunPermissionPolicy(enabled_domains=frozenset({"core"}))
        cases: list[
            tuple[ToolIdempotency, SideEffectState, bool, list[float], bool]
        ] = [
            ("read_only", "not_committed", True, [0.5, 1.0], False),
            ("read_only", "uncertain", True, [0.5, 1.0], False),
            ("idempotent_write", "not_committed", True, [0.15, 0.3], False),
            ("idempotent_write", "uncertain", False, [], True),
            ("non_idempotent", "not_committed", False, [], False),
            ("non_idempotent", "uncertain", False, [], True),
        ]

        for (
            idempotency,
            state,
            should_retry,
            expected_delays,
            expect_uncertain_prompt,
        ) in cases:
            with self.subTest(idempotency=idempotency, side_effect_state=state):
                # 1) Fails every attempt -> check exact call count, delays, retry_count & uncertain prompt
                attempts = 0

                async def always_transient(
                    _args: dict[str, JsonValue],
                    _report: ToolProgress,
                    _stop: StopSignal | None,
                    *,
                    _state: SideEffectState = state,
                ) -> ToolResult:
                    nonlocal attempts
                    attempts += 1
                    raise TransientToolError("上游瞬时抖动", side_effect_state=_state)

                sleep_log: list[float] = []
                tool = _make_stub_tool("probe", idempotency, always_transient)
                msg, progress, _ = await _run_execute_tool(
                    ToolCallContent(tool_call_id="c1", name="probe", arguments={}),
                    {"probe": tool},
                    asyncio.Event(),
                    policy=policy,
                    sleep_log=sleep_log,
                )
                self.assertTrue(msg.is_error)
                self.assertEqual(msg.metadata["error_type"], "tool_error")
                self.assertEqual(sleep_log, expected_delays)
                if should_retry:
                    self.assertEqual(attempts, 3)
                    self.assertEqual(msg.metadata.get("retry_count"), 2)
                    self.assertEqual(
                        progress,
                        [
                            "工具暂遇瞬时错误，正在重试（第 1/2 次）…",
                            "工具暂遇瞬时错误，正在重试（第 2/2 次）…",
                        ],
                    )
                else:
                    self.assertEqual(attempts, 1)
                    self.assertNotIn("retry_count", msg.metadata)
                    self.assertEqual(progress, [])
                if expect_uncertain_prompt:
                    text = message_text(msg)
                    self.assertIn("不确定", text)
                    self.assertIn("核实", text)

                # 2) Succeeds on 2nd attempt when retry is permitted
                if should_retry:
                    attempts_ok = 0

                    async def recover_second(
                        _args: dict[str, JsonValue],
                        _report: ToolProgress,
                        _stop: StopSignal | None,
                        *,
                        _state: SideEffectState = state,
                    ) -> ToolResult:
                        nonlocal attempts_ok
                        attempts_ok += 1
                        if attempts_ok == 1:
                            raise TransientToolError(
                                "首次短暂失败", side_effect_state=_state
                            )
                        return ToolResult.from_text("recovered")

                    sleep_ok: list[float] = []
                    tool_ok = _make_stub_tool("probe", idempotency, recover_second)
                    msg_ok, _, _ = await _run_execute_tool(
                        ToolCallContent(tool_call_id="c2", name="probe", arguments={}),
                        {"probe": tool_ok},
                        asyncio.Event(),
                        policy=policy,
                        sleep_log=sleep_ok,
                    )
                    self.assertFalse(msg_ok.is_error)
                    self.assertEqual(message_text(msg_ok), "recovered")
                    self.assertEqual(attempts_ok, 2)
                    self.assertEqual(sleep_ok, [expected_delays[0]])
                    self.assertEqual(msg_ok.metadata.get("retry_count"), 1)

    async def test_retry_after_clamping_non_transient_zero_retry_and_approval_once(
        self,
    ) -> None:
        policy = RunPermissionPolicy(enabled_domains=frozenset({"core"}))

        # 1) retry_after clamped to 10.0s, and floors at base delay
        observed_delays: list[float] = []
        attempt = 0

        async def retry_after_tool(
            _args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise TransientToolError(
                    "429", side_effect_state="not_committed", retry_after=99.0
                )
            if attempt == 2:
                raise TransientToolError(
                    "429", side_effect_state="not_committed", retry_after=0.1
                )
            return ToolResult.from_text("ok")

        msg, _, _ = await _run_execute_tool(
            ToolCallContent(tool_call_id="ra", name="probe", arguments={}),
            {"probe": _make_stub_tool("probe", "read_only", retry_after_tool)},
            asyncio.Event(),
            policy=policy,
            sleep_log=observed_delays,
        )
        self.assertFalse(msg.is_error)
        self.assertEqual(observed_delays, [10.0, 1.0])
        self.assertEqual(msg.metadata.get("retry_count"), 2)

        # 2) Non-transient ToolError on read_only never retries
        non_transient_calls = 0

        async def permanent_fail(
            _args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            nonlocal non_transient_calls
            non_transient_calls += 1
            raise ToolError("永久性错误")

        msg_perm, _, _ = await _run_execute_tool(
            ToolCallContent(tool_call_id="perm", name="probe", arguments={}),
            {"probe": _make_stub_tool("probe", "read_only", permanent_fail)},
            asyncio.Event(),
            policy=policy,
            sleep_log=[],
        )
        self.assertTrue(msg_perm.is_error)
        self.assertEqual(non_transient_calls, 1)
        self.assertNotIn("retry_count", msg_perm.metadata)

        # 3) Stage 3 retry does NOT re-open Stage 2 human approval
        approval_calls = 0

        async def approved_write(
            _args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            nonlocal approval_calls
            approval_calls += 1
            if approval_calls == 1:
                raise TransientToolError("暂时锁定", side_effect_state="not_committed")
            return ToolResult.from_text("committed")

        gate = _TrackingApprovalGate(ApprovalResolution(decision="approved"))
        msg_ap, _, opened_count = await _run_execute_tool(
            ToolCallContent(tool_call_id="ap", name="probe", arguments={}),
            {
                "probe": _make_stub_tool(
                    "probe",
                    "idempotent_write",
                    approved_write,
                    requires_approval_always=True,
                )
            },
            asyncio.Event(),
            policy=policy,
            approval_gate=gate,
            sleep_log=[],
        )
        self.assertFalse(msg_ap.is_error)
        self.assertEqual(opened_count, 1)
        self.assertEqual(approval_calls, 2)
        self.assertEqual(msg_ap.metadata.get("retry_count"), 1)

    async def test_stop_cancellation_during_tool_backoff(self) -> None:
        policy = RunPermissionPolicy(enabled_domains=frozenset({"core"}))
        stop = asyncio.Event()
        calls = 0
        backoff_started = asyncio.Event()

        async def transient_fail(
            _args: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            nonlocal calls
            calls += 1
            raise TransientToolError("慢重试", side_effect_state="not_committed")

        async def slow_sleep(_delay: float) -> None:
            backoff_started.set()
            await asyncio.sleep(30.0)

        tool = _make_stub_tool("probe", "read_only", transient_fail)
        outcome: ToolCallOutcome | None = None

        async def consume() -> None:
            nonlocal outcome
            async for step in execute_tool(
                ToolCallContent(tool_call_id="stop1", name="probe", arguments={}),
                {"probe": tool},
                stop,
                policy=policy,
                retry_sleep=slow_sleep,
            ):
                if isinstance(step, ToolCallOutcome):
                    outcome = step

        task = asyncio.create_task(consume())
        await backoff_started.wait()
        stop.set()
        await asyncio.wait_for(task, timeout=2.0)

        assert outcome is not None
        self.assertTrue(outcome.message.is_error)
        self.assertEqual(outcome.message.metadata.get("error_type"), "interrupted")
        self.assertEqual(message_text(outcome.message), INTERRUPTED)
        self.assertEqual(calls, 1)
        self.assertNotIn("retry_count", outcome.message.metadata)

    async def test_bash_timeout_gt_600_returns_invalid_args(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tool = bash_tool(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"host_command"}),
                workspace_root=ws,
            )
            gate = _TrackingApprovalGate(ApprovalResolution(decision="approved"))
            msg, _, opened_count = await _run_execute_tool(
                ToolCallContent(
                    tool_call_id="bash-too-long",
                    name="bash",
                    arguments={"cwd": ".", "command": "echo hi", "timeout": 600.1},
                ),
                {"bash": tool},
                asyncio.Event(),
                policy=policy,
                approval_gate=gate,
            )
            self.assertTrue(msg.is_error)
            self.assertEqual(msg.metadata.get("error_type"), "invalid_args")
            self.assertIn("timeout", message_text(msg))
            self.assertEqual(opened_count, 0)

            assert tool.input_model is not None
            valid = tool.input_model.model_validate(
                {"cwd": ".", "command": "echo hi", "timeout": 600.0}
            )
            self.assertEqual(getattr(valid, "timeout"), 600.0)

    async def test_web_fetch_transient_retries_vs_non_retryable_errors(self) -> None:
        attempts = 0
        future_http_date = format_datetime(
            datetime.now(UTC) + timedelta(seconds=3), usegmt=True
        )

        class ResilienceHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                nonlocal attempts
                attempts += 1
                if self.path == "/flaky-429-delta":
                    if attempts == 1:
                        self.send_response(429)
                        self.send_header("Retry-After", "2")
                        self.end_headers()
                        return
                    body = b"ok-after-429"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/flaky-503-date":
                    if attempts == 1:
                        self.send_response(503)
                        self.send_header("Retry-After", future_http_date)
                        self.end_headers()
                        return
                    body = b"ok-after-503"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path in ("/flaky-502", "/flaky-504"):
                    code = int(self.path.rsplit("-", 1)[-1])
                    if attempts == 1:
                        self.send_response(code)
                        self.end_headers()
                        return
                    body = f"ok-after-{code}".encode("ascii")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path in (
                    "/status-404",
                    "/status-401",
                    "/status-403",
                    "/status-400",
                ):
                    code = int(self.path.rsplit("-", 1)[-1])
                    self.send_response(code)
                    self.end_headers()
                elif self.path == "/bad-type":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ab")
                elif self.path == "/zip-bomb":
                    payload = b"X" * (MAX_RESPONSE_BYTES + 1)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        def public_dns(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
            ]

        policy = RunPermissionPolicy(enabled_domains=frozenset({"web"}))
        tool = web_fetch_tool()

        with _local_http_server(ResilienceHandler) as port:
            with (
                patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}),
                patch("socket.getaddrinfo", side_effect=public_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _LoopbackPinnedSocket(port),
                ),
            ):
                # 429 with numeric Retry-After retries and succeeds
                attempts = 0
                sleeps_429: list[float] = []
                msg_429, _, _ = await _run_execute_tool(
                    ToolCallContent(
                        tool_call_id="w429",
                        name="web_fetch",
                        arguments={"url": f"http://example.com:{port}/flaky-429-delta"},
                    ),
                    {"web_fetch": tool},
                    asyncio.Event(),
                    policy=policy,
                    sleep_log=sleeps_429,
                )
                self.assertFalse(msg_429.is_error)
                self.assertEqual(sleeps_429, [2.0])
                self.assertEqual(msg_429.metadata.get("retry_count"), 1)
                self.assertIn("ok-after-429", message_text(msg_429))

                # 503 with HTTP-date Retry-After retries and succeeds
                attempts = 0
                sleeps_503: list[float] = []
                msg_503, _, _ = await _run_execute_tool(
                    ToolCallContent(
                        tool_call_id="w503",
                        name="web_fetch",
                        arguments={"url": f"http://example.com:{port}/flaky-503-date"},
                    ),
                    {"web_fetch": tool},
                    asyncio.Event(),
                    policy=policy,
                    sleep_log=sleeps_503,
                )
                self.assertFalse(msg_503.is_error)
                self.assertEqual(len(sleeps_503), 1)
                self.assertGreaterEqual(sleeps_503[0], 0.5)
                self.assertLessEqual(sleeps_503[0], 4.0)
                self.assertEqual(msg_503.metadata.get("retry_count"), 1)

                # 502 and 504 retry with default read_only backoff
                for path in ("/flaky-502", "/flaky-504"):
                    with self.subTest(path=path):
                        attempts = 0
                        sleeps_5xx: list[float] = []
                        msg_5xx, _, _ = await _run_execute_tool(
                            ToolCallContent(
                                tool_call_id=f"w{path}",
                                name="web_fetch",
                                arguments={"url": f"http://example.com:{port}{path}"},
                            ),
                            {"web_fetch": tool},
                            asyncio.Event(),
                            policy=policy,
                            sleep_log=sleeps_5xx,
                        )
                        self.assertFalse(msg_5xx.is_error)
                        self.assertEqual(sleeps_5xx, [0.5])
                        self.assertEqual(msg_5xx.metadata.get("retry_count"), 1)

                # Non-retryable HTTP 400/401/403/404, bad Content-Type, zip-bomb -> 1 attempt only
                for path in (
                    "/status-400",
                    "/status-401",
                    "/status-403",
                    "/status-404",
                    "/bad-type",
                    "/zip-bomb",
                ):
                    with self.subTest(path=path):
                        attempts = 0
                        sleeps: list[float] = []
                        msg_err, _, _ = await _run_execute_tool(
                            ToolCallContent(
                                tool_call_id=f"nr-{path}",
                                name="web_fetch",
                                arguments={"url": f"http://example.com:{port}{path}"},
                            ),
                            {"web_fetch": tool},
                            asyncio.Event(),
                            policy=policy,
                            sleep_log=sleeps,
                        )
                        self.assertTrue(msg_err.is_error)
                        self.assertEqual(attempts, 1)
                        self.assertEqual(sleeps, [])
                        self.assertNotIn("retry_count", msg_err.metadata)

        # Verify multi-IP fallback per attempt + transient OSError -> TransientToolError,
        # while ssl.SSLError -> non-retryable ToolError (NOT TransientToolError)
        def multi_ip_dns(
            _host: str, port: int, **_kwargs: Any
        ) -> list[tuple[Any, ...]]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port)),
            ]

        connect_targets: list[object] = []

        class _FailingSocket:
            def __init__(self, err: BaseException) -> None:
                self._err = err

            def settimeout(self, _val: float | None) -> None:
                return

            def connect(self, address: object) -> None:
                connect_targets.append(address)
                raise self._err

            def close(self) -> None:
                return

        with (
            patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}),
            patch("socket.getaddrinfo", side_effect=multi_ip_dns),
            patch(
                "virtualmate.agent.tools._ssrf._create_socket",
                side_effect=lambda *_a, **_kw: _FailingSocket(
                    ConnectionResetError("reset")
                ),
            ),
        ):
            with self.assertRaises(TransientToolError) as transient_ctx:
                await fetch_url_safe("http://multi.example.com/")
            self.assertEqual(transient_ctx.exception.side_effect_state, "not_committed")
            self.assertEqual(len(connect_targets), 2)

        with (
            patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}),
            patch("socket.getaddrinfo", side_effect=multi_ip_dns),
            patch(
                "virtualmate.agent.tools._ssrf._PinnedHTTPSConnection.connect",
                side_effect=ssl.SSLError("bad cert"),
            ),
        ):
            with self.assertRaises(ToolError) as ssl_ctx:
                await fetch_url_safe("https://badcert.example.com/")
            self.assertNotIsInstance(ssl_ctx.exception, TransientToolError)

        for exc in (
            TimeoutError("read timeout"),
            http.client.RemoteDisconnected("remote closed"),
            http.client.IncompleteRead(b"ab", 10),
            ConnectionResetError("reset"),
            BrokenPipeError("broken"),
        ):
            with self.subTest(body_or_req_exc=type(exc).__name__):
                with (
                    patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}),
                    patch("socket.getaddrinfo", side_effect=public_dns),
                    patch(
                        "virtualmate.agent.tools._ssrf._open_pinned_connection"
                    ) as mock_open,
                ):
                    mock_conn = mock_open.return_value
                    mock_conn.sock = None
                    mock_conn.request.side_effect = exc
                    with self.assertRaises(TransientToolError) as ctx:
                        await fetch_url_safe("https://example.com/")
                    self.assertEqual(ctx.exception.side_effect_state, "not_committed")

        # Body read IncompleteRead / ConnectionResetError also raises TransientToolError
        with (
            patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}),
            patch("socket.getaddrinfo", side_effect=public_dns),
            patch("virtualmate.agent.tools._ssrf._open_pinned_connection") as mock_open,
        ):
            mock_conn = mock_open.return_value
            mock_conn.sock = None
            mock_resp = mock_conn.getresponse.return_value
            mock_resp.status = 200
            mock_resp.getheader.return_value = None
            mock_resp.headers.get_content_type.return_value = "text/plain"
            mock_resp.read.side_effect = http.client.IncompleteRead(b"partial", 10)
            with self.assertRaises(TransientToolError) as body_ctx:
                await fetch_url_safe("https://example.com/")
            self.assertEqual(body_ctx.exception.side_effect_state, "not_committed")

        # SSRF block -> zero retries in execute_tool
        ssrf_sleeps: list[float] = []
        msg_ssrf, _, _ = await _run_execute_tool(
            ToolCallContent(
                tool_call_id="ssrf1",
                name="web_fetch",
                arguments={"url": "http://127.0.0.1/secret"},
            ),
            {"web_fetch": tool},
            asyncio.Event(),
            policy=policy,
            sleep_log=ssrf_sleeps,
        )
        self.assertTrue(msg_ssrf.is_error)
        self.assertEqual(ssrf_sleeps, [])
        self.assertNotIn("retry_count", msg_ssrf.metadata)

    async def test_file_sharing_lock_retries_cleans_temp_and_translates_oserror_without_path_leak(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()
            (ws / "note.txt").write_text("before", encoding="utf-8")

            # 1) Sharing lock (winerror=32 / EBUSY) on Path.replace cleans temp file & retries cleanly
            replace_calls = 0
            real_replace = Path.replace

            def flaky_replace(self_path: Path, target_path: Path) -> Path:
                nonlocal replace_calls
                replace_calls += 1
                if replace_calls == 1:
                    raise _FakeErrnoError(
                        f"locked {self_path}", err_no=errno.EACCES, win_err=32
                    )
                return real_replace(self_path, target_path)

            tools = {t.definition.name: t for t in workspace_write_tools(ws)}
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"workspace_write"}),
                workspace_root=ws,
            )
            sleeps: list[float] = []
            with patch.object(Path, "replace", flaky_replace):
                msg_ok, _, _ = await _run_execute_tool(
                    ToolCallContent(
                        tool_call_id="wlock",
                        name="write_file",
                        arguments={"path": "note.txt", "content": "after"},
                    ),
                    tools,
                    asyncio.Event(),
                    policy=policy,
                    sleep_log=sleeps,
                )
            self.assertFalse(msg_ok.is_error)
            self.assertEqual((ws / "note.txt").read_text(encoding="utf-8"), "after")
            self.assertEqual(replace_calls, 2)
            self.assertEqual(sleeps, [0.15])
            self.assertEqual(msg_ok.metadata.get("retry_count"), 1)
            self.assertEqual(list(ws.iterdir()), [ws / "note.txt"])

            # 2) Direct EBUSY/EAGAIN/winerror=33 -> TransientToolError + temp file cleaned before raise
            for lock_err in (
                _FakeErrnoError(f"sharing {ws}", err_no=errno.EACCES, win_err=33),
                _FakeErrnoError(f"busy {ws}", err_no=errno.EBUSY),
                _FakeErrnoError(f"again {ws}", err_no=errno.EAGAIN),
            ):
                with (
                    self.subTest(
                        lock_err=lock_err.errno or getattr(lock_err, "winerror", None)
                    ),
                    patch.object(Path, "replace", side_effect=lock_err),
                ):
                    with self.assertRaises(TransientToolError) as err_ctx:
                        replace_text(ws, "note.txt", "x", create_parents=False)
                    self.assertEqual(
                        err_ctx.exception.side_effect_state, "not_committed"
                    )
                    self.assertNotIn(str(ws), str(err_ctx.exception))
                    self.assertEqual(list(ws.iterdir()), [ws / "note.txt"])

            # 3) delete_regular_file lock error -> TransientToolError
            with patch(
                "os.replace", side_effect=_FakeErrnoError("busy", err_no=errno.EBUSY)
            ):
                with self.assertRaises(TransientToolError) as del_ctx:
                    delete_regular_file(ws, "note.txt")
                self.assertEqual(del_ctx.exception.side_effect_state, "not_committed")

            # 4) Persistent OSError translation without absolute host path leakage
            persistent_cases: list[tuple[OSError, str]] = [
                (PermissionError(errno.EACCES, f"denied {ws / 'note.txt'}"), "权限"),
                (
                    _FakeErrnoError(f"no space {ws / 'note.txt'}", err_no=errno.ENOSPC),
                    "空间",
                ),
                (IsADirectoryError(errno.EISDIR, f"dir {ws / 'note.txt'}"), "目录"),
                (
                    NotADirectoryError(errno.ENOTDIR, f"notdir {ws / 'note.txt'}"),
                    "目录",
                ),
                (
                    _FakeErrnoError(
                        f"too long {ws / 'note.txt'}", err_no=errno.ENAMETOOLONG
                    ),
                    "过长",
                ),
            ]
            for os_err, expected_keyword in persistent_cases:
                with (
                    self.subTest(
                        os_err=type(os_err).__name__, keyword=expected_keyword
                    ),
                    patch.object(Path, "replace", side_effect=os_err),
                ):
                    with self.assertRaises(ToolError) as p_ctx:
                        replace_text(ws, "note.txt", "x", create_parents=False)
                    self.assertNotIsInstance(p_ctx.exception, TransientToolError)
                    self.assertIn(expected_keyword, str(p_ctx.exception))
                    self.assertIn("note.txt", str(p_ctx.exception))
                    self.assertNotIn(str(ws), str(p_ctx.exception))
                    self.assertNotIn(tmp, str(p_ctx.exception))

            # read_text permission error also avoids absolute host path leakage
            with patch.object(
                Path,
                "open",
                side_effect=PermissionError(errno.EACCES, f"denied {ws / 'note.txt'}"),
            ):
                with self.assertRaises(ToolError) as r_ctx:
                    read_text(ws / "note.txt", rel_path="note.txt")
                self.assertNotIsInstance(r_ctx.exception, TransientToolError)
                self.assertIn("note.txt", str(r_ctx.exception))
                self.assertNotIn(str(ws), str(r_ctx.exception))

    async def test_sqlite_busy_retry_and_other_sqlite_error(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                role = roles.create(name="小澄", soul="soul")
                memories_repo = RoleMemories(conn)
                conversations = Conversations(conn)

                store = _RoleMemoryStoreAdapter(
                    memories_repo,
                    role.id,
                    default_source_entry_id=None,
                    today_local="2026-12-02",
                )
                reader = _RoleHistoryReaderAdapter(conversations, role.id)
                tools = {t.definition.name: t for t in memory_tools(store, reader)}
                policy = RunPermissionPolicy(enabled_domains=frozenset({"memory"}))

                # 1) SQLite locked/busy on save_memory retries & succeeds
                real_save = memories_repo.save_governed
                save_calls = 0

                def flaky_save(*args: Any, **kwargs: Any) -> Any:
                    nonlocal save_calls
                    save_calls += 1
                    if save_calls == 1:
                        raise sqlite3.OperationalError("database is locked")
                    return real_save(*args, **kwargs)

                sleeps_save: list[float] = []
                with patch.object(memories_repo, "save_governed", flaky_save):
                    msg_save, _, _ = await _run_execute_tool(
                        ToolCallContent(
                            tool_call_id="ms1",
                            name="save_memory",
                            arguments={"text": "喜欢乌龙茶", "category": "preference"},
                        ),
                        tools,
                        asyncio.Event(),
                        policy=policy,
                        sleep_log=sleeps_save,
                    )
                self.assertFalse(msg_save.is_error)
                self.assertEqual(save_calls, 2)
                self.assertEqual(sleeps_save, [0.15])
                self.assertEqual(msg_save.metadata.get("retry_count"), 1)

                # 2) SQLite busy on search_history retries & succeeds
                real_search_hist = conversations.search_history_for_role
                hist_calls = 0

                def flaky_hist(*args: Any, **kwargs: Any) -> Any:
                    nonlocal hist_calls
                    hist_calls += 1
                    if hist_calls == 1:
                        raise sqlite3.OperationalError("database table is busy")
                    return real_search_hist(*args, **kwargs)

                sleeps_hist: list[float] = []
                with patch.object(conversations, "search_history_for_role", flaky_hist):
                    msg_hist, _, _ = await _run_execute_tool(
                        ToolCallContent(
                            tool_call_id="sh1",
                            name="search_history",
                            arguments={"query": "乌龙茶"},
                        ),
                        tools,
                        asyncio.Event(),
                        policy=policy,
                        sleep_log=sleeps_hist,
                    )
                self.assertFalse(msg_hist.is_error)
                self.assertEqual(hist_calls, 2)
                self.assertEqual(sleeps_hist, [0.5])
                self.assertEqual(msg_hist.metadata.get("retry_count"), 1)

                # 3) Non-busy sqlite3.Error -> non-retryable ToolError
                with patch.object(
                    memories_repo,
                    "search_for_role",
                    side_effect=sqlite3.DatabaseError(
                        "database disk image is malformed"
                    ),
                ):
                    sleeps_err: list[float] = []
                    msg_err, _, _ = await _run_execute_tool(
                        ToolCallContent(
                            tool_call_id="sm1",
                            name="search_memories",
                            arguments={"query": "乌龙茶"},
                        ),
                        tools,
                        asyncio.Event(),
                        policy=policy,
                        sleep_log=sleeps_err,
                    )
                self.assertTrue(msg_err.is_error)
                self.assertEqual(sleeps_err, [])
                self.assertNotIn("retry_count", msg_err.metadata)
                self.assertIn("本机记忆或历史数据读写失败", message_text(msg_err))
