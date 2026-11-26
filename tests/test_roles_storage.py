import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from virtualmate.conversations import Conversations
from virtualmate.messages import TextContent, UserMessage
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Role, Roles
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


class StorageAndRolesRepositoryTest(unittest.TestCase):
    def test_storage_schema_version_and_fast_fail_on_incompatible_db(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 3)
        with TemporaryDirectory() as directory:
            base = Path(directory)

            # v0 DB with existing tables fails fast
            v0_path = base / "legacy-v0.sqlite3"
            with closing(sqlite3.connect(v0_path)) as raw:
                raw.execute("CREATE TABLE roles (id TEXT PRIMARY KEY)")
                raw.commit()
            with self.assertRaises(ValueError):
                connect(v0_path)

            # v2 DB with existing tables fails fast
            v2_path = base / "legacy-v2.sqlite3"
            with closing(sqlite3.connect(v2_path)) as raw:
                raw.execute("CREATE TABLE roles (id TEXT PRIMARY KEY)")
                raw.execute("PRAGMA user_version = 2")
                raw.commit()
            with self.assertRaises(ValueError):
                connect(v2_path)

            # Empty DB with unexpected non-zero user_version fails fast
            bad_empty_path = base / "bad-version.sqlite3"
            with closing(sqlite3.connect(bad_empty_path)) as raw:
                raw.execute("PRAGMA user_version = 2")
                raw.commit()
            with self.assertRaises(ValueError):
                connect(bad_empty_path)

            # Fresh v3 DB sets user_version=3 and foreign_keys=ON
            v3_path = base / "virtualmate-v3.sqlite3"
            with closing(connect(v3_path)) as conn:
                self.assertEqual(
                    conn.execute("PRAGMA user_version").fetchone()[0],
                    SCHEMA_VERSION,
                )
                self.assertEqual(
                    conn.execute("PRAGMA foreign_keys").fetchone()[0],
                    1,
                )

    def test_create_update_list_delete_and_persistence_across_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate-v3.sqlite3"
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
                conversations.append(
                    survivor_conv.id,
                    UserMessage(
                        message_id="m-survivor",
                        content=(TextContent(text="还在"),),
                    ),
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
                        "SELECT COUNT(*) FROM message_entries WHERE conversation_id = ?",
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

                # Survivor data remains intact
                self.assertEqual(roles.get(survivor.id).id, survivor.id)
                self.assertEqual(
                    len(conversations.entries_for_role(survivor.id)),
                    1,
                )
                self.assertEqual(
                    len(memories.list_for_role(survivor.id)),
                    1,
                )
