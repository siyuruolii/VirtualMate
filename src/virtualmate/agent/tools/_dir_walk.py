"""提供受控目录单层列举、广度优先文件遍历、敏感路径过滤与展示路径格式化辅助函数。"""

import os
import stat
from collections import deque
from collections.abc import Iterator
from pathlib import Path

from ..permission.path_guard import resolve_fs_path
from ..tool import INTERRUPTED, StopSignal, ToolError
from ._file_io import is_link_or_reparse

DEFAULT_IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}
)


def format_display_path(resolved: Path, workspace_root: Path | None) -> str:
    """将已解析路径格式化为工作区相对 POSIX 路径（区内）或干净的绝对 POSIX 路径（区外）。"""
    if workspace_root is not None:
        try:
            resolved_root = workspace_root.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved_root = None
        if resolved_root is not None:
            if resolved == resolved_root:
                return "."
            if resolved.is_relative_to(resolved_root):
                return resolved.relative_to(resolved_root).as_posix()
    posix = resolved.as_posix()
    if posix == "/" or (len(posix) == 3 and posix.endswith(":/")):
        return posix
    return posix.rstrip("/")


def _join_display_path(parent_label: str, name: str) -> str:
    """在当前目录展示前缀后安全拼接子条目名称，避免出现多余或双斜杠。"""
    if parent_label == ".":
        return name
    if parent_label == "/":
        return f"/{name}"
    return f"{parent_label.rstrip('/')}/{name}"


def _is_entry_blocked(entry_path: Path, workspace_root: Path | None) -> bool:
    """使用 resolve_fs_path 对词法与真实解析路径双重校验敏感凭据、恢复区与非法段。"""
    resolved, error = resolve_fs_path(str(entry_path), workspace_root, allow_dot=False)
    return error is not None or resolved is None


def _check_stop(stop: StopSignal | None) -> None:
    """在收到停止信号时立即抛出 ToolError(INTERRUPTED)。"""
    if stop is not None and stop.is_set():
        raise ToolError(INTERRUPTED)


def iter_bfs_files(
    start_label: str,
    start_dir: Path,
    workspace_root: Path | None,
    *,
    include_ignored: bool = False,
    stop: StopSignal | None = None,
    check_interval: int = 64,
) -> Iterator[tuple[str, Path, os.stat_result]]:
    """按广度优先顺序与目录内字典序遍历常规文件，跳过敏感路径、链接循环与默认噪声目录。"""
    _check_stop(stop)
    visited = 0
    queue: deque[tuple[str, Path]] = deque(((start_label, start_dir),))

    while queue:
        _check_stop(stop)
        cur_label, cur_dir = queue.popleft()
        child_files: list[tuple[str, str, Path, os.stat_result]] = []
        child_dirs: list[tuple[str, str, Path]] = []

        try:
            with os.scandir(cur_dir) as scanner:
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

                    name = dir_entry.name
                    child_path = Path(dir_entry.path)
                    if is_link_or_reparse(entry_stat):
                        try:
                            target_stat = os.stat(dir_entry.path)
                        except OSError:
                            continue
                        if stat.S_ISDIR(target_stat.st_mode):
                            continue
                        if not stat.S_ISREG(target_stat.st_mode):
                            continue
                        if _is_entry_blocked(child_path, workspace_root):
                            continue
                        child_files.append(
                            (
                                name,
                                _join_display_path(cur_label, name),
                                child_path,
                                target_stat,
                            )
                        )
                        continue

                    if stat.S_ISDIR(entry_stat.st_mode):
                        if not include_ignored and name in DEFAULT_IGNORED_DIRS:
                            continue
                        if _is_entry_blocked(child_path, workspace_root):
                            continue
                        child_dirs.append(
                            (name, _join_display_path(cur_label, name), child_path)
                        )
                    elif stat.S_ISREG(entry_stat.st_mode):
                        if _is_entry_blocked(child_path, workspace_root):
                            continue
                        child_files.append(
                            (
                                name,
                                _join_display_path(cur_label, name),
                                child_path,
                                entry_stat,
                            )
                        )
        except OSError:
            continue

        child_files.sort(key=lambda item: item[0])
        for _, display_path, file_path, file_stat in child_files:
            _check_stop(stop)
            yield display_path, file_path, file_stat

        child_dirs.sort(key=lambda item: item[0])
        for _, dir_label, dir_path in child_dirs:
            queue.append((dir_label, dir_path))


def list_dir_entries(
    start_dir: Path,
    workspace_root: Path | None,
    *,
    max_entries: int = 200,
    stop: StopSignal | None = None,
    check_interval: int = 64,
) -> tuple[tuple[str, ...], bool, int]:
    """单层列举目录直属子项（目录优先并带 '/'，明确标注符号链接），隐藏敏感路径与恢复区。"""
    _check_stop(stop)
    collected: list[tuple[int, str, str]] = []
    visited = 0

    try:
        with os.scandir(start_dir) as scanner:
            for dir_entry in scanner:
                visited += 1
                if stop is not None and visited % check_interval == 0 and stop.is_set():
                    raise ToolError(INTERRUPTED)
                try:
                    entry_stat = os.lstat(dir_entry.path)
                except OSError:
                    continue

                child_path = Path(dir_entry.path)
                if _is_entry_blocked(child_path, workspace_root):
                    continue

                name = dir_entry.name
                if is_link_or_reparse(entry_stat):
                    is_dir = False
                    try:
                        target_stat = os.stat(dir_entry.path)
                        is_dir = stat.S_ISDIR(target_stat.st_mode)
                    except OSError:
                        is_dir = False
                    label = f"{name}/ (symlink)" if is_dir else f"{name} (symlink)"
                    collected.append((0 if is_dir else 1, name, label))
                elif stat.S_ISDIR(entry_stat.st_mode):
                    collected.append((0, name, f"{name}/"))
                else:
                    collected.append((1, name, name))
    except OSError as error:
        raise ToolError("无法读取目标目录。") from error

    _check_stop(stop)
    collected.sort(key=lambda item: (item[0], item[1]))
    total_count = len(collected)
    truncated = total_count > max_entries
    entries = tuple(label for _, _, label in collected[:max_entries])
    return entries, truncated, total_count
