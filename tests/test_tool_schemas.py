"""内置工具 Schema 纯净子集、SSOT、字段级校验反馈与执行契约测试。"""

import asyncio
import json
import re
import unittest
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

import virtualmate.agent.permission.evaluator as evaluator_mod
from virtualmate.adapters.provider import ToolDefinition
from virtualmate.agent import (
    Tool,
    ToolMetadata,
    local_time_tool,
    memory_tools,
    web_tools,
    workspace_read_tools,
    workspace_write_tools,
)
from virtualmate.agent.memory import (
    ConsolidationApplyResult,
    ConsolidationArchiveRequest,
    ConsolidationMergeRequest,
    HistorySearchItem,
    Memory,
    MemoryCategory,
    MemorySaveResult,
    MemorySearchItem,
)
from virtualmate.agent.permission import (
    Allow,
    Deny,
    RunPermissionPolicy,
    evaluate_decision,
)
from virtualmate.agent.tool import (
    StopSignal,
    ToolProgress,
    build_tool_parameters,
    format_validation_error,
    with_intent_schema,
)
from virtualmate.agent.tool_execution import ToolCallOutcome, execute_tool
from virtualmate.agent.tools import bash_tool
from virtualmate.messages import ToolCallContent, ToolResult, message_text

_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_CAMEL_CASE_ALLOWLIST = frozenset({("edit_file", "oldText"), ("edit_file", "newText")})
_FORBIDDEN_SCHEMA_KEYS = frozenset(
    {"title", "$defs", "$ref", "anyOf", "oneOf", "allOf"}
)
_BASELINE_SERIALIZED_CHARS = 11200


class _StubMemoryStore:
    """满足 MemoryStore 协议的最小测试桩，仅用于装配记忆工具。"""

    def list_active(self) -> tuple[Memory, ...]:
        return ()

    def active_count(self) -> int:
        return 0

    def save(
        self,
        *,
        text: str,
        category: MemoryCategory,
        keywords: Sequence[str] = (),
        replaces_ids: Sequence[str] = (),
        pinned: bool = False,
        expires_at: str | None = None,
        ttl_days: int | None = None,
        source_entry_id: str | None = None,
    ) -> MemorySaveResult:
        del (
            text,
            category,
            keywords,
            replaces_ids,
            pinned,
            expires_at,
            ttl_days,
            source_entry_id,
        )
        raise NotImplementedError

    def archive(self, memory_id: str) -> str:
        del memory_id
        raise NotImplementedError

    def search(
        self,
        query: str | None = None,
        *,
        category: MemoryCategory | None = None,
        include_archived: bool = False,
        limit: int = 5,
    ) -> tuple[MemorySearchItem, ...]:
        del query, category, include_archived, limit
        raise NotImplementedError

    def apply_consolidation(
        self,
        *,
        merges: Sequence[ConsolidationMergeRequest],
        archives: Sequence[ConsolidationArchiveRequest],
    ) -> ConsolidationApplyResult:
        del merges, archives
        raise NotImplementedError


class _StubHistoryReader:
    """满足 HistoryReader 协议的最小测试桩，仅用于装配历史检索工具。"""

    def search_history(
        self,
        query: str,
        *,
        limit: int = 5,
        context_window: int = 1,
    ) -> tuple[HistorySearchItem, ...]:
        del query, limit, context_window
        raise NotImplementedError


def _collect_all_15_tools(workspace: Path) -> tuple[Tool, ...]:
    return (
        local_time_tool(),
        *memory_tools(_StubMemoryStore(), _StubHistoryReader()),
        *workspace_read_tools(workspace),
        *workspace_write_tools(workspace),
        *web_tools(),
        bash_tool(workspace),
    )


