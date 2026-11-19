"""在 OpenAI 兼容的 Chat Completions 与 Agent 模型接口之间转换消息和流式事件。"""

import json
from collections.abc import AsyncGenerator

from openai import AsyncOpenAI
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallParam,
)

from virtualmate.adapters.provider import ModelInput
from virtualmate.agent.provider_events import AssistantSnapshot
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


class OpenAIChatModel(StreamingProvider):
    def __init__(self, client: AsyncOpenAI | None, model: str) -> None:
        """接收调用方管理的异步客户端和模型名，允许客户端缺省以处理未配置凭据的场景。"""
        self.client = client
        self.model = model

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        """流式转发文本，从最终响应提取工具调用和用量，并将供应商异常转换为模型错误事件。"""
        if self.client is None:
            yield ProviderErrorEvent()
            return
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": request.instructions},
            *(to_provider_message(message) for message in request.messages),
        ]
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
                    )
                    if usage
                    else None
                ),
            )
        except Exception:
            yield ProviderErrorEvent()
