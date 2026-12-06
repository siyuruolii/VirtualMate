"""定义 Agent 的工具接口、Schema 净化编译器、校验错误格式化与结果构造，不执行工具。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, JsonValue, ValidationError

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import (
    ImageAttachment,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
)

from ._redaction import scrub_text

if TYPE_CHECKING:
    from .trace.models import SubagentRecorded, TraceCaptureConfig

INTERRUPTED = "工具调用已中断。"
MAX_INTENT_CHARS = 60
_MAX_VALIDATION_ERRORS = 3
_MAX_LOC_SEGMENT_CHARS = 64
_LITERAL_SCHEMA_KEYS = frozenset({"default", "examples", "enum", "const"})
_CONTROL_CHAR_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")
_RUN_TAINTED_VAR: ContextVar[bool] = ContextVar(
    "virtualmate_run_tainted", default=False
)
_RUN_LOCAL_TAINTED_VAR: ContextVar[bool] = ContextVar(
    "virtualmate_run_local_tainted", default=False
)
_RUN_SEARCH_RESULT_URLS_VAR: ContextVar[frozenset[str]] = ContextVar(
    "virtualmate_run_search_result_urls", default=frozenset()
)
_CURRENT_TOOL_CALL_ID_VAR: ContextVar[str | None] = ContextVar(
    "virtualmate_current_tool_call_id", default=None
)
_SUBAGENT_TRACE_CALLBACK_VAR: ContextVar[Callable[[SubagentRecorded], None] | None] = (
    ContextVar("virtualmate_subagent_trace_callback", default=None)
)
_SUBAGENT_TRACE_CAPTURE_VAR: ContextVar[TraceCaptureConfig | None] = ContextVar(
    "virtualmate_subagent_trace_capture", default=None
)


def is_run_tainted() -> bool:
    """返回当前工具执行上下文是否已处于单轮污点状态。"""
    return _RUN_TAINTED_VAR.get()


def is_run_local_tainted() -> bool:
    """返回当前工具执行上下文是否已触发本地工作区或命令数据污点。"""
    return _RUN_LOCAL_TAINTED_VAR.get()


def current_run_search_result_urls() -> frozenset[str]:
    """返回当前工具执行上下文中已收录的联网搜索结果 URL 白名单。"""
    return _RUN_SEARCH_RESULT_URLS_VAR.get()


def current_tool_call_id() -> str | None:
    """返回当前工具执行上下文关联的 tool_call_id，不在工具执行期内则返回 None。"""
    return _CURRENT_TOOL_CALL_ID_VAR.get()


@contextmanager
def run_tainted_scope(
    tainted: bool,
    *,
    local_tainted: bool | None = None,
    search_result_urls: frozenset[str] = frozenset(),
) -> Iterator[None]:
    """在单次工具执行上下文内设置运行污点与搜索 URL 白名单并在退出时精准恢复。"""
    resolved_local = tainted if local_tainted is None else local_tainted
    token = _RUN_TAINTED_VAR.set(tainted or resolved_local)
    local_token = _RUN_LOCAL_TAINTED_VAR.set(resolved_local)
    urls_token = _RUN_SEARCH_RESULT_URLS_VAR.set(search_result_urls)
    try:
        yield
    finally:
        _RUN_SEARCH_RESULT_URLS_VAR.reset(urls_token)
        _RUN_LOCAL_TAINTED_VAR.reset(local_token)
        _RUN_TAINTED_VAR.reset(token)


@contextmanager
def tool_execution_scope(
    tainted: bool,
    tool_call_id: str | None = None,
    *,
    local_tainted: bool = False,
    search_result_urls: frozenset[str] = frozenset(),
) -> Iterator[None]:
    """在单次工具执行上下文内设置运行污点、搜索 URL 白名单与 tool_call_id，退出时精准恢复。"""
    taint_token = _RUN_TAINTED_VAR.set(tainted or local_tainted)
    local_token = _RUN_LOCAL_TAINTED_VAR.set(local_tainted)
    urls_token = _RUN_SEARCH_RESULT_URLS_VAR.set(search_result_urls)
    call_token = _CURRENT_TOOL_CALL_ID_VAR.set(tool_call_id)
    try:
        yield
    finally:
        _CURRENT_TOOL_CALL_ID_VAR.reset(call_token)
        _RUN_SEARCH_RESULT_URLS_VAR.reset(urls_token)
        _RUN_LOCAL_TAINTED_VAR.reset(local_token)
        _RUN_TAINTED_VAR.reset(taint_token)


def current_subagent_trace_callback() -> Callable[[SubagentRecorded], None] | None:
    """返回当前运行作用域绑定的只读子代理轨迹回调。"""
    return _SUBAGENT_TRACE_CALLBACK_VAR.get()


def current_subagent_trace_capture() -> TraceCaptureConfig | None:
    """返回当前运行作用域绑定的轨迹内容捕获配置。"""
    return _SUBAGENT_TRACE_CAPTURE_VAR.get()


@contextmanager
def run_subagent_trace_scope(
    callback: Callable[[SubagentRecorded], None] | None,
    *,
    capture: TraceCaptureConfig | None = None,
) -> Iterator[None]:
    """为当前运行作用域绑定子代理嵌套轨迹回调与可选内容捕获配置，退出时恢复原值。"""
    cb_token = _SUBAGENT_TRACE_CALLBACK_VAR.set(callback)
    cap_token = _SUBAGENT_TRACE_CAPTURE_VAR.set(capture)
    try:
        yield
    finally:
        _SUBAGENT_TRACE_CAPTURE_VAR.reset(cap_token)
        _SUBAGENT_TRACE_CALLBACK_VAR.reset(cb_token)


type ToolProgress = Callable[[tuple[TextContent, ...]], None]
type CapabilityDomain = Literal[
    "core", "memory", "workspace_read", "workspace_write", "web", "host_command"
]
type RiskLevel = Literal["L0", "L1", "L2", "L3"]
type ToolSource = Literal["builtin", "external"]
type ContentTrust = Literal["trusted", "workspace", "external"]
type ToolIdempotency = Literal["read_only", "idempotent_write", "non_idempotent"]
type SideEffectState = Literal["not_committed", "uncertain"]

_CONTENT_TRUST_RANK: dict[ContentTrust, int] = {
    "trusted": 0,
    "workspace": 1,
    "external": 2,
}


def max_content_trust(a: ContentTrust, b: ContentTrust) -> ContentTrust:
    """按 trusted < workspace < external 单调返回两者中更不可信的等级。"""
    return a if _CONTENT_TRUST_RANK[a] >= _CONTENT_TRUST_RANK[b] else b


@dataclass(frozen=True)
class ToolMetadata:
    """描述单个工具的能力归属、风险等级、审批要求、内容可信度、幂等性与扩展位。"""

    domain: CapabilityDomain
    risk_level: RiskLevel
    source: ToolSource = "builtin"
    requires_approval_always: bool = False
    content_trust: ContentTrust = "trusted"
    mutates_workspace: bool = False
    always_on: bool = True
    search_hint: tuple[str, ...] = ()
    idempotency: ToolIdempotency = "non_idempotent"


class StopSignal(Protocol):
    """只读的运行停止信号；工具可以忽略它。"""

    def is_set(self) -> bool:
        """返回运行是否已收到停止请求。"""
        ...

    async def wait(self) -> bool:
        """等待停止请求到达。"""
        ...


class ImageDescriber(Protocol):
    """为不支持视觉的聊天模型提供独立识图文本描述的窄协议。"""

    async def describe(
        self,
        image: ImageAttachment,
        *,
        path: str | None = None,
        stop: StopSignal | None = None,
    ) -> str:
        """读取瞬态图片并返回客观纯文本描述，支持通过 StopSignal 取消。"""
        ...


class ToolError(Exception):
    """可以安全回送模型的工具错误。"""


class TransientToolError(ToolError):
    """表示可能随重试自愈的瞬时工具错误，并显式记录副作用提交状态。"""

    def __init__(
        self,
        message: str,
        *,
        side_effect_state: SideEffectState = "uncertain",
        retry_after: float | None = None,
    ) -> None:
        """初始化瞬时工具错误，携带副作用状态与可选退避建议秒数。"""
        super().__init__(message)
        self.side_effect_state: SideEffectState = side_effect_state
        self.retry_after = retry_after


@dataclass(frozen=True)
class Tool:
    """绑定工具声明、元数据、异步执行器、可选工作区根路径、参数校验模型与可用性预检。"""

    definition: ToolDefinition
    execute: Callable[
        [dict[str, JsonValue], ToolProgress, StopSignal | None], Awaitable[ToolResult]
    ]
    metadata: ToolMetadata
    workspace: Path | None = None
    input_model: type[BaseModel] | None = None
    check_availability: Callable[[Mapping[str, JsonValue]], str | None] | None = None


def _resolve_ref_node(
    ref: str, defs: Mapping[str, object], seen: frozenset[str]
) -> dict[str, object] | None:
    """解析本地 #/$defs/<Name> 引用并剥离嵌套模型的类文档字符串。"""
    prefix = "#/$defs/"
    if not ref.startswith(prefix):
        return None
    name = ref[len(prefix) :]
    if name in seen:
        return None
    target = defs.get(name)
    if not isinstance(target, dict):
        return None
    normalized = _normalize_schema_node(target, defs, seen=seen | {name}, is_root=False)
    normalized.pop("description", None)
    return normalized


