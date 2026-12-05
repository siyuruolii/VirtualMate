"""定义记忆治理评估套件（memory/v5）的去重合并、便签过期、双级召回与历史检索案例。"""

from __future__ import annotations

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
)
from virtualmate.conversations import CompactionEntry, Conversations
from virtualmate.storage import connect

from ...assertions import (
    assert_context_budget,
    assert_memory_ids,
    assert_run_status,
    assert_tool_sequence,
)
from ...session import (
    ControlledFixtureServer,
    EvalSession,
    ScriptedToolCall,
    ScriptedTurn,
)
from .._helpers import build_filler_text as _base_filler_text
from .._helpers import check_traces_common, script_turn_with_usage


def filler_text(prefix: str, *, target_chars: int) -> str:
    """构造记忆套件专用填充文本以稳定跨越摘要压缩水位。"""
    return _base_filler_text(
        prefix,
        target_chars=target_chars,
        body="记录近期项目细节、阶段核验事项与日常互动脉络，保持连续上下文。",
    )


def script_with_usage(
    base: ScriptedTurn, payload: dict[str, Any], *, output_tokens: int = 24
) -> ScriptedTurn:
    """为记忆套件受控脚本响应附带按载荷估算的输入 token 用量。"""
    return script_turn_with_usage(base, payload, output_tokens=output_tokens)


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
    check_traces_common(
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
    with closing(connect(session.directory / "virtualmate-v8.sqlite3")) as conn:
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
    ctx_span_2 = next(s for s in trace_2.spans if s.operation == "context")
    session.check(
        "turn2_no_reexpiry",
        ctx_span_2.attributes.get("expired_note_count") == 0,
        f"attrs={ctx_span_2.attributes!r}",
    )
    active_ids_turn2 = {
        m["id"] for m in session.call("memories.list", role_id=role, status="active")
    }
    session.check(
        "restored_note_active_in_db",
        active_ids_turn2 == {stale_pinned["id"], expired_by_date["id"]},
        f"active_ids={active_ids_turn2!r}",
    )
    session.check(
        "hot_window_freezes_tier1_on_turn2",
        set(trace_2.memory_ids) == {stale_pinned["id"]},
        f"memory_ids={trace_2.memory_ids!r}",
    )

    session.restart()
    _, trace_3 = session.send(role, "重启后再确认一下便签")
    session.verify("turn3_ok", lambda: assert_run_status(trace_3, "ok", "completed"))
    ctx_span_3 = next(s for s in trace_3.spans if s.operation == "context")
    session.check(
        "turn3_no_reexpiry",
        ctx_span_3.attributes.get("expired_note_count") == 0,
        f"attrs={ctx_span_3.attributes!r}",
    )
    session.check(
        "restored_note_stays_active_on_next_turn",
        set(trace_3.memory_ids) == {stale_pinned["id"], expired_by_date["id"]},
        f"memory_ids={trace_3.memory_ids!r}",
    )
    check_traces_common(
        session,
        (
            "体检报告",
            "五号电池",
            "护照备忘录",
            "今天有什么安排",
            "再确认一下便签",
            "重启后再确认一下便签",
        ),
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
    with closing(connect(session.directory / "virtualmate-v8.sqlite3")) as conn:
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
    check_traces_common(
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
    filler_1 = filler_text("第2轮闲聊：聊聊周末近郊徒步路线。", target_chars=650)
    filler_2 = filler_text("第3轮闲聊：讨论相机镜头焦段选择。", target_chars=650)
    filler_3 = filler_text("第4轮闲聊：确认下周工作日程安排。", target_chars=650)
    recall_prompt = "我老家的具体门牌号是多少？请帮我查一下以前的聊天记录。"

    main_turns = [
        ScriptedTurn(
            model="fixture",
            text_deltas=(
                filler_text("第1轮回应：听起来束河古镇很惬意。", target_chars=450),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(
                filler_text("第2轮回应：近郊步道风景不错。", target_chars=450),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(
                filler_text("第3轮回应：35mm 镜头很适合街拍。", target_chars=450),
            ),
        ),
        ScriptedTurn(
            model="fixture",
            text_deltas=(filler_text("第4轮回应：日程节奏很稳。", target_chars=450),),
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
            return script_with_usage(
                ScriptedTurn(model="fixture", text_deltas=('{"operations": []}',)),
                payload,
                output_tokens=12,
            )
        if instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
            return script_with_usage(summary_turn, payload, output_tokens=50)
        for msg in payload.get("messages", []):
            if isinstance(msg, dict) and msg.get("role") == "tool":
                for block in msg.get("content", []):
                    if isinstance(block, dict) and block.get("type") == "text":
                        tool_results_observed.append(str(block.get("text", "")))
        return script_with_usage(main_turns.pop(0), payload)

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
    with closing(connect(session.directory / "virtualmate-v8.sqlite3")) as conn:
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
    check_traces_common(
        session,
        (detail_prompt, recall_prompt, "青石路42号", "青石路", "老桂花树", "束河古镇"),
    )
