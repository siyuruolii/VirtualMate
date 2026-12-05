"""覆盖 tool_search 元工具、CJK 分词打分、精确加载、自动隐藏、fail-closed 拦截与尾部追加保缓存。"""

from __future__ import annotations

import asyncio
import json
import unittest
from collections.abc import AsyncGenerator
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from virtualmate.adapters._provider_events import (
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import ModelInput, ToolDefinition
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    TOOL_SEARCH_TOOL,
    AgentEndEvent,
    AgentEvent,
    RoleProfile,
    RunPermissionPolicy,
    Tool,
    ToolMetadata,
    build_instructions,
    default_permission_policy,
    filter_permitted_tools,
    local_time_tool,
    read_file_tool,
    should_expose_tool_search,
    tool_search_tool,
)
from virtualmate.agent.loop import run_agent_loop
from virtualmate.agent.memory import (
    HistorySearchItem,
    MemorySaveResult,
    MemorySearchItem,
)
from virtualmate.agent.permission import Deny, RunSecurityState, evaluate_decision
from virtualmate.agent.provider_events import AssistantSnapshot
from virtualmate.agent.tool import StopSignal, ToolProgress, build_tool_parameters
from virtualmate.agent.tools._tool_catalog import (
    normalize_search_tokens,
    search_tool_catalog,
    select_tools_from_catalog,
    tool_search_visibility_scope,
)
from virtualmate.application._tool_assembly import assemble_turn_tools
from virtualmate.messages import (
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    UserMessage,
    message_text,
)
from virtualmate.settings import GlobalCapabilitySettings


class _EchoInput(BaseModel):
    """用于构造测试延迟工具的严格输入模型。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    value: str = Field(default="ok", min_length=1, description="输入内容。")


class _ScriptedModel(StreamingProvider):
    """按预设轮次输出工具调用或文本，记录每轮 ModelInput 以便校验工具前缀稳定。"""

    def __init__(self, rounds: list[tuple[ToolCallContent, ...] | str]) -> None:
        self._rounds = rounds
        self.requests: list[ModelInput] = []

    async def _stream_provider_events(
        self, request: ModelInput
    ) -> AsyncGenerator[ProviderEvent]:
        reply = self._rounds[len(self.requests)]
        self.requests.append(request)
        yield ProviderResponseStartEvent(model="fixture")
        if isinstance(reply, str):
            yield ProviderTextDeltaEvent(delta=reply)
            yield ProviderResponseEndEvent(
                finish_reason="stop", message=AssistantSnapshot()
            )
        else:
            for item in reply:
                yield ProviderToolCallEvent(tool_call=item)
            yield ProviderResponseEndEvent(
                finish_reason="tool_calls", message=AssistantSnapshot()
            )


class _DummyMemoryStore:
    """用于装配测试的最小记忆存储桩。"""

    def save(self, **_kwargs: object) -> MemorySaveResult:
        raise NotImplementedError

    def archive(self, memory_id: str) -> str:
        raise NotImplementedError

    def search(self, *_args: object, **_kwargs: object) -> list[MemorySearchItem]:
        raise NotImplementedError


class _DummyHistoryReader:
    """用于装配测试的最小历史检索桩。"""

    def search_history(
        self, *_args: object, **_kwargs: object
    ) -> tuple[HistorySearchItem, ...]:
        raise NotImplementedError


def _make_tool(
    name: str,
    *,
    description: str,
    always_on: bool = False,
    domain: str = "core",
    source: str = "builtin",
    search_hint: tuple[str, ...] = (),
    executed: list[str] | None = None,
) -> Tool:
    """构造带可控元数据的测试工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _stop: StopSignal | None = None,
    ) -> ToolResult:
        parsed = _EchoInput.model_validate(arguments)
        if executed is not None:
            executed.append(name)
        return ToolResult.from_text(f"{name}:{parsed.value}")

    return Tool(
        ToolDefinition(
            name=name,
            description=description,
            parameters=build_tool_parameters(_EchoInput),
        ),
        execute,
        ToolMetadata(
            domain=domain,  # type: ignore[arg-type]
            risk_level="L0",
            source=source,  # type: ignore[arg-type]
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            always_on=always_on,
            search_hint=search_hint,
            idempotency="read_only",
        ),
        input_model=_EchoInput,
    )


