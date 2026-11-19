"""定义运行轨迹与阶段耗时，记录输入标识和用量等元数据。"""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Stage:
    name: str
    status: Literal["ok", "error", "cancelled"]
    elapsed_ms: float


@dataclass(frozen=True)
class RunTrace:
    run_id: str
    message_ids: tuple[str, ...]
    stages: tuple[Stage, ...]
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    memory_ids: tuple[str, ...] = ()
