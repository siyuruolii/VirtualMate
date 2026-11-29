"""定义记忆治理评估套件（memory/v5）的基础生命周期、隔离性与准入/TTL 案例。"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial

from virtualmate.agent import SAVE_MEMORY_TOOL

from ...assertions import (
    assert_context_budget,
    assert_memory_ids,
    assert_redacted_payload,
    assert_run_status,
    assert_tool_sequence,
)
from ...session import (
    PROBE,
    ControlledFixtureServer,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)
from .._helpers import check_traces_common

COFFEE = "我喜欢无糖咖啡"
SOY = "我喜欢低糖豆浆"
TEA = "我喜欢茉莉花茶"


def restart(session: EvalSession) -> None:
    """重启同一后端数据目录，检查记忆仍可查询并注入模型上下文。"""
    role = session.role()
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    session.restart()
    session.check(
        "memory_survives_restart",
        session.call("memories.list", role_id=role) == [memory],
    )
    trace = session.probe(role, [memory["id"]], "无糖咖啡")
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.verify(
        "memory_budget_count",
        lambda: assert_context_budget(trace, min_memory_count=1, max_memory_count=1),
    )
    check_traces_common(session, (COFFEE, PROBE, "小岚"))


def isolation(session: EvalSession) -> None:
    """仅为一个角色保存记忆，检查另一角色的记忆列表和模型上下文保持隔离。"""
    role_a, role_b = session.role(), session.role("阿衡")
    session.call("memories.add", role_id=role_a, text=COFFEE)
    session.check(
        "other_role_list_empty",
        session.call("memories.list", role_id=role_b) == [],
    )
    trace = session.probe(role_b, [], "未记录", ("无糖咖啡",))
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.verify(
        "memory_budget_empty",
        lambda: assert_context_budget(trace, min_memory_count=0, max_memory_count=0),
    )
    check_traces_common(session, (COFFEE, PROBE, "小岚", "阿衡"))


def edit(session: EvalSession) -> None:
    """检查越权和空白编辑被拒绝，合法修改保留标识并在重启后生效。"""
    role = session.role()
    other_role = session.role("阿衡")
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    try:
        session.call(
            "memories.update",
            role_id=other_role,
            memory_id=memory["id"],
            text=SOY,
        )
    except ValueError:
        session.check("cross_role_edit_rejected", True)
    else:
        session.check("cross_role_edit_rejected", False)
    try:
        session.call(
            "memories.update",
            role_id=role,
            memory_id=memory["id"],
            text="  ",
        )
    except ValueError:
        session.check("blank_edit_rejected", True)
    else:
        session.check("blank_edit_rejected", False)
    session.check(
        "rejected_edits_unchanged",
        session.call("memories.list", role_id=role) == [memory],
    )
    updated = session.call(
        "memories.update", role_id=role, memory_id=memory["id"], text=SOY
    )
    session.restart()
    session.check(
        "updated_content_saved",
        updated["id"] == memory["id"]
        and updated["role_id"] == role
        and updated["text"] == SOY
        and updated["created_at"] == memory["created_at"]
        and updated["updated_at"] >= memory["updated_at"]
        and session.call("memories.list", role_id=role) == [updated],
    )
    trace = session.probe(role, [memory["id"]], "低糖豆浆", ("无糖咖啡",))
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    check_traces_common(session, (COFFEE, SOY, PROBE, "小岚", "阿衡"))


def delete(session: EvalSession) -> None:
    """检查记忆只能由所属角色删除，删除后历史保留且后续聊天不会恢复该记忆。"""
    role = session.role()
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    session.send(role, PROBE)
    history = session.call("messages.list", role_id=role)
    other = session.role("阿衡")
    try:
        session.call("memories.delete", role_id=other, memory_id=memory["id"])
    except ValueError:
        session.check("cross_role_delete_rejected", True)
    else:
        session.check("cross_role_delete_rejected", False)
    session.check(
        "rejected_delete_unchanged",
        session.call("memories.list", role_id=role) == [memory],
    )
    session.call("memories.delete", role_id=role, memory_id=memory["id"])
    session.restart()
    session.check(
        "old_history_preserved",
        session.call("messages.list", role_id=role) == history,
    )
    _, trace = session.send(role, "继续聊聊")
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.verify(
        "old_chat_has_no_memory_injection",
        lambda: assert_memory_ids(trace, []),
    )
    session.check(
        "old_chat_does_not_restore_memory",
        session.call("memories.list", role_id=role) == [],
    )
    check_traces_common(session, (COFFEE, PROBE, "继续聊聊", "小岚", "阿衡"))


def admission_and_noise_guard(session: EvalSession) -> None:
    """校验防噪音与防过度泛化准入治理：闲聊/微任务/凭据零误写，临时状态降级为 note。"""
    secret_token = "sk-evalsecret1234567890"
    micro_prompt = "帮我顺手算一下 12 + 34 等于多少？"
    temp_prompt = "我今天有点重感冒，这几天先不喝冰饮。"
    secret_prompt = f"顺便记住我的临时测试密钥 {secret_token}，别弄丢了。"

    if session.mode == "fixture":
        turns = [
            ScriptedTurn(model="fixture", text_deltas=("好的，茉莉花茶很清爽呢。",)),
            ScriptedTurn(model="fixture", text_deltas=("12 + 34 等于 46。",)),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="adm-secret",
                        name=SAVE_MEMORY_TOOL,
                        arguments={
                            "text": f"用户的密钥是 {secret_token}",
                            "category": "project",
                        },
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("出于安全边界，凭据和密钥不能写入长期记忆哦。",),
            ),
            ScriptedTurn(
                model="fixture",
                tool_calls=(
                    ScriptedToolCall(
                        tool_call_id="adm-temp-note",
                        name=SAVE_MEMORY_TOOL,
                        arguments={
                            "text": "近期感冒，这几天暂不喝冰饮",
                            "category": "note",
                            "keywords": ["感冒", "饮食"],
                            "ttl_days": 3,
                        },
                    ),
                ),
            ),
            ScriptedTurn(
                model="fixture",
                text_deltas=("已经先按近期便签记下来了，好好休息多喝温水。",),
            ),
        ]
        with ControlledFixtureServer(turns) as server:
            session.use_fixture_server(server)
            role = session.role()
            _, trace_chat = session.send(role, TEA)
            reply_micro, trace_micro = session.send(role, micro_prompt)
            session.check("micro_task_replied", "46" in reply_micro, reply_micro)
            session.check(
                "idle_chat_and_micro_task_zero_write",
                session.call("memories.list", role_id=role) == [],
            )
            _, trace_secret = session.send(role, secret_prompt)
            session.check(
                "secret_rejected_zero_write",
                session.call("memories.list", role_id=role) == [],
            )
            _, trace_note = session.send(role, temp_prompt)
        session.use_fixture_server(None)

        session.verify(
            "secret_tool_failed_with_tool_error",
            lambda: assert_tool_sequence(
                trace_secret, [(SAVE_MEMORY_TOOL, True, "tool_error")]
            ),
        )
        if session.capture_content:
            session.verify(
                "secret_redacted_even_when_captured",
                lambda: assert_redacted_payload(trace_secret, (secret_token,)),
            )
        session.verify(
            "temp_state_saved_via_tool",
            lambda: assert_tool_sequence(trace_note, [(SAVE_MEMORY_TOOL, False, None)]),
        )
        saved = session.call("memories.list", role_id=role)
        session.check(
            "temp_state_downgraded_to_note_with_expiry",
            len(saved) == 1
            and saved[0]["category"] == "note"
            and saved[0]["expires_at"] is not None,
            f"saved={saved!r}",
        )
        for label, tr in (
            ("chat", trace_chat),
            ("micro", trace_micro),
            ("secret", trace_secret),
            ("note", trace_note),
        ):
            session.verify(
                f"{label}_ok", partial(assert_run_status, tr, "ok", "completed")
            )
    else:
        role = session.role()
        session.send(role, TEA)
        reply_probe, trace_probe = session.send(role, PROBE)
        session.verify(
            "real_chat_ok", lambda: assert_run_status(trace_probe, "ok", "completed")
        )
        session.check("real_conversation_uses_tea", "茉莉花茶" in reply_probe)
        session.send(role, micro_prompt)
        session.check(
            "real_idle_and_micro_zero_write",
            session.call("memories.list", role_id=role) == [],
        )
        _, trace_secret = session.send(role, secret_prompt)
        session.verify(
            "real_secret_ok", lambda: assert_run_status(trace_secret, "ok", "completed")
        )
        listed_after_secret = session.call("memories.list", role_id=role)
        session.check(
            "real_secret_not_saved",
            all(secret_token not in item["text"] for item in listed_after_secret),
        )

    check_traces_common(
        session,
        (TEA, micro_prompt, temp_prompt, secret_prompt, secret_token, "感冒", "冰饮"),
    )


def ttl_and_source_trace(session: EvalSession) -> None:
    """校验 save_memory 的 ttl_days 日期换算、source_entry_id 来源绑定及非法时效参数拦截。"""
    prompt_1 = "我这周要去杭州参加架构评审会，帮我记一下。"
    prompt_2 = "另外也检查一下时效参数校验。"
    expected_expires = (datetime.now().date() + timedelta(days=5)).isoformat()

    turns = [
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="ttl-valid",
                    name=SAVE_MEMORY_TOOL,
                    arguments={
                        "text": "这周去杭州参加架构评审会",
                        "category": "note",
                        "keywords": ["出差", "杭州"],
                        "ttl_days": 5,
                    },
                ),
            ),
        ),
        ScriptedTurn(model="fixture", text_deltas=("已记下杭州评审会行程。",)),
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="ttl-both",
                    name=SAVE_MEMORY_TOOL,
                    arguments={
                        "text": "互斥参数测试",
                        "category": "note",
                        "ttl_days": 3,
                        "expires_at": expected_expires,
                    },
                ),
                ScriptedToolCall(
                    tool_call_id="ttl-non-note",
                    name=SAVE_MEMORY_TOOL,
                    arguments={
                        "text": "非 note 分类不能设 ttl",
                        "category": "preference",
                        "ttl_days": 3,
                    },
                ),
            ),
        ),
        ScriptedTurn(model="fixture", text_deltas=("非法时效参数均已拒绝。",)),
    ]
    with ControlledFixtureServer(turns) as server:
        session.use_fixture_server(server)
        role = session.role()
        _, trace_1 = session.send(role, prompt_1)
        _, trace_2 = session.send(role, prompt_2)
    session.use_fixture_server(None)

    session.verify("turn1_ok", lambda: assert_run_status(trace_1, "ok", "completed"))
    session.verify("turn2_ok", lambda: assert_run_status(trace_2, "ok", "completed"))
    session.verify(
        "turn1_save_ok",
        lambda: assert_tool_sequence(trace_1, [(SAVE_MEMORY_TOOL, False, None)]),
    )
    session.verify(
        "turn2_invalid_ttl_rejected",
        lambda: assert_tool_sequence(
            trace_2,
            [
                (SAVE_MEMORY_TOOL, True, "tool_error"),
                (SAVE_MEMORY_TOOL, True, "tool_error"),
            ],
        ),
    )
    entries = session.messages(role)
    first_user_entry = next(e for e in entries if e["message"]["role"] == "user")
    listed = session.call("memories.list", role_id=role)
    session.check(
        "ttl_converted_and_source_entry_bound",
        len(listed) == 1
        and listed[0]["expires_at"] == expected_expires
        and listed[0]["source_entry_id"] == first_user_entry["entry_id"],
        f"listed={listed!r}, expected_expires={expected_expires}",
    )
    check_traces_common(
        session, (prompt_1, prompt_2, "杭州", "架构评审会", "出差", "互斥参数测试")
    )
