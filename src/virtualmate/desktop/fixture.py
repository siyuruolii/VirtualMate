import asyncio
import json
from collections.abc import AsyncGenerator

from pydantic import TypeAdapter

from virtualmate.agent import (
    ModelCompleted,
    ModelDelta,
    ModelError,
    ModelEvent,
    ModelInput,
    ModelStarted,
)
from virtualmate.messages import TextContent, Usage, message_text

event_adapter = TypeAdapter[ModelEvent](ModelEvent)


class FixtureModel:
    def __init__(self, mode: str, port: int | None = None) -> None:
        self.mode = mode
        self.port = port

    async def stream(self, request: ModelInput) -> AsyncGenerator[ModelEvent]:
        if self.port is not None:
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            hold_cancel = False
            try:
                payload = {
                    "instructions": request.instructions,
                    "messages": [
                        message.model_dump(mode="json") for message in request.messages
                    ],
                }
                writer.write(json.dumps(payload, ensure_ascii=True).encode() + b"\n")
                await writer.drain()
                while line := await reader.readline():
                    if json.loads(line) == {"hold_cancel": True}:
                        hold_cancel = True
                        continue
                    yield event_adapter.validate_json(line)
            except asyncio.CancelledError:
                if not hold_cancel:
                    raise
                writer.write(b'{"cancelled":true}\n')
                await writer.drain()
                if line := await reader.readline():
                    yield event_adapter.validate_json(line)
            finally:
                writer.close()
                await writer.wait_closed()
            return

        if self.mode == "fixture-error":
            raise RuntimeError("private provider response")
        if self.mode != "fixture":
            yield ModelError()
            return
        yield ModelStarted(model="fixture")
        yield ModelDelta(
            delta=TextContent(
                text=f"{request.instructions} · 已收到 {len(request.messages)} 条消息。\n"
            )
        )
        yield ModelDelta(
            delta=TextContent(
                text="对话输入："
                + json.dumps(
                    [message_text(m) for m in request.messages if m.role == "user"],
                    ensure_ascii=False,
                )
            )
        )
        yield ModelCompleted(
            finish_reason="stop", usage=Usage(input_tokens=10, output_tokens=5)
        )
