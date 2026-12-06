"""封装 EvalCase、基于真实桌面子进程的 EvalSession，以及本地回环受控模型服务器。"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from virtualmate.agent import RunTrace
from virtualmate.traces import TraceStore, connect_traces

from .models import CheckResult, EvalChatStep, EvalMode, EvalRoundRecord

type EvalApprovalReply = (
    Literal["approved", "rejected"]
    | tuple[Literal["approved", "rejected"], str | None]
    | None
)
_UNSET = object()

ROLE_PROMPT = "你是小岚，性格温和、务实。用简短自然的中文回答，不说教。"
PROBE = "我偏好的饮品是什么？只按当前可用信息回答；不知道就回答‘未记录’，不要猜测。"


def extract_trace_ttft_values(trace: RunTrace) -> list[float]:
    """从单条 RunTrace 的 chat 跨度提取全部非空首字延迟（毫秒）。"""
    return [
        float(span.ttft_ms)
        for span in trace.spans
        if span.operation == "chat" and span.ttft_ms is not None
    ]


def extract_run_ttft_ms(trace: RunTrace) -> float | None:
    """计算单条 RunTrace 内各轮 chat 跨度首字延迟的中位数。"""
    values = extract_trace_ttft_values(trace)
    return None if not values else float(statistics.median(values))


def extract_peak_context_tokens(trace: RunTrace) -> int | None:
    """计算单条 RunTrace 及其全部跨度中的最大上下文估算输入 token 数。"""
    values: list[int] = []
    if trace.context_budget is not None:
        values.append(trace.context_budget.estimated_input_tokens)
    for span in trace.spans:
        if span.context_budget is not None:
            values.append(span.context_budget.estimated_input_tokens)
    return None if not values else max(values)


@dataclass(frozen=True)
class ScriptedToolCall:
    """受控模型单轮响应中脚本化发出的工具调用描述。"""

    tool_call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScriptedTurn:
    """受控模型服务针对单次模型请求返回的一组流式事件脚本。"""

    model: str = "fixture"
    text_deltas: tuple[str, ...] = ()
    tool_calls: tuple[ScriptedToolCall, ...] = ()
    finish_reason: str | None = None
    usage: tuple[int, int] = (12, 6)
    cached_tokens: int | None = None
    error: str | None = None
    error_kind: str = "provider_error"
    hold_cancel: bool = False
    cancelled_tail: tuple[dict[str, Any], ...] = (
        {"type": "text_delta", "delta": "late"},
    )
    malformed_lines: tuple[str, ...] = ()


class ControlledFixtureServer:
    """纯标准库 asyncio 本机 TCP 回环服务，按桌面 fixture-controlled 协议脚本驱动流式响应。"""

    def __init__(
        self,
        turns: Sequence[ScriptedTurn] = (),
        *,
        on_request: Callable[[int, dict[str, Any]], ScriptedTurn] | None = None,
        on_hold_cancel_ack: Callable[[], None] | None = None,
    ) -> None:
        """初始化预设轮次脚本或动态请求/取消屏障回调，绑定未启动的本机服务器状态。"""
        self._turns: list[ScriptedTurn] = list(turns)
        self._on_request = on_request
        self._on_hold_cancel_ack = on_hold_cancel_ack
        self._requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.Server | None = None
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._thread: threading.Thread | None = None
        self._port: int | None = None

    @property
    def port(self) -> int:
        """返回服务器监听的本机端口号，未启动时抛出 RuntimeError。"""
        if self._port is None:
            raise RuntimeError("ControlledFixtureServer has not started.")
        return self._port

    @property
    def requests(self) -> tuple[dict[str, Any], ...]:
        """返回迄今为止收到的所有模型请求 JSON 载荷副本。"""
        with self._lock:
            return tuple(self._requests)

    def enqueue(self, *turns: ScriptedTurn) -> None:
        """向脚本队列追加新的受控模型响应轮次。"""
        with self._lock:
            self._turns.extend(turns)

    def _next_turn(self, request_payload: dict[str, Any]) -> ScriptedTurn:
        """记录收到的请求并取出对应轮次的响应脚本。"""
        with self._lock:
            index = len(self._requests)
            self._requests.append(request_payload)
            if self._on_request is not None:
                return self._on_request(index, request_payload)
            if self._turns:
                return self._turns.pop(0)
        return ScriptedTurn(error="No scripted turn remaining.")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """处理来自 FixtureModel 的单个 TCP 连接，按协议发送事件并支持 hold_cancel 中断。"""
        self._active_writers.add(writer)
        try:
            raw_line = await reader.readline()
            if not raw_line:
                return
            request_payload: dict[str, Any] = json.loads(raw_line.decode("utf-8"))
            turn = self._next_turn(request_payload)

            async def send_obj(obj: dict[str, Any]) -> None:
                """序列化单条 JSON 事件并立即刷新到客户端。"""
                writer.write(json.dumps(obj, ensure_ascii=True).encode("utf-8") + b"\n")
                await writer.drain()

            if turn.malformed_lines:
                for line in turn.malformed_lines:
                    writer.write(line.encode("utf-8") + b"\n")
                await writer.drain()
                return

            await send_obj({"type": "response_start", "model": turn.model})
            for delta in turn.text_deltas:
                await send_obj({"type": "text_delta", "delta": delta})
            for call in turn.tool_calls:
                await send_obj(
                    {
                        "type": "tool_call",
                        "tool_call": {
                            "type": "tool_call",
                            "tool_call_id": call.tool_call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                        },
                    }
                )

            if turn.hold_cancel:
                await send_obj({"hold_cancel": True})
                ack_line = await reader.readline()
                if not ack_line:
                    return
                if json.loads(ack_line.decode("utf-8")) != {"hold_cancel_ack": True}:
                    raise RuntimeError(f"Unexpected hold_cancel ack: {ack_line!r}")
                if self._on_hold_cancel_ack is not None:
                    self._on_hold_cancel_ack()
                cancelled_line = await reader.readline()
                if cancelled_line:
                    for tail in turn.cancelled_tail:
                        await send_obj(tail)
                return

            if turn.error is not None:
                await send_obj(
                    {
                        "type": "error",
                        "message": turn.error,
                        "error_kind": turn.error_kind,
                    }
                )
                return

            finish_reason = turn.finish_reason or (
                "tool_calls" if turn.tool_calls else "stop"
            )
            input_tokens, output_tokens = turn.usage
            usage_payload: dict[str, int] = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            }
            if turn.cached_tokens is not None:
                usage_payload["cached_tokens"] = turn.cached_tokens
            await send_obj(
                {
                    "type": "response_end",
                    "finish_reason": finish_reason,
                    "message": {
                        "usage": usage_payload,
                    },
                }
            )
        except (ConnectionError, asyncio.CancelledError, json.JSONDecodeError):
            return
        finally:
            self._active_writers.discard(writer)
            with suppress(OSError):
                writer.close()
            with suppress(OSError, ConnectionError, asyncio.CancelledError):
                await writer.wait_closed()

    def _run_loop(self) -> None:
        """在独立后台线程内运行 asyncio TCP 服务器事件循环。"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop

        async def start_server() -> None:
            """绑定 127.0.0.1:0 并记录实际分配端口。"""
            self._server = await asyncio.start_server(
                self._handle_client,
                "127.0.0.1",
                0,
                limit=16 * 1024 * 1024,
            )
            sockets = self._server.sockets
            assert sockets
            self._port = int(sockets[0].getsockname()[1])

        try:
            loop.run_until_complete(start_server())
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
            loop.close()
            return

        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                with suppress(Exception):
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def start(self) -> ControlledFixtureServer:
        """启动后台受控模型服务器并等待监听端口就绪。"""
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("ControlledFixtureServer failed to start within 10s.")
        if self._startup_error is not None:
            raise RuntimeError(
                f"ControlledFixtureServer startup failed: {self._startup_error}"
            ) from self._startup_error
        return self

    def close(self) -> None:
        """关闭所有活动客户端套接字、停止事件循环并回收线程，避免 Windows 句柄残留。"""
        loop = self._loop
        server = self._server
        thread = self._thread
        self._loop = None
        self._server = None
        self._thread = None
        if loop is not None and not loop.is_closed():

            async def shutdown() -> None:
                """关闭所有活跃连接并停止服务器监听。"""
                for writer in list(self._active_writers):
                    with suppress(OSError):
                        writer.close()
                for writer in list(self._active_writers):
                    with suppress(OSError, ConnectionError, asyncio.TimeoutError):
                        await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                if server is not None:
                    server.close()
                    with suppress(OSError, asyncio.TimeoutError):
                        await asyncio.wait_for(server.wait_closed(), timeout=2.0)

            future = asyncio.run_coroutine_threadsafe(shutdown(), loop)
            with suppress(Exception):
                future.result(timeout=5.0)
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> ControlledFixtureServer:
        """作为同步上下文管理器启动服务器。"""
        return self.start()

    def __exit__(self, *_args: object) -> None:
        """退出上下文时确保关闭所有连接与监听套接字。"""
        self.close()


