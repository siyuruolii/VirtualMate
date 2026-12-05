"""提供本地图片魔数识别、安全元信息探测、EXIF 校正、缩放与压缩编码辅助函数。"""

from __future__ import annotations

import base64
import io
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps, UnidentifiedImageError

from virtualmate.messages import ImageAttachment

from ..tool import ToolError

type ImageMimeType = Literal["image/png", "image/jpeg", "image/webp", "image/gif"]

MAX_RAW_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_DIMENSION = 1568
MAX_ENCODED_IMAGE_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_IMAGE_PIXELS = 50_000_000
_JPEG_QUALITY_LADDER: tuple[int, ...] = (85, 75, 65, 55, 45)
_EXIF_ORIENTATION_TAG = 0x0112
_EXIF_SWAP_DIMENSIONS_ORIENTATIONS = frozenset({5, 6, 7, 8})
_EXIF_TRANSFORM_ORIENTATIONS = frozenset({2, 3, 4, 5, 6, 7, 8})

_MIME_TO_PILLOW_FORMAT: dict[ImageMimeType, str] = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
    "image/gif": "GIF",
}


@dataclass(frozen=True)
class ImageProbeInfo:
    """描述未开启视觉能力时安全探测到的本地图片格式与视觉宽高元信息。"""

    mime_type: ImageMimeType
    width: int
    height: int
    total_bytes: int


@dataclass(frozen=True)
class EncodedImageResult:
    """封装完成安全缩放/压缩编码后的瞬态图片附件与是否发生重编码压缩的标记。"""

    attachment: ImageAttachment
    compressed: bool


def detect_image_mime(head: bytes) -> ImageMimeType | None:
    """基于文件头魔数识别 PNG、JPEG、WebP 或 GIF 的规范 MIME 类型，不匹配返回 None。"""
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
    """校验证件宽高与总像素数不超过解压炸弹防护阈值。"""
    if width <= 0 or height <= 0:
        raise ToolError("图片尺寸无效，无法读取。")
    if width * height > _effective_max_pixels():
        raise ToolError("图片像素尺寸过大（超出安全防护上限），拒绝读取。")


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
        if len(payload) <= MAX_ENCODED_IMAGE_BYTES:
            return payload
    raise ToolError("图片压缩后仍超出 2 MiB 大小限制，无法发送给模型。")


def _encode_preserving_format_if_small(
    image: Image.Image, mime_type: ImageMimeType
) -> tuple[ImageMimeType, bytes] | None:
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
            ("image/png", payload) if len(payload) <= MAX_ENCODED_IMAGE_BYTES else None
        )
    if mime_type == "image/webp":
        to_save = image if image.mode in ("RGB", "RGBA") else image.convert("RGBA")
        to_save.save(buf, format="WEBP", quality=85)
        payload = buf.getvalue()
        return (
            ("image/webp", payload) if len(payload) <= MAX_ENCODED_IMAGE_BYTES else None
        )
    if mime_type == "image/gif":
        to_save = (
            image if image.mode in ("RGB", "RGBA", "L", "P") else image.convert("RGBA")
        )
        to_save.save(buf, format="PNG", optimize=True)
        payload = buf.getvalue()
        return (
            ("image/png", payload) if len(payload) <= MAX_ENCODED_IMAGE_BYTES else None
        )
    return None


def probe_image_info(
    path: Path, *, mime_type: ImageMimeType, total_bytes: int
) -> ImageProbeInfo:
    """安全探测本地图片格式与 EXIF 校正后尺寸元信息，不解码像素也不产生 Base64。"""
    expected_format = _MIME_TO_PILLOW_FORMAT[mime_type]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as img:
                if img.format != expected_format:
                    raise ToolError("图片文件头与实际编码格式不一致，无法安全读取。")
                width, height = img.size
                _check_pixel_budget(width, height)
                img.verify()
            if mime_type in ("image/jpeg", "image/webp"):
                with Image.open(path) as img_exif:
                    orientation = img_exif.getexif().get(_EXIF_ORIENTATION_TAG)
                    if orientation in _EXIF_SWAP_DIMENSIONS_ORIENTATIONS:
                        width, height = height, width
    except ToolError:
        raise
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise ToolError("图片文件损坏、格式异常或触发安全限制，无法读取。") from exc
    return ImageProbeInfo(
        mime_type=mime_type,
        width=width,
        height=height,
        total_bytes=total_bytes,
    )


