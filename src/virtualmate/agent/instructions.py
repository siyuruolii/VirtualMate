"""组装单次 Agent 运行的角色系统指令，保持与业务角色存储模块解耦。"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .memory import Memory, format_memories_section

_CLOSING_EXAMPLE_DIALOGUE_TAG = re.compile(r"</example_dialogue>", re.IGNORECASE)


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
