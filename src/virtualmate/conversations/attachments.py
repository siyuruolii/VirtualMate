"""管理用户聊天图片附件的 Base64 解码、安全校验、EXIF/首帧/缩放压缩、原子落盘与孤儿清理。"""

from __future__ import annotations

import base64
import binascii
import io
import os
import warnings
from pathlib import Path
from typing import Literal
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError

from virtualmate.messages import ATTACHMENT_FILENAME_RE, ImageAttachment, ImageContent

type AttachmentMimeType = Literal["image/png", "image/jpeg", "image/webp", "image/gif"]

MAX_RAW_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENT_BASE64_CHARS = ((MAX_RAW_ATTACHMENT_BYTES + 2) // 3) * 4
MAX_ATTACHMENT_DIMENSION = 1568
MAX_ENCODED_ATTACHMENT_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_IMAGE_PIXELS = 50_000_000
_JPEG_QUALITY_LADDER: tuple[int, ...] = (85, 75, 65, 55, 45)
_EXIF_ORIENTATION_TAG = 0x0112
_EXIF_TRANSFORM_ORIENTATIONS = frozenset({2, 3, 4, 5, 6, 7, 8})

_MIME_TO_PILLOW_FORMAT: dict[AttachmentMimeType, str] = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
    "image/gif": "GIF",
}
_MIME_TO_EXTENSION: dict[AttachmentMimeType, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


def _detect_image_mime(head: bytes) -> AttachmentMimeType | None:
    """基于图片字节头魔数识别 PNG、JPEG、WebP 或 GIF 的规范 MIME 类型。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _effective_max_pixels() -> int:
    """返回当前生效的解压像素上限，兼容 Pillow Image.MAX_IMAGE_PIXELS。"""
    configured = Image.MAX_IMAGE_PIXELS
    if configured is None:
        return _DEFAULT_MAX_IMAGE_PIXELS
    return min(int(configured), _DEFAULT_MAX_IMAGE_PIXELS)


def _check_pixel_budget(width: int, height: int) -> None:
    """校验图片宽高与总像素数不超过解压炸弹防护阈值。"""
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸无效，无法处理。")
    if width * height > _effective_max_pixels():
        raise ValueError("图片像素尺寸过大（超出安全防护上限），拒绝处理。")


def _to_rgb_for_jpeg(image: Image.Image) -> Image.Image:
    """将调色板、灰度或带透明通道的图像安全转换为白底 RGB，供 JPEG 编码使用。"""
    if image.mode == "RGB":
        return image
    if image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _encode_progressive_jpeg(image: Image.Image) -> bytes:
    """按 85/75/65/55/45 质量阶梯执行渐进式 JPEG 压缩，确保体积不超过 2 MiB。"""
    rgb_image = _to_rgb_for_jpeg(image)
    for quality in _JPEG_QUALITY_LADDER:
        buf = io.BytesIO()
        rgb_image.save(
            buf, format="JPEG", quality=quality, optimize=True, progressive=True
        )
        payload = buf.getvalue()
        if len(payload) <= MAX_ENCODED_ATTACHMENT_BYTES:
            return payload
    raise ValueError("图片压缩后仍超出 2 MiB 大小限制，无法发送。")


def _encode_preserving_format_if_small(
    image: Image.Image, mime_type: AttachmentMimeType
) -> tuple[AttachmentMimeType, str, bytes] | None:
    """尝试按原格式或无损 PNG（针对动图首帧）编码，若体积在 2 MiB 内则返回结果。"""
    buf = io.BytesIO()
    if mime_type == "image/png":
        to_save = (
            image
            if image.mode in ("RGB", "RGBA", "L", "LA", "P", "1")
            else image.convert("RGBA")
        )
        to_save.save(buf, format="PNG", optimize=True)
        payload = buf.getvalue()
        return (
            ("image/png", "png", payload)
            if len(payload) <= MAX_ENCODED_ATTACHMENT_BYTES
            else None
        )
    if mime_type == "image/webp":
        to_save = image if image.mode in ("RGB", "RGBA") else image.convert("RGBA")
        to_save.save(buf, format="WEBP", quality=85)
        payload = buf.getvalue()
        return (
            ("image/webp", "webp", payload)
            if len(payload) <= MAX_ENCODED_ATTACHMENT_BYTES
            else None
        )
    if mime_type == "image/gif":
        to_save = (
            image if image.mode in ("RGB", "RGBA", "L", "P") else image.convert("RGBA")
        )
        to_save.save(buf, format="PNG", optimize=True)
        payload = buf.getvalue()
        return (
            ("image/png", "png", payload)
            if len(payload) <= MAX_ENCODED_ATTACHMENT_BYTES
            else None
        )
    return None


class AttachmentStore:
    """将用户聊天发送的图片安全托管于本机目录，负责校验、压缩落盘、读取与孤儿清理。"""

    def __init__(self, attachments_dir: Path) -> None:
        """绑定本机聊天图片附件托管目录路径。"""
        self.attachments_dir = attachments_dir

    def save_base64(self, encoded: str, *, label: str = "") -> ImageContent:
        """校验 Base64 图片数据，执行安全解码、EXIF/首帧/缩放/压缩并原子落盘，返回轻量 ImageContent。"""
        if not encoded or not encoded.strip():
            raise ValueError("图片附件数据无效。")
        if len(encoded) > MAX_ATTACHMENT_BASE64_CHARS:
            raise ValueError("图片文件大小不能超过 20 MiB。")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("图片附件数据无效。") from exc

        if len(data) == 0:
            raise ValueError("图片附件数据无效。")
        if len(data) > MAX_RAW_ATTACHMENT_BYTES:
            raise ValueError("图片文件大小不能超过 20 MiB。")

        mime_type = _detect_image_mime(data[:16])
        if mime_type is None:
            raise ValueError("仅支持 PNG、JPEG、WebP 或 GIF 格式的图片。")

        expected_format = _MIME_TO_PILLOW_FORMAT[mime_type]
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as opened:
                    if opened.format != expected_format:
                        raise ValueError(
                            "图片文件头与实际编码格式不一致，无法安全读取。"
                        )
                    raw_width, raw_height = opened.size
                    _check_pixel_budget(raw_width, raw_height)

                    is_animated = bool(getattr(opened, "is_animated", False)) or (
                        int(getattr(opened, "n_frames", 1)) > 1
                    )
                    exif_orientation = opened.getexif().get(_EXIF_ORIENTATION_TAG)
                    needs_exif_transpose = (
                        exif_orientation in _EXIF_TRANSFORM_ORIENTATIONS
                    )

                    if is_animated:
                        opened.seek(0)
                    opened.load()
                    working: Image.Image = opened.copy()
        except ValueError:
            raise
        except (
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
            UnidentifiedImageError,
            OSError,
            SyntaxError,
        ) as exc:
            raise ValueError(
                "图片文件损坏、格式异常或触发安全限制，无法处理。"
            ) from exc

        transformed = is_animated
        if needs_exif_transpose:
            transposed = ImageOps.exif_transpose(working)
            if transposed is not None:
                working = transposed
                transformed = True

        width, height = working.size
        _check_pixel_budget(width, height)

        max_dim = max(width, height)
        if max_dim > MAX_ATTACHMENT_DIMENSION:
            scale = MAX_ATTACHMENT_DIMENSION / max_dim
            new_width = min(MAX_ATTACHMENT_DIMENSION, max(1, round(width * scale)))
            new_height = min(MAX_ATTACHMENT_DIMENSION, max(1, round(height * scale)))
            working = working.resize((new_width, new_height), Image.Resampling.LANCZOS)
            width, height = working.size
            transformed = True

        final_mime: AttachmentMimeType
        ext: str
        final_bytes: bytes
        if not transformed and len(data) <= MAX_ENCODED_ATTACHMENT_BYTES:
            final_mime = mime_type
            ext = _MIME_TO_EXTENSION[mime_type]
            final_bytes = data
        else:
            preserved = _encode_preserving_format_if_small(working, mime_type)
            if preserved is not None:
                final_mime, ext, final_bytes = preserved
            else:
                final_mime = "image/jpeg"
                ext = "jpg"
                final_bytes = _encode_progressive_jpeg(working)

        if self.attachments_dir.is_symlink():
            raise ValueError("图片附件存储目录无效。")
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        if self.attachments_dir.is_symlink():
            raise ValueError("图片附件存储目录无效。")

        filename = f"{uuid4().hex}.{ext}"
        target_path = self.attachments_dir / filename
        tmp_path = self.attachments_dir / f"{uuid4().hex}.tmp"
        try:
            with tmp_path.open("wb") as handle:
                handle.write(final_bytes)
                handle.flush()
            os.replace(tmp_path, target_path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        return ImageContent(
            filename=filename,
            mime_type=final_mime,
            width=width,
            height=height,
            label=label,
        )

    def _resolve_managed_path(self, filename: str) -> Path:
        """校验托管附件文件名格式与路径边界，拒绝路径穿越与符号链接。"""
        if ATTACHMENT_FILENAME_RE.fullmatch(filename) is None:
            raise ValueError("无效的图片文件名。")
        if self.attachments_dir.is_symlink():
            raise ValueError("无效的图片文件名。")
        target = self.attachments_dir / filename
        if target.is_symlink():
            raise ValueError("无效的图片文件名。")
        if target.resolve().parent != self.attachments_dir.resolve():
            raise ValueError("无效的图片文件名。")
        return target

    def load_as_attachment(self, image: ImageContent) -> ImageAttachment | None:
        """安全读取托管图片文件并编码为内存瞬态 ImageAttachment；磁盘缺失或空文件返回 None。"""
        target = self._resolve_managed_path(image.filename)
        if not target.exists() or not target.is_file():
            return None
        try:
            raw = target.read_bytes()
        except (FileNotFoundError, OSError):
            return None
        if not raw:
            return None
        return ImageAttachment(
            mime_type=image.mime_type,
            data_base64=base64.b64encode(raw).decode("ascii"),
            width=image.width,
            height=image.height,
            label=image.label,
        )

    def delete_best_effort(self, filename: str | None) -> bool:
        """尽力删除已托管的图片附件文件；非法文件名直接抛错，瞬时 IO 失败返回 False。"""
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
        """非递归扫描托管目录一级文件，清理未被数据库引用的孤儿附件并返回删除数量。"""
        if not self.attachments_dir.exists() or self.attachments_dir.is_symlink():
            return 0
        if not self.attachments_dir.is_dir():
            return 0
        deleted = 0
        for entry in self.attachments_dir.iterdir():
            if entry.is_symlink() or entry.is_dir():
                continue
            if ATTACHMENT_FILENAME_RE.fullmatch(entry.name) is None:
                continue
            if entry.name in active_filenames:
                continue
            try:
                entry.unlink()
            except OSError:
                continue
            deleted += 1
        return deleted