def load_image_attachment(
    path: Path,
    *,
    mime_type: ImageMimeType,
    total_bytes: int,
    label: str,
) -> EncodedImageResult:
    """安全解码本地图片，执行炸弹拦截、EXIF 校正、首帧提取、缩放与 2 MiB 内编码。"""
    if total_bytes > MAX_RAW_IMAGE_BYTES:
        raise ToolError("图片文件大小超过 20 MiB 读取上限，无法读取。")

    expected_format = _MIME_TO_PILLOW_FORMAT[mime_type]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as opened:
                if opened.format != expected_format:
                    raise ToolError("图片文件头与实际编码格式不一致，无法安全读取。")
                raw_width, raw_height = opened.size
                _check_pixel_budget(raw_width, raw_height)

                is_animated = bool(getattr(opened, "is_animated", False)) or (
                    int(getattr(opened, "n_frames", 1)) > 1
                )
                exif_orientation = opened.getexif().get(_EXIF_ORIENTATION_TAG)
                needs_exif_transpose = exif_orientation in _EXIF_TRANSFORM_ORIENTATIONS

                if is_animated:
                    opened.seek(0)
                opened.load()
                working: Image.Image = opened.copy()
    except ToolError:
        raise
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise ToolError("图片文件损坏、格式异常或触发安全限制，无法读取。") from exc

    transformed = is_animated
    if needs_exif_transpose:
        transposed = ImageOps.exif_transpose(working)
        if transposed is not None:
            working = transposed
            transformed = True

    width, height = working.size
    _check_pixel_budget(width, height)

    max_dim = max(width, height)
    if max_dim > MAX_IMAGE_DIMENSION:
        scale = MAX_IMAGE_DIMENSION / max_dim
        new_width = min(MAX_IMAGE_DIMENSION, max(1, round(width * scale)))
        new_height = min(MAX_IMAGE_DIMENSION, max(1, round(height * scale)))
        working = working.resize((new_width, new_height), Image.Resampling.LANCZOS)
        width, height = working.size
        transformed = True

    if not transformed and total_bytes <= MAX_ENCODED_IMAGE_BYTES:
        raw_bytes = path.read_bytes()
        if len(raw_bytes) > MAX_RAW_IMAGE_BYTES:
            raise ToolError("图片文件大小超过 20 MiB 读取上限，无法读取。")
        if len(raw_bytes) <= MAX_ENCODED_IMAGE_BYTES:
            attachment = ImageAttachment(
                mime_type=mime_type,
                data_base64=base64.b64encode(raw_bytes).decode("ascii"),
                width=width,
                height=height,
                label=label,
            )
            return EncodedImageResult(attachment=attachment, compressed=False)

    encoded_mime: ImageMimeType
    encoded_bytes: bytes
    preserved = (
        _encode_preserving_format_if_small(working, mime_type)
        if total_bytes <= MAX_ENCODED_IMAGE_BYTES
        else None
    )
    if preserved is not None:
        encoded_mime, encoded_bytes = preserved
    else:
        encoded_mime = "image/jpeg"
        encoded_bytes = _encode_progressive_jpeg(working)

    attachment = ImageAttachment(
        mime_type=encoded_mime,
        data_base64=base64.b64encode(encoded_bytes).decode("ascii"),
        width=width,
        height=height,
        label=label,
    )
    return EncodedImageResult(attachment=attachment, compressed=True)
