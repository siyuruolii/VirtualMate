import asyncio
import json
import unittest
from collections.abc import AsyncIterator

import httpx
from openai import AsyncOpenAI

from virtualmate.adapters.openai_chat import OpenAIChatModel, _classify_provider_error
from virtualmate.adapters.provider import InlineUserNotice, ModelInput
from virtualmate.agent import (
    AgentEndEvent,
    MessageEndEvent,
    MessageUpdateEvent,
    RoleProfile,
    local_time_tool,
    run_turn,
)
from virtualmate.agent.provider_events import AssistantErrorEvent, TextDeltaEvent
from virtualmate.desktop.fixture import FixtureModel
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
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
        """验证 400/413 上下文超限错误映射为 context_overflow，401/403/429 与普通 400 保持 provider_error。"""
        scenarios: tuple[tuple[str, int, dict[str, object], str], ...] = (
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
                "provider_error",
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
                "provider_error",
            ),
            (
                "forbidden_403",
                403,
                {"error": {"message": "context length exceeded spoofed in 403"}},
                "provider_error",
            ),
            (
                "rate_limit_429",
                429,
                {
                    "error": {
                        "message": "Rate limit reached; too many tokens per minute."
                    }
                },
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
                            client, "synthetic-model"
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
