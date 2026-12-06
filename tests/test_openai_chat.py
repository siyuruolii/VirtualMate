import asyncio
import json
import os
import unittest
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import httpx
import openai
from openai import AsyncOpenAI

from virtualmate import smoke
from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderThinkingDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.openai_chat import (
    OpenAIChatModel,
    _classify_provider_error,
    _classify_provider_exception,
    _parse_retry_after_seconds,
    build_model_timeout,
    parse_model_max_retries,
    parse_model_timeout_seconds,
)
from virtualmate.adapters.provider import InlineUserNotice, ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    AgentEndEvent,
    AssistantRetryEvent,
    MessageEndEvent,
    MessageUpdateEvent,
    ProviderErrorKind,
    RoleProfile,
    local_time_tool,
    run_turn,
)
from virtualmate.agent.provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantSnapshot,
    AssistantStartEvent,
    TextDeltaEvent,
)
from virtualmate.desktop import __main__ as desktop_main
from virtualmate.desktop.fixture import FixtureModel
from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    ImageAttachment,
    SystemEventMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)


def chunk(delta: dict[str, object], *, finish: str | None = None) -> bytes:
    return frame({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})


def frame(payload: dict[str, object]) -> bytes:
    data = {
        "id": "synthetic-chat",
        "object": "chat.completion.chunk",
        "model": "synthetic-model",
        "created": 1,
        **payload,
    }
    return f"data: {json.dumps(data)}\n\n".encode()


