import json
from uuid import uuid4

from openai import OpenAI
from openai.types.chat import (
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallParam,
)

from virtualmate.agent import ModelInput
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
    def __init__(self, client: OpenAI, model: str) -> None:
        self.client = client
        self.model = model

    def reply(self, request: ModelInput) -> AssistantMessage:
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": request.instructions},
            *(to_provider_message(message) for message in request.messages),
        ]
        completion = self.client.chat.completions.create(
            model=self.model, messages=messages
        )
        if not completion.choices:
            raise ValueError("The model returned no choices.")

        choice = completion.choices[0]
        if choice.finish_reason == "function_call" or choice.message.function_call:
            raise ValueError("Legacy function calls have no tool call identifier.")
        content: list[TextContent | ToolCallContent] = []
        if choice.message.content:
            content.append(TextContent(text=choice.message.content))
        for call in choice.message.tool_calls or ():
            if call.type != "function":
                raise ValueError("Unsupported model tool call type.")
            content.append(
                ToolCallContent(
                    tool_call_id=call.id,
                    name=call.function.name,
                    arguments=json.loads(call.function.arguments),
                )
            )

        usage = completion.usage
        return AssistantMessage(
            message_id=uuid4().hex,
            content=tuple(content),
            model=completion.model,
            usage=Usage(
                input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens
            )
            if usage
            else None,
            finish_reason=choice.finish_reason,
        )
