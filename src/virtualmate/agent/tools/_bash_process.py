"""提供跨平台非交互宿主命令进程树启动、50 KiB 滚动尾部缓冲与进程树终止回收辅助逻辑。"""

import asyncio
import os
import signal
import subprocess
import sys
from base64 import b64encode
from codecs import utf_8_decode
from pathlib import Path
from time import monotonic
from typing import Literal

from virtualmate.messages import TextContent

from ..tool import StopSignal, ToolError, ToolProgress
from ._env import build_minimal_env
from ._windows_job import WindowsJob

MAX_OUTPUT_BYTES = 50 * 1024
_SHELL = {"win32": "PowerShell", "darwin": "Zsh"}.get(sys.platform, "Bash")
type CommandTermination = Literal["exited", "cancelled", "timeout"]

# Windows 启动器在被加入 Job 前只读取管道，不启动用户命令。
_WINDOWS_LAUNCHER = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) == b'1':\n"
    "    sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL, "
    "creationflags=subprocess.CREATE_NO_WINDOW))\n"
)


class _CommandOutput(asyncio.SubprocessProtocol):
    """接收合并后的输出，区分主进程退出和管道关闭。"""

    def __init__(self, report: ToolProgress | None = None) -> None:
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
        excess = len(self.tail) - MAX_OUTPUT_BYTES
        if excess > 0:
            del self.tail[:excess]
            self.truncated = True
        if self._report is not None:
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

    def snapshot(
        self, *, final: bool = True, include_truncation_header: bool = True
    ) -> tuple[str, bool]:
        """返回有界文本和截断标记，限制无效字节替换后的体积。"""
        start = 0
        if self.truncated:
            while start < len(self.tail) and self.tail[start] & 0xC0 == 0x80:
                start += 1
        text, _ = utf_8_decode(bytes(self.tail[start:]), "replace", final)
        encoded = text.encode("utf-8")
        expanded = len(encoded) > MAX_OUTPUT_BYTES
        if expanded:
            text = encoded[-MAX_OUTPUT_BYTES:].decode("utf-8", errors="ignore")
        truncated = self.truncated or expanded
        if truncated and include_truncation_header:
            return f"[输出已截断，保留尾部]\n{text}", True
        return text, truncated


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


class ShellProcessHandle:
    """封装非交互宿主命令的子进程传输、Windows Job 对象与滚动输出缓冲。"""

    def __init__(
        self,
        transport: asyncio.SubprocessTransport,
        job: WindowsJob | None,
        output: _CommandOutput,
        *,
        aborted_before_start: bool = False,
    ) -> None:
        """绑定进程传输句柄、可选 Windows Job 与输出协议对象。"""
        self.transport = transport
        self.job = job
        self.output = output
        self.aborted_before_start = aborted_before_start
        self._closed = aborted_before_start
        self._cleanup_timed_out = False
        self._final_returncode: int | None = None

    @property
    def pid(self) -> int:
        """返回底层子进程 PID。"""
        return self.transport.get_pid()

    @property
    def returncode(self) -> int | None:
        """返回进程退出码；关闭传输后仍保留终态退出码快照。"""
        if self._closed:
            return self._final_returncode
        return self.transport.get_returncode()

    async def wait_exit(
        self,
        *,
        timeout: float | None = None,
        stop: StopSignal | None = None,
    ) -> CommandTermination:
        """等待主进程退出、停止信号或超时；已观察到退出时优先保留 exited 结果。"""
        if self.output.exited.is_set():
            return "exited"
        if stop is not None and stop.is_set():
            return "cancelled"
        exit_task = asyncio.create_task(self.output.exited.wait())
        stop_task = asyncio.create_task(stop.wait()) if stop is not None else None
        tasks = (exit_task,) if stop_task is None else (exit_task, stop_task)
        try:
            await asyncio.wait(
                tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if self.output.exited.is_set():
                return "exited"
            if stop is not None and stop.is_set():
                return "cancelled"
            return "timeout"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def terminate_and_wait(self, grace_seconds: float = 2.0) -> bool:
        """幂等终止整棵子进程树并等待输出管道关闭，返回是否发生清理超时。"""
        if self._closed:
            return self._cleanup_timed_out
        cleanup_timed_out = False
        try:
            if self.job is not None:
                self.job.close()
                self.job = None
            elif sys.platform != "win32":
                try:
                    os.killpg(self.transport.get_pid(), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            try:
                await asyncio.wait_for(self.output.closed.wait(), timeout=grace_seconds)
            except TimeoutError:
                cleanup_timed_out = True
        finally:
            self._final_returncode = self.transport.get_returncode()
            self.transport.close()
            self._closed = True
            self._cleanup_timed_out = cleanup_timed_out
        return cleanup_timed_out


async def spawn_shell_process(
    command: str,
    cwd: str | Path,
    *,
    report: ToolProgress | None = None,
    stop: StopSignal | None = None,
) -> ShellProcessHandle:
    """在隔离进程组或 Windows Job 中启动非交互 shell 命令并返回进程句柄。"""
    if not command.strip() or "\0" in command:
        raise ToolError("工具参数无效。")
    shell_args = _shell_command(command)
    job = WindowsJob() if sys.platform == "win32" else None
    output = _CommandOutput(report)
    transport: asyncio.SubprocessTransport | None = None
    launched_cleanly = False
    try:
        if job is not None:
            # Windows 虚拟环境的重定向器可能在加入 Job 前就派生解释器。
            python = getattr(sys, "_base_executable", sys.executable)
            shell_args = (python, "-I", "-c", _WINDOWS_LAUNCHER, *shell_args)
        env = build_minimal_env()
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NO_WINDOW
        else:
            creationflags = 0
        launch = asyncio.create_task(
            asyncio.get_running_loop().subprocess_exec(
                lambda: output,
                *shell_args,
                cwd=str(cwd),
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
        aborted = False
        if job is not None:
            gate = transport.get_pipe_transport(0)
            assert isinstance(gate, asyncio.WriteTransport)
            try:
                job.assign(transport.get_pid())
                if stop is None or not stop.is_set():
                    gate.write(b"1")
                else:
                    aborted = True
            finally:
                gate.close()
        handle = ShellProcessHandle(transport, job, output)
        if aborted:
            await handle.terminate_and_wait()
            handle.aborted_before_start = True
        launched_cleanly = True
        return handle
    finally:
        if not launched_cleanly:
            if job is not None:
                try:
                    job.close()
                except OSError:
                    pass
            if transport is not None:
                if sys.platform != "win32":
                    try:
                        os.killpg(transport.get_pid(), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                transport.close()
