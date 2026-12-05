"""提供文件工具共用的路径检查、文本替换和进程级文件锁。"""

import asyncio
import errno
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
    resolve_fs_path,
)
from ..tool import INTERRUPTED, StopSignal, ToolError, TransientToolError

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


def _is_transient_file_lock(exc: OSError) -> bool:
    """判断系统文件异常是否属于提交前的瞬时锁或共享冲突。"""
    winerror = getattr(exc, "winerror", None)
    return winerror in (32, 33) or exc.errno in (errno.EBUSY, errno.EAGAIN)


def _translate_os_error(exc: OSError, rel_path: str | None = None) -> ToolError:
    """将文件系统 OSError 转为不含绝对宿主路径的中文 ToolError 或 TransientToolError。"""
    label = f" {rel_path}" if rel_path else ""
    if _is_transient_file_lock(exc):
        return TransientToolError(
            f"目标文件{label} 暂时被其他程序占用或锁定，请稍后重试。",
            side_effect_state="not_committed",
        )
    if exc.errno == errno.ENOSPC:
        return ToolError(f"磁盘空间不足，无法写入{label}。")
    if isinstance(exc, IsADirectoryError) or exc.errno == errno.EISDIR:
        return ToolError(f"目标路径{label} 是目录，仅支持常规文件。")
    if isinstance(exc, NotADirectoryError) or exc.errno == errno.ENOTDIR:
        return ToolError(f"目标路径{label} 的父目录无效。")
    if exc.errno == errno.ENAMETOOLONG:
        return ToolError(f"文件路径过长，无法操作{label}。")
    if isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM):
        return ToolError(f"没有权限访问或修改{label}。")
    if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
        return ToolError(f"目标路径{label} 不存在。")
    return ToolError(f"文件操作{label} 失败。")


def _cleanup_temp_file(temporary: Path | None) -> None:
    """安全清理尚未替换的同目录临时文件。"""
    if temporary is None:
        return
    try:
        temporary.unlink(missing_ok=True)
    except OSError:
        pass


def _check_entry(path: Path, *, directory: bool, rel_path: str | None = None) -> bool:
    """检查已有路径项，不跟随链接、目录联接或其他重解析点。"""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise _translate_os_error(error, rel_path) from error
    if is_link_or_reparse(entry):
        raise ToolError("工作区路径不能经过链接或重解析点。")
    if directory:
        if not stat.S_ISDIR(entry.st_mode):
            raise ToolError("文件路径中的父目录无效。")
    elif not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ToolError("只允许访问工作区内没有硬链接的常规文件。")
    return True


def _strict_workspace_target(
    root: Path, raw: str, *, create_parents: bool = False
) -> Path:
    """从工作区根目录逐段 lstat 校验常规文件，拒绝符号链接、重解析点与硬链接（供软删除专用）。"""
    parts = _parts(raw)
    if not root.is_absolute():
        raise ValueError("文件工具根目录必须是绝对路径。")
    rel_posix = "/".join(parts)
    current = Path(root.anchor)
    for part in (*root.parts[1:], *parts[:-1]):
        current = current / part
        if (
            not _check_entry(current, directory=True, rel_path=rel_posix)
            and create_parents
        ):
            try:
                current.mkdir(exist_ok=True)
            except OSError as error:
                raise _translate_os_error(error, rel_posix) from error
            _check_entry(current, directory=True, rel_path=rel_posix)
    destination = current / parts[-1]
    _check_entry(destination, directory=False, rel_path=rel_posix)
    return destination


def target(root: Path | None, raw: str, *, create_parents: bool = False) -> Path:
    """解析目标常规文件路径（支持工作区相对、绝对与 ~ 路径并双检敏感清单），必要时创建父目录。"""
    if root is not None and not root.is_absolute():
        raise ValueError("文件工具根目录必须是绝对路径。")
    resolved, path_error = resolve_fs_path(raw, root, allow_dot=False)
    if path_error is not None or resolved is None:
        raise ToolError(path_error or "文件路径无效。")
    if create_parents:
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise _translate_os_error(error, raw) from error
    try:
        entry = resolved.stat()
    except FileNotFoundError:
        return resolved
    except OSError as error:
        raise _translate_os_error(error, raw) from error
    if stat.S_ISDIR(entry.st_mode):
        raise ToolError("目标路径是目录，仅支持常规文件。")
    if not stat.S_ISREG(entry.st_mode):
        raise ToolError("只允许访问常规文件。")
    return resolved


def resolve_existing_file(root: Path | None, raw: str) -> Path:
    """解析并校验已存在的常规文件路径（支持工作区相对、绝对与 ~ 路径并双检敏感清单）。"""
    resolved = target(root, raw, create_parents=False)
    try:
        entry = resolved.stat()
    except OSError as error:
        raise _translate_os_error(error, raw) from error
    if stat.S_ISDIR(entry.st_mode):
        raise ToolError("目标路径是目录，仅支持常规文件。")
    if not stat.S_ISREG(entry.st_mode):
        raise ToolError("只允许访问常规文件。")
    return resolved


