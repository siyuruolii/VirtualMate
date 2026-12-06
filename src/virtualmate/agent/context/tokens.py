"""提供纯函数的上下文 token 估算、模型上下文窗口解析与消息字符统计。"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence

from virtualmate.messages import (
    ContextMessage,
    ImageAttachment,
    ImageContent,
    TextContent,
    ToolCallContent,
    user_image_placeholder,
)

DEFAULT_MODEL_CONTEXT_WINDOW = 64_000

_MODEL_CONTEXT_WINDOW_PREFIXES: tuple[tuple[str, int], ...] = (
    ("gpt-4.1", 1_000_000),
    ("gpt-5", 1_000_000),
    ("gemini-", 1_000_000),
    ("claude-", 200_000),
    ("deepseek-", 128_000),
    ("gpt-4o", 128_000),
    ("gpt-4-turbo", 128_000),
    ("o1", 128_000),
    ("o3", 128_000),
    ("o4-", 128_000),
    ("qwen", 128_000),
    ("gpt-4", 32_000),
)


def text_token_units(text: str) -> int:
    """按 ASCII 计 1 单位、非 ASCII 计 4 单位估算文本的 token 单位数。"""
    if text.isascii():
        return len(text)
    ascii_count = len(text.encode("ascii", "ignore"))
    return len(text) + 3 * (len(text) - ascii_count)


def tokens_from_units(units: int) -> int:
    """将 token 单位数按每 4 单位 1 token 向上取整换算为 token 数，非正数返回 0。"""
    if units <= 0:
        return 0
    return (units + 3) // 4


def estimate_text_tokens(text: str) -> int:
    """使用确定性字符分类启发式估算单段文本的 token 数。"""
    return tokens_from_units(text_token_units(text))


def estimate_image_tokens(width: int, height: int) -> int:
    """按高分辨率视觉切片规则（85 + 512px 网格数 * 170）确定性估算单张图片 token 数。"""
    if width <= 0 or height <= 0:
        return 0
    scaled_w, scaled_h = width, height
    max_dim = max(scaled_w, scaled_h)
    if max_dim > 2048:
        scale = 2048 / max_dim
        scaled_w = max(1, int(scaled_w * scale))
        scaled_h = max(1, int(scaled_h * scale))
    min_dim = min(scaled_w, scaled_h)
    if min_dim > 768:
        scale = 768 / min_dim
        scaled_w = max(1, int(scaled_w * scale))
        scaled_h = max(1, int(scaled_h * scale))
    tiles_x = math.ceil(scaled_w / 512)
    tiles_y = math.ceil(scaled_h / 512)
    return 85 + (tiles_x * tiles_y) * 170


def estimate_ephemeral_images_tokens(
    ephemeral_tool_images: Sequence[tuple[str, Sequence[ImageAttachment]]] = (),
    ephemeral_user_images: Sequence[tuple[str, Sequence[ImageAttachment]]] = (),
) -> int:
    """汇总当前请求中所有瞬态工具图片与用户图片的估算视觉输入 token 总数。"""
    return sum(
        estimate_image_tokens(image.width, image.height)
        for group in (ephemeral_tool_images, ephemeral_user_images)
        for _, images in group
        for image in images
    )


def estimate_message_chars(message: ContextMessage) -> int:
    """确定性估算单条消息送入模型时的字符数，不依赖特定分词器。"""
    total = 0
    for block in message.content:
        if isinstance(block, TextContent):
            total += len(block.text)
        elif isinstance(block, ImageContent):
            total += len(user_image_placeholder(block))
        elif isinstance(block, ToolCallContent):
            total += len(block.name) + len(
                json.dumps(block.arguments, ensure_ascii=False)
            )
    return total


def estimate_message_token_units(message: ContextMessage) -> int:
    """按与字符数一致的内容片段汇总单条消息的 token 单位数。"""
    total = 0
    for block in message.content:
        if isinstance(block, TextContent):
            total += text_token_units(block.text)
        elif isinstance(block, ImageContent):
            total += text_token_units(user_image_placeholder(block))
        elif isinstance(block, ToolCallContent):
            total += text_token_units(block.name) + text_token_units(
                json.dumps(block.arguments, ensure_ascii=False)
            )
    return total


def _estimate_messages_tokens(
    messages: Sequence[ContextMessage],
    *,
    base_token_units: int,
) -> int:
    """汇总基础提示词与给定消息序列的校准估算 token 数。"""
    units = base_token_units + sum(
        estimate_message_token_units(message) for message in messages
    )
    return tokens_from_units(units)


def resolve_model_context_window(model_name: str | None) -> int:
    """按规范化后的模型名前缀解析保守上下文窗口，未知或空名称回退默认值。"""
    if model_name is None:
        return DEFAULT_MODEL_CONTEXT_WINDOW
    normalized = model_name.strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1].strip()
    if not normalized or normalized == "fixture":
        return DEFAULT_MODEL_CONTEXT_WINDOW
    for prefix, window_tokens in _MODEL_CONTEXT_WINDOW_PREFIXES:
        if normalized.startswith(prefix):
            return window_tokens
    return DEFAULT_MODEL_CONTEXT_WINDOW
