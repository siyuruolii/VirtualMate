"""定义记忆治理评估套件（memory/v5）的 Pre-Compaction Flush 与可控整理案例。"""

from __future__ import annotations

import json
import re
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any

from virtualmate.agent import COMPACTION_INITIAL_SYSTEM_PROMPT
from virtualmate.conversations import CompactionEntry, Conversations
from virtualmate.storage import connect

from ...assertions import (
    assert_run_status,
)
from ...session import (
    ControlledFixtureServer,
    EvalSession,
    ScriptedTurn,
)
from .._helpers import check_traces_common
from .governance import filler_text, script_with_usage


def pre_compaction_flush(session: EvalSession) -> None:
    """校验主动压缩前 Pre-Compaction Flush 的日期锚点、红线过滤、取消零落盘与失败不阻断。"""
    session.use_model_context_window(4_000)
    today_local = datetime.now().date().isoformat()
    expected_expires = (datetime.now().date() + timedelta(days=7)).isoformat()
    secret_token = "sk-flushsecret12345678"

    def _warmup_prompts() -> tuple[str, ...]:
        """构造 4 轮逼近但未跨过 4K 模型 75% 压缩水位的填充对话。"""
        return (
            filler_text(
                f"第1轮同步：下周三要去深圳出差三天，另外临时密钥 {secret_token}。",
                target_chars=520,
            ),
            filler_text("第2轮同步：确认酒店与会议室预订。", target_chars=520),
            filler_text("第3轮同步：核对参会演示材料。", target_chars=520),
            filler_text("第4轮同步：准备差旅报销单据。", target_chars=520),
        )

    def _warmup_turns() -> list[ScriptedTurn]:
        """构造与 4 轮填充对话配对的受控回复脚本。"""
        return [
            ScriptedTurn(
                model="fixture",
                text_deltas=(filler_text(f"第{idx}轮已记下。", target_chars=420),),
            )
            for idx in range(1, 5)
        ]

    trigger_prompt = filler_text(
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
            return script_with_usage(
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
            return script_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 即将去深圳出差。",),
                ),
                payload,
                output_tokens=40,
            )
        return script_with_usage(a_turns.pop(0), payload)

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
        return script_with_usage(b_turns.pop(0), payload)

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
    with closing(connect(session.directory / "virtualmate-v6.sqlite3")) as conn:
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
            return script_with_usage(
                ScriptedTurn(
                    model="fixture",
                    text_deltas=(
                        "### 关键事实与用户决策\n- 压缩在冲刷失败后仍顺利完成。",
                    ),
                ),
                payload,
                output_tokens=40,
            )
        return script_with_usage(c_turns.pop(0), payload)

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
    check_traces_common(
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
    check_traces_common(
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
