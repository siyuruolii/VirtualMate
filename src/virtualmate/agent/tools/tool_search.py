"""提供按需检索并解锁延迟工具的内置核心元工具 tool_search。"""

import json

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    StopSignal,
    Tool,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)
from ._tool_catalog import (
    TOOL_SEARCH_TOOL_NAME,
    current_tool_catalog,
    current_visible_tool_names,
    is_select_query,
    search_tool_catalog,
    select_tools_from_catalog,
)

TOOL_SEARCH_TOOL = TOOL_SEARCH_TOOL_NAME


class _ToolSearchInput(BaseModel):
    """校验 tool_search 的检索查询与返回数量上限参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(
        min_length=1,
        max_length=200,
        description="检索关键词，或使用 'select:工具名1,工具名2' 精确加载指定延迟工具。",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=10,
        description="关键词检索最多返回的匹配工具数量（1–10），默认 5。",
    )


def _serialize_matched_tool(
    tool: Tool,
    *,
    already_loaded: bool,
    score: int | None = None,
) -> dict[str, JsonValue]:
    """将匹配到的工具转换为精简结构化摘要条目以便模型理解用途与状态。"""
    raw_properties = tool.definition.parameters.get("properties")
    param_names: list[JsonValue] = (
        list(raw_properties.keys()) if isinstance(raw_properties, dict) else []
    )
    entry: dict[str, JsonValue] = {
        "name": tool.definition.name,
        "domain": tool.metadata.domain,
        "source": tool.metadata.source,
        "description": tool.definition.description,
        "parameters": param_names,
        "already_loaded": already_loaded,
    }
    if tool.metadata.search_hint:
        entry["search_hint"] = list(tool.metadata.search_hint)
    if score is not None:
        entry["score"] = score
    return entry


def tool_search_tool() -> Tool:
    """构造零外部依赖的延迟工具检索与解锁元工具 tool_search。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """在当前运行允许的工具目录内执行精确加载或关键词检索，并返回解锁清单。"""
        parsed = _ToolSearchInput.model_validate(arguments)
        catalog = current_tool_catalog() or ()
        visible_names = current_visible_tool_names() or frozenset()

        if not parsed.query.strip():
            payload: dict[str, JsonValue] = {
                "matched": [],
                "unlocked": [],
                "already_loaded": [],
                "tip": "请输入有效检索关键词或使用 select:工具名1,工具名2 精确加载。",
                "next_action": "请提供非空关键词或 select:工具名 重新检索。",
            }
            return ToolResult.from_text(
                json.dumps(payload, ensure_ascii=False),
                metadata={"unlocked_tools": [], "matched_count": 0},
            )

        if is_select_query(parsed.query):
            matched_tools, already_loaded, missing = select_tools_from_catalog(
                parsed.query, catalog, visible_names
            )
            unlocked = [tool.definition.name for tool in matched_tools]
            catalog_by_name = {tool.definition.name: tool for tool in catalog}
            matched_entries: list[JsonValue] = [
                _serialize_matched_tool(tool, already_loaded=False)
                for tool in matched_tools
            ]
            for loaded_name in already_loaded:
                loaded_tool = catalog_by_name.get(loaded_name)
                if loaded_tool is not None:
                    matched_entries.append(
                        _serialize_matched_tool(loaded_tool, already_loaded=True)
                    )
            if unlocked:
                next_action = (
                    f"已解锁工具：{', '.join(unlocked)}。下一轮可直接调用这些工具。"
                )
            elif already_loaded:
                next_action = (
                    f"所选工具已加载：{', '.join(already_loaded)}，可直接调用。"
                )
            else:
                next_action = (
                    "未找到匹配的可用延迟工具；请确认工具名是否正确或更换关键词搜索。"
                )
            payload = {
                "matched": matched_entries,
                "unlocked": list(unlocked),
                "already_loaded": list(already_loaded),
                "missing": list(missing),
                "tip": "可使用关键词检索更多延迟工具，或用 select:工具名 精确加载。",
                "next_action": next_action,
            }
            return ToolResult.from_text(
                json.dumps(payload, ensure_ascii=False),
                metadata={
                    "unlocked_tools": list(unlocked),
                    "matched_count": len(matched_entries),
                },
            )

        searchable_catalog = tuple(
            tool
            for tool in catalog
            if tool.definition.name != TOOL_SEARCH_TOOL
            and (
                not tool.metadata.always_on or tool.definition.name not in visible_names
            )
        )
        hits = search_tool_catalog(
            parsed.query,
            searchable_catalog,
            top_k=parsed.top_k,
        )
        matched_entries = []
        unlocked_names: list[str] = []
        already_loaded_names: list[str] = []
        for hit in hits:
            name = hit.tool.definition.name
            is_loaded = name in visible_names
            if is_loaded:
                already_loaded_names.append(name)
            else:
                unlocked_names.append(name)
            matched_entries.append(
                _serialize_matched_tool(
                    hit.tool,
                    already_loaded=is_loaded,
                    score=hit.score,
                )
            )

        if unlocked_names:
            next_action = (
                f"已解锁工具：{', '.join(unlocked_names)}。下一轮可直接调用这些工具。"
            )
        elif already_loaded_names:
            next_action = (
                f"匹配到的工具已加载：{', '.join(already_loaded_names)}，可直接调用。"
            )
        else:
            next_action = (
                "未找到匹配的可用延迟工具；请尝试其他中英文关键词或使用 select:工具名。"
            )

        payload = {
            "matched": matched_entries,
            "unlocked": list(unlocked_names),
            "already_loaded": list(already_loaded_names),
            "tip": "也可使用 select:工具名1,工具名2 精确按名称加载已知工具。",
            "next_action": next_action,
        }
        return ToolResult.from_text(
            json.dumps(payload, ensure_ascii=False),
            metadata={
                "unlocked_tools": list(unlocked_names),
                "matched_count": len(matched_entries),
            },
        )

    return Tool(
        ToolDefinition(
            name=TOOL_SEARCH_TOOL,
            description=(
                "检索并按需解锁延迟加载的扩展工具（支持中英文关键词搜索，"
                "或使用 'select:工具名1,工具名2' 精确加载）。"
            ),
            parameters=build_tool_parameters(_ToolSearchInput),
        ),
        execute,
        ToolMetadata(
            domain="core",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            always_on=True,
            idempotency="read_only",
        ),
        input_model=_ToolSearchInput,
    )