def _walk_schema_nodes(
    node: object, *, path: str
) -> list[tuple[str, dict[str, object]]]:
    nodes: list[tuple[str, dict[str, object]]] = []
    if not isinstance(node, dict):
        return nodes
    nodes.append((path, node))
    props = node.get("properties")
    if isinstance(props, dict):
        for prop_name, prop_schema in props.items():
            nodes.extend(_walk_schema_nodes(prop_schema, path=f"{path}.{prop_name}"))
    items = node.get("items")
    if isinstance(items, dict):
        nodes.extend(_walk_schema_nodes(items, path=f"{path}[]"))
    return nodes


class _TitleFieldModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str = Field(min_length=1, description="用户自定义标题字段。")


class _LiteralCfg(BaseModel):
    """嵌套封闭模型，用于测试字典字面量 default 与 examples 保留。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    title: str = Field(description="配置标题。")
    type: str = Field(description="配置类型。")


class _LiteralMetadataModel(BaseModel):
    """包含字典/列表字面量 default 与 examples，用于验证编译器不会误改字面量值。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    cfg: _LiteralCfg = Field(
        default=_LiteralCfg(title="keep_me", type="object"),
        examples=[{"title": "ex_title", "type": "object"}],
        description="示例配置对象。",
    )


class _MissingExtraForbidModel(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str = Field(description="名称。")


class _MissingStrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="名称。")


class _OpenNestedItem(BaseModel):
    """未声明 extra='forbid' 的嵌套模型，应被编译器显式拒绝。"""

    value: str = Field(description="值。")


class _OpenNestedOuterModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    items: list[_OpenNestedItem] = Field(description="条目。")


