"""提供防 SSRF 公开联网检索工具：支持零配置 Exa MCP 与 Tavily/Brave 供应商路由。"""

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
from ._web_search_providers import SearchResultItem, execute_web_search

WEB_SEARCH_TOOL = "web_search"


class _WebSearchInput(BaseModel):
    """校验 web_search 输入参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(
        min_length=1,
        max_length=500,
        description="联网检索关键词或自然语言问题。",
    )
    max_results: int = Field(
        default=8,
        ge=1,
        le=20,
        description="期望返回搜索结果条数上限（1–20），默认 8。",
    )


def _format_search_results_markdown(items: tuple[SearchResultItem, ...]) -> str:
    """将规范化搜索结果条目格式化为精炼可读的 Markdown 列表。"""
    if not items:
        return "未找到相关的公开网页搜索结果。"
    blocks: list[str] = []
    for index, item in enumerate(items, start=1):
        lines = [f"{index}. **{item.title}**", f"   - URL: {item.url}"]
        if item.published_date:
            lines.append(f"   - 日期: {item.published_date}")
        if item.snippet:
            lines.append(f"   - 摘要: {item.snippet}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def web_search_tool() -> Tool:
    """创建公开网页联网检索工具 web_search。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """执行联网搜索并返回 Markdown 摘要与经过 SSRF 预检的结果 URL 元数据。"""
        request = _WebSearchInput.model_validate(arguments)
        response = await execute_web_search(
            request.query,
            max_results=request.max_results,
            stop=signal,
        )
        rendered = _format_search_results_markdown(response.items)
        result_urls: list[JsonValue] = [item.url for item in response.items]
        return ToolResult.from_text(
            rendered,
            metadata={
                "provider": response.provider,
                "result_count": len(response.items),
                "result_urls": result_urls,
            },
        )

    return Tool(
        ToolDefinition(
            WEB_SEARCH_TOOL,
            "联网检索公开网页并返回标题、URL 与摘要列表（可配合 web_fetch 深入阅读结果正文）。",
            build_tool_parameters(_WebSearchInput),
        ),
        execute,
        ToolMetadata(
            domain="web",
            risk_level="L2",
            source="builtin",
            requires_approval_always=False,
            content_trust="external",
            mutates_workspace=False,
            always_on=True,
            search_hint=("search", "web", "搜索", "联网"),
            idempotency="read_only",
        ),
        input_model=_WebSearchInput,
    )
