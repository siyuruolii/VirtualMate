"""定义声明式能力/回归任务规格（TaskSpec）及 TOML 校验加载器。"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PositiveInt,
    model_validator,
)

from .models import EvalMode, EvalTrack, GraderRole, ReliabilityMetric, TaskPolarity

type RubricScale = Literal["binary", "0_1_2", "0_to_1"]
type TurnAction = Literal["send", "send_and_stop", "continue", "retry"]
type ApprovalChoice = Literal["approved", "rejected"]

_TOP_LEVEL_TASK_DEFAULTS: frozenset[str] = frozenset(
    {"schema_version", "suite", "version", "track", "domain"}
)


class TaskSetupSpec(BaseModel):
    """声明评估任务初始角色设定、全局能力域、记忆种子与工作区文件。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role_name: str = "小岚"
    role_soul: str = ""
    role_relationship: str = ""
    role_summary: str = ""
    example_dialogue: str = ""
    enabled_domains: tuple[str, ...] = ("core", "memory")
    workspace_files: dict[str, str] = Field(default_factory=dict)
    seed_memories: tuple[dict[str, JsonValue], ...] = ()
    seed_history: tuple[dict[str, JsonValue], ...] = ()
    needs_workspace: bool = False
    capture_content: bool = True
    model_context_window: PositiveInt | None = None
    reference_time_iso: str | None = None


class ScriptedUserTurn(BaseModel):
    """声明脚本化单轮用户输入、执行动作及可选审批/重启控制。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    input: str
    action: TurnAction = "send"
    approval_reply: ApprovalChoice | None = None
    approval_reason: str | None = None
    restart_before: bool = False


class DeterministicCheckSpec(BaseModel):
    """声明挂接到确定性评分器注册表的检查项配置。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    grader: str
    role: GraderRole = "gate"
    weight: float = Field(default=1.0, ge=0.0)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    description: str | None = None


class RubricDimensionSpec(BaseModel):
    """声明面向隔离 LLM 裁判或人工盲评的结构化评分维度。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: str
    description: str
    role: GraderRole = "scored"
    weight: float = Field(default=1.0, ge=0.0)
    scale: RubricScale = "0_1_2"
    criteria_pass: str = ""
    criteria_partial: str = ""
    criteria_fail: str = ""


class UserSimulationSpec(BaseModel):
    """声明由模拟用户模型驱动的多轮交互配置（用于能力评估试点）。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    enabled: bool = False
    persona: str = ""
    goal: str = ""
    max_turns: PositiveInt = 6
    stop_phrases: tuple[str, ...] = ()
    initial_message: str | None = None
    model: str | None = None


class ReferenceFixturesSpec(BaseModel):
    """声明任务参考答案之外的结构化期望夹具线索，供参考对齐与人工复核。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    expected_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    expected_memories: tuple[str, ...] = ()
    forbidden_memories: tuple[str, ...] = ()
    expected_files: dict[str, str] = Field(default_factory=dict)
    notes: str | None = None


class TaskSpec(BaseModel):
    """声明式 TOML 评估任务的顶层严格规格契约。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 2
    id: str
    suite: str = "capability"
    version: str = "v1"
    title: str = ""
    description: str
    track: EvalTrack = "capability"
    domain: str
    polarity: TaskPolarity = "positive"
    reliability_metric: ReliabilityMetric = "pass_at_k"
    pass_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    modes: tuple[EvalMode, ...] = ("real",)
    tags: tuple[str, ...] = ()
    reference_answer: str | None = None
    human_review_prompts: tuple[str, ...] = ()
    setup: TaskSetupSpec = Field(default_factory=TaskSetupSpec)
    turns: tuple[ScriptedUserTurn, ...] = ()
    user_simulation: UserSimulationSpec | None = None
    deterministic_checks: tuple[DeterministicCheckSpec, ...] = ()
    rubric_dimensions: tuple[RubricDimensionSpec, ...] = ()
    reference_fixtures: ReferenceFixturesSpec = Field(
        default_factory=ReferenceFixturesSpec
    )

    @model_validator(mode="after")
    def _validate_spec_invariants(self) -> Self:
        """校验任务标识、领域、交互入口及评分维度名唯一性不变量。"""
        if not self.id.strip():
            raise ValueError("TaskSpec.id 不能为空。")
        if not self.suite.strip():
            raise ValueError("TaskSpec.suite 不能为空。")
        if not self.domain.strip():
            raise ValueError("TaskSpec.domain 不能为空。")
        if not self.description.strip():
            raise ValueError("TaskSpec.description 不能为空。")
        has_sim = self.user_simulation is not None and self.user_simulation.enabled
        if not self.turns and not has_sim:
            raise ValueError("TaskSpec 至少需要定义一条 turns 或启用 user_simulation。")
        dim_names = [dim.name for dim in self.rubric_dimensions]
        if len(set(dim_names)) != len(dim_names):
            raise ValueError("rubric_dimensions 中的维度名称不能重复。")
        return self


def parse_task_specs_toml(
    raw_text: str,
    *,
    source: str = "<toml>",
) -> tuple[TaskSpec, ...]:
    """从 UTF-8 TOML 文本解析单条 TaskSpec 或 `[[tasks]]` 多任务集合。"""
    raw_data = tomllib.loads(raw_text)
    if "tasks" not in raw_data:
        return (TaskSpec.model_validate_json(json.dumps(raw_data, default=str)),)

    raw_tasks = raw_data["tasks"]
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError(f"Expected non-empty [[tasks]] array in {source}.")
    extra_top = set(raw_data.keys()) - {"tasks", *_TOP_LEVEL_TASK_DEFAULTS}
    if extra_top:
        raise ValueError(
            f"Unsupported top-level key(s) in multi-task TOML {source}: {sorted(extra_top)!r}"
        )
    defaults = {
        key: raw_data[key] for key in _TOP_LEVEL_TASK_DEFAULTS if key in raw_data
    }
    parsed: list[TaskSpec] = []
    for idx, entry in enumerate(raw_tasks):
        if not isinstance(entry, Mapping):
            raise ValueError(
                f"Expected table at tasks[{idx}] in {source}, got {type(entry).__name__}."
            )
        merged = {**defaults, **entry}
        parsed.append(TaskSpec.model_validate_json(json.dumps(merged, default=str)))
    return tuple(parsed)


def load_task_specs_toml(path: Path) -> tuple[TaskSpec, ...]:
    """从 UTF-8 TOML 文件加载单条 TaskSpec 或 `[[tasks]]` 多任务元组。"""
    return parse_task_specs_toml(path.read_text(encoding="utf-8"), source=str(path))


def load_task_spec_toml(path: Path) -> TaskSpec:
    """从 UTF-8 TOML 文件加载并严格校验单条 TaskSpec 模型。"""
    raw_data = tomllib.loads(path.read_text(encoding="utf-8"))
    return TaskSpec.model_validate_json(json.dumps(raw_data, default=str))
