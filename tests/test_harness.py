import json
import unittest
from dataclasses import asdict

from virtualmate.agent import (
    Memory,
    ModelInput,
    RunTrace,
    run_turn,
)
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_text,
)


class RecordingModel:
    def __init__(self) -> None:
        self.requests: list[ModelInput] = []

    def reply(self, request: ModelInput) -> AssistantMessage:
        self.requests.append(request)
        return AssistantMessage(
            message_id="reply",
            content=(TextContent(text="先喝口水，再慢慢说。"),),
            model="fixture-model",
            usage=Usage(input_tokens=20, output_tokens=9),
            finish_reason="stop",
        )


class HarnessTest(unittest.TestCase):
    def test_injects_only_supplied_memories_and_traces_identifiers(self) -> None:
        model = RecordingModel()
        traces: list[RunTrace] = []
        run_turn(
            "温和地回答",
            (
                UserMessage(
                    message_id="m1", content=(TextContent(text="推荐一种饮品"),)
                ),
            ),
            memories=(Memory("coffee", "我喜欢无糖咖啡"),),
            model=model,
            record_trace=traces.append,
        )
        run_turn(
            "直率地回答",
            (
                UserMessage(
                    message_id="m2", content=(TextContent(text="推荐一种饮品"),)
                ),
            ),
            model=model,
            record_trace=traces.append,
        )
        self.assertIn("温和地回答", model.requests[0].instructions)
        self.assertIn("我喜欢无糖咖啡", model.requests[0].instructions)
        self.assertEqual(model.requests[1].instructions, "直率地回答")
        self.assertEqual(traces[0].memory_ids, ("coffee",))
        self.assertEqual(traces[1].memory_ids, ())
        self.assertNotIn(
            "我喜欢无糖咖啡", json.dumps(asdict(traces[0]), ensure_ascii=False)
        )

    def test_model_failure_emits_safe_error_trace_and_propagates(self) -> None:
        class FailingModel:
            def reply(self, request: ModelInput) -> AssistantMessage:
                raise RuntimeError("private provider response")

        traces: list[RunTrace] = []
        with self.assertRaisesRegex(RuntimeError, "private provider response"):
            run_turn(
                "private role",
                (
                    UserMessage(
                        message_id="m1", content=(TextContent(text="private message"),)
                    ),
                ),
                model=FailingModel(),
                record_trace=traces.append,
            )
        self.assertEqual(traces[0].stages[-1].status, "error")
        self.assertIsNone(traces[0].input_tokens)
        self.assertNotIn("private", json.dumps(asdict(traces[0])))

    def test_runs_with_current_context_and_emits_metadata_only_trace(self) -> None:
        model = RecordingModel()
        traces: list[RunTrace] = []
        reply = run_turn(
            "用温和简短的中文回复。",
            (
                UserMessage(
                    message_id="m1", content=(TextContent(text="我今天有点累。"),)
                ),
            ),
            model=model,
            record_trace=traces.append,
        )
        run_turn(
            "你是一位直率的角色。",
            (UserMessage(message_id="m2", content=(TextContent(text="你好。"),)),),
            model=model,
            record_trace=traces.append,
        )

        self.assertEqual(message_text(reply), "先喝口水，再慢慢说。")
        self.assertEqual(model.requests[0].instructions, "用温和简短的中文回复。")
        self.assertEqual(
            model.requests[0].messages,
            (
                UserMessage(
                    message_id="m1", content=(TextContent(text="我今天有点累。"),)
                ),
            ),
        )
        self.assertEqual(
            model.requests[1].messages,
            (UserMessage(message_id="m2", content=(TextContent(text="你好。"),)),),
        )
        self.assertNotEqual(traces[0].run_id, traces[1].run_id)
        self.assertEqual(traces[0].message_ids, ("m1",))
        self.assertEqual(
            [(s.name, s.status) for s in traces[0].stages],
            [("context", "ok"), ("model", "ok")],
        )
        self.assertTrue(all(stage.elapsed_ms >= 0 for stage in traces[0].stages))
        self.assertEqual((traces[0].input_tokens, traces[0].output_tokens), (20, 9))
        raw_trace = json.dumps(asdict(traces[0]), ensure_ascii=False)
        for text in ("温和简短", "我今天有点累", message_text(reply)):
            self.assertNotIn(text, raw_trace)

    def test_preserves_ordered_blocks_and_tool_association_in_model_context(
        self,
    ) -> None:
        model = RecordingModel()
        call = ToolCallContent(
            tool_call_id="call-1", name="lookup", arguments={"key": "value"}
        )
        messages = (
            UserMessage(message_id="user-1", content=(TextContent(text="  lookup  "),)),
            AssistantMessage(
                message_id="assistant-1",
                content=(TextContent(text="Checking "), call, TextContent(text="now.")),
                finish_reason="tool_calls",
            ),
            ToolResultMessage(
                message_id="result-1",
                tool_call_id="call-1",
                name="lookup",
                content=(TextContent(text="  failed\n"),),
                is_error=True,
            ),
        )
        traces: list[RunTrace] = []
        reply = run_turn("SOUL", messages, model=model, record_trace=traces.append)
        self.assertEqual(model.requests[0].messages, messages)
        self.assertEqual(message_text(messages[-1]), "  failed\n")
        self.assertEqual(traces[0].message_ids, ("user-1", "assistant-1", "result-1"))
        self.assertEqual(reply.finish_reason, "stop")
        self.assertEqual(reply.message_id, "reply")