def resolve_workspace_entry(
    root: Path | None, raw: str, *, allow_dot: bool = False
) -> tuple[str, Path]:
    """解析目录或常规文件入口路径（允许普通符号链接，双检敏感路径清单）。"""
    if root is not None and not root.is_absolute():
        raise ValueError("文件工具根目录必须是绝对路径。")
    resolved, path_error = resolve_fs_path(raw, root, allow_dot=allow_dot)
    if path_error is not None or resolved is None:
        raise ToolError(path_error or "文件路径无效。")
    try:
        entry = resolved.stat()
    except FileNotFoundError as error:
        raise ToolError("目标路径不存在。") from error
    except OSError as error:
        raise _translate_os_error(error, raw) from error
    if not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode)):
        raise ToolError("只允许访问常规文件或目录。")

    posix = resolved.as_posix()
    label = (
        posix
        if posix == "/" or (len(posix) == 3 and posix.endswith(":/"))
        else posix.rstrip("/")
    )
    if root is not None:
        try:
            resolved_root = root.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved_root = None
        if resolved_root is not None:
            if resolved == resolved_root:
                label = "."
            elif resolved.is_relative_to(resolved_root):
                label = resolved.relative_to(resolved_root).as_posix()
    return label, resolved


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
    source = _strict_workspace_target(root, normalized, create_parents=False)
    try:
        entry = source.lstat()
    except FileNotFoundError as error:
        raise ToolError("目标文件不存在。") from error
    except OSError as error:
        raise _translate_os_error(error, normalized) from error
    if is_link_or_reparse(entry):
        raise ToolError("工作区路径不能经过链接或重解析点。")
    if stat.S_ISDIR(entry.st_mode):
        raise ToolError("不支持删除目录，仅允许删除工作区内的单个常规文件。")
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ToolError("只允许删除工作区内没有硬链接的常规文件。")

    trash_dir = root / TRASH_DIR_NAME
    if not _check_entry(trash_dir, directory=True, rel_path=TRASH_DIR_NAME):
        try:
            trash_dir.mkdir(exist_ok=True)
        except OSError as error:
            raise _translate_os_error(error, TRASH_DIR_NAME) from error
        if not _check_entry(trash_dir, directory=True, rel_path=TRASH_DIR_NAME):
            raise ToolError("工作区恢复区目录无效。")

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    short_id = uuid4().hex[:8]
    trash_name = f"{stamp}_{short_id}_{source.name}"
    trash_dest = trash_dir / trash_name

    # 在原子替换前最后一次复核源路径，缩窄 TOCTOU 窗口。
    verified_source = _strict_workspace_target(root, normalized, create_parents=False)
    try:
        os.replace(verified_source, trash_dest)
    except OSError as error:
        raise _translate_os_error(error, normalized) from error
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
    elif start_rel == "":
        rel_to_start = rel_posix.lstrip("/")
    elif rel_posix == start_rel:
        rel_to_start = rel_posix.rsplit("/", 1)[-1]
    else:
        prefix = start_rel if start_rel.endswith("/") else f"{start_rel}/"
        if rel_posix.startswith(prefix):
            rel_to_start = rel_posix[len(prefix) :]
        else:
            rel_to_start = rel_posix
    return PurePosixPath(rel_to_start).full_match(normalized)


def _file_lock_for(root: Path | None, raw: str) -> asyncio.Lock:
    """按标准化路径共享仍在使用的进程内锁，不永久保留历史路径。"""
    path = target(root, raw)
    key = os.path.normcase(str(path.resolve()))
    lock = _file_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _file_locks[key] = lock
    return lock


def truncate_utf8_by_bytes(text: str, max_bytes: int, *, min_chars: int = 0) -> str:
    """在不超过 UTF-8 字节上限的前提下按字符边界截断文本。"""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    lo, hi = 1, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid]
        if len(candidate.encode("utf-8")) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    if not best and min_chars > 0 and text:
        return text[:min_chars]
    return best


def read_text(target: Path, *, rel_path: str | None = None) -> str:
    """在文件大小上限内读取原始 UTF-8 文本，不变换换行。"""
    try:
        with target.open("rb") as source:
            content = source.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError as error:
        raise ToolError("文件不存在。") from error
    except OSError as error:
        raise _translate_os_error(error, rel_path) from error
    if len(content) > MAX_FILE_BYTES:
        raise ToolError("文件超出 8 MiB 的处理上限。")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ToolError("文件不是有效的 UTF-8 文本。") from error


def replace_text(
    root: Path | None, path: str, content: str, *, create_parents: bool
) -> None:
    """先写完整的同目录临时文件，再替换目标；失败时不直接覆盖。"""
    payload = content.encode("utf-8")
    if len(payload) > MAX_FILE_BYTES:
        raise ToolError("写入内容超出 8 MiB 的处理上限。")
    destination = target(root, path, create_parents=create_parents)
    temporary: Path | None = None
    try:
        try:
            with NamedTemporaryFile(
                mode="wb", dir=destination.parent, delete=False
            ) as output:
                temporary = Path(output.name)
                output.write(payload)
            target(root, path)
            temporary.replace(destination)
        except OSError as error:
            _cleanup_temp_file(temporary)
            temporary = None
            raise _translate_os_error(error, path) from error
    finally:
        _cleanup_temp_file(temporary)


@asynccontextmanager
async def file_lock(
    root: Path | None, path: str, signal: StopSignal | None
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
