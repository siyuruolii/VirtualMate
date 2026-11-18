import json
import unittest
from dataclasses import asdict

from virtualmate.agent import (
    Memory,
    Message,
    ModelInput,
    ModelReply,
    RunTrace,
    run_turn,
)


class RecordingModel:
    def __init__(self) -> None:
        self.requests: list[ModelInput] = []

    def reply(self, request: ModelInput) -> ModelReply:
        self.requests.append(request)
        return ModelReply("先喝口水，再慢慢说。", "fixture-model", 20, 9)


class HarnessTest(unittest.TestCase):
    def test_injects_only_supplied_memories_and_traces_identifiers(self) -> None:
        model = RecordingModel()
        traces: list[RunTrace] = []
        run_turn(
            "温和地回答",
            (Message("m1", "user", "推荐一种饮品"),),
            memories=(Memory("coffee", "我喜欢无糖咖啡"),),
            model=model,
            record_trace=traces.append,
        )
        run_turn(
            "直率地回答",
            (Message("m2", "user", "推荐一种饮品"),),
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
            def reply(self, request: ModelInput) -> ModelReply:
                raise RuntimeError("private provider response")

        traces: list[RunTrace] = []
        with self.assertRaisesRegex(RuntimeError, "private provider response"):
            run_turn(
                "private role",
                (Message("m1", "user", "private message"),),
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
            (Message("m1", "user", "我今天有点累。"),),
            model=model,
            record_trace=traces.append,
        )
        run_turn(
            "你是一位直率的角色。",
            (Message("m2", "user", "你好。"),),
            model=model,
            record_trace=traces.append,
        )

        self.assertEqual(reply.text, "先喝口水，再慢慢说。")
        self.assertEqual(model.requests[0].instructions, "用温和简短的中文回复。")
        self.assertEqual(
            model.requests[0].messages, (Message("m1", "user", "我今天有点累。"),)
        )
        self.assertEqual(model.requests[1].messages, (Message("m2", "user", "你好。"),))
        self.assertNotEqual(traces[0].run_id, traces[1].run_id)
        self.assertEqual(traces[0].message_ids, ("m1",))
        self.assertEqual(
            [(s.name, s.status) for s in traces[0].stages],
            [("context", "ok"), ("model", "ok")],
        )
        self.assertTrue(all(stage.elapsed_ms >= 0 for stage in traces[0].stages))
        self.assertEqual((traces[0].input_tokens, traces[0].output_tokens), (20, 9))
        raw_trace = json.dumps(asdict(traces[0]), ensure_ascii=False)
        for text in ("温和简短", "我今天有点累", reply.text):
            self.assertNotIn(text, raw_trace)
