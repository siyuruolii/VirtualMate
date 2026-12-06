"""验证独立识图模型桥接 ImageDescriber、ModelImageDescriber、read_file 三路分发与零 Base64 落库。"""

from __future__ import annotations

import asyncio
import io
import json
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

import httpx
from openai import AsyncOpenAI
from PIL import Image

from virtualmate.adapters._provider_events import (
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
)
from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.adapters.provider import ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    CompactionPolicy,
    ModelImageDescriber,
    read_file_tool,
    workspace_read_tools,
)
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.agent.tool import INTERRUPTED, StopSignal, ToolError
from virtualmate.application import Chat, ChatUpdate, ResolvedModelRuntime
from virtualmate.conversations import Conversations
from virtualmate.desktop.__main__ import DesktopModelRuntimeManager
from virtualmate.messages import ImageAttachment, ToolCallContent, message_text
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.settings import (
    AppSettings,
    GlobalCapabilitySettings,
    ModelProfile,
    SecretVault,
)
from virtualmate.storage import DB_FILENAME, connect
from virtualmate.traces import close_traces, open_traces_best_effort


def _noop_progress(_content: object) -> None:
    """忽略工具进度回调。"""


def _make_png_bytes(width: int = 32, height: int = 24) -> bytes:
    """构造最小有效 PNG 图片字节。"""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _sse_text(text: str, *, model: str = "vision-model") -> bytes:
    """生成带完整文本与 stop 终态的 OpenAI SSE 响应流。"""
    chunks = [
        {
            "id": "chatcmpl-vision",
            "object": "chat.completion.chunk",
            "model": model,
            "created": 1,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chatcmpl-vision",
            "object": "chat.completion.chunk",
            "model": model,
            "created": 1,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
    ]
    return (
        b"".join(f"data: {json.dumps(chunk)}\n\n".encode() for chunk in chunks)
        + b"data: [DONE]\n\n"
    )


class _FakeStopSignal:
    """支持手动置位与异步等待的测试用 StopSignal。"""

    def __init__(self, *, initially_set: bool = False) -> None:
        self._event = asyncio.Event()
        if initially_set:
            self._event.set()

    def set(self) -> None:
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> bool:
        return await self._event.wait()


class ImageDescriberTests(unittest.IsolatedAsyncioTestCase):
    """覆盖 ModelImageDescriber 协议调用、中断取消、错误映射与 read_file 集成。"""

    async def test_model_image_describer_sends_ephemeral_image_without_tools(
        self,
    ) -> None:
        captured_payloads: list[dict[str, object]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            captured_payloads.append(json.loads(request.content))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_text("这是一张 32x24 的蓝色测试图片。"),
            )

        async with AsyncOpenAI(
            api_key="sk-vision-secret-1234",
            base_url="https://vision.example.com/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            describer = ModelImageDescriber(OpenAIChatModel(client, "gpt-4o-mini"))
            attachment = ImageAttachment(
                mime_type="image/png",
                data_base64="QUJDRA==",
                width=32,
                height=24,
                label="assets/sample.png",
            )
            description = await describer.describe(
                attachment, path="assets/sample.png", stop=_FakeStopSignal()
            )

        self.assertEqual(description, "这是一张 32x24 的蓝色测试图片。")
        self.assertEqual(len(captured_payloads), 1)
        payload = captured_payloads[0]
        self.assertNotIn("tools", payload)
        messages = payload["messages"]
        assert isinstance(messages, list)
        synthetic_user = messages[-1]
        assert isinstance(synthetic_user, dict)
        self.assertEqual(synthetic_user["role"], "user")
        content_parts = synthetic_user["content"]
        assert isinstance(content_parts, list)
        image_parts = [
            part
            for part in content_parts
            if isinstance(part, dict) and part.get("type") == "image_url"
        ]
        self.assertEqual(len(image_parts), 1)
        self.assertEqual(
            image_parts[0]["image_url"]["url"], "data:image/png;base64,QUJDRA=="
        )

    async def test_model_image_describer_cancellation_and_safe_errors(self) -> None:
        class SlowVisionModel(StreamingProvider):
            def __init__(self) -> None:
                self.entered = asyncio.Event()

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.entered.set()
                await asyncio.sleep(10)
                yield ProviderResponseStartEvent(model="slow-vision")
                yield ProviderTextDeltaEvent(delta="unreachable")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        attachment = ImageAttachment(
            mime_type="image/png",
            data_base64="QUJDRA==",
            width=16,
            height=16,
            label="a.png",
        )

        # 1. Pre-set StopSignal interrupts immediately
        slow = SlowVisionModel()
        with self.assertRaises(ToolError) as pre_ctx:
            await ModelImageDescriber(slow).describe(
                attachment, stop=_FakeStopSignal(initially_set=True)
            )
        self.assertEqual(str(pre_ctx.exception), INTERRUPTED)

        # 2. Mid-flight StopSignal interrupts streaming
        signal = _FakeStopSignal()

        async def trigger_stop() -> None:
            await slow.entered.wait()
            signal.set()

        stopper = asyncio.create_task(trigger_stop())
        try:
            with self.assertRaises(ToolError) as mid_ctx:
                await asyncio.wait_for(
                    ModelImageDescriber(slow).describe(attachment, stop=signal),
                    timeout=3.0,
                )
            self.assertEqual(str(mid_ctx.exception), INTERRUPTED)
        finally:
            await stopper

        # 3. Missing client -> safe config error
        with self.assertRaises(ToolError) as missing_ctx:
            await ModelImageDescriber(OpenAIChatModel(None, "gpt-4o")).describe(
                attachment
            )
        self.assertIn("尚未配置", str(missing_ctx.exception))

        # 4. 401 error never leaks key or raw body
        leaked_secret = "sk-vision-raw-body-sentinel"

        def respond_401(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": f"bad token {leaked_secret}"}},
            )

        async with AsyncOpenAI(
            api_key="sk-vision",
            base_url="https://vision.example.com/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond_401)),
        ) as client:
            with self.assertRaises(ToolError) as auth_ctx:
                await ModelImageDescriber(
                    OpenAIChatModel(client, "gpt-4o", max_retries=0)
                ).describe(attachment)
        self.assertIn("鉴权失败", str(auth_ctx.exception))
        self.assertNotIn(leaked_secret, str(auth_ctx.exception))

    async def test_read_file_three_way_vision_routing_and_zero_base64_persistence(
        self,
    ) -> None:
        class StubDescriber:
            def __init__(self) -> None:
                self.calls: list[
                    tuple[str | None, ImageAttachment, StopSignal | None]
                ] = []

            async def describe(
                self,
                image: ImageAttachment,
                *,
                path: str | None = None,
                stop: StopSignal | None = None,
            ) -> str:
                self.calls.append((path, image, stop))
                return "图片包含一个蓝色矩形背景。"

        with TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            png_bytes = _make_png_bytes(48, 32)
            (ws / "diagram.png").write_bytes(png_bytes)

            # Case 1: vision_enabled=True takes direct ephemeral_images path even if describer passed
            stub1 = StubDescriber()
            direct_tool = read_file_tool(ws, vision_enabled=True, image_describer=stub1)
            direct_res = await direct_tool.execute(
                {"path": "diagram.png"}, _noop_progress, None
            )
            self.assertEqual(len(direct_res.ephemeral_images), 1)
            self.assertIs(direct_res.metadata["vision_enabled"], True)
            self.assertEqual(stub1.calls, [])

            # Case 2: vision_enabled=False + image_describer -> describer mode, zero ephemeral_images
            stub2 = StubDescriber()
            bridge_tools = {
                t.definition.name: t
                for t in workspace_read_tools(
                    ws, vision_enabled=False, image_describer=stub2
                )
            }
            bridge_res = await bridge_tools["read_file"].execute(
                {"path": "diagram.png"}, _noop_progress, None
            )
            self.assertEqual(bridge_res.ephemeral_images, ())
            self.assertEqual(bridge_res.metadata["vision_mode"], "describer")
            self.assertIs(bridge_res.metadata["vision_enabled"], False)
            self.assertEqual(bridge_res.metadata["width"], 48)
            self.assertEqual(bridge_res.metadata["height"], 32)
            bridge_text = "".join(b.text for b in bridge_res.content)
            self.assertIn("图片包含一个蓝色矩形背景。", bridge_text)
            self.assertEqual(len(stub2.calls), 1)
            self.assertEqual(stub2.calls[0][0], "diagram.png")
            base64_payload = stub2.calls[0][1].data_base64

            # Case 3: vision_enabled=False and image_describer=None -> metadata-only fallback
            meta_res = await read_file_tool(ws).execute(
                {"path": "diagram.png"}, _noop_progress, None
            )
            self.assertEqual(meta_res.ephemeral_images, ())
            self.assertNotIn("vision_mode", meta_res.metadata)
            self.assertIs(meta_res.metadata["vision_enabled"], False)

            # End-to-end Chat turn with describer verifies zero base64 in SQLite & traces
            class ToolCallingChatModel(StreamingProvider):
                def __init__(self) -> None:
                    self.round = 0

                async def _stream_provider_events(
                    self, request: ModelInput
                ) -> AsyncGenerator[ProviderEvent]:
                    self.round += 1
                    self.last_ephemeral = request.ephemeral_tool_images
                    if self.round == 1:
                        yield ProviderResponseStartEvent(model="plain-chat")
                        yield ProviderResponseEndEvent(
                            finish_reason="tool_calls",
                            message=AssistantSnapshot(
                                content=(
                                    ToolCallContent(
                                        tool_call_id="call_img_1",
                                        name="read_file",
                                        arguments={"path": "diagram.png"},
                                    ),
                                )
                            ),
                        )
                        return
                    yield ProviderResponseStartEvent(model="plain-chat")
                    yield ProviderTextDeltaEvent(delta="主模型已收到识图描述。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )

            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            db_path = data_dir / DB_FILENAME
            traces_path = data_dir / "traces.sqlite3"
            trace_conn, trace_sink = open_traces_best_effort(traces_path)
            try:
                with closing(connect(db_path)) as conn:
                    roles = Roles(conn)
                    role = roles.create("测试角色", "认真", workspace_dir=str(ws))
                    app_settings = AppSettings(conn)
                    done = asyncio.Event()

                    def on_update(update: ChatUpdate) -> None:
                        if update.outcome is not None:
                            done.set()

                    chat_model = ToolCallingChatModel()
                    runtime = ResolvedModelRuntime(
                        model=chat_model,
                        model_name="plain-chat",
                        context_window_tokens=64_000,
                        compaction_policy=CompactionPolicy.for_context_window(64_000),
                        vision_enabled=False,
                        image_describer=stub2,
                    )
                    chat = Chat(
                        roles,
                        Conversations(conn),
                        RoleMemories(conn),
                        chat_model,
                        trace_sink,
                        on_update,
                        settings=app_settings,
                        runtime_resolver=lambda: runtime,
                    )
                    chat.start(role.id, text="看看 diagram.png 里有什么")
                    async with asyncio.timeout(5):
                        await done.wait()
                    await chat.close()

                    # Chat model never received raw ephemeral_tool_images
                    self.assertEqual(chat_model.last_ephemeral, ())
                    entries = chat.history(role.id).entries
                    all_text = "\n".join(message_text(e.message) for e in entries)
                    self.assertIn("图片包含一个蓝色矩形背景。", all_text)
                    self.assertIn("主模型已收到识图描述。", all_text)
                    self.assertNotIn(base64_payload, all_text)

                    raw_entries = conn.execute(
                        "SELECT payload FROM conversation_entries"
                    ).fetchall()
                    self.assertGreaterEqual(len(raw_entries), 3)
                    for row in raw_entries:
                        self.assertNotIn(base64_payload, str(row["payload"]))
            finally:
                if trace_conn is not None:
                    close_traces(trace_conn)

            self.assertNotIn(base64_payload.encode("utf-8"), db_path.read_bytes())
            self.assertNotIn(base64_payload.encode("utf-8"), traces_path.read_bytes())

    async def test_desktop_runtime_manager_vision_bridge_resolution(self) -> None:
        created_clients: list[MagicMock] = []

        def fake_client_factory(
            base_url: str, api_key: str, read_timeout: float
        ) -> AsyncOpenAI:
            client = MagicMock(spec=AsyncOpenAI)
            client.max_retries = 0
            client.base_url = httpx.URL(base_url)
            client.api_key = api_key
            client.timeout = read_timeout
            client.with_options = MagicMock(return_value=client)
            client.close = AsyncMock()
            created_clients.append(client)
            return client

        p_plain = ModelProfile(
            id="plain",
            name="Plain",
            provider="deepseek",
            base_url="https://api.deepseek.com",
            model_id="deepseek-chat",
            supports_vision=False,
        )
        p_vision = ModelProfile(
            id="vision",
            name="Vision",
            provider="openai",
            base_url="https://api.openai.com/v1",
            model_id="gpt-4o",
            supports_vision=True,
        )
        vault = SecretVault({"plain": "sk-plain-1234", "vision": "sk-vision-5678"})

        # 1. Plain chat + separate vision model -> vision_enabled=False + ModelImageDescriber
        settings = GlobalCapabilitySettings(
            models=(p_plain, p_vision),
            active_chat_model_id="plain",
            vision_model_id="vision",
        )
        manager = DesktopModelRuntimeManager(
            lambda: settings,
            vault,
            read_timeout=30.0,
            max_retries=1,
            client_factory=fake_client_factory,
        )
        rt_bridge = manager.resolve()
        self.assertFalse(rt_bridge.vision_enabled)
        self.assertIsInstance(rt_bridge.image_describer, ModelImageDescriber)

        # 2. vision_model_id == active_chat_model_id -> treat same as None ("沿用聊天模型")
        settings = GlobalCapabilitySettings(
            models=(p_plain, p_vision),
            active_chat_model_id="vision",
            vision_model_id="vision",
        )
        rt_same = manager.resolve()
        self.assertTrue(rt_same.vision_enabled)
        self.assertIsNone(rt_same.image_describer)

        # 3. vision_model_id is None on plain chat -> vision_enabled=False, image_describer=None
        settings = GlobalCapabilitySettings(
            models=(p_plain, p_vision),
            active_chat_model_id="plain",
            vision_model_id=None,
        )
        rt_none = manager.resolve()
        self.assertFalse(rt_none.vision_enabled)
        self.assertIsNone(rt_none.image_describer)

        # 4. Dangling or non-vision vision_model_id -> safe fallback (image_describer=None)
        settings = GlobalCapabilitySettings(
            models=(p_plain, p_vision),
            active_chat_model_id="vision",
            vision_model_id="plain",
        )
        rt_non_vision = manager.resolve()
        self.assertTrue(rt_non_vision.vision_enabled)
        self.assertIsNone(rt_non_vision.image_describer)

        await manager.close()
        for client in created_clients:
            client.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
