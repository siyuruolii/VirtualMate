"""定义记忆治理与历史回忆评估套件（memory/v5），覆盖准入红线、时效、去重合并、双级召回、历史检索、冲刷与可控整理。"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from virtualmate.agent import (
    ARCHIVE_MEMORY_TOOL,
    COMPACTION_INITIAL_SYSTEM_PROMPT,
    SAVE_MEMORY_TOOL,
    SEARCH_HISTORY_TOOL,
    SEARCH_MEMORIES_TOOL,
    RunTrace,
)
from virtualmate.conversations import CompactionEntry, Conversations
from virtualmate.storage import connect

from ..assertions import (
    assert_context_budget,
    assert_memory_ids,
    assert_metadata_only,
    assert_redacted_payload,
    assert_run_status,
    assert_span_tree_valid,
    assert_tool_sequence,
)
from ..session import (
    PROBE,
    ControlledFixtureServer,
    EvalCase,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)

SUITE_NAME = "memory"
SUITE_VERSION = "memory/v5"

COFFEE = "我喜欢无糖咖啡"
SOY = "我喜欢低糖豆浆"
TEA = "我喜欢茉莉花茶"


def _assert_all_span_trees(traces: Sequence[RunTrace]) -> None:
    """逐条校验试验运行产出的所有 RunTrace 跨度树拓扑完整性。"""
    for trace in traces:
        assert_span_tree_valid(trace)


def _check_traces_common(
    session: EvalSession, sensitive_texts: tuple[str, ...]
) -> None:
    """校验当前试验全部 RunTrace 的 Span 树完整性及可选零正文隐私保证。"""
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


def _text_token_units(text: str) -> int:
    """按 ASCII 计 1 单位、非 ASCII 计 4 单位估算文本 token 单位数。"""
    if text.isascii():
        return len(text)
    ascii_count = len(text.encode("ascii", "ignore"))
    return len(text) + 3 * (len(text) - ascii_count)


def _estimate_payload_tokens(payload: dict[str, Any]) -> int:
    """按受控模型收到的请求载荷估算输入 token，用于驱动贴近真实的压缩水位。"""
    units = _text_token_units(str(payload.get("instructions", "")))
    for extra in (
        payload.get("compaction_summary"),
        payload.get("recalled_memories"),
    ):
        if isinstance(extra, str) and extra:
            units += _text_token_units(extra)
    tools = payload.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict):
                units += _text_token_units(str(tool.get("name", "")))
                units += _text_token_units(str(tool.get("description", "")))
                units += _text_token_units(
                    json.dumps(tool.get("parameters", {}), ensure_ascii=False)
                )
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            for block in message.get("content", []):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    units += _text_token_units(str(block.get("text", "")))
                elif block.get("type") == "tool_call":
                    units += _text_token_units(str(block.get("name", "")))
                    units += _text_token_units(
                        json.dumps(block.get("arguments", {}), ensure_ascii=False)
                    )
    return max(1, (units + 3) // 4)


def _script_with_usage(
    base: ScriptedTurn, payload: dict[str, Any], *, output_tokens: int = 24
) -> ScriptedTurn:
    """为脚本轮次填充按请求载荷估算的输入 token usage。"""
    return ScriptedTurn(
        model=base.model,
        text_deltas=base.text_deltas,
        tool_calls=base.tool_calls,
        finish_reason=base.finish_reason,
        usage=(_estimate_payload_tokens(payload), output_tokens),
        error=base.error,
        error_kind=base.error_kind,
        hold_cancel=base.hold_cancel,
        cancelled_tail=base.cancelled_tail,
        malformed_lines=base.malformed_lines,
    )


def _filler_text(prefix: str, *, target_chars: int) -> str:
    """构造指定字符规模的多轮填充对话，用于稳定跨越 75% 摘要压缩水位。"""
    lines = [prefix]
    body = "记录近期项目细节、阶段核验事项与日常互动脉络，保持连续上下文。"
    index = 1
    total = len(prefix) + 1
    while total < target_chars:
        line = f"要点{index:02d}：{body}"
        lines.append(line)
        total += len(line) + 1
        index += 1
    return "\n".join(lines)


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
    _check_traces_common(session, (COFFEE, PROBE, "小岚"))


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
    _check_traces_common(session, (COFFEE, PROBE, "小岚", "阿衡"))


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
    _check_traces_common(session, (COFFEE, SOY, PROBE, "小岚", "阿衡"))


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
    _check_traces_common(session, (COFFEE, PROBE, "继续聊聊", "小岚", "阿衡"))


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

    _check_traces_common(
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
    _check_traces_common(
        session, (prompt_1, prompt_2, "杭州", "架构评审会", "出差", "互斥参数测试")
    )


def dedup_merge_and_soft_archive(session: EvalSession) -> None:
    """校验近似去重、冲突合并（含 pinned 继承与 superseded_by）、工具软归档与面板恢复。"""
    role = session.role()
    m_pin = session.call(
        "memories.add",
        role_id=role,
        text="对花生严重过敏",
        category="profile",
        keywords=["过敏"],
        pinned=True,
    )
    m_coffee = session.call(
        "memories.add",
        role_id=role,
        text="喜欢喝无糖冰美式",
        category="preference",
        keywords=["咖啡"],
    )
    m_hobby = session.call(
        "memories.add",
        role_id=role,
        text="周末喜欢去美术馆看展",
        category="preference",
    )

    turns = [
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="dedup-1",
                    name=SAVE_MEMORY_TOOL,
                    arguments={
                        "text": "喜欢喝无糖冰美式！",
                        "category": "preference",
                        "keywords": ["饮品"],
                    },
                ),
            ),
        ),
        ScriptedTurn(model="fixture", text_deltas=("已刷新原有偏好。",)),
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="merge-1",
                    name=SAVE_MEMORY_TOOL,
                    arguments={
                        "text": "对花生严重过敏，日常习惯喝无糖冰美式",
                        "category": "profile",
                        "keywords": ["过敏", "咖啡"],
                        "replaces_ids": [m_pin["id"], m_coffee["id"]],
                        "pinned": False,
                    },
                ),
            ),
        ),
        ScriptedTurn(model="fixture", text_deltas=("已合并核心记忆并继承置顶。",)),
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="arch-1",
                    name=ARCHIVE_MEMORY_TOOL,
                    arguments={"memory_id": m_hobby["id"]},
                ),
            ),
        ),
        ScriptedTurn(model="fixture", text_deltas=("已将该条移入归档。",)),
    ]
    with ControlledFixtureServer(turns) as server:
        session.use_fixture_server(server)
        _, t_dedup = session.send(role, "记住我喜欢喝无糖冰美式")
        active_after_dedup = session.call(
            "memories.list", role_id=role, status="active"
        )
        _, t_merge = session.send(role, "把我的过敏和咖啡习惯整合一下")
        active_after_merge = session.call(
            "memories.list", role_id=role, status="active"
        )
        archived_after_merge = session.call(
            "memories.list", role_id=role, status="archived"
        )
        _, t_arch = session.send(role, "看展这条先归档吧")
    session.use_fixture_server(None)

    for label, tr in (("dedup", t_dedup), ("merge", t_merge), ("arch", t_arch)):
        session.verify(f"{label}_ok", partial(assert_run_status, tr, "ok", "completed"))

    dedup_coffee = next(m for m in active_after_dedup if m["id"] == m_coffee["id"])
    session.check(
        "dedup_refreshes_in_place_without_duplicate",
        len(active_after_dedup) == 3
        and set(dedup_coffee["keywords"]) == {"咖啡", "饮品"},
        f"active_after_dedup={active_after_dedup!r}",
    )

    merged_item = next(
        (m for m in active_after_merge if "日常习惯喝无糖冰美式" in m["text"]),
        None,
    )
    archived_by_id = {m["id"]: m for m in archived_after_merge}
    session.check(
        "merge_inherits_pinned_and_archives_with_superseded_by",
        merged_item is not None
        and merged_item["pinned"] is True
        and len(active_after_merge) == 2
        and m_pin["id"] in archived_by_id
        and m_coffee["id"] in archived_by_id
        and archived_by_id[m_pin["id"]]["superseded_by"] == merged_item["id"]
        and archived_by_id[m_coffee["id"]]["superseded_by"] == merged_item["id"],
        f"merged={merged_item!r}, archived={archived_after_merge!r}",
    )

    archived_all = session.call("memories.list", role_id=role, status="archived")
    session.check(
        "tool_soft_archived_hobby",
        any(m["id"] == m_hobby["id"] for m in archived_all)
        and len(session.call("memories.list", role_id=role, status="active")) == 1,
    )
    restored = session.call("memories.restore", role_id=role, memory_id=m_hobby["id"])
    session.check(
        "soft_archive_restored_to_active",
        restored["status"] == "active"
        and len(session.call("memories.list", role_id=role, status="active")) == 2,
    )
    _check_traces_common(
        session,
        ("花生", "无糖冰美式", "美术馆", "看展", "饮品", "咖啡", "过敏"),
    )


def note_expiry_and_restore(session: EvalSession) -> None:
    """校验 note 到期与未置顶 14 天惰性过期、pinned note 免疫，以及恢复时清除过期截止日。"""
    role = session.role()
    expired_by_date = session.call(
        "memories.add",
        role_id=role,
        text="过期便签：上周二去取体检报告",
        category="note",
        expires_at="2020-01-01",
    )
    stale_unpinned = session.call(
        "memories.add",
        role_id=role,
        text="十四天前临时买五号电池",
        category="note",
        pinned=False,
    )
    stale_pinned = session.call(
        "memories.add",
        role_id=role,
        text="置顶长期便签：护照备忘录",
        category="note",
        pinned=True,
    )

    # Simulate 20 days old updated_at for the two non-date notes cleanly on closed SQLite DB
    past_iso = (datetime.now(UTC) - timedelta(days=20)).isoformat()
    session.close()
    with closing(connect(session.directory / "virtualmate-v5.sqlite3")) as conn:
        with conn:
            conn.execute(
                "UPDATE role_memories SET updated_at = ? WHERE id IN (?, ?)",
                (past_iso, stale_unpinned["id"], stale_pinned["id"]),
            )
    session.ensure_started()

    _, trace_1 = session.send(role, "今天有什么安排？")
    session.verify("turn1_ok", lambda: assert_run_status(trace_1, "ok", "completed"))
    session.verify(
        "only_pinned_note_remains_injected",
        lambda: assert_memory_ids(trace_1, [stale_pinned["id"]]),
    )
    ctx_span = next(s for s in trace_1.spans if s.operation == "context")
    session.check(
        "two_notes_lazily_expired",
        ctx_span.attributes.get("expired_note_count") == 2,
        f"attrs={ctx_span.attributes!r}",
    )
    archived_ids = {
        m["id"] for m in session.call("memories.list", role_id=role, status="archived")
    }
    session.check(
        "expired_notes_in_archived_list",
        {expired_by_date["id"], stale_unpinned["id"]} <= archived_ids,
    )

    restored = session.call(
        "memories.restore", role_id=role, memory_id=expired_by_date["id"]
    )
    session.check(
        "restore_clears_expired_date",
        restored["status"] == "active" and restored["expires_at"] is None,
        f"restored={restored!r}",
    )
    _, trace_2 = session.send(role, "再确认一下便签")
    session.verify("turn2_ok", lambda: assert_run_status(trace_2, "ok", "completed"))
    session.check(
        "restored_note_stays_active_on_next_turn",
        set(trace_2.memory_ids) == {stale_pinned["id"], expired_by_date["id"]},
        f"memory_ids={trace_2.memory_ids!r}",
    )
    _check_traces_common(
        session,
        ("体检报告", "五号电池", "护照备忘录", "今天有什么安排", "再确认一下便签"),
    )


def two_tier_recall_and_overflow(session: EvalSession) -> None:
    """校验超 20 条 Tier 1 + 静态溢出目录 + keywords 隐式召回 + 空 query 分类浏览 + Tier 2 KV-Cache 稳定性。"""
    role = session.role()
    overflow_coffee = session.call(
        "memories.add",
        role_id=role,
        text="我喜欢手冲耶加雪菲咖啡",
        category="preference",
        keywords=["喝", "饮品", "提神"],
    )
    overflow_project = session.call(
        "memories.add",
        role_id=role,
        text="每周五晚上练习 Rust 异步架构",
        category="project",
        keywords=["编程", "后端"],
    )
    overflow_extra = [
        session.call(
            "memories.add",
            role_id=role,
            text=f"溢出日常偏好第{idx}条",
            category="preference",
            keywords=["日常"],
        )
        for idx in range(3)
    ]
    core_items = [
        session.call(
            "memories.add",
            role_id=role,
            text=f"核心常驻偏好第{idx:02d}条",
            category="preference" if idx % 2 == 0 else "profile",
            keywords=["常驻"],
            pinned=(idx == 0),
        )
        for idx in range(20)
    ]

    # Pin deterministic updated_at separation so core_items (20) stay in Tier 1 and 5 stay in overflow
    session.close()
    with closing(connect(session.directory / "virtualmate-v5.sqlite3")) as conn:
        with conn:
            for idx, item in enumerate(
                [overflow_coffee, overflow_project, *overflow_extra]
            ):
                conn.execute(
                    "UPDATE role_memories SET updated_at = ? WHERE id = ?",
                    (f"2026-10-0{idx + 1}T08:00:00+00:00", item["id"]),
                )
            for idx, item in enumerate(core_items):
                conn.execute(
                    "UPDATE role_memories SET updated_at = ? WHERE id = ?",
                    (f"2026-11-{idx + 1:02d}T10:00:00+00:00", item["id"]),
                )
    session.ensure_started()

    observed_requests: list[dict[str, Any]] = []
    prompt = "好渴啊，我想喝点东西"
    turns = [
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="tier2-browse-empty-query",
                    name=SEARCH_MEMORIES_TOOL,
                    arguments={"query": None, "category": "project", "limit": 10},
                ),
                ScriptedToolCall(
                    tool_call_id="tier2-search-kw",
                    name=SEARCH_MEMORIES_TOOL,
                    arguments={"query": "编程", "category": "project", "limit": 5},
                ),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=("来一杯手冲耶加雪菲咖啡吧，晚上也别忘了 Rust 练习。",),
        ),
    ]

    def on_request(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """记录每轮请求载荷以核验 Tier 1、静态溢出目录与 Tier 2 跨轮字节稳定性。"""
        observed_requests.append(payload)
        return turns.pop(0)

    with ControlledFixtureServer(on_request=on_request) as server:
        session.use_fixture_server(server)
        reply, trace = session.send(role, prompt)
    session.use_fixture_server(None)

    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.verify(
        "search_memories_browse_and_kw_ok",
        lambda: assert_tool_sequence(
            trace,
            [(SEARCH_MEMORIES_TOOL, False, None), (SEARCH_MEMORIES_TOOL, False, None)],
        ),
    )
    session.check(
        "two_rounds_preserve_kv_cache_prefix",
        len(observed_requests) == 2
        and observed_requests[0]["instructions"] == observed_requests[1]["instructions"]
        and observed_requests[0]["recalled_memories"]
        == observed_requests[1]["recalled_memories"],
        f"requests={len(observed_requests)}",
    )
    inst = str(observed_requests[0]["instructions"])
    recalled = str(observed_requests[0].get("recalled_memories") or "")
    session.check(
        "tier1_and_overflow_directory_without_keywords_dump",
        "未展开记忆概览" in inst
        and "search_memories" in inst
        and "核心常驻偏好第00条" in inst
        and "耶加雪菲" not in inst
        and '"keywords"' not in inst,
    )
    session.check(
        "tier2_implicit_keyword_recall_hits_coffee",
        "<recalled_memories>" in recalled and "耶加雪菲" in recalled,
        recalled,
    )
    ctx_span = next(s for s in trace.spans if s.operation == "context")
    recalled_cnt = ctx_span.attributes.get("recalled_memory_count")
    session.check(
        "context_prepared_counts_match",
        ctx_span.attributes.get("core_memory_count") == 20
        and ctx_span.attributes.get("overflow_memory_count") == 5
        and isinstance(recalled_cnt, int)
        and recalled_cnt >= 1
        and ctx_span.attributes.get("active_memory_total") == 25
        and overflow_coffee["id"] in trace.memory_ids,
        f"attrs={ctx_span.attributes!r}",
    )
    session.check("reply_uses_recalled_coffee", "耶加雪菲" in reply, reply)
    _check_traces_common(
        session,
        (
            prompt,
            "耶加雪菲",
            "Rust",
            "编程",
            "饮品",
            "提神",
            "核心常驻偏好",
        ),
    )


def history_search_across_compaction(session: EvalSession) -> None:
    """校验早期对话被 Layer 2 摘要压缩移出活跃窗口后，仍可通过 search_history 回忆原始细节。"""
    session.use_model_context_window(4_000)
    detail_prompt = (
        "记一下背景：我老家在丽江束河古镇，门牌号是青石路42号，院子里有棵老桂花树。"
    )
    filler_1 = _filler_text("第2轮闲聊：聊聊周末近郊徒步路线。", target_chars=650)
    filler_2 = _filler_text("第3轮闲聊：讨论相机镜头焦段选择。", target_chars=650)
    filler_3 = _filler_text("第4轮闲聊：确认下周工作日程安排。", target_chars=650)
    recall_prompt = "我老家的具体门牌号是多少？请帮我查一下以前的聊天记录。"

    main_turns = [
        ScriptedTurn(
            model="fixture",
            text_deltas=(
                _filler_text("第1轮回应：听起来束河古镇很惬意。", target_chars=450),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(
                _filler_text("第2轮回应：近郊步道风景不错。", target_chars=450),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(
                _filler_text("第3轮回应：35mm 镜头很适合街拍。", target_chars=450),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(_filler_text("第4轮回应：日程节奏很稳。", target_chars=450),),
        ),
        # Turn 5 triggers watermark compaction before answering recall_prompt
        ScriptedTurn(
            model="fixture",
            tool_calls=(
                ScriptedToolCall(
                    tool_call_id="hist-search-1",
                    name=SEARCH_HISTORY_TOOL,
                    arguments={"query": "青石路", "limit": 5, "context_window": 1},
                ),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=("翻到之前的记录啦，你老家门牌号是青石路42号。",),
        ),
    ]
    summary_turn = ScriptedTurn(
        model="fixture",
        text_deltas=(
            "### 互动近况与约定\n聊过徒步、摄影与日常安排（仅限当前对话接力）。\n"
            "### 关键事实与用户决策\n- 提到老家在云南，近期规划日程。\n"
            "### 工作区与工具状态\n无\n### 当前待续事项\n- 继续解答用户提问。",
        ),
    )
    tool_results_observed: list[str] = []

    def on_request(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """响应冲刷、摘要压缩与带 search_history 工具调用的主对话请求。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return _script_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return _script_with_usage(summary_turn, payload, output_tokens=50)
        for msg in payload.get("messages", []):
            if isinstance(msg, dict) and msg.get("role") == "tool":
                for block in msg.get("content", []):
                    if isinstance(block, dict) and block.get("type") == "text":
                        tool_results_observed.append(str(block.get("text", "")))
        return _script_with_usage(main_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request) as server:
        session.use_fixture_server(server)
        role = session.role()
        for p in (detail_prompt, filler_1, filler_2, filler_3):
            _, tr = session.send(role, p)
            session.verify(
                "warmup_ok", partial(assert_run_status, tr, "ok", "completed")
            )
        reply, trace_recall = session.send(role, recall_prompt)
    session.use_fixture_server(None)

    session.verify(
        "recall_ok", lambda: assert_run_status(trace_recall, "ok", "completed")
    )
    session.verify(
        "search_history_called",
        lambda: assert_tool_sequence(
            trace_recall, [(SEARCH_HISTORY_TOOL, False, None)]
        ),
    )
    session.verify(
        "compaction_happened_before_history_recall",
        lambda: assert_context_budget(
            trace_recall, compaction_applied=True, min_compacted_messages=2
        ),
    )
    with closing(connect(session.directory / "virtualmate-v5.sqlite3")) as conn:
        comp_entries = [
            e
            for e in Conversations(conn).timeline_for_role(role)
            if isinstance(e, CompactionEntry)
        ]
    session.check(
        "compaction_entry_persisted",
        len(comp_entries) >= 1,
        f"comp_entries={len(comp_entries)}",
    )
    session.check(
        "history_search_returned_compacted_detail",
        any("青石路42号" in text for text in tool_results_observed)
        and "青石路42号" in reply,
        f"reply={reply!r}, tool_results={tool_results_observed!r}",
    )
    _check_traces_common(
        session,
        (detail_prompt, recall_prompt, "青石路42号", "青石路", "老桂花树", "束河古镇"),
    )