class ToolSchemaContractTests(unittest.TestCase):
    def test_all_15_builtin_tools_use_ssot_and_clean_schema_subset(self) -> None:
        self.assertFalse(hasattr(evaluator_mod, "_BUILTIN_INPUT_SCHEMAS"))
        with TemporaryDirectory() as tmp:
            tools = _collect_all_15_tools(Path(tmp))
            self.assertEqual(len(tools), 15)

            total_projected_chars = 0
            for tool in tools:
                tool_name = tool.definition.name
                self.assertRegex(
                    tool_name, _SNAKE_CASE_RE, f"{tool_name} 必须使用 snake_case"
                )
                self.assertIsNotNone(
                    tool.input_model,
                    f"{tool_name} 必须绑定 input_model 作为单一真相源",
                )
                assert tool.input_model is not None
                self.assertEqual(
                    tool.input_model.model_config.get("extra"),
                    "forbid",
                    f"{tool_name} input_model 必须声明 extra='forbid'",
                )
                self.assertIs(
                    tool.input_model.model_config.get("strict"),
                    True,
                    f"{tool_name} input_model 必须声明 strict=True",
                )
                self.assertEqual(
                    tool.definition.parameters,
                    build_tool_parameters(tool.input_model),
                    f"{tool_name} definition.parameters 必须由 build_tool_parameters 生成",
                )
                self.assertGreater(len(tool.definition.description), 0)
                self.assertLessEqual(
                    len(tool.definition.description),
                    160,
                    f"{tool_name} 顶层 description 超过 160 字符",
                )

                projected = with_intent_schema(tool.definition)
                for variant_label, definition in (
                    ("raw", tool.definition),
                    ("projected", projected),
                ):
                    params = definition.parameters
                    ctx = f"{definition.name} ({variant_label})"
                    self.assertEqual(params.get("type"), "object", ctx)
                    self.assertIs(params.get("additionalProperties"), False, ctx)
                    self.assertIsInstance(params.get("required"), list, ctx)
                    self.assertNotIn("description", params, ctx)

                    for node_path, node in _walk_schema_nodes(params, path=ctx):
                        for forbidden in _FORBIDDEN_SCHEMA_KEYS:
                            self.assertNotIn(
                                forbidden, node, f"{node_path} 不应包含 {forbidden}"
                            )
                        if "default" in node:
                            self.assertIsNotNone(
                                node["default"], f"{node_path} 不应包含 default: null"
                            )
                        if node.get("type") == "object":
                            self.assertIsInstance(
                                node.get("properties"), dict, node_path
                            )
                            self.assertIsInstance(node.get("required"), list, node_path)
                            self.assertIs(
                                node.get("additionalProperties"), False, node_path
                            )
                            if node_path == ctx or node_path.endswith("[]"):
                                self.assertNotIn(
                                    "description",
                                    node,
                                    f"{node_path} 不应泄漏输入模型类 docstring",
                                )
                        props = node.get("properties")
                        if isinstance(props, dict):
                            for prop_name, prop_schema in props.items():
                                if (tool_name, prop_name) not in _CAMEL_CASE_ALLOWLIST:
                                    self.assertRegex(
                                        prop_name,
                                        _SNAKE_CASE_RE,
                                        f"{node_path}.{prop_name} 必须使用 snake_case",
                                    )
                                self.assertIsInstance(
                                    prop_schema, dict, f"{node_path}.{prop_name}"
                                )
                                assert isinstance(prop_schema, dict)
                                desc = prop_schema.get("description")
                                self.assertIsInstance(
                                    desc,
                                    str,
                                    f"{node_path}.{prop_name} 缺少 description",
                                )
                                assert isinstance(desc, str)
                                self.assertTrue(
                                    _CHINESE_RE.search(desc),
                                    f"{node_path}.{prop_name} description 应包含中文：{desc!r}",
                                )

                payload = {
                    "type": "function",
                    "function": {
                        "name": projected.name,
                        "description": projected.description,
                        "parameters": projected.parameters,
                    },
                }
                total_projected_chars += len(json.dumps(payload, ensure_ascii=False))

            self.assertLess(total_projected_chars, _BASELINE_SERIALIZED_CHARS)

    def test_build_tool_parameters_preserves_property_named_title_and_literals_and_rejects_open_models(
        self,
    ) -> None:
        params = build_tool_parameters(_TitleFieldModel)
        props = params["properties"]
        assert isinstance(props, dict)
        self.assertIn("title", props)
        self.assertNotIn("title", params)
        title_schema = props["title"]
        assert isinstance(title_schema, dict)
        self.assertNotIn("title", title_schema)
        self.assertEqual(title_schema.get("description"), "用户自定义标题字段。")

        literal_params = build_tool_parameters(_LiteralMetadataModel)
        literal_props = literal_params["properties"]
        assert isinstance(literal_props, dict)
        cfg_schema = literal_props["cfg"]
        assert isinstance(cfg_schema, dict)
        self.assertEqual(
            cfg_schema.get("default"), {"title": "keep_me", "type": "object"}
        )
        self.assertEqual(
            cfg_schema.get("examples"), [{"title": "ex_title", "type": "object"}]
        )

        with self.assertRaises(ValueError):
            build_tool_parameters(_MissingExtraForbidModel)
        with self.assertRaises(ValueError):
            build_tool_parameters(_MissingStrictModel)
        with self.assertRaises(ValueError):
            build_tool_parameters(_OpenNestedOuterModel)

    def test_format_validation_error_covers_common_cases_without_echoing_secrets(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            tools = {t.definition.name: t for t in _collect_all_15_tools(Path(tmp))}
            save_model = tools["save_memory"].input_model
            edit_model = tools["edit_file"].input_model
            bash_model = tools["bash"].input_model
            assert save_model and edit_model and bash_model

            secret = "sk-super-secret-value-987654"

            msg_raw = format_validation_error(
                _capture_validation_error(bash_model, {"_raw_arguments": "{"}),
                {"_raw_arguments": "{"},
            )
            self.assertIn("合法的 JSON 对象", msg_raw)

            msg_missing_and_extra = format_validation_error(
                _capture_validation_error(
                    save_model, {"category": "note", "unknown_flag": secret}
                )
            )
            self.assertIn("缺少必填参数 text", msg_missing_and_extra)
            self.assertIn("包含未声明参数 unknown_flag", msg_missing_and_extra)
            self.assertNotIn(secret, msg_missing_and_extra)

            msg_enum_and_truncation = format_validation_error(
                _capture_validation_error(
                    save_model,
                    {
                        "text": secret,
                        "category": "bad_cat",
                        "ttl_days": 999,
                        "pinned": "yes",
                        "keywords": [f"k{i}" for i in range(9)],
                    },
                )
            )
            self.assertIn("category 取值无效", msg_enum_and_truncation)
            self.assertIn("keywords 最多允许 8 项", msg_enum_and_truncation)
            self.assertIn("pinned 必须是布尔值", msg_enum_and_truncation)
            self.assertIn("另有 1 项错误", msg_enum_and_truncation)
            self.assertNotIn(secret, msg_enum_and_truncation)

            msg_ttl = format_validation_error(
                _capture_validation_error(
                    save_model,
                    {"text": secret, "category": "note", "ttl_days": 999},
                )
            )
            self.assertIn("ttl_days 不能大于 365", msg_ttl)
            self.assertNotIn(secret, msg_ttl)

            msg_nested = format_validation_error(
                _capture_validation_error(
                    edit_model,
                    {
                        "path": "a.txt",
                        "edits": [{"oldText": "", "newText": "x"}],
                    },
                )
            )
            self.assertIn("edits.0.oldText 不能为空", msg_nested)

            msg_gt = format_validation_error(
                _capture_validation_error(
                    bash_model,
                    {"cwd": ".", "command": "echo hi", "timeout": 0},
                )
            )
            self.assertIn("timeout 必须大于 0", msg_gt)

            # Secret-like or oversized extra key names must be scrubbed and bounded
            secret_key = "sk-proj-leaktest1234567890abcdef"
            bearer_key = "Bearer SuperSecretToken12345"
            long_key = "k" * 200
            msg_key_scrub = format_validation_error(
                _capture_validation_error(
                    edit_model,
                    {
                        "path": "a.txt",
                        "edits": [
                            {"oldText": "a", "newText": "b", bearer_key: 1},
                        ],
                        secret_key: "1",
                        long_key: "2",
                    },
                )
            )
            self.assertNotIn(secret_key, msg_key_scrub)
            self.assertNotIn("SuperSecretToken12345", msg_key_scrub)
            self.assertIn("<REDACTED>", msg_key_scrub)
            self.assertLess(len(msg_key_scrub), 220)

            # Multi-key object containing unexpected _raw_arguments reports real field errors
            read_model = tools["read_file"].input_model
            assert read_model is not None
            msg_multi_raw = format_validation_error(
                _capture_validation_error(
                    read_model,
                    {"path": "", "_raw_arguments": "x"},
                ),
                {"path": "", "_raw_arguments": "x"},
            )
            self.assertNotIn("合法的 JSON 对象", msg_multi_raw)
            self.assertIn("path 不能为空", msg_multi_raw)
            self.assertIn("包含未声明参数 _raw_arguments", msg_multi_raw)

    def test_optional_null_and_field_level_errors_through_evaluator_and_execute_tool(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "note.txt").write_text("hello\n", encoding="utf-8")
            tools = {t.definition.name: t for t in _collect_all_15_tools(ws)}
            policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {"core", "memory", "workspace_read", "workspace_write", "web"}
                ),
                workspace_root=ws,
            )

            # Flattened optional nullable fields still accept explicit None at runtime
            allow_read, _ = evaluate_decision(
                "read_file",
                "c1",
                {"path": "note.txt", "limit": None, "intent": None},
                tools,
                policy,
            )
            self.assertIsInstance(allow_read, Allow)

            allow_search, _ = evaluate_decision(
                "search_memories",
                "c2",
                {"query": None, "category": None},
                tools,
                policy,
            )
            self.assertIsInstance(allow_search, Allow)

            allow_sf, _ = evaluate_decision(
                "grep",
                "c3",
                {"query": "hello", "glob": None},
                tools,
                policy,
            )
            self.assertIsInstance(allow_sf, Allow)

            allow_save, _ = evaluate_decision(
                "save_memory",
                "c4",
                {"text": "喜欢乌龙茶", "category": "preference", "ttl_days": None},
                tools,
                policy,
            )
            self.assertIsInstance(allow_save, Allow)

            # Evaluator returns field-level invalid_args without leaking raw values
            secret_token = "sk-leak-check-12345"
            deny_decision, _ = evaluate_decision(
                "read_file",
                "c5",
                {"path": "", "offset": 0, "extra": secret_token},
                tools,
                policy,
            )
            self.assertIsInstance(deny_decision, Deny)
            assert isinstance(deny_decision, Deny)
            self.assertEqual(deny_decision.error_type, "invalid_args")
            self.assertIn("path 不能为空", deny_decision.reason)
            self.assertIn("offset 不能小于 1", deny_decision.reason)
            self.assertIn("包含未声明参数 extra", deny_decision.reason)
            self.assertNotIn(secret_token, deny_decision.reason)

            # execute_tool end-to-end also delivers field-level invalid_args
            async def run_invalid() -> ToolCallOutcome:
                stop = asyncio.Event()
                steps = [
                    step
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="c6",
                            name="edit_file",
                            arguments={"path": "note.txt", "edits": []},
                        ),
                        tools,
                        stop,
                        policy=policy,
                    )
                ]
                last = steps[-1]
                assert isinstance(last, ToolCallOutcome)
                return last

            outcome = asyncio.run(run_invalid())
            self.assertTrue(outcome.message.is_error)
            self.assertEqual(outcome.message.metadata.get("error_type"), "invalid_args")
            self.assertIn("edits 至少需要 1 项", message_text(outcome.message))

            # Stage 3 fallback ValidationError handler (input_model=None) formats & scrubs keys
            async def exec_custom_validating(
                arguments: dict[str, JsonValue],
                _report: ToolProgress,
                _signal: StopSignal | None = None,
            ) -> ToolResult:
                _TitleFieldModel.model_validate(arguments)
                return ToolResult.from_text("ok")

            custom_tool = Tool(
                definition=ToolDefinition(
                    name="custom_title_tool",
                    description="自定义标题工具。",
                    parameters=build_tool_parameters(_TitleFieldModel),
                ),
                execute=exec_custom_validating,
                metadata=ToolMetadata(domain="core", risk_level="L0"),
                input_model=None,
            )
            secret_extra_key = "sk-proj-stage3secret987654321"

            async def run_stage3_invalid() -> ToolCallOutcome:
                stop = asyncio.Event()
                steps = [
                    step
                    async for step in execute_tool(
                        ToolCallContent(
                            tool_call_id="c7",
                            name="custom_title_tool",
                            arguments={"title": "", secret_extra_key: 1},
                        ),
                        {"custom_title_tool": custom_tool},
                        stop,
                        policy=policy,
                    )
                ]
                last = steps[-1]
                assert isinstance(last, ToolCallOutcome)
                return last

            stage3_outcome = asyncio.run(run_stage3_invalid())
            stage3_text = message_text(stage3_outcome.message)
            self.assertTrue(stage3_outcome.message.is_error)
            self.assertEqual(
                stage3_outcome.message.metadata.get("error_type"), "invalid_args"
            )
            self.assertIn("title 不能为空", stage3_text)
            self.assertIn("包含未声明参数 <REDACTED>", stage3_text)
            self.assertNotIn(secret_extra_key, stage3_text)


def _capture_validation_error(
    model: type[BaseModel], payload: dict[str, object]
) -> ValidationError:
    try:
        model.model_validate(payload)
    except ValidationError as exc:
        return exc
    raise AssertionError(f"Expected ValidationError for {model.__name__}")


if __name__ == "__main__":
    unittest.main()
