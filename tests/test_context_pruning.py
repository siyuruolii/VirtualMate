"""验证中文/混合 token 估算、usage 锚定与历史工具结果水位线裁剪。"""

import unittest

from virtualmate.agent import resolve_model_context_window
from virtualmate.agent.context import (
    DEFAULT_MODEL_CONTEXT_WINDOW,
    ToolResultPruningPolicy,
    estimate_message_chars,
    estimate_message_token_units,
    estimate_text_tokens,
    format_pruned_tool_result,
    prune_historical_tool_results,
    text_token_units,
    tokens_from_units,
)
from virtualmate.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_text,
)


def _tool_turn(
    turn_id: str,
    *,
    user_text: str = "请帮我查一下",
    tool_name: str = "read_file",
    tool_text: str,
    is_error: bool = False,
    metadata: dict[str, object] | None = None,
    usage: Usage | None = None,
    reply_text: str = "好的，我看到了。",
) -> tuple[UserMessage, AssistantMessage, ToolResultMessage, AssistantMessage]:
    """构造一轮包含工具调用与结果的历史消息四元组。"""
    call_id = f"call-{turn_id}"
    return (
        UserMessage(
            message_id=f"u-{turn_id}",
            content=(TextContent(text=user_text),),
        ),
        AssistantMessage(
            message_id=f"a-call-{turn_id}",
            content=(
                ToolCallContent(
                    tool_call_id=call_id,
                    name=tool_name,
                    arguments={"path": f"src/{turn_id}.py"},
                ),
            ),
            finish_reason="tool_calls",
        ),
        ToolResultMessage(
            message_id=f"t-{turn_id}",
            tool_call_id=call_id,
            name=tool_name,
            content=(TextContent(text=tool_text),),
            is_error=is_error,
            metadata=metadata or {},  # type: ignore[arg-type]
        ),
        AssistantMessage(
            message_id=f"a-reply-{turn_id}",
            content=(TextContent(text=reply_text),),
            usage=usage,
            finish_reason="stop",
        ),
    )


class TokenEstimationTest(unittest.TestCase):
    def test_ascii_cjk_and_mixed_text_token_units(self) -> None:
        self.assertEqual(text_token_units(""), 0)
        self.assertEqual(text_token_units("abcd"), 4)
        self.assertEqual(text_token_units("你好世界"), 16)
        self.assertEqual(text_token_units("hi你好!"), 3 + 8)
        self.assertEqual(text_token_units("a😀"), 1 + 4)

        self.assertEqual(tokens_from_units(-4), 0)
        self.assertEqual(tokens_from_units(0), 0)
        self.assertEqual(tokens_from_units(1), 1)
        self.assertEqual(tokens_from_units(4), 1)
        self.assertEqual(tokens_from_units(5), 2)

        self.assertEqual(estimate_text_tokens(""), 0)
        self.assertEqual(estimate_text_tokens("abcd"), 1)
        self.assertEqual(estimate_text_tokens("abcde"), 2)
        self.assertEqual(estimate_text_tokens("你好世界"), 4)
        self.assertEqual(estimate_text_tokens("hi你好!"), 3)

    def test_message_chars_and_token_units_cover_text_and_tool_calls(self) -> None:
        assistant = AssistantMessage(
            message_id="a1",
            content=(
                TextContent(text="查看"),
                ToolCallContent(
                    tool_call_id="c1",
                    name="read_file",
                    arguments={"path": "笔记.md"},
                ),
            ),
            finish_reason="tool_calls",
        )
        args_json = '{"path": "笔记.md"}'
        self.assertEqual(
            estimate_message_chars(assistant),
            len("查看") + len("read_file") + len(args_json),
        )
        self.assertEqual(
            estimate_message_token_units(assistant),
            text_token_units("查看")
            + text_token_units("read_file")
            + text_token_units(args_json),
        )


