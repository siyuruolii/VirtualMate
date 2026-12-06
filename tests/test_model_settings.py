"""验证模型配置校验、内存凭据隔离、适配器测试连接、动态运行时切换与环境变量兜底。"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from openai import AsyncOpenAI
from pydantic import ValidationError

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
    RoleProfile,
    RunTrace,
    local_time_tool,
    run_turn,
)
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.application import (
    Chat,
    ChatUpdate,
    ResolvedModelRuntime,
    SettingsLifecycle,
)
from virtualmate.conversations import Conversations
from virtualmate.desktop.__main__ import DesktopModelRuntimeManager
from virtualmate.desktop.fixture import FixtureModel
from virtualmate.messages import message_text
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.settings import (
    MAX_MODEL_PROFILES,
    AppSettings,
    GlobalCapabilitySettings,
    ModelProfile,
    SecretVault,
    mask_api_key,
)
from virtualmate.storage import DB_FILENAME, SCHEMA_VERSION, connect


class _RecordingTraceSink:
    """在内存中记录运行轨迹。"""

    def __init__(self) -> None:
        self.traces: list[RunTrace] = []

    def record(self, trace: RunTrace) -> None:
        self.traces.append(trace)


def _sse_chunk(delta: dict[str, object], *, finish: str | None = None) -> bytes:
    payload = {
        "id": "synthetic-chat",
        "object": "chat.completion.chunk",
        "model": "synthetic-model",
        "created": 1,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


class ModelSettingsDataAndVaultTest(unittest.TestCase):
    """覆盖 ModelProfile 校验、v8 向后兼容加载、SecretVault 脱敏与零 SQLite 泄露。"""

    def test_model_profile_validation_and_security_constraints(self) -> None:
        profile = ModelProfile(
            id="  ds-main  ",
            name="  DeepSeek 主力  ",
            provider="deepseek",
            base_url="  https://api.deepseek.com  ",
            model_id="  deepseek-chat  ",
            context_window=128_000,
            supports_vision=False,
            supports_reasoning=True,
        )
        self.assertEqual(profile.id, "ds-main")
        self.assertEqual(profile.name, "DeepSeek 主力")
        self.assertEqual(profile.base_url, "https://api.deepseek.com")
        self.assertEqual(profile.model_id, "deepseek-chat")
        self.assertEqual(profile.context_window, 128_000)
        self.assertFalse(profile.supports_vision)
        self.assertTrue(profile.supports_reasoning)

        # HTTP local endpoints are allowed
        local_profile = ModelProfile(
            id="local-ollama",
            name="Local",
            provider="custom",
            base_url="http://localhost:11434/v1",
            model_id="qwen2.5:7b",
        )
        self.assertEqual(local_profile.base_url, "http://localhost:11434/v1")

        # api_key field is forbidden (extra="forbid")
        with self.assertRaises(ValidationError):
            ModelProfile(
                id="p1",
                name="P1",
                provider="openai",
                base_url="https://api.openai.com/v1",
                model_id="gpt-4o",
                api_key="sk-secret",  # type: ignore[call-arg]
            )

        # Embedded credentials & invalid URLs must fail
        for bad_url in (
            "",
            "   ",
            "ftp://api.openai.com/v1",
            "https://user:pass@api.openai.com/v1",
            "https://sk-secret@api.openai.com/v1",
            "https://",
            "https://api.openai.com/v1#fragment",
            "https://api.openai.com/v 1",
            "https://api.openai.com:abc/v1",
            123,
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValidationError):
                ModelProfile(
                    id="p1",
                    name="P1",
                    provider="openai",
                    base_url=bad_url,  # type: ignore[arg-type]
                    model_id="gpt-4o",
                )

        # Name, id, model_id, context_window bounds
        for kwargs in (
            {"id": ""},
            {"id": "   "},
            {"id": "bad\0id"},
            {"name": ""},
            {"name": "x" * 81},
            {"model_id": ""},
            {"model_id": "bad\nmodel"},
            {"provider": "unknown"},
            {"context_window": 0},
            {"context_window": -100},
            {"context_window": True},
        ):
            base_kwargs: dict[str, object] = {
                "id": "p1",
                "name": "P1",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_id": "gpt-4o",
            }
            base_kwargs.update(kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                ModelProfile(**base_kwargs)  # type: ignore[arg-type]

        # Frozen immutability
        with self.assertRaises(ValidationError):
            setattr(profile, "name", "changed")

    def test_global_settings_unique_ids_max_32_and_v8_backward_compatibility(
        self,
    ) -> None:
        p1 = ModelProfile(
            id="m1",
            name="Model 1",
            provider="deepseek",
            base_url="https://api.deepseek.com",
            model_id="deepseek-chat",
        )
        p1_dup = ModelProfile(
            id="m1",
            name="Model 1 Duplicate",
            provider="openai",
            base_url="https://api.openai.com/v1",
            model_id="gpt-4o",
        )
        with self.assertRaises(ValidationError):
            GlobalCapabilitySettings(models=(p1, p1_dup))

        too_many = tuple(
            ModelProfile(
                id=f"m-{idx}",
                name=f"Model {idx}",
                provider="custom",
                base_url="https://example.com/v1",
                model_id=f"model-{idx}",
            )
            for idx in range(MAX_MODEL_PROFILES + 1)
        )
        with self.assertRaises(ValidationError):
            GlobalCapabilitySettings(models=too_many)

        blank_ids = GlobalCapabilitySettings(
            models=(p1,),
            active_chat_model_id="   ",
            vision_model_id="",
        )
        self.assertIsNone(blank_ids.active_chat_model_id)
        self.assertIsNone(blank_ids.vision_model_id)

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / DB_FILENAME
            with closing(connect(db_path)) as conn:
                self.assertEqual(SCHEMA_VERSION, 9)
                # Legacy v8 row without model settings fields
                legacy_payload = json.dumps(
                    {
                        "allowed_directories": [],
                        "workspace_read_enabled": True,
                        "workspace_write_enabled": False,
                        "web_enabled": True,
                        "host_command_enabled": True,
                    }
                )
                with conn:
                    conn.execute(
                        "INSERT INTO app_settings (id, payload, updated_at) VALUES (1, ?, '2026-12-01T00:00:00Z')",
                        (legacy_payload,),
                    )
                repo = AppSettings(conn)
                loaded = repo.get()
                self.assertFalse(loaded.workspace_write_enabled)
                self.assertTrue(loaded.host_command_enabled)
                self.assertEqual(loaded.models, ())
                self.assertIsNone(loaded.active_chat_model_id)
                self.assertEqual(loaded.reasoning_effort, "off")
                self.assertIsNone(loaded.vision_model_id)

                # Save with dangling active/vision IDs and verify zero secret leakage
                secret_value = "sk-super-secret-key-998877"
                vault = SecretVault()
                vault.set(p1.id, secret_value)
                updated = GlobalCapabilitySettings(
                    models=(p1,),
                    active_chat_model_id="dangling-chat-id",
                    reasoning_effort="medium",
                    vision_model_id="dangling-vision-id",
                )
                SettingsLifecycle(repo).update(updated)
                reloaded = repo.get()
                self.assertEqual(reloaded, updated)

                raw_row = conn.execute(
                    "SELECT payload FROM app_settings WHERE id = 1"
                ).fetchone()
                assert raw_row is not None
                raw_json = str(raw_row["payload"])
                self.assertNotIn(secret_value, raw_json)
                self.assertNotIn("api_key", raw_json)

    def test_mask_api_key_and_secret_vault(self) -> None:
        self.assertIsNone(mask_api_key(None))
        self.assertIsNone(mask_api_key(""))
        self.assertIsNone(mask_api_key("   "))
        self.assertEqual(mask_api_key("a"), "***")
        self.assertEqual(mask_api_key("123456"), "***")
        self.assertEqual(mask_api_key("12345678"), "***5678")
        self.assertEqual(mask_api_key("sk-1234567890"), "sk-***7890")
        self.assertEqual(mask_api_key("  sk-ant-api03-abcd1234  "), "sk-***1234")

        vault = SecretVault()
        self.assertFalse(vault.has_key("m1"))
        self.assertIsNone(vault.hint("m1"))
        self.assertIsNone(vault.get("m1"))

        vault.set(" m1 ", "  sk-secret-123456  ")
        self.assertTrue(vault.has_key("m1"))
        self.assertEqual(vault.get("m1"), "sk-secret-123456")
        self.assertEqual(vault.hint("m1"), "sk-***3456")
        self.assertNotIn("sk-secret-123456", repr(vault))

        self.assertTrue(vault.delete("m1"))
        self.assertFalse(vault.delete("m1"))
        self.assertFalse(vault.has_key("m1"))

        vault.set("old", "sk-old-99999999")
        vault.hydrate({"m2": "sk-new-88888888", "empty": "   "})
        self.assertFalse(vault.has_key("old"))
        self.assertTrue(vault.has_key("m2"))
        self.assertFalse(vault.has_key("empty"))

        # Setting blank clears existing key
        vault.set("m2", "   ")
        self.assertFalse(vault.has_key("m2"))


class OpenAIChatModelExtensionsTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 OpenAIChatModel 的 reasoning_effort 注入、DeepSeek 工具兼容与 test_connection。"""

    async def test_reasoning_effort_extra_body_and_deepseek_tool_guard(self) -> None:
        scenarios = (
            ("https://api.openai.com/v1", "off", None, None),
            ("https://api.openai.com/v1", "high", "high", None),
            ("https://api.deepseek.com", "medium", "medium", {"type": "disabled"}),
        )
        for base_url, effort, expected_effort, expected_thinking in scenarios:
            with self.subTest(base_url=base_url, effort=effort):
                sse = (
                    _sse_chunk({"role": "assistant", "content": "ok"})
                    + _sse_chunk({}, finish="stop")
                    + b"data: [DONE]\n\n"
                )
                captured: list[dict[str, object]] = []

                def respond(request: httpx.Request) -> httpx.Response:
                    captured.append(json.loads(request.content))
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content=sse,
                    )

                async with AsyncOpenAI(
                    api_key="unused",
                    base_url=base_url,
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(respond)
                    ),
                ) as client:
                    events = [
                        event
                        async for event in run_turn(
                            RoleProfile(name="test", soul="soul"),
                            (),
                            model=OpenAIChatModel(
                                client,
                                "synthetic-model",
                                reasoning_effort=effort,  # type: ignore[arg-type]
                            ),
                            tools=(local_time_tool(),),
                        )
                    ]

                self.assertEqual(events[-1].type, "agent_end")
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0].get("reasoning_effort"), expected_effort)
                self.assertEqual(captured[0].get("thinking"), expected_thinking)

        with self.assertRaises(ValueError):
            OpenAIChatModel(None, "synthetic-model", reasoning_effort="extreme")  # type: ignore[arg-type]

    async def test_test_connection_success_missing_client_and_classified_errors(
        self,
    ) -> None:
        missing_ok, missing_ms, missing_msg = await OpenAIChatModel(
            None, "gpt-4o"
        ).test_connection()
        self.assertFalse(missing_ok)
        self.assertEqual(missing_ms, 0)
        self.assertIn("尚未配置", missing_msg)

        # Success probe
        captured_payloads: list[dict[str, object]] = []

        def respond_ok(request: httpx.Request) -> httpx.Response:
            captured_payloads.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hi"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async with AsyncOpenAI(
            api_key="sk-probe-secret",
            base_url="https://api.openai.com/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond_ok)),
        ) as client:
            ok, latency_ms, msg = await OpenAIChatModel(
                client, "gpt-4o"
            ).test_connection()
        self.assertTrue(ok)
        self.assertGreaterEqual(latency_ms, 0)
        self.assertIn("连接成功", msg)
        self.assertEqual(len(captured_payloads), 1)
        self.assertEqual(captured_payloads[0]["model"], "gpt-4o")
        self.assertEqual(captured_payloads[0]["max_tokens"], 1)
        self.assertIs(captured_payloads[0]["stream"], False)
        self.assertEqual(
            captured_payloads[0]["messages"], [{"role": "user", "content": "hi"}]
        )

        # Classified error mapping must never leak raw error body or API keys
        leaked_secret = "sk-raw-body-leak-sentinel-9876"
        error_cases = (
            (401, "鉴权失败"),
            (404, "不存在"),
            (400, "拒绝"),
            (429, "限流"),
            (503, "暂时不可用"),
        )
        for status_code, expected_fragment in error_cases:
            with self.subTest(status_code=status_code):

                def respond_err(
                    _request: httpx.Request, code: int = status_code
                ) -> httpx.Response:
                    return httpx.Response(
                        code,
                        json={"error": {"message": f"invalid key {leaked_secret}"}},
                    )

                async with AsyncOpenAI(
                    api_key="sk-probe-secret",
                    base_url="https://api.openai.com/v1",
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(respond_err)
                    ),
                ) as client:
                    ok, _, err_msg = await OpenAIChatModel(
                        client, "gpt-4o"
                    ).test_connection()
                self.assertFalse(ok)
                self.assertIn(expected_fragment, err_msg)
                self.assertNotIn(leaked_secret, err_msg)

        # Timeout classification
        async def slow_create(**_kwargs: object) -> object:
            await asyncio.sleep(1.0)
            return object()

        fake_client = MagicMock()
        fake_client.max_retries = 0
        fake_client.with_options.return_value = fake_client
        fake_client.chat.completions.create = slow_create
        timeout_ok, _, timeout_msg = await OpenAIChatModel(
            fake_client, "gpt-4o"
        ).test_connection(timeout_seconds=0.02)
        self.assertFalse(timeout_ok)
        self.assertIn("超时", timeout_msg)


class DynamicRuntimeSwitchingTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 Chat 运行时动态切模（隔离在途运行、立即刷新 context_stats）与 DesktopModelRuntimeManager。"""

    async def test_chat_dynamic_switching_across_turns_preserves_inflight_run(
        self,
    ) -> None:
        class BlockingModelA(StreamingProvider):
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.entered.set()
                await self.release.wait()
                yield ProviderResponseStartEvent(model="model-a")
                yield ProviderTextDeltaEvent(delta="from model A")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        class FastModelB(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="model-b")
                yield ProviderTextDeltaEvent(delta="from model B")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        model_a = BlockingModelA()
        model_b = FastModelB()
        runtime_a = ResolvedModelRuntime(
            model=model_a,
            model_name="model-a",
            context_window_tokens=64_000,
            compaction_policy=CompactionPolicy.for_context_window(64_000),
            vision_enabled=False,
        )
        runtime_b = ResolvedModelRuntime(
            model=model_b,
            model_name="model-b",
            context_window_tokens=200_000,
            compaction_policy=CompactionPolicy.for_context_window(200_000),
            vision_enabled=True,
        )
        current_runtime = runtime_a

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            role1 = roles.create("角色一", "温和")
            role2 = roles.create("角色二", "干脆")
            done_events: dict[str, asyncio.Event] = {}

            def on_update(update: ChatUpdate) -> None:
                if update.outcome is not None and update.outcome.run_id in done_events:
                    done_events[update.outcome.run_id].set()

            chat = Chat(
                roles,
                Conversations(conn),
                RoleMemories(conn),
                runtime_a.model,
                _RecordingTraceSink(),
                on_update,
                model_name=runtime_a.model_name,
                context_window_tokens=runtime_a.context_window_tokens,
                compaction_policy=runtime_a.compaction_policy,
                runtime_resolver=lambda: current_runtime,
            )

            stats_before = chat.context_stats(role1.id)
            self.assertEqual(stats_before.model_name, "model-a")
            self.assertEqual(stats_before.context_window_tokens, 64_000)

            run1_id = chat.start(role1.id, text="第一轮")
            done_events[run1_id] = asyncio.Event()
            async with asyncio.timeout(5):
                await model_a.entered.wait()

            # Switch active model while run1 is still in-flight
            current_runtime = runtime_b

            # context_stats & history reflect model-b immediately
            stats_after_switch = chat.context_stats(role1.id)
            self.assertEqual(stats_after_switch.model_name, "model-b")
            self.assertEqual(stats_after_switch.context_window_tokens, 200_000)
            self.assertEqual(
                stats_after_switch.compaction_trigger_tokens,
                runtime_b.compaction_policy.trigger_tokens,
            )
            history_stats = chat.history(role1.id).context_stats
            assert history_stats is not None
            self.assertEqual(history_stats.model_name, "model-b")
            self.assertEqual(history_stats.context_window_tokens, 200_000)
            self.assertIs(chat.subagent_model, model_b)

            # Role 2 starting while Role 1 is still running gets model-b immediately
            run2_role2_id = chat.start(role2.id, text="角色二消息")
            done_events[run2_role2_id] = asyncio.Event()
            async with asyncio.timeout(5):
                await done_events[run2_role2_id].wait()
            role2_msgs = [
                message_text(e.message) for e in chat.history(role2.id).entries
            ]
            self.assertEqual(role2_msgs, ["角色二消息", "from model B"])

            # Finish run1 on Role 1 -> must still complete with frozen model-a
            model_a.release.set()
            async with asyncio.timeout(5):
                await done_events[run1_id].wait()
            role1_msgs_after_r1 = [
                message_text(e.message) for e in chat.history(role1.id).entries
            ]
            self.assertEqual(role1_msgs_after_r1, ["第一轮", "from model A"])

            # Next run on Role 1 uses model-b
            run2_id = chat.start(role1.id, text="第二轮")
            done_events[run2_id] = asyncio.Event()
            async with asyncio.timeout(5):
                await done_events[run2_id].wait()
            await chat.close()

            role1_msgs_after_r2 = [
                message_text(e.message) for e in chat.history(role1.id).entries
            ]
            self.assertEqual(
                role1_msgs_after_r2,
                ["第一轮", "from model A", "第二轮", "from model B"],
            )

    async def test_desktop_runtime_manager_ui_cache_cleanup_env_fallback_and_fixture(
        self,
    ) -> None:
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
            name="Plain Text",
            provider="custom",
            base_url="https://plain.example.com/v1",
            model_id="custom-plain",
            context_window=32_000,
            supports_vision=False,
            supports_reasoning=False,
        )
        p_reason = ModelProfile(
            id="reasoner",
            name="Reasoner",
            provider="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            model_id="gemini-2.5-pro",
            supports_vision=True,
            supports_reasoning=True,
        )
        settings = GlobalCapabilitySettings()
        vault = SecretVault()

        # 1. Env-var fallback when no UI models exist
        manager = DesktopModelRuntimeManager(
            lambda: settings,
            vault,
            read_timeout=30.0,
            max_retries=1,
            client_factory=fake_client_factory,
        )
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-env-12345678",
                "OPENAI_BASE_URL": "https://env.example.com/v1",
                "OPENAI_MODEL": "gpt-4o-mini",
            },
            clear=True,
        ):
            env_rt = manager.resolve()
            env_rt_cached = manager.resolve()
        self.assertIs(env_rt.model, env_rt_cached.model)
        self.assertEqual(env_rt.model_name, "gpt-4o-mini")
        self.assertEqual(env_rt.context_window_tokens, 128_000)
        self.assertFalse(env_rt.vision_enabled)
        self.assertEqual(len(created_clients), 1)
        self.assertEqual(created_clients[0].api_key, "sk-env-12345678")

        # 2. UI models override env vars; dangling active_chat_model_id falls back to first
        vault.set("plain", "sk-plain-111111")
        vault.set("reasoner", "sk-reason-222222")
        settings = GlobalCapabilitySettings(
            models=(p_plain, p_reason),
            active_chat_model_id="non-existent",
            reasoning_effort="high",
        )
        rt_plain = manager.resolve()
        self.assertEqual(rt_plain.model_name, "custom-plain")
        self.assertEqual(rt_plain.context_window_tokens, 32_000)
        self.assertFalse(rt_plain.vision_enabled)
        assert isinstance(rt_plain.model, OpenAIChatModel)
        # supports_reasoning=False clamps reasoning_effort to "off"
        self.assertEqual(rt_plain.model.reasoning_effort, "off")

        # Switch to reasoning + vision profile
        settings = GlobalCapabilitySettings(
            models=(p_plain, p_reason),
            active_chat_model_id="reasoner",
            reasoning_effort="high",
        )
        rt_reason = manager.resolve()
        self.assertEqual(rt_reason.model_name, "gemini-2.5-pro")
        self.assertEqual(rt_reason.context_window_tokens, 1_000_000)
        self.assertTrue(rt_reason.vision_enabled)
        assert isinstance(rt_reason.model, OpenAIChatModel)
        self.assertEqual(rt_reason.model.reasoning_effort, "high")

        # Updating SecretVault key rotates client and preserves old client for close()
        vault.set("reasoner", "sk-reason-rotated")
        rt_reason_rotated = manager.resolve()
        self.assertIsNot(rt_reason_rotated.model, rt_reason.model)
        self.assertEqual(len(created_clients), 4)

        # Closing manager cleanly closes all active and retired clients
        await manager.close()
        for client in created_clients:
            client.close.assert_awaited_once()

        # 3. Fixture mode ignores UI models completely
        fixture_model = FixtureModel("fixture")
        fixture_manager = DesktopModelRuntimeManager(
            lambda: settings,
            vault,
            fixture_model=fixture_model,
            env_model_name="fixture",
            env_vision_enabled=True,
        )
        fixture_rt = fixture_manager.resolve()
        self.assertIs(fixture_rt.model, fixture_model)
        self.assertEqual(fixture_rt.model_name, "fixture")
        self.assertTrue(fixture_rt.vision_enabled)
        await fixture_manager.close()


if __name__ == "__main__":
    unittest.main()
