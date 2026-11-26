import base64
import os
import re
import struct
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from virtualmate.application import RoleLifecycle
from virtualmate.conversations import Conversations
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import MAX_BASE64_CHARS, AvatarStore, Roles
from virtualmate.storage import connect

AVATAR_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp)\Z")
MAX_AVATAR_BYTES = 2 * 1024 * 1024


def make_png(
    width: int = 16, height: int = 16, *, total_bytes: int | None = None
) -> bytes:
    header = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
    )
    if total_bytes is None:
        return header
    assert total_bytes >= len(header)
    return header + b"\x00" * (total_bytes - len(header))


def make_jpeg() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"


def make_webp(chunk: bytes = b"VP8 ") -> bytes:
    return b"RIFF\x00\x00\x00\x00WEBP" + chunk + b"\x00\x00\x00\x00"


class FakeRunGuard:
    def __init__(self, active: set[str] | None = None) -> None:
        self.active = active or set()
        self.cleared: list[str] = []

    def has_active_run(self, role_id: str) -> bool:
        return role_id in self.active

    def clear_role_state(self, role_id: str) -> None:
        self.cleared.append(role_id)


class AvatarStoreTest(unittest.TestCase):
    def test_accepts_valid_png_jpeg_and_webp(self) -> None:
        with TemporaryDirectory() as directory:
            avatars_dir = Path(directory) / "avatars"
            store = AvatarStore(avatars_dir)

            samples = (
                ("png", make_png(8192, 8192)),
                ("jpg", make_jpeg()),
                ("webp", make_webp(b"VP8 ")),
                ("webp", make_webp(b"VP8L")),
                ("webp", make_webp(b"VP8X")),
            )
            for ext, payload in samples:
                with self.subTest(ext=ext):
                    encoded = base64.b64encode(payload).decode("ascii")
                    filename = store.save_base64(encoded)
                    self.assertRegex(filename, AVATAR_RE)
                    self.assertTrue(filename.endswith(f".{ext}"))
                    saved_path = avatars_dir / filename
                    self.assertTrue(saved_path.is_file())
                    self.assertEqual(saved_path.read_bytes(), payload)

            self.assertEqual(list(avatars_dir.glob("*.tmp")), [])

    def test_rejects_unsupported_and_malformed_images(self) -> None:
        with TemporaryDirectory() as directory:
            store = AvatarStore(Path(directory) / "avatars")

            invalid_payloads = (
                ("truncated_png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
                ("png_no_ihdr", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20),
                ("png_zero_width", make_png(0, 16)),
                ("png_zero_height", make_png(16, 0)),
                ("png_over_width", make_png(8193, 16)),
                ("png_over_height", make_png(16, 8193)),
                ("svg", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
                ("gif", b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff"),
                ("bmp", b"BM" + b"\x00" * 30),
                ("disguised_text", b"not really an image payload at all"),
                ("short_jpeg", b"\xff\xd8\xff\xe0short"),
                ("bad_jpeg_marker", b"\xff\xd8\xff\x00" + b"\x00" * 16),
                ("short_webp", b"RIFF\x00\x00\x00\x00WEBP"),
                ("bad_webp_chunk", b"RIFF\x00\x00\x00\x00WEBPXXXX\x00\x00\x00\x00"),
            )
            for label, payload in invalid_payloads:
                with self.subTest(label=label):
                    encoded = base64.b64encode(payload).decode("ascii")
                    with self.assertRaisesRegex(
                        ValueError, "仅支持 PNG、JPG 或 WebP 格式的头像图片。"
                    ):
                        store.save_base64(encoded)

            self.assertFalse((Path(directory) / "avatars").exists())

    def test_size_and_base64_validation_boundaries(self) -> None:
        with TemporaryDirectory() as directory:
            store = AvatarStore(Path(directory) / "avatars")

            exact_2mib = base64.b64encode(
                make_png(total_bytes=MAX_AVATAR_BYTES)
            ).decode("ascii")
            saved_name = store.save_base64(exact_2mib)
            self.assertEqual(
                (Path(directory) / "avatars" / saved_name).stat().st_size,
                MAX_AVATAR_BYTES,
            )

            over_2mib = base64.b64encode(
                make_png(total_bytes=MAX_AVATAR_BYTES + 1)
            ).decode("ascii")
            with self.assertRaisesRegex(ValueError, "头像图片不能超过 2 MB。"):
                store.save_base64(over_2mib)

            over_chars = "A" * (MAX_BASE64_CHARS + 1)
            with self.assertRaisesRegex(ValueError, "头像图片不能超过 2 MB。"):
                store.save_base64(over_chars)

            for invalid_b64 in ("", "   ", "not-valid-base64!", "AA=="[:-1]):
                with (
                    self.subTest(invalid_b64=repr(invalid_b64)),
                    self.assertRaisesRegex(ValueError, "头像图片数据无效。"),
                ):
                    store.save_base64(invalid_b64)

    def test_delete_rejects_traversal_and_symlinks_and_handles_permission_error(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            avatars_dir = base / "avatars"
            store = AvatarStore(avatars_dir)
            valid_name = store.save_base64(base64.b64encode(make_png()).decode("ascii"))
            outside_file = base / "outside.png"
            outside_file.write_bytes(make_png())

            self.assertFalse(store.delete_best_effort(None))
            self.assertFalse(
                store.delete_best_effort("ffffffffffffffffffffffffffffffff.png")
            )

            for bad_name in (
                f"../{valid_name}",
                f"avatars/{valid_name}",
                "..\\outside.png",
                "0123456789ABCDEF0123456789ABCDEF.png",
                "0123456789abcdef0123456789abcdef.svg",
                "not-a-uuid.png",
                f"{valid_name}\n",
            ):
                with (
                    self.subTest(bad_name=repr(bad_name)),
                    self.assertRaisesRegex(ValueError, "无效的头像文件名。"),
                ):
                    store.delete_best_effort(bad_name)

            # PermissionError degrades gracefully to False
            with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                self.assertFalse(store.delete_best_effort(valid_name))
            self.assertTrue((avatars_dir / valid_name).exists())

            # Symlink target is rejected
            symlink_name = "11111111111111111111111111111111.png"
            symlink_path = avatars_dir / symlink_name
            try:
                os.symlink(outside_file, symlink_path)
            except OSError:
                with (
                    patch.object(Path, "is_symlink", return_value=True),
                    self.assertRaisesRegex(ValueError, "无效的头像文件名。"),
                ):
                    store.delete_best_effort(valid_name)
            else:
                with self.assertRaisesRegex(ValueError, "无效的头像文件名。"):
                    store.delete_best_effort(symlink_name)
                self.assertTrue(outside_file.exists())

            # Symlink avatars_dir is rejected on save
            symlink_dir = base / "avatars-link"
            try:
                os.symlink(avatars_dir, symlink_dir, target_is_directory=True)
            except OSError:
                pass
            else:
                link_store = AvatarStore(symlink_dir)
                with self.assertRaisesRegex(ValueError, "头像存储目录无效。"):
                    link_store.save_base64(base64.b64encode(make_png()).decode("ascii"))
                self.assertEqual(link_store.prune_orphans(set()), 0)

            self.assertTrue(store.delete_best_effort(valid_name))
            self.assertFalse((avatars_dir / valid_name).exists())

    def test_prune_orphans_is_non_recursive_and_skips_non_managed_entries(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            avatars_dir = base / "avatars"
            store = AvatarStore(avatars_dir)

            # Missing directory returns 0 safely
            self.assertEqual(store.prune_orphans(set()), 0)

            active_name = store.save_base64(
                base64.b64encode(make_png()).decode("ascii")
            )
            orphan_a = store.save_base64(base64.b64encode(make_jpeg()).decode("ascii"))
            orphan_b = store.save_base64(base64.b64encode(make_webp()).decode("ascii"))

            non_uuid_file = avatars_dir / "keep-me.png"
            non_uuid_file.write_bytes(make_png())
            tmp_file = avatars_dir / "abandoned.tmp"
            tmp_file.write_bytes(b"temp")

            nested_dir = avatars_dir / "nested"
            nested_dir.mkdir()
            nested_managed = nested_dir / "22222222222222222222222222222222.png"
            nested_managed.write_bytes(make_png())

            outside_file = base / "outside.png"
            outside_file.write_bytes(make_png())
            symlink_orphan = avatars_dir / "33333333333333333333333333333333.png"
            symlink_created = False
            try:
                os.symlink(outside_file, symlink_orphan)
                symlink_created = True
            except OSError:
                pass

            deleted = store.prune_orphans({active_name})
            self.assertEqual(deleted, 2)
            self.assertTrue((avatars_dir / active_name).exists())
            self.assertFalse((avatars_dir / orphan_a).exists())
            self.assertFalse((avatars_dir / orphan_b).exists())
            self.assertTrue(non_uuid_file.exists())
            self.assertTrue(tmp_file.exists())
            self.assertTrue(nested_managed.exists())
            if symlink_created:
                self.assertTrue(symlink_orphan.is_symlink())
                self.assertTrue(outside_file.exists())


class RoleLifecycleAvatarRollbackTest(unittest.TestCase):
    def test_create_update_delete_and_db_failure_rollback(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "roles.sqlite3")) as conn,
        ):
            avatars_dir = Path(directory) / "avatars"
            avatars = AvatarStore(avatars_dir)
            roles = Roles(conn)
            runs = FakeRunGuard()
            lifecycle = RoleLifecycle(roles, runs, avatars=avatars)

            png_b64 = base64.b64encode(make_png()).decode("ascii")
            jpg_b64 = base64.b64encode(make_jpeg()).decode("ascii")
            webp_b64 = base64.b64encode(make_webp()).decode("ascii")

            created = lifecycle.create("小岚", "温和", avatar_base64=png_b64)
            assert created.avatar is not None
            first_avatar = created.avatar
            self.assertTrue((avatars_dir / first_avatar).is_file())

            # Updating missing role fails before saving new file
            with self.assertRaisesRegex(ValueError, "角色不存在。"):
                lifecycle.update(
                    "missing-role",
                    name="不存在",
                    soul="不会保存头像",
                    avatar_action="replace",
                    avatar_base64=jpg_b64,
                )
            self.assertEqual([p.name for p in avatars_dir.iterdir()], [first_avatar])

            # DB insert failure rolls back newly saved avatar
            conn.executescript("""
                CREATE TRIGGER reject_role_insert BEFORE INSERT ON roles
                BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END;
            """)
            with self.assertRaises(Exception):
                lifecycle.create("失败角色", "回滚头像", avatar_base64=jpg_b64)
            self.assertEqual([p.name for p in avatars_dir.iterdir()], [first_avatar])
            conn.execute("DROP TRIGGER reject_role_insert")

            # DB update failure rolls back new avatar while preserving old avatar
            conn.executescript("""
                CREATE TRIGGER reject_role_update BEFORE UPDATE ON roles
                BEGIN SELECT RAISE(ABORT, 'synthetic update failure'); END;
            """)
            with self.assertRaises(Exception):
                lifecycle.update(
                    created.id,
                    name="小岚",
                    soul="温和",
                    avatar_action="replace",
                    avatar_base64=jpg_b64,
                )
            self.assertEqual([p.name for p in avatars_dir.iterdir()], [first_avatar])
            self.assertEqual(roles.get(created.id).avatar, first_avatar)

            with self.assertRaises(Exception):
                lifecycle.update(
                    created.id,
                    name="小岚",
                    soul="温和",
                    avatar_action="remove",
                )
            self.assertTrue((avatars_dir / first_avatar).is_file())
            conn.execute("DROP TRIGGER reject_role_update")

            # Successful replace cleans old file and installs new file
            replaced = lifecycle.update(
                created.id,
                name="小岚",
                soul="温和",
                avatar_action="replace",
                avatar_base64=jpg_b64,
            )
            assert replaced.avatar is not None
            second_avatar = replaced.avatar
            self.assertNotEqual(second_avatar, first_avatar)
            self.assertFalse((avatars_dir / first_avatar).exists())
            self.assertTrue((avatars_dir / second_avatar).is_file())

            # Active run blocks replace/remove/delete without touching files
            runs.active.add(created.id)
            with self.assertRaisesRegex(
                ValueError, "当前角色正在回复，暂时无法编辑角色。"
            ):
                lifecycle.update(
                    created.id,
                    name="小岚",
                    soul="温和",
                    avatar_action="replace",
                    avatar_base64=webp_b64,
                )
            self.assertEqual([p.name for p in avatars_dir.iterdir()], [second_avatar])
            runs.active.clear()

            # Remove deletes existing avatar
            removed = lifecycle.update(
                created.id,
                name="小岚",
                soul="温和",
                avatar_action="remove",
            )
            self.assertIsNone(removed.avatar)
            self.assertEqual(list(avatars_dir.iterdir()), [])

            # Re-attach avatar and verify delete cleans both DB and file
            restored = lifecycle.update(
                created.id,
                name="小岚",
                soul="温和",
                avatar_action="replace",
                avatar_base64=webp_b64,
            )
            assert restored.avatar is not None
            self.assertTrue((avatars_dir / restored.avatar).is_file())
            Conversations(conn).for_role(created.id)
            RoleMemories(conn).add(created.id, "记忆")

            deleted_avatar = lifecycle.delete(created.id)
            self.assertEqual(deleted_avatar, restored.avatar)
            self.assertEqual(runs.cleared, [created.id])
            self.assertEqual(list(avatars_dir.iterdir()), [])
