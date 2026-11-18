import json
from collections.abc import AsyncGenerator

from openai import AsyncOpenAI
from openai.types.chat import (
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallParam,
)

from virtualmate.agent import (
    ModelCompleted,
    ModelDelta,
    ModelError,
    ModelEvent,
    ModelInput,
    ModelStarted,
)
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_text,
)


def to_provider_message(
    message: UserMessage | AssistantMessage | ToolResultMessage,
) -> ChatCompletionMessageParam:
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


class OpenAIChatModel:
    def __init__(self, client: AsyncOpenAI | None, model: str) -> None:
        self.client = client
        self.model = model

    async def stream(self, request: ModelInput) -> AsyncGenerator[ModelEvent]:
        if self.client is None:
            yield ModelError()
            return
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": request.instructions},
            *(to_provider_message(message) for message in request.messages),
        ]
        try:
            async with self.client.chat.completions.stream(
                model=self.model,
                messages=messages,
                stream_options={"include_usage": True},
            ) as stream:
                started = False
                async for event in stream:
                    if event.type == "chunk" and not started:
                        started = True
                        yield ModelStarted(model=event.chunk.model)
                    elif event.type == "content.delta":
                        yield ModelDelta(delta=TextContent(text=event.delta))
                completion = await stream.get_final_completion()
            choice = completion.choices[0]
            if choice.finish_reason == "function_call" or choice.message.function_call:
                raise ValueError("Legacy function calls have no tool call identifier.")
            for call in choice.message.tool_calls or ():
                if call.type != "function":
                    raise ValueError("Unsupported model tool call type.")
                yield ModelDelta(
                    delta=ToolCallContent(
                        tool_call_id=call.id,
                        name=call.function.name,
                        arguments=json.loads(call.function.arguments),
                    )
                )
            usage = completion.usage
            yield ModelCompleted(
                finish_reason=choice.finish_reason,
                usage=Usage(
                    input_tokens=usage.prompt_tokens,
                    output_tokens=usage.completion_tokens,
                )
                if usage
                else None,
            )
        except Exception:
            yield ModelError()