async def _collect_loop(
    context: ModelInput,
    model: _ScriptedModel,
    registered_tools: tuple[Tool, ...],
    *,
    policy: RunPermissionPolicy | None = None,
) -> tuple[list[AgentEvent], list[ToolResultMessage]]:
    """运行 agent_loop 并收集全部事件与 ToolResultMessage。"""
    events: list[AgentEvent] = []
    tool_messages: list[ToolResultMessage] = []
    stop = asyncio.Event()
    async for event in run_agent_loop(
        context,
        model,
        "run-tool-search",
        stop,
        registered_tools,
        policy=policy,
    ):
        events.append(event)
        if isinstance(event, AgentEndEvent):
            for msg in event.messages:
                if isinstance(msg, ToolResultMessage):
                    tool_messages.append(msg)
    return events, tool_messages


class ToolCatalogScoringTest(unittest.TestCase):
    """验证零依赖关键词、CJK bigram/unigram 归一化、加权打分与 select 精确加载解析。"""

    def test_normalizer_extracts_keywords_bigrams_and_unigrams(self) -> None:
        self.assertEqual(
            normalize_search_tokens("Send_Email 日程管理 图"),
            ("send", "email", "日程", "程管", "管理", "图"),
        )
        self.assertEqual(
            normalize_search_tokens("读图", include_multi_cjk_unigrams=True),
            ("读图", "读", "图"),
        )

    def test_weighted_scoring_and_tie_break(self) -> None:
        exact_builtin = _make_tool(
            "calendar_create",
            description="Create entry",
        )
        exact_external = _make_tool(
            "calendar_sync",
            description="Sync entry",
            source="external",
        )
        partial_builtin = _make_tool(
            "mycalendar_list",
            description="List entry",
        )
        partial_external = _make_tool(
            "extcalendar_list",
            description="List entry",
            source="external",
        )
        hint_tool = _make_tool(
            "event_tool",
            description="Generic tool",
            search_hint=("calendar",),
        )
        desc_tool = _make_tool(
            "misc_tool",
            description="Manage calendar items",
        )
        tie_b = _make_tool("beta_tool", description="Alpha keyword")
        tie_a = _make_tool("alpha_tool", description="Alpha keyword")
        search_self = tool_search_tool()

        catalog = (
            desc_tool,
            hint_tool,
            partial_builtin,
            partial_external,
            exact_builtin,
            exact_external,
            search_self,
            tie_b,
            tie_a,
        )

        hits = search_tool_catalog("calendar", catalog, top_k=10)
        self.assertEqual(
            [(hit.tool.definition.name, hit.score) for hit in hits],
            [
                ("calendar_sync", 12),
                ("calendar_create", 10),
                ("extcalendar_list", 6),
                ("mycalendar_list", 5),
                ("event_tool", 4),
                ("misc_tool", 2),
            ],
        )

        tie_hits = search_tool_catalog("alpha", (tie_b, tie_a), top_k=5)
        self.assertEqual(
            [hit.tool.definition.name for hit in tie_hits],
            ["alpha_tool", "beta_tool"],
        )

        # Full name substring across underscores (+3)
        sub_tool = _make_tool("xab_cdy", description="Other")
        sub_hits = search_tool_catalog("ab_cd", (sub_tool,), top_k=5)
        self.assertEqual(len(sub_hits), 1)
        self.assertEqual(
            sub_hits[0].score, 13
        )  # ab partial(5) + cd partial(5) + ab_cd full(3)

        # tool_search itself is never returned in search results
        self.assertEqual(
            search_tool_catalog("tool_search", (search_self,), top_k=5),
            (),
        )

    def test_cjk_bigram_precision_and_unigram_fallback(self) -> None:
        mail_tool = _make_tool(
            "mail_send",
            description="发送电子邮件给联系人",
            search_hint=("邮件",),
        )
        file_tool = _make_tool(
            "archive_extract",
            description="解压本地文件目录",
        )
        image_tool = _make_tool(
            "image_inspect",
            description="读取图片像素信息",
        )

        # Bigram match stays precise without single-char "件" false positive
        mail_hits = search_tool_catalog("邮件", (mail_tool, file_tool), top_k=5)
        self.assertEqual([h.tool.definition.name for h in mail_hits], ["mail_send"])

        # Single-char CJK query matches directly
        single_hits = search_tool_catalog("图", (image_tool, file_tool), top_k=5)
        self.assertEqual(
            [h.tool.definition.name for h in single_hits], ["image_inspect"]
        )

        # Abbreviated multi-char CJK query falls back to unigrams ("读图" -> "读取图片")
        abbr_hits = search_tool_catalog("读图", (image_tool, file_tool), top_k=5)
        self.assertEqual([h.tool.definition.name for h in abbr_hits], ["image_inspect"])

    def test_select_parser(self) -> None:
        tool_a = _make_tool("alpha_tool", description="Alpha")
        tool_b = _make_tool("beta_tool", description="Beta")
        matched, already_loaded, missing = select_tools_from_catalog(
            "Select: alpha_tool, beta_tool , alpha_tool, ghost_tool",
            (tool_a, tool_b, tool_search_tool()),
            visible_names=frozenset({"beta_tool", TOOL_SEARCH_TOOL}),
        )
        self.assertEqual([t.definition.name for t in matched], ["alpha_tool"])
        self.assertEqual(already_loaded, ("beta_tool",))
        self.assertEqual(missing, ("ghost_tool",))


