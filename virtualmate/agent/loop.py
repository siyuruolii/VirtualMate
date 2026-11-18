from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class Message:
    id: str
    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True)
class ModelInput:
    instructions: str
    messages: tuple[Message, ...]


@dataclass(frozen=True)
class ModelReply:
    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class Model(Protocol):
    def reply(self, request: ModelInput) -> ModelReply: ...


def run(context: ModelInput, model: Model) -> ModelReply:
    return model.reply(context)
