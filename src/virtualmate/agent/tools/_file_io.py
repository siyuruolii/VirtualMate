"""提供文件工具共用的路径检查、文本替换和进程级文件锁。"""

import asyncio
import ntpath
import os
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict

from ..tool import INTERRUPTED, StopSignal, ToolError

MAX_FILE_BYTES = 8 * 1024 * 1024
_file_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


class PathInput(BaseModel):
    """限制工具参数为声明的严格类型及工作区相对路径字符串。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str


def _parts(raw: str) -> tuple[str, ...]:
    """拒绝空段、路径跳转及 Windows 的设备名、流和其他别名拼写。"""
    parts = tuple(raw.replace("\\", "/").split("/"))
    if any(
        not part
        or part in (".", "..")
        or ntpath.isreserved(part)
        or part.endswith((".", " "))
        for part in parts
    ):
        raise ToolError("请提供工作区内的相对文件路径。")
    return parts


def _check_entry(path: Path, *, directory: bool) -> bool:
    """检查已有路径项，不跟随链接、目录联接或其他重解析点。"""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    attributes = getattr(entry, "st_file_attributes", 0)
    if stat.S_ISLNK(entry.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ToolError("工作区路径不能经过链接或重解析点。")
    if directory:
        if not stat.S_ISDIR(entry.st_mode):
            raise ToolError("文件路径中的父目录无效。")
    elif not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ToolError("只允许访问工作区内没有硬链接的常规文件。")
    return True


def target(root: Path, raw: str, *, create_parents: bool = False) -> Path:
    """从调用方指定的绝对根目录逐段校验路径，必要时创建普通父目录。"""
    parts = _parts(raw)
    if not root.is_absolute():
        raise ValueError("文件工具根目录必须是绝对路径。")
    current = Path(root.anchor)
    for part in (*root.parts[1:], *parts[:-1]):
        current = current / part
        if not _check_entry(current, directory=True) and create_parents:
            current.mkdir(exist_ok=True)
            _check_entry(current, directory=True)
    target = current / parts[-1]
    _check_entry(target, directory=False)
    return target


def _file_lock_for(root: Path, raw: str) -> asyncio.Lock:
    """按标准化路径共享仍在使用的进程内锁，不永久保留历史路径。"""
    path = target(root, raw)
    key = os.path.normcase(str(path.resolve()))
    lock = _file_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _file_locks[key] = lock
    return lock


def read_text(target: Path) -> str:
    """在文件大小上限内读取原始 UTF-8 文本，不变换换行。"""
    try:
        with target.open("rb") as source:
            content = source.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError as error:
        raise ToolError("文件不存在。") from error
    if len(content) > MAX_FILE_BYTES:
        raise ToolError("文件超出 8 MiB 的处理上限。")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ToolError("文件不是有效的 UTF-8 文本。") from error


def replace_text(root: Path, path: str, content: str, *, create_parents: bool) -> None:
    """先写完整的同目录临时文件，再替换目标；失败时不直接覆盖。"""
    payload = content.encode("utf-8")
    if len(payload) > MAX_FILE_BYTES:
        raise ToolError("写入内容超出 8 MiB 的处理上限。")
    destination = target(root, path, create_parents=create_parents)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=destination.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            output.write(payload)
        target(root, path)
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@asynccontextmanager
async def file_lock(
    root: Path, path: str, signal: StopSignal | None
) -> AsyncIterator[None]:
    """等待共享文件锁时可停止；通过检查点后持锁直到操作收尾。"""
    if signal is not None and signal.is_set():
        raise ToolError(INTERRUPTED)
    lock = _file_lock_for(root, path)
    if signal is None:
        async with lock:
            yield
        return

    acquire = asyncio.create_task(lock.acquire())
    stopped = asyncio.create_task(signal.wait())
    try:
        await asyncio.wait((acquire, stopped), return_when=asyncio.FIRST_COMPLETED)
        if signal.is_set():
            raise ToolError(INTERRUPTED)
        acquire.result()
        yield
    finally:
        for task in (acquire, stopped):
            if not task.done():
                task.cancel()
        await asyncio.gather(acquire, stopped, return_exceptions=True)
        if not acquire.cancelled() and acquire.exception() is None and acquire.result():
            lock.release()