class OpenAIChatTest(unittest.IsolatedAsyncioTestCase):
    async def test_declares_function_and_sends_matching_tool_result(self) -> None:
        scenarios = (
            ("https://api.openai.com/v1", None, "{}"),
            ("https://api.deepseek.com", {"type": "disabled"}, "{}"),
            ("https://api.openai.com/v1", None, "{"),
        )
        for base_url, thinking, arguments in scenarios:
            with self.subTest(base_url=base_url, arguments=arguments):
                tool_delta = chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "clock",
                                "type": "function",
                                "function": {
                                    "name": "get_local_time",
                                    "arguments": arguments,
                                },
                            }
                        ],
                    }
                )
                replies = [
                    tool_delta + chunk({}, finish="tool_calls"),
                    chunk({"role": "assistant", "content": "Tool result received."})
                    + chunk({}, finish="stop"),
                ]
                requests: list[dict[str, object]] = []

                def respond(request: httpx.Request) -> httpx.Response:
                    response = replies[len(requests)] + b"data: [DONE]\n\n"
                    requests.append(json.loads(request.content))
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content=response,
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
                            model=OpenAIChatModel(client, "synthetic-model"),
                            tools=(local_time_tool(),),
                        )
                    ]

                self.assertEqual(len(requests), 2)
                for request in requests:
                    self.assertEqual(request.get("thinking"), thinking)
                tools = requests[0]["tools"]
                assert isinstance(tools, list)
                self.assertEqual(tools[0]["function"]["name"], "get_local_time")
                self.assertIs(
                    tools[0]["function"]["parameters"]["additionalProperties"], False
                )
                messages = requests[1]["messages"]
                assert isinstance(messages, list)
                self.assertEqual(
                    [item["role"] for item in messages], ["system", "assistant", "tool"]
                )
                self.assertEqual(messages[1]["tool_calls"][0]["id"], "clock")
                self.assertEqual(messages[2]["tool_call_id"], "clock")
                self.assertEqual(set(messages[2]), {"role", "tool_call_id", "content"})
                self.assertEqual(
                    messages[2]["content"]
                    == "工具参数无效：参数不是合法的 JSON 对象，请修正 JSON 语法后重试。",
                    arguments == "{",
                )
                end = events[-1]
                assert isinstance(end, AgentEndEvent)
                self.assertEqual(end.status, "ok")

    async def test_streams_text_and_preserves_usage_from_final_chunk(self) -> None:
        sse = b"".join(
            (
                chunk({"role": "assistant", "content": "first "}),
                chunk({"content": "second"}),
                chunk({}, finish="stop"),
                frame(
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 12,
                            "completion_tokens": 6,
                            "total_tokens": 18,
                        },
                    }
                ),
                b"data: [DONE]\n\n",
            )
        )

        requests: list[dict[str, object]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in run_turn(
                    RoleProfile(name="test", soul="soul"),
                    (),
                    model=OpenAIChatModel(client, "synthetic-model"),
                )
            ]

        self.assertEqual(len(requests), 1)
        self.assertIs(requests[0]["stream"], True)
        self.assertEqual(requests[0]["stream_options"], {"include_usage": True})
        deltas = [
            event.assistant_message_event.delta
            for event in events
            if isinstance(event, MessageUpdateEvent)
            and isinstance(event.assistant_message_event, TextDeltaEvent)
        ]
        self.assertEqual(deltas, ["first ", "second"])
        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        self.assertEqual(message_text(message), "first second")
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.model, "synthetic-model")
        self.assertEqual(message.finish_reason, "stop")
        assert message.usage is not None
        self.assertEqual(
            (
                message.usage.input_tokens,
                message.usage.output_tokens,
                message.usage.cached_tokens,
            ),
            (12, 6, None),
        )

    async def test_streams_chunks_when_chunk_model_is_empty(self) -> None:
        sse = b"".join(
            (
                frame(
                    {
                        "model": "",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "ok"},
                                "finish_reason": None,
                            }
                        ],
                    }
                ),
                frame(
                    {
                        "model": "",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                ),
                b"data: [DONE]\n\n",
            )
        )

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in run_turn(
                    RoleProfile(name="test", soul="soul"),
                    (),
                    model=OpenAIChatModel(client, "configured-model"),
                )
            ]

        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "ok")
        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.model, "configured-model")
        self.assertEqual(message_text(message), "ok")

    async def test_extracts_cached_tokens_from_openai_details_and_deepseek_extra(
        self,
    ) -> None:
        scenarios: tuple[tuple[str, dict[str, object], int | None], ...] = (
            (
                "openai_details_positive",
                {
                    "prompt_tokens": 128,
                    "completion_tokens": 16,
                    "total_tokens": 144,
                    "prompt_tokens_details": {"cached_tokens": 64},
                },
                64,
            ),
            (
                "openai_details_zero",
                {
                    "prompt_tokens": 128,
                    "completion_tokens": 16,
                    "total_tokens": 144,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
                0,
            ),
            (
                "deepseek_prompt_cache_hit_tokens",
                {
                    "prompt_tokens": 128,
                    "completion_tokens": 16,
                    "total_tokens": 144,
                    "prompt_cache_hit_tokens": 96,
                    "prompt_cache_miss_tokens": 32,
                },
                96,
            ),
            (
                "openai_details_takes_precedence_over_extra",
                {
                    "prompt_tokens": 128,
                    "completion_tokens": 16,
                    "total_tokens": 144,
                    "prompt_tokens_details": {"cached_tokens": 48},
                    "prompt_cache_hit_tokens": 96,
                },
                48,
            ),
            (
                "invalid_bool_extra_ignored",
                {
                    "prompt_tokens": 128,
                    "completion_tokens": 16,
                    "total_tokens": 144,
                    "prompt_cache_hit_tokens": True,
                },
                None,
            ),
            (
                "invalid_negative_extra_ignored",
                {
                    "prompt_tokens": 128,
                    "completion_tokens": 16,
                    "total_tokens": 144,
                    "prompt_cache_hit_tokens": -5,
                },
                None,
            ),
        )
        for name, usage_payload, expected_cached in scenarios:
            with self.subTest(case=name):
                sse = b"".join(
                    (
                        chunk({"role": "assistant", "content": "ok"}),
                        chunk({}, finish="stop"),
                        frame({"choices": [], "usage": usage_payload}),
                        b"data: [DONE]\n\n",
                    )
                )

                def respond(request: httpx.Request) -> httpx.Response:
                    return httpx.Response(
                        200, headers={"content-type": "text/event-stream"}, content=sse
                    )

                async with AsyncOpenAI(
                    api_key="unused",
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(respond)
                    ),
                ) as client:
                    events = [
                        event
                        async for event in run_turn(
                            RoleProfile(name="test", soul="soul"),
                            (),
                            model=OpenAIChatModel(client, "synthetic-model"),
                        )
                    ]
                message = next(
                    event.message
                    for event in events
                    if isinstance(event, MessageEndEvent)
                )
                assert isinstance(message, AssistantMessage)
                assert message.usage is not None
                self.assertEqual(message.usage.cached_tokens, expected_cached)

    async def test_length_finish_reason_preserves_text_and_trailing_usage(self) -> None:
        sse = b"".join(
            (
                chunk({"role": "assistant", "content": "partial "}),
                chunk({"content": "output"}),
                chunk({}, finish="length"),
                frame(
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 80,
                            "total_tokens": 180,
                            "prompt_tokens_details": {"cached_tokens": 64},
                        },
                    }
                ),
                b"data: [DONE]\n\n",
            )
        )

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(
                    ModelInput(instructions="sys", messages=(), max_output_tokens=80),
                    asyncio.Event(),
                )
            ]

        self.assertFalse(any(isinstance(e, AssistantErrorEvent) for e in events))
        done = events[-1]
        assert isinstance(done, AssistantDoneEvent)
        self.assertEqual(done.reason, "length")
        self.assertEqual(done.message.finish_reason, "length")
        self.assertEqual(
            "".join(b.text for b in done.message.content if isinstance(b, TextContent)),
            "partial output",
        )
        assert done.message.usage is not None
        self.assertEqual(
            (
                done.message.usage.input_tokens,
                done.message.usage.output_tokens,
                done.message.usage.cached_tokens,
            ),
            (100, 80, 64),
        )

    async def test_empty_content_filter_maps_to_content_safety_without_retry(
        self,
    ) -> None:
        calls = 0
        sse = b"".join(
            (
                chunk({"role": "assistant", "content": ""}),
                chunk({}, finish="content_filter"),
                b"data: [DONE]\n\n",
            )
        )

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model", max_retries=2
                ).stream_response(
                    ModelInput(instructions="sys", messages=()),
                    asyncio.Event(),
                )
            ]

        self.assertEqual(calls, 1)
        err = events[-1]
        assert isinstance(err, AssistantErrorEvent)
        self.assertEqual(err.error_kind, "content_safety")

    async def test_assembles_multi_chunk_tool_call_fragments(self) -> None:
        sse = b"".join(
            (
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_",
                                "type": "function",
                                "function": {"name": "get_local", "arguments": "{"},
                            }
                        ],
                    }
                ),
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "123",
                                "function": {"name": "_time", "arguments": "}"},
                            }
                        ]
                    }
                ),
                chunk({}, finish="tool_calls"),
                b"data: [DONE]\n\n",
            )
        )

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(
                    ModelInput(instructions="sys", messages=()),
                    asyncio.Event(),
                )
            ]

        done = events[-1]
        assert isinstance(done, AssistantDoneEvent)
        self.assertEqual(done.reason, "toolUse")
        self.assertEqual(
            done.message.content,
            (
                ToolCallContent(
                    tool_call_id="call_123",
                    name="get_local_time",
                    arguments={},
                ),
            ),
        )

    async def test_cancelling_a_pending_sse_read_closes_response_and_keeps_text(
        self,
    ) -> None:
        waiting = asyncio.Event()
        closed = asyncio.Event()
        stop = asyncio.Event()

        class PendingSSE(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield chunk({"role": "assistant", "content": "received "})
                waiting.set()
                await asyncio.Future[None]()

            async def aclose(self) -> None:
                closed.set()

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=PendingSSE()
            )

        async def stop_when_waiting() -> None:
            await waiting.wait()
            stop.set()

        async with (
            AsyncOpenAI(
                api_key="unused",
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            ) as client,
            asyncio.timeout(5),
            asyncio.TaskGroup() as group,
        ):
            group.create_task(stop_when_waiting())
            events = [
                event
                async for event in run_turn(
                    RoleProfile(name="test", soul="soul"),
                    (),
                    model=OpenAIChatModel(client, "synthetic-model"),
                    stop=stop,
                )
            ]
            self.assertTrue(closed.is_set())

        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        self.assertEqual(message_text(message), "received ")
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.finish_reason, "interrupted")
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "cancelled")

    async def test_compaction_summary_prepends_first_user_and_keeps_system_pure(
        self,
    ) -> None:
        """验证摘要仅前置合入首条 user 消息且不污染 system，并保持原消息对象不可变。"""
        sse = (
            chunk({"role": "assistant", "content": "收到。"})
            + chunk({}, finish="stop")
            + b"data: [DONE]\n\n"
        )
        requests: list[dict[str, object]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            """捕获外发 JSON 请求并返回固定 SSE 文本流。"""
            requests.append(json.loads(request.content))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        summary = "<conversation_summary>\n早期背景事实\n</conversation_summary>"
        first_user = UserMessage(
            message_id="u1", content=(TextContent(text="第一句提问"),)
        )
        reply = AssistantMessage(
            message_id="a1",
            content=(TextContent(text="第一句回答"),),
            finish_reason="stop",
        )
        second_user = UserMessage(
            message_id="u2", content=(TextContent(text="第二句提问"),)
        )
        model_input = ModelInput(
            instructions="纯净角色指令",
            messages=(first_user, reply, second_user),
            compaction_summary=summary,
        )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(model_input, asyncio.Event())
            ]

        self.assertEqual(len(requests), 1)
        self.assertNotIn("max_tokens", requests[0])
        sent_messages = requests[0]["messages"]
        assert isinstance(sent_messages, list)
        self.assertEqual(
            sent_messages,
            [
                {"role": "system", "content": "纯净角色指令"},
                {"role": "user", "content": f"{summary}\n\n第一句提问"},
                {"role": "assistant", "content": "第一句回答"},
                {"role": "user", "content": "第二句提问"},
            ],
        )
        self.assertEqual(message_text(first_user), "第一句提问")
        self.assertEqual(events[-1].type, "done")

    async def test_compaction_summary_falls_back_to_leading_user_when_missing_leading_user(
        self,
    ) -> None:
        """验证空历史或首条非 user 消息时在 system 后插入独立前置 user 摘要消息。"""
        sse = (
            chunk({"role": "assistant", "content": "ok"})
            + chunk({}, finish="stop")
            + b"data: [DONE]\n\n"
        )
        summary = "<conversation_summary>早期记录</conversation_summary>"
        assistant_first = AssistantMessage(
            message_id="a1",
            content=(TextContent(text="历史助手消息"),),
            finish_reason="stop",
        )
        scenarios = (
            (
                "empty",
                (),
                [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": summary},
                ],
            ),
            (
                "assistant_first",
                (assistant_first,),
                [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": summary},
                    {"role": "assistant", "content": "历史助手消息"},
                ],
            ),
        )
        for name, history, expected in scenarios:
            with self.subTest(case=name):
                requests: list[dict[str, object]] = []

                def respond(request: httpx.Request) -> httpx.Response:
                    """记录请求载荷并返回固定 SSE 文本流。"""
                    requests.append(json.loads(request.content))
                    return httpx.Response(
                        200, headers={"content-type": "text/event-stream"}, content=sse
                    )

                async with AsyncOpenAI(
                    api_key="unused",
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(respond)
                    ),
                ) as client:
                    events = [
                        event
                        async for event in OpenAIChatModel(
                            client, "synthetic-model"
                        ).stream_response(
                            ModelInput(
                                instructions="sys",
                                messages=history,
                                compaction_summary=summary,
                            ),
                            asyncio.Event(),
                        )
                    ]

                self.assertEqual(events[-1].type, "done")
                self.assertEqual(requests[0]["messages"], expected)

    async def test_max_output_tokens_forwarding(self) -> None:
        """验证设置 max_output_tokens 时透传 max_tokens，为 None 时省略该字段。"""
        sse = (
            chunk({"role": "assistant", "content": "ok"})
            + chunk({}, finish="stop")
            + b"data: [DONE]\n\n"
        )
        for max_output_tokens in (1500, None):
            with self.subTest(max_output_tokens=max_output_tokens):
                requests: list[dict[str, object]] = []

                def respond(request: httpx.Request) -> httpx.Response:
                    """捕获外发 JSON 请求并返回固定 SSE 文本流。"""
                    requests.append(json.loads(request.content))
                    return httpx.Response(
                        200, headers={"content-type": "text/event-stream"}, content=sse
                    )

                async with AsyncOpenAI(
                    api_key="unused",
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(respond)
                    ),
                ) as client:
                    events = [
                        event
                        async for event in OpenAIChatModel(
                            client, "synthetic-model"
                        ).stream_response(
                            ModelInput(
                                instructions="sys",
                                messages=(),
                                max_output_tokens=max_output_tokens,
                            ),
                            asyncio.Event(),
                        )
                    ]

                self.assertEqual(events[-1].type, "done")
                if max_output_tokens is None:
                    self.assertNotIn("max_tokens", requests[0])
                else:
                    self.assertEqual(requests[0]["max_tokens"], max_output_tokens)

    async def test_classifies_context_overflow_and_preserves_other_provider_errors(
        self,
    ) -> None:
        """验证 400/413 上下文超限、安全审核、请求错误、鉴权、404、限流与服务端错误分类。"""
        scenarios: tuple[tuple[str, int, dict[str, object], ProviderErrorKind], ...] = (
            (
                "openai_400_code",
                400,
                {
                    "error": {
                        "message": "Please reduce the length of the messages.",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
                "context_overflow",
            ),
            (
                "deepseek_400_message",
                400,
                {
                    "error": {
                        "message": (
                            "This model's maximum context length is 65536 tokens. "
                            "However, you requested 70000 tokens."
                        ),
                        "type": "invalid_request_error",
                        "code": None,
                    }
                },
                "context_overflow",
            ),
            (
                "payload_too_large_413",
                413,
                {"error": {"message": "Input is too long for this model."}},
                "context_overflow",
            ),
            (
                "string_above_max_length_400",
                400,
                {
                    "error": {
                        "message": "Invalid string length.",
                        "code": "string_above_max_length",
                    }
                },
                "context_overflow",
            ),
            (
                "generic_400",
                400,
                {
                    "error": {
                        "message": "Invalid temperature parameter.",
                        "code": "invalid_value",
                    }
                },
                "bad_request",
            ),
            (
                "unprocessable_422",
                422,
                {"error": {"message": "Missing required field."}},
                "bad_request",
            ),
            (
                "safety_content_filter_400",
                400,
                {"error": {"code": "content_filter", "message": "Blocked."}},
                "content_safety",
            ),
            (
                "safety_data_inspection_400",
                400,
                {"error": {"code": "data_inspection_failed", "message": "Unsafe."}},
                "content_safety",
            ),
            (
                "safety_moderation_413",
                413,
                {"error": {"message": "Blocked by moderation policy."}},
                "content_safety",
            ),
            (
                "unauthorized_401",
                401,
                {
                    "error": {
                        "message": "maximum context length spoofed in 401",
                        "code": "context_length_exceeded",
                    }
                },
                "auth_error",
            ),
            (
                "forbidden_403",
                403,
                {"error": {"message": "context length exceeded spoofed in 403"}},
                "auth_error",
            ),
            (
                "not_found_404",
                404,
                {"error": {"message": "Model not found."}},
                "not_found",
            ),
            (
                "rate_limit_429",
                429,
                {
                    "error": {
                        "message": "Rate limit reached; too many tokens per minute."
                    }
                },
                "rate_limit",
            ),
            (
                "server_error_529",
                529,
                {"error": {"message": "Service overloaded."}},
                "server_error",
            ),
            (
                "unknown_status_418",
                418,
                {"error": {"message": "I am a teapot."}},
                "provider_error",
            ),
        )
        for name, status_code, body, expected_kind in scenarios:
            with self.subTest(case=name):

                def respond(request: httpx.Request) -> httpx.Response:
                    """返回指定 HTTP 状态码与错误 JSON 载荷。"""
                    return httpx.Response(status_code, json=body)

                async with AsyncOpenAI(
                    api_key="unused",
                    max_retries=0,
                    http_client=httpx.AsyncClient(
                        transport=httpx.MockTransport(respond)
                    ),
                ) as client:
                    events = [
                        event
                        async for event in OpenAIChatModel(
                            client, "synthetic-model", max_retries=0
                        ).stream_response(
                            ModelInput(instructions="sys", messages=()),
                            asyncio.Event(),
                        )
                    ]

                self.assertEqual(len(events), 1)
                terminal = events[0]
                assert isinstance(terminal, AssistantErrorEvent)
                self.assertEqual(terminal.reason, "error")
                self.assertEqual(terminal.error_kind, expected_kind)
                self.assertEqual(terminal.status_code, status_code)
                self.assertEqual(terminal.error.content, ())

        self.assertEqual(
            _classify_provider_error(RuntimeError("maximum context length")),
            "provider_error",
        )

    async def test_controlled_fixture_forwards_compaction_summary_and_max_output_tokens(
        self,
    ) -> None:
        """验证受控 FixtureModel TCP 请求载荷携带 compaction_summary 与 max_output_tokens。"""
        received: list[dict[str, object]] = []
        done = asyncio.Event()

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            """接收受控载荷并回发最小正常结束事件流。"""
            try:
                line = await reader.readline()
                received.append(json.loads(line))
                writer.write(
                    b'{"type":"response_start","model":"fixture"}\n'
                    b'{"type":"text_delta","delta":"ok"}\n'
                    b'{"type":"response_end","finish_reason":"stop","message":{"content":[]}}\n'
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                done.set()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            model = FixtureModel("fixture", port=port)
            events = [
                event
                async for event in model.stream_response(
                    ModelInput(
                        instructions="sys",
                        messages=(),
                        compaction_summary="summary-text",
                        max_output_tokens=1500,
                    ),
                    asyncio.Event(),
                )
            ]
            await asyncio.wait_for(done.wait(), timeout=2)
        finally:
            server.close()
            await server.wait_closed()

        self.assertEqual(events[-1].type, "done")
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["compaction_summary"], "summary-text")
        self.assertEqual(received[0]["max_output_tokens"], 1500)

    async def test_inline_notices_attach_only_to_target_user_with_ordering_and_immutability(
        self,
    ) -> None:
        """验证 inline_notices 仅附着到目标 UserMessage，保持 summary -> inline_notices -> recalled -> user_text 顺序。"""
        sse = (
            chunk({"role": "assistant", "content": "明白。"})
            + chunk({}, finish="stop")
            + b"data: [DONE]\n\n"
        )
        requests: list[dict[str, object]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        u1 = UserMessage(message_id="u1", content=(TextContent(text="首轮问题"),))
        a1 = AssistantMessage(
            message_id="a1",
            content=(TextContent(text="首轮回答"),),
            finish_reason="stop",
        )
        u2 = UserMessage(message_id="u2", content=(TextContent(text="次轮问题"),))
        summary = "<conversation_summary>背景摘要</conversation_summary>"
        persona_notice = InlineUserNotice(
            target_message_id="u1",
            content="<persona_update>人设切换锚点</persona_update>",
        )
        memory_notice = InlineUserNotice(
            target_message_id="u1",
            content="<memory_update>记忆变更提醒</memory_update>",
        )
        blank_notice = InlineUserNotice(target_message_id="u2", content="   ")
        recalled = "<recalled_memories>召回记忆</recalled_memories>"

        model_input = ModelInput(
            instructions="最新系统指令",
            messages=(u1, a1, u2),
            compaction_summary=summary,
            inline_notices=(persona_notice, memory_notice, blank_notice),
            recalled_memories=recalled,
        )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(model_input, asyncio.Event())
            ]

        self.assertEqual(events[-1].type, "done")
        sent_messages = requests[0]["messages"]
        self.assertEqual(
            sent_messages,
            [
                {"role": "system", "content": "最新系统指令"},
                {
                    "role": "user",
                    "content": (
                        f"{summary}\n\n{persona_notice.content}\n\n"
                        f"{memory_notice.content}\n\n首轮问题"
                    ),
                },
                {"role": "assistant", "content": "首轮回答"},
                {"role": "user", "content": f"{recalled}\n\n次轮问题"},
            ],
        )
        self.assertEqual(message_text(u1), "首轮问题")
        self.assertEqual(message_text(u2), "次轮问题")

        # 若 summary、inline_notices 与 recalled 落在同一条 UserMessage 上，顺序严格为 summary -> inline_notices -> recalled -> user_text
        requests.clear()
        same_target_input = ModelInput(
            instructions="最新系统指令",
            messages=(u1,),
            compaction_summary=summary,
            inline_notices=(persona_notice, memory_notice),
            recalled_memories=recalled,
        )
        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            _ = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(same_target_input, asyncio.Event())
            ]
        self.assertEqual(
            requests[0]["messages"],
            [
                {"role": "system", "content": "最新系统指令"},
                {
                    "role": "user",
                    "content": (
                        f"{summary}\n\n{persona_notice.content}\n\n"
                        f"{memory_notice.content}\n\n{recalled}\n\n首轮问题"
                    ),
                },
            ],
        )

    async def test_single_layer_retry_ownership_missing_client_and_transport_classification(
        self,
    ) -> None:
        """验证 OpenAIChatModel 强制 SDK max_retries=0、缺省客户端报 config_error 以及超时/网络/安全码分类。"""
        async with AsyncOpenAI(api_key="unused", max_retries=2) as raw_client:
            model = OpenAIChatModel(raw_client, "synthetic-model")
            assert model.client is not None
            self.assertEqual(model.client.max_retries, 0)

        missing_events = [
            event
            async for event in OpenAIChatModel(None, "synthetic-model").stream_response(
                ModelInput(instructions="sys", messages=()),
                asyncio.Event(),
            )
        ]
        self.assertEqual(len(missing_events), 1)
        terminal = missing_events[0]
        assert isinstance(terminal, AssistantErrorEvent)
        self.assertEqual(terminal.error_kind, "config_error")
        self.assertIsNone(terminal.status_code)
        self.assertEqual(terminal.retry_attempts, 0)

        dummy_req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
        api_timeout = openai.APITimeoutError(request=dummy_req)
        api_conn = openai.APIConnectionError(request=dummy_req)
        for exc, expected_kind, expected_retryable in (
            (api_timeout, "timeout", True),
            (TimeoutError("timed out"), "timeout", True),
            (api_conn, "network_error", True),
            (ConnectionError("reset"), "network_error", True),
            (OSError("socket down"), "network_error", True),
        ):
            classified = _classify_provider_exception(exc)
            self.assertEqual(classified.error_kind, expected_kind)
            self.assertEqual(classified.retryable, expected_retryable)

        for pattern in (
            "content_filter",
            "content_policy_violation",
            "safety",
            "data_inspection_failed",
            "inappropriate_content",
            "moderation",
            "sensitive_words",
        ):
            status_exc = openai.BadRequestError(
                message=f"Rejected due to {pattern}",
                response=httpx.Response(400, request=dummy_req),
                body={"error": {"code": pattern, "message": "blocked"}},
            )
            classified = _classify_provider_exception(status_exc)
            self.assertEqual(classified.error_kind, "content_safety")
            self.assertFalse(classified.retryable)

        for server_status in (500, 502, 503, 504, 529):
            server_exc = openai.APIStatusError(
                message="server failure",
                response=httpx.Response(server_status, request=dummy_req),
                body=None,
            )
            classified = _classify_provider_exception(server_exc)
            self.assertEqual(classified.error_kind, "server_error")
            self.assertEqual(classified.status_code, server_status)
            self.assertTrue(classified.retryable)

    def test_retry_after_header_parsing_and_clamping(self) -> None:
        """验证 Retry-After 支持相对秒数与 HTTP 日期解析，并严格钳制到 [0.0, 30.0]。"""
        self.assertIsNone(_parse_retry_after_seconds(None))
        self.assertIsNone(_parse_retry_after_seconds({}))
        self.assertIsNone(_parse_retry_after_seconds({"Retry-After": "not-a-date"}))
        self.assertIsNone(_parse_retry_after_seconds({"Retry-After": "nan"}))
        self.assertEqual(_parse_retry_after_seconds({"Retry-After": "-3"}), 0.0)
        self.assertEqual(_parse_retry_after_seconds({"Retry-After": "4.5"}), 4.5)
        self.assertEqual(_parse_retry_after_seconds({"Retry-After": "120"}), 30.0)

        future_http_date = format_datetime(
            datetime.now(UTC) + timedelta(seconds=12), usegmt=True
        )
        parsed_future = _parse_retry_after_seconds({"Retry-After": future_http_date})
        assert parsed_future is not None
        self.assertGreater(parsed_future, 5.0)
        self.assertLessEqual(parsed_future, 30.0)

        far_future_date = format_datetime(
            datetime.now(UTC) + timedelta(seconds=180), usegmt=True
        )
        self.assertEqual(
            _parse_retry_after_seconds({"Retry-After": far_future_date}), 30.0
        )

        past_date = format_datetime(
            datetime.now(UTC) - timedelta(seconds=60), usegmt=True
        )
        self.assertEqual(_parse_retry_after_seconds({"Retry-After": past_date}), 0.0)

    async def test_pre_first_byte_retry_respects_retry_after_and_single_start_event(
        self,
    ) -> None:
        """验证 429/529/超时在首字前退避重试、尊重 Retry-After、仅发一次 Start 且可耗尽失败。"""
        sse = (
            chunk({"role": "assistant", "content": "恢复成功"})
            + chunk({}, finish="stop")
            + b"data: [DONE]\n\n"
        )
        sleeps: list[float] = []

        async def zero_sleep(delay: float, _stop: asyncio.Event) -> None:
            sleeps.append(delay)

        # 1) 429 (Retry-After: 5) -> 529 -> 200 success
        attempts = 0

        def respond_recover(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "5"},
                    json={"error": {"message": "too many requests"}},
                )
            if attempts == 2:
                return httpx.Response(
                    529,
                    headers={"Retry-After": "99"},
                    json={"error": {"message": "overloaded"}},
                )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        async with AsyncOpenAI(
            api_key="unused",
            max_retries=0,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(respond_recover)
            ),
        ) as client:
            model = OpenAIChatModel(
                client,
                "synthetic-model",
                max_retries=2,
                backoff_jitter=lambda base: base,
                sleep_fn=zero_sleep,
            )
            events = [
                event
                async for event in model.stream_response(
                    ModelInput(instructions="sys", messages=()),
                    asyncio.Event(),
                )
            ]

        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [5.0, 30.0])
        retries = [e for e in events if isinstance(e, AssistantRetryEvent)]
        self.assertEqual(len(retries), 2)
        self.assertEqual(
            [
                (
                    r.attempt,
                    r.max_attempts,
                    r.delay_seconds,
                    r.error_kind,
                    r.status_code,
                )
                for r in retries
            ],
            [(1, 2, 5.0, "rate_limit", 429), (2, 2, 30.0, "server_error", 529)],
        )
        done = events[-1]
        assert isinstance(done, AssistantDoneEvent)
        self.assertEqual(done.reason, "stop")

        # 2) Pre-first-byte error AFTER response_start still emits AssistantStartEvent at most once
        class FlakyStartModel(StreamingProvider):
            def __init__(self) -> None:
                super().__init__(
                    max_retries=2,
                    backoff_jitter=lambda base: base * 0.5,
                    sleep_fn=zero_sleep,
                )
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderResponseStartEvent(model="fixture")
                if self.calls == 1:
                    yield ProviderErrorEvent(error_kind="timeout", retryable=True)
                    return
                yield ProviderTextDeltaEvent(delta="ok")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        sleeps.clear()
        flaky_events = [
            event
            async for event in FlakyStartModel().stream_response(
                ModelInput(instructions="sys", messages=()),
                asyncio.Event(),
            )
        ]
        self.assertEqual(
            sum(isinstance(e, AssistantStartEvent) for e in flaky_events), 1
        )
        self.assertEqual(
            sum(isinstance(e, AssistantRetryEvent) for e in flaky_events), 1
        )
        self.assertIsInstance(flaky_events[-1], AssistantDoneEvent)

        # 3) Exhausted retries propagate retry_attempts and status_code
        class Always503Model(StreamingProvider):
            def __init__(self) -> None:
                super().__init__(
                    max_retries=2,
                    backoff_jitter=lambda base: base,
                    sleep_fn=zero_sleep,
                )

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderErrorEvent(
                    error_kind="server_error", status_code=503, retryable=True
                )

        exhausted = [
            event
            async for event in Always503Model().stream_response(
                ModelInput(instructions="sys", messages=()),
                asyncio.Event(),
            )
        ]
        terminal = exhausted[-1]
        assert isinstance(terminal, AssistantErrorEvent)
        self.assertEqual(terminal.error_kind, "server_error")
        self.assertEqual(terminal.status_code, 503)
        self.assertEqual(terminal.retry_attempts, 2)

    async def test_mid_stream_errors_do_not_retry_and_preserve_partial_content(
        self,
    ) -> None:
        """验证首字/思考/工具调用发出后遭遇超时或网络异常绝不重试且保留部分内容。"""
        sleeps: list[float] = []

        async def zero_sleep(delay: float, _stop: asyncio.Event) -> None:
            sleeps.append(delay)

        class MidTextTimeoutModel(StreamingProvider):
            def __init__(self) -> None:
                super().__init__(max_retries=2, sleep_fn=zero_sleep)
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="前半句")
                yield ProviderErrorEvent(error_kind="timeout", retryable=True)

        text_model = MidTextTimeoutModel()
        events = [
            event
            async for event in text_model.stream_response(
                ModelInput(instructions="sys", messages=()), asyncio.Event()
            )
        ]
        self.assertEqual(text_model.calls, 1)
        self.assertEqual(sleeps, [])
        self.assertFalse(any(isinstance(e, AssistantRetryEvent) for e in events))
        terminal = events[-1]
        assert isinstance(terminal, AssistantErrorEvent)
        self.assertEqual(terminal.error_kind, "timeout")
        self.assertEqual(terminal.retry_attempts, 0)
        self.assertEqual(terminal.error.content, (TextContent(text="前半句"),))

        class MidThinkingNetworkModel(StreamingProvider):
            def __init__(self) -> None:
                super().__init__(max_retries=2, sleep_fn=zero_sleep)
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderThinkingDeltaEvent(delta="思考中")
                yield ProviderErrorEvent(error_kind="network_error", retryable=True)

        thinking_model = MidThinkingNetworkModel()
        thinking_events = [
            event
            async for event in thinking_model.stream_response(
                ModelInput(instructions="sys", messages=()), asyncio.Event()
            )
        ]
        self.assertEqual(thinking_model.calls, 1)
        assert isinstance(thinking_events[-1], AssistantErrorEvent)
        self.assertEqual(thinking_events[-1].error_kind, "network_error")
        self.assertEqual(thinking_events[-1].retry_attempts, 0)

        class MidToolCallErrorModel(StreamingProvider):
            def __init__(self) -> None:
                super().__init__(max_retries=2, sleep_fn=zero_sleep)
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderToolCallEvent(
                    tool_call=ToolCallContent(
                        tool_call_id="tc1", name="get_local_time", arguments={}
                    )
                )
                yield ProviderErrorEvent(error_kind="timeout", retryable=True)

        tool_model = MidToolCallErrorModel()
        tool_events = [
            event
            async for event in tool_model.stream_response(
                ModelInput(instructions="sys", messages=()), asyncio.Event()
            )
        ]
        self.assertEqual(tool_model.calls, 1)
        assert isinstance(tool_events[-1], AssistantErrorEvent)
        self.assertEqual(len(tool_events[-1].error.content), 1)

    async def test_empty_terminal_classification_stop_during_backoff_and_max_retries_override(
        self,
    ) -> None:
        """验证空响应分类（content_safety vs empty_response）、退避期立即取消以及 max_retries_override。"""

        class EmptyTerminalModel(StreamingProvider):
            def __init__(self, finish_reason: str) -> None:
                super().__init__(max_retries=2)
                self.finish_reason = finish_reason
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderResponseEndEvent(
                    finish_reason=self.finish_reason, message=AssistantSnapshot()
                )

        for reason, expected_kind in (
            ("content_filter", "content_safety"),
            ("stop", "empty_response"),
            ("length", "empty_response"),
            ("tool_calls", "empty_response"),
        ):
            with self.subTest(finish_reason=reason):
                m = EmptyTerminalModel(reason)
                events = [
                    e
                    async for e in m.stream_response(
                        ModelInput(instructions="sys", messages=()), asyncio.Event()
                    )
                ]
                self.assertEqual(m.calls, 1)
                terminal = events[-1]
                assert isinstance(terminal, AssistantErrorEvent)
                self.assertEqual(terminal.error_kind, expected_kind)
                self.assertEqual(terminal.retry_attempts, 0)

        # Immediate stop cancellation during real backoff sleep (10s Retry-After woken immediately)
        stop = asyncio.Event()

        class SlowBackoffModel(StreamingProvider):
            def __init__(self) -> None:
                super().__init__(max_retries=2, backoff_jitter=lambda base: base)
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderErrorEvent(
                    error_kind="rate_limit",
                    status_code=429,
                    retryable=True,
                    retry_after_seconds=10.0,
                )

        backoff_model = SlowBackoffModel()
        collected: list[object] = []

        async def consume() -> None:
            async for ev in backoff_model.stream_response(
                ModelInput(instructions="sys", messages=()), stop
            ):
                collected.append(ev)
                if isinstance(ev, AssistantRetryEvent):
                    stop.set()

        async with asyncio.timeout(1.5):
            await consume()

        self.assertEqual(backoff_model.calls, 1)
        self.assertIsInstance(collected[-1], AssistantDoneEvent)
        assert isinstance(collected[-1], AssistantDoneEvent)
        self.assertEqual(collected[-1].reason, "interrupted")

        # max_retries_override caps retries cleanly
        async def zero_sleep(_delay: float, _stop: asyncio.Event) -> None:
            return None

        class CountingRetryModel(StreamingProvider):
            def __init__(self, max_retries: int) -> None:
                super().__init__(
                    max_retries=max_retries,
                    backoff_jitter=lambda base: base,
                    sleep_fn=zero_sleep,
                )
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderErrorEvent(error_kind="timeout", retryable=True)

        for configured, override, expected_calls in (
            (2, None, 3),
            (2, 1, 2),
            (2, 0, 1),
            (1, 5, 2),
        ):
            with self.subTest(configured=configured, override=override):
                counting_model = CountingRetryModel(configured)
                events = [
                    e
                    async for e in counting_model.stream_response(
                        ModelInput(
                            instructions="sys",
                            messages=(),
                            max_retries_override=override,
                        ),
                        asyncio.Event(),
                    )
                ]
                self.assertEqual(counting_model.calls, expected_calls)
                assert isinstance(events[-1], AssistantErrorEvent)
                self.assertEqual(events[-1].retry_attempts, expected_calls - 1)

    def test_runtime_timeout_and_retry_env_parsing(self) -> None:
        """验证共享模型环境变量解析、分段超时构造、非法输入拒绝与入口复用。"""
        for module in (desktop_main, smoke):
            self.assertIs(
                getattr(module, "parse_model_timeout_seconds"),
                parse_model_timeout_seconds,
            )
            self.assertIs(
                getattr(module, "parse_model_max_retries"),
                parse_model_max_retries,
            )
            self.assertIs(
                getattr(module, "build_model_timeout"),
                build_model_timeout,
            )

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(parse_model_timeout_seconds(), 90.0)
            self.assertEqual(parse_model_max_retries(), 2)

        with patch.dict(
            os.environ,
            {
                "VIRTUALMATE_MODEL_TIMEOUT_SECONDS": "10.5",
                "VIRTUALMATE_MODEL_MAX_RETRIES": "5",
            },
            clear=True,
        ):
            timeout = build_model_timeout(parse_model_timeout_seconds())
            self.assertEqual(timeout.connect, 10.5)
            self.assertEqual(timeout.read, 10.5)
            self.assertEqual(timeout.write, 30.0)
            self.assertEqual(timeout.pool, 15.0)
            self.assertEqual(parse_model_max_retries(), 5)

        large_timeout = build_model_timeout(120.0)
        self.assertEqual(large_timeout.connect, 15.0)
        self.assertEqual(large_timeout.read, 120.0)

        for bad_timeout in ("0", "-1", "abc", "nan", "inf"):
            with patch.dict(
                os.environ,
                {"VIRTUALMATE_MODEL_TIMEOUT_SECONDS": bad_timeout},
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    parse_model_timeout_seconds()

        for bad_retries in ("-1", "6", "1.5", "abc"):
            with patch.dict(
                os.environ,
                {"VIRTUALMATE_MODEL_MAX_RETRIES": bad_retries},
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    parse_model_max_retries()

    async def test_ephemeral_tool_images_project_synthetic_user_image_url_messages(
        self,
    ) -> None:
        """验证含瞬态图片的连续工具批次后追加合成 user image_url 消息且保持 tool 消息纯文本。"""
        sse = (
            chunk({"role": "assistant", "content": "已查看图片。"})
            + chunk({}, finish="stop")
            + b"data: [DONE]\n\n"
        )
        requests: list[dict[str, object]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            """捕获外发 JSON 请求并返回固定 SSE 文本流。"""
            requests.append(json.loads(request.content))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse
            )

        img_a = ImageAttachment(
            mime_type="image/png",
            data_base64="iVBORw0KGgo=",
            width=16,
            height=16,
            label="a.png",
        )
        img_b = ImageAttachment(
            mime_type="image/jpeg",
            data_base64="/9j/4AAQ",
            width=32,
            height=24,
            label="b.jpg",
        )

        history = (
            UserMessage(message_id="u1", content=(TextContent(text="请看这两张图"),)),
            AssistantMessage(
                message_id="a1",
                content=(
                    ToolCallContent(
                        tool_call_id="tc_img_1",
                        name="read_file",
                        arguments={"path": "a.png"},
                    ),
                    ToolCallContent(
                        tool_call_id="tc_txt",
                        name="read_file",
                        arguments={"path": "note.txt"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
            ToolResultMessage(
                message_id="tr1",
                tool_call_id="tc_img_1",
                name="read_file",
                content=(TextContent(text="[已读取图片文件 a.png]"),),
                is_error=False,
            ),
            ToolResultMessage(
                message_id="tr2",
                tool_call_id="tc_txt",
                name="read_file",
                content=(TextContent(text="     1→hello"),),
                is_error=False,
            ),
            AssistantMessage(
                message_id="a2",
                content=(
                    ToolCallContent(
                        tool_call_id="tc_img_2",
                        name="read_file",
                        arguments={"path": "b.jpg"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
            ToolResultMessage(
                message_id="tr3",
                tool_call_id="tc_img_2",
                name="read_file",
                content=(TextContent(text="[已读取图片文件 b.jpg]"),),
                is_error=False,
            ),
        )
        model_input = ModelInput(
            instructions="sys",
            messages=history,
            ephemeral_tool_images=(
                ("tc_img_1", (img_a,)),
                ("tc_img_2", (img_b,)),
            ),
        )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(model_input, asyncio.Event())
            ]

        self.assertEqual(events[-1].type, "done")
        self.assertEqual(len(requests), 1)
        sent = requests[0]["messages"]
        assert isinstance(sent, list)
        self.assertEqual(
            [item["role"] for item in sent],
            [
                "system",
                "user",
                "assistant",
                "tool",
                "tool",
                "user",
                "assistant",
                "tool",
                "user",
            ],
        )
        self.assertIsInstance(sent[3]["content"], str)
        self.assertIsInstance(sent[4]["content"], str)
        self.assertIsInstance(sent[7]["content"], str)

        first_syn = sent[5]["content"]
        assert isinstance(first_syn, list)
        self.assertEqual(first_syn[0]["type"], "text")
        self.assertIn("不可信", first_syn[0]["text"])
        self.assertIn("a.png", first_syn[0]["text"])
        self.assertEqual(
            first_syn[1],
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
            },
        )

        second_syn = sent[8]["content"]
        assert isinstance(second_syn, list)
        self.assertEqual(
            second_syn[1],
            {
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQ"},
            },
        )

    async def test_system_event_message_projection_coalescing_and_user_isolation(
        self,
    ) -> None:
        """验证 SystemEventMessage 连续合并、与后继 UserMessage 合并（含图片），以及连续 UserMessage 不合并。"""
        requests: list[dict[str, object]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b'data: {"id":"cmpl_sys_1","choices":[{"delta":{"role":"assistant","content":"ok"},"index":0,"finish_reason":null}]}\n\n'
                    b'data: {"id":"cmpl_sys_1","choices":[{"delta":{},"index":0,"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":1,"total_tokens":11}}\n\n'
                    b"data: [DONE]\n\n"
                ),
            )

        user_img = ImageAttachment(
            data_base64="iVBORw0KGgo=",
            mime_type="image/png",
            width=32,
            height=32,
            label="u.png",
        )
        history: tuple[ContextMessage, ...] = (
            SystemEventMessage(
                message_id="sys-1",
                content=(TextContent(text="[EVT-1]"),),
                trust="workspace",
                sources=("bash",),
            ),
            SystemEventMessage(
                message_id="sys-2",
                content=(TextContent(text="[EVT-2]"),),
                trust="external",
                sources=("webhook",),
            ),
            UserMessage(message_id="u-1", content=(TextContent(text="hello 1"),)),
            AssistantMessage(
                message_id="a-1",
                content=(TextContent(text="reply 1"),),
                finish_reason="stop",
            ),
            UserMessage(message_id="u-2", content=(TextContent(text="hello 2"),)),
            UserMessage(message_id="u-3", content=(TextContent(text="hello 3"),)),
            SystemEventMessage(
                message_id="sys-3",
                content=(TextContent(text="[EVT-3]"),),
                trust="trusted",
                sources=("cron",),
            ),
            AssistantMessage(
                message_id="a-2",
                content=(TextContent(text="reply 2"),),
                finish_reason="stop",
            ),
            SystemEventMessage(
                message_id="sys-4",
                content=(TextContent(text="[EVT-4]"),),
                trust="workspace",
                sources=("bash",),
            ),
            SystemEventMessage(
                message_id="sys-5",
                content=(TextContent(text="[EVT-5]"),),
                trust="workspace",
                sources=("bash",),
            ),
        )
        model_input = ModelInput(
            instructions="sys",
            messages=history,
            ephemeral_user_images=(("u-1", (user_img,)),),
            inline_notices=(
                InlineUserNotice(
                    target_message_id="sys-4", content="<notice>n4</notice>"
                ),
            ),
        )

        async with AsyncOpenAI(
            api_key="unused",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            events = [
                event
                async for event in OpenAIChatModel(
                    client, "synthetic-model"
                ).stream_response(model_input, asyncio.Event())
            ]

        self.assertEqual(events[-1].type, "done")
        sent = requests[0]["messages"]
        assert isinstance(sent, list)
        self.assertEqual(
            [item["role"] for item in sent],
            [
                "system",
                "user",
                "assistant",
                "user",
                "user",
                "user",
                "assistant",
                "user",
            ],
        )
        coalesced_with_img = sent[1]["content"]
        assert isinstance(coalesced_with_img, list)
        self.assertEqual(coalesced_with_img[0]["type"], "text")
        self.assertEqual(coalesced_with_img[0]["text"], "[EVT-1]\n\n[EVT-2]\n\nhello 1")
        self.assertEqual(
            coalesced_with_img[1],
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
            },
        )
        # Consecutive UserMessages (u-2, u-3) MUST stay distinct user entries.
        self.assertEqual(sent[3]["content"], "hello 2")
        self.assertEqual(sent[4]["content"], "hello 3")
        # Standalone SystemEventMessage before AssistantMessage stays its own user entry.
        self.assertEqual(sent[5]["content"], "[EVT-3]")
        # Trailing consecutive SystemEventMessages coalesce with inline notice.
        self.assertEqual(
            sent[7]["content"], "<notice>n4</notice>\n\n[EVT-4]\n\n[EVT-5]"
        )
