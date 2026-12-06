"""验证聊天直接发图：ImageContent 校验、AttachmentStore、级联清理、视觉直传与 ImageDescriber 桥接。"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import sys
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from pydantic import ValidationError

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
)
from virtualmate.adapters.openai_chat import _build_provider_messages
from virtualmate.adapters.provider import InlineUserNotice, ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    INTERRUPTED,
    CompactionPolicy,
    ToolResultPruningPolicy,
    estimate_image_tokens,
    estimate_message_token_units,
)
from virtualmate.agent.compaction import ContextGovernor
from virtualmate.agent.context import (
    build_compaction_transcript,
    estimate_ephemeral_images_tokens,
)
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.agent.tool import StopSignal, ToolError
from virtualmate.application import (
    Chat,
    ChatUpdate,
    ResolvedModelRuntime,
    RoleLifecycle,
)
from virtualmate.conversations import (
    AttachmentStore,
    Conversations,
)
from virtualmate.conversations import (
    attachments as att_mod,
)
from virtualmate.desktop import __main__ as desktop_main
from virtualmate.desktop.protocol import (
    MAX_CHAT_IMAGE_BASE64_CHARS,
    MAX_CHAT_IMAGE_LABEL_CHARS,
    ChatImageUpload,
    SendMessage,
)
from virtualmate.messages import (
    MAX_USER_IMAGES,
    AssistantMessage,
    ImageAttachment,
    ImageContent,
    TextContent,
    UserMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import SCHEMA_VERSION, connect
from virtualmate.traces import close_traces, open_traces_best_effort

ATTACHMENT_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp|gif)\Z")


def _encode_b64(raw: bytes) -> str:
    """将二进制图片编码为 ASCII Base64 字符串。"""
    return base64.b64encode(raw).decode("ascii")


def _save_image_bytes(
    image: Image.Image,
    fmt: str,
    *,
    exif_bytes: bytes | None = None,
) -> bytes:
    """使用 Pillow 将图像编码为指定格式字节流。"""
    buf = io.BytesIO()
    if exif_bytes is not None:
        image.save(buf, format=fmt, exif=exif_bytes)
    else:
        image.save(buf, format=fmt)
    return buf.getvalue()


def _make_png_bytes(
    width: int = 32, height: int = 24, color: tuple[int, int, int] = (40, 120, 200)
) -> bytes:
    """构造最小有效 PNG 图片字节流。"""
    return _save_image_bytes(Image.new("RGB", (width, height), color), "PNG")


def _make_exif_rotated_jpeg_bytes(width: int = 120, height: int = 60) -> bytes:
    """构造带 EXIF Orientation=6（顺时针 90 度）标记的 JPEG 字节流。"""
    img = Image.new("RGB", (width, height), (30, 140, 200))
    exif = Image.Exif()
    exif[0x0112] = 6
    return _save_image_bytes(img, "JPEG", exif_bytes=exif.tobytes())


def _make_animated_gif_bytes() -> bytes:
    """构造两帧纯色不同的动态 GIF（帧 0 为红色，帧 1 为蓝色）。"""
    frame0 = Image.new("RGB", (24, 16), (220, 20, 20))
    frame1 = Image.new("RGB", (24, 16), (20, 20, 220))
    buf = io.BytesIO()
    frame0.save(
        buf,
        format="GIF",
        save_all=True,
        append_images=[frame1],
        duration=100,
        loop=0,
    )
    return buf.getvalue()


class _FakeRunGuard:
    """用于 RoleLifecycle 级联删除测试的假运行守卫。"""

    def __init__(self) -> None:
        self.cleared: list[str] = []

    def has_active_run(self, role_id: str) -> bool:
        return False

    def clear_role_state(self, role_id: str) -> None:
        self.cleared.append(role_id)


class UserImageMessageModelTests(unittest.TestCase):
    """验证 ImageContent、UserMessage 多图/纯图校验与会话仓储兼容行为。"""

    def test_image_content_and_user_message_validation(self) -> None:
        valid_name = "0123456789abcdef0123456789abcdef.png"
        img = ImageContent(
            filename=valid_name,
            mime_type="image/png",
            width=800,
            height=600,
            label="  屏幕截图\n第1张   " + ("x" * 150),
        )
        self.assertEqual(img.type, "image")
        self.assertEqual(len(img.label), 120)
        self.assertNotIn("\n", img.label)

        with self.assertRaises(ValidationError):
            setattr(img, "label", "mutated")

        for bad_name in (
            "../0123456789abcdef0123456789abcdef.png",
            "0123456789ABCDEF0123456789ABCDEF.png",
            "0123456789abcdef0123456789abcdef.svg",
            "short.png",
            f"{valid_name}\n",
        ):
            with self.subTest(bad_name=bad_name), self.assertRaises(ValidationError):
                ImageContent(
                    filename=bad_name,
                    mime_type="image/png",
                    width=100,
                    height=100,
                )

        # Image-only UserMessage allowed; message_text skips ImageContent
        img_only = UserMessage(message_id="u1", content=(img,))
        self.assertEqual(message_text(img_only), "")

        # Mixed text + up to MAX_USER_IMAGES (4) allowed
        mixed = UserMessage(
            message_id="u2",
            content=(
                TextContent(text="请看看这几张图"),
                *(img for _ in range(MAX_USER_IMAGES)),
            ),
        )
        self.assertEqual(message_text(mixed), "请看看这几张图")

        # 5 images rejected
        with self.assertRaises(ValidationError):
            UserMessage(
                message_id="u3",
                content=tuple(img for _ in range(MAX_USER_IMAGES + 1)),
            )

        # Empty text without images still rejected
        with self.assertRaises(ValidationError):
            UserMessage(message_id="u4", content=(TextContent(text="   "),))

    def test_repository_previews_search_and_attachment_listing(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "v8.sqlite3")) as conn,
        ):
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
            )
            roles = Roles(conn)
            convs = Conversations(conn)
            role_a = roles.create("角色A", "温柔")
            role_b = roles.create("角色B", "认真")
            conv_a = convs.for_role(role_a.id)
            conv_b = convs.for_role(role_b.id)

            img_a1 = ImageContent(
                filename="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.png",
                mime_type="image/png",
                width=100,
                height=100,
            )
            img_a2 = ImageContent(
                filename="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.jpg",
                mime_type="image/jpeg",
                width=200,
                height=150,
            )
            img_b1 = ImageContent(
                filename="cccccccccccccccccccccccccccccccc.webp",
                mime_type="image/webp",
                width=300,
                height=200,
            )

            # Image-only message preview shows "[图片]"
            convs.append(conv_a.id, UserMessage(message_id="ua1", content=(img_a1,)))
            convs.append(
                conv_b.id,
                UserMessage(
                    message_id="ub1",
                    content=(TextContent(text="带字的图片"), img_b1),
                ),
            )
            previews = convs.latest_previews()
            self.assertEqual(previews[role_a.id].preview_text, "[图片]")
            self.assertEqual(previews[role_b.id].preview_text, "带字的图片")

            # Add assistant reply with keyword + verify adjacent image-only context doesn't crash search
            convs.append(
                conv_a.id,
                AssistantMessage(
                    message_id="aa1",
                    content=(TextContent(text="收到你的蓝图设计稿。"),),
                    finish_reason="stop",
                ),
            )
            convs.append(
                conv_a.id,
                UserMessage(
                    message_id="ua2",
                    content=(TextContent(text="补充第二张"), img_a2),
                ),
            )
            hits = convs.search_history_for_role(
                role_a.id, "蓝图", limit=5, context_window=1
            )
            self.assertTrue(any(hit.matched for hit in hits))
            self.assertTrue(any(hit.excerpt == "[图片]" for hit in hits))

            self.assertEqual(
                convs.list_attachment_filenames(role_a.id),
                {img_a1.filename, img_a2.filename},
            )
            self.assertEqual(
                convs.list_attachment_filenames(role_b.id), {img_b1.filename}
            )
            self.assertEqual(
                convs.list_all_attachment_filenames(),
                {img_a1.filename, img_a2.filename, img_b1.filename},
            )


class AttachmentStoreTests(unittest.TestCase):
    """验证 AttachmentStore 编解码、安全边界、级联删除与孤儿清理。"""

    def test_save_formats_exif_gif_resize_compress_and_load(self) -> None:
        with TemporaryDirectory() as directory:
            store_dir = Path(directory) / "attachments"
            store = AttachmentStore(store_dir)

            # 1. PNG / JPEG / WebP / static GIF <= 2 MiB preserved
            samples = (
                (
                    "PNG",
                    "image/png",
                    "png",
                    _save_image_bytes(Image.new("RGB", (40, 30), (10, 20, 30)), "PNG"),
                ),
                (
                    "JPEG",
                    "image/jpeg",
                    "jpg",
                    _save_image_bytes(Image.new("RGB", (40, 30), (10, 20, 30)), "JPEG"),
                ),
                (
                    "WEBP",
                    "image/webp",
                    "webp",
                    _save_image_bytes(Image.new("RGB", (40, 30), (10, 20, 30)), "WEBP"),
                ),
                (
                    "GIF",
                    "image/gif",
                    "gif",
                    _save_image_bytes(Image.new("RGB", (40, 30), (10, 20, 30)), "GIF"),
                ),
            )
            for fmt, expected_mime, expected_ext, raw in samples:
                with self.subTest(fmt=fmt):
                    content = store.save_base64(
                        _encode_b64(raw), label=f"  sample.{expected_ext}  "
                    )
                    self.assertRegex(content.filename, ATTACHMENT_RE)
                    self.assertTrue(content.filename.endswith(f".{expected_ext}"))
                    self.assertEqual(content.mime_type, expected_mime)
                    self.assertEqual((content.width, content.height), (40, 30))
                    self.assertEqual(content.label, f"sample.{expected_ext}")
                    self.assertEqual((store_dir / content.filename).read_bytes(), raw)

                    loaded = store.load_as_attachment(content)
                    assert loaded is not None
                    self.assertEqual(loaded.mime_type, expected_mime)
                    self.assertEqual(base64.b64decode(loaded.data_base64), raw)
                    self.assertEqual(loaded.label, f"sample.{expected_ext}")

            # 2. EXIF orientation=6 rotates upright
            exif_content = store.save_base64(
                _encode_b64(_make_exif_rotated_jpeg_bytes(120, 60)), label="rot.jpg"
            )
            self.assertEqual((exif_content.width, exif_content.height), (60, 120))
            with Image.open(store_dir / exif_content.filename) as out:
                self.assertEqual(out.size, (60, 120))

            # 3. Animated GIF extracts first frame only
            anim_content = store.save_base64(
                _encode_b64(_make_animated_gif_bytes()), label="anim.gif"
            )
            with Image.open(store_dir / anim_content.filename) as out:
                self.assertEqual(getattr(out, "n_frames", 1), 1)
                pixel = out.convert("RGB").getpixel((5, 5))
                assert isinstance(pixel, tuple)
                self.assertGreater(pixel[0], 150)
                self.assertLess(pixel[2], 80)

            # 4. Resize max edge <= 1568 preserving aspect ratio
            wide_raw = _make_png_bytes(2400, 1200)
            wide_content = store.save_base64(_encode_b64(wide_raw))
            self.assertEqual((wide_content.width, wide_content.height), (1568, 784))

            # 5. Exceeding encoded size cap triggers progressive JPEG compression
            noisy = Image.effect_noise((900, 900), 64).convert("RGB")
            noisy_png = _save_image_bytes(noisy, "PNG")
            with patch.object(att_mod, "MAX_ENCODED_ATTACHMENT_BYTES", 400 * 1024):
                comp_content = store.save_base64(_encode_b64(noisy_png))
            self.assertEqual(comp_content.mime_type, "image/jpeg")
            self.assertTrue(comp_content.filename.endswith(".jpg"))
            comp_bytes = (store_dir / comp_content.filename).read_bytes()
            self.assertLessEqual(len(comp_bytes), 400 * 1024)
            with Image.open(io.BytesIO(comp_bytes)) as out:
                self.assertTrue(out.info.get("progressive"))

            self.assertEqual(list(store_dir.glob("*.tmp")), [])

    def test_security_guards_missing_file_symlinks_and_orphan_prune(self) -> None:
        with TemporaryDirectory() as directory:
            base = Path(directory)
            store_dir = base / "attachments"
            store = AttachmentStore(store_dir)

            # Invalid payloads rejected without creating directory
            for bad_b64 in (
                "",
                "   ",
                "not-base64!",
                _encode_b64(b"<svg></svg>"),
                _encode_b64(b"\x89PNG\r\n\x1a\ncorrupt"),
            ):
                with self.subTest(bad=bad_b64[:12]), self.assertRaises(ValueError):
                    store.save_base64(bad_b64)
            self.assertFalse(store_dir.exists())

            # Raw size cap & decompression bomb guard
            small_png = _make_png_bytes(100, 100)
            with (
                patch.object(att_mod, "MAX_RAW_ATTACHMENT_BYTES", 10),
                self.assertRaises(ValueError),
            ):
                store.save_base64(_encode_b64(small_png))
            with (
                patch.object(Image, "MAX_IMAGE_PIXELS", 2000),
                self.assertRaises(ValueError),
            ):
                store.save_base64(_encode_b64(small_png))

            # Missing file returns None safely
            missing_ref = ImageContent(
                filename="ffffffffffffffffffffffffffffffff.png",
                mime_type="image/png",
                width=10,
                height=10,
            )
            self.assertIsNone(store.load_as_attachment(missing_ref))

            # Symlink target rejected on load/delete and skipped in prune_orphans
            active = store.save_base64(_encode_b64(small_png))
            orphan = store.save_base64(_encode_b64(small_png))
            outside = base / "outside.png"
            outside.write_bytes(small_png)
            (store_dir / "keep-me.png").write_bytes(small_png)
            nested = store_dir / "nested"
            nested.mkdir()
            (nested / "22222222222222222222222222222222.png").write_bytes(small_png)

            symlink_name = "11111111111111111111111111111111.png"
            symlink_path = store_dir / symlink_name
            symlink_created = False
            try:
                os.symlink(outside, symlink_path)
                symlink_created = True
            except OSError:
                with (
                    patch.object(Path, "is_symlink", return_value=True),
                    self.assertRaises(ValueError),
                ):
                    store.load_as_attachment(active)
            if symlink_created:
                with self.assertRaises(ValueError):
                    store.load_as_attachment(
                        ImageContent(
                            filename=symlink_name,
                            mime_type="image/png",
                            width=10,
                            height=10,
                        )
                    )
                with self.assertRaises(ValueError):
                    store.delete_best_effort(symlink_name)

            pruned = store.prune_orphans({active.filename})
            self.assertEqual(pruned, 1)
            self.assertTrue((store_dir / active.filename).exists())
            self.assertFalse((store_dir / orphan.filename).exists())
            self.assertTrue((store_dir / "keep-me.png").exists())
            self.assertTrue((nested / "22222222222222222222222222222222.png").exists())
            self.assertTrue(outside.exists())

    def test_role_delete_cascades_attachments_and_startup_prunes_orphans(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "virtualmate-v8.sqlite3")) as conn,
        ):
            attachments_dir = Path(directory) / "attachments"
            store = AttachmentStore(attachments_dir)
            roles = Roles(conn)
            convs = Conversations(conn)
            lifecycle = RoleLifecycle(
                roles,
                _FakeRunGuard(),
                conversations=convs,
                attachments=store,
            )
            role_a = roles.create("角色A", "温柔")
            role_b = roles.create("角色B", "理性")
            conv_a = convs.for_role(role_a.id)
            conv_b = convs.for_role(role_b.id)

            img_a = store.save_base64(_encode_b64(_make_png_bytes(20, 20)))
            img_b = store.save_base64(_encode_b64(_make_png_bytes(24, 24)))
            orphan = store.save_base64(_encode_b64(_make_png_bytes(16, 16)))

            convs.append(conv_a.id, UserMessage(message_id="ua", content=(img_a,)))
            convs.append(conv_b.id, UserMessage(message_id="ub", content=(img_b,)))

            lifecycle.delete(role_a.id)
            self.assertFalse((attachments_dir / img_a.filename).exists())
            self.assertTrue((attachments_dir / img_b.filename).exists())
            self.assertTrue((attachments_dir / orphan.filename).exists())

            # Startup orphan pruning deletes unreferenced file while keeping role_b's attachment
            pruned = store.prune_orphans(convs.list_all_attachment_filenames())
            self.assertEqual(pruned, 1)
            self.assertTrue((attachments_dir / img_b.filename).exists())
            self.assertFalse((attachments_dir / orphan.filename).exists())


class ModelDeliveryAndContextTests(unittest.IsolatedAsyncioTestCase):
    """验证 OpenAIChatModel 多模态投影、历史退化、Token/压缩与 Chat 两条送图路径。"""

    def test_openai_projection_degradation_tokens_and_compaction_transcript(
        self,
    ) -> None:
        img_old = ImageContent(
            filename="11111111111111111111111111111111.png",
            mime_type="image/png",
            width=800,
            height=600,
        )
        img_new = ImageContent(
            filename="22222222222222222222222222222222.jpg",
            mime_type="image/jpeg",
            width=512,
            height=512,
            label="photo.jpg",
        )
        att_new = ImageAttachment(
            mime_type="image/jpeg",
            data_base64="NEW_IMG_B64",
            width=512,
            height=512,
            label="photo.jpg",
        )
        u_old = UserMessage(message_id="u_old", content=(img_old,))
        a_old = AssistantMessage(
            message_id="a_old",
            content=(TextContent(text="看到了第一张图。"),),
            finish_reason="stop",
        )
        u_new = UserMessage(
            message_id="u_new",
            content=(TextContent(text="再看看这张"), img_new),
        )
        req = ModelInput(
            instructions="sys",
            messages=(u_old, a_old, u_new),
            compaction_summary="前情摘要",
            inline_notices=(
                InlineUserNotice(target_message_id="u_new", content="内联提醒"),
            ),
            recalled_memories="召回记忆",
            ephemeral_user_images=(("u_new", (att_new,)),),
        )
        projected = _build_provider_messages(req)
        self.assertEqual(projected[0], {"role": "system", "content": "sys"})
        # Older image-only turn degraded to lightweight non-empty placeholder + summary
        self.assertEqual(
            projected[1],
            {
                "role": "user",
                "content": "前情摘要\n\n[用户发送了图片（image/png，800×600）]",
            },
        )
        # Active user turn carries summary/notices/recalled order in text part + image_url part
        active_msg = projected[3]
        self.assertEqual(active_msg["role"], "user")
        parts = active_msg["content"]
        assert isinstance(parts, list)
        self.assertEqual(
            parts,
            [
                {"type": "text", "text": "内联提醒\n\n召回记忆\n\n再看看这张"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,NEW_IMG_B64"},
                },
            ],
        )

        # Image-only active user turn with no prefixes emits [image_url] without empty text part
        img_only_req = ModelInput(
            instructions="sys",
            messages=(UserMessage(message_id="u_img", content=(img_new,)),),
            ephemeral_user_images=(("u_img", (att_new,)),),
        )
        img_only_projected = _build_provider_messages(img_only_req)
        self.assertEqual(
            img_only_projected[1]["content"],
            [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,NEW_IMG_B64"},
                }
            ],
        )

        # Tokens & compaction transcript
        self.assertGreater(estimate_message_token_units(u_old), 0)
        self.assertEqual(
            estimate_ephemeral_images_tokens((), (("u_new", (att_new,)),)),
            estimate_image_tokens(512, 512),
        )
        transcript = build_compaction_transcript((u_old, a_old, u_new))
        self.assertIn("[用户] [用户发送了图片]", transcript)
        self.assertIn("[用户] 再看看这张 [用户发送了图片]", transcript)
        self.assertNotIn("NEW_IMG_B64", transcript)

    async def test_governor_counts_and_drops_compacted_user_images(self) -> None:
        class SummaryStubModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(
                    delta=(
                        "### 互动近况与约定\n无\n"
                        "### 关键事实与用户决策\n- 摘要\n"
                        "### 工作区与工具状态\n无\n"
                        "### 当前待续事项\n无"
                    )
                )
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        att = ImageAttachment(
            mime_type="image/png",
            data_base64="AAAA",
            width=1568,
            height=1568,
        )
        img = ImageContent(
            filename="33333333333333333333333333333333.png",
            mime_type="image/png",
            width=1568,
            height=1568,
        )
        u1 = UserMessage(
            message_id="u1",
            content=(TextContent(text="第一张图 " + ("detail " * 100)), img),
        )
        a1 = AssistantMessage(
            message_id="a1",
            content=(TextContent(text="回复1 " + ("answer " * 40)),),
            finish_reason="stop",
        )
        u2 = UserMessage(message_id="u2", content=(TextContent(text="第二轮文本"),))
        a2 = AssistantMessage(
            message_id="a2",
            content=(TextContent(text="回复2"),),
            finish_reason="stop",
        )
        u3 = UserMessage(message_id="u3", content=(TextContent(text="第三轮文本"),))
        governor = ContextGovernor(
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=100_000, low_watermark_tokens=80_000
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=900,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=10,
                min_gain_ratio=0.0,
            ),
            allow_usage_anchor=False,
        )
        init_without_img = governor.prepare_initial_context("sys", (u1, a1, u2, a2, u3))
        _, should_compact_without_img = governor.prepare_before_round(
            init_without_img.context, round_number=1
        )
        self.assertFalse(should_compact_without_img)

        init = governor.prepare_initial_context(
            "sys", (u1, a1, u2, a2, u3), ephemeral_user_images=(("u1", (att,)),)
        )
        _, should_compact = governor.prepare_before_round(init.context, round_number=1)
        self.assertTrue(should_compact)
        step = await governor.compact_before_round(
            init.context,
            model=SummaryStubModel(),
            stop=asyncio.Event(),
            round_number=2,
        )
        self.assertEqual(step.event_status, "ok")
        self.assertEqual(step.request.ephemeral_user_images, ())

    async def test_chat_send_no_vision_fail_fast_and_db_rollback(self) -> None:
        class StubModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="plain")
                yield ProviderTextDeltaEvent(delta="ok")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "v8.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role = roles.create("小岚", "温柔")
            convs = Conversations(conn)
            attachments_dir = Path(directory) / "attachments"
            attachments = AttachmentStore(attachments_dir)
            trace_conn, trace_sink = open_traces_best_effort(
                Path(directory) / "traces.sqlite3"
            )
            try:
                chat = Chat(
                    roles,
                    convs,
                    RoleMemories(conn),
                    StubModel(),
                    trace_sink,
                    lambda _u: None,
                    vision_enabled=False,
                    image_describer=None,
                    attachments=attachments,
                )
                png_b64 = _encode_b64(_make_png_bytes(32, 24))
                with self.assertRaisesRegex(ValueError, "当前聊天模型未开启视觉能力"):
                    chat.send(role.id, "", images=[(png_b64, "shot.png")])
                self.assertFalse(attachments_dir.exists())
                self.assertEqual(convs.entries_for_role(role.id), [])

                # Vision enabled + DB failure rolls back saved files
                vision_chat = Chat(
                    roles,
                    convs,
                    RoleMemories(conn),
                    StubModel(),
                    trace_sink,
                    lambda _u: None,
                    vision_enabled=True,
                    attachments=attachments,
                )
                conn.executescript(
                    """
                    CREATE TRIGGER reject_entry_insert BEFORE INSERT ON conversation_entries
                    BEGIN SELECT RAISE(ABORT, 'synthetic db failure'); END;
                    """
                )
                with self.assertRaises(Exception):
                    vision_chat.send(role.id, "看看", images=[(png_b64, "shot.png")])
                self.assertEqual(list(attachments_dir.iterdir()), [])
                conn.execute("DROP TRIGGER reject_entry_insert")
                await vision_chat.close()
                await chat.close()
            finally:
                if trace_conn is not None:
                    close_traces(trace_conn)

    async def test_chat_send_direct_vision_retry_continue_and_zero_base64(self) -> None:
        captured_requests: list[ModelInput] = []

        class VisionModeModel(StreamingProvider):
            def __init__(self) -> None:
                self.fail_next = False
                self.interrupt_next = False

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                captured_requests.append(request)
                if self.fail_next:
                    self.fail_next = False
                    yield ProviderErrorEvent(error_kind="timeout", retryable=False)
                    return
                if self.interrupt_next:
                    self.interrupt_next = False
                    yield ProviderResponseStartEvent(model="gpt-4o")
                    yield ProviderTextDeltaEvent(delta="半截回复")
                    yield ProviderResponseEndEvent(
                        finish_reason="interrupted", message=AssistantSnapshot()
                    )
                    return
                yield ProviderResponseStartEvent(model="gpt-4o")
                yield ProviderTextDeltaEvent(delta="已看到图片。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "virtualmate-v8.sqlite3")) as conn,
        ):
            v8_path = Path(directory) / "virtualmate-v8.sqlite3"
            traces_path = Path(directory) / "traces.sqlite3"
            trace_conn, trace_sink = open_traces_best_effort(traces_path)
            try:
                roles = Roles(conn)
                role = roles.create("小岚", "温柔")
                convs = Conversations(conn)
                attachments = AttachmentStore(Path(directory) / "attachments")
                model = VisionModeModel()
                done = asyncio.Event()

                def on_update(update: ChatUpdate) -> None:
                    if update.outcome is not None:
                        done.set()

                chat = Chat(
                    roles,
                    convs,
                    RoleMemories(conn),
                    model,
                    trace_sink,
                    on_update,
                    vision_enabled=True,
                    attachments=attachments,
                )
                png_b64 = _encode_b64(_make_png_bytes(64, 48))

                # 1. Fail first -> retry -> interrupt -> continue should ALL attach ephemeral_user_images
                model.fail_next = True
                chat.send(role.id, "", images=[(png_b64, "design.png")])
                async with asyncio.timeout(5):
                    await done.wait()
                done.clear()
                self.assertEqual(chat.history(role.id).recovery, "retry")

                model.interrupt_next = True
                chat.start(role.id, recovery="retry")
                async with asyncio.timeout(5):
                    await done.wait()
                done.clear()
                self.assertEqual(chat.history(role.id).recovery, "continue")

                chat.start(role.id, recovery="continue")
                async with asyncio.timeout(5):
                    await done.wait()
                done.clear()

                self.assertEqual(len(captured_requests), 3)
                for req in captured_requests:
                    self.assertEqual(len(req.ephemeral_user_images), 1)
                    _, atts = req.ephemeral_user_images[0]
                    self.assertEqual(atts[0].data_base64, png_b64)
                    self.assertEqual(atts[0].label, "design.png")

                # 2. Next text-only turn drops older ephemeral_user_images
                chat.send(role.id, "第二轮只发文字")
                async with asyncio.timeout(5):
                    await done.wait()
                done.clear()
                self.assertEqual(captured_requests[-1].ephemeral_user_images, ())
                await chat.close()

                # Zero base64 persisted in SQLite or traces
                self.assertNotIn(png_b64.encode("utf-8"), v8_path.read_bytes())
                self.assertNotIn(png_b64.encode("utf-8"), traces_path.read_bytes())
            finally:
                if trace_conn is not None:
                    close_traces(trace_conn)

    async def test_chat_send_image_describer_bridge_and_cancellation(self) -> None:
        captured_requests: list[ModelInput] = []

        class PlainChatModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                captured_requests.append(request)
                yield ProviderResponseStartEvent(model="plain")
                yield ProviderTextDeltaEvent(delta="基于识图描述作答。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        class CancellableDescriber:
            def __init__(self) -> None:
                self.started = asyncio.Event()
                self.hold = True
                self.calls = 0

            async def describe(
                self,
                image: ImageAttachment,
                *,
                path: str | None = None,
                stop: StopSignal | None = None,
            ) -> str:
                self.calls += 1
                self.started.set()
                if self.hold and stop is not None:
                    await stop.wait()
                    raise ToolError(INTERRUPTED)
                return f"客观描述：{path} 为 {image.width}x{image.height} 蓝色图。"

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "virtualmate-v8.sqlite3")) as conn,
        ):
            v8_path = Path(directory) / "virtualmate-v8.sqlite3"
            traces_path = Path(directory) / "traces.sqlite3"
            trace_conn, trace_sink = open_traces_best_effort(traces_path)
            try:
                roles = Roles(conn)
                role = roles.create("小岚", "温柔")
                convs = Conversations(conn)
                attachments = AttachmentStore(Path(directory) / "attachments")
                describer = CancellableDescriber()
                done = asyncio.Event()
                outcomes: list[str] = []

                def on_update(update: ChatUpdate) -> None:
                    if update.outcome is not None:
                        outcomes.append(update.outcome.status)
                        done.set()

                chat = Chat(
                    roles,
                    convs,
                    RoleMemories(conn),
                    PlainChatModel(),
                    trace_sink,
                    on_update,
                    runtime_resolver=lambda: ResolvedModelRuntime(
                        model=PlainChatModel(),
                        model_name="plain",
                        context_window_tokens=64_000,
                        compaction_policy=CompactionPolicy.for_context_window(64_000),
                        vision_enabled=False,
                        image_describer=describer,
                    ),
                    attachments=attachments,
                )
                png_b64 = _encode_b64(_make_png_bytes(48, 36))

                # 1. Cancel mid-description -> cleanly stops with recovery="retry"
                run_id = chat.send(role.id, "帮我看看", images=[(png_b64, "ui.png")])
                async with asyncio.timeout(5):
                    await describer.started.wait()
                chat.stop(run_id)
                async with asyncio.timeout(5):
                    await done.wait()
                done.clear()
                self.assertEqual(outcomes[-1], "cancelled")
                self.assertEqual(captured_requests, [])
                self.assertEqual(chat.history(role.id).recovery, "retry")

                # 2. Retry succeeds via InlineUserNotice anchored on the UserMessage
                describer.hold = False
                chat.start(role.id, recovery="retry")
                async with asyncio.timeout(5):
                    await done.wait()
                done.clear()
                self.assertEqual(outcomes[-1], "ok")
                self.assertEqual(len(captured_requests), 1)
                req = captured_requests[0]
                self.assertEqual(req.ephemeral_user_images, ())
                user_msg = convs.entries_for_role(role.id)[0].message
                assert isinstance(user_msg, UserMessage)
                # Persisted UserMessage remains untouched (ADR 0010 append-only)
                self.assertEqual(message_text(user_msg), "帮我看看")
                self.assertTrue(
                    any(
                        notice.target_message_id == user_msg.message_id
                        and "客观描述：ui.png 为 48x36 蓝色图。" in notice.content
                        for notice in req.inline_notices
                    )
                )
                await chat.close()

                # Zero base64 in SQLite and traces
                self.assertNotIn(png_b64.encode("utf-8"), v8_path.read_bytes())
                self.assertNotIn(png_b64.encode("utf-8"), traces_path.read_bytes())
            finally:
                if trace_conn is not None:
                    close_traces(trace_conn)

    async def test_desktop_serve_prunes_orphan_attachments_on_startup(self) -> None:
        class StubModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            attachments_dir = data_dir / "attachments"
            store = AttachmentStore(attachments_dir)
            with closing(connect(data_dir / "virtualmate-v9.sqlite3")) as conn:
                roles = Roles(conn)
                convs = Conversations(conn)
                role = roles.create("角色", "认真")
                conv = convs.for_role(role.id)
                referenced = store.save_base64(_encode_b64(_make_png_bytes(12, 12)))
                orphan = store.save_base64(_encode_b64(_make_png_bytes(14, 14)))
                convs.append(
                    conv.id, UserMessage(message_id="u1", content=(referenced,))
                )

            with patch.object(sys.stdin, "readline", return_value=""):
                await desktop_main.serve(data_dir, StubModel())

            self.assertTrue((attachments_dir / referenced.filename).exists())
            self.assertFalse((attachments_dir / orphan.filename).exists())


class DesktopSendMessageProtocolTest(unittest.IsolatedAsyncioTestCase):
    """覆盖桌面协议 SendMessage / ChatImageUpload 校验与 chat.send 端到端转发。"""

    def test_send_message_protocol_validation(self) -> None:
        # Image-only via JSON list payload
        img_only = SendMessage.model_validate(
            {
                "role_id": "role-1",
                "text": "   ",
                "images": [{"base64": "AAAA", "label": "shot.png"}],
            }
        )
        self.assertEqual(img_only.text, "   ")
        self.assertEqual(len(img_only.images), 1)
        self.assertEqual(img_only.images[0].label, "shot.png")

        # Text + up to 4 images via tuple
        four_images = tuple(
            ChatImageUpload(base64=f"img{i}", label=f"p{i}.png") for i in range(4)
        )
        mixed = SendMessage(role_id="role-1", text="看下这四张图", images=four_images)
        self.assertEqual(len(mixed.images), 4)

        # Reject > 4 images
        with self.assertRaises(ValidationError):
            SendMessage.model_validate(
                {
                    "role_id": "role-1",
                    "text": "",
                    "images": [{"base64": f"img{i}"} for i in range(5)],
                }
            )

        # Reject empty text + empty images with canonical Chinese message
        with self.assertRaises(ValidationError) as ctx:
            SendMessage.model_validate(
                {"role_id": "role-1", "text": "  \n ", "images": []}
            )
        self.assertEqual(
            desktop_main._validation_error_message(ctx.exception),
            "请输入消息。",
        )

        # Reject empty/oversized base64 and oversized label
        with self.assertRaises(ValidationError):
            ChatImageUpload(base64="")
        with self.assertRaises(ValidationError):
            ChatImageUpload(base64="a" * (MAX_CHAT_IMAGE_BASE64_CHARS + 1))
        with self.assertRaises(ValidationError):
            ChatImageUpload(base64="AAAA", label="x" * (MAX_CHAT_IMAGE_LABEL_CHARS + 1))

    async def test_desktop_serve_forwards_chat_send_images(self) -> None:
        import json
        import threading

        captured_inputs: list[ModelInput] = []

        class VisionStubModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                captured_inputs.append(request)
                yield ProviderResponseStartEvent(model="fixture-vision")
                yield ProviderTextDeltaEvent(delta="收到图片")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            with closing(connect(data_dir / "virtualmate-v9.sqlite3")) as conn:
                role = Roles(conn).create("小岚", "温柔")

            png_b64 = _encode_b64(_make_png_bytes(20, 16))
            req_line = (
                json.dumps(
                    {
                        "id": 1,
                        "method": "chat.send",
                        "params": {
                            "role_id": role.id,
                            "text": "",
                            "images": [{"base64": png_b64, "label": "clip.png"}],
                        },
                    }
                )
                + "\n"
            )
            lines = iter([req_line, ""])
            emitted: list[dict[str, object]] = []
            done = threading.Event()

            def fake_write(message: object) -> None:
                payload = message.model_dump(mode="json")  # type: ignore[attr-defined]
                emitted.append(payload)
                update = payload.get("update")
                if isinstance(update, dict) and update.get("outcome") is not None:
                    done.set()

            def fake_readline() -> str:
                value = next(lines)
                if value == "":
                    assert done.wait(timeout=5), "Timed out waiting for chat outcome"
                return value

            with (
                patch.object(desktop_main, "write", side_effect=fake_write),
                patch.object(sys.stdin, "readline", side_effect=fake_readline),
            ):
                await desktop_main.serve(
                    data_dir, VisionStubModel(), vision_enabled=True
                )

            success = [item for item in emitted if item.get("id") == 1]
            self.assertEqual(len(success), 1)
            self.assertIn("result", success[0])
            self.assertEqual(len(captured_inputs), 1)
            self.assertEqual(len(captured_inputs[0].ephemeral_user_images), 1)
            _, attachments = captured_inputs[0].ephemeral_user_images[0]
            self.assertEqual(len(attachments), 1)
            self.assertEqual(attachments[0].label, "clip.png")

            with closing(connect(data_dir / "virtualmate-v9.sqlite3")) as conn:
                entries = Conversations(conn).entries_for_role(role.id)
                self.assertEqual(len(entries), 2)
                user_msg = entries[0].message
                assert isinstance(user_msg, UserMessage)
                self.assertEqual(len(user_msg.content), 1)
                assert isinstance(user_msg.content[0], ImageContent)
                self.assertTrue(
                    (data_dir / "attachments" / user_msg.content[0].filename).exists()
                )


if __name__ == "__main__":
    unittest.main()
