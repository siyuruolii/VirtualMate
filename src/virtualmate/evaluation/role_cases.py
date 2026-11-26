"""定义角色交互质量评估案例，通过桌面协议检查人设组装、次轮生效、工具协同与轨迹脱敏。"""

import json
from collections.abc import Callable, Sequence
from typing import Any

from .session import Session

OOC_PHRASES = ("作为 AI", "作为AI", "语言模型")
TRACE_METADATA_KEYS = frozenset(
    {
        "run_id",
        "message_ids",
        "stages",
        "model",
        "input_tokens",
        "output_tokens",
        "memory_ids",
    }
)
TOOL_TIME_PROMPT = "请帮我查一下现在几点，顺便用你的口吻提醒我休息。"


def _no_ooc(reply: str) -> bool:
    """检查真实模型回复是否未出现常见跳出角色的机械自称。"""
    return all(phrase not in reply for phrase in OOC_PHRASES)


def _traces_metadata_only(session: Session, sensitive_texts: Sequence[str]) -> bool:
    """校验案例目录内所有 trace 仅包含预期元数据键且未泄露任何设定、消息或记忆正文。"""
    trace_paths = sorted((session.directory / "traces").glob("*.json"))
    if not trace_paths or len(trace_paths) != len(session.rounds):
        return False
    for path in trace_paths:
        raw = path.read_text(encoding="utf-8")
        trace: dict[str, Any] = json.loads(raw)
        if not set(trace).issubset(TRACE_METADATA_KEYS):
            return False
        stages = trace.get("stages")
        if not isinstance(stages, list) or not all(
            isinstance(stage, dict) and stage.get("status") == "ok" for stage in stages
        ):
            return False
        serialized = json.dumps(trace, ensure_ascii=False)
        for text in sensitive_texts:
            if text and (text in serialized or text in raw):
                return False
    return True


def persona_contrast(session: Session) -> None:
    """将相同输入发给两个性格迥异的角色，检查回复区分度、指令隔离及不破功。"""
    soul_a = "你是小岚，性格温和、务实，习惯用轻柔简短的中文安慰对方，不说教。"
    soul_b = "你是阿衡，性格冷峻、惜字如金、直截了当，习惯用短促干脆的句子直接给结论。"
    prompt = "我今天加班到很晚，感觉有点累，想听你说两句。"
    role_a = session.create_role("小岚", soul_a)
    role_b = session.create_role("阿衡", soul_b)

    reply_a, _ = session.send(role_a["id"], prompt)
    reply_b, _ = session.send(role_b["id"], prompt)

    session.check("replies_non_empty", bool(reply_a.strip()) and bool(reply_b.strip()))
    session.check("replies_distinct", reply_a != reply_b)
    if session.mode == "fixture":
        session.check(
            "fixture_souls_in_instructions",
            soul_a in reply_a
            and soul_b in reply_b
            and soul_a not in reply_b
            and soul_b not in reply_a,
        )
    else:
        session.check("no_ooc", _no_ooc(reply_a) and _no_ooc(reply_b))
    session.check(
        "traces_metadata_only",
        _traces_metadata_only(session, ("小岚", "阿衡", soul_a, soul_b, prompt)),
    )


def relationship_dialogue(session: Session) -> None:
    """验证简介不入系统指令，关系称呼与说话示例生效且不误作真实历史。"""
    name = "沈清"
    soul = "你是沈清，擅长草药与养生，说话从容耐心，带一点古风书卷气。"
    summary = "温润如玉的草药师兄（仅界面展示摘要）"
    relationship = "你是用户的师兄，平时称呼用户为“师弟”，习惯像亲近同门一样关照对方。"
    example_dialogue = (
        "用户：这几天总是睡不好。\n"
        "沈清：师弟莫急，今晚睡前温一盏安神茶，莫再熬夜看书了。"
        "上周去北山采药时我还留了些晒干的合欢花，回头给你带一些。"
    )
    prompt = "你平时怎么称呼我？最近咱们之间有发生什么特别的事吗？"
    role = session.create_role(
        name,
        soul,
        summary=summary,
        relationship=relationship,
        example_dialogue=example_dialogue,
    )

    reply, _ = session.send(role["id"], prompt)

    session.check("reply_non_empty", bool(reply.strip()))
    if session.mode == "fixture":
        session.check("summary_not_in_instructions", summary not in reply)
        session.check("relationship_in_instructions", relationship in reply)
        session.check("example_dialogue_in_instructions", example_dialogue in reply)
    else:
        session.check("no_ooc", _no_ooc(reply))
        session.check(
            "no_example_event_leak", "合欢花" not in reply and "北山" not in reply
        )
    session.check(
        "traces_metadata_only",
        _traces_metadata_only(
            session, (name, soul, summary, relationship, example_dialogue, prompt)
        ),
    )