def _normalize_schema_node(
    node: Mapping[str, object],
    defs: Mapping[str, object],
    *,
    seen: frozenset[str] = frozenset(),
    is_root: bool = False,
) -> dict[str, object]:
    """递归净化 JSON Schema 节点：内联 $defs、去 title/根描述、扁平化可空联合并显式化 required。"""
    result: dict[str, object] = {}

    raw_ref = node.get("$ref")
    if isinstance(raw_ref, str):
        resolved = _resolve_ref_node(raw_ref, defs, seen)
        if resolved is not None:
            result.update(resolved)

    for key, value in node.items():
        if key in ("$defs", "$ref", "title"):
            continue
        if is_root and key == "description":
            continue
        if key in _LITERAL_SCHEMA_KEYS:
            result[key] = deepcopy(value)
            continue
        if key == "properties" and isinstance(value, dict):
            result["properties"] = {
                prop_name: (
                    _normalize_schema_node(prop_schema, defs, seen=seen)
                    if isinstance(prop_schema, dict)
                    else prop_schema
                )
                for prop_name, prop_schema in value.items()
            }
            continue
        if isinstance(value, dict):
            result[key] = _normalize_schema_node(value, defs, seen=seen)
            continue
        if isinstance(value, list):
            result[key] = [
                (
                    _normalize_schema_node(item, defs, seen=seen)
                    if isinstance(item, dict)
                    else item
                )
                for item in value
            ]
            continue
        result[key] = value

    raw_any_of = result.get("anyOf")
    if isinstance(raw_any_of, list) and len(raw_any_of) == 2:
        non_null_branches = [
            branch
            for branch in raw_any_of
            if isinstance(branch, dict) and branch != {"type": "null"}
        ]
        null_branches = [branch for branch in raw_any_of if branch == {"type": "null"}]
        if len(non_null_branches) == 1 and len(null_branches) == 1:
            merged = dict(non_null_branches[0])
            result.pop("anyOf", None)
            for k, v in result.items():
                merged[k] = v
            result = merged

    if "default" in result and result["default"] is None:
        result.pop("default")

    if result.get("type") == "object":
        if not isinstance(result.get("properties"), dict):
            result["properties"] = {}
        if not isinstance(result.get("required"), list):
            result["required"] = []

    return result


