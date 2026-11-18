from collections.abc import Callable

from .session import PROBE, Session

COFFEE = "我喜欢无糖咖啡"
SOY = "我喜欢低糖豆浆"
TEA = "我喜欢茉莉花茶"


def restart(session: Session) -> None:
    role = session.role()
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    session.restart()
    session.check(
        "memory_survives_restart",
        session.call("memories.list", role_id=role) == [memory],
    )
    session.probe(role, [memory["id"]], "无糖咖啡")


def isolation(session: Session) -> None:
    role_a, role_b = session.role(), session.role("阿衡")
    session.call("memories.add", role_id=role_a, text=COFFEE)
    session.check(
        "other_role_list_empty", session.call("memories.list", role_id=role_b) == []
    )
    session.probe(role_b, [], "未记录", ("无糖咖啡",))


def edit(session: Session) -> None:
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
    role = session.role()
    memory = session.call("memories.add", role_id=role, text=COFFEE)
    conversation = session.conversation(role)
    session.send(conversation, PROBE)
    history = session.call("messages.list", conversation_id=conversation)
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
        session.call("messages.list", conversation_id=conversation) == history,
    )
    _, trace = session.send(conversation, "继续聊聊")
    session.check("old_chat_has_no_memory_injection", trace["memory_ids"] == [])
    session.check(
        "old_chat_does_not_restore_memory",
        session.call("memories.list", role_id=role) == [],
    )
    session.probe(role, [], "未记录", ("无糖咖啡",))


def chat_no_write(session: Session) -> None:
    role = session.role()
    conversation = session.conversation(role)
    session.send(conversation, TEA)
    reply, _ = session.send(conversation, PROBE)
    session.check("current_conversation_has_preference", "茉莉花茶" in reply)
    session.check(
        "chat_does_not_write_memory", session.call("memories.list", role_id=role) == []
    )
    session.probe(role, [], "未记录", ("茉莉花茶",))


CASES: tuple[tuple[str, Callable[[Session], None]], ...] = (
    ("restart", restart),
    ("isolation", isolation),
    ("edit", edit),
    ("delete", delete),
    ("chat-no-write", chat_no_write),
)