class ToolSearchToolExecutionTest(unittest.IsolatedAsyncioTestCase):
    """验证 tool_search 工具契约、严格参数校验与可见性作用域。"""

    async def test_tool_search_metadata_and_schema_validation(self) -> None:
        tool = tool_search_tool()
        self.assertEqual(tool.definition.name, "tool_search")
        self.assertEqual(tool.metadata.domain, "core")
        self.assertEqual(tool.metadata.risk_level, "L0")
        self.assertEqual(tool.metadata.source, "builtin")
        self.assertFalse(tool.metadata.requires_approval_always)
        self.assertEqual(tool.metadata.content_trust, "trusted")
        self.assertFalse(tool.metadata.mutates_workspace)
        self.assertTrue(tool.metadata.always_on)
        self.assertEqual(tool.metadata.idempotency, "read_only")

        assert tool.input_model is not None
        with self.assertRaises(ValidationError):
            tool.input_model.model_validate({"query": ""})
        with self.assertRaises(ValidationError):
            tool.input_model.model_validate({"query": "ok", "top_k": 11})
        with self.assertRaises(ValidationError):
            tool.input_model.model_validate({"query": "ok", "extra": 1})

    async def test_tool_search_scope_returns_structured_json_and_metadata(self) -> None:
        tool = tool_search_tool()
        deferred_a = _make_tool(
            "calendar_create",
            description="创建新的日程事件",
            search_hint=("日程", "calendar"),
        )
        deferred_b = _make_tool(
            "mail_send",
            description="发送邮件",
            search_hint=("邮件",),
        )
        always_time = local_time_tool()
        catalog = (always_time, tool, deferred_a, deferred_b)

        with tool_search_visibility_scope(
            catalog=catalog,
            visible_names=frozenset({always_time.definition.name, TOOL_SEARCH_TOOL}),
        ):
            result = await tool.execute(
                {"query": "日程", "top_k": 5}, lambda _c: None, None
            )
            payload = json.loads(result.content[0].text)
            self.assertEqual(payload["unlocked"], ["calendar_create"])
            self.assertEqual(payload["already_loaded"], [])
            self.assertEqual(len(payload["matched"]), 1)
            self.assertEqual(payload["matched"][0]["name"], "calendar_create")
            self.assertIn("tip", payload)
            self.assertIn("next_action", payload)
            self.assertEqual(
                result.metadata,
                {"unlocked_tools": ["calendar_create"], "matched_count": 1},
            )

        # When calendar_create is already visible, select reports already_loaded
        with tool_search_visibility_scope(
            catalog=catalog,
            visible_names=frozenset(
                {always_time.definition.name, TOOL_SEARCH_TOOL, "calendar_create"}
            ),
        ):
            result2 = await tool.execute(
                {"query": "select:calendar_create,mail_send,unknown_x"},
                lambda _c: None,
                None,
            )
            payload2 = json.loads(result2.content[0].text)
            self.assertEqual(payload2["unlocked"], ["mail_send"])
            self.assertEqual(payload2["already_loaded"], ["calendar_create"])
            self.assertEqual(payload2["missing"], ["unknown_x"])
            self.assertEqual(
                result2.metadata,
                {"unlocked_tools": ["mail_send"], "matched_count": 2},
            )


