"""提供评估子系统共用的原子文件写入、安全目录清理、哈希计算与 SQLite 快照备份工具。"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4


def collect_git_info(cwd: Path | None = None) -> tuple[str, bool]:
    """采集当前仓库的 12 位短 git_sha 与工作区脏状态。"""
    work_dir = cwd or Path.cwd()
    try:
        sha_proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=work_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        git_sha = sha_proc.stdout.strip() or "unknown"
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=work_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        git_dirty = bool(status_proc.stdout.strip())
        return git_sha, git_dirty
    except (OSError, subprocess.CalledProcessError):
        return "unknown", False


def atomic_write_text(path: Path, content: str) -> None:
    """以 UTF-8 先写入同目录并发安全临时文件，再通过 os.replace 原子替换目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid4().hex[:8]}.tmp"
    )
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def remove_tree(
    path: Path, *, max_attempts: int = 5, retry_delay_s: float = 0.1
) -> None:
    """尽力删除目录树，并在 Windows 句柄短暂释放延迟时按线性退避有限重试。"""
    if not path.exists():
        return
    last_error: OSError | None = None
    for attempt in range(max(1, max_attempts)):
        try:
            shutil.rmtree(path)
            return
        except OSError as exc:
            last_error = exc
            if attempt < max_attempts - 1:
                time.sleep(retry_delay_s * (attempt + 1))
    if last_error is not None:
        raise last_error


def sha256_file(path: Path) -> str:
    """以流式分块读取文件并计算小写十六进制 SHA-256 摘要。"""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _unlink_sqlite_sidecars(db_path: Path) -> None:
    """清理目标 SQLite 路径可能遗留的 -wal、-shm 与 -journal 伴生文件。"""
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def backup_sqlite_snapshot(src_db: Path, dst_db: Path) -> None:
    """使用 sqlite3.Connection.backup 生成无 -wal/-shm 伴生文件的独立单文件快照。"""
    if not src_db.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {src_db}")
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    dst_db.unlink(missing_ok=True)
    _unlink_sqlite_sidecars(dst_db)

    with (
        closing(sqlite3.connect(src_db)) as src_conn,
        closing(sqlite3.connect(dst_db)) as dst_conn,
    ):
        src_conn.execute("PRAGMA busy_timeout = 5000")
        dst_conn.execute("PRAGMA busy_timeout = 5000")
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode = DELETE")
        dst_conn.commit()
    _unlink_sqlite_sidecars(dst_db)
