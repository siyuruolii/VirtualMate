import sqlite3
import time
import unittest
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter, ValidationError

from virtualmate.conversations import (
    CompactionEntry,
    CompactionEntryTrigger,
    ConversationEntry,
    Conversations,
    MemoryUpdatedEntry,
    MessageEntry,
    PersonaUpdatedEntry,
    ToolResultPrunedEntry,
)
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Role, Roles, WorkspaceStore
from virtualmate.storage import SCHEMA_VERSION, connect

AVATAR_PNG = "0123456789abcdef0123456789abcdef.png"
AVATAR_JPG = "fedcba9876543210fedcba9876543210.jpg"
AVATAR_WEBP = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.webp"


class RoleModelValidationTest(unittest.TestCase):
    def _make_role(self, **overrides: object) -> Role:
        payload: dict[str, object] = {
            "id": "0123456789abcdef0123456789abcdef",
            "name": "小岚",
            "soul": "温柔而坚定的朋友。",
            "created_at": "2026-11-26T00:00:00+00:00",
            "updated_at": "2026-11-26T00:00:00+00:00",
        }
        payload.update(overrides)
        return Role(**payload)  # type: ignore[arg-type]

    def test_required_and_optional_text_fields_validation(self) -> None:
        role = self._make_role(
            name="  小岚  ",
            soul="  第一行\n第二行  ",
            summary="  简短的一句话介绍  ",
            relationship="  彼此信任的搭档\n称呼我为阿明  ",
            example_dialogue="  用户：早安\n小岚：早呀，今天想聊点什么？  ",
            avatar=AVATAR_PNG,
        )
        self.assertEqual(role.name, "小岚")
        self.assertEqual(role.soul, "第一行\n第二行")
        self.assertEqual(role.summary, "简短的一句话介绍")
        self.assertEqual(role.relationship, "彼此信任的搭档\n称呼我为阿明")
        self.assertEqual(
            role.example_dialogue,
            "用户：早安\n小岚：早呀，今天想聊点什么？",
        )
        self.assertEqual(role.avatar, AVATAR_PNG)

        # Length boundaries (valid max lengths)
        max_role = self._make_role(
            name="a" * 80,
            soul="b" * 8000,
            summary="c" * 120,
            relationship="d" * 400,
            example_dialogue="e" * 2000,
        )
        self.assertEqual(len(max_role.name), 80)
        self.assertEqual(len(max_role.soul), 8000)
        assert max_role.summary is not None
        assert max_role.relationship is not None
        assert max_role.example_dialogue is not None
        self.assertEqual(len(max_role.summary), 120)
        self.assertEqual(len(max_role.relationship), 400)
        self.assertEqual(len(max_role.example_dialogue), 2000)

        # Required fields reject empty/whitespace and over-limit strings
        for field, invalid_values in (
            ("name", ("", "   \t\n  ", "a" * 81)),
            ("soul", ("", "   \t\n  ", "b" * 8001)),
        ):
            for bad in invalid_values:
                with (
                    self.subTest(field=field, bad_len=len(bad)),
                    self.assertRaises(ValidationError),
                ):
                    self._make_role(**{field: bad})

        # Optional text fields reject over-limit strings
        for field, bad in (
            ("summary", "c" * 121),
            ("relationship", "d" * 401),
            ("example_dialogue", "e" * 2001),
        ):
            with (
                self.subTest(field=field, over_limit=True),
                self.assertRaises(ValidationError),
            ):
                self._make_role(**{field: bad})

    def test_summary_must_be_single_line(self) -> None:
        for bad_summary in ("第一行\n第二行", "第一行\r第二行", "第一行\r\n第二行"):
            with (
                self.subTest(summary=bad_summary),
                self.assertRaises(ValidationError),
            ):
                self._make_role(summary=bad_summary)

        # Leading/trailing newlines around single-line content are stripped first
        trimmed = self._make_role(summary="\n  单行简介  \r\n")
        self.assertEqual(trimmed.summary, "单行简介")

    def test_optional_text_blank_normalizes_to_none(self) -> None:
        for blank in ("", "   ", "\t\n\r "):
            with self.subTest(blank=repr(blank)):
                role = self._make_role(
                    summary=blank,
                    relationship=blank,
                    example_dialogue=blank,
                )
                self.assertIsNone(role.summary)
                self.assertIsNone(role.relationship)
                self.assertIsNone(role.example_dialogue)

    def test_strict_mode_rejects_non_string_and_extra_fields(self) -> None:
        for field in (
            "id",
            "name",
            "soul",
            "summary",
            "relationship",
            "example_dialogue",
            "avatar",
            "workspace_dir",
            "created_at",
            "updated_at",
        ):
            for bad_value in (123, True, False):
                with (
                    self.subTest(field=field, value=bad_value),
                    self.assertRaises(ValidationError),
                ):
                    self._make_role(**{field: bad_value})

        with self.assertRaises(ValidationError):
            self._make_role(unknown_field="x")

        role = self._make_role()
        with self.assertRaises(ValidationError):
            role.name = "改名"

    def test_avatar_filename_strict_pattern(self) -> None:
        for valid in (AVATAR_PNG, AVATAR_JPG, AVATAR_WEBP):
            with self.subTest(valid=valid):
                role = self._make_role(avatar=valid)
                self.assertEqual(role.avatar, valid)

        invalid_avatars = (
            "",
            "   ",
            f" {AVATAR_PNG}",
            f"{AVATAR_PNG} ",
            f"{AVATAR_PNG}\n",
            f"{AVATAR_PNG}\r",
            f"{AVATAR_PNG}\r\n",
            f"\n{AVATAR_PNG}",
            "0123456789ABCDEF0123456789ABCDEF.png",
            "0123456789abcdef0123456789abcde.png",
            "0123456789abcdef0123456789abcdef0.png",
            "0123456789abcdef0123456789abcdef.jpeg",
            "0123456789abcdef0123456789abcdef.svg",
            "0123456789abcdef0123456789abcdef.gif",
            f"avatars/{AVATAR_PNG}",
            f"../{AVATAR_PNG}",
        )
        for bad_avatar in invalid_avatars:
            with (
                self.subTest(bad_avatar=repr(bad_avatar)),
                self.assertRaises(ValidationError),
            ):
                self._make_role(avatar=bad_avatar)

    def test_workspace_dir_validation_and_check_dir_exists_context(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            valid_dir = base / "ws"
            valid_dir.mkdir()
            file_path = base / "file.txt"
            file_path.write_text("x", encoding="utf-8")

            self.assertIsNone(self._make_role().workspace_dir)
            for blank in ("", "   ", "\t\n"):
                self.assertIsNone(self._make_role(workspace_dir=blank).workspace_dir)

            configured = self._make_role(workspace_dir=f"  {valid_dir}  ")
            self.assertEqual(configured.workspace_dir, str(valid_dir))

            for bad_ws in (
                "relative/path",
                str(base / "missing"),
                str(file_path),
                f"{valid_dir}\0bad",
            ):
                with self.subTest(bad_ws=bad_ws), self.assertRaises(ValidationError):
                    self._make_role(workspace_dir=bad_ws)

            skipped = Role.model_validate(
                {
                    "id": "0123456789abcdef0123456789abcdef",
                    "name": "小岚",
                    "soul": "温柔而坚定的朋友。",
                    "workspace_dir": str(base / "missing"),
                    "created_at": "2026-11-26T00:00:00+00:00",
                    "updated_at": "2026-11-26T00:00:00+00:00",
                },
                context={"check_dir_exists": False},
            )
            self.assertEqual(skipped.workspace_dir, str(base / "missing"))


class StorageAndRolesRepositoryTest(unittest.TestCase):
    def test_storage_schema_version_and_fast_fail_on_incompatible_db(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 9)
        with TemporaryDirectory() as directory:
            base = Path(directory)

            # v0 DB with existing tables fails fast
            v0_path = base / "legacy-v0.sqlite3"
            with closing(sqlite3.connect(v0_path)) as raw:
                raw.execute("CREATE TABLE roles (id TEXT PRIMARY KEY)")
                raw.commit()
            with self.assertRaises(ValueError):
                connect(v0_path)

            # v2 through v8 DBs with existing tables fail fast
            for legacy_version in (2, 3, 4, 5, 6, 7, 8):
                legacy_path = base / f"legacy-v{legacy_version}.sqlite3"
                with closing(sqlite3.connect(legacy_path)) as raw:
                    raw.execute("CREATE TABLE roles (id TEXT PRIMARY KEY)")
                    raw.execute(f"PRAGMA user_version = {legacy_version}")
                    raw.commit()
                with self.assertRaises(ValueError):
                    connect(legacy_path)

            # Empty DB with unexpected non-zero user_version fails fast
            bad_empty_path = base / "bad-version.sqlite3"
            with closing(sqlite3.connect(bad_empty_path)) as raw:
                raw.execute("PRAGMA user_version = 8")
                raw.commit()
            with self.assertRaises(ValueError):
                connect(bad_empty_path)

            # Fresh v9 DB sets user_version=9, foreign_keys=ON, task_registry, inbox, app_settings, workspace_dir, and FTS tables
            v9_path = base / "virtualmate-v9.sqlite3"
            with closing(connect(v9_path)) as conn:
                self.assertEqual(
                    conn.execute("PRAGMA user_version").fetchone()[0],
                    SCHEMA_VERSION,
                )
                self.assertEqual(
                    conn.execute("PRAGMA foreign_keys").fetchone()[0],
                    1,
                )
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                self.assertIn("app_settings", tables)
                self.assertIn("conversation_entries", tables)
                self.assertIn("role_memory_maintenance", tables)
                self.assertIn("role_memories_fts", tables)
                self.assertIn("conversation_entries_fts", tables)
                self.assertIn("task_registry", tables)
                self.assertIn("inbox", tables)
                self.assertNotIn("message_entries", tables)
                role_columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(roles)").fetchall()
                }
                self.assertNotIn("capabilities", role_columns)
                self.assertIn("workspace_dir", role_columns)
                indexes = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    )
                }
                self.assertIn("idx_conversation_entries_kind", indexes)
                self.assertIn("idx_role_memories_active", indexes)
                self.assertIn("idx_role_memories_notes_expiry", indexes)
                self.assertIn("idx_task_registry_role_status_started", indexes)
                self.assertIn("idx_task_registry_role_updated", indexes)
                self.assertIn("idx_inbox_role_pending", indexes)

                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        """INSERT INTO roles (id, name, soul, workspace_dir, created_at, updated_at)
                           VALUES ('bad-ws', 'n', 's', '   ', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')"""
                    )

    def test_create_update_list_delete_and_persistence_across_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                first = roles.create(
                    "  阿离  ",
                    "  温柔细心  ",
                    summary="  喜欢泡茶的馆长  ",
                    relationship="  我是你的老朋友  ",
                    example_dialogue="  用户：喝茶吗？\n阿离：刚温好一壶。  ",
                    avatar=AVATAR_PNG,
                )
                second = roles.create(" 阿夜 ", " 冷静理性 ")

                self.assertEqual(first.created_at, first.updated_at)
                self.assertEqual(first.name, "阿离")
                self.assertEqual(first.summary, "喜欢泡茶的馆长")
                self.assertEqual(first.avatar, AVATAR_PNG)
                self.assertIsNone(second.summary)
                self.assertIsNone(second.relationship)
                self.assertIsNone(second.example_dialogue)
                self.assertIsNone(second.avatar)
                self.assertEqual(roles.list_avatar_filenames(), {AVATAR_PNG})

                time.sleep(0.002)
                # Default avatar preserves existing avatar; rowid order stays [first, second]
                updated_keep = roles.update(
                    first.id,
                    name="  阿离·改  ",
                    soul="  更加从容  ",
                    summary="   ",
                    relationship="  并肩同行的同伴  ",
                    example_dialogue="",
                )
                self.assertEqual(updated_keep.id, first.id)
                self.assertEqual(updated_keep.created_at, first.created_at)
                self.assertNotEqual(updated_keep.updated_at, first.updated_at)
                self.assertIsNone(updated_keep.summary)
                self.assertEqual(updated_keep.relationship, "并肩同行的同伴")
                self.assertIsNone(updated_keep.example_dialogue)
                self.assertEqual(updated_keep.avatar, AVATAR_PNG)
                self.assertEqual(
                    [item.id for item in roles.list()],
                    [first.id, second.id],
                )

                # Replace avatar and set avatar on second role
                updated_replace = roles.update(
                    first.id,
                    name=updated_keep.name,
                    soul=updated_keep.soul,
                    avatar=AVATAR_JPG,
                )
                self.assertEqual(updated_replace.avatar, AVATAR_JPG)
                roles.update(
                    second.id,
                    name=second.name,
                    soul=second.soul,
                    avatar=AVATAR_WEBP,
                )
                self.assertEqual(
                    roles.list_avatar_filenames(),
                    {AVATAR_JPG, AVATAR_WEBP},
                )

                # Remove avatar explicitly
                updated_remove = roles.update(
                    first.id,
                    name=updated_replace.name,
                    soul=updated_replace.soul,
                    avatar=None,
                )
                self.assertIsNone(updated_remove.avatar)
                self.assertEqual(roles.list_avatar_filenames(), {AVATAR_WEBP})

            # Reopen database and verify all persisted data
            with closing(connect(db_path)) as reopened:
                reopened_roles = Roles(reopened)
                loaded_first = reopened_roles.get(first.id)
                loaded_second = reopened_roles.get(second.id)
                self.assertEqual(loaded_first, updated_remove)
                self.assertEqual(loaded_second.avatar, AVATAR_WEBP)
                self.assertEqual(
                    [item.id for item in reopened_roles.list()],
                    [first.id, second.id],
                )

                # Delete returns avatar filename and raises on missing
                self.assertIsNone(reopened_roles.delete(first.id))
                self.assertEqual(reopened_roles.delete(second.id), AVATAR_WEBP)
                self.assertEqual(reopened_roles.list_avatar_filenames(), set())
                with self.assertRaisesRegex(ValueError, "角色不存在。"):
                    reopened_roles.get(first.id)
                with self.assertRaisesRegex(ValueError, "角色不存在。"):
                    reopened_roles.delete(first.id)
                with self.assertRaisesRegex(ValueError, "角色不存在。"):
                    reopened_roles.update(first.id, name="x", soul="y")

    def test_role_workspace_dir_persistence_and_workspace_store(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            custom_ws_1 = (base / "custom-ws-1").resolve()
            custom_ws_2 = (base / "custom-ws-2").resolve()
            custom_ws_1.mkdir()
            custom_ws_2.mkdir()
            managed_root = base / "workspaces"
            store = WorkspaceStore(managed_root)

            for bad_id in (
                "",
                "   ",
                ".",
                "..",
                "../evil",
                "a/b",
                r"a\b",
                "C:foo",
                "CON",
                "role.",
                "role ",
                "bad\0id",
            ):
                with self.subTest(bad_id=bad_id), self.assertRaises(ValueError):
                    store.default_dir(bad_id)

            db_path = base / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                r1 = roles.create("角色一", "温和", workspace_dir=str(custom_ws_1))
                r2 = roles.create("角色二", "严谨")
                self.assertEqual(r1.workspace_dir, str(custom_ws_1))
                self.assertIsNone(r2.workspace_dir)

                # Default update preserves workspace_dir; explicit update changes or clears it
                r1_kept = roles.update(r1.id, name="角色一·改", soul="温和坚定")
                self.assertEqual(r1_kept.workspace_dir, str(custom_ws_1))

                r1_moved = roles.update(
                    r1.id,
                    name=r1_kept.name,
                    soul=r1_kept.soul,
                    workspace_dir=str(custom_ws_2),
                )
                self.assertEqual(r1_moved.workspace_dir, str(custom_ws_2))

                r2_cleared = roles.update(
                    r2.id,
                    name=r2.name,
                    soul=r2.soul,
                    workspace_dir=str(custom_ws_1),
                )
                self.assertEqual(r2_cleared.workspace_dir, str(custom_ws_1))
                r2_restored = roles.update(
                    r2.id,
                    name=r2.name,
                    soul=r2.soul,
                    workspace_dir=None,
                )
                self.assertIsNone(r2_restored.workspace_dir)

                # Deleting custom_ws_2 from disk must NOT crash list()/get()/name-only update
                custom_ws_2.rmdir()
                loaded = roles.get(r1.id)
                self.assertEqual(loaded.workspace_dir, str(custom_ws_2))
                self.assertEqual(len(roles.list()), 2)
                renamed = roles.update(r1.id, name="角色一·再改", soul="仍然可用")
                self.assertEqual(renamed.workspace_dir, str(custom_ws_2))

            # WorkspaceStore ensures managed dir, rejects symlinks, and only deletes <root>/<role_id>
            ensured = store.ensure_default("role-alpha")
            self.assertEqual(ensured, store.default_dir("role-alpha"))
            self.assertTrue(ensured.is_dir())
            (ensured / "note.txt").write_text("managed", encoding="utf-8")
            store.delete_managed_best_effort("role-alpha")
            self.assertFalse(ensured.exists())
            self.assertTrue(custom_ws_1.exists())

            sym_dir = store.default_dir("role-sym")
            try:
                sym_dir.symlink_to(custom_ws_1, target_is_directory=True)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    store.ensure_default("role-sym")
                (custom_ws_1 / "keep.txt").write_text("important", encoding="utf-8")
                store.delete_managed_best_effort("role-sym")
                self.assertTrue((custom_ws_1 / "keep.txt").exists())

    def test_delete_cascades_conversations_messages_and_memories_only_for_target_role(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "cascade.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)

                target = roles.create("目标角色", "将被删除", avatar=AVATAR_PNG)
                survivor = roles.create("保留角色", "应当保留", avatar=AVATAR_JPG)

                target_conv = conversations.for_role(target.id)
                survivor_conv = conversations.for_role(survivor.id)
                conversations.append(
                    target_conv.id,
                    UserMessage(
                        message_id="m-target",
                        content=(TextContent(text="你好"),),
                    ),
                )
                conversations.append_tool_result_pruned(target_conv.id, ("m-target",))
                conversations.append(
                    survivor_conv.id,
                    UserMessage(
                        message_id="m-survivor",
                        content=(TextContent(text="还在"),),
                    ),
                )
                conversations.append_tool_result_pruned(
                    survivor_conv.id, ("m-survivor",)
                )
                memories.add(target.id, "目标角色的记忆")
                memories.add(survivor.id, "保留角色的记忆")

                deleted_avatar = roles.delete(target.id)
                self.assertEqual(deleted_avatar, AVATAR_PNG)

                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM roles WHERE id = ?", (target.id,)
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM conversations WHERE role_id = ?",
                        (target.id,),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM conversation_entries WHERE conversation_id = ?",
                        (target_conv.id,),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM role_memories WHERE role_id = ?",
                        (target.id,),
                    ).fetchone()[0],
                    0,
                )

                # Survivor data remains intact (both message and pruned entries)
                self.assertEqual(roles.get(survivor.id).id, survivor.id)
                self.assertEqual(
                    len(conversations.entries_for_role(survivor.id)),
                    1,
                )
                self.assertEqual(
                    len(conversations.timeline_for_role(survivor.id)),
                    2,
                )
                self.assertEqual(
                    len(memories.list_for_role(survivor.id)),
                    1,
                )

    def test_conversation_entries_dual_view_pruning_records_and_constraints(
        self,
    ) -> None:
        entry_adapter = TypeAdapter[ConversationEntry](ConversationEntry)
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v8.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                role = roles.create("小岚", "温和")

                # Role without a conversation returns empty lists for both views
                self.assertEqual(conversations.entries_for_role(role.id), [])
                self.assertEqual(conversations.timeline_for_role(role.id), [])

                conv = conversations.for_role(role.id)
                user_1 = UserMessage(
                    message_id="u-1",
                    content=(TextContent(text="请读取日志"),),
                )
                assistant_1 = AssistantMessage(
                    message_id="a-1",
                    content=(
                        ToolCallContent(
                            tool_call_id="tc-1",
                            name="read_file",
                            arguments={"path": "app.log"},
                        ),
                    ),
                    finish_reason="tool_calls",
                )
                tool_1 = ToolResultMessage(
                    message_id="t-1",
                    tool_call_id="tc-1",
                    name="read_file",
                    content=(TextContent(text="原始工具结果全文" * 100),),
                    is_error=False,
                )
                e1 = conversations.append(conv.id, user_1)
                e2, e3 = conversations.append_batch(conv.id, (assistant_1, tool_1))

                # Validation rejects empty sequence, bare string, and blank IDs
                invalid_id_batches: tuple[Sequence[str], ...] = (
                    (),
                    [],
                    "t-1",
                    ("",),
                    ("   ",),
                    ("t-1", ""),
                )
                for bad_ids in invalid_id_batches:
                    with (
                        self.subTest(bad_ids=bad_ids),
                        self.assertRaises(ValueError),
                    ):
                        conversations.append_tool_result_pruned(conv.id, bad_ids)

                # Model-level strict validation on ToolResultPrunedEntry
                with self.assertRaises(ValidationError):
                    ToolResultPrunedEntry(
                        entry_id="bad-1",
                        conversation_id=conv.id,
                        position=1,
                        created_at="2026-11-27T00:00:00+00:00",
                        target_message_ids=(),
                    )
                with self.assertRaises(ValidationError):
                    ToolResultPrunedEntry(
                        entry_id="bad-2",
                        conversation_id=conv.id,
                        position=1,
                        created_at="2026-11-27T00:00:00+00:00",
                        target_message_ids=("   ",),
                    )

                # Deduplicates preserving order and stores NULL message_id
                pruned = conversations.append_tool_result_pruned(
                    conv.id, ["t-1", "t-2", "t-1", "t-3", "t-2"]
                )
                self.assertEqual(pruned.type, "tool_result_pruned")
                self.assertEqual(pruned.position, 4)
                self.assertEqual(pruned.target_message_ids, ("t-1", "t-2", "t-3"))

                # Subsequent message gets position=5, making MessageEntry positions non-contiguous
                user_2 = UserMessage(
                    message_id="u-2",
                    content=(TextContent(text="下一轮问题"),),
                )
                e5 = conversations.append(conv.id, user_2)
                self.assertEqual(e1.type, "message")
                self.assertEqual(
                    (e1.position, e2.position, e3.position, e5.position), (1, 2, 3, 5)
                )

                # Database CHECK enforces message_id nullability by kind
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        """INSERT INTO conversation_entries
                           (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                           VALUES ('bad-msg', ?, 6, 'message', '2026-11-27T00:00:00+00:00', NULL, '{}')""",
                        (conv.id,),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        """INSERT INTO conversation_entries
                           (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                           VALUES ('bad-prune', ?, 6, 'tool_result_pruned', '2026-11-27T00:00:00+00:00', 'should-be-null', '{"target_message_ids":["t-1"]}')""",
                        (conv.id,),
                    )

            # Reopen and verify dual views + discriminated union round-trip
            with closing(connect(db_path)) as reopened:
                reopened_conversations = Conversations(reopened)
                messages_view = reopened_conversations.entries_for_role(role.id)
                timeline_view = reopened_conversations.timeline_for_role(role.id)

                self.assertEqual([e.position for e in messages_view], [1, 2, 3, 5])
                self.assertTrue(all(isinstance(e, MessageEntry) for e in messages_view))
                self.assertEqual(messages_view[2].message, tool_1)

                self.assertEqual([e.position for e in timeline_view], [1, 2, 3, 4, 5])
                self.assertEqual(
                    [e.type for e in timeline_view],
                    ["message", "message", "message", "tool_result_pruned", "message"],
                )
                pruned_loaded = timeline_view[3]
                assert isinstance(pruned_loaded, ToolResultPrunedEntry)
                self.assertEqual(pruned_loaded, pruned)

                for entry in timeline_view:
                    round_tripped = entry_adapter.validate_json(entry.model_dump_json())
                    self.assertEqual(round_tripped, entry)

    def test_compaction_entry_validation_chaining_dual_view_constraints_and_cascade(
        self,
    ) -> None:
        """校验 CompactionEntry 模型约束、append_compaction 链式持久化、双视图投影与级联清理。"""
        entry_adapter = TypeAdapter[ConversationEntry](ConversationEntry)
        valid_trigger: CompactionEntryTrigger = "watermark"
        valid_entry = CompactionEntry(
            entry_id="cmp-0",
            conversation_id="conv-0",
            position=1,
            created_at="2026-11-28T00:00:00+00:00",
            summary="早期讨论了日志排查结论。",
            first_kept_message_id="u-2",
            compacted_message_count=3,
            trigger=valid_trigger,
        )
        self.assertEqual(valid_entry.type, "compaction")
        self.assertIsNone(valid_entry.previous_compaction_entry_id)
        self.assertEqual(valid_entry.tokens_before, 0)
        self.assertEqual(valid_entry.tokens_after, 0)
        self.assertEqual(valid_entry.read_files, ())
        self.assertEqual(valid_entry.modified_files, ())

        with self.assertRaises(ValidationError):
            valid_entry.summary = "不允许修改"
        with self.assertRaises(ValidationError):
            CompactionEntry(
                entry_id="cmp-extra",
                conversation_id="conv-0",
                position=1,
                created_at="2026-11-28T00:00:00+00:00",
                summary="摘要",
                first_kept_message_id="u-2",
                compacted_message_count=1,
                unknown_field="x",  # type: ignore[call-arg]
            )

        invalid_model_cases: tuple[dict[str, object], ...] = (
            {"summary": ""},
            {"summary": "   \t\n  "},
            {"first_kept_message_id": ""},
            {"first_kept_message_id": "   "},
            {"previous_compaction_entry_id": ""},
            {"previous_compaction_entry_id": "   "},
            {"position": 0},
            {"position": -1},
            {"compacted_message_count": 0},
            {"compacted_message_count": -2},
            {"compacted_message_count": True},
            {"tokens_before": -1},
            {"tokens_after": -1},
            {"tokens_before": False},
            {"trigger": "manual"},
            {"read_files": ["docs/a.md"]},
            {"read_files": ("docs/a.md", "   ")},
            {"modified_files": ("",)},
        )
        for overrides in invalid_model_cases:
            payload: dict[str, object] = {
                "entry_id": "cmp-bad",
                "conversation_id": "conv-0",
                "position": 1,
                "created_at": "2026-11-28T00:00:00+00:00",
                "summary": "有效摘要",
                "first_kept_message_id": "u-2",
                "compacted_message_count": 2,
            }
            payload.update(overrides)
            with (
                self.subTest(overrides=overrides),
                self.assertRaises(ValidationError),
            ):
                CompactionEntry(**payload)  # type: ignore[arg-type]

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "compaction.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                target = roles.create("小岚", "温和细致")
                survivor = roles.create("阿夜", "冷静理性")

                target_conv = conversations.for_role(target.id)
                survivor_conv = conversations.for_role(survivor.id)

                u1 = UserMessage(
                    message_id="u-1", content=(TextContent(text="第一轮问题"),)
                )
                a1 = AssistantMessage(
                    message_id="a-1",
                    content=(TextContent(text="第一轮答复"),),
                    finish_reason="stop",
                )
                u2 = UserMessage(
                    message_id="u-2", content=(TextContent(text="第二轮问题"),)
                )
                a2 = AssistantMessage(
                    message_id="a-2",
                    content=(TextContent(text="第二轮答复"),),
                    finish_reason="stop",
                )
                u3 = UserMessage(
                    message_id="u-3", content=(TextContent(text="第三轮问题"),)
                )
                e1, e2, e3 = conversations.append_batch(target_conv.id, (u1, a1, u2))
                pruned = conversations.append_tool_result_pruned(
                    target_conv.id, ("t-old",)
                )

                # append_compaction 参数校验
                invalid_append_cases: tuple[dict[str, object], ...] = (
                    {"summary": "   "},
                    {"first_kept_message_id": ""},
                    {"first_kept_message_id": "  \n "},
                    {"previous_compaction_entry_id": ""},
                    {"previous_compaction_entry_id": "   "},
                    {"compacted_message_count": 0},
                    {"compacted_message_count": -1},
                    {"compacted_message_count": True},
                    {"trigger": "manual"},
                    {"tokens_before": -1},
                    {"tokens_after": -1},
                    {"tokens_before": True},
                    {"tokens_after": False},
                    {"read_files": "docs/a.md"},
                    {"read_files": b"docs/a.md"},
                    {"read_files": ("docs/a.md", "   ")},
                    {"modified_files": "src/a.py"},
                    {"modified_files": b"src/a.py"},
                    {"modified_files": ("",)},
                )
                for overrides in invalid_append_cases:
                    kwargs: dict[str, object] = {
                        "summary": "有效摘要",
                        "first_kept_message_id": "u-2",
                        "compacted_message_count": 2,
                    }
                    kwargs.update(overrides)
                    with (
                        self.subTest(append_overrides=overrides),
                        self.assertRaises(ValueError),
                    ):
                        conversations.append_compaction(
                            target_conv.id,
                            **kwargs,  # type: ignore[arg-type]
                        )

                cmp_1 = conversations.append_compaction(
                    target_conv.id,
                    summary="第一阶段摘要：已确认日志路径。\n保留原始换行  ",
                    first_kept_message_id="u-2",
                    compacted_message_count=2,
                    trigger="watermark",
                    tokens_before=49_000,
                    tokens_after=17_200,
                    read_files=["docs/a.md", "docs/b.md", "docs/a.md"],
                    modified_files=("src/app.py", "src/app.py"),
                )
                self.assertEqual(cmp_1.type, "compaction")
                self.assertEqual(cmp_1.position, 5)
                self.assertIsNone(cmp_1.previous_compaction_entry_id)
                self.assertEqual(cmp_1.read_files, ("docs/a.md", "docs/b.md"))
                self.assertEqual(cmp_1.modified_files, ("src/app.py",))
                self.assertEqual(
                    cmp_1.summary, "第一阶段摘要：已确认日志路径。\n保留原始换行  "
                )

                e6, e7 = conversations.append_batch(target_conv.id, (a2, u3))
                cmp_2 = conversations.append_compaction(
                    target_conv.id,
                    summary="第二阶段滚动摘要：已完成修复方案确认。",
                    first_kept_message_id="u-3",
                    compacted_message_count=4,
                    previous_compaction_entry_id=cmp_1.entry_id,
                    trigger="inter_round",
                    tokens_before=52_000,
                    tokens_after=11_400,
                    read_files=("docs/a.md", "docs/c.md"),
                    modified_files=("src/app.py", "tests/test_app.py"),
                )
                self.assertEqual(cmp_2.position, 8)
                self.assertEqual(cmp_2.previous_compaction_entry_id, cmp_1.entry_id)
                self.assertEqual(cmp_2.trigger, "inter_round")

                # SQLite 存储层 message_id 为 NULL，且 CHECK 约束拒绝非空 message_id
                stored_rows = conn.execute(
                    """SELECT kind, message_id FROM conversation_entries
                       WHERE conversation_id = ? AND kind = 'compaction'
                       ORDER BY position""",
                    (target_conv.id,),
                ).fetchall()
                self.assertEqual(
                    [(row["kind"], row["message_id"]) for row in stored_rows],
                    [("compaction", None), ("compaction", None)],
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        """INSERT INTO conversation_entries
                           (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                           VALUES ('bad-cmp', ?, 9, 'compaction', '2026-11-28T00:00:00+00:00', 'non-null-id', '{}')""",
                        (target_conv.id,),
                    )

                # 为保留角色也写入一条消息与压缩记录，验证级联清理隔离
                conversations.append(
                    survivor_conv.id,
                    UserMessage(
                        message_id="s-u1", content=(TextContent(text="保留消息"),)
                    ),
                )
                survivor_cmp = conversations.append_compaction(
                    survivor_conv.id,
                    summary="保留角色的压缩摘要",
                    first_kept_message_id="s-u1",
                    compacted_message_count=1,
                    trigger="overflow",
                    tokens_before=30_000,
                    tokens_after=8_000,
                )

            with closing(connect(db_path)) as reopened:
                reopened_roles = Roles(reopened)
                reopened_conversations = Conversations(reopened)

                messages_view = reopened_conversations.entries_for_role(target.id)
                timeline_view = reopened_conversations.timeline_for_role(target.id)

                # entries_for_role 仅返回原始消息，position 非连续
                self.assertEqual(
                    [entry.position for entry in messages_view],
                    [e1.position, e2.position, e3.position, e6.position, e7.position],
                )
                self.assertTrue(
                    all(isinstance(entry, MessageEntry) for entry in messages_view)
                )

                # timeline_for_role 按 position 顺序混排消息、裁剪与压缩记录
                self.assertEqual(
                    [entry.position for entry in timeline_view],
                    [1, 2, 3, 4, 5, 6, 7, 8],
                )
                self.assertEqual(
                    [entry.type for entry in timeline_view],
                    [
                        "message",
                        "message",
                        "message",
                        "tool_result_pruned",
                        "compaction",
                        "message",
                        "message",
                        "compaction",
                    ],
                )
                self.assertEqual(timeline_view[3], pruned)
                self.assertEqual(timeline_view[4], cmp_1)
                self.assertEqual(timeline_view[7], cmp_2)
                loaded_cmp_2 = timeline_view[7]
                assert isinstance(loaded_cmp_2, CompactionEntry)
                self.assertEqual(
                    loaded_cmp_2.previous_compaction_entry_id, cmp_1.entry_id
                )

                for entry in timeline_view:
                    round_tripped = entry_adapter.validate_json(entry.model_dump_json())
                    self.assertEqual(round_tripped, entry)

                # 破坏载荷键或字段类型时反序列化严格报错
                reopened.execute(
                    """INSERT INTO conversation_entries
                       (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                       VALUES ('bad-payload', ?, 9, 'compaction', '2026-11-28T00:00:00+00:00', NULL, '{"summary":"x"}')""",
                    (target_conv.id,),
                )
                with self.assertRaises(ValueError):
                    reopened_conversations.timeline_for_role(target.id)
                reopened.execute(
                    "DELETE FROM conversation_entries WHERE entry_id = 'bad-payload'"
                )
                reopened.commit()

                # 删除目标角色级联清理其所有 conversation_entries（含 compaction），保留其他角色数据
                reopened_roles.delete(target.id)
                self.assertEqual(
                    reopened.execute(
                        "SELECT COUNT(*) FROM conversation_entries WHERE conversation_id = ?",
                        (target_conv.id,),
                    ).fetchone()[0],
                    0,
                )
                survivor_timeline = reopened_conversations.timeline_for_role(
                    survivor.id
                )
                self.assertEqual(len(survivor_timeline), 2)
                self.assertEqual(survivor_timeline[1], survivor_cmp)

    def test_persona_updated_entry_roundtrip_history_isolation_and_validation(
        self,
    ) -> None:
        """验证 PersonaUpdatedEntry 仅在已有消息时写入、与展示/检索视图隔离、支持重启还原与严格校验。"""
        entry_adapter = TypeAdapter[ConversationEntry](ConversationEntry)
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                role = roles.create("林夕", "温和的书店主理人")

                # 无任何消息时不会创建对话或写入人设变更记录
                self.assertIsNone(
                    conversations.append_persona_updated_if_has_history(
                        role.id,
                        changed_fields=("soul",),
                        name="林夕",
                        relationship=None,
                    )
                )
                self.assertEqual(conversations.timeline_for_role(role.id), [])

                conv = conversations.for_role(role.id)
                # 有空对话但尚无 message 时仍不写入
                self.assertIsNone(
                    conversations.append_persona_updated_if_has_history(
                        role.id,
                        changed_fields=("soul",),
                        name="林夕",
                    )
                )

                user_msg = UserMessage(
                    message_id="u1", content=(TextContent(text="你好，林夕"),)
                )
                conversations.append(conv.id, user_msg)
                recorded = conversations.append_persona_updated_if_has_history(
                    role.id,
                    changed_fields=("relationship", "name", "relationship"),
                    name="林夕·改",
                    relationship="搭档，请称呼我为老板",
                )
                assert recorded is not None
                self.assertEqual(recorded.type, "persona_updated")
                self.assertEqual(recorded.position, 2)
                self.assertEqual(recorded.changed_fields, ("name", "relationship"))
                self.assertEqual(recorded.name, "林夕·改")
                self.assertEqual(recorded.relationship, "搭档，请称呼我为老板")

                with self.assertRaises(ValueError):
                    conversations.append_persona_updated_if_has_history(
                        role.id, changed_fields=(), name="林夕"
                    )
                with self.assertRaises(ValueError):
                    conversations.append_persona_updated_if_has_history(
                        role.id, changed_fields=("name",), name="  "
                    )
                with self.assertRaises(ValueError):
                    conversations.append_persona_updated_if_has_history(
                        role.id,
                        changed_fields=("relationship",),
                        name="林夕",
                        relationship="   ",
                    )

            with closing(connect(db_path)) as reopened:
                reopened_conv = Conversations(reopened)
                messages_only = reopened_conv.entries_for_role(role.id)
                self.assertEqual([e.message.message_id for e in messages_only], ["u1"])
                self.assertEqual(
                    reopened_conv.search_history_for_role(role.id, "老板"),
                    [],
                )
                timeline = reopened_conv.timeline_for_role(role.id)
                self.assertEqual(
                    [e.type for e in timeline], ["message", "persona_updated"]
                )
                self.assertEqual(timeline[1], recorded)
                assert isinstance(timeline[1], PersonaUpdatedEntry)
                self.assertEqual(
                    entry_adapter.validate_json(timeline[1].model_dump_json()),
                    timeline[1],
                )

                reopened.execute(
                    """INSERT INTO conversation_entries
                       (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                       VALUES ('bad-persona', ?, 3, 'persona_updated', '2026-11-30T00:00:00+00:00', NULL, '{"changed_fields":["unknown"],"name":"x","relationship":null}')""",
                    (conv.id,),
                )
                with self.assertRaises(ValueError):
                    reopened_conv.timeline_for_role(role.id)

    def test_memory_updated_entry_roundtrip_scrubbing_isolation_and_get_for_role(
        self,
    ) -> None:
        """验证 MemoryUpdatedEntry 仅在有历史消息时写入、物理删除单事务擦除旧原文、隔离展示/检索及 get_for_role。"""
        entry_adapter = TypeAdapter[ConversationEntry](ConversationEntry)
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate.sqlite3"
            with closing(connect(db_path)) as conn:
                roles = Roles(conn)
                conversations = Conversations(conn)
                memories = RoleMemories(conn)
                role = roles.create("小岚", "温和务实")
                other_role = roles.create("阿衡", "冷静")

                m1 = memories.add(role.id, "敏感偏好内容：忌辣", category="preference")
                m2 = memories.add(
                    role.id, "保留偏好内容：喜欢乌龙茶", category="preference"
                )
                self.assertEqual(memories.get_for_role(role.id, m1.id), m1)
                self.assertEqual(memories.get_for_role(role.id, f"#{m1.id}"), m1)
                self.assertIsNone(memories.get_for_role(other_role.id, m1.id))
                self.assertIsNone(memories.get_for_role(role.id, "m_missing"))

                # 无对话或无 message 时均返回 None
                self.assertIsNone(
                    conversations.append_memory_updated_if_has_history(
                        role.id,
                        action="added",
                        memory_id=m1.id,
                        category="preference",
                        text=m1.text,
                        pinned=False,
                    )
                )
                self.assertIsNone(
                    conversations.record_memory_deleted_if_has_history(
                        role.id, memory_id=m1.id, was_active=True
                    )
                )
                conv = conversations.for_role(role.id)
                self.assertIsNone(
                    conversations.append_memory_updated_if_has_history(
                        role.id,
                        action="added",
                        memory_id=m1.id,
                        category="preference",
                        text=m1.text,
                    )
                )

                # 模型不变量校验
                with self.assertRaises(ValidationError):
                    MemoryUpdatedEntry(
                        entry_id="e-del",
                        conversation_id=conv.id,
                        position=1,
                        created_at="2026-11-30T00:00:00+00:00",
                        action="deleted",
                        memory_id=m1.id,
                        text="不能带正文",
                    )
                with self.assertRaises(ValidationError):
                    MemoryUpdatedEntry(
                        entry_id="e-add",
                        conversation_id=conv.id,
                        position=1,
                        created_at="2026-11-30T00:00:00+00:00",
                        action="added",
                        memory_id=m1.id,
                        text="   ",
                    )
                with self.assertRaises(ValidationError):
                    MemoryUpdatedEntry(
                        entry_id="e-exp",
                        conversation_id=conv.id,
                        position=1,
                        created_at="2026-11-30T00:00:00+00:00",
                        action="updated",
                        memory_id=m1.id,
                        text="正文",
                        expires_at="  ",
                    )

                conversations.append(
                    conv.id,
                    UserMessage(message_id="u1", content=(TextContent(text="你好"),)),
                )
                with self.assertRaises(ValueError):
                    conversations.append_memory_updated_if_has_history(
                        role.id,
                        action="deleted",
                        memory_id=m1.id,
                        text="不应允许",
                    )

                e_add_1 = conversations.append_memory_updated_if_has_history(
                    role.id,
                    action="added",
                    memory_id=m1.id,
                    category="preference",
                    text="敏感偏好内容：忌辣",
                    pinned=False,
                )
                e_upd_1 = conversations.append_memory_updated_if_has_history(
                    role.id,
                    action="updated",
                    memory_id=m1.id,
                    category="preference",
                    text="敏感偏好更新：完全不吃辣椒",
                    pinned=True,
                )
                e_add_2 = conversations.append_memory_updated_if_has_history(
                    role.id,
                    action="added",
                    memory_id=m2.id,
                    category="preference",
                    text="保留偏好内容：喜欢乌龙茶",
                    pinned=False,
                )
                assert (
                    e_add_1 is not None and e_upd_1 is not None and e_add_2 is not None
                )
                self.assertEqual(e_add_1.type, "memory_updated")

                # entries_for_role 与 search_history_for_role 完全隔离
                self.assertEqual(
                    [
                        e.message.message_id
                        for e in conversations.entries_for_role(role.id)
                    ],
                    ["u1"],
                )
                self.assertEqual(
                    conversations.search_history_for_role(role.id, "忌辣"), []
                )

                # 单事务物理删除：擦除 m1 的历史 memory_updated 原文，保留 m2，并追加零正文 deleted 记录
                deleted_entry = conversations.record_memory_deleted_if_has_history(
                    role.id, memory_id=m1.id, was_active=True
                )
                assert deleted_entry is not None
                self.assertEqual(deleted_entry.action, "deleted")
                self.assertEqual(deleted_entry.memory_id, m1.id)
                self.assertIsNone(deleted_entry.category)
                self.assertIsNone(deleted_entry.text)
                self.assertIsNone(deleted_entry.pinned)
                self.assertIsNone(deleted_entry.expires_at)

                # 已归档且无历史提醒的记忆删除不追加多余 deleted 记录
                m3 = memories.add(role.id, "直接归档的旧条目")
                memories.archive(role.id, m3.id)
                self.assertIsNotNone(memories.get_for_role(role.id, m3.id))
                self.assertIsNone(
                    conversations.record_memory_deleted_if_has_history(
                        role.id, memory_id=m3.id, was_active=False
                    )
                )

            with closing(connect(db_path)) as reopened:
                reopened_conv = Conversations(reopened)
                timeline = reopened_conv.timeline_for_role(role.id)
                self.assertEqual(
                    [e.type for e in timeline],
                    ["message", "memory_updated", "memory_updated"],
                )
                memory_events = [
                    e for e in timeline if isinstance(e, MemoryUpdatedEntry)
                ]
                self.assertEqual([e.memory_id for e in memory_events], [m2.id, m1.id])
                self.assertEqual(memory_events[1], deleted_entry)
                self.assertEqual(
                    entry_adapter.validate_json(memory_events[1].model_dump_json()),
                    memory_events[1],
                )
                raw_payloads = [
                    str(row["payload"])
                    for row in reopened.execute(
                        "SELECT payload FROM conversation_entries WHERE conversation_id = ?",
                        (conv.id,),
                    ).fetchall()
                ]
                for payload in raw_payloads:
                    self.assertNotIn("忌辣", payload)
                    self.assertNotIn("完全不吃辣椒", payload)
