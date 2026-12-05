"""验证桌面 models.* JSON-RPC 协议、SettingsLifecycle 边界校验与零明文密钥隔离。"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from virtualmate.desktop.__main__ import parse_model_vision, serve
from virtualmate.settings import (
    MAX_MODEL_PROFILES,
    AppSettings,
    ModelProfile,
    SecretVault,
)
from virtualmate.storage import SCHEMA_VERSION, connect


async def _run_serve_requests(
    data_dir: Path,
    requests: list[dict[str, object]],
    *,
    client_factory: object | None = None,
    vault: SecretVault | None = None,
) -> list[dict[str, object]]:
    """通过虚拟 stdin/stdout 驱动真实 serve() 循环并返回全部 JSON 响应行。"""
    stdin_payload = "".join(json.dumps(req) + "\n" for req in requests)
    fake_stdin = io.StringIO(stdin_payload)
    fake_stdout = io.StringIO()
    with (
        patch("sys.stdin", fake_stdin),
        patch("sys.stdout", fake_stdout),
    ):
        await serve(
            data_dir,
            vision_enabled=parse_model_vision(),
            secret_vault=vault,
            client_factory=client_factory,  # type: ignore[arg-type]
        )
    lines = [line for line in fake_stdout.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


class DesktopModelsProtocolTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 models.state/create/update/delete/select/test/hydrate_secrets 全链路协议与边界。"""

    async def test_models_crud_select_hydrate_and_secret_isolation(self) -> None:
        secret_alpha = "sk-alpha-super-secret-1111"
        secret_beta = "sk-beta-super-secret-2222"
        secret_rotated = "sk-alpha-rotated-secret-9999"
        env_secret = "sk-env-secret-must-not-leak-7777"

        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            requests: list[dict[str, object]] = [
                # 1. Initial empty state shows env_fallback without exposing raw OPENAI_API_KEY
                {"id": 1, "method": "models.state", "params": {}},
                # 2. Hydrate secrets from Electron main process
                {
                    "id": 2,
                    "method": "models.hydrate_secrets",
                    "params": {
                        "secrets": {"preloaded": "sk-preloaded-0000"},
                        "replace": True,
                        "encryption_available": False,
                    },
                },
                # 3. Create first plain model -> auto-selected as active_chat_model_id
                {
                    "id": 3,
                    "method": "models.create",
                    "params": {
                        "id": "m-plain",
                        "name": "DeepSeek Chat",
                        "provider": "deepseek",
                        "base_url": "https://api.deepseek.com",
                        "model_id": "deepseek-chat",
                        "supports_vision": False,
                        "supports_reasoning": True,
                        "api_key": secret_alpha,
                    },
                },
                # 4. Create second vision model
                {
                    "id": 4,
                    "method": "models.create",
                    "params": {
                        "id": "m-vision",
                        "name": "GPT-4o Vision",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                        "context_window": 128_000,
                        "supports_vision": True,
                        "supports_reasoning": False,
                        "api_key": secret_beta,
                    },
                },
                # 5. Select reasoning_effort + separate vision_model_id
                {
                    "id": 5,
                    "method": "models.select",
                    "params": {
                        "reasoning_effort": "high",
                        "vision_model_id": "m-vision",
                    },
                },
                # 6. Invalid select: non-vision model as vision_model_id
                {
                    "id": 6,
                    "method": "models.select",
                    "params": {"vision_model_id": "m-plain"},
                },
                # 7. Invalid select: non-existent chat model
                {
                    "id": 7,
                    "method": "models.select",
                    "params": {"active_chat_model_id": "missing-id"},
                },
                # 8. Update m-plain keeping secret
                {
                    "id": 8,
                    "method": "models.update",
                    "params": {
                        "id": "m-plain",
                        "name": "DeepSeek V3",
                        "provider": "deepseek",
                        "base_url": "https://api.deepseek.com",
                        "model_id": "deepseek-chat",
                        "supports_vision": False,
                        "supports_reasoning": True,
                        "api_key_change": "keep",
                    },
                },
                # 9. Update m-plain replacing secret
                {
                    "id": 9,
                    "method": "models.update",
                    "params": {
                        "id": "m-plain",
                        "name": "DeepSeek V3",
                        "provider": "deepseek",
                        "base_url": "https://api.deepseek.com",
                        "model_id": "deepseek-chat",
                        "supports_vision": False,
                        "supports_reasoning": True,
                        "api_key_change": "replace",
                        "api_key": secret_rotated,
                    },
                },
                # 10. Update m-vision turning off supports_vision resets vision_model_id cleanly
                {
                    "id": 10,
                    "method": "models.update",
                    "params": {
                        "id": "m-vision",
                        "name": "GPT-4o NoVision",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                        "supports_vision": False,
                        "supports_reasoning": False,
                        "api_key_change": "clear",
                    },
                },
                # 11. settings.update preserves models & selections
                {
                    "id": 11,
                    "method": "settings.update",
                    "params": {
                        "allowed_directories": [],
                        "workspace_read_enabled": True,
                        "workspace_write_enabled": False,
                        "web_enabled": True,
                        "host_command_enabled": False,
                    },
                },
                {"id": 12, "method": "models.state", "params": {}},
                # 13. Delete active chat model resets active_chat_model_id to remaining m-vision
                {"id": 13, "method": "models.delete", "params": {"id": "m-plain"}},
                # 14. Delete last model resets active_chat_model_id to None
                {"id": 14, "method": "models.delete", "params": {"id": "m-vision"}},
                # 15. Deleting missing model fails cleanly
                {"id": 15, "method": "models.delete", "params": {"id": "m-vision"}},
            ]

            vault = SecretVault()
            with patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": env_secret,
                    "OPENAI_MODEL": "deepseek-chat",
                    "OPENAI_BASE_URL": "https://api.deepseek.com",
                    "VIRTUALMATE_MODEL_VISION": "1",
                },
                clear=True,
            ):
                responses = await _run_serve_requests(data_dir, requests, vault=vault)

            by_id = {resp["id"]: resp for resp in responses}

            # Verify no raw secret ever appears anywhere in JSON responses
            full_stdout_text = json.dumps(responses, ensure_ascii=False)
            for secret in (secret_alpha, secret_beta, secret_rotated, env_secret):
                self.assertNotIn(secret, full_stdout_text)

            # #1 Initial state
            r1 = by_id[1]["result"]
            assert isinstance(r1, dict)
            self.assertEqual(r1["models"], [])
            self.assertTrue(r1["env_fallback"]["active"])
            self.assertTrue(r1["env_fallback"]["has_api_key"])
            self.assertEqual(r1["env_fallback"]["model_id"], "deepseek-chat")
            self.assertEqual(r1["env_fallback"]["base_url"], "https://api.deepseek.com")
            self.assertTrue(r1["env_fallback"]["vision_enabled"])

            # #2 Hydrate
            self.assertIsNone(by_id[2]["result"])

            # #3 & #4 Create
            r4 = by_id[4]["result"]
            assert isinstance(r4, dict)
            self.assertEqual(r4["active_chat_model_id"], "m-plain")
            self.assertFalse(r4["encryption_available"])
            self.assertFalse(r4["env_fallback"]["active"])
            views = {m["id"]: m for m in r4["models"]}
            self.assertTrue(views["m-plain"]["has_api_key"])
            self.assertEqual(views["m-plain"]["api_key_hint"], "sk-***1111")
            self.assertNotIn("api_key", views["m-plain"])
            self.assertEqual(views["m-vision"]["api_key_hint"], "sk-***2222")

            # #5 Select
            r5 = by_id[5]["result"]
            assert isinstance(r5, dict)
            self.assertEqual(r5["reasoning_effort"], "high")
            self.assertEqual(r5["vision_model_id"], "m-vision")

            # #6 & #7 Invalid selects fail cleanly
            self.assertIn("未开启视觉能力", str(by_id[6]["error"]))
            self.assertIn("不存在", str(by_id[7]["error"]))

            # #8 Keep preserves hint
            r8 = by_id[8]["result"]
            assert isinstance(r8, dict)
            self.assertEqual(r8["models"][0]["api_key_hint"], "sk-***1111")

            # #9 Replace rotates hint
            r9 = by_id[9]["result"]
            assert isinstance(r9, dict)
            self.assertEqual(r9["models"][0]["api_key_hint"], "sk-***9999")

            # #10 Turning off supports_vision resets vision_model_id & clears key
            r10 = by_id[10]["result"]
            assert isinstance(r10, dict)
            self.assertIsNone(r10["vision_model_id"])
            v10 = {m["id"]: m for m in r10["models"]}["m-vision"]
            self.assertFalse(v10["has_api_key"])
            self.assertIsNone(v10["api_key_hint"])

            # #11 & #12 settings.update preserves models
            r12 = by_id[12]["result"]
            assert isinstance(r12, dict)
            self.assertEqual(len(r12["models"]), 2)
            self.assertEqual(r12["active_chat_model_id"], "m-plain")

            # #13 Delete active resets to remaining model & clears vault key
            r13 = by_id[13]["result"]
            assert isinstance(r13, dict)
            self.assertEqual(r13["active_chat_model_id"], "m-vision")
            self.assertFalse(vault.has_key("m-plain"))

            # #14 Delete last resets active_chat_model_id to None
            r14 = by_id[14]["result"]
            assert isinstance(r14, dict)
            self.assertEqual(r14["models"], [])
            self.assertIsNone(r14["active_chat_model_id"])
            self.assertTrue(r14["env_fallback"]["active"])

            # #15 Missing delete fails cleanly
            self.assertIn("不存在", str(by_id[15]["error"]))

            # Verify SQLite v8 schema intact and zero secrets stored in v8 or traces
            with closing(connect(data_dir / "virtualmate-v8.sqlite3")) as conn:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(version, SCHEMA_VERSION)
                settings_row = conn.execute(
                    "SELECT payload FROM app_settings WHERE id = 1"
                ).fetchone()
                assert settings_row is not None
                payload_text = str(settings_row["payload"])
                for secret in (secret_alpha, secret_beta, secret_rotated, env_secret):
                    self.assertNotIn(secret, payload_text)
            with closing(sqlite3.connect(data_dir / "traces.sqlite3")) as trace_conn:
                run_count = int(
                    trace_conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                )
                self.assertEqual(run_count, 0)

    async def test_models_test_rpc_with_hydrated_key_draft_and_errors(self) -> None:
        observed_auths: list[str] = []

        def fake_client_factory(
            base_url: str, api_key: str, read_timeout: float
        ) -> AsyncOpenAI:
            def handler(request: httpx.Request) -> httpx.Response:
                observed_auths.append(str(request.headers.get("authorization", "")))
                if api_key == "sk-bad-401":
                    return httpx.Response(
                        401,
                        json={"error": {"message": "invalid sk-bad-401"}},
                    )
                return httpx.Response(
                    200,
                    json={
                        "id": "chatcmpl-probe",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "gpt-4o",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )

            return AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=read_timeout,
                max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            )

        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            requests: list[dict[str, object]] = [
                {
                    "id": 1,
                    "method": "models.create",
                    "params": {
                        "id": "m1",
                        "name": "Saved",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                        "api_key": "sk-saved-good-1234",
                    },
                },
                # Test saved profile using hydrated SecretVault key
                {"id": 2, "method": "models.test", "params": {"id": "m1"}},
                # Test unsaved draft with 401 bad key
                {
                    "id": 3,
                    "method": "models.test",
                    "params": {
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                        "api_key": "sk-bad-401",
                    },
                },
                # Test saved profile with api_key_change="clear" -> missing key hint
                {
                    "id": 4,
                    "method": "models.test",
                    "params": {"id": "m1", "api_key_change": "clear"},
                },
            ]
            responses = await _run_serve_requests(
                data_dir, requests, client_factory=fake_client_factory
            )

        by_id = {resp["id"]: resp for resp in responses}
        r2 = by_id[2]["result"]
        assert isinstance(r2, dict)
        self.assertTrue(r2["ok"])
        self.assertIn("连接成功", r2["message"])

        r3 = by_id[3]["result"]
        assert isinstance(r3, dict)
        self.assertFalse(r3["ok"])
        self.assertIn("鉴权失败", r3["message"])
        self.assertNotIn("sk-bad-401", r3["message"])

        r4 = by_id[4]["result"]
        assert isinstance(r4, dict)
        self.assertFalse(r4["ok"])
        self.assertIn("尚未配置", r4["message"])
        self.assertEqual(
            observed_auths,
            ["Bearer sk-saved-good-1234", "Bearer sk-bad-401"],
        )

    async def test_models_validation_bounds_and_duplicate_id_rejection(self) -> None:
        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with closing(connect(data_dir / "virtualmate-v8.sqlite3")) as conn:
                app_settings = AppSettings(conn)
                current = app_settings.get()
                filled = tuple(
                    ModelProfile(
                        id=f"m-{i}",
                        name=f"Model {i}",
                        provider="custom",
                        base_url="https://example.com/v1",
                        model_id=f"model-{i}",
                    )
                    for i in range(MAX_MODEL_PROFILES)
                )
                app_settings.update(current.model_copy(update={"models": filled}))

            requests: list[dict[str, object]] = [
                # Duplicate ID rejected
                {
                    "id": 1,
                    "method": "models.create",
                    "params": {
                        "id": "m-0",
                        "name": "Dup",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                    },
                },
                # Max 32 limit rejected
                {
                    "id": 2,
                    "method": "models.create",
                    "params": {
                        "id": "m-overflow",
                        "name": "Overflow",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                    },
                },
                # Embedded credential URL rejected
                {
                    "id": 3,
                    "method": "models.update",
                    "params": {
                        "id": "m-0",
                        "name": "Bad URL",
                        "provider": "openai",
                        "base_url": "https://user:pass@api.openai.com/v1",
                        "model_id": "gpt-4o",
                    },
                },
                # Replace without key rejected
                {
                    "id": 4,
                    "method": "models.update",
                    "params": {
                        "id": "m-0",
                        "name": "Empty Replace",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model_id": "gpt-4o",
                        "api_key_change": "replace",
                        "api_key": "   ",
                    },
                },
            ]
            responses = await _run_serve_requests(data_dir, requests)

        by_id = {resp["id"]: resp for resp in responses}
        self.assertIn("已存在", str(by_id[1]["error"]))
        self.assertIn("最多支持", str(by_id[2]["error"]))
        self.assertIn("凭据", str(by_id[3]["error"]))
        self.assertIn("请输入新的 API 密钥", str(by_id[4]["error"]))


if __name__ == "__main__":
    unittest.main()
