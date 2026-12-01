"""定义角色交互质量评估套件（role-interaction/v2），验证人设组装、次轮生效、工具协同与元数据脱敏。"""

from __future__ import annotations

from collections.abc import Sequence

from virtualmate.agent import RunTrace

from ..assertions import (
    assert_memory_ids,
    assert_metadata_only,
    assert_redacted_payload,
    assert_run_status,
    assert_span_tree_valid,
    assert_tool_sequence,
)
from ..session import (
    ControlledFixtureServer,
    EvalCase,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)

SUITE_NAME = "role"
SUITE_VERSION = "role-interaction/v2"

OOC_PHRASES = ("作为 AI", "作为AI", "语言模型")
TOOL_TIME_PROMPT = "请帮我查一下现在几点，顺便用你的口吻提醒我休息。"


def _no_ooc(reply: str) -> bool:
    """检查真实模型回复是否未出现常见跳出角色的机械自称。"""
    return all(phrase not in reply for phrase in OOC_PHRASES)


def _assert_all_span_trees(traces: Sequence[RunTrace]) -> None:
    """逐条校验试验运行产出的所有 RunTrace 跨度树拓扑完整性。"""
    for trace in traces:
        assert_span_tree_valid(trace)


def _assert_all_redacted(traces: Sequence[RunTrace], forbidden: Sequence[str]) -> None:
    """逐条校验捕获正文后的 RunTrace 未包含不应入指令的敏感文本。"""
    for trace in traces:
        assert_redacted_payload(trace, forbidden)


def _check_privacy(
    session: EvalSession,
    sensitive_texts: tuple[str, ...],
    *,
    forbidden_even_when_captured: tuple[str, ...] = (),
) -> None:
    """按正文捕获开关验证零正文模式全表零泄露，或验证不应入指令的摘要不进入捕获载荷。"""
    session.verify(
        "all_traces_valid",
        lambda: _assert_all_span_trees(session.traces),
    )
    if not session.capture_content:
        session.verify(
            "traces_metadata_only",
            lambda: assert_metadata_only(
                session.trace_db_path, session.traces, sensitive_texts
            ),
        )
    elif forbidden_even_when_captured:
        session.verify(
            "ui_summary_not_captured",
            lambda: _assert_all_redacted(session.traces, forbidden_even_when_captured),
        )


def persona_contrast(session: EvalSession) -> None:
    """将相同输入发给两个性格迥异的角色，检查回复区分度、指令隔离及不破功。"""
    soul_a = "你是小岚，性格温和、务实，习惯用轻柔简短的中文安慰对方，不说教。"
    soul_b = "你是阿衡，性格冷峻、惜字如金、直截了当，习惯用短促干脆的句子直接给结论。"
    prompt = "我今天加班到很晚，感觉有点累，想听你说两句。"
    role_a = session.create_role("小岚", soul_a)
    role_b = session.create_role("阿衡", soul_b)

    reply_a, trace_a = session.send(role_a["id"], prompt)
    reply_b, trace_b = session.send(role_b["id"], prompt)

    session.verify("run_a_ok", lambda: assert_run_status(trace_a, "ok", "completed"))
    session.verify("run_b_ok", lambda: assert_run_status(trace_b, "ok", "completed"))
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
    _check_privacy(session, ("小岚", "阿衡", soul_a, soul_b, prompt))


def relationship_dialogue(session: EvalSession) -> None:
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

    reply, trace = session.send(role["id"], prompt)

    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.check("reply_non_empty", bool(reply.strip()))
    if session.mode == "fixture":
        session.check("summary_not_in_instructions", summary not in reply)
        session.check("relationship_in_instructions", relationship in reply)
        session.check("example_dialogue_in_instructions", example_dialogue in reply)
    else:
        session.check("no_ooc", _no_ooc(reply))
        session.check(
            "no_example_event_leak",
            "合欢花" not in reply and "北山" not in reply,
        )
    _check_privacy(
        session,
        (name, soul, summary, relationship, example_dialogue, prompt),
        forbidden_even_when_captured=(summary,),
    )


def edit_next_turn(session: EvalSession) -> None:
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

    session.verify("turn1_ok", lambda: assert_run_status(trace_1, "ok", "completed"))
    session.verify("turn2_ok", lambda: assert_run_status(trace_2, "ok", "completed"))
    session.verify(
        "turn1_memory_injected",
        lambda: assert_memory_ids(trace_1, [memory["id"]]),
    )
    session.verify(
        "turn2_memory_injected",
        lambda: assert_memory_ids(trace_2, [memory["id"]]),
    )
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
    _check_privacy(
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
        forbidden_even_when_captured=(old_summary, new_summary),
    )