class ToolSearchRuntimeAndPermissionTest(unittest.IsolatedAsyncioTestCase):
    """验证自动隐藏、暴露、fail-closed 拦截、尾部追加保缓存与权限隔离。"""

    def test_auto_hide_and_exposure_in_assembly_and_instructions(self) -> None:
        settings = GlobalCapabilitySettings()
        role = RoleProfile(name="小星", soul="敏锐务实")
        memory_store = _DummyMemoryStore()
        history_reader = _DummyHistoryReader()
        user_msg = UserMessage(message_id="u1", content=(TextContent(text="你好"),))

        # 0 deferred tools -> tool_search must be hidden even if passed in extra_tools
        no_deferred = assemble_turn_tools(
            global_settings=settings,
            project_root=None,
            memory_store=memory_store,  # type: ignore[arg-type]
            history_reader=history_reader,
            history=(user_msg,),
            extra_tools=(tool_search_tool(),),
        )
        self.assertFalse(should_expose_tool_search(no_deferred.tools))
        self.assertNotIn(
            TOOL_SEARCH_TOOL,
            [t.definition.name for t in no_deferred.tools],
        )
        no_search_instructions = build_instructions(
            role,
            tool_names=tuple(t.definition.name for t in no_deferred.tools),
            tool_metadata=tuple(t.metadata for t in no_deferred.tools),
        )
        self.assertNotIn("tool_search", no_search_instructions)

        # With permitted deferred tool -> tool_search auto-registered right after get_local_time
        deferred_core = _make_tool(
            "calendar_create", description="创建日程", always_on=False, domain="core"
        )
        with_deferred = assemble_turn_tools(
            global_settings=settings,
            project_root=None,
            memory_store=memory_store,  # type: ignore[arg-type]
            history_reader=history_reader,
            history=(user_msg,),
            extra_tools=(deferred_core,),
        )
        self.assertTrue(should_expose_tool_search(with_deferred.tools))
        names = [t.definition.name for t in with_deferred.tools]
        self.assertEqual(names[:2], ["get_local_time", "tool_search"])
        self.assertIn("calendar_create", names)

        with_search_instructions = build_instructions(
            role,
            tool_names=("get_local_time", TOOL_SEARCH_TOOL),
        )
        self.assertIn("tool_search", with_search_instructions)

    def test_permission_evaluator_fail_closed_tool_not_loaded(self) -> None:
        deferred = _make_tool(
            "calendar_create", description="创建日程", always_on=False
        )
        disabled_web_deferred = _make_tool(
            "web_extra", description="网页扩展", always_on=False, domain="web"
        )
        external_deferred = _make_tool(
            "mcp_extra", description="外部扩展", always_on=False, source="external"
        )
        tools = {
            "get_local_time": local_time_tool(),
            "calendar_create": deferred,
            "web_extra": disabled_web_deferred,
            "mcp_extra": external_deferred,
        }
        policy = RunPermissionPolicy(
            enabled_domains=frozenset({"core"}),
            allow_external_tools=False,
        )

        deny_unloaded, _ = evaluate_decision(
            "calendar_create",
            "c1",
            {"value": "meeting"},
            tools,
            policy,
            RunSecurityState(),
            loaded_tool_names=frozenset({"get_local_time", TOOL_SEARCH_TOOL}),
        )
        self.assertIsInstance(deny_unloaded, Deny)
        assert isinstance(deny_unloaded, Deny)
        self.assertEqual(deny_unloaded.code, "tool_not_loaded")
        self.assertEqual(deny_unloaded.error_type, "denied")
        self.assertIn("select:calendar_create", deny_unloaded.reason)

        # Disabled domain / external tools fail with domain_disabled / external_disabled, not tool_not_loaded
        deny_domain, _ = evaluate_decision(
            "web_extra",
            "c2",
            {"value": "x"},
            tools,
            policy,
            loaded_tool_names=frozenset({"get_local_time"}),
        )
        assert isinstance(deny_domain, Deny)
        self.assertEqual(deny_domain.code, "domain_disabled")

        deny_ext, _ = evaluate_decision(
            "mcp_extra",
            "c3",
            {"value": "x"},
            tools,
            policy,
            loaded_tool_names=frozenset({"get_local_time"}),
        )
        assert isinstance(deny_ext, Deny)
        self.assertEqual(deny_ext.code, "external_disabled")

    async def test_loop_hides_tool_search_when_zero_deferred_tools(self) -> None:
        model = _ScriptedModel(["你好！"])
        context = ModelInput(
            instructions="test",
            messages=(UserMessage(message_id="u1", content=(TextContent(text="hi"),)),),
        )
        await _collect_loop(
            context,
            model,
            (local_time_tool(), tool_search_tool()),
        )
        self.assertEqual(
            [tool.name for tool in model.requests[0].tools],
            ["get_local_time"],
        )

    async def test_loop_fail_closed_and_tail_append_preserves_prefix(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            executed: list[str] = []
            # Note: alpha_tool sorts alphabetically before zeta_tool, so unlocking zeta first
            # and alpha second verifies strict tail-append rather than re-sorting.
            zeta_tool = _make_tool(
                "zeta_tool",
                description="管理日程安排",
                always_on=False,
                search_hint=("日程",),
                executed=executed,
            )
            alpha_tool = _make_tool(
                "alpha_tool",
                description="发送外部通知",
                always_on=False,
                search_hint=("通知",),
                executed=executed,
            )
            registered = (
                local_time_tool(),
                read_file_tool(ws),
                zeta_tool,
                alpha_tool,
            )
            policy = default_permission_policy(registered)

            model = _ScriptedModel(
                [
                    # Round 1: hallucinate unloaded tool directly -> denied with tool_not_loaded
                    (
                        ToolCallContent(
                            tool_call_id="c1",
                            name="zeta_tool",
                            arguments={"value": "early"},
                        ),
                    ),
                    # Round 2: discover zeta_tool via keyword search
                    (
                        ToolCallContent(
                            tool_call_id="c2",
                            name="tool_search",
                            arguments={"query": "日程"},
                        ),
                    ),
                    # Round 3: execute unlocked zeta_tool & select alpha_tool
                    (
                        ToolCallContent(
                            tool_call_id="c3",
                            name="zeta_tool",
                            arguments={"value": "ok1"},
                        ),
                        ToolCallContent(
                            tool_call_id="c4",
                            name="tool_search",
                            arguments={"query": "select:alpha_tool,zeta_tool"},
                        ),
                    ),
                    # Round 4: execute alpha_tool & repeat search to ensure no duplicates
                    (
                        ToolCallContent(
                            tool_call_id="c5",
                            name="alpha_tool",
                            arguments={"value": "ok2"},
                        ),
                    ),
                    "全部完成。",
                ]
            )
            context = ModelInput(
                instructions="test",
                messages=(
                    UserMessage(
                        message_id="u1", content=(TextContent(text="测试延迟工具"),)
                    ),
                ),
            )
            _events, tool_messages = await _collect_loop(
                context,
                model,
                registered,
                policy=policy,
            )

        # Round 1: only always_on prefix + tool_search (no deferred tools)
        r1_names = [t.name for t in model.requests[0].tools]
        self.assertEqual(r1_names, ["get_local_time", "tool_search", "read_file"])

        # Direct unloaded call failed fail-closed
        self.assertTrue(tool_messages[0].is_error)
        self.assertEqual(tool_messages[0].metadata.get("veto_code"), "tool_not_loaded")

        # Round 2: still same tools before tool_search ran
        self.assertEqual([t.name for t in model.requests[1].tools], r1_names)

        # Round 3: zeta_tool appended strictly at tail, prefix unchanged
        r3_names = [t.name for t in model.requests[2].tools]
        self.assertEqual(
            r3_names, ["get_local_time", "tool_search", "read_file", "zeta_tool"]
        )
        self.assertEqual(r3_names[: len(r1_names)], r1_names)

        # select:alpha_tool,zeta_tool sees zeta_tool is already_loaded and only unlocks alpha_tool
        select_payload = json.loads(message_text(tool_messages[3]))
        self.assertEqual(select_payload["unlocked"], ["alpha_tool"])
        self.assertEqual(select_payload["already_loaded"], ["zeta_tool"])

        # Round 4: alpha_tool appended strictly after zeta_tool (not re-sorted before zeta_tool)
        r4_names = [t.name for t in model.requests[3].tools]
        self.assertEqual(
            r4_names,
            ["get_local_time", "tool_search", "read_file", "zeta_tool", "alpha_tool"],
        )
        self.assertEqual(executed, ["zeta_tool", "alpha_tool"])

    async def test_permission_filtering_excludes_disabled_and_external_deferred_tools(
        self,
    ) -> None:
        disabled_web_deferred = _make_tool(
            "web_secret_search",
            description="隐藏网页搜索",
            always_on=False,
            domain="web",
        )
        external_deferred = _make_tool(
            "mcp_calendar",
            description="外部日历",
            always_on=False,
            domain="core",
            source="external",
        )
        permitted_deferred = _make_tool(
            "local_notes",
            description="本地便签检索",
            always_on=False,
            domain="core",
        )

        # When ONLY disabled/external deferred tools exist, tool_search auto-hides
        restricted_policy = RunPermissionPolicy(
            enabled_domains=frozenset({"core"}),
            allow_external_tools=False,
        )
        restricted_permitted = filter_permitted_tools(
            (local_time_tool(), disabled_web_deferred, external_deferred),
            restricted_policy,
        )
        self.assertFalse(should_expose_tool_search(restricted_permitted))

        # When a permitted deferred tool exists alongside disabled/external ones,
        # tool_search cannot discover or select:unlock the disabled/external ones
        registered = (
            local_time_tool(),
            disabled_web_deferred,
            external_deferred,
            permitted_deferred,
        )
        model = _ScriptedModel(
            [
                (
                    ToolCallContent(
                        tool_call_id="c1",
                        name="tool_search",
                        arguments={"query": "网页"},
                    ),
                    ToolCallContent(
                        tool_call_id="c2",
                        name="tool_search",
                        arguments={
                            "query": "select:web_secret_search,mcp_calendar,local_notes"
                        },
                    ),
                ),
                "done",
            ]
        )
        context = ModelInput(
            instructions="test",
            messages=(
                UserMessage(message_id="u1", content=(TextContent(text="test"),)),
            ),
        )
        _events, tool_messages = await _collect_loop(
            context,
            model,
            registered,
            policy=restricted_policy,
        )

        kw_payload = json.loads(message_text(tool_messages[0]))
        self.assertEqual(kw_payload["matched"], [])
        self.assertEqual(kw_payload["unlocked"], [])

        sel_payload = json.loads(message_text(tool_messages[1]))
        self.assertEqual(sel_payload["unlocked"], ["local_notes"])
        self.assertEqual(sel_payload["missing"], ["web_secret_search", "mcp_calendar"])
        self.assertEqual(
            [t.name for t in model.requests[1].tools],
            ["get_local_time", "tool_search", "local_notes"],
        )
