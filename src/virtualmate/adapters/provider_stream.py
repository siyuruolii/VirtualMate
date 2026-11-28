"""归并适配器解析事件，负责单次请求的流式交接、取消和终态。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import cast

from virtualmate.agent.provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantSnapshot,
    AssistantStartEvent,
    CompletionReason,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from virtualmate.messages import Content, TextContent

from ._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderRetryEvent,
    ProviderTextDeltaEvent,
    ProviderThinkingDeltaEvent,
    ProviderToolCallEvent,
)
from .provider import ModelInput


async def _handoff(
    source: AsyncGenerator[ProviderEvent], stop: asyncio.Event
) -> AsyncGenerator[ProviderEvent]:
    """逐条交接供应商事件；停止后不交接仍在队列中的事件，并清理后台任务。"""
    if stop.is_set():
        return

    # 流在同一任务中开关，消费方处理完当前事件后再读取下一条。
    events = asyncio.Queue[ProviderEvent | None]()
    advance = asyncio.Event()

    async def pump() -> None:
        """在同一任务内开启和关闭供应商流，等消费方确认后再读取下一条事件。"""
        try:
            if stop.is_set():
                return
            async with aclosing(source) as stream:
                async for event in stream:
                    if stop.is_set():
                        return
                    events.put_nowait(event)
                    await advance.wait()
                    advance.clear()
        except Exception:
            if not stop.is_set():
                events.put_nowait(ProviderErrorEvent())
        finally:
            events.put_nowait(None)

    async def cancel_on_stop(producer: asyncio.Task[None]) -> None:
        """收到停止信号后取消生产任务，以中断等待中的供应商流。"""
        await stop.wait()
        producer.cancel()

    producer = asyncio.create_task(pump())
    watcher = asyncio.create_task(cancel_on_stop(producer))
    try:
        while (event := await events.get()) is not None:
            if stop.is_set():
                break
            yield event
            advance.set()
    finally:
        watcher.cancel()
        if not producer.cancelling():
            producer.cancel()
        await asyncio.gather(producer, watcher, return_exceptions=True)


class StreamingProvider:
    def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        """由适配器实现单次请求，产生解析后的供应商事件。"""
        raise NotImplementedError

    async def stream_response(
        self, request: ModelInput, stop: asyncio.Event
    ) -> AsyncGenerator[AssistantMessageEvent]:
        """组装有序内容，在正常收尾、中断或失败时恰好交付一个终态。"""
        blocks: list[Content] = []
        text = ""
        model = None
        terminal: ProviderResponseEndEvent | ProviderErrorEvent | None = None

        def snapshot() -> AssistantSnapshot:
            """冻结已接收的块和当前文本，供事件消费者读取。"""
            content = (*blocks, TextContent(text=text)) if text else tuple(blocks)
            return AssistantSnapshot(content=content, model=model)

        def finish_text() -> TextEndEvent | None:
            """关闭正在接收的文本块，保留内容顺序。"""
            nonlocal text
            if not text:
                return None
            index = len(blocks)
            final_text, text = text, ""
            blocks.append(TextContent(text=final_text))
            return TextEndEvent(
                content_index=index, content=final_text, partial=snapshot()
            )

        async with aclosing(
            _handoff(self._stream_provider_events(request), stop)
        ) as stream:
            async for event in stream:
                match event:
                    case ProviderResponseStartEvent(model=name) if model is None:
                        model = name
                        yield AssistantStartEvent(partial=snapshot())
                    case ProviderTextDeltaEvent(delta=delta) if model is not None:
                        if not delta:
                            continue
                        if not text:
                            yield TextStartEvent(
                                content_index=len(blocks),
                                partial=AssistantSnapshot(
                                    content=(*blocks, TextContent(text="")),
                                    model=model,
                                ),
                            )
                        text += delta
                        yield TextDeltaEvent(
                            content_index=len(blocks), delta=delta, partial=snapshot()
                        )
                    case ProviderToolCallEvent(tool_call=call) if model is not None:
                        if (closed := finish_text()) is not None:
                            yield closed
                        index = len(blocks)
                        blocks.append(call)
                        yield ToolCallStartEvent(
                            content_index=index, partial=snapshot()
                        )
                        yield ToolCallEndEvent(
                            content_index=index, tool_call=call, partial=snapshot()
                        )
                    case ProviderRetryEvent() | ProviderThinkingDeltaEvent():
                        continue
                    case ProviderResponseEndEvent() | ProviderErrorEvent():
                        terminal = event
                        break
                    case _:
                        terminal = ProviderErrorEvent()
                        break

        if (closed := finish_text()) is not None:
            yield closed
        content = tuple(blocks)
        if isinstance(terminal, ProviderResponseEndEvent):
            response = terminal.message
            content = content or response.content
            reason = terminal.finish_reason
            if content and reason in ("stop", "length", "tool_calls", "content_filter"):
                finish_reason = cast(CompletionReason, reason)
                message = AssistantSnapshot(
                    content=content,
                    model=model or response.model,
                    usage=response.usage,
                    finish_reason=finish_reason,
                )
                yield AssistantDoneEvent(
                    reason="toolUse"
                    if finish_reason == "tool_calls"
                    else "length"
                    if finish_reason == "length"
                    else "stop",
                    message=message,
                )
                return
        if terminal is None and stop.is_set():
            yield AssistantDoneEvent(
                reason="interrupted",
                message=AssistantSnapshot(
                    content=content, model=model, finish_reason="interrupted"
                ),
            )
        else:
            yield AssistantErrorEvent(
                reason="error",
                error=AssistantSnapshot(
                    content=content,
                    model=model,
                    finish_reason="error",
                    usage=terminal.message.usage
                    if isinstance(terminal, ProviderResponseEndEvent)
                    else None,
                ),
                error_kind=terminal.error_kind
                if isinstance(terminal, ProviderErrorEvent)
                else "provider_error",
            )
