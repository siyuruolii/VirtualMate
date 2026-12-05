"""覆盖 read_file 多模态图片魔数识别、安全预处理、瞬态附件契约、视觉 token 估算与开关解析。"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import unittest
from collections.abc import AsyncGenerator
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from pydantic import JsonValue, ValidationError

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
)
from virtualmate.adapters.provider import ModelInput, ToolDefinition
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    AgentEndEvent,
    CompactionPolicy,
    Tool,
    ToolMetadata,
    ToolResultPruningPolicy,
    estimate_image_tokens,
)
from virtualmate.agent.compaction import ContextGovernor
from virtualmate.agent.loop import run_agent_loop
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.agent.tool import StopSignal, ToolError, ToolProgress
from virtualmate.agent.tools import _image_io, read_file_tool, workspace_read_tools
from virtualmate.desktop.__main__ import parse_model_vision
from virtualmate.messages import (
    AssistantMessage,
    ImageAttachment,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    UserMessage,
)


def _noop_progress(_content: object) -> None:
    """忽略工具进度回调。"""


def _save_image_bytes(
    image: Image.Image,
    fmt: str,
    *,
    exif_bytes: bytes | None = None,
) -> bytes:
    """将 Pillow Image 对象编码为指定格式的字节流。"""
    buf = io.BytesIO()
    if exif_bytes is not None:
        image.save(buf, format=fmt, exif=exif_bytes)
    else:
        image.save(buf, format=fmt)
    return buf.getvalue()


def _make_animated_gif_bytes() -> bytes:
    """生成两帧纯色不同的动态 GIF 字节流（帧 0 为红色，帧 1 为蓝色）。"""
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


def _make_exif_rotated_jpeg_bytes(width: int = 120, height: int = 60) -> bytes:
    """生成带 EXIF Orientation=6（顺时针 90 度）标记的 JPEG 字节流。"""
    img = Image.new("RGB", (width, height), (30, 140, 200))
    exif = Image.Exif()
    exif[0x0112] = 6
    return _save_image_bytes(img, "JPEG", exif_bytes=exif.tobytes())


class ReadFileImagesTest(unittest.IsolatedAsyncioTestCase):
    """验证 read_file 图片读取管线、安全防护、瞬态模型约束与视觉开关。"""

    def test_detect_image_mime_strict_magic_headers(self) -> None:
        self.assertEqual(
            _image_io.detect_image_mime(b"\x89PNG\r\n\x1a\nrest"), "image/png"
        )
        self.assertEqual(_image_io.detect_image_mime(b"\xff\xd8\xff\xe0"), "image/jpeg")
        self.assertEqual(
            _image_io.detect_image_mime(b"RIFF\x12\x34\x56\x78WEBP"), "image/webp"
        )
        self.assertIsNone(_image_io.detect_image_mime(b"RIFF\x12\x34\x56\x78WAVE"))
        self.assertEqual(_image_io.detect_image_mime(b"GIF87a..."), "image/gif")
        self.assertEqual(_image_io.detect_image_mime(b"GIF89a..."), "image/gif")
        self.assertIsNone(_image_io.detect_image_mime(b"MZ\x90\x00\x03\x00"))
        self.assertIsNone(_image_io.detect_image_mime(b"plain text"))

    def test_image_attachment_and_tool_result_message_persistence_guard(self) -> None:
        att = ImageAttachment(
            mime_type="image/png",
            data_base64="AAAA",
            width=10,
            height=20,
            label="sample.png",
        )
        with self.assertRaises(ValidationError):
            setattr(att, "label", "mutated")
        with self.assertRaises(ValidationError):
            ImageAttachment(
                mime_type="image/bmp",  # type: ignore[arg-type]
                data_base64="AAAA",
                width=10,
                height=20,
            )
        with self.assertRaises(ValidationError):
            ImageAttachment(
                mime_type="image/png",
                data_base64="AAAA",
                width=0,
                height=20,
            )

        res = ToolResult(
            content=(TextContent(text="ok"),),
            metadata={"kind": "image"},
            ephemeral_images=(att,),
        )
        dumped = res.model_dump(mode="json")
        self.assertNotIn("ephemeral_images", dumped)
        self.assertNotIn("AAAA", res.model_dump_json())

        # ToolResultMessage must reject any non-empty ephemeral_images
        with self.assertRaises(ValidationError):
            ToolResultMessage(
                message_id="m1",
                tool_call_id="tc1",
                name="read_file",
                content=(TextContent(text="ok"),),
                is_error=False,
                ephemeral_images=(att,),
            )
        with self.assertRaises(ValidationError):
            ToolResultMessage.model_validate(
                {
                    "role": "tool",
                    "message_id": "m1",
                    "tool_call_id": "tc1",
                    "name": "read_file",
                    "content": [{"type": "text", "text": "ok"}],
                    "is_error": False,
                    "ephemeral_images": [att.model_dump(mode="python")],
                }
            )

    def test_parse_model_vision_env(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(parse_model_vision())
        for raw, expected in (
            ("", False),
            ("  ", False),
            ("0", False),
            ("false", False),
            ("FALSE", False),
            ("1", True),
            ("true", True),
            (" True ", True),
        ):
            with patch.dict(os.environ, {"VIRTUALMATE_MODEL_VISION": raw}, clear=True):
                self.assertIs(parse_model_vision(), expected, msg=f"raw={raw!r}")
        for invalid in ("yes", "no", "on", "2", "abc"):
            with (
                patch.dict(
                    os.environ, {"VIRTUALMATE_MODEL_VISION": invalid}, clear=True
                ),
                self.assertRaises(ValueError),
            ):
                parse_model_vision()

    async def test_read_file_vision_off_returns_metadata_only(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            png_bytes = _save_image_bytes(
                Image.new("RGB", (64, 48), (10, 20, 30)), "PNG"
            )
            (ws / "photo.png").write_bytes(png_bytes)
            # EXIF Orientation=6 swaps visual dimensions (120x60 -> 60x120)
            (ws / "rotated.jpg").write_bytes(_make_exif_rotated_jpeg_bytes(120, 60))

            tool = read_file_tool(ws)
            res = await tool.execute({"path": "photo.png"}, _noop_progress, None)
            self.assertEqual(res.ephemeral_images, ())
            self.assertEqual(
                res.metadata,
                {
                    "path": "photo.png",
                    "kind": "image",
                    "mime_type": "image/png",
                    "width": 64,
                    "height": 48,
                    "total_bytes": len(png_bytes),
                    "vision_enabled": False,
                },
            )
            text = "".join(block.text for block in res.content)
            self.assertIn("VIRTUALMATE_MODEL_VISION", text)
            self.assertIn("无法查看图片内容", text)

            rot_res = await tool.execute({"path": "rotated.jpg"}, _noop_progress, None)
            self.assertEqual(rot_res.ephemeral_images, ())
            self.assertEqual(rot_res.metadata["width"], 60)
            self.assertEqual(rot_res.metadata["height"], 120)
            self.assertIs(rot_res.metadata["vision_enabled"], False)

            # Spoofed .png binary still gets rejected as non-text binary
            (ws / "fake.png").write_bytes(b"\x00\x01\x02\x03binary")
            with self.assertRaises(ToolError):
                await tool.execute({"path": "fake.png"}, _noop_progress, None)

            # Corrupt PNG header with garbage body raises ToolError even with vision_enabled=False
            (ws / "corrupt.png").write_bytes(b"\x89PNG\r\n\x1a\ncorrupt-payload")
            with self.assertRaises(ToolError):
                await tool.execute({"path": "corrupt.png"}, _noop_progress, None)

    async def test_read_file_vision_on_formats_exif_gif_resize_and_compression(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tools_map = {
                t.definition.name: t
                for t in workspace_read_tools(ws, vision_enabled=True)
            }
            tool = tools_map["read_file"]

            # 1) PNG / JPEG / WebP / static GIF <= 2 MiB & <= 1568px preserve original bytes
            formats: tuple[tuple[str, str, str], ...] = (
                ("a.png", "PNG", "image/png"),
                ("b.jpg", "JPEG", "image/jpeg"),
                ("c.webp", "WEBP", "image/webp"),
                ("d.gif", "GIF", "image/gif"),
            )
            for filename, fmt, expected_mime in formats:
                raw = _save_image_bytes(Image.new("RGB", (40, 30), (50, 100, 150)), fmt)
                (ws / filename).write_bytes(raw)
                res = await tool.execute({"path": filename}, _noop_progress, None)
                self.assertEqual(len(res.ephemeral_images), 1, filename)
                att = res.ephemeral_images[0]
                self.assertEqual(att.mime_type, expected_mime)
                self.assertEqual((att.width, att.height), (40, 30))
                self.assertEqual(att.label, filename)
                self.assertEqual(base64.b64decode(att.data_base64), raw)
                self.assertEqual(res.metadata["kind"], "image")
                self.assertIs(res.metadata["vision_enabled"], True)
                self.assertIs(res.metadata["compressed"], False)

            # 2) EXIF orientation=6 rotates image pixels upright
            (ws / "exif.jpg").write_bytes(_make_exif_rotated_jpeg_bytes(120, 60))
            exif_res = await tool.execute({"path": "exif.jpg"}, _noop_progress, None)
            self.assertEqual(len(exif_res.ephemeral_images), 1)
            exif_att = exif_res.ephemeral_images[0]
            self.assertEqual((exif_att.width, exif_att.height), (60, 120))
            self.assertIs(exif_res.metadata["compressed"], True)
            with Image.open(io.BytesIO(base64.b64decode(exif_att.data_base64))) as out:
                self.assertEqual(out.size, (60, 120))

            # 3) Animated GIF extracts first frame only
            (ws / "anim.gif").write_bytes(_make_animated_gif_bytes())
            gif_res = await tool.execute({"path": "anim.gif"}, _noop_progress, None)
            self.assertEqual(len(gif_res.ephemeral_images), 1)
            gif_att = gif_res.ephemeral_images[0]
            self.assertIs(gif_res.metadata["compressed"], True)
            with Image.open(io.BytesIO(base64.b64decode(gif_att.data_base64))) as out:
                self.assertEqual(getattr(out, "n_frames", 1), 1)
                rgb = out.convert("RGB")
                pixel = rgb.getpixel((5, 5))
                assert isinstance(pixel, tuple)
                r, _g, b = pixel
                self.assertGreater(r, 150)
                self.assertLess(b, 80)

            # 4) Resize when max(w, h) > 1568 preserving aspect ratio
            large_png = _save_image_bytes(
                Image.new("RGB", (2400, 1200), (120, 180, 90)), "PNG"
            )
            (ws / "wide.png").write_bytes(large_png)
            wide_res = await tool.execute({"path": "wide.png"}, _noop_progress, None)
            wide_att = wide_res.ephemeral_images[0]
            self.assertEqual((wide_att.width, wide_att.height), (1568, 784))
            self.assertIs(wide_res.metadata["compressed"], True)

            # 5) > 2 MiB (or patched cap) falls back to progressive JPEG compression <= cap
            noisy = Image.effect_noise((900, 900), 64).convert("RGB")
            noisy_png = _save_image_bytes(noisy, "PNG")
            (ws / "noisy.png").write_bytes(noisy_png)
            with patch.object(_image_io, "MAX_ENCODED_IMAGE_BYTES", 400 * 1024):
                comp_res = await tool.execute(
                    {"path": "noisy.png"}, _noop_progress, None
                )
            comp_att = comp_res.ephemeral_images[0]
            self.assertEqual(comp_att.mime_type, "image/jpeg")
            self.assertIs(comp_res.metadata["compressed"], True)
            decoded = base64.b64decode(comp_att.data_base64)
            self.assertLessEqual(len(decoded), 400 * 1024)
            with Image.open(io.BytesIO(decoded)) as out:
                self.assertTrue(out.info.get("progressive"))

    async def test_read_file_image_safety_guards_corrupt_oversized_and_bomb(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tool = read_file_tool(ws, vision_enabled=True)

            # Corrupt image
            (ws / "bad.jpg").write_bytes(b"\xff\xd8\xff\xe0not-a-valid-jpeg")
            with self.assertRaises(ToolError):
                await tool.execute({"path": "bad.jpg"}, _noop_progress, None)

            # Decompression bomb guard via Image.MAX_IMAGE_PIXELS
            (ws / "small.png").write_bytes(
                _save_image_bytes(Image.new("RGB", (100, 100), (0, 0, 0)), "PNG")
            )
            with patch.object(Image, "MAX_IMAGE_PIXELS", 2000):
                with self.assertRaises(ToolError):
                    await tool.execute({"path": "small.png"}, _noop_progress, None)

            # Oversized raw file (> MAX_RAW_IMAGE_BYTES)
            with patch.object(_image_io, "MAX_RAW_IMAGE_BYTES", 10):
                with self.assertRaises(ToolError):
                    await tool.execute({"path": "small.png"}, _noop_progress, None)

    async def test_visual_token_estimation_and_compaction_drops_images(self) -> None:
        self.assertEqual(estimate_image_tokens(0, 100), 0)
        self.assertEqual(estimate_image_tokens(512, 512), 255)
        self.assertEqual(estimate_image_tokens(1568, 1568), 765)

        captured_summary_requests: list[ModelInput] = []

        class SummaryStubModel(StreamingProvider):
            """记录压缩摘要请求的模型替身。"""

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                captured_summary_requests.append(request)
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(
                    delta=(
                        "### 互动近况与约定\n无\n"
                        "### 关键事实与用户决策\n- 摘要\n"
                        "### 工作区与工具状态\n- 已看图\n"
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
            label="big.png",
        )
        u1 = UserMessage(
            message_id="u1",
            content=(
                TextContent(
                    text="请详细查看第一张设计图并分析细节：" + ("detail " * 80)
                ),
            ),
        )
        a1 = AssistantMessage(
            message_id="a1",
            content=(
                ToolCallContent(
                    tool_call_id="tc1", name="read_file", arguments={"path": "big.png"}
                ),
            ),
            finish_reason="tool_calls",
        )
        t1 = ToolResultMessage(
            message_id="t1",
            tool_call_id="tc1",
            name="read_file",
            content=(TextContent(text="[已读取图片文件 big.png]"),),
            is_error=False,
        )
        a1_done = AssistantMessage(
            message_id="a1d",
            content=(TextContent(text="已看完第一张图。"),),
            finish_reason="stop",
        )
        u2 = UserMessage(message_id="u2", content=(TextContent(text="第二轮提问内容"),))
        a2 = AssistantMessage(
            message_id="a2",
            content=(TextContent(text="第二轮回答内容"),),
            finish_reason="stop",
        )
        u3 = UserMessage(message_id="u3", content=(TextContent(text="第三轮继续讨论"),))

        governor = ContextGovernor(
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=100_000, low_watermark_tokens=80_000
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=500,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=10,
                min_gain_ratio=0.0,
            ),
            allow_usage_anchor=False,
        )
        init = governor.prepare_initial_context(
            "sys", (u1, a1, t1, a1_done, u2, a2, u3)
        )
        req_without_img = ModelInput(
            instructions=init.context.instructions,
            messages=init.context.messages,
        )
        _, should_compact_without_img = governor.prepare_before_round(
            req_without_img, round_number=1
        )
        self.assertFalse(should_compact_without_img)

        req_with_img = ModelInput(
            instructions=init.context.instructions,
            messages=init.context.messages,
            ephemeral_tool_images=(("tc1", (att,)),),
        )
        # 765 image tokens pushes total over trigger_tokens=500
        _, should_compact = governor.prepare_before_round(req_with_img, round_number=1)
        self.assertTrue(should_compact)

        step = await governor.compact_before_round(
            req_with_img,
            model=SummaryStubModel(),
            stop=asyncio.Event(),
            round_number=2,
        )
        self.assertEqual(step.event_status, "ok")
        self.assertEqual(len(captured_summary_requests), 1)
        self.assertEqual(captured_summary_requests[0].ephemeral_tool_images, ())
        # Prefix containing tc1 was compacted, so retained request drops tc1's ephemeral image
        self.assertEqual(step.request.ephemeral_tool_images, ())

    async def test_loop_does_not_resurrect_layer1_pruned_ephemeral_images(self) -> None:
        att1 = ImageAttachment(
            mime_type="image/png",
            data_base64="AAAA",
            width=512,
            height=512,
            label="one.png",
        )
        att2 = ImageAttachment(
            mime_type="image/png",
            data_base64="BBBB",
            width=512,
            height=512,
            label="two.png",
        )
        att3 = ImageAttachment(
            mime_type="image/png",
            data_base64="CCCC",
            width=512,
            height=512,
            label="three.png",
        )
        att4 = ImageAttachment(
            mime_type="image/png",
            data_base64="DDDD",
            width=512,
            height=512,
            label="four.png",
        )
        attachments = {"one": att1, "two": att2, "three": att3, "four": att4}

        async def _img_tool_execute(
            arguments: dict[str, JsonValue],
            _report: ToolProgress,
            _stop: StopSignal | None,
        ) -> ToolResult:
            tag = str(arguments["tag"])
            return ToolResult(
                content=(TextContent(text=f"[{tag}] " + ("payload " * 60)),),
                ephemeral_images=(attachments[tag],),
            )

        stub_tool = Tool(
            ToolDefinition(
                name="inspect_img",
                description="Read test image",
                parameters={
                    "type": "object",
                    "properties": {"tag": {"type": "string"}},
                    "required": ["tag"],
                },
            ),
            _img_tool_execute,
            ToolMetadata(
                domain="core",
                risk_level="L0",
                source="builtin",
                content_trust="trusted",
                idempotency="read_only",
            ),
        )

        captured_requests: list[ModelInput] = []

        class LoopImageModel(StreamingProvider):
            """驱动多轮工具调用与一次 context_overflow 恢复以验证瞬态图片不复活。"""

            def __init__(self) -> None:
                super().__init__()
                self._step = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                captured_requests.append(request)
                self._step += 1
                yield ProviderResponseStartEvent(model="fixture")
                if self._step <= 4:
                    tags = ("one", "two", "three", "four")
                    tag = tags[self._step - 1]
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls",
                        message=AssistantSnapshot(
                            content=(
                                ToolCallContent(
                                    tool_call_id=f"tc{self._step}",
                                    name="inspect_img",
                                    arguments={"tag": tag},
                                ),
                            )
                        ),
                    )
                elif self._step == 5:
                    yield ProviderErrorEvent(
                        error_kind="context_overflow",
                        message="context_length_exceeded",
                    )
                else:
                    yield ProviderTextDeltaEvent(delta="已完成检查。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(),
                    )

        governor = ContextGovernor(
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=900,
                low_watermark_tokens=880,
                min_result_chars=20,
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=100_000,
                keep_recent_tokens=10_000,
            ),
            allow_usage_anchor=False,
        )
        initial_context = ModelInput(
            instructions="sys",
            messages=(
                UserMessage(message_id="u1", content=(TextContent(text="看图"),)),
            ),
        )
        events = [
            event
            async for event in run_agent_loop(
                initial_context,
                LoopImageModel(),
                "run-img-prune",
                asyncio.Event(),
                (stub_tool,),
                compactor=governor,
            )
        ]
        assert isinstance(events[-1], AgentEndEvent)
        self.assertEqual(events[-1].status, "ok", events[-1].error)
        image_ids_per_call = [
            [call_id for call_id, _ in req.ephemeral_tool_images]
            for req in captured_requests
        ]
        self.assertEqual(image_ids_per_call[0], [])
        self.assertEqual(image_ids_per_call[1], ["tc1"])
        self.assertEqual(image_ids_per_call[2], ["tc1", "tc2"])
        # Round 4: prepare_before_round prunes tc1 and tc2, keeping tc3
        self.assertEqual(image_ids_per_call[3], ["tc3"])
        # Round 5: round-end _select_ephemeral_tool_images MUST NOT resurrect tc1 or tc2
        self.assertEqual(image_ids_per_call[4], ["tc3", "tc4"])
        # Round 6: after context_overflow forced L1 prune, only latest tc4 remains
        self.assertEqual(image_ids_per_call[5], ["tc4"])
