"""为桌面回归提供替代模型，支持固定输出、模拟失败和本机测试端控制的事件流。"""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import suppress
from dataclasses import asdict

from pydantic import TypeAdapter

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
)
from virtualmate.adapters.provider import ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.messages import Usage, message_text

event_adapter = TypeAdapter[ProviderEvent](ProviderEvent)


class FixtureModel(StreamingProvider):
    def __init__(self, mode: str, port: int | None = None) -> None:
        """选择替代模型模式，指定端口时由本机测试端控制事件。"""
        self.mode = mode
        self.port = port

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        """按模式返回固定事件或模拟失败，受控模式通过本机连接复现取消时序。"""
        if self.port is not None:
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            hold_cancel = False
            try:
                payload = {
                    "instructions": request.instructions,
                    "tools": [asdict(tool) for tool in request.tools],
                    "messages": [
                        message.model_dump(mode="json") for message in request.messages
                    ],
                    "compaction_summary": request.compaction_summary,
                    "recalled_memories": request.recalled_memories,
                    "persona_update": (
                        asdict(request.persona_update)
                        if request.persona_update is not None
                        else None
                    ),
                    "max_output_tokens": request.max_output_tokens,
                }
                writer.write(json.dumps(payload, ensure_ascii=True).encode() + b"\n")
                await writer.drain()
                while line := await reader.readline():
                    parsed: object = json.loads(line)
                    if isinstance(parsed, dict) and parsed.get("hold_cancel") is True:
                        hold_cancel = True
                        writer.write(b'{"hold_cancel_ack":true}\n')
                        await writer.drain()
                        continue
                    yield event_adapter.validate_json(line)
            except asyncio.CancelledError:
                if not hold_cancel:
                    raise
                writer.write(b'{"cancelled":true}\n')
                await writer.drain()
                if line := await reader.readline():
                    yield event_adapter.validate_json(line)
            except GeneratorExit:
                if hold_cancel:
                    with suppress(OSError):
                        writer.write(b'{"cancelled":true}\n')
                        await writer.drain()
                        await reader.readline()
                raise
            finally:
                writer.close()
                await writer.wait_closed()
            return

        if self.mode == "fixture-error":
            raise RuntimeError("private provider response")
        if self.mode != "fixture":
            yield ProviderErrorEvent()
            return
        yield ProviderResponseStartEvent(model="fixture")
        yield ProviderTextDeltaEvent(
            delta=f"{request.instructions} · 已收到 {len(request.messages)} 条消息。\n"
        )
        yield ProviderTextDeltaEvent(
            delta="对话输入："
            + json.dumps(
                [message_text(m) for m in request.messages if m.role == "user"],
                ensure_ascii=False,
            )
        )
        yield ProviderResponseEndEvent(
            finish_reason="stop",
            message=AssistantSnapshot(usage=Usage(input_tokens=10, output_tokens=5)),
        )
