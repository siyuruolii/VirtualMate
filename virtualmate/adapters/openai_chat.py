from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam

from virtualmate.agent import ModelInput, ModelReply


class OpenAIChatModel:
    def __init__(self, client: OpenAI, model: str) -> None:
        self.client = client
        self.model = model

    def reply(self, request: ModelInput) -> ModelReply:
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": request.instructions}
        ]
        for message in request.messages:
            if message.role == "user":
                messages.append({"role": "user", "content": message.text})
            else:
                messages.append({"role": "assistant", "content": message.text})

        completion = self.client.chat.completions.create(
            model=self.model, messages=messages
        )
        content = completion.choices[0].message.content if completion.choices else None
        if not content or not content.strip():
            raise ValueError("The model returned no text reply.")

        usage = completion.usage
        return ModelReply(
            text=content,
            model=completion.model,
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
        )