class PruningPolicyAndFormatTest(unittest.TestCase):
    def test_policy_validates_watermarks_and_min_chars(self) -> None:
        default = ToolResultPruningPolicy()
        self.assertEqual(
            (
                default.high_watermark_tokens,
                default.low_watermark_tokens,
                default.min_result_chars,
            ),
            (32_000, 19_200, 500),
        )
        ToolResultPruningPolicy(
            high_watermark_tokens=100, low_watermark_tokens=0, min_result_chars=0
        )
        ToolResultPruningPolicy(
            high_watermark_tokens=100, low_watermark_tokens=100, min_result_chars=10
        )

        with self.assertRaises(ValueError):
            ToolResultPruningPolicy(high_watermark_tokens=0, low_watermark_tokens=0)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy(high_watermark_tokens=-1, low_watermark_tokens=0)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy(high_watermark_tokens=100, low_watermark_tokens=-1)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy(high_watermark_tokens=100, low_watermark_tokens=101)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy(
                high_watermark_tokens=100, low_watermark_tokens=50, min_result_chars=-1
            )

    def test_resolve_model_context_window_and_policy_factories(self) -> None:
        self.assertEqual(DEFAULT_MODEL_CONTEXT_WINDOW, 64_000)

        cases = (
            (None, 64_000),
            ("", 64_000),
            ("   ", 64_000),
            ("fixture", 64_000),
            ("  FIXTURE  ", 64_000),
            ("unknown-model-v1", 64_000),
            ("provider/", 64_000),
            ("gpt-4", 32_000),
            ("openai/gpt-4-0613", 32_000),
            ("gpt-4o", 128_000),
            ("openai/GPT-4o-mini", 128_000),
            ("gpt-4-turbo-preview", 128_000),
            ("deepseek-chat", 128_000),
            ("openrouter/deepseek/deepseek-reasoner", 128_000),
            ("o1-preview", 128_000),
            ("o3-mini", 128_000),
            ("o4-mini", 128_000),
            ("qwen2.5-72b-instruct", 128_000),
            ("claude-3-7-sonnet", 200_000),
            ("anthropic/claude-sonnet-4-5", 200_000),
            ("gpt-4.1-mini", 1_000_000),
            ("gpt-5", 1_000_000),
            ("google/gemini-2.5-pro", 1_000_000),
        )
        for model_name, expected_window in cases:
            with self.subTest(model_name=model_name):
                self.assertEqual(
                    resolve_model_context_window(model_name), expected_window
                )

        # for_context_window scaling and 1M cap
        self.assertEqual(
            ToolResultPruningPolicy.for_context_window(32_000),
            ToolResultPruningPolicy(
                high_watermark_tokens=16_000,
                low_watermark_tokens=9_600,
                min_result_chars=500,
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_context_window(64_000),
            ToolResultPruningPolicy(
                high_watermark_tokens=32_000,
                low_watermark_tokens=19_200,
                min_result_chars=500,
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_context_window(128_000),
            ToolResultPruningPolicy(
                high_watermark_tokens=64_000,
                low_watermark_tokens=38_400,
                min_result_chars=500,
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_context_window(200_000),
            ToolResultPruningPolicy(
                high_watermark_tokens=100_000,
                low_watermark_tokens=60_000,
                min_result_chars=500,
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_context_window(1_000_000),
            ToolResultPruningPolicy(
                high_watermark_tokens=128_000,
                low_watermark_tokens=76_800,
                min_result_chars=500,
            ),
        )

        # for_model resolution and explicit context_window_tokens override
        self.assertEqual(
            ToolResultPruningPolicy.for_model("gpt-4"),
            ToolResultPruningPolicy(
                high_watermark_tokens=16_000, low_watermark_tokens=9_600
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_model(None),
            ToolResultPruningPolicy(
                high_watermark_tokens=32_000, low_watermark_tokens=19_200
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_model("deepseek-chat"),
            ToolResultPruningPolicy(
                high_watermark_tokens=64_000, low_watermark_tokens=38_400
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_model("openai/gpt-4o"),
            ToolResultPruningPolicy(
                high_watermark_tokens=64_000, low_watermark_tokens=38_400
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_model("claude-3-7-sonnet"),
            ToolResultPruningPolicy(
                high_watermark_tokens=100_000, low_watermark_tokens=60_000
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_model("gemini-2.5-pro"),
            ToolResultPruningPolicy(
                high_watermark_tokens=128_000, low_watermark_tokens=76_800
            ),
        )
        self.assertEqual(
            ToolResultPruningPolicy.for_model(
                "gemini-2.5-pro",
                context_window_tokens=40_000,
                min_result_chars=250,
            ),
            ToolResultPruningPolicy(
                high_watermark_tokens=20_000,
                low_watermark_tokens=12_000,
                min_result_chars=250,
            ),
        )

        # Invalid arguments
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(0)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(-100)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(64_000, low_ratio=0.0)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(
                64_000, high_ratio=0.30, low_ratio=0.50
            )
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(64_000, high_ratio=1.1)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(
                64_000, max_high_watermark_tokens=0
            )
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_context_window(64_000, min_result_chars=-1)
        with self.assertRaises(ValueError):
            ToolResultPruningPolicy.for_model("gpt-4o", context_window_tokens=0)

    def test_format_pruned_tool_result_omits_empty_metadata_and_uses_allowlist(
        self,
    ) -> None:
        plain = ToolResultMessage(
            message_id="t1",
            tool_call_id="c1",
            name="read_file",
            content=(TextContent(text="SECRET_BODY " * 60),),
            is_error=False,
        )
        formatted_plain = format_pruned_tool_result(plain)
        self.assertEqual(
            formatted_plain,
            f"[历史工具输出已省略 | tool=read_file | status=ok | original_chars={len('SECRET_BODY ' * 60)} | 如需核对细节可重新调用工具]",
        )
        self.assertNotIn("| |", formatted_plain)
        self.assertNotIn("SECRET_BODY", formatted_plain)

        rich = ToolResultMessage(
            message_id="t2",
            tool_call_id="c2",
            name="exec",
            content=(TextContent(text="X" * 800),),
            is_error=True,
            metadata={
                "replacements": 3,
                "characters": 800,
                "error_type": "tool_error",
                "cleanup_timed_out": True,
                "truncated": True,
                "termination": "timeout",
                "exit_code": 124,
                "next_offset": 4096,
                "path": "src/app.py",
                "secret": "do-not-leak",
                "ignored_nested": {"a": 1},
            },
        )
        self.assertEqual(
            format_pruned_tool_result(rich),
            "[历史工具输出已省略 | tool=exec | status=error"
            " | path=src/app.py | next_offset=4096 | exit_code=124"
            " | termination=timeout | truncated=true | cleanup_timed_out=true"
            " | error_type=tool_error | characters=800 | replacements=3"
            " | original_chars=800 | 如需核对细节可重新调用工具]",
        )

        # Reject booleans for int fields, False for bool flags, and empty strings
        noisy = ToolResultMessage(
            message_id="t3",
            tool_call_id="c3",
            name="read_file",
            content=(TextContent(text="Y" * 600),),
            is_error=False,
            metadata={
                "path": "",
                "next_offset": True,
                "exit_code": False,
                "termination": "",
                "truncated": False,
                "cleanup_timed_out": False,
                "error_type": "",
                "characters": True,
                "replacements": False,
            },
        )
        self.assertEqual(
            format_pruned_tool_result(noisy),
            "[历史工具输出已省略 | tool=read_file | status=ok | original_chars=600 | 如需核对细节可重新调用工具]",
        )


class PruneHistoricalToolResultsTest(unittest.TestCase):
    def test_below_high_watermark_is_noop_and_keeps_inputs_unmutated(self) -> None:
        turn1 = _tool_turn("1", tool_text="a" * 1200)
        latest_user = UserMessage(
            message_id="u-now", content=(TextContent(text="继续"),)
        )
        messages: list[Message] = [*turn1, latest_user]
        snapshot = tuple(messages)

        result = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=2_000, low_watermark_tokens=1_000
            ),
        )
        self.assertEqual(result.messages, snapshot)
        self.assertEqual(result.already_pruned_count, 0)
        self.assertEqual(result.newly_pruned_ids, ())
        self.assertEqual(result.pruned_tool_result_count, 0)
        self.assertEqual(result.pruned_chars, 0)
        self.assertEqual(tuple(messages), snapshot)

    def test_above_watermark_prunes_oldest_first_until_low_watermark_only(self) -> None:
        # Each ASCII tool result of 4000 chars ~= 1000 tokens.
        turn1 = _tool_turn(
            "1", tool_text="A" * 4000, metadata={"path": "src/oldest.py"}
        )
        turn2 = _tool_turn(
            "2", tool_text="B" * 4000, metadata={"path": "src/middle.py"}
        )
        turn3 = _tool_turn(
            "3", tool_text="C" * 4000, metadata={"path": "src/newest.py"}
        )
        latest_user = UserMessage(
            message_id="u-4", content=(TextContent(text="总结一下"),)
        )
        messages: list[Message] = [*turn1, *turn2, *turn3, latest_user]
        orig_t1_text = message_text(turn1[2])

        # Total estimated tokens ~ 3100. High=3000, Low=1500 -> should prune t-1 and t-2, keep t-3.
        result = prune_historical_tool_results(
            messages,
            base_token_units=400,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=3000,
                low_watermark_tokens=1500,
                min_result_chars=500,
            ),
        )
        self.assertEqual(result.newly_pruned_ids, ("t-1", "t-2"))
        self.assertEqual(result.already_pruned_count, 0)
        self.assertEqual(result.pruned_tool_result_count, 2)
        self.assertGreater(result.pruned_chars, 7000)

        by_id = {m.message_id: m for m in result.messages}
        self.assertIn("path=src/oldest.py", message_text(by_id["t-1"]))
        self.assertIn("path=src/middle.py", message_text(by_id["t-2"]))
        self.assertEqual(message_text(by_id["t-3"]), "C" * 4000)
        # Input message object must remain untouched
        self.assertEqual(message_text(turn1[2]), orig_t1_text)

    def test_hysteresis_replay_prevents_re_pruning_inside_band(self) -> None:
        # Two 4000-char (~1000-token) historical tool results + 1600 base units (400 tokens)
        turn1 = _tool_turn("1", tool_text="A" * 4000, metadata={"path": "src/one.py"})
        turn2 = _tool_turn("2", tool_text="B" * 4000, metadata={"path": "src/two.py"})
        latest_user = UserMessage(
            message_id="u-3", content=(TextContent(text="下一轮"),)
        )
        messages: tuple[Message, ...] = (*turn1, *turn2, latest_user)
        policy = ToolResultPruningPolicy(
            high_watermark_tokens=2200,
            low_watermark_tokens=1600,
            min_result_chars=500,
        )

        # Turn 1: ~2450 tokens >= 2200 -> prunes t-1, dropping to ~1550 <= 1600.
        first = prune_historical_tool_results(
            messages, base_token_units=1600, policy=policy
        )
        self.assertEqual(first.newly_pruned_ids, ("t-1",))
        self.assertEqual(first.pruned_tool_result_count, 1)

        # Turn 2: add another small user message so effective tokens sit in the hysteresis
        # band (~1850, between low=1600 and high=2200). Replaying already_pruned_ids={"t-1"}
        # must keep t-1 pruned and NOT prune t-2.
        followup_messages = (
            *messages,
            AssistantMessage(
                message_id="a-3",
                content=(TextContent(text="收到" * 100),),
                finish_reason="stop",
            ),
            UserMessage(
                message_id="u-4",
                content=(TextContent(text="再问一句" * 50),),
            ),
        )
        second = prune_historical_tool_results(
            followup_messages,
            base_token_units=1600,
            already_pruned_ids=frozenset(first.newly_pruned_ids),
            policy=policy,
        )
        self.assertEqual(second.already_pruned_count, 1)
        self.assertEqual(second.newly_pruned_ids, ())
        self.assertEqual(second.pruned_tool_result_count, 1)
        by_id = {m.message_id: m for m in second.messages}
        self.assertIn("历史工具输出已省略", message_text(by_id["t-1"]))
        self.assertEqual(message_text(by_id["t-2"]), "B" * 4000)

        # Monotonicity: even if base_token_units drops to 0, already_pruned_ids stays pruned
        shrunk = prune_historical_tool_results(
            messages,
            base_token_units=0,
            already_pruned_ids=frozenset(first.newly_pruned_ids),
            policy=policy,
        )
        self.assertEqual(shrunk.already_pruned_count, 1)
        self.assertEqual(shrunk.newly_pruned_ids, ())
        self.assertIn(
            "历史工具输出已省略",
            message_text(next(m for m in shrunk.messages if m.message_id == "t-1")),
        )

    def test_usage_anchoring_and_sanity_fallback(self) -> None:
        # Estimated tokens ~ 1100 (4000 ASCII chars + small overhead).
        # Case 1: Anchored usage is 2000 (within [0.35x, 3.0x] of ~1100) and above high=1800 -> triggers pruning!
        turn_high_anchor = _tool_turn(
            "1",
            tool_text="A" * 4000,
            usage=Usage(input_tokens=1900, output_tokens=100),
        )
        u_next = UserMessage(message_id="u-2", content=(TextContent(text="hi"),))
        res_triggered = prune_historical_tool_results(
            (*turn_high_anchor, u_next),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=1800, low_watermark_tokens=800
            ),
        )
        self.assertEqual(res_triggered.newly_pruned_ids, ("t-1",))

        # Case 2: Anchored usage is 700 (within [0.35x, 3.0x] of ~1100) and below high=900 -> does NOT trigger!
        turn_low_anchor = _tool_turn(
            "1",
            tool_text="A" * 4000,
            usage=Usage(input_tokens=650, output_tokens=50),
        )
        res_not_triggered = prune_historical_tool_results(
            (*turn_low_anchor, u_next),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=900, low_watermark_tokens=400
            ),
        )
        self.assertEqual(res_not_triggered.newly_pruned_ids, ())

        # Case 3: Bogus fixture usage=10 (far below 0.35x of ~1100) -> falls back to estimated ~1100 >= 900 -> triggers!
        turn_tiny_fixture = _tool_turn(
            "1",
            tool_text="A" * 4000,
            usage=Usage(input_tokens=10, output_tokens=5),
        )
        res_fallback_low = prune_historical_tool_results(
            (*turn_tiny_fixture, u_next),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=900, low_watermark_tokens=400
            ),
        )
        self.assertEqual(res_fallback_low.newly_pruned_ids, ("t-1",))

        # Case 4: Wildly inflated usage=50_000 (> 3.0x of ~1100) -> falls back to estimated ~1100 < 2000 -> no-op!
        turn_huge_usage = _tool_turn(
            "1",
            tool_text="A" * 4000,
            usage=Usage(input_tokens=50_000, output_tokens=500),
        )
        res_fallback_high = prune_historical_tool_results(
            (*turn_huge_usage, u_next),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=2000, low_watermark_tokens=800
            ),
        )
        self.assertEqual(res_fallback_high.newly_pruned_ids, ())

        # Case 5: input_tokens == 0 is ignored, falling back to earlier valid usage or estimate
        turn_zero_usage = _tool_turn(
            "1",
            tool_text="A" * 4000,
            usage=Usage(input_tokens=0, output_tokens=0),
        )
        res_zero = prune_historical_tool_results(
            (*turn_zero_usage, u_next),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=900, low_watermark_tokens=400
            ),
        )
        self.assertEqual(res_zero.newly_pruned_ids, ("t-1",))

    def test_protects_current_turn_continue_and_no_user_histories(self) -> None:
        # Simulate chat.continue: historical turn1 before latest UserMessage, plus active tool result AFTER latest UserMessage
        turn1 = _tool_turn("1", tool_text="A" * 3000)
        latest_user = UserMessage(
            message_id="u-current", content=(TextContent(text="继续分析"),)
        )
        current_call = AssistantMessage(
            message_id="a-current-call",
            content=(
                ToolCallContent(
                    tool_call_id="call-cur",
                    name="read_file",
                    arguments={"path": "src/current.py"},
                ),
            ),
            finish_reason="tool_calls",
        )
        current_result = ToolResultMessage(
            message_id="t-current",
            tool_call_id="call-cur",
            name="read_file",
            content=(TextContent(text="Z" * 5000),),
            is_error=False,
        )
        messages: tuple[Message, ...] = (
            *turn1,
            latest_user,
            current_call,
            current_result,
        )

        result = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=500, low_watermark_tokens=100
            ),
        )
        self.assertEqual(result.newly_pruned_ids, ("t-1",))
        by_id = {m.message_id: m for m in result.messages}
        self.assertEqual(message_text(by_id["t-current"]), "Z" * 5000)

        # No UserMessage at all -> protect everything
        no_user_messages: tuple[Message, ...] = (current_call, current_result)
        no_user_result = prune_historical_tool_results(
            no_user_messages,
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=100, low_watermark_tokens=50
            ),
        )
        self.assertEqual(no_user_result.newly_pruned_ids, ())
        self.assertEqual(no_user_result.messages, no_user_messages)

    def test_retains_short_results_and_preserves_error_tool_metadata(self) -> None:
        short_turn = _tool_turn("short", tool_text="S" * 500)
        error_turn = _tool_turn(
            "err",
            tool_name="exec",
            tool_text="Traceback: " + "E" * 1000,
            is_error=True,
            metadata={
                "exit_code": 2,
                "termination": "exited",
                "error_type": "tool_error",
                "secret_env": "should-never-appear",
            },
        )
        latest_user = UserMessage(
            message_id="u-last", content=(TextContent(text="怎么修？"),)
        )
        result = prune_historical_tool_results(
            (*short_turn, *error_turn, latest_user),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=300,
                low_watermark_tokens=100,
                min_result_chars=500,
            ),
        )
        self.assertEqual(result.newly_pruned_ids, ("t-err",))
        by_id = {m.message_id: m for m in result.messages}
        self.assertEqual(message_text(by_id["t-short"]), "S" * 500)

        pruned_err = by_id["t-err"]
        assert isinstance(pruned_err, ToolResultMessage)
        self.assertTrue(pruned_err.is_error)
        self.assertEqual(pruned_err.tool_call_id, "call-err")
        self.assertEqual(pruned_err.metadata["exit_code"], 2)
        err_text = message_text(pruned_err)
        self.assertIn("status=error", err_text)
        self.assertIn("exit_code=2", err_text)
        self.assertIn("termination=exited", err_text)
        self.assertIn("error_type=tool_error", err_text)
        self.assertNotIn("Traceback", err_text)
        self.assertNotIn("should-never-appear", err_text)

    def test_never_expands_short_output_even_when_min_result_chars_is_zero(
        self,
    ) -> None:
        tiny_turn = _tool_turn("tiny", tool_text="ok")
        latest_user = UserMessage(message_id="u-2", content=(TextContent(text="好"),))
        policy = ToolResultPruningPolicy(
            high_watermark_tokens=1, low_watermark_tokens=0, min_result_chars=0
        )
        result = prune_historical_tool_results(
            (*tiny_turn, latest_user),
            base_token_units=400,
            policy=policy,
        )
        self.assertEqual(result.newly_pruned_ids, ())
        self.assertEqual(result.pruned_tool_result_count, 0)

        # Replay also skips if placeholder is not strictly shorter
        replayed = prune_historical_tool_results(
            (*tiny_turn, latest_user),
            base_token_units=400,
            already_pruned_ids=frozenset({"t-tiny"}),
            policy=policy,
        )
        self.assertEqual(replayed.already_pruned_count, 0)
        self.assertEqual(replayed.pruned_tool_result_count, 0)

    def test_pruning_result_reports_state_transition_and_trigger_source(self) -> None:
        turn1 = _tool_turn(
            "s1",
            tool_text="日志详情：" + "丙" * 900,
            usage=Usage(input_tokens=1400, output_tokens=40),
        )
        turn2 = _tool_turn(
            "s2",
            tool_text="第二段短结果",
        )
        latest_user = UserMessage(
            message_id="u-last", content=(TextContent(text="继续分析"),)
        )
        history = (*turn1, *turn2, latest_user)
        policy = ToolResultPruningPolicy(
            high_watermark_tokens=1100,
            low_watermark_tokens=600,
            min_result_chars=500,
        )

        # Triggered via usage anchor
        triggered = prune_historical_tool_results(
            history,
            base_token_units=200,
            policy=policy,
            allow_usage_anchor=True,
        )
        self.assertEqual(triggered.newly_pruned_ids, ("t-s1",))
        self.assertEqual(triggered.trigger_source, "usage_anchor")
        self.assertGreaterEqual(triggered.effective_trigger_tokens, 1440)
        self.assertEqual(triggered.high_watermark_tokens, 1100)
        self.assertEqual(triggered.low_watermark_tokens, 600)
        self.assertEqual(
            triggered.before_estimated_tokens, triggered.after_replayed_estimated_tokens
        )
        self.assertLess(
            triggered.after_estimated_tokens, triggered.after_replayed_estimated_tokens
        )
        self.assertGreater(triggered.newly_pruned_chars, 700)

        # Replay below high watermark with allow_usage_anchor=False -> estimate fallback
        replayed = prune_historical_tool_results(
            history,
            base_token_units=200,
            already_pruned_ids=frozenset(triggered.newly_pruned_ids),
            policy=policy,
            allow_usage_anchor=False,
        )
        self.assertEqual(replayed.trigger_source, "estimate")
        self.assertEqual(replayed.already_pruned_count, 1)
        self.assertEqual(replayed.newly_pruned_ids, ())
        self.assertEqual(replayed.newly_pruned_chars, 0)
        self.assertGreater(
            replayed.before_estimated_tokens, replayed.after_replayed_estimated_tokens
        )
        self.assertEqual(
            replayed.after_replayed_estimated_tokens, replayed.after_estimated_tokens
        )
        self.assertEqual(
            replayed.effective_trigger_tokens, replayed.after_estimated_tokens
        )

    def test_usage_anchor_min_index_ignores_stale_usage_before_anchor(self) -> None:
        turn1 = _tool_turn(
            "1",
            tool_text="A" * 1600,
            usage=Usage(input_tokens=1500, output_tokens=50),
        )
        turn2 = _tool_turn(
            "2",
            tool_text="B" * 1600,
            usage=None,
        )
        latest_user = UserMessage(message_id="u-3", content=(TextContent(text="继续"),))
        messages: tuple[Message, ...] = (*turn1, *turn2, latest_user)
        # Estimated tokens ~ 880; stale usage in turn1 is 1550 (within [0.35x, 3x]).
        policy = ToolResultPruningPolicy(
            high_watermark_tokens=1700,
            low_watermark_tokens=1650,
            min_result_chars=500,
        )

        # With usage_anchor_min_index=0, stale usage triggers pruning.
        with_stale = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=policy,
            usage_anchor_min_index=0,
        )
        self.assertEqual(with_stale.trigger_source, "usage_anchor")
        self.assertEqual(with_stale.newly_pruned_ids, ("t-1",))

        # Advancing usage_anchor_min_index past turn1's assistant ignores stale usage.
        after_anchor = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=policy,
            usage_anchor_min_index=4,
        )
        self.assertEqual(after_anchor.trigger_source, "estimate")
        self.assertEqual(after_anchor.newly_pruned_ids, ())

        # usage_anchor_min_index past end falls back cleanly; negative index raises ValueError.
        past_end = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=policy,
            usage_anchor_min_index=len(messages) + 5,
        )
        self.assertEqual(past_end.trigger_source, "estimate")
        self.assertEqual(past_end.newly_pruned_ids, ())

        with self.assertRaises(ValueError):
            prune_historical_tool_results(
                messages,
                base_token_units=200,
                policy=policy,
                usage_anchor_min_index=-1,
            )

    def test_allow_intra_turn_earlier_batches_protects_latest_batch(self) -> None:
        hist_turn = _tool_turn("hist", tool_text="H" * 2400)
        cur_user = UserMessage(
            message_id="u-cur", content=(TextContent(text="连续排查"),)
        )
        batch1_call = AssistantMessage(
            message_id="a-b1",
            content=(
                ToolCallContent(
                    tool_call_id="c-b1",
                    name="read_file",
                    arguments={"path": "logs/1.log"},
                ),
            ),
            finish_reason="tool_calls",
        )
        batch1_res = ToolResultMessage(
            message_id="t-b1",
            tool_call_id="c-b1",
            name="read_file",
            content=(TextContent(text="X" * 4000),),
            is_error=False,
            metadata={"path": "logs/1.log"},
        )
        batch2_call = AssistantMessage(
            message_id="a-b2",
            content=(
                ToolCallContent(
                    tool_call_id="c-b2",
                    name="read_file",
                    arguments={"path": "logs/2.log"},
                ),
            ),
            finish_reason="tool_calls",
        )
        batch2_res = ToolResultMessage(
            message_id="t-b2",
            tool_call_id="c-b2",
            name="read_file",
            content=(TextContent(text="Y" * 4000),),
            is_error=False,
            metadata={"path": "logs/2.log"},
        )
        batch3_call = AssistantMessage(
            message_id="a-b3",
            content=(
                ToolCallContent(
                    tool_call_id="c-b3",
                    name="read_file",
                    arguments={"path": "logs/3.log"},
                ),
            ),
            finish_reason="tool_calls",
        )
        batch3_res = ToolResultMessage(
            message_id="t-b3",
            tool_call_id="c-b3",
            name="read_file",
            content=(TextContent(text="Z" * 4000),),
            is_error=False,
            metadata={"path": "logs/3.log"},
        )
        messages: tuple[Message, ...] = (
            *hist_turn,
            cur_user,
            batch1_call,
            batch1_res,
            batch2_call,
            batch2_res,
            batch3_call,
            batch3_res,
        )

        # Default (allow_intra_turn_earlier_batches=False) only prunes t-hist.
        default_res = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=2000,
                low_watermark_tokens=1100,
                min_result_chars=500,
            ),
        )
        self.assertEqual(default_res.newly_pruned_ids, ("t-hist",))

        # With allow_intra_turn_earlier_batches=True: prunes t-hist (~600 tokens saved),
        # still > 1100, so prunes t-b1 and t-b2 oldest-first while protecting t-b3!
        relaxed_res = prune_historical_tool_results(
            messages,
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=2000,
                low_watermark_tokens=1100,
                min_result_chars=500,
            ),
            allow_intra_turn_earlier_batches=True,
        )
        self.assertEqual(relaxed_res.newly_pruned_ids, ("t-hist", "t-b1", "t-b2"))
        by_id = {m.message_id: m for m in relaxed_res.messages}
        self.assertIn("历史工具输出已省略", message_text(by_id["t-b1"]))
        self.assertIn("历史工具输出已省略", message_text(by_id["t-b2"]))
        self.assertEqual(message_text(by_id["t-b3"]), "Z" * 4000)
        # All ToolCallContent blocks remain intact.
        self.assertEqual(by_id["a-b1"], batch1_call)
        self.assertEqual(by_id["a-b2"], batch2_call)
        self.assertEqual(by_id["a-b3"], batch3_call)

        # If pruning range(last_user_index) already hits <= low_watermark_tokens,
        # earlier intra-turn batches are untouched even when allow_intra_turn_earlier_batches=True.
        big_hist = _tool_turn("big-hist", tool_text="H" * 8000)
        small_b1_res = ToolResultMessage(
            message_id="t-sb1",
            tool_call_id="c-b1",
            name="read_file",
            content=(TextContent(text="X" * 800),),
            is_error=False,
            metadata={"path": "logs/1.log"},
        )
        small_b2_res = ToolResultMessage(
            message_id="t-sb2",
            tool_call_id="c-b2",
            name="read_file",
            content=(TextContent(text="Y" * 800),),
            is_error=False,
            metadata={"path": "logs/2.log"},
        )
        stopped_early = prune_historical_tool_results(
            (
                *big_hist,
                cur_user,
                batch1_call,
                small_b1_res,
                batch2_call,
                small_b2_res,
            ),
            base_token_units=200,
            policy=ToolResultPruningPolicy(
                high_watermark_tokens=2000,
                low_watermark_tokens=1500,
                min_result_chars=500,
            ),
            allow_intra_turn_earlier_batches=True,
        )
        self.assertEqual(stopped_early.newly_pruned_ids, ("t-big-hist",))
        stopped_by_id = {m.message_id: m for m in stopped_early.messages}
        self.assertEqual(message_text(stopped_by_id["t-sb1"]), "X" * 800)


if __name__ == "__main__":
    unittest.main()