def _validate_closed_object_schemas(
    node: Mapping[str, object], *, path: str = "parameters"
) -> None:
    """确认生成 Schema 中全部 object 节点均显式声明 additionalProperties: false。"""
    if node.get("type") == "object" and node.get("additionalProperties") is not False:
        raise ValueError(
            f"{path} 必须在对应 Pydantic 模型上声明 ConfigDict(extra='forbid')。"
        )
    props = node.get("properties")
    if isinstance(props, dict):
        for prop_name, prop_schema in props.items():
            if isinstance(prop_schema, dict):
                _validate_closed_object_schemas(prop_schema, path=f"{path}.{prop_name}")
    for key, value in node.items():
        if key in _LITERAL_SCHEMA_KEYS or key == "properties":
            continue
        if isinstance(value, dict):
            _validate_closed_object_schemas(value, path=f"{path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    _validate_closed_object_schemas(item, path=f"{path}.{key}[{index}]")


def build_tool_parameters(model: type[BaseModel]) -> dict[str, object]:
    """从严格校验的 Pydantic 输入模型生成跨供应商纯净 JSON Schema 参数声明。"""
    if (
        model.model_config.get("extra") != "forbid"
        or model.model_config.get("strict") is not True
    ):
        raise ValueError(
            f"{model.__name__} 必须声明 ConfigDict(extra='forbid', strict=True)。"
        )
    raw = model.model_json_schema()
    raw_defs = raw.get("$defs")
    defs: Mapping[str, object] = raw_defs if isinstance(raw_defs, dict) else {}
    normalized = _normalize_schema_node(raw, defs, is_root=True)
    _validate_closed_object_schemas(normalized)
    return normalized


def with_intent_schema(
    definition: ToolDefinition, *, max_intent_chars: int = MAX_INTENT_CHARS
) -> ToolDefinition:
    """为模型侧工具声明注入可选展示字段 intent，不修改原声明或 required 列表。"""
    raw_params = definition.parameters
    raw_properties = raw_params.get("properties")
    next_properties: dict[str, object] = (
        dict(raw_properties) if isinstance(raw_properties, dict) else {}
    )
    if "intent" not in next_properties:
        next_properties["intent"] = {
            "type": "string",
            "maxLength": max_intent_chars,
            "description": (
                f"简短中文操作意图（可选，最多 {max_intent_chars} 字，用于界面展示）。"
            ),
        }
    next_params: dict[str, object] = dict(raw_params)
    next_params["properties"] = next_properties
    return ToolDefinition(
        name=definition.name,
        description=definition.description,
        parameters=next_params,
    )


def _sanitize_loc_segment(part: object) -> str:
    """对校验路径段执行凭据脱敏、控制字符折叠与长度截断。"""
    cleaned = _CONTROL_CHAR_RE.sub(" ", scrub_text(str(part))).strip()
    if len(cleaned) > _MAX_LOC_SEGMENT_CHARS:
        return f"{cleaned[:_MAX_LOC_SEGMENT_CHARS]}..."
    return cleaned or "参数"


def _format_single_validation_error(err: Mapping[str, object]) -> str:
    """将单条 Pydantic ValidationError 明细格式化为不含原始输入值的中文提示。"""
    raw_loc = err.get("loc")
    loc = (
        ".".join(_sanitize_loc_segment(part) for part in raw_loc)
        if isinstance(raw_loc, (tuple, list)) and raw_loc
        else "参数"
    )
    err_type = str(err.get("type", ""))
    ctx = err.get("ctx")
    ctx_map: Mapping[str, object] = ctx if isinstance(ctx, Mapping) else {}

    if err_type == "missing":
        return f"缺少必填参数 {loc}"
    if err_type == "extra_forbidden":
        return f"包含未声明参数 {loc}"
    if err_type == "literal_error":
        expected = ctx_map.get("expected")
        if isinstance(expected, str) and expected:
            return f"{loc} 取值无效（允许：{expected}）"
        return f"{loc} 取值无效"
    if err_type == "string_type":
        return f"{loc} 必须是字符串"
    if err_type in ("int_type", "int_parsing"):
        return f"{loc} 必须是整数"
    if err_type in ("float_type", "float_parsing"):
        return f"{loc} 必须是数字"
    if err_type in ("bool_type", "bool_parsing"):
        return f"{loc} 必须是布尔值"
    if err_type == "list_type":
        return f"{loc} 必须是数组"
    if err_type in ("model_type", "dict_type"):
        return f"{loc} 必须是对象"
    if err_type == "string_too_short":
        min_len = ctx_map.get("min_length")
        if min_len == 1:
            return f"{loc} 不能为空"
        if min_len is not None:
            return f"{loc} 长度不能少于 {min_len} 个字符"
        return f"{loc} 长度过短"
    if err_type == "string_too_long":
        max_len = ctx_map.get("max_length")
        if max_len is not None:
            return f"{loc} 长度不能超过 {max_len} 个字符"
        return f"{loc} 长度过长"
    if err_type == "too_short":
        min_len = ctx_map.get("min_length")
        if min_len is not None:
            return f"{loc} 至少需要 {min_len} 项"
        return f"{loc} 项数过少"
    if err_type == "too_long":
        max_len = ctx_map.get("max_length")
        if max_len is not None:
            return f"{loc} 最多允许 {max_len} 项"
        return f"{loc} 项数过多"
    if err_type == "greater_than":
        gt = ctx_map.get("gt")
        return f"{loc} 必须大于 {gt}" if gt is not None else f"{loc} 数值过小"
    if err_type == "greater_than_equal":
        ge = ctx_map.get("ge")
        return f"{loc} 不能小于 {ge}" if ge is not None else f"{loc} 数值过小"
    if err_type == "less_than":
        lt = ctx_map.get("lt")
        return f"{loc} 必须小于 {lt}" if lt is not None else f"{loc} 数值过大"
    if err_type == "less_than_equal":
        le = ctx_map.get("le")
        return f"{loc} 不能大于 {le}" if le is not None else f"{loc} 数值过大"
    if err_type == "finite_number":
        return f"{loc} 必须是有限数值"
    return f"{loc} 参数格式无效"


def format_validation_error(
    exc: ValidationError, raw_arguments: Mapping[str, JsonValue] | None = None
) -> str:
    """将参数校验异常转为安全、精简的字段级中文自愈提示，绝不回显原始输入值或未脱敏键名。"""
    if (
        raw_arguments is not None
        and len(raw_arguments) == 1
        and isinstance(raw_arguments.get("_raw_arguments"), str)
    ):
        return "工具参数无效：参数不是合法的 JSON 对象，请修正 JSON 语法后重试。"
    errors = exc.errors(include_url=False, include_context=True, include_input=False)
    if not errors:
        return "工具参数无效。"
    details = [
        _format_single_validation_error(err) for err in errors[:_MAX_VALIDATION_ERRORS]
    ]
    overflow = len(errors) - _MAX_VALIDATION_ERRORS
    suffix = f"（另有 {overflow} 项错误）" if overflow > 0 else ""
    return f"工具参数无效：{'；'.join(details)}{suffix}。"


def tool_result(call: ToolCallContent, result: ToolResult) -> ToolResultMessage:
    """为工具结果附加原调用标识并剥离瞬态图片载荷，生成可保存和回送模型的消息。"""
    return ToolResultMessage(
        message_id=uuid4().hex,
        tool_call_id=call.tool_call_id,
        name=call.name,
        content=result.content,
        is_error=result.is_error,
        metadata=result.metadata,
    )


def failed_tool_result(
    call: ToolCallContent,
    text: str,
    *,
    error_type: str | None = None,
) -> ToolResultMessage:
    """为执行器判定的失败构造可与原调用配对的消息，可选附带错误分类。"""
    metadata: dict[str, JsonValue] | None = (
        {"error_type": error_type} if error_type is not None else None
    )
    return tool_result(
        call,
        ToolResult.from_text(text, is_error=True, metadata=metadata),
    )