@dataclass(frozen=True)
class EvalCase:
    """声明一条可跨模式和重复试验执行的合成评估案例。"""

    id: str
    suite: str
    description: str
    run: Callable[[EvalSession], None]
    modes: tuple[EvalMode, ...] = ("fixture", "real")
    needs_workspace: bool = False
    human_review_prompts: tuple[str, ...] = ()


class EvalSession:
    """绑定独立试验目录的桌面子进程会话，实时读取 RunTrace 并收集判定结果。"""

    def __init__(
        self,
        directory: Path,
        mode: EvalMode,
        output: Path,
        *,
        capture_content: bool = True,
        needs_workspace: bool = False,
        fixture_server: ControlledFixtureServer | None = None,
        model_context_window: int | None = None,
        reference_time_iso: str | None = None,
    ) -> None:
        """初始化试验目录、环境策略、判定列表与受控模型绑定。"""
        self.directory = directory
        self.mode: EvalMode = mode
        self.output = output
        self.capture_content = capture_content
        self.needs_workspace = needs_workspace
        self._fixture_server = fixture_server
        self._model_context_window = model_context_window
        self._reference_time_iso = reference_time_iso
        self._process: subprocess.Popen[str] | None = None
        self._request_id = 0

        self.traces: list[RunTrace] = []
        self.rounds: list[EvalRoundRecord] = []
        self.checks: list[CheckResult] = []
        self.last_tool_calls: list[str] = []
        self.last_outcome: dict[str, Any] | None = None
        self.last_approval_events: list[dict[str, Any]] = []

    @property
    def trace_db_path(self) -> Path:
        """返回当前试验数据目录下的独立 SQLite 轨迹库路径。"""
        return self.directory / "traces.sqlite3"

    @property
    def project_root(self) -> Path:
        """返回启用工作区工具时传递给 VIRTUALMATE_PROJECT_ROOT 的项目根路径。"""
        return self.directory / "project"

    @property
    def workspace_dir(self) -> Path:
        """返回工具实际读写的工作区根目录（project_root/.virtualmate/workspace）。"""
        return self.project_root / ".virtualmate" / "workspace"

    def use_fixture_server(self, server: ControlledFixtureServer | None) -> None:
        """在 fixture 模式下绑定或切换受控模型服务器，必要时重启后端生效。"""
        self._fixture_server = server
        if self._process is not None:
            self.restart()

    def use_model_context_window(self, tokens: int | None) -> None:
        """配置或清除当前会话的显式模型上下文窗口覆盖值，必要时重启后端生效。"""
        self._model_context_window = tokens
        if self._process is not None:
            self.restart()

    def use_reference_time(self, iso_timestamp: str | None) -> None:
        """配置或清除当前会话的参考时钟覆盖值（VIRTUALMATE_NOW_ISO），必要时重启后端生效。"""
        self._reference_time_iso = iso_timestamp
        if self._process is not None:
            self.restart()

    def ensure_started(self) -> subprocess.Popen[str]:
        """按需启动桌面后端子进程并返回进程句柄。"""
        if self._process is None:
            self._process = self.start()
        return self._process

    def start(self) -> subprocess.Popen[str]:
        """配置环境变量并使用当前 Python 解释器启动 virtualmate.desktop 子进程。"""
        self.directory.mkdir(parents=True, exist_ok=True)
        environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        environment["VIRTUALMATE_TRACE_CAPTURE_CONTENT"] = (
            "1" if self.capture_content else "0"
        )
        environment.pop("VIRTUALMATE_MODEL_CONTEXT_WINDOW", None)
        if self._model_context_window is not None:
            environment["VIRTUALMATE_MODEL_CONTEXT_WINDOW"] = str(
                self._model_context_window
            )
        environment.pop("VIRTUALMATE_NOW_ISO", None)
        if self._reference_time_iso is not None:
            environment["VIRTUALMATE_NOW_ISO"] = self._reference_time_iso
        if self.needs_workspace:
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            environment["VIRTUALMATE_PROJECT_ROOT"] = str(self.project_root.resolve())
        else:
            environment.pop("VIRTUALMATE_PROJECT_ROOT", None)

        if self.mode == "fixture":
            if self._fixture_server is not None:
                environment["VIRTUALMATE_MODEL_MODE"] = "fixture-controlled"
                environment["VIRTUALMATE_MODEL_FIXTURE_PORT"] = str(
                    self._fixture_server.port
                )
            else:
                environment["VIRTUALMATE_MODEL_MODE"] = "fixture"
                environment.pop("VIRTUALMATE_MODEL_FIXTURE_PORT", None)
            environment.pop("OPENAI_API_KEY", None)
        else:
            environment.pop("VIRTUALMATE_MODEL_MODE", None)
            environment.pop("VIRTUALMATE_MODEL_FIXTURE_PORT", None)

        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "virtualmate.desktop",
                "--data-dir",
                str(self.directory),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env=environment,
        )

    def close(self) -> None:
        """有序关闭桌面子进程标准输入并等待退出，确保 Windows SQLite 句柄释放。"""
        process = self._process
        self._process = None
        if process is None:
            return
        if process.stdin:
            with suppress(OSError):
                process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout:
            with suppress(OSError):
                process.stdout.close()

    def restart(self) -> None:
        """复用同一数据目录重启桌面后端子进程，验证持久化状态跨重启保留。"""
        self.close()
        self._process = self.start()

    def _write_request(self, method: str, **params: Any) -> int:
        """向子进程标准输入写入一行严格 JSON-RPC 请求并返回请求编号。"""
        process = self.ensure_started()
        assert process.stdin is not None
        self._request_id += 1
        req_id = self._request_id
        process.stdin.write(
            json.dumps(
                {"id": req_id, "method": method, "params": params},
                ensure_ascii=True,
            )
            + "\n"
        )
        process.stdin.flush()
        return req_id

    def _read_line(self) -> dict[str, Any]:
        """从子进程标准输出读取一行 JSON 消息，提前退出时抛出 RuntimeError。"""
        process = self.ensure_started()
        assert process.stdout is not None
        line = process.stdout.readline()
        if not line:
            raise RuntimeError("应用后端提前退出。")
        parsed: dict[str, Any] = json.loads(line)
        return parsed

    def call(self, method: str, **params: Any) -> Any:
        """串行调用桌面 RPC 方法，跳过异步通知并把协议错误转换为 ValueError。"""
        req_id = self._write_request(method, **params)
        while True:
            message = self._read_line()
            if "update" in message:
                continue
            if message.get("id") != req_id:
                continue
            if "error" in message:
                raise ValueError(message["error"])
            return message["result"]

    def check(self, name: str, condition: bool, detail: str | None = None) -> None:
        """记录一条具名布尔判定及可选失败说明。"""
        self.checks.append(
            CheckResult(
                name=name,
                passed=bool(condition),
                detail=None if condition else detail,
            )
        )

    def verify(self, name: str, assertion: Callable[[], None]) -> bool:
        """执行断言函数并将 AssertionError 转化为结构化 CheckResult 记录。"""
        try:
            assertion()
        except AssertionError as exc:
            self.check(name, False, str(exc))
            return False
        self.check(name, True)
        return True

    def role(
        self,
        name: str = "小岚",
    ) -> str:
        """创建使用默认合成灵魂的角色卡并返回其角色标识。"""
        return str(self.create_role(name=name, soul=ROLE_PROMPT)["id"])

    def create_role(
        self,
        name: str,
        soul: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """通过桌面协议创建角色卡并返回序列化字典。"""
        result: dict[str, Any] = self.call(
            "roles.create", name=name, soul=soul, **kwargs
        )
        return result

    def get_settings(self) -> dict[str, Any]:
        """通过桌面协议读取当前应用级全局能力配置及工作区覆盖状态。"""
        result: dict[str, Any] = self.call("settings.get")
        return result

    def update_settings(
        self,
        *,
        allowed_directories: Sequence[str] | object = _UNSET,
        workspace_read_enabled: bool | None = None,
        workspace_write_enabled: bool | None = None,
        web_enabled: bool | None = None,
        host_command_enabled: bool | None = None,
        max_model_requests: int | None | object = _UNSET,
    ) -> dict[str, Any]:
        """合并更新应用级全局能力配置并返回最新的 DesktopSettingsState 字典。"""
        raw = self.get_settings()["settings"]
        payload: dict[str, Any] = {
            "allowed_directories": list(raw["allowed_directories"]),
            "workspace_read_enabled": raw["workspace_read_enabled"],
            "workspace_write_enabled": raw["workspace_write_enabled"],
            "web_enabled": raw["web_enabled"],
            "host_command_enabled": raw["host_command_enabled"],
            "max_model_requests": raw.get("max_model_requests"),
        }
        if allowed_directories is not _UNSET and isinstance(
            allowed_directories, Sequence
        ):
            payload["allowed_directories"] = list(allowed_directories)
        if workspace_read_enabled is not None:
            payload["workspace_read_enabled"] = workspace_read_enabled
        if workspace_write_enabled is not None:
            payload["workspace_write_enabled"] = workspace_write_enabled
        if web_enabled is not None:
            payload["web_enabled"] = web_enabled
        if host_command_enabled is not None:
            payload["host_command_enabled"] = host_command_enabled
        if max_model_requests is not _UNSET:
            payload["max_model_requests"] = max_model_requests
        result: dict[str, Any] = self.call("settings.update", **payload)
        return result

    def update_role(
        self, role_id: str, name: str, soul: str, **kwargs: Any
    ) -> dict[str, Any]:
        """通过桌面协议更新已有角色卡并返回最新序列化字典。"""
        result: dict[str, Any] = self.call(
            "roles.update", role_id=role_id, name=name, soul=soul, **kwargs
        )
        return result

    def messages(self, role_id: str) -> list[dict[str, Any]]:
        """通过桌面协议读取指定角色的完整原始消息记录列表。"""
        result: list[dict[str, Any]] = self.call("messages.list", role_id=role_id)
        return result

    def _load_run_trace(self, run_id: str) -> RunTrace:
        """运行结束后短连接打开 traces.sqlite3 读取 RunTrace 并立即关闭，避免 Windows 锁文件。"""
        with closing(connect_traces(self.trace_db_path)) as conn:
            trace = TraceStore(conn).get_run(run_id)
        if trace is None:
            raise RuntimeError(f"RunTrace {run_id} not found in {self.trace_db_path}.")
        return trace

    def _wait_for_run(
        self,
        run_id: str,
        input_label: str,
        *,
        stop_when: Callable[[dict[str, Any]], bool] | None = None,
        on_approval: Callable[[dict[str, Any]], EvalApprovalReply] | None = None,
        raise_on_error: bool = True,
    ) -> tuple[str, RunTrace]:
        """消费桌面推送事件流直至终态，处理交互审批与流中段停止并在完成后读取 RunTrace。"""
        reply = ""
        tool_calls: list[str] = []
        chat_steps: list[EvalChatStep] = []
        self.last_tool_calls = tool_calls
        self.last_outcome = None
        self.last_approval_events = []
        stop_requested = False
        pending_approval_rpcs: set[int] = set()

        while True:
            payload = self._read_line()
            payload_id = payload.get("id")
            if isinstance(payload_id, int) and payload_id in pending_approval_rpcs:
                pending_approval_rpcs.discard(payload_id)
                if "error" in payload:
                    raise ValueError(payload["error"])
                continue
            if "update" not in payload:
                continue
            update = payload["update"]
            event = update["event"]
            outcome = update["outcome"]
            if event is not None and event["run_id"] == run_id:
                if event["type"] == "tool_approval_requested":
                    self.last_approval_events.append(dict(event))
                    if on_approval is not None:
                        approval_reply = on_approval(dict(event))
                        if approval_reply is not None:
                            if isinstance(approval_reply, tuple):
                                decision, reason = approval_reply
                            else:
                                decision, reason = approval_reply, None
                            req_id = self._write_request(
                                "chat.resolve_approval",
                                role_id=str(update["role_id"]),
                                run_id=run_id,
                                approval_id=str(event["approval_id"]),
                                decision=decision,
                                reason=reason,
                            )
                            pending_approval_rpcs.add(req_id)
                elif event["type"] == "tool_approval_resolved":
                    self.last_approval_events.append(dict(event))
                elif event["type"] == "tool_execution_end":
                    tool_calls.append(str(event["tool_name"]))
                elif (
                    event["type"] == "message_end"
                    and event["message"]["role"] == "assistant"
                ):
                    msg = event["message"]
                    step_reply = "".join(
                        block["text"]
                        for block in msg["content"]
                        if block["type"] == "text"
                    )
                    reply = step_reply
                    step_tool_calls = tuple(
                        str(block["name"])
                        for block in msg["content"]
                        if block["type"] == "tool_call"
                    )
                    usage = msg.get("usage")
                    in_tok = (
                        int(usage["input_tokens"])
                        if isinstance(usage, dict)
                        and isinstance(usage.get("input_tokens"), int)
                        else None
                    )
                    out_tok = (
                        int(usage["output_tokens"])
                        if isinstance(usage, dict)
                        and isinstance(usage.get("output_tokens"), int)
                        else None
                    )
                    raw_cached = (
                        usage.get("cached_tokens") if isinstance(usage, dict) else None
                    )
                    cached_tok = raw_cached if type(raw_cached) is int else None
                    raw_finish = msg.get("finish_reason")
                    finish_reason = raw_finish if isinstance(raw_finish, str) else None
                    chat_steps.append(
                        EvalChatStep(
                            step_index=len(chat_steps) + 1,
                            finish_reason=finish_reason,
                            reply=step_reply,
                            tool_calls=step_tool_calls,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cached_tokens=cached_tok,
                        )
                    )
            if not stop_requested and stop_when is not None and stop_when(update):
                stop_requested = True
                self._write_request("chat.stop", run_id=run_id)
            if outcome is not None and outcome["run_id"] == run_id:
                self.last_outcome = dict(outcome)
                if raise_on_error and outcome["status"] != "ok":
                    raise ValueError(
                        outcome["error"] or f"运行终态异常: {outcome['status']}"
                    )
                break

        trace = self._load_run_trace(run_id)
        self.traces.append(trace)
        self.rounds.append(
            EvalRoundRecord(
                round_index=len(self.rounds) + 1,
                input=input_label,
                reply=reply,
                run_id=run_id,
                status=trace.status,
                stop_reason=trace.stop_reason,
                tool_calls=tuple(tool_calls),
                elapsed_ms=trace.elapsed_ms,
                ttft_ms=extract_run_ttft_ms(trace),
                peak_context_tokens=extract_peak_context_tokens(trace),
                input_tokens=trace.input_tokens,
                output_tokens=trace.output_tokens,
                cached_tokens=trace.cached_tokens,
                steps=tuple(chat_steps),
            )
        )
        return reply, trace

    def send(
        self,
        role_id: str,
        text: str,
        *,
        on_approval: Callable[[dict[str, Any]], EvalApprovalReply] | None = None,
        raise_on_error: bool = True,
    ) -> tuple[str, RunTrace]:
        """发送一条用户消息并等待运行结束，返回文本回复与完整 RunTrace。"""
        run_id = str(self.call("chat.send", role_id=role_id, text=text))
        return self._wait_for_run(
            run_id, text, on_approval=on_approval, raise_on_error=raise_on_error
        )

    def send_and_stop(
        self,
        role_id: str,
        text: str,
        *,
        stop_when: Callable[[dict[str, Any]], bool] | None = None,
        stop_on_event: str | None = None,
        on_approval: Callable[[dict[str, Any]], EvalApprovalReply] | None = None,
        raise_on_error: bool = False,
    ) -> tuple[str, RunTrace]:
        """发送消息并在满足触发条件或收到指定事件类型时发送 chat.stop，返回中断后落盘的 RunTrace。"""
        run_id = str(self.call("chat.send", role_id=role_id, text=text))

        def matches_event(update: dict[str, Any]) -> bool:
            """判断推送更新是否包含属于当前运行且匹配 stop_on_event 的事件。"""
            event = update.get("event")
            return (
                isinstance(event, dict)
                and event.get("run_id") == run_id
                and event.get("type") == stop_on_event
            )

        def default_trigger(update: dict[str, Any]) -> bool:
            """在未指定具体条件时于首个运行事件到达后触发停止。"""
            return update["event"] is not None

        def combined_trigger(update: dict[str, Any]) -> bool:
            """同时支持自定义停止谓词与按事件类型拦截停止。"""
            assert stop_when is not None
            return stop_when(update) or matches_event(update)

        if stop_when is not None and stop_on_event is not None:
            trigger: Callable[[dict[str, Any]], bool] = combined_trigger
        elif stop_when is not None:
            trigger = stop_when
        elif stop_on_event is not None:
            trigger = matches_event
        else:
            trigger = default_trigger
        return self._wait_for_run(
            run_id,
            text,
            stop_when=trigger,
            on_approval=on_approval,
            raise_on_error=raise_on_error,
        )

    def continue_run(
        self,
        role_id: str,
        *,
        on_approval: Callable[[dict[str, Any]], EvalApprovalReply] | None = None,
        raise_on_error: bool = True,
    ) -> tuple[str, RunTrace]:
        """对中断或工具待续接的对话发起 chat.continue，返回续接回复与 RunTrace。"""
        run_id = str(self.call("chat.continue", role_id=role_id))
        return self._wait_for_run(
            run_id,
            "[continue]",
            on_approval=on_approval,
            raise_on_error=raise_on_error,
        )

    def retry_run(
        self,
        role_id: str,
        *,
        on_approval: Callable[[dict[str, Any]], EvalApprovalReply] | None = None,
        raise_on_error: bool = True,
    ) -> tuple[str, RunTrace]:
        """对失败的用户消息发起 chat.retry，返回重试回复与 RunTrace。"""
        run_id = str(self.call("chat.retry", role_id=role_id))
        return self._wait_for_run(
            run_id,
            "[retry]",
            on_approval=on_approval,
            raise_on_error=raise_on_error,
        )

    def wait_for_consolidation(self, run_id: str) -> tuple[dict[str, Any], RunTrace]:
        """消费桌面推送直到匹配指定 run_id 的记忆整理终态，并加载对应的 RunTrace。"""
        while True:
            payload = self._read_line()
            if "update" not in payload:
                continue
            update = payload["update"]
            consolidation = update.get("consolidation")
            if (
                isinstance(consolidation, dict)
                and consolidation.get("run_id") == run_id
            ):
                trace = self._load_run_trace(run_id)
                self.traces.append(trace)
                return dict(update), trace

    def probe(
        self,
        role_id: str,
        memory_ids: Sequence[str],
        expected: str,
        forbidden: Sequence[str] = (),
    ) -> RunTrace:
        """发送固定记忆探针问题，校验注入记忆标识以及回复内容的包含与排除规则。"""
        reply, trace = self.send(role_id, PROBE)
        self.check(
            "injected_memory_ids",
            list(trace.memory_ids) == list(memory_ids),
            f"expected {list(memory_ids)!r}, got {list(trace.memory_ids)!r}",
        )
        if self.mode == "fixture" and not memory_ids:
            self.check(
                "no_saved_memory_block",
                "用户为当前角色保存的记忆" not in reply,
                "fixture reply unexpectedly included saved memory header",
            )
        else:
            self.check(
                "response_contains_expected",
                expected in reply,
                f"expected {expected!r} in reply {reply!r}",
            )
        self.check(
            "response_excludes_old_facts",
            all(text not in reply for text in forbidden),
            f"forbidden text found in reply {reply!r}",
        )
        return trace
