"""归并适配器解析事件，负责单次请求的流式交接、取消和终态。"""

import asyncio
import math
import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import cast

from virtualmate.agent.provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantRetryEvent,
    AssistantSnapshot,
    AssistantStartEvent,
    CompletionReason,
    ProviderErrorKind,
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
    ProviderTextDeltaEvent,
    ProviderThinkingDeltaEvent,
    ProviderToolCallEvent,
)
from .provider import ModelInput

_RETRY_INITIAL_DELAY_SECONDS = 1.0
_RETRY_MAX_DELAY_SECONDS = 30.0


async def _default_cancellable_sleep(delay: float, stop: asyncio.Event) -> None:
    """在退避等待期间监听停止信号，被取消时立即唤醒。"""
    if delay <= 0:
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        pass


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
    """封装供应商事件流交接、首字前退避重试、取消中断与统一终态收口。"""

    _max_retries: int = 2
    _backoff_jitter: Callable[[float], float] | None = None
    _sleep_fn: Callable[[float, asyncio.Event], Awaitable[None]] | None = None

    def __init__(
        self,
        *,
        max_retries: int = 2,
        backoff_jitter: Callable[[float], float] | None = None,
        sleep_fn: Callable[[float, asyncio.Event], Awaitable[None]] | None = None,
    ) -> None:
        """配置单次运行内首字前的最大重试次数与可注入的退避抖动/睡眠桩。"""
        self._max_retries = max(0, max_retries)
        self._backoff_jitter = backoff_jitter
        self._sleep_fn = sleep_fn

    def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        """由适配器实现单次请求，产生解析后的供应商事件。"""
        raise NotImplementedError

    def _compute_retry_delay(
        self, attempt: int, retry_after_seconds: float | None
    ) -> float:
        """按等幅抖动计算退避时长，并尊重上限为 30 秒的 Retry-After。"""
        exp_base = min(
            _RETRY_MAX_DELAY_SECONDS,
            _RETRY_INITIAL_DELAY_SECONDS * (2.0 ** max(0, attempt - 1)),
        )
        if self._backoff_jitter is not None:
            jittered = min(
                _RETRY_MAX_DELAY_SECONDS, max(0.0, self._backoff_jitter(exp_base))
            )
        else:
            jittered = random.uniform(0.5 * exp_base, exp_base)
        if retry_after_seconds is not None and math.isfinite(retry_after_seconds):
            capped_retry_after = min(
                _RETRY_MAX_DELAY_SECONDS, max(0.0, retry_after_seconds)
            )
            return max(jittered, capped_retry_after)
        return jittered

    async def _sleep_before_retry(self, delay: float, stop: asyncio.Event) -> None:
        """执行可取消的退避等待，支持测试注入零延迟睡眠。"""
        if self._sleep_fn is not None:
            await self._sleep_fn(delay, stop)
            return
        await _default_cancellable_sleep(delay, stop)

    async def stream_response(
        self, request: ModelInput, stop: asyncio.Event
    ) -> AsyncGenerator[AssistantMessageEvent]:
        """组装有序内容，仅在首字输出前对可重试失败执行退避重试，并交付唯一终态。"""
        configured_max_retries = max(0, self._max_retries)
        if request.max_retries_override is None:
            effective_max_retries = configured_max_retries
        else:
            effective_max_retries = max(
                0, min(configured_max_retries, request.max_retries_override)
            )

        blocks: list[Content] = []
        text = ""
        model: str | None = None
        started = False
        has_emitted_content = False
        retry_attempts = 0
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

        while True:
            terminal = None
            async with aclosing(
                _handoff(self._stream_provider_events(request), stop)
            ) as stream:
                async for event in stream:
                    match event:
                        case ProviderResponseStartEvent(model=name):
                            if model is None:
                                model = name
                            if not started:
                                started = True
                                yield AssistantStartEvent(partial=snapshot())
                        case ProviderTextDeltaEvent(delta=delta) if model is not None:
                            if not delta:
                                continue
                            has_emitted_content = True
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
                                content_index=len(blocks),
                                delta=delta,
                                partial=snapshot(),
                            )
                        case ProviderToolCallEvent(tool_call=call) if model is not None:
                            has_emitted_content = True
                            if (closed := finish_text()) is not None:
                                yield closed
                            index = len(blocks)
                            blocks.append(call)
                            yield ToolCallStartEvent(
                                content_index=index, partial=snapshot()
                            )
                            yield ToolCallEndEvent(
                                content_index=index,
                                tool_call=call,
                                partial=snapshot(),
                            )
                        case ProviderThinkingDeltaEvent(delta=delta):
                            if delta:
                                has_emitted_content = True
                            continue
                        case ProviderResponseEndEvent() | ProviderErrorEvent():
                            terminal = event
                            break
                        case _:
                            terminal = ProviderErrorEvent()
                            break

            if (
                not has_emitted_content
                and isinstance(terminal, ProviderErrorEvent)
                and terminal.retryable
                and retry_attempts < effective_max_retries
                and not stop.is_set()
            ):
                retry_attempts += 1
                delay = self._compute_retry_delay(
                    retry_attempts, terminal.retry_after_seconds
                )
                yield AssistantRetryEvent(
                    attempt=retry_attempts,
                    max_attempts=effective_max_retries,
                    delay_seconds=delay,
                    error_kind=terminal.error_kind,
                    status_code=terminal.status_code,
                )
                await self._sleep_before_retry(delay, stop)
                if stop.is_set():
                    terminal = None
                    break
                continue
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
        if stop.is_set():
            yield AssistantDoneEvent(
                reason="interrupted",
                message=AssistantSnapshot(
                    content=content, model=model, finish_reason="interrupted"
                ),
            )
            return

        error_kind: ProviderErrorKind
        status_code: int | None = None
        if isinstance(terminal, ProviderErrorEvent):
            error_kind = terminal.error_kind
            status_code = terminal.status_code
        elif isinstance(terminal, ProviderResponseEndEvent) and not content:
            if terminal.finish_reason == "content_filter":
                error_kind = "content_safety"
            elif terminal.finish_reason in ("stop", "length", "tool_calls"):
                error_kind = "empty_response"
            else:
                error_kind = "provider_error"
        else:
            error_kind = "provider_error"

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
            error_kind=error_kind,
            status_code=status_code,
            retry_attempts=retry_attempts,
        )
