"""管理角色本机默认托管工作区目录（<data_dir>/workspaces/<role_id>/）的创建、校验与安全清理。"""

import ntpath
import os
import shutil
import stat
from pathlib import Path


def _is_link_or_reparse(entry: os.stat_result) -> bool:
    """判断 lstat 结果是否对应符号链接或 Windows 重解析点。"""
    attributes = getattr(entry, "st_file_attributes", 0)
    return bool(
        stat.S_ISLNK(entry.st_mode) or (attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def _validate_role_id(role_id: str) -> str:
    """严格校验角色标识为单个安全路径段，拒绝路径分隔符、跳转段与系统保留名。"""
    if (
        not isinstance(role_id, str)
        or not role_id
        or role_id.strip() != role_id
        or "\0" in role_id
        or "/" in role_id
        or "\\" in role_id
        or ":" in role_id
        or role_id in (".", "..")
        or ntpath.isreserved(role_id)
        or role_id.endswith((".", " "))
        or len(Path(role_id).parts) != 1
    ):
        raise ValueError("无效的角色工作区标识。")
    return role_id


class WorkspaceStore:
    """在本机托管工作区根目录下按 role_id 管理默认角色工作区目录。"""

    def __init__(self, root: Path) -> None:
        """绑定角色默认托管工作区的根目录路径。"""
        self.root = root

    def default_dir(self, role_id: str) -> Path:
        """校验 role_id 为单段安全标识并返回对应的默认托管工作区路径。"""
        valid_id = _validate_role_id(role_id)
        return self.root / valid_id

    def ensure_default(self, role_id: str) -> Path:
        """确保 <root>/<role_id> 存在且为普通目录，拒绝符号链接或重解析点。"""
        target = self.default_dir(role_id)

        try:
            root_stat = self.root.lstat()
        except FileNotFoundError:
            self.root.mkdir(parents=True, exist_ok=True)
            root_stat = self.root.lstat()
        if _is_link_or_reparse(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
            raise ValueError("托管工作区根目录无效。")

        try:
            target_stat = target.lstat()
        except FileNotFoundError:
            target.mkdir(exist_ok=True)
            target_stat = target.lstat()
        if _is_link_or_reparse(target_stat):
            raise ValueError("角色默认工作区不能是符号链接或重解析点。")
        if not stat.S_ISDIR(target_stat.st_mode):
            raise ValueError("角色默认工作区路径必须是目录。")

        resolved_root = self.root.resolve(strict=True)
        resolved_target = target.resolve(strict=True)
        if resolved_target.parent != resolved_root:
            raise ValueError("角色默认工作区越界。")
        return target

    def delete_managed_best_effort(self, role_id: str) -> None:
        """尽力仅清理 <root>/<role_id> 托管默认目录；绝不跟随链接或触碰自定义外部目录。"""
        target = self.default_dir(role_id)
        try:
            root_stat = self.root.lstat()
        except OSError:
            return
        if _is_link_or_reparse(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
            return
        try:
            target_stat = target.lstat()
        except OSError:
            return
        if _is_link_or_reparse(target_stat) or not stat.S_ISDIR(target_stat.st_mode):
            return
        try:
            resolved_root = self.root.resolve(strict=True)
            resolved_target = target.resolve(strict=True)
        except (OSError, RuntimeError):
            return
        if resolved_target.parent != resolved_root:
            return
        shutil.rmtree(target, ignore_errors=True)
