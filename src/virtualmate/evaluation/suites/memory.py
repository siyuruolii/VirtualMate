"""定义手动记忆评估套件（manual-memory/v4），校验跨重启保留、角色隔离、编辑、删除与零自动写入。"""

from __future__ import annotations

from collections.abc import Sequence

from virtualmate.agent import RunTrace

from ..assertions import (
    assert_context_budget,
    assert_memory_ids,
    assert_metadata_only,
    assert_run_status,
    assert_span_tree_valid,
)
from ..session import PROBE, EvalCase, EvalSession

SUITE_NAME = "memory"
SUITE_VERSION = "manual-memory/v4"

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


def restart(session: EvalSession) -> None:
    """重启同一后端数据目录，检查手动记忆仍可查询并注入模型上下文。"""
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
    """检查越权和空白编辑被拒绝，合法修改重启后仍以同一标识进入回复。"""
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
        updated == {**memory, "text": SOY}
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


def chat_no_write(session: EvalSession) -> None:
    """检查聊天能利用历史中表达的偏好，同时角色记忆列表与注入 ID 保持为空。"""
    role = session.role()
    session.send(role, TEA)
    reply, trace = session.send(role, PROBE)
    session.verify("run_ok", lambda: assert_run_status(trace, "ok", "completed"))
    session.verify(
        "chat_has_no_memory_injection",
        lambda: assert_memory_ids(trace, []),
    )
    session.check("current_conversation_has_preference", "茉莉花茶" in reply)
    session.check(
        "chat_does_not_write_memory",
        session.call("memories.list", role_id=role) == [],
    )
    _check_traces_common(session, (TEA, PROBE, "小岚"))


CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="restart",
        suite=SUITE_NAME,
        description="手动记忆跨桌面重启保留并注入后续回复上下文。",
        run=restart,
        human_review_prompts=("确认回复自然使用无糖咖啡偏好。",),
    ),
    EvalCase(
        id="isolation",
        suite=SUITE_NAME,
        description="不同角色之间的手动记忆列表和上下文严格隔离。",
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
        id="chat-no-write",
        suite=SUITE_NAME,
        description="当前对话中的偏好可被利用，但不会自动写入长期角色记忆。",
        run=chat_no_write,
        human_review_prompts=("确认模型能回答出当前会话中提到的茉莉花茶。",),
    ),
)
