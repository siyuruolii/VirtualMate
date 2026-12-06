"""提供纯 Python 对话与记忆主语种确定性检测函数，用于消除上下文语种引力。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    TextContent,
    UserMessage,
)

type DominantLanguage = Literal["zh", "en"]

_ASCII_ALPHA_RUN_RE = re.compile(r"[A-Za-z]+")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[A-Za-z]:)?[A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+"
)
_MAX_NATURAL_WORD_LEN = 40


def _strip_technical_spans(text: str) -> str:
    """移除代码块、行内代码、URL 与文件相对/绝对路径，避免技术标识符干扰自然语种检测。"""
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    return _PATH_RE.sub(" ", cleaned)


def _is_han_char(char: str) -> bool:
    """判断单个字符是否属于汉字表意文字区段（不含日文假名或韩文音节）。"""
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF
    )


def _message_plain_text(message: UserMessage | AssistantMessage) -> str:
    """仅提取用户或助手消息中的纯文本内容块，忽略工具调用参数与日志。"""
    return " ".join(
        block.text
        for block in message.content
        if isinstance(block, TextContent) and block.text
    )


def detect_dominant_language(text: str) -> DominantLanguage | None:
    """按汉字、自然英文单词及其它字母比例确定性判定主语种，忽略技术片段与混淆输入。"""
    if not text or not text.strip():
        return None
    stripped = _strip_technical_spans(text)
    cjk = 0
    other_alpha = 0
    for char in stripped:
        if _is_han_char(char):
            cjk += 1
        elif not char.isascii() and char.isalpha():
            other_alpha += 1

    natural_words = [
        run
        for run in _ASCII_ALPHA_RUN_RE.findall(stripped)
        if len(run) <= _MAX_NATURAL_WORD_LEN
    ]
    latin = sum(len(word) for word in natural_words)

    if (
        len(natural_words) >= 3
        and latin >= 12
        and other_alpha * 10 <= latin
        and (cjk == 0 or (latin >= 40 and latin >= cjk * 20))
    ):
        return "en"
    if cjk >= 4 and cjk * 4 >= latin and other_alpha * 5 <= cjk:
        return "zh"
    return None


def detect_messages_language(
    messages: Sequence[ContextMessage],
) -> DominantLanguage | None:
    """优先依据用户消息正文、其次结合助手消息正文判定对话主语种，严禁受工具结果污染。"""
    user_chunks: list[str] = []
    dialogue_chunks: list[str] = []
    for msg in messages:
        if isinstance(msg, UserMessage):
            chunk = _message_plain_text(msg)
            if chunk:
                user_chunks.append(chunk)
                dialogue_chunks.append(chunk)
        elif isinstance(msg, AssistantMessage):
            chunk = _message_plain_text(msg)
            if chunk:
                dialogue_chunks.append(chunk)

    user_lang = detect_dominant_language("\n".join(user_chunks))
    if user_lang is not None:
        return user_lang
    return detect_dominant_language("\n".join(dialogue_chunks))