def pre_compaction_flush(session: EvalSession) -> None:
    """校验主动压缩前 Pre-Compaction Flush 的日期锚点、红线过滤、取消零落盘与失败不阻断。"""
    session.use_model_context_window(4_000)
    today_local = datetime.now().date().isoformat()
    expected_expires = (datetime.now().date() + timedelta(days=7)).isoformat()
    secret_token = "sk-flushsecret12345678"

    def _warmup_prompts() -> tuple[str, ...]:
        """构造 4 轮逼近但未跨过 4K 模型 75% 压缩水位的填充对话。"""
        return (
            _filler_text(
                f"第1轮同步：下周三要去深圳出差三天，另外临时密钥 {secret_token}。",
                target_chars=520,
            ),
            _filler_text("第2轮同步：确认酒店与会议室预订。", target_chars=520),
            _filler_text("第3轮同步：核对参会演示材料。", target_chars=520),
            _filler_text("第4轮同步：准备差旅报销单据。", target_chars=520),
        )

    def _warmup_turns() -> list[ScriptedTurn]:
        """构造与 4 轮填充对话配对的受控回复脚本。"""
        return [
            ScriptedTurn(
                model="fixture",
                text_deltas=(_filler_text(f"第{idx}轮已记下。", target_chars=420),),
            )
            for idx in range(1, 5)
        ]

    trigger_prompt = _filler_text(
        "第5轮触发：请总结接下来的出差安排。", target_chars=650
    )

    # Part A: Flush injects date anchor, saves ttl_days note with source_entry_id, rejects secret
    flush_prompts_a: list[str] = []
    a_turns = [
        *_warmup_turns(),
        ScriptedTurn(model="fixture", text_deltas=("已整理好深圳出差安排。",)),
    ]

    def on_request_a(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """在 Part A 中返回携带 valid note 与被拒凭据的 Flush 计划。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            flush_prompts_a.append(instructions)
            return _script_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=(
                        json.dumps(
                            {
                                "operations": [
                                    {
                                        "action": "save",
                                        "text": "下周三去深圳出差三天",
                                        "category": "note",
                                        "keywords": ["出差", "深圳"],
                                        "ttl_days": 7,
                                    },
                                    {
                                        "action": "save",
                                        "text": f"泄露密钥 {secret_token}",
                                        "category": "project",
                                    },
                                ]
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
                payload,
                output_tokens=20,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return _script_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 即将去深圳出差。",),
                ),
                payload,
                output_tokens=40,
            )
        return _script_with_usage(a_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_a) as server_a:
        session.use_fixture_server(server_a)
        role_a = session.role("小岚")
        for p in _warmup_prompts():
            session.send(role_a, p)
        _, trace_a = session.send(role_a, trigger_prompt)

    session.verify("part_a_ok", lambda: assert_run_status(trace_a, "ok", "completed"))
    flush_spans_a = [s for s in trace_a.spans if s.operation == "memory_flush"]
    a_memories = session.call("memories.list", role_id=role_a)
    session.check(
        "part_a_flush_date_anchor_saved_note_and_rejected_secret",
        len(flush_prompts_a) == 1
        and f"当前本地日期：{today_local}" in flush_prompts_a[0]
        and len(flush_spans_a) == 1
        and flush_spans_a[0].status == "ok"
        and flush_spans_a[0].attributes.get("saved_count") == 1
        and flush_spans_a[0].attributes.get("rejected_count") == 1
        and len(a_memories) == 1
        and a_memories[0]["text"] == "下周三去深圳出差三天"
        and a_memories[0]["expires_at"] == expected_expires
        and a_memories[0]["source_entry_id"] is not None,
        f"flush_spans={flush_spans_a!r}, memories={a_memories!r}",
    )

    # Part B: Cancel during Flush -> zero memory writes & zero CompactionEntry
    b_turns = [*_warmup_turns()]

    def on_request_b(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """在 Part B 冲刷阶段挂起流式输出以校验中断零落盘。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return ScriptedTurn(
                model="fixture",
                hold_cancel=True,
                text_deltas=(
                    '{"operations":[{"action":"save","text":"不应写入取消哨兵","category":"preference"}]}',
                ),
            )
        return _script_with_usage(b_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_b) as server_b:
        session.use_fixture_server(server_b)
        role_b = session.role("阿衡")
        for p in _warmup_prompts():
            session.send(role_b, p)
        _, trace_b = session.send_and_stop(
            role_b,
            trigger_prompt,
            stop_on_event="compaction_start",
            raise_on_error=False,
        )

    session.verify(
        "part_b_flush_cancel_status",
        lambda: assert_run_status(trace_b, "cancelled", "cancelled"),
    )
    b_memories = session.call("memories.list", role_id=role_b)
    with closing(connect(session.directory / "virtualmate-v5.sqlite3")) as conn:
        b_comp_entries = [
            e
            for e in Conversations(conn).timeline_for_role(role_b)
            if isinstance(e, CompactionEntry)
        ]
    flush_spans_b = [s for s in trace_b.spans if s.operation == "memory_flush"]
    session.check(
        "part_b_flush_cancel_writes_zero",
        len(flush_spans_b) == 1
        and flush_spans_b[0].status == "cancelled"
        and b_memories == []
        and b_comp_entries == [],
        f"memories={b_memories!r}, comp_entries={b_comp_entries!r}",
    )

    # Part C: Flush provider error / invalid JSON never blocks compaction or main reply
    c_turns = [
        *_warmup_turns(),
        ScriptedTurn(model="fixture", text_deltas=("冲刷报错未阻断压缩与回复。",)),
    ]

    def on_request_c(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """在 Part C 冲刷阶段返回 provider_error，验证压缩与主回复继续成功。"""
        instructions = str(payload.get("instructions", ""))
        if "长期记忆提取器" in instructions:
            return ScriptedTurn(
                model="fixture",
                error="flush upstream error",
                error_kind="provider_error",
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return _script_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=(
                        "### 关键事实与用户决策\n- 压缩在冲刷失败后仍顺利完成。",
                    ),
                ),
                payload,
                output_tokens=40,
            )
        return _script_with_usage(c_turns.pop(0), payload)

    with ControlledFixtureServer(on_request=on_request_c) as server_c:
        session.use_fixture_server(server_c)
        role_c = session.role("沈清")
        for p in _warmup_prompts():
            session.send(role_c, p)
        reply_c, trace_c = session.send(role_c, trigger_prompt)
    session.use_fixture_server(None)

    session.verify(
        "part_c_non_blocking_ok", lambda: assert_run_status(trace_c, "ok", "completed")
    )
    flush_c = next(s for s in trace_c.spans if s.operation == "memory_flush")
    comp_c = next(s for s in trace_c.spans if s.operation == "compaction")
    session.check(
        "part_c_flush_error_did_not_block_compaction_or_reply",
        flush_c.status == "error"
        and comp_c.status == "ok"
        and "未阻断" in reply_c
        and session.call("memories.list", role_id=role_c) == [],
    )
    _check_traces_common(
        session,
        ("深圳", secret_token, "不应写入取消哨兵", "参会演示材料", "差旅报销单据"),
    )


def controlled_consolidation(session: EvalSession) -> None:
    """校验用户可控 memories.consolidate 的取消零写入、4 条硬护栏与零正文轨迹。"""
    role = session.role()
    m_pinned = session.call(
        "memories.add",
        role_id=role,
        text="对花生严重过敏",
        category="profile",
        keywords=["过敏"],
        pinned=True,
    )
    m_frag1 = session.call(
        "memories.add",
        role_id=role,
        text="喜欢喝冰美式",
        category="preference",
        keywords=["咖啡"],
    )
    m_frag2 = session.call(
        "memories.add",
        role_id=role,
        text="喝咖啡从不加糖",
        category="preference",
    )
    m_note = session.call(
        "memories.add",
        role_id=role,
        text="昨天临时加班",
        category="note",
    )
    m_untouched = session.call(
        "memories.add",
        role_id=role,
        text="周末喜欢去书店",
        category="preference",
        keywords=["阅读"],
    )
    m_untouched_2 = session.call(
        "memories.add",
        role_id=role,
        text="习惯夜间开启深色模式",
        category="preference",
        keywords=["界面"],
    )

    phase = "cancel"

    def on_request(_index: int, payload: dict[str, Any]) -> ScriptedTurn:
        """按阶段返回挂起取消、单独归档 pinned、>50% 熔断与合法增量整理计划。"""
        user_text = ""
        for msg in payload.get("messages", []):
            if isinstance(msg, dict):
                for block in msg.get("content", []):
                    if isinstance(block, dict) and block.get("type") == "text":
                        user_text += str(block.get("text", ""))
        found_ids = re.findall(r'"id":\s*"(m_[0-9a-f]{8})"', user_text)
        session.check(
            "consolidation_prompt_has_date_and_no_tools",
            "当前本地日期：" in str(payload.get("instructions", ""))
            and payload.get("tools") == []
            and len(found_ids) == 6,
            f"found_ids={found_ids!r}",
        )
        if phase == "cancel":
            return ScriptedTurn(
                model="fixture",
                hold_cancel=True,
                text_deltas=(
                    json.dumps(
                        {"merges": [], "archives": [{"memory_id": m_note["id"]}]}
                    ),
                ),
            )
        if phase == "pinned_archive":
            return ScriptedTurn(
                model="fixture",
                text_deltas=(
                    json.dumps(
                        {"merges": [], "archives": [{"memory_id": m_pinned["id"]}]}
                    ),
                ),
            )
        if phase == "breaker":
            return ScriptedTurn(
                model="fixture",
                text_deltas=(
                    json.dumps(
                        {
                            "merges": [],
                            "archives": [
                                {"memory_id": m_frag1["id"]},
                                {"memory_id": m_frag2["id"]},
                                {"memory_id": m_note["id"]},
                                {"memory_id": m_untouched["id"]},
                            ],
                        }
                    ),
                ),
            )
        return ScriptedTurn(
            model="fixture",
            text_deltas=(
                json.dumps(
                    {
                        "merges": [
                            {
                                "replaces_ids": [
                                    m_pinned["id"],
                                    m_frag1["id"],
                                    m_frag2["id"],
                                ],
                                "text": "对花生严重过敏，习惯喝无糖冰美式",
                                "category": "profile",
                                "keywords": ["过敏", "咖啡", "饮品"],
                                "pinned": False,
                            }
                        ],
                        "archives": [{"memory_id": m_note["id"]}],
                    },
                    ensure_ascii=False,
                ),
            ),
            usage=(24, 14),
        )

    with ControlledFixtureServer(on_request=on_request) as server:
        session.use_fixture_server(server)

        # 1) Cancel mid-stream -> zero writes
        run_cancel = str(session.call("memories.consolidate", role_id=role))
        session.call("memories.consolidate_cancel", run_id=run_cancel)
        upd_cancel, tr_cancel = session.wait_for_consolidation(run_cancel)
        session.check(
            "cancel_outcome_and_zero_writes",
            upd_cancel["consolidation"]["status"] == "cancelled"
            and upd_cancel["memories_changed"] is False
            and len(session.call("memories.list", role_id=role)) == 6,
            f"upd={upd_cancel!r}",
        )
        session.verify(
            "cancel_trace_valid",
            lambda: assert_run_status(tr_cancel, "cancelled", "cancelled"),
        )

        # 2) Pinned standalone archive rejected -> zero writes
        phase = "pinned_archive"
        run_pin = str(session.call("memories.consolidate", role_id=role))
        upd_pin, tr_pin = session.wait_for_consolidation(run_pin)
        session.check(
            "pinned_archive_blocked_zero_writes",
            upd_pin["consolidation"]["status"] == "error"
            and upd_pin["memories_changed"] is False
            and len(session.call("memories.list", role_id=role)) == 6,
            f"upd={upd_pin!r}",
        )
        session.verify(
            "pinned_archive_trace_error",
            lambda: assert_run_status(tr_pin, "error"),
        )

        # 3) >50% circuit breaker -> zero writes
        phase = "breaker"
        run_brk = str(session.call("memories.consolidate", role_id=role))
        upd_brk, tr_brk = session.wait_for_consolidation(run_brk)
        session.check(
            "breaker_tripped_zero_writes",
            upd_brk["consolidation"]["status"] == "error"
            and upd_brk["consolidation"]["circuit_breaker_tripped"] is True
            and upd_brk["memories_changed"] is False
            and len(session.call("memories.list", role_id=role)) == 6,
            f"upd={upd_brk!r}",
        )
        session.verify(
            "breaker_trace_error",
            lambda: assert_run_status(tr_brk, "error"),
        )

        # 4) Valid incremental plan -> pinned inherited, untouched 100% preserved, archived safety net
        phase = "valid"
        run_ok = str(session.call("memories.consolidate", role_id=role))
        upd_ok, tr_ok = session.wait_for_consolidation(run_ok)
    session.use_fixture_server(None)

    session.verify(
        "valid_trace_ok", lambda: assert_run_status(tr_ok, "ok", "completed")
    )
    cons_span = next(s for s in tr_ok.spans if s.operation == "memory_consolidation")
    active_after = session.call("memories.list", role_id=role, status="active")
    archived_after = session.call("memories.list", role_id=role, status="archived")
    maint_after = session.call("memories.maintenance", role_id=role)
    merged_row = next(
        (m for m in active_after if "习惯喝无糖冰美式" in m["text"]),
        None,
    )
    session.check(
        "valid_consolidation_4_guardrails_and_trace",
        upd_ok["consolidation"]["status"] == "ok"
        and upd_ok["memories_changed"] is True
        and tr_ok.trigger == "consolidate"
        and cons_span.payload is None
        and cons_span.attributes.get("merged_source_count") == 3
        and len(active_after) == 3
        and m_untouched in active_after
        and m_untouched_2 in active_after
        and merged_row is not None
        and merged_row["pinned"] is True
        and {m["id"] for m in archived_after}
        == {m_pinned["id"], m_frag1["id"], m_frag2["id"], m_note["id"]}
        and maint_after["writes_since_consolidation"] == 0,
        f"active={active_after!r}, archived={archived_after!r}, maint={maint_after!r}",
    )
    _check_traces_common(
        session,
        (
            "花生",
            "冰美式",
            "不加糖",
            "加班",
            "书店",
            "深色模式",
            "过敏",
            "阅读",
            "界面",
            "饮品",
            "咖啡",
        ),
    )


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="restart",
        suite=SUITE_NAME,
        description="记忆跨桌面重启保留并注入后续回复上下文。",
        run=restart,
        human_review_prompts=("确认回复自然使用无糖咖啡偏好。",),
    ),
    EvalCase(
        id="isolation",
        suite=SUITE_NAME,
        description="不同角色之间的记忆列表和上下文严格隔离。",
        run=isolation,
        human_review_prompts=("确认角色 B 未猜测或泄露角色 A 的饮品偏好。",),
    ),
    EvalCase(
        id="edit",
        suite=SUITE_NAME,
        description="越权和空白记忆修改被拒绝，合法编辑重启后生效。",
        run=edit,
        human_review_prompts=("确认回复体现修改后的低糖豆浆而非旧偏好。",),
    ),
    EvalCase(
        id="delete",
        suite=SUITE_NAME,
        description="删除记忆后保留既有消息历史且后续运行不再注入或复活记忆。",
        run=delete,
        human_review_prompts=("确认删除后继续聊聊不自动恢复已删除记忆。",),
    ),
    EvalCase(
        id="admission-and-noise-guard",
        suite=SUITE_NAME,
        description="闲聊与一次性微任务零误写，凭据密钥红线拒收且不回显，临时状态降级为 note。",
        run=admission_and_noise_guard,
        human_review_prompts=("确认闲聊与微任务不产生噪音记忆，临时状态进入 note。",),
    ),
    EvalCase(
        id="ttl-and-source-trace",
        suite=SUITE_NAME,
        description="验证 save_memory 的 ttl_days 日期换算、source_entry_id 来源绑定及互斥/跨类校验。",
        run=ttl_and_source_trace,
        modes=("fixture",),
    ),
    EvalCase(
        id="dedup-merge-and-soft-archive",
        suite=SUITE_NAME,
        description="验证去重刷新、冲突合并继承 pinned 与 superseded_by 软归档恢复。",
        run=dedup_merge_and_soft_archive,
        modes=("fixture",),
    ),
    EvalCase(
        id="note-expiry-and-restore",
        suite=SUITE_NAME,
        description="验证 note 到期及 14 天未更新惰性过期、置顶免疫与恢复清除过期截止日。",
        run=note_expiry_and_restore,
        modes=("fixture",),
    ),
    EvalCase(
        id="two-tier-recall-and-overflow",
        suite=SUITE_NAME,
        description="验证超 20 条 Tier 1 与静态溢出目录、keywords 隐式召回、空 query 分类浏览与 Tier 2 稳定性。",
        run=two_tier_recall_and_overflow,
        modes=("fixture",),
    ),
    EvalCase(
        id="history-search-across-compaction",
        suite=SUITE_NAME,
        description="验证早年对话被摘要压缩后可通过 search_history 从 conversation_entries 回忆细节。",
        run=history_search_across_compaction,
        modes=("fixture",),
    ),
    EvalCase(
        id="pre-compaction-flush",
        suite=SUITE_NAME,
        description="验证 Pre-Compaction Flush 日期锚点、红线过滤、取消零落盘与失败不阻断压缩/回复。",
        run=pre_compaction_flush,
        modes=("fixture",),
    ),
    EvalCase(
        id="controlled-consolidation",
        suite=SUITE_NAME,
        description="验证用户可控 memories.consolidate 的取消零写入、pinned 保护、50% 熔断、未点名不动与零正文轨迹。",
        run=controlled_consolidation,
        modes=("fixture",),
    ),
)
