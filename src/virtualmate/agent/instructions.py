"""组装单次 Agent 运行的角色系统指令，保持与业务角色存储模块解耦。"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from .memory import Memory, format_memories_section

_CLOSING_EXAMPLE_DIALOGUE_TAG = re.compile(r"</example_dialogue>", re.IGNORECASE)
_CLOSING_PERSONA_UPDATE_TAG = re.compile(r"</persona_update>", re.IGNORECASE)

type PersonaUpdateField = Literal["name", "soul", "relationship", "example_dialogue"]

_PERSONA_FIELD_ORDER: tuple[PersonaUpdateField, ...] = (
    "name",
    "soul",
    "relationship",
    "example_dialogue",
)
_PERSONA_FIELD_LABELS: dict[PersonaUpdateField, str] = {
    "name": "角色名称",
    "soul": "角色灵魂",
    "relationship": "与用户的关系与称呼",
    "example_dialogue": "说话示例",
}


@dataclass(frozen=True)
class RoleProfile:
    """单次 Agent 运行所需的角色设定投影，与 roles 业务模块解耦。"""

    name: str
    soul: str
    relationship: str | None = None
    example_dialogue: str | None = None


def build_instructions(
    role: RoleProfile,
    *,
    memories: Sequence[Memory] = (),
    overflow_memories: Sequence[Memory] = (),
    has_tools: bool = False,
) -> str:
    """按固定段落顺序组装系统指令，按需注入工具引导、关系、示例和记忆（含静态溢出目录）。"""
    opening = (
        f"你是「{role.name}」。请始终以该角色的身份、性格、口吻和视角自然对话，"
        "不要跳出角色，也不要以“作为 AI 语言模型”等机械身份自称。"
    )
    if has_tools:
        opening += (
            "需要查证实时信息或执行用户委托的任务时，请调用可用工具获取真实结果；"
            f"拿到结果后继续保持「{role.name}」的口吻自然回复，"
            "不要编造工具输出，也不要切换为机械客服腔。"
        )

    sections = [opening, f"## 角色灵魂\n{role.soul}"]

    if role.relationship:
        sections.append(f"## 与用户的关系与称呼\n{role.relationship}")

    if role.example_dialogue:
        escaped_example_dialogue = _CLOSING_EXAMPLE_DIALOGUE_TAG.sub(
            r"<\/example_dialogue>",
            role.example_dialogue,
        )
        sections.append(
            "## 说话示例\n"
            "以下示例仅用于示范你的说话方式（口吻、节奏与用词习惯），"
            "完全属于虚构风格样本，并非你与用户的真实经历。"
            "回复时只能学习其表达风格，严禁提及、引用、延续示例中的任何具体事件、物品、地点或约定，也不要照抄原句：\n"
            f"<example_dialogue>\n{escaped_example_dialogue}\n</example_dialogue>"
        )

    memory_section = format_memories_section(
        memories, overflow_memories=overflow_memories
    )
    if memory_section is not None:
        sections.append(memory_section)

    return "\n\n".join(sections)


def format_persona_update_section(
    *,
    changed_fields: Sequence[PersonaUpdateField],
    name: str,
    relationship: str | None = None,
) -> str | None:
    """将角色人设变更渲染为轻量 <persona_update> 过渡锚点，仅轻锚定变更后的名称与关系。"""
    seen = set(changed_fields)
    ordered = tuple(field for field in _PERSONA_FIELD_ORDER if field in seen)
    if not ordered:
        return None

    labels = "、".join(_PERSONA_FIELD_LABELS[field] for field in ordered)
    lines = [
        "<persona_update>",
        f"【角色设定已更新】本次变更项：{labels}。",
    ]
    if "name" in ordered:
        escaped_name = _CLOSING_PERSONA_UPDATE_TAG.sub(
            r"<\/persona_update>", name.strip()
        )
        lines.append(f"最新角色名称：{escaped_name}")
    if "relationship" in ordered:
        if relationship is not None and relationship.strip():
            escaped_relationship = _CLOSING_PERSONA_UPDATE_TAG.sub(
                r"<\/persona_update>", relationship.strip()
            )
            lines.append(f"最新关系与称呼：{escaped_relationship}")
        else:
            lines.append(
                "最新关系与称呼：（已清除专属关系称呼设定，请按当前角色灵魂自然称呼）"
            )
    lines.append(
        "此前的历史对话仅保留事实上下文参考；请不要沿用此前回复中的旧称呼、旧关系定位或旧说话风格，"
        "从本条消息起严格按照最新系统指令中的角色设定自然回复，且不要提及或复述本条提示本身。"
    )
    lines.append("</persona_update>")
    return "\n".join(lines)
