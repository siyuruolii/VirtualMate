"""在 OpenAI 兼容的 Chat Completions 与 Agent 模型接口之间转换消息和流式事件。"""

import json
from collections.abc import AsyncGenerator

import openai
from openai import AsyncOpenAI
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallParam,
)
from openai.types.completion_usage import CompletionUsage

from virtualmate.adapters.provider import ModelInput
from virtualmate.agent.provider_events import AssistantSnapshot, ProviderErrorKind
from virtualmate.messages import (
    AssistantMessage,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_text,
)

from ._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from .provider_stream import StreamingProvider

_OVERFLOW_ERROR_CODES = frozenset(
    {"context_length_exceeded", "string_above_max_length"}
)
_OVERFLOW_MESSAGE_PATTERNS = (
    "context_length_exceeded",
    "maximum context length",
    "context length exceeded",
    "prompt is too long",
    "input is too long",
    "too many tokens",
    "exceeds the maximum number of tokens",
)


def _extract_error_code_and_text(exc: openai.APIStatusError) -> tuple[str | None, str]:
    """从状态异常及其响应体提取错误码与小写拼接文本，仅用于本地错误分类。"""
    code = exc.code if isinstance(exc.code, str) else None
    texts = [exc.message]
    body = exc.body
    if isinstance(body, dict):
        if code is None and isinstance(body.get("code"), str):
            code = body["code"]
        if isinstance(body.get("message"), str):
            texts.append(body["message"])
        nested = body.get("error")
        if isinstance(nested, dict):
            if code is None and isinstance(nested.get("code"), str):
                code = nested["code"]
            if isinstance(nested.get("message"), str):
                texts.append(nested["message"])
    return code, " ".join(texts).lower()


def _classify_provider_error(exc: Exception) -> ProviderErrorKind:
    """将供应商异常分类为上下文超限或通用供应商错误，不向外部透传异常正文。"""
    if not isinstance(exc, openai.APIStatusError):
        return "provider_error"
    if exc.status_code not in (400, 413):
        return "provider_error"
    code, lowered_text = _extract_error_code_and_text(exc)
    if code is not None and code.lower() in _OVERFLOW_ERROR_CODES:
        return "context_overflow"
    if any(pattern in lowered_text for pattern in _OVERFLOW_MESSAGE_PATTERNS):
        return "context_overflow"
    return "provider_error"


def _build_provider_messages(request: ModelInput) -> list[ChatCompletionMessageParam]:
    """组装协议层消息列表，保持 system 纯净，按 summary -> inline_notices -> recalled -> user_text 注入。"""
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": request.instructions}
    ]
    summary = (
        request.compaction_summary
        if request.compaction_summary and request.compaction_summary.strip()
        else None
    )
    recalled = (
        request.recalled_memories
        if request.recalled_memories and request.recalled_memories.strip()
        else None
    )
    notices_by_target: dict[str, list[str]] = {}
    for notice in request.inline_notices:
        if notice.content and notice.content.strip():
            notices_by_target.setdefault(notice.target_message_id, []).append(
                notice.content
            )

    last_user_idx = next(
        (
            index
            for index in range(len(request.messages) - 1, -1, -1)
            if isinstance(request.messages[index], UserMessage)
        ),
        None,
    )
    first_is_user = bool(request.messages) and isinstance(
        request.messages[0], UserMessage
    )
    summary_on_first_user = summary is not None and first_is_user

    leading_parts: list[str] = []
    if summary is not None and not summary_on_first_user:
        leading_parts.append(summary)
    if recalled is not None and last_user_idx is None:
        leading_parts.append(recalled)
    if leading_parts:
        messages.append({"role": "user", "content": "\n\n".join(leading_parts)})

    for index, message in enumerate(request.messages):
        if isinstance(message, UserMessage):
            prefixes: list[str] = []
            if index == 0 and summary_on_first_user and summary is not None:
                prefixes.append(summary)
            target_notices = notices_by_target.get(message.message_id)
            if target_notices:
                prefixes.extend(target_notices)
            if index == last_user_idx and recalled is not None:
                prefixes.append(recalled)
            if prefixes:
                combined = "\n\n".join((*prefixes, message_text(message)))
                messages.append({"role": "user", "content": combined})
                continue
        messages.append(to_provider_message(message))
    return messages


