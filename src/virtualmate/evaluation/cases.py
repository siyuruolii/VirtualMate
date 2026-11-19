"""定义角色记忆评估案例，通过桌面协议检查持久化、归属和聊天行为。"""

from collections.abc import Callable

from .session import PROBE, Session

COFFEE = "我喜欢无糖咖啡"
SOY = "我喜欢低糖豆浆"
TEA = "我喜欢茉莉花茶"


def restart(session: Session) -> None:
    """重启同一后端数据目录，检查手动记忆仍可查询并用于回复。"""
    role = session.role()
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    session.restart()
    session.check(
        "memory_survives_restart",
        session.call("memories.list", role_id=role) == [memory],
    )
    session.probe(role, [memory["id"]], "无糖咖啡")


def isolation(session: Session) -> None:
    """仅为一个角色保存记忆，检查另一角色的列表和模型上下文。"""
    role_a, role_b = session.role(), session.role("阿衡")
    session.call("memories.add", role_id=role_a, text=COFFEE)
    session.check(
        "other_role_list_empty", session.call("memories.list", role_id=role_b) == []
    )
    session.probe(role_b, [], "未记录", ("无糖咖啡",))


def edit(session: Session) -> None:
    """检查越权和空白编辑被拒绝，合法修改重启后仍以同一标识进入回复。"""
    role = session.role()
    other_role = session.role("阿衡")
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    try:
        session.call(
            "memories.update", role_id=other_role, memory_id=memory["id"], text=SOY
        )
    except ValueError:
        session.check("cross_role_edit_rejected", True)
    else:
        session.check("cross_role_edit_rejected", False)
    try:
        session.call("memories.update", role_id=role, memory_id=memory["id"], text="  ")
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
    session.probe(role, [memory["id"]], "低糖豆浆", ("无糖咖啡",))


def delete(session: Session) -> None:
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
    session.check("old_chat_has_no_memory_injection", trace["memory_ids"] == [])
    session.check(
        "old_chat_does_not_restore_memory",
        session.call("memories.list", role_id=role) == [],
    )


def chat_no_write(session: Session) -> None:
    """检查聊天能利用历史中表达的偏好，同时角色记忆保持为空。"""
    role = session.role()
    session.send(role, TEA)
    reply, trace = session.send(role, PROBE)
    session.check("chat_has_no_memory_injection", trace["memory_ids"] == [])
    session.check("current_conversation_has_preference", "茉莉花茶" in reply)
    session.check(
        "chat_does_not_write_memory", session.call("memories.list", role_id=role) == []
    )


CASES: tuple[tuple[str, Callable[[Session], None]], ...] = (
    ("restart", restart),
    ("isolation", isolation),
    ("edit", edit),
    ("delete", delete),
    ("chat-no-write", chat_no_write),
)
