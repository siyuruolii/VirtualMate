"""提供文件工具共用的路径检查、文本替换和进程级文件锁。"""

import asyncio
import fnmatch
import os
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from uuid import uuid4
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field

from ..permission.path_guard import (
    TRASH_DIR_NAME,
    check_workspace_path,
    is_sensitive_path,
)
from ..tool import INTERRUPTED, StopSignal, ToolError

MAX_FILE_BYTES = 8 * 1024 * 1024
_file_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


class PathInput(BaseModel):
    """限制工具参数为声明的严格类型及工作区相对路径字符串。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, description="工作区相对文件路径。")


def _parts(raw: str, *, allow_dot: bool = False) -> tuple[str, ...]:
    """校验工作区相对路径、敏感路径清单与恢复区拦截规则，返回规范路径段。"""
    normalized, path_error = check_workspace_path(raw, allow_dot=allow_dot)
    if path_error is not None or normalized is None:
        raise ToolError(path_error or "请提供工作区内的相对文件路径。")
    if normalized == ".":
        return ()
    return tuple(normalized.split("/"))


def is_link_or_reparse(entry: os.stat_result) -> bool:
    """判断 stat 结果是否对应符号链接或 Windows 重解析点。"""
    attributes = getattr(entry, "st_file_attributes", 0)
    return bool(
        stat.S_ISLNK(entry.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _check_entry(path: Path, *, directory: bool) -> bool:
    """检查已有路径项，不跟随链接、目录联接或其他重解析点。"""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    if is_link_or_reparse(entry):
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
    destination = current / parts[-1]
    _check_entry(destination, directory=False)
    return destination


def resolve_workspace_entry(
    root: Path, raw: str, *, allow_dot: bool = False
) -> tuple[str, Path]:
    """逐段校验工作区起始目录或文件路径，拒绝符号链接、重解析点与敏感路径。"""
    normalized, path_error = check_workspace_path(raw, allow_dot=allow_dot)
    if path_error is not None or normalized is None:
        raise ToolError(path_error or "请提供工作区内的有效相对路径。")
    if not root.is_absolute():
        raise ValueError("文件工具根目录必须是绝对路径。")
    parts = () if normalized == "." else tuple(normalized.split("/"))
    current = Path(root.anchor)
    for part in root.parts[1:]:
        current = current / part
        if not _check_entry(current, directory=True):
            raise ToolError("工作区目录不存在。")
    for part in parts[:-1]:
        current = current / part
        if not _check_entry(current, directory=True):
            raise ToolError("目标路径不存在。")
    if not parts:
        return ".", current
    resolved = current / parts[-1]
    try:
        entry = resolved.lstat()
    except FileNotFoundError as error:
        raise ToolError("目标路径不存在。") from error
    if is_link_or_reparse(entry):
        raise ToolError("工作区路径不能经过链接或重解析点。")
    if not (
        stat.S_ISDIR(entry.st_mode)
        or (stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1)
    ):
        raise ToolError("只允许访问工作区内的常规文件或目录。")
    return normalized, resolved


def iter_workspace_files(
    start_rel: str,
    start_dir: Path,
    stop: StopSignal | None = None,
    *,
    check_interval: int = 64,
) -> Iterator[tuple[str, Path, os.stat_result]]:
    """按字典序深度遍历工作区常规文件，静默跳过链接、重解析点、硬链接、敏感路径与恢复区。"""
    visited = 0

    def walk(
        rel_dir: str, directory: Path
    ) -> Iterator[tuple[str, Path, os.stat_result]]:
        """递归扫描单个目录并按全路径字典序产出合法常规文件。"""
        nonlocal visited
        children: list[tuple[str, bool, str, Path, os.stat_result]] = []
        try:
            with os.scandir(directory) as scanner:
                for dir_entry in scanner:
                    visited += 1
                    if (
                        stop is not None
                        and visited % check_interval == 0
                        and stop.is_set()
                    ):
                        raise ToolError(INTERRUPTED)
                    try:
                        entry_stat = os.lstat(dir_entry.path)
                    except OSError:
                        continue
                    if is_link_or_reparse(entry_stat):
                        continue
                    rel_posix = (
                        dir_entry.name
                        if rel_dir == "."
                        else f"{rel_dir}/{dir_entry.name}"
                    )
                    if is_sensitive_path(rel_posix):
                        continue
                    if stat.S_ISDIR(entry_stat.st_mode):
                        children.append(
                            (
                                f"{dir_entry.name}/",
                                True,
                                rel_posix,
                                Path(dir_entry.path),
                                entry_stat,
                            )
                        )
                    elif stat.S_ISREG(entry_stat.st_mode) and entry_stat.st_nlink == 1:
                        children.append(
                            (
                                dir_entry.name,
                                False,
                                rel_posix,
                                Path(dir_entry.path),
                                entry_stat,
                            )
                        )
        except OSError:
            return

        children.sort(key=lambda item: item[0])
        for _, is_dir, rel_posix, child_path, child_stat in children:
            if stop is not None and stop.is_set():
                raise ToolError(INTERRUPTED)
            if is_dir:
                yield from walk(rel_posix, child_path)
            else:
                yield rel_posix, child_path, child_stat

    if stop is not None and stop.is_set():
        raise ToolError(INTERRUPTED)
    yield from walk(start_rel, start_dir)


def delete_regular_file(root: Path, raw_path: str) -> tuple[str, str]:
    """在持有文件锁前提下复核常规非敏感文件并原子移入 .virtualmate_trash/ 恢复区。"""
    normalized, path_error = check_workspace_path(raw_path, allow_dot=False)
    if path_error is not None or normalized is None:
        raise ToolError(path_error or "请提供工作区内的相对文件路径。")
    source = target(root, normalized, create_parents=False)
    try:
        entry = source.lstat()
    except FileNotFoundError as error:
        raise ToolError("目标文件不存在。") from error
    if is_link_or_reparse(entry):
        raise ToolError("工作区路径不能经过链接或重解析点。")
    if stat.S_ISDIR(entry.st_mode):
        raise ToolError("不支持删除目录，仅允许删除工作区内的单个常规文件。")
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ToolError("只允许删除工作区内没有硬链接的常规文件。")

    trash_dir = root / TRASH_DIR_NAME
    if not _check_entry(trash_dir, directory=True):
        trash_dir.mkdir(exist_ok=True)
        if not _check_entry(trash_dir, directory=True):
            raise ToolError("工作区恢复区目录无效。")

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    short_id = uuid4().hex[:8]
    trash_name = f"{stamp}_{short_id}_{source.name}"
    trash_dest = trash_dir / trash_name

    # 在原子替换前最后一次复核源路径，缩窄 TOCTOU 窗口。
    verified_source = target(root, normalized, create_parents=False)
    os.replace(verified_source, trash_dest)
    return normalized, f"{TRASH_DIR_NAME}/{trash_name}"


def match_workspace_glob(rel_posix: str, start_rel: str, pattern: str) -> bool:
    """按文件名或相对路径 glob 模式匹配工作区文件路径。"""
    normalized = pattern.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized:
        return False
    if normalized == "*":
        return True
    if "/" not in normalized:
        filename = rel_posix.rsplit("/", 1)[-1]
        return fnmatch.fnmatchcase(filename, normalized)
    if start_rel == ".":
        rel_to_start = rel_posix
    elif rel_posix == start_rel:
        rel_to_start = rel_posix.rsplit("/", 1)[-1]
    elif rel_posix.startswith(f"{start_rel}/"):
        rel_to_start = rel_posix[len(start_rel) + 1 :]
    else:
        rel_to_start = rel_posix
    return PurePosixPath(rel_to_start).full_match(normalized)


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
