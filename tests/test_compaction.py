"""验证两层治理器、双模摘要压缩、净收益门控、取消拦截、降级与超限恢复。"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncGenerator
from pathlib import Path

from pydantic import JsonValue

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import InlineUserNotice, ModelInput, ToolDefinition
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    COMPACTION_INITIAL_SYSTEM_PROMPT,
    COMPACTION_INITIAL_SYSTEM_PROMPT_EN,
    COMPACTION_UPDATE_SYSTEM_PROMPT,
    COMPACTION_UPDATE_SYSTEM_PROMPT_EN,
    AgentEndEvent,
    AgentEvent,
    CompactionAttempt,
    CompactionEndEvent,
    CompactionPolicy,
    CompactionStartEvent,
    CompactionState,
    ContextGovernor,
    RoleProfile,
    Tool,
    ToolMetadata,
    ToolResultPruningPolicy,
    TurnEndEvent,
    detect_dominant_language,
    detect_messages_language,
    run_observed_turn,
    run_turn,
)
from virtualmate.agent.context import (
    build_compaction_transcript,
    select_compaction_split,
)
from virtualmate.agent.harness import model_history
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    Message,
    SystemEventMessage,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_text,
)


def _user(msg_id: str, text: str) -> UserMessage:
    """构造测试用用户消息。"""
    return UserMessage(message_id=msg_id, content=(TextContent(text=text),))


def _assistant(
    msg_id: str,
    text: str,
    *,
    usage: Usage | None = None,
) -> AssistantMessage:
    """构造测试用助手文本消息。"""
    return AssistantMessage(
        message_id=msg_id,
        content=(TextContent(text=text),),
        usage=usage,
        finish_reason="stop",
    )


def _tool_turn(
    turn_id: str,
    *,
    tool_name: str = "read_file",
    path: str = "src/app.py",
    tool_text: str = "工具输出",
    is_error: bool = False,
) -> tuple[UserMessage, AssistantMessage, ToolResultMessage, AssistantMessage]:
    """构造包含读写工具调用的完整测试回合。"""
    call_id = f"call-{turn_id}"
    return (
        _user(f"u-{turn_id}", f"第 {turn_id} 轮请求 " + ("问" * 60)),
        AssistantMessage(
            message_id=f"a-call-{turn_id}",
            content=(
                ToolCallContent(
                    tool_call_id=call_id,
                    name=tool_name,
                    arguments={"path": path},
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
            metadata={"path": path},
        ),
        _assistant(f"a-reply-{turn_id}", f"第 {turn_id} 轮完成 " + ("答" * 60)),
    )


class CompactionPromptsAndGovernorTest(unittest.TestCase):
    """验证双模系统提示词结构、初始上下文组装与轮前触发门槛。"""

    def test_prompts_enforce_third_person_four_sections_and_anchored_update(
        self,
    ) -> None:
        for heading in (
            "### 互动近况与约定",
            "### 关键事实与用户决策",
            "### 工作区与工具状态",
            "### 当前待续事项",
        ):
            self.assertIn(heading, COMPACTION_INITIAL_SYSTEM_PROMPT)
            self.assertIn(heading, COMPACTION_UPDATE_SYSTEM_PROMPT)
        self.assertIn("已尝试但失败或被否决的方案", COMPACTION_INITIAL_SYSTEM_PROMPT)
        self.assertIn("<previous_summary>", COMPACTION_UPDATE_SYSTEM_PROMPT)
        self.assertIn("<new_messages>", COMPACTION_UPDATE_SYSTEM_PROMPT)
        self.assertIn("第三人称", COMPACTION_INITIAL_SYSTEM_PROMPT)
        self.assertIn("严禁", COMPACTION_INITIAL_SYSTEM_PROMPT)

    def test_language_detector_handles_en_zh_mixed_and_ignores_tool_logs(
        self,
    ) -> None:
        self.assertEqual(
            detect_dominant_language(
                "How many pre-1920 American coins do I have in my collection?"
            ),
            "en",
        )
        self.assertEqual(
            detect_dominant_language("我昨天在客厅买了新地毯"),
            "zh",
        )
        # Mixed Chinese sentence with English proper nouns stays "zh"
        self.assertEqual(
            detect_dominant_language("我在学习 FastAPI 和 Python，周末看看 Netflix。"),
            "zh",
        )
        # Short / ambiguous / synthetic padding / encoded blobs / non-zh-en scripts return None
        self.assertIsNone(detect_dominant_language("OK"))
        self.assertIsNone(detect_dominant_language("A" * 600))
        self.assertEqual(
            detect_dominant_language("请帮我看看这个令牌 " + ("AbCdEfGh" * 10)),
            "zh",
        )
        self.assertIsNone(detect_dominant_language("こんにちは、元気ですか"))
        self.assertIsNone(detect_dominant_language("안녕하세요 반갑습니다"))

        # Chinese prompts with URLs, file paths, code blocks, stack traces, or short quoted EN must NOT become "en"
        self.assertNotEqual(
            detect_dominant_language(
                "读一下 src/virtualmate/evaluation/benchmarks/longmemeval.py"
            ),
            "en",
        )
        self.assertEqual(
            detect_dominant_language(
                "帮我看下 https://docs.python.org/3/library/asyncio-task.html#creating-tasks"
            ),
            "zh",
        )
        self.assertNotEqual(
            detect_dominant_language(
                "翻译：The quick brown fox jumps over the lazy dog"
            ),
            "en",
        )
        self.assertNotEqual(
            detect_dominant_language(
                "帮改个 bug：TypeError: cannot unpack non-iterable NoneType object"
            ),
            "en",
        )
        self.assertEqual(
            detect_dominant_language(
                "帮我解释这段代码 `def foo(bar_baz): return bar_baz` 的意思"
            ),
            "zh",
        )
        self.assertEqual(
            detect_dominant_language(
                "My friend calls me 小明 and we live in Seattle near Pike Place Market."
            ),
            "en",
        )

        # Chinese user turn + huge English ToolResultMessage must STILL detect "zh"
        zh_with_en_tool: tuple[Message, ...] = (
            _user("u1", "帮我看看这个报错日志是什么原因？"),
            AssistantMessage(
                message_id="a-call",
                content=(
                    ToolCallContent(
                        tool_call_id="tc1",
                        name="read_file",
                        arguments={"path": "app.log"},
                    ),
                ),
                finish_reason="tool_calls",
            ),
            ToolResultMessage(
                message_id="t1",
                tool_call_id="tc1",
                name="read_file",
                content=(
                    TextContent(
                        text=(
                            "ERROR Traceback in module service worker connection reset by peer "
                            * 20
                        )
                    ),
                ),
                is_error=False,
            ),
            _assistant("a1", "这是连接重置异常，建议先检查服务端口监听状态。"),
        )
        self.assertEqual(detect_messages_language(zh_with_en_tool), "zh")

        en_turns: tuple[Message, ...] = (
            _user("u1", "I went to Hawaii with my family last April for a week."),
            _assistant("a1", "That sounds wonderful! Which island did you visit?"),
        )
        self.assertEqual(detect_messages_language(en_turns), "en")

    def test_prepare_initial_context_wraps_summary_and_tracks_pruned_state(
        self,
    ) -> None:
        initial_state = CompactionState(
            summary="### 关键事实与用户决策\n- 端口固定为 8080",
            entry_id="comp-0",
            compacted_message_count=4,
            read_files=("README.md",),
            modified_files=("src/main.py",),
        )
        governor = ContextGovernor(
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=200,
                low_watermark_tokens=100,
                min_result_chars=500,
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=10_000,
                keep_recent_tokens=100,
                min_keep_complete_turns=1,
                min_prefix_tokens=50,
            ),
            initial_compaction=initial_state,
        )
        msgs: tuple[Message, ...] = (
            *_tool_turn("1", tool_text="X" * 1200),
            _user("u-2", "当前问题"),
        )
        result = governor.prepare_initial_context("你是「小岚」。", msgs)
        self.assertIsNotNone(result.context.compaction_summary)
        assert result.context.compaction_summary is not None
        self.assertIn("<conversation_summary>", result.context.compaction_summary)
        self.assertIn("端口固定为 8080", result.context.compaction_summary)
        self.assertIn("src/main.py", result.context.compaction_summary)
        self.assertEqual(result.compacted_message_count, 4)
        self.assertGreater(result.summary_chars, 0)
        self.assertEqual(result.pruning.newly_pruned_ids, ("t-1",))
        self.assertGreater(result.base_token_units, result.summary_chars)

        # Round 1 skips L2 because trigger_tokens=10_000 is above current context
        _, should_compact = governor.prepare_before_round(
            result.context, round_number=1
        )
        self.assertFalse(should_compact)

    def test_system_event_splitting_transcript_and_dangling_tool_closure(self) -> None:
        """验证 SystemEventMessage 切分保护用户轮次计数、转写标签与悬空工具补全。"""
        sys1 = SystemEventMessage(
            message_id="sys-1",
            content=(
                TextContent(
                    text='<system_event trust="workspace">done 1</system_event>'
                ),
            ),
            trust="workspace",
            sources=("bash",),
        )
        sys2 = SystemEventMessage(
            message_id="sys-2",
            content=(
                TextContent(
                    text='<system_event trust="external">done 2</system_event>'
                ),
            ),
            trust="external",
            sources=("webhook",),
        )
        bg_only_tail: tuple[ContextMessage, ...] = (
            _user("u-1", "启动任务"),
            _assistant("a-1", "已启动"),
            sys1,
            _assistant("a-2", "收到 1"),
            sys2,
            _assistant("a-3", "收到 2"),
        )
        # Only 1 UserMessage at index 0 -> min_keep_complete_turns=1 rejects keeping 0 UserMessages in kept.
        strict_split = select_compaction_split(
            bg_only_tail,
            policy=CompactionPolicy(
                trigger_tokens=1,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=1,
            ),
            relax_tail=False,
        )
        self.assertIsNone(strict_split)

        # Relaxing tail (or min_keep_complete_turns=0) allows cutting at SystemEventMessage.
        relaxed_split = select_compaction_split(
            bg_only_tail,
            policy=CompactionPolicy(
                trigger_tokens=1,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=1,
            ),
            relax_tail=True,
        )
        self.assertIsNotNone(relaxed_split)
        assert relaxed_split is not None
        self.assertEqual(relaxed_split.first_kept_message_id, "sys-2")
        self.assertEqual(relaxed_split.kept, (sys2, _assistant("a-3", "收到 2")))

        # Two user turns + background tail satisfies min_keep_complete_turns=1 at second user turn.
        two_users: tuple[ContextMessage, ...] = (
            _user("u-1", "第一轮"),
            _assistant("a-1", "第一轮答复"),
            _user("u-2", "第二轮"),
            _assistant("a-2", "第二轮答复"),
            sys1,
            _assistant("a-3", "事件答复"),
        )
        user_split = select_compaction_split(
            two_users,
            policy=CompactionPolicy(
                trigger_tokens=1,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=1,
            ),
            relax_tail=False,
        )
        self.assertIsNotNone(user_split)
        assert user_split is not None
        self.assertEqual(user_split.first_kept_message_id, "u-2")

        transcript = build_compaction_transcript(relaxed_split.prefix)
        self.assertIn("[系统事件（trust=workspace）]", transcript)
        self.assertIn("done 1", transcript)

        # model_history injects synthetic interrupted tool result before SystemEventMessage.
        dangling_call = ToolCallContent(
            tool_call_id="tc-dangling", name="bash", arguments={}
        )
        raw_dangling: tuple[ContextMessage, ...] = (
            _user("u-d", "run"),
            AssistantMessage(
                message_id="a-d",
                content=(dangling_call,),
                finish_reason="tool_calls",
            ),
            sys1,
        )
        fixed = model_history(raw_dangling)
        self.assertEqual(len(fixed), 4)
        self.assertIsInstance(fixed[2], ToolResultMessage)
        assert isinstance(fixed[2], ToolResultMessage)
        self.assertEqual(fixed[2].tool_call_id, "tc-dangling")
        self.assertTrue(fixed[2].is_error)
        self.assertEqual(fixed[3], sys1)


class CompactionLoopIntegrationTest(unittest.IsolatedAsyncioTestCase):
    """验证主动压缩、滚动增量合并、净收益拒收降级、取消、轮间放宽与超限恢复。"""

    async def test_watermark_and_rolling_compaction_preserve_pure_instructions_and_chain_entries(
        self,
    ) -> None:
        recorded_requests: list[ModelInput] = []
        persisted_attempts: list[CompactionAttempt] = []
        recorded_attempts: list[CompactionAttempt] = []

        class CompactionAwareModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                yield ProviderResponseStartEvent(model="fixture-model")
                if request.instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                    yield ProviderTextDeltaEvent(
                        delta="### 关键事实与用户决策\n- 决策A：启用缓存"
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=400, output_tokens=30)
                        ),
                    )
                    return
                if request.instructions == COMPACTION_UPDATE_SYSTEM_PROMPT:
                    yield ProviderTextDeltaEvent(
                        delta="### 关键事实与用户决策\n- 决策A：启用缓存\n- 决策B：仅读测试通过"
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=420, output_tokens=35)
                        ),
                    )
                    return
                yield ProviderTextDeltaEvent(delta="收到，我已了解最新安排。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop",
                    message=AssistantSnapshot(
                        usage=Usage(input_tokens=120, output_tokens=15)
                    ),
                )

        def persist_attempt(attempt: CompactionAttempt) -> str:
            persisted_attempts.append(attempt)
            return f"entry-{len(persisted_attempts)}"

        messages: tuple[Message, ...] = (
            *_tool_turn(
                "1", tool_name="read_file", path="docs/a.md", tool_text="甲" * 150
            ),
            *_tool_turn(
                "2", tool_name="write_file", path="src/mod.py", tool_text="乙" * 150
            ),
            _user("u-3", "较近轮1"),
            _assistant("a-3", "收到1"),
            _user("u-4", "较近轮2"),
            _assistant("a-4", "收到2"),
            _user("u-5", "当前问题"),
        )
        policy = CompactionPolicy(
            trigger_tokens=500,
            keep_recent_tokens=10,
            min_keep_complete_turns=2,
            min_prefix_tokens=100,
            min_gain_ratio=0.10,
            max_summary_input_tokens=8_000,
            max_summary_output_tokens=800,
        )
        model = CompactionAwareModel()
        events1: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和自然"),
            messages,
            model=model,
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000, low_watermark_tokens=20_000
            ),
            compaction_policy=policy,
            on_persist_compaction=persist_attempt,
            on_compaction=lambda fact: recorded_attempts.append(
                CompactionAttempt(
                    trigger=fact.trigger,
                    outcome=fact.outcome,
                    started_at=fact.started_at,
                    ended_at=fact.ended_at,
                    elapsed_ms=fact.elapsed_ms,
                    previous_compaction_entry_id=fact.previous_compaction_entry_id,
                    compaction_entry_id=fact.compaction_entry_id,
                    rolling=fact.rolling,
                )
            ),
        ):
            events1.append(event)

        self.assertEqual(len(recorded_requests), 2)
        summary_req, reply_req = recorded_requests
        self.assertEqual(summary_req.instructions, COMPACTION_INITIAL_SYSTEM_PROMPT)
        self.assertEqual(summary_req.tools, ())
        self.assertEqual(summary_req.max_output_tokens, 800)
        self.assertNotIn("decision", reply_req.instructions)
        self.assertNotIn("启用缓存", reply_req.instructions)
        self.assertIsNotNone(reply_req.compaction_summary)
        assert reply_req.compaction_summary is not None
        self.assertIn("决策A：启用缓存", reply_req.compaction_summary)
        self.assertIn("已修改文件：src/mod.py", reply_req.compaction_summary)
        self.assertIn("仅读取文件：docs/a.md", reply_req.compaction_summary)
        self.assertEqual(reply_req.messages[0].message_id, "u-3")

        self.assertEqual(len(persisted_attempts), 1)
        self.assertEqual(persisted_attempts[0].read_files, ("docs/a.md",))
        self.assertEqual(persisted_attempts[0].modified_files, ("src/mod.py",))
        self.assertEqual(persisted_attempts[0].first_kept_message_id, "u-3")
        self.assertIsNone(persisted_attempts[0].previous_compaction_entry_id)

        comp_starts = [e for e in events1 if isinstance(e, CompactionStartEvent)]
        comp_ends = [e for e in events1 if isinstance(e, CompactionEndEvent)]
        self.assertEqual(len(comp_starts), 1)
        self.assertEqual(comp_ends[0].status, "ok")

        # Rolling second compaction builds on entry-1 and uses COMPACTION_UPDATE_SYSTEM_PROMPT
        state1 = CompactionState(
            summary=persisted_attempts[0].summary or "",
            entry_id="entry-1",
            compacted_message_count=persisted_attempts[0].newly_compacted_message_count,
            read_files=persisted_attempts[0].read_files,
            modified_files=persisted_attempts[0].modified_files,
        )
        rolling_messages: tuple[Message, ...] = (
            *_tool_turn(
                "3", tool_name="edit_file", path="docs/a.md", tool_text="丙" * 150
            ),
            *_tool_turn(
                "4", tool_name="read_file", path="docs/b.md", tool_text="丁" * 150
            ),
            _user("u-6", "保留1"),
            _assistant("a-6", "答1"),
            _user("u-7", "保留2"),
            _assistant("a-7", "答2"),
            _user("u-8", "新问题"),
        )
        recorded_requests.clear()
        async for _ in run_turn(
            RoleProfile(name="小岚", soul="温和自然"),
            rolling_messages,
            model=model,
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000, low_watermark_tokens=20_000
            ),
            compaction_policy=policy,
            initial_compaction=state1,
            on_persist_compaction=persist_attempt,
        ):
            pass

        self.assertEqual(
            recorded_requests[0].instructions, COMPACTION_UPDATE_SYSTEM_PROMPT
        )
        transcript_text = message_text(recorded_requests[0].messages[0])
        self.assertIn("<previous_summary>", transcript_text)
        self.assertIn("决策A：启用缓存", transcript_text)
        self.assertIn("<new_messages>", transcript_text)
        self.assertEqual(len(persisted_attempts), 2)
        self.assertEqual(persisted_attempts[1].previous_compaction_entry_id, "entry-1")
        self.assertTrue(persisted_attempts[1].rolling)
        # docs/a.md promoted from read_files to modified_files!
        self.assertEqual(persisted_attempts[1].read_files, ("docs/b.md",))
        self.assertEqual(
            persisted_attempts[1].modified_files, ("docs/a.md", "src/mod.py")
        )

    async def test_net_gain_rejection_and_error_fallback_truncate_without_persisting(
        self,
    ) -> None:
        persisted = 0

        def fail_if_persisted(_attempt: CompactionAttempt) -> str:
            nonlocal persisted
            persisted += 1
            return "bad"

        for mode in ("bloated", "empty", "model_error"):
            with self.subTest(mode=mode):
                persisted = 0
                requests: list[ModelInput] = []

                class FallbackModel(StreamingProvider):
                    async def _stream_provider_events(
                        self, request: ModelInput
                    ) -> AsyncGenerator[ProviderEvent]:
                        requests.append(request)
                        if request.instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                            if mode == "model_error":
                                yield ProviderErrorEvent(message="upstream err")
                                return
                            yield ProviderResponseStartEvent(model="fixture")
                            if mode == "bloated":
                                yield ProviderTextDeltaEvent(delta="超长膨胀摘要" * 400)
                            else:
                                yield ProviderTextDeltaEvent(delta="   ")
                            yield ProviderResponseEndEvent(
                                finish_reason="stop", message=AssistantSnapshot()
                            )
                            return
                        yield ProviderResponseStartEvent(model="fixture")
                        yield ProviderTextDeltaEvent(delta="降级后正常回复。")
                        yield ProviderResponseEndEvent(
                            finish_reason="stop", message=AssistantSnapshot()
                        )

                msgs: tuple[Message, ...] = (
                    _user("u-1", "A" * 800),
                    _assistant("a-1", "B" * 800),
                    _user("u-2", "近况1"),
                    _assistant("a-2", "回复1"),
                    _user("u-3", "近况2"),
                    _assistant("a-3", "回复2"),
                    _user("u-4", "当前"),
                )
                events: list[AgentEvent] = []
                async for event in run_turn(
                    RoleProfile(name="小岚", soul="温和"),
                    msgs,
                    model=FallbackModel(),
                    pruning_policy=ToolResultPruningPolicy(
                        high_watermark_tokens=50_000, low_watermark_tokens=20_000
                    ),
                    compaction_policy=CompactionPolicy(
                        trigger_tokens=300,
                        keep_recent_tokens=10,
                        min_keep_complete_turns=2,
                        min_prefix_tokens=100,
                        min_gain_ratio=0.20,
                    ),
                    on_persist_compaction=fail_if_persisted,
                ):
                    events.append(event)

                self.assertEqual(persisted, 0)
                end_comp = next(e for e in events if isinstance(e, CompactionEndEvent))
                self.assertEqual(end_comp.status, "fallback")
                self.assertIsNotNone(end_comp.warning)
                agent_end = events[-1]
                assert isinstance(agent_end, AgentEndEvent)
                self.assertEqual(agent_end.status, "ok")
                # Prefix (u-1, a-1) was truncated in memory; reply request starts at u-2
                self.assertEqual(requests[-1].messages[0].message_id, "u-2")
                self.assertIsNone(requests[-1].compaction_summary)

    async def test_cancel_during_compaction_skips_persistence_and_reply(self) -> None:
        stop = asyncio.Event()
        persisted = 0
        reply_called = False

        class CancelMidCompactionModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                if request.instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(delta="### 互动近况与约定\n进行中")
                    stop.set()
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                    return
                nonlocal reply_called
                reply_called = True
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="不应发出")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        def on_persist(_attempt: CompactionAttempt) -> str:
            nonlocal persisted
            persisted += 1
            return "should-not-exist"

        msgs: tuple[Message, ...] = (
            _user("u-1", "A" * 800),
            _assistant("a-1", "B" * 800),
            _user("u-2", "近况消息第一条"),
            _assistant("a-2", "回复消息第一条"),
            _user("u-3", "近况消息第二条"),
            _assistant("a-3", "回复消息第二条"),
            _user("u-4", "当前需要压缩的消息"),
        )
        events: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和"),
            msgs,
            model=CancelMidCompactionModel(),
            stop=stop,
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000, low_watermark_tokens=20_000
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=300,
                keep_recent_tokens=10,
                min_keep_complete_turns=2,
                min_prefix_tokens=100,
            ),
            on_persist_compaction=on_persist,
        ):
            events.append(event)

        self.assertEqual(persisted, 0)
        self.assertFalse(reply_called)
        end_comp = next(e for e in events if isinstance(e, CompactionEndEvent))
        self.assertEqual(end_comp.status, "cancelled")
        agent_end = events[-1]
        assert isinstance(agent_end, AgentEndEvent)
        self.assertEqual(agent_end.status, "cancelled")

    async def test_overflow_recovery_and_single_turn_intraturn_pruning_and_caps(
        self,
    ) -> None:
        # 1) Provider returns context_overflow on round 1 -> overflow compaction -> round 2 succeeds
        persisted: list[CompactionAttempt] = []
        requests: list[ModelInput] = []

        class OverflowThenRecoverModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                requests.append(request)
                if request.instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(
                        delta="### 关键事实与用户决策\n- 压缩完成"
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                    return
                if request.compaction_summary is None:
                    yield ProviderErrorEvent(error_kind="context_overflow")
                    return
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="应急恢复成功。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        msgs: tuple[Message, ...] = (
            _user("u-1", "A" * 600),
            _assistant("a-1", "B" * 600),
            _user("u-2", "当前轮"),
        )

        def persist_overflow(attempt: CompactionAttempt) -> str:
            persisted.append(attempt)
            return "c-overflow"

        events: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和"),
            msgs,
            model=OverflowThenRecoverModel(),
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000, low_watermark_tokens=20_000
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=50_000,
                keep_recent_tokens=10_000,
                min_keep_complete_turns=2,
                min_prefix_tokens=5_000,
            ),
            on_persist_compaction=persist_overflow,
        ):
            events.append(event)

        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].trigger, "overflow")
        summary_requests = [
            r for r in requests if r.instructions == COMPACTION_INITIAL_SYSTEM_PROMPT
        ]
        main_requests = [
            r for r in requests if r.instructions != COMPACTION_INITIAL_SYSTEM_PROMPT
        ]
        self.assertEqual(len(summary_requests), 1)
        self.assertEqual(summary_requests[0].max_retries_override, 1)
        self.assertTrue(all(r.max_retries_override is None for r in main_requests))
        turn_ends = [e for e in events if isinstance(e, TurnEndEvent)]
        self.assertEqual(
            [(e.round_number, e.status, e.error_kind) for e in turn_ends],
            [(1, "error", "context_overflow"), (2, "ok", None)],
        )
        self.assertIsInstance(events[-1], AgentEndEvent)
        assert isinstance(events[-1], AgentEndEvent)
        self.assertEqual(events[-1].status, "ok")

        # 2) Single-turn multi-step tool chain: no safe split, overflow triggers intra-turn L1 pruning
        pruned_callbacks: list[tuple[tuple[str, ...], int]] = []

        async def big_read(
            args: dict[str, JsonValue], _p: object, _s: object
        ) -> ToolResult:
            path = str(args.get("path", "x.log"))
            return ToolResult.from_text(
                f"DATA-{path}-" + ("Z" * 1200), metadata={"path": path}
            )

        read_tool = Tool(
            definition=ToolDefinition(
                name="read_file",
                description="读文件",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            ),
            execute=big_read,
            metadata=ToolMetadata(
                domain="workspace_read", risk_level="L0", content_trust="workspace"
            ),
            workspace=Path.cwd(),
        )

        class SingleTurnOverflowModel(StreamingProvider):
            def __init__(self) -> None:
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                yield ProviderResponseStartEvent(model="fixture")
                if self.calls == 1:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="c1",
                            name="read_file",
                            arguments={"path": "1.log"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                if self.calls == 2:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="c2",
                            name="read_file",
                            arguments={"path": "2.log"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                if self.calls == 3:
                    # Provider hits overflow on round 3; batch 1 (1.log) can be intra-turn pruned,
                    # while latest batch (2.log) stays intact!
                    yield ProviderErrorEvent(error_kind="context_overflow")
                    return
                tool_msgs = [
                    m for m in request.messages if isinstance(m, ToolResultMessage)
                ]
                assert "历史工具输出已省略" in message_text(tool_msgs[0])
                assert "DATA-2.log-" in message_text(tool_msgs[1])
                yield ProviderTextDeltaEvent(delta="单轮长工具链已放宽恢复。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        events_single: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和"),
            (_user("u-single", "连续读取两份大日志"),),
            model=SingleTurnOverflowModel(),
            tools=(read_tool,),
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000,
                low_watermark_tokens=20_000,
                min_result_chars=500,
            ),
            compaction_policy=CompactionPolicy(trigger_tokens=50_000),
            on_pruned=lambda ids, rnd: pruned_callbacks.append((ids, rnd)),
        ):
            events_single.append(event)

        self.assertEqual(len(pruned_callbacks), 1)
        self.assertEqual(pruned_callbacks[0][1], 3)
        self.assertEqual(len(pruned_callbacks[0][0]), 1)
        assert isinstance(events_single[-1], AgentEndEvent)
        self.assertEqual(events_single[-1].status, "ok")

        # 3) Unrecoverable single-turn overflow (no safe split, nothing to prune)
        class AlwaysOverflowModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderErrorEvent(error_kind="context_overflow")

        events_fail: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和"),
            (_user("u-only", "单条超限"),),
            model=AlwaysOverflowModel(),
        ):
            events_fail.append(event)
        comp_end_fail = next(
            e for e in events_fail if isinstance(e, CompactionEndEvent)
        )
        self.assertEqual(comp_end_fail.status, "error")
        assert isinstance(events_fail[-1], AgentEndEvent)
        self.assertEqual(events_fail[-1].status, "error")
        self.assertIn("无法继续自动压缩", events_fail[-1].error or "")


class OverflowCapAndNoProgressTest(unittest.IsolatedAsyncioTestCase):
    """验证单次运行最多 2 次超限恢复以及无进展不连续重试规则。"""

    async def test_blocks_consecutive_no_progress_overflow_and_caps_at_two_recoveries(
        self,
    ) -> None:
        # Case A: Round 1 overflows -> recovers -> Round 2 immediately overflows -> must NOT retry consecutively
        class ConsecutiveOverflowModel(StreamingProvider):
            def __init__(self) -> None:
                self.main_calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                if request.instructions == COMPACTION_INITIAL_SYSTEM_PROMPT:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(
                        delta="### 关键事实与用户决策\n- 短摘要"
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                    return
                self.main_calls += 1
                yield ProviderErrorEvent(error_kind="context_overflow")

        model_a = ConsecutiveOverflowModel()
        events_a: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和"),
            (
                _user("u-1", "A" * 600),
                _assistant("a-1", "B" * 600),
                _user("u-2", "C" * 600),
                _assistant("a-2", "D" * 600),
                _user("u-3", "当前"),
            ),
            model=model_a,
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000, low_watermark_tokens=20_000
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=50_000,
                keep_recent_tokens=10,
                min_keep_complete_turns=2,
                min_prefix_tokens=5_000,
            ),
        ):
            events_a.append(event)
        self.assertEqual(model_a.main_calls, 2)
        self.assertEqual(
            len([e for e in events_a if isinstance(e, CompactionStartEvent)]), 1
        )
        assert isinstance(events_a[-1], AgentEndEvent)
        self.assertEqual(events_a[-1].status, "error")

        # Case B: Two separate successful recoveries allowed; 3rd overflow stopped by cap=2
        async def ok_tool(
            args: dict[str, JsonValue], _p: object, _s: object
        ) -> ToolResult:
            return ToolResult.from_text("ok-" + ("T" * 600), metadata={"path": "t.txt"})

        tool = Tool(
            definition=ToolDefinition(
                name="read_file",
                description="读",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            ),
            execute=ok_tool,
            metadata=ToolMetadata(
                domain="workspace_read", risk_level="L0", content_trust="workspace"
            ),
            workspace=Path.cwd(),
        )

        class ThreeOverflowsModel(StreamingProvider):
            def __init__(self) -> None:
                self.main_calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                if request.instructions in (
                    COMPACTION_INITIAL_SYSTEM_PROMPT,
                    COMPACTION_UPDATE_SYSTEM_PROMPT,
                ):
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(delta="### 关键事实与用户决策\n- 精简")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                    return
                self.main_calls += 1
                # Calls 1 (overflow #1), 3 (overflow #2), 5 (overflow #3 -> blocked by cap=2)
                if self.main_calls in (1, 3, 5):
                    yield ProviderErrorEvent(error_kind="context_overflow")
                    return
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderToolCallEvent(
                    tool_call=ToolCallContent(
                        tool_call_id=f"c-{self.main_calls}",
                        name="read_file",
                        arguments={"path": "t.txt"},
                    )
                )
                yield ProviderResponseEndEvent(
                    finish_reason="tool_calls", message=AssistantSnapshot()
                )

        model_b = ThreeOverflowsModel()
        events_b: list[AgentEvent] = []
        async for event in run_turn(
            RoleProfile(name="小岚", soul="温和"),
            (
                _user("u-1", "A" * 600),
                _assistant("a-1", "B" * 600),
                _user("u-2", "当前"),
            ),
            model=model_b,
            tools=(tool,),
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000, low_watermark_tokens=20_000
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=50_000,
                keep_recent_tokens=10,
                min_keep_complete_turns=2,
                min_prefix_tokens=5_000,
            ),
        ):
            events_b.append(event)

        self.assertEqual(
            len([e for e in events_b if isinstance(e, CompactionStartEvent)]), 2
        )
        assert isinstance(events_b[-1], AgentEndEvent)
        self.assertEqual(events_b[-1].status, "error")

    async def test_overflow_l1_only_recovery_emits_compaction_span_and_rebases_budget(
        self,
    ) -> None:
        class OverflowThenOkModel(StreamingProvider):
            def __init__(self) -> None:
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                if self.calls == 1:
                    yield ProviderErrorEvent(error_kind="context_overflow")
                    return
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="已通过轮内 L1 裁剪恢复。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        # Single active turn with two tool batches: earlier batch (tr-1) can be pruned
        # by forced L1 recovery, while relax_tail=True cannot drop the only active turn.
        messages = (
            _user("u-cur", "请连续核查两份文件"),
            AssistantMessage(
                message_id="a-c1",
                content=(
                    ToolCallContent(
                        tool_call_id="c-1", name="read_file", arguments={"path": "a.py"}
                    ),
                ),
                finish_reason="tool_calls",
            ),
            ToolResultMessage(
                message_id="tr-1",
                tool_call_id="c-1",
                name="read_file",
                content=(TextContent(text="A" * 1600),),
                is_error=False,
            ),
            AssistantMessage(
                message_id="a-c2",
                content=(
                    ToolCallContent(
                        tool_call_id="c-2", name="read_file", arguments={"path": "b.py"}
                    ),
                ),
                finish_reason="tool_calls",
            ),
            ToolResultMessage(
                message_id="tr-2",
                tool_call_id="c-2",
                name="read_file",
                content=(TextContent(text="B" * 1600),),
                is_error=False,
            ),
        )
        model = OverflowThenOkModel()
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            messages,
            model=model,
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=50_000,
                low_watermark_tokens=20_000,
                min_result_chars=500,
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=50_000,
                keep_recent_tokens=10,
                min_keep_complete_turns=2,
                min_prefix_tokens=5_000,
            ),
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual(model.calls, 2)
        compaction_spans = [s for s in trace.spans if s.operation == "compaction"]
        self.assertEqual(len(compaction_spans), 1)
        span = compaction_spans[0]
        self.assertEqual(span.status, "ok")
        self.assertEqual(span.attributes["trigger"], "overflow")
        self.assertEqual(span.attributes["outcome"], "compacted")
        self.assertEqual(span.attributes["newly_compacted_message_count"], 0)
        after_tokens = span.attributes["after_estimated_tokens"]
        before_tokens = span.attributes["before_estimated_tokens"]
        assert isinstance(after_tokens, int)
        assert isinstance(before_tokens, int)
        self.assertLess(after_tokens, before_tokens)
        assert trace.context_budget is not None
        self.assertTrue(trace.context_budget.compaction_applied)
        self.assertEqual(trace.context_budget.pruned_tool_result_count, 1)
        self.assertGreater(trace.context_budget.pruned_chars, 0)
        chat_spans = [s for s in trace.spans if s.operation == "chat"]
        self.assertEqual(len(chat_spans), 2)
        self.assertEqual(chat_spans[1].context_budget, trace.context_budget)

    async def test_inter_round_l1_only_pruning_rebases_chat_and_root_trace_budget(
        self,
    ) -> None:
        async def large_tool(
            args: dict[str, JsonValue], _p: object, _s: object
        ) -> ToolResult:
            return ToolResult.from_text("L" * 4000, metadata={"path": "big.log"})

        tool = Tool(
            definition=ToolDefinition(
                name="read_file",
                description="读日志",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            ),
            execute=large_tool,
            metadata=ToolMetadata(
                domain="workspace_read", risk_level="L0", content_trust="workspace"
            ),
            workspace=Path.cwd(),
        )

        class TwoRoundModel(StreamingProvider):
            def __init__(self) -> None:
                self.calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.calls += 1
                if self.calls == 1:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="c-round1",
                            name="read_file",
                            arguments={"path": "big.log"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="完成汇总。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        t1_user, t1_call, t1_result, t1_reply = _tool_turn("1", tool_text="H" * 1600)
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul="温和"),
            (t1_user, t1_call, t1_result, t1_reply, _user("u-cur", "再读一份日志")),
            model=TwoRoundModel(),
            tools=(tool,),
            pruning_policy=ToolResultPruningPolicy(
                high_watermark_tokens=1_420,
                low_watermark_tokens=1_220,
                min_result_chars=500,
            ),
            compaction_policy=CompactionPolicy(
                trigger_tokens=50_000,
                keep_recent_tokens=10,
                min_keep_complete_turns=2,
                min_prefix_tokens=5_000,
            ),
        )

        self.assertEqual(trace.status, "ok")
        self.assertEqual([s for s in trace.spans if s.operation == "compaction"], [])
        chat_spans = [s for s in trace.spans if s.operation == "chat"]
        self.assertEqual(len(chat_spans), 2)
        assert chat_spans[0].context_budget is not None
        assert chat_spans[1].context_budget is not None
        self.assertFalse(chat_spans[0].context_budget.compaction_applied)
        self.assertEqual(chat_spans[0].context_budget.pruned_tool_result_count, 0)
        self.assertTrue(chat_spans[1].context_budget.compaction_applied)
        self.assertEqual(chat_spans[1].context_budget.pruned_tool_result_count, 1)
        self.assertGreater(chat_spans[1].context_budget.pruned_chars, 0)
        self.assertEqual(trace.context_budget, chat_spans[1].context_budget)
        root_span = trace.spans[0]
        self.assertEqual(root_span.operation, "invoke_agent")
        self.assertEqual(root_span.context_budget, chat_spans[1].context_budget)

    async def test_fallback_truncation_refreshes_instructions_and_failed_overflow_does_not(
        self,
    ) -> None:
        refresh_calls = 0

        def refresh_instructions() -> str:
            nonlocal refresh_calls
            refresh_calls += 1
            return "刷新后的系统指令（含新记忆）"

        class ErrorSummaryModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderErrorEvent(error_kind="provider_error")

        messages = (
            _user("u-1", "甲" * 160),
            _assistant("a-1", "乙" * 160),
            _user("u-2", "丙" * 160),
            _assistant("a-2", "丁" * 160),
            _user("u-3", "戊" * 160),
        )
        dropped_notice = InlineUserNotice(
            target_message_id="u-1", content="<memory_update>将被截断</memory_update>"
        )
        kept_tail_notice = InlineUserNotice(
            target_message_id="u-3", content="<memory_update>保留区</memory_update>"
        )

        # 1) 主动压缩失败触发 fallback_truncated：调用 on_refresh_instructions 并仅保留 kept[1:] 提醒
        governor_fallback = ContextGovernor(
            compaction_policy=CompactionPolicy(
                trigger_tokens=1,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=1,
            ),
            on_refresh_instructions=refresh_instructions,
        )
        init = governor_fallback.prepare_initial_context(
            "初始系统指令",
            messages,
            inline_notices=(dropped_notice, kept_tail_notice),
        )
        fallback_step = await governor_fallback.compact_before_round(
            init.context,
            model=ErrorSummaryModel(),
            stop=asyncio.Event(),
            round_number=None,
        )
        self.assertEqual(fallback_step.event_status, "fallback")
        self.assertEqual(refresh_calls, 1)
        self.assertEqual(
            fallback_step.request.instructions, "刷新后的系统指令（含新记忆）"
        )
        self.assertEqual(fallback_step.request.inline_notices, (kept_tail_notice,))

        # 2) overflow 应急压缩失败：保持 instructions 与 inline_notices 原样不动
        refresh_calls = 0
        governor_overflow = ContextGovernor(
            compaction_policy=CompactionPolicy(
                trigger_tokens=50_000,
                keep_recent_tokens=1,
                min_keep_complete_turns=1,
                min_prefix_tokens=1,
            ),
            on_refresh_instructions=refresh_instructions,
        )
        init_ov = governor_overflow.prepare_initial_context(
            "初始系统指令",
            messages,
            inline_notices=(dropped_notice, kept_tail_notice),
        )
        overflow_step = await governor_overflow.recover_overflow(
            init_ov.context,
            model=ErrorSummaryModel(),
            stop=asyncio.Event(),
            round_number=1,
        )
        self.assertEqual(overflow_step.event_status, "error")
        self.assertEqual(refresh_calls, 0)
        self.assertEqual(overflow_step.request.instructions, "初始系统指令")
        self.assertEqual(
            overflow_step.request.inline_notices, (dropped_notice, kept_tail_notice)
        )

    async def test_truncated_length_summary_is_rejected_and_preserves_usage(
        self,
    ) -> None:
        from virtualmate.agent.compaction.summarizer import generate_compaction_summary
        from virtualmate.agent.context import WorkspaceFileTracks
        from virtualmate.messages import Usage

        test_case = self

        class LengthSummaryModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                test_case.assertIsNone(request.max_output_tokens)
                yield ProviderResponseStartEvent(model="synthetic-model")
                yield ProviderTextDeltaEvent(delta="### 互动近况与约定\n被服务端截断")
                yield ProviderResponseEndEvent(
                    finish_reason="length",
                    message=AssistantSnapshot(
                        usage=Usage(
                            input_tokens=320, output_tokens=4096, cached_tokens=128
                        )
                    ),
                )

        result = await generate_compaction_summary(
            prefix=(_user("u-1", "一" * 400), _assistant("a-1", "二" * 400)),
            previous_summary=None,
            previous_summary_token_units=0,
            prefix_tokens=800,
            tracks=WorkspaceFileTracks(),
            policy=CompactionPolicy(
                trigger_tokens=100,
                keep_recent_tokens=10,
                min_keep_complete_turns=1,
                min_prefix_tokens=10,
            ),
            trigger="watermark",
            model=LengthSummaryModel(),
            stop=asyncio.Event(),
        )
        self.assertFalse(result.cancelled)
        self.assertEqual(result.rejected_reason, "truncated_summary")
        self.assertEqual(result.input_tokens, 320)
        self.assertEqual(result.output_tokens, 4096)
        self.assertEqual(result.cached_tokens, 128)
        self.assertEqual(result.resolved_model, "synthetic-model")

    async def test_compaction_selects_english_prompts_for_english_turns_and_ignores_english_tool_logs(
        self,
    ) -> None:
        from virtualmate.agent.compaction.summarizer import generate_compaction_summary
        from virtualmate.agent.context import WorkspaceFileTracks

        recorded: list[ModelInput] = []

        class RecordingSummaryModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded.append(request)
                yield ProviderResponseStartEvent(model="fixture-model")
                yield ProviderTextDeltaEvent(
                    delta="### Key Facts & User Decisions\n- Concise fact."
                )
                yield ProviderResponseEndEvent(
                    finish_reason="stop",
                    message=AssistantSnapshot(
                        usage=Usage(input_tokens=300, output_tokens=20)
                    ),
                )

        policy = CompactionPolicy(
            trigger_tokens=10,
            keep_recent_tokens=5,
            min_keep_complete_turns=1,
            min_prefix_tokens=1,
            min_gain_ratio=0.0,
        )
        en_prefix: tuple[Message, ...] = (
            _user(
                "u1",
                "Last April I traveled to Hawaii with my family for a week and explored Maui. "
                * 4,
            ),
            _assistant(
                "a1",
                "That sounds unforgettable! Which beaches or hikes stood out the most? "
                * 4,
            ),
        )

        model = RecordingSummaryModel()
        res_init = await generate_compaction_summary(
            prefix=en_prefix,
            previous_summary=None,
            previous_summary_token_units=0,
            prefix_tokens=300,
            tracks=WorkspaceFileTracks(),
            policy=policy,
            trigger="watermark",
            model=model,
            stop=asyncio.Event(),
        )
        self.assertIsNone(res_init.rejected_reason)
        self.assertEqual(recorded[0].instructions, COMPACTION_INITIAL_SYSTEM_PROMPT_EN)

        res_update = await generate_compaction_summary(
            prefix=en_prefix,
            previous_summary="### Key Facts & User Decisions\n- Prior baseline.",
            previous_summary_token_units=20,
            prefix_tokens=300,
            tracks=WorkspaceFileTracks(),
            policy=policy,
            trigger="watermark",
            model=model,
            stop=asyncio.Event(),
        )
        self.assertIsNone(res_update.rejected_reason)
        self.assertEqual(recorded[1].instructions, COMPACTION_UPDATE_SYSTEM_PROMPT_EN)

        zh_with_en_tool: tuple[Message, ...] = (
            _user("u1", "请帮我分析一下这份英文服务端异常堆栈日志"),
            ToolResultMessage(
                message_id="t1",
                tool_call_id="c1",
                name="read_file",
                content=(
                    TextContent(
                        text=(
                            "Traceback OperationalError database connection timeout in pool "
                            * 15
                        )
                    ),
                ),
                is_error=True,
            ),
            _assistant("a1", "看起来是数据库连接池等待超时。"),
        )
        res_zh = await generate_compaction_summary(
            prefix=zh_with_en_tool,
            previous_summary=None,
            previous_summary_token_units=0,
            prefix_tokens=500,
            tracks=WorkspaceFileTracks(),
            policy=policy,
            trigger="watermark",
            model=model,
            stop=asyncio.Event(),
        )
        self.assertIsNone(res_zh.rejected_reason)
        self.assertEqual(recorded[2].instructions, COMPACTION_INITIAL_SYSTEM_PROMPT)

        # Rolling compaction with short/ambiguous prefix falls back to previous_summary language ("en")
        ambiguous_en_prefix: tuple[Message, ...] = (
            _user("u2", "OK"),
            _assistant("a2", "Done!"),
        )
        res_roll_en = await generate_compaction_summary(
            prefix=ambiguous_en_prefix,
            previous_summary="### Key Facts & User Decisions\n- User is planning a summer trip to Portland with friends.",
            previous_summary_token_units=2000,
            prefix_tokens=300,
            tracks=WorkspaceFileTracks(),
            policy=policy,
            trigger="watermark",
            model=model,
            stop=asyncio.Event(),
        )
        self.assertIsNone(res_roll_en.rejected_reason)
        self.assertEqual(recorded[3].instructions, COMPACTION_UPDATE_SYSTEM_PROMPT_EN)


if __name__ == "__main__":
    unittest.main()
