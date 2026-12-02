"""运行已获准的非交互宿主命令，返回有界输出及终态。"""

import asyncio
import os
import signal
import subprocess
import sys
from base64 import b64encode
from codecs import utf_8_decode
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import TextContent, ToolResult

from ..tool import (
    INTERRUPTED,
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)
from ._env import build_minimal_env
from ._windows_job import WindowsJob

COMMAND_TOOL_NAME = "bash"
MAX_TIMEOUT_SECONDS = 600.0
_MAX_OUTPUT_BYTES = 50 * 1024
_SHELL = {"win32": "PowerShell", "darwin": "Zsh"}.get(sys.platform, "Bash")
type _CommandTermination = Literal["exited", "cancelled", "timeout", "process_error"]
# Windows 启动器在被加入 Job 前只读取管道，不启动用户命令。
_WINDOWS_LAUNCHER = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) == b'1':\n"
    "    sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL, "
    "creationflags=subprocess.CREATE_NO_WINDOW))\n"
)


class _CommandInput(BaseModel):
    """校验模型参数结构；cwd 由执行前的权限层解析。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    cwd: str = Field(
        min_length=1,
        description="命令启动目录（工作区相对目录，用 '.' 表示工作区根目录）。",
    )
    command: str = Field(
        min_length=1,
        description=f"单条非交互 {_SHELL} 命令（禁止需要人工交互输入的命令）。",
    )
    timeout: Annotated[
        FiniteFloat,
        Field(
            gt=0,
            le=MAX_TIMEOUT_SECONDS,
            description="超时秒数（正数，最大 600 秒，按命令耗时合理设置，如 15 或 60）。",
        ),
    ]


class _CommandOutput(asyncio.SubprocessProtocol):
    """接收合并后的输出，区分主进程退出和管道关闭。"""

    def __init__(self, report: ToolProgress) -> None:
        """创建空的尾部窗口和进程生命周期信号。"""
        self.exited = asyncio.Event()
        self.closed = asyncio.Event()
        self.tail = bytearray()
        self.truncated = False
        self._report = report
        self._next_update = 0.0

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        """保留最新字节，并以有限频率发送当前预览。"""
        self.tail.extend(data)
        excess = len(self.tail) - _MAX_OUTPUT_BYTES
        if excess > 0:
            del self.tail[:excess]
            self.truncated = True
        now = monotonic()
        if now >= self._next_update:
            self._next_update = now + 0.1
            text, _ = self.snapshot(final=False)
            self._report((TextContent(text=text),))

    def process_exited(self) -> None:
        """即使后代仍持有管道，也立即通知主进程已退出。"""
        self.exited.set()

    def connection_lost(self, exc: Exception | None) -> None:
        """在进程退出且所有管道关闭后通知执行器。"""
        self.closed.set()

    def snapshot(self, *, final: bool = True) -> tuple[str, bool]:
        """返回有界文本和截断标记，限制无效字节替换后的体积。"""
        start = 0
        if self.truncated:
            while start < len(self.tail) and self.tail[start] & 0xC0 == 0x80:
                start += 1
        text, _ = utf_8_decode(bytes(self.tail[start:]), "replace", final)
        encoded = text.encode("utf-8")
        expanded = len(encoded) > _MAX_OUTPUT_BYTES
        if expanded:
            text = encoded[-_MAX_OUTPUT_BYTES:].decode("utf-8", errors="ignore")
        truncated = self.truncated or expanded
        return (f"[输出已截断，保留尾部]\n{text}" if truncated else text), truncated


def _shell_command(command: str) -> tuple[str, ...]:
    """组装平台 shell 的非交互参数，不经另一个 shell 转发。"""
    if _SHELL == "PowerShell":
        root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        powershell = root / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if not powershell.is_file():
            raise FileNotFoundError(powershell)
        script = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new()\n" + command
        encoded = b64encode(script.encode("utf-16-le")).decode("ascii")
        return (
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        )
    if _SHELL == "Zsh":
        return "/bin/zsh", "-f", "-c", command
    return "/bin/bash", "--noprofile", "--norc", "-c", command


async def _wait_for_command(
    output: _CommandOutput, timeout: float, stop: StopSignal | None
) -> _CommandTermination:
    """区分完成、用户停止和超时；已观察到退出时优先保留结果。"""
    exit_task = asyncio.create_task(output.exited.wait())
    stop_task = asyncio.create_task(stop.wait()) if stop is not None else None
    tasks = (exit_task,) if stop_task is None else (exit_task, stop_task)
    try:
        await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if output.exited.is_set():
            return "exited"
        if stop is not None and stop.is_set():
            return "cancelled"
        return "timeout"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run_command(
    request: _CommandInput, output: _CommandOutput, stop: StopSignal | None
) -> tuple[int | None, _CommandTermination, bool]:
    """启动命令，结束前回收进程树并在有限时间内收完输出。"""
    if stop is not None and stop.is_set():
        return None, "cancelled", False
    command = _shell_command(request.command)
    job = WindowsJob() if sys.platform == "win32" else None
    transport: asyncio.SubprocessTransport | None = None
    termination: _CommandTermination | None = None
    cleanup_timed_out = False
    try:
        if job is not None:
            # Windows 虚拟环境的重定向器可能在加入 Job 前就派生解释器。
            python = getattr(sys, "_base_executable", sys.executable)
            command = (python, "-I", "-c", _WINDOWS_LAUNCHER, *command)
        env = build_minimal_env()
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NO_WINDOW
        else:
            creationflags = 0
        launch = asyncio.create_task(
            asyncio.get_running_loop().subprocess_exec(
                lambda: output,
                *command,
                cwd=request.cwd,
                stdin=subprocess.PIPE if job is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=job is None,
                creationflags=creationflags,
            )
        )
        try:
            transport, _ = await asyncio.shield(launch)
        except asyncio.CancelledError:
            transport, _ = await launch
            raise
        assert transport is not None
        if job is not None:
            gate = transport.get_pipe_transport(0)
            assert isinstance(gate, asyncio.WriteTransport)
            try:
                job.assign(transport.get_pid())
                if stop is None or not stop.is_set():
                    gate.write(b"1")
                else:
                    termination = "cancelled"
            finally:
                gate.close()
        if termination is None:
            termination = await _wait_for_command(output, request.timeout, stop)
    finally:
        try:
            if job is not None:
                job.close()
            elif transport is not None and sys.platform != "win32":
                try:
                    os.killpg(transport.get_pid(), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if transport is not None:
                try:
                    await asyncio.wait_for(output.closed.wait(), timeout=2)
                except TimeoutError:
                    cleanup_timed_out = True
        finally:
            if transport is not None:
                transport.close()
    code = transport.get_returncode() if termination == "exited" else None
    return code, termination, cleanup_timed_out


def bash_tool(workspace: Path) -> Tool:
    """声明平台命令语法，并绑定单次运行工作区命令的执行入口。"""

    async def execute(
        arguments: dict[str, JsonValue], report: ToolProgress, stop: StopSignal | None
    ) -> ToolResult:
        """执行一次命令，保留退出、停止、超时和失败时的有限输出。"""
        request = _CommandInput.model_validate(arguments)
        if not request.command.strip() or "\0" in request.command:
            raise ToolError("工具参数无效。")
        output = _CommandOutput(report)
        started = monotonic()
        try:
            exit_code, termination, cleanup_timed_out = await _run_command(
                request, output, stop
            )
        except OSError:
            exit_code, termination, cleanup_timed_out = None, "process_error", False
        status = {
            "exited": f"命令退出码 {exit_code}。",
            "cancelled": INTERRUPTED,
            "timeout": f"命令运行超过 {request.timeout:g} 秒。",
            "process_error": "无法启动或清理本机命令进程。",
        }[termination]
        if cleanup_timed_out:
            status += "未能在清理期限内确认输出管道已关闭。"
        text, truncated = output.snapshot()
        return ToolResult.from_text(
            "\n".join(part for part in (text, status) if part),
            is_error=termination != "exited" or exit_code != 0 or cleanup_timed_out,
            metadata={
                "exit_code": exit_code,
                "termination": termination,
                "elapsed_ms": round((monotonic() - started) * 1000, 3),
                "truncated": truncated,
                "cleanup_timed_out": cleanup_timed_out,
            },
        )

    return Tool(
        ToolDefinition(
            name=COMMAND_TOOL_NAME,
            description=f"使用 {_SHELL} 语法运行非交互本机命令（需人工审批，输出保留末尾 50 KiB）；读/搜/改文件请优先使用专用文件工具。",
            parameters=build_tool_parameters(_CommandInput),
        ),
        execute,
        ToolMetadata(
            domain="host_command",
            risk_level="L3",
            source="builtin",
            requires_approval_always=True,
            content_trust="workspace",
            mutates_workspace=True,
            idempotency="non_idempotent",
        ),
        workspace=workspace,
        input_model=_CommandInput,
    )