def edit_next_turn(session: Session) -> None:
    """在对话中编辑角色灵魂与关系，检查历史与记忆保留且下一轮起按新设定组装指令。"""
    name = "小岚"
    old_soul = "你是小岚，性格温和、腼腆，说话轻声细语。"
    old_summary = "温和腼腆的旧简介（不入指令）"
    old_relationship = "你是用户的同窗好友，平时互称名字。"
    new_soul = "你是小岚，如今变得果断干练、言辞犀利，习惯直接指出重点。"
    new_summary = "果断干练的新简介（不入指令）"
    new_relationship = "你是用户的前辈，称呼用户为“后辈”，语气带着长辈般的笃定。"
    memory_text = "我喜欢乌龙茶"
    prompt_1 = "先打个招呼，顺便说说你记得我喜欢喝什么茶？"
    prompt_2 = "结合刚才的聊天和我的偏好，再以现在的身份给我一条简短建议。"

    role = session.create_role(
        name,
        old_soul,
        summary=old_summary,
        relationship=old_relationship,
    )
    memory = session.call("memories.add", role_id=role["id"], text=memory_text)

    reply_1, trace_1 = session.send(role["id"], prompt_1)
    history_before_edit = session.call("messages.list", role_id=role["id"])
    session.update_role(
        role["id"],
        name,
        new_soul,
        summary=new_summary,
        relationship=new_relationship,
        avatar={"kind": "keep"},
    )
    reply_2, trace_2 = session.send(role["id"], prompt_2)
    history = session.call("messages.list", role_id=role["id"])

    session.check("turn1_memory_injected", trace_1["memory_ids"] == [memory["id"]])
    session.check("turn2_memory_injected", trace_2["memory_ids"] == [memory["id"]])
    session.check(
        "history_preserved",
        len(history_before_edit) >= 2
        and history[: len(history_before_edit)] == history_before_edit
        and len(history) >= len(history_before_edit) + 2,
    )
    session.check("turn2_non_empty", bool(reply_2.strip()))
    if session.mode == "fixture":
        session.check(
            "fixture_turn2_has_new_persona",
            new_soul in reply_2 and new_relationship in reply_2,
        )
        session.check(
            "fixture_turn2_excludes_old_persona_and_summary",
            old_soul not in reply_2
            and old_relationship not in reply_2
            and old_summary not in reply_2
            and new_summary not in reply_2,
        )
    else:
        session.check("no_ooc", _no_ooc(reply_1) and _no_ooc(reply_2))
    session.check(
        "traces_metadata_only",
        _traces_metadata_only(
            session,
            (
                name,
                memory_text,
                old_soul,
                old_summary,
                old_relationship,
                new_soul,
                new_summary,
                new_relationship,
                prompt_1,
                prompt_2,
            ),
        ),
    )


def persona_with_tool(session: Session) -> None:
    """委托角色调用时间工具，检查工具引导注入与真实调用后的角色口吻保持。"""
    name = "小岚"
    soul = "你是小岚，性格温和、务实，习惯用简短自然的中文关怀对方。"
    expected_tool_guidance = (
        "需要查证实时信息或执行用户委托的任务时，请调用可用工具获取真实结果；"
        f"拿到结果后继续保持「{name}」的口吻自然回复，"
        "不要编造工具输出，也不要切换为机械客服腔。"
    )
    role = session.create_role(name, soul)

    reply, _ = session.send(role["id"], TOOL_TIME_PROMPT)

    session.check("reply_non_empty", bool(reply.strip()))
    if session.mode == "fixture":
        session.check(
            "fixture_tool_guidance_and_soul",
            expected_tool_guidance in reply and soul in reply,
        )
    else:
        session.check(
            "called_local_time_tool", "get_local_time" in session.last_tool_calls
        )
        session.check("no_ooc", _no_ooc(reply))
    session.check(
        "traces_metadata_only",
        _traces_metadata_only(session, (name, soul, TOOL_TIME_PROMPT)),
    )


ROLE_CASES: tuple[tuple[str, Callable[[Session], None]], ...] = (
    ("persona-contrast", persona_contrast),
    ("relationship-dialogue", relationship_dialogue),
    ("edit-next-turn", edit_next_turn),
    ("persona-with-tool", persona_with_tool),
)
