from dataclasses import dataclass
from typing import Protocol

from virtualmate.messages import AssistantMessage, Message


@dataclass(frozen=True)
class ModelInput:
    instructions: str
    messages: tuple[Message, ...]


class Model(Protocol):
    def reply(self, request: ModelInput) -> AssistantMessage: ...


def run(context: ModelInput, model: Model) -> AssistantMessage:
    return model.reply(context)