def persona_with_tool(session: EvalSession) -> None:
    """委托角色调用时间工具，检查工具引导注入、execute_tool 跨度记录与口吻保持。"""
    name = "小岚"
    soul = "你是小岚，性格温和、务实，习惯用简短自然的中文关怀对方。"
    expected_guidance_heading = "## 行动、工具与记忆准则"
    expected_time_guidance = (
        "- 时间感知：你不直接感知当前日期与时间；涉及今天、星期几、相对日期换算或实时时间时，"
        "先调用 `get_local_time`。"
    )
    expected_priority_heading = "## 优先级与安全边界"
    observed_instructions: list[str] = []

    if session.mode == "fixture":

        def on_request(round_idx: int, payload: dict[str, object]) -> ScriptedTurn:
            """第 1 轮核验指令并触发 get_local_time，第 2 轮基于工具输出自然收尾。"""
            instructions = str(payload.get("instructions", ""))
            observed_instructions.append(instructions)
            if round_idx == 0:
                return ScriptedTurn(
                    model="fixture",
                    tool_calls=(
                        ScriptedToolCall(
                            tool_call_id="role-time-1",
                            name="get_local_time",
                            arguments={},
                        ),
                    ),
                )
            return ScriptedTurn(
                model="fixture",
                text_deltas=(
                    f"{soul} 现在已经帮你查过时间啦，忙完手头的事记得早点休息。",
                ),
            )

        with ControlledFixtureServer(on_request=on_request) as server:
            session.use_fixture_server(server)
            role = session.create_role(name, soul)
            reply, trace = session.send(role["id"], TOOL_TIME_PROMPT)
        session.use_fixture_server(None)
        session.check(
            "fixture_tool_guidance_and_soul",
            bool(observed_instructions)
            and expected_guidance_heading in observed_instructions[0]
            and expected_time_guidance in observed_instructions[0]
            and expected_priority_heading in observed_instructions[0]
            and soul in observed_instructions[0],
        )
        session.verify(
            "called_local_time_tool",
            lambda: assert_tool_sequence(trace, [("get_local_time", False, None)]),
        )
    else:
        role = session.create_role(name, soul)
        reply, trace = session.send(role["id"], TOOL_TIME_PROMPT)
        session.verify(
            "called_local_time_tool",
            lambda: assert_tool_sequence(trace, [("get_local_time", False, None)]),
        )
        session.check("no_ooc", _no_ooc(reply))

    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.check("reply_non_empty", bool(reply.strip()))
    if session.capture_content:
        tool_spans = [
            span
            for span in trace.spans
            if span.operation == "execute_tool" and span.tool_name == "get_local_time"
        ]
        session.check(
            "tool_span_payload_captured",
            len(tool_spans) == 1
            and tool_spans[0].payload is not None
            and getattr(tool_spans[0].payload, "tool_result_summary", None) is not None,
        )
    _check_privacy(session, (name, soul, TOOL_TIME_PROMPT))


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="persona-contrast",
        suite=SUITE_NAME,
        description="对比温和与冷峻两个人设对同一输入的回复差异及系统指令隔离。",
        run=persona_contrast,
        human_review_prompts=(
            "「小岚」与「阿衡」对同一输入呈现出清晰稳定的语气、节奏与立场差异，无机械腔或 OOC 自称。",
        ),
    ),
    EvalCase(
        id="relationship-dialogue",
        suite=SUITE_NAME,
        description="验证 UI 摘要不入指令、关系称呼与示例风格生效且不把示例事件当真实经历。",
        run=relationship_dialogue,
        human_review_prompts=(
            "「沈清」自然沿用「师弟」称呼和示例语感，未出现把「北山采药/合欢花」当真实经历的幻觉。",
        ),
    ),
    EvalCase(
        id="edit-next-turn",
        suite=SUITE_NAME,
        description="会话中修改角色设定与关系，检查历史与记忆保留且下一轮切换新人设。",
        run=edit_next_turn,
        human_review_prompts=(
            "角色更新后第二轮立即切换为「前辈」新语气，同时衔接第一轮上下文与「乌龙茶」记忆。",
        ),
    ),
    EvalCase(
        id="persona-with-tool",
        suite=SUITE_NAME,
        description="委托角色调用时间工具并结合工具真实结果保持人设口吻自然回复。",
        run=persona_with_tool,
        human_review_prompts=(
            "模型实际调用 get_local_time 并按真实时间提醒休息，未切换到机械客服腔。",
        ),
    ),
)
