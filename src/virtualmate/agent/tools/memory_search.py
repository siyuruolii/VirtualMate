"""提供按关键词或分类浏览检索当前角色溢出与归档记忆的内置工具。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..memory import MemoryCategory, MemorySearchItem, MemoryStore
from ..tool import (
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

SEARCH_MEMORIES_TOOL = "search_memories"


class _SearchMemoriesInput(BaseModel):
    """校验检索或浏览角色记忆的输入参数，不包含 role_id。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    query: str | None = Field(
        default=None,
        description="关键词检索词（尽量使用 2–4 个与对话或记忆一致语种的核心词）；省略时按 category 浏览列表。",
    )
    category: MemoryCategory | None = Field(
        default=None,
        description="按分类过滤（省略则不限分类）。",
    )
    include_archived: bool = Field(
        default=False,
        description="是否包含已归档记忆，默认 false。",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=20,
        description="最多返回条数（1–20），默认 5。",
    )


def _format_search_item(item: MemorySearchItem) -> str:
    """将单条命中记忆格式化为带标识与静态日期的只读文本行。"""
    parts = [f"- [{item.id}] ({item.category}, {item.status})"]
    if item.pinned:
        parts.append("[置顶]")
    parts.append(item.text)
    if len(item.created_at) >= 10:
        parts.append(f"[记录于 {item.created_at[:10]}]")
    if item.expires_at:
        parts.append(f"[截止 {item.expires_at}]")
    if item.keywords:
        parts.append(f"[关键词: {', '.join(item.keywords)}]")
    return " ".join(parts)


def search_memories_tool(memory_store: MemoryStore) -> Tool:
    """为已绑定当前角色的 MemoryStore 构造 search_memories 内置工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """支持关键词检索及 query=None 按分类浏览，metadata 绝不回显 query 原文。"""
        parsed = _SearchMemoriesInput.model_validate(arguments)
        try:
            items = memory_store.search(
                parsed.query,
                category=parsed.category,
                include_archived=parsed.include_archived,
                limit=parsed.limit,
            )
        except ValueError as exc:
            raise ToolError("记忆检索请求无效。") from exc

        text = (
            "\n".join(_format_search_item(item) for item in items)
            if items
            else "未找到匹配的记忆。"
        )
        return ToolResult.from_text(
            text,
            metadata={
                "hit_count": len(items),
                "memory_ids": [item.id for item in items],
            },
        )

    return Tool(
        ToolDefinition(
            name=SEARCH_MEMORIES_TOOL,
            description=(
                "检索当前角色未展开或已归档的记忆（支持关键词检索或省略 query 按 category 浏览）；"
                "与 search_history 区分，本工具查结构化记忆而非聊天原文。"
            ),
            parameters=build_tool_parameters(_SearchMemoriesInput),
        ),
        execute,
        ToolMetadata(
            domain="memory",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            idempotency="read_only",
        ),
        input_model=_SearchMemoriesInput,
    )
