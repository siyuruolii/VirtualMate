"""定义 Agent 使用的供应商无关模型接口与请求。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from virtualmate.messages import ContextMessage, ImageAttachment

if TYPE_CHECKING:
    from virtualmate.agent.provider_events import AssistantMessageEvent


@dataclass(frozen=True)
class ToolDefinition:
    """供模型选择工具的参数结构和说明。"""

    name: str
    description: str
    parameters: dict[str, object]


@dataclass(frozen=True)
class InlineUserNotice:
    """在协议层稳定附着到指定历史 UserMessage 的内部提示片段，不入库也不改写原文。"""

    target_message_id: str
    content: str


@dataclass(frozen=True)
class ModelInput:
    """向模型适配器提供系统指令、历史、可选压缩摘要、按需召回记忆、内联用户提醒、瞬态工具/用户图片、输出上限、重试上限覆盖与工具声明。"""

    instructions: str
    messages: tuple[ContextMessage, ...]
    tools: tuple[ToolDefinition, ...] = ()
    compaction_summary: str | None = None
    recalled_memories: str | None = None
    inline_notices: tuple[InlineUserNotice, ...] = ()
    ephemeral_tool_images: tuple[tuple[str, tuple[ImageAttachment, ...]], ...] = ()
    ephemeral_user_images: tuple[tuple[str, tuple[ImageAttachment, ...]], ...] = ()
    max_output_tokens: int | None = None
    max_retries_override: int | None = None


class Model(Protocol):
    def stream_response(
        self, request: ModelInput, stop: asyncio.Event
    ) -> AsyncGenerator[AssistantMessageEvent]:
        """返回单次请求的助手流，停止或关闭时释放供应商资源。"""
        ...
