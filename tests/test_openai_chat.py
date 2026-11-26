import asyncio
import json
import unittest
from collections.abc import AsyncIterator

import httpx
from openai import AsyncOpenAI

from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.agent import (
    AgentEndEvent,
    MessageEndEvent,
    MessageUpdateEvent,
    RoleProfile,
    local_time_tool,
    run_turn,
)
from virtualmate.agent.provider_events import TextDeltaEvent
from virtualmate.messages import AssistantMessage, message_text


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
                            record_trace=lambda _: None,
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
                    messages[2]["content"] == "工具参数无效。", arguments == "{"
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
                    record_trace=lambda _: None,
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
            (message.usage.input_tokens, message.usage.output_tokens), (12, 6)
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
                    record_trace=lambda _: None,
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
