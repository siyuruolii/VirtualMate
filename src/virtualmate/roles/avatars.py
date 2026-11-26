"""管理角色头像文件的 Base64 解码、格式校验、原子落盘与安全清理。"""

import base64
import binascii
import os
import re
import struct
from pathlib import Path
from uuid import uuid4

MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_BASE64_CHARS = 4_000_000
MAX_PNG_DIMENSION = 8192
AVATAR_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp)\Z")


def _sniff_image_extension(data: bytes) -> str:
    """根据图片魔数与基础结构嗅探真实格式，拒绝非 PNG/JPG/WebP 或异常图像。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) >= 24 and data[12:16] == b"IHDR":
            width, height = struct.unpack(">II", data[16:24])
            if 1 <= width <= MAX_PNG_DIMENSION and 1 <= height <= MAX_PNG_DIMENSION:
                return "png"
    elif len(data) >= 16 and data[:3] == b"\xff\xd8\xff" and 0xC0 <= data[3] <= 0xFE:
        return "jpg"
    elif (
        len(data) >= 16
        and data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
        and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
    ):
        return "webp"
    raise ValueError("仅支持 PNG、JPG 或 WebP 格式的头像图片。")


class AvatarStore:
    """将角色头像安全保存在本机托管目录，并负责严格校验与孤儿回收。"""

    def __init__(self, avatars_dir: Path) -> None:
        """绑定本机头像托管目录路径。"""
        self.avatars_dir = avatars_dir

    def save_base64(self, encoded: str) -> str:
        """校验 Base64 头像数据并原子写入托管目录，返回新生成的托管文件名。"""
        if len(encoded) > MAX_BASE64_CHARS:
            raise ValueError("头像图片不能超过 2 MB。")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("头像图片数据无效。") from exc

        if len(data) == 0:
            raise ValueError("头像图片数据无效。")
        if len(data) > MAX_AVATAR_BYTES:
            raise ValueError("头像图片不能超过 2 MB。")

        ext = _sniff_image_extension(data)

        if self.avatars_dir.is_symlink():
            raise ValueError("头像存储目录无效。")
        self.avatars_dir.mkdir(parents=True, exist_ok=True)
        if self.avatars_dir.is_symlink():
            raise ValueError("头像存储目录无效。")

        filename = f"{uuid4().hex}.{ext}"
        target_path = self.avatars_dir / filename
        tmp_path = self.avatars_dir / f"{uuid4().hex}.tmp"
        try:
            with tmp_path.open("wb") as handle:
                handle.write(data)
                handle.flush()
            os.replace(tmp_path, target_path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return filename

    def _resolve_managed_path(self, filename: str) -> Path:
        """校验托管文件名格式与路径边界，拒绝路径穿越与符号链接。"""
        if AVATAR_FILENAME_RE.fullmatch(filename) is None:
            raise ValueError("无效的头像文件名。")
        if self.avatars_dir.is_symlink():
            raise ValueError("无效的头像文件名。")
        target = self.avatars_dir / filename
        if target.is_symlink():
            raise ValueError("无效的头像文件名。")
        if target.resolve().parent != self.avatars_dir.resolve():
            raise ValueError("无效的头像文件名。")
        return target

    def delete_best_effort(self, filename: str | None) -> bool:
        """尽力删除已托管的头像文件；非法文件名直接抛错，瞬时 IO 失败返回 False。"""
        if filename is None:
            return False
        target = self._resolve_managed_path(filename)
        if not target.exists():
            return False
        try:
            target.unlink()
        except (FileNotFoundError, PermissionError, OSError):
            return False
        return True

    def prune_orphans(self, active_filenames: set[str]) -> int:
        """非递归扫描托管目录一级文件，清理未被数据库引用的托管头像并返回删除数量。"""
        if not self.avatars_dir.exists() or self.avatars_dir.is_symlink():
            return 0
        if not self.avatars_dir.is_dir():
            return 0
        deleted = 0
        for entry in self.avatars_dir.iterdir():
            if entry.is_symlink() or entry.is_dir():
                continue
            if AVATAR_FILENAME_RE.fullmatch(entry.name) is None:
                continue
            if entry.name in active_filenames:
                continue
            try:
                entry.unlink()
            except OSError:
                continue
            deleted += 1
        return deleted