def to_provider_message(
    message: UserMessage | AssistantMessage | ToolResultMessage,
) -> ChatCompletionMessageParam:
    """转换一条会话消息，保留工具调用与工具结果之间的关联标识。"""
    text = message_text(message)
    if isinstance(message, UserMessage):
        return {"role": "user", "content": text}
    if isinstance(message, ToolResultMessage):
        return {"role": "tool", "content": text, "tool_call_id": message.tool_call_id}

    calls: list[ChatCompletionMessageToolCallParam] = [
        {
            "type": "function",
            "id": block.tool_call_id,
            "function": {"name": block.name, "arguments": json.dumps(block.arguments)},
        }
        for block in message.content
        if isinstance(block, ToolCallContent)
    ]
    if calls:
        return {"role": "assistant", "content": text or None, "tool_calls": calls}
    return {"role": "assistant", "content": text}


def _extract_cached_tokens(usage: CompletionUsage) -> int | None:
    """从 OpenAI prompt_tokens_details 或兼容扩展字段提取非负整型缓存命中 token 数。"""
    details = usage.prompt_tokens_details
    if (
        details is not None
        and type(details.cached_tokens) is int
        and details.cached_tokens >= 0
    ):
        return details.cached_tokens
    extra = usage.model_extra
    if isinstance(extra, dict):
        hit = extra.get("prompt_cache_hit_tokens")
        if type(hit) is int and hit >= 0:
            return hit
    return None


class OpenAIChatModel(StreamingProvider):
    """基于 OpenAI 兼容 Chat Completions 流式接口实现的模型适配器。"""

    def __init__(self, client: AsyncOpenAI | None, model: str) -> None:
        """接收调用方管理的异步客户端和模型名，允许客户端缺省以处理未配置凭据的场景。"""
        self.client = client
        self.model = model

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        """流式转发文本，从最终响应提取工具调用和用量，并将供应商异常分类转换为错误事件。"""
        if self.client is None:
            yield ProviderErrorEvent()
            return
        messages = _build_provider_messages(request)
        tools: list[ChatCompletionFunctionToolParam] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in request.tools
        ]
        # The SDK stream helper auto-parses only strict tools. Agent validates inputs.
        provider_options: dict[str, object] = {"tools": tools} if tools else {}
        if tools and self.client.base_url.host == "api.deepseek.com":
            # DeepSeek thinking mode requires replaying reasoning across tool rounds.
            provider_options["thinking"] = {"type": "disabled"}
        try:
            async with self.client.chat.completions.stream(
                model=self.model,
                messages=messages,
                max_tokens=(
                    request.max_output_tokens
                    if request.max_output_tokens is not None
                    else openai.omit
                ),
                extra_body=provider_options or None,
                stream_options={"include_usage": True},
            ) as stream:
                started = False
                async for event in stream:
                    if event.type == "chunk" and not started:
                        started = True
                        yield ProviderResponseStartEvent(model=event.chunk.model)
                    elif event.type == "content.delta":
                        yield ProviderTextDeltaEvent(delta=event.delta)
                completion = await stream.get_final_completion()
            choice = completion.choices[0]
            if choice.finish_reason == "function_call" or choice.message.function_call:
                raise ValueError("Legacy function calls have no tool call identifier.")
            for call in choice.message.tool_calls or ():
                if call.type != "function":
                    raise ValueError("Unsupported model tool call type.")
                try:
                    arguments = json.loads(call.function.arguments)
                except json.JSONDecodeError:
                    arguments = None
                if not isinstance(arguments, dict):
                    arguments = {"_raw_arguments": call.function.arguments}
                yield ProviderToolCallEvent(
                    tool_call=ToolCallContent(
                        tool_call_id=call.id,
                        name=call.function.name,
                        arguments=arguments,
                    )
                )
            usage = completion.usage
            yield ProviderResponseEndEvent(
                finish_reason=choice.finish_reason,
                message=AssistantSnapshot(
                    usage=Usage(
                        input_tokens=usage.prompt_tokens,
                        output_tokens=usage.completion_tokens,
                        cached_tokens=_extract_cached_tokens(usage),
                    )
                    if usage
                    else None
                ),
            )
        except Exception as exc:
            yield ProviderErrorEvent(error_kind=_classify_provider_error(exc))
