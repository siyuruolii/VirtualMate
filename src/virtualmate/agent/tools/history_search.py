"""提供基于本地 FTS5 只读回忆当前角色完整历史对话（含已压缩前缀）的内置工具。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..memory import HistoryReader, HistorySearchItem
from ..tool import (
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

SEARCH_HISTORY_TOOL = "search_history"
MAX_HISTORY_SEARCH_CHARS = 2500


class _SearchHistoryInput(BaseModel):
    """校验检索历史对话的输入参数，不包含 role_id。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(
        min_length=1,
        description="要回溯的历史对话关键词或短语（建议 2–4 个核心实词，尽量与原对话语种一致）。",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=10,
        description="最多返回命中条数（1–10），默认 5。",
    )
    context_window: int = Field(
        default=1,
        ge=0,
        le=3,
        description="每条命中前后附带的相邻消息轮数（0–3），默认 1。",
    )


def _format_history_hit(hit: HistorySearchItem) -> str:
    """将单条历史对话命中项格式化为带角色与静态日期的摘录行。"""
    role_label = "用户" if hit.role == "user" else "助手"
    date_tag = hit.created_at[:10] if len(hit.created_at) >= 10 else ""
    prefix = f"[{date_tag}] " if date_tag else ""
    marker = "（命中）" if hit.matched else ""
    return f"{prefix}{role_label}{marker}：{hit.excerpt}"


def _bounded_history_lines(
    hits: tuple[HistorySearchItem, ...],
    *,
    max_chars: int = MAX_HISTORY_SEARCH_CHARS,
) -> tuple[str, tuple[HistorySearchItem, ...]]:
    """按条目顺序拼接历史摘录并严格封顶总字符数，避免撑爆上下文。"""
    if not hits:
        return "未找到相关的历史对话记录。", ()
    lines: list[str] = []
    included: list[HistorySearchItem] = []
    used_chars = 0
    for hit in hits:
        line = _format_history_hit(hit)
        separator_len = 1 if lines else 0
        if used_chars + separator_len + len(line) <= max_chars:
            lines.append(line)
            included.append(hit)
            used_chars += separator_len + len(line)
            continue
        if not lines:
            truncated = (
                f"{line[: max_chars - 3]}..." if max_chars > 3 else line[:max_chars]
            )
            lines.append(truncated)
            included.append(hit)
        break
    return "\n".join(lines), tuple(included)


def search_history_tool(history_reader: HistoryReader) -> Tool:
    """为已绑定当前角色的 HistoryReader 构造 search_history 只读内置工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """检索历史对话并限制总输出长度，metadata 绝不回显 query 原文。"""
        parsed = _SearchHistoryInput.model_validate(arguments)
        if not parsed.query.strip():
            raise ToolError("历史检索关键词不能为空。")
        try:
            hits = history_reader.search_history(
                parsed.query,
                limit=parsed.limit,
                context_window=parsed.context_window,
            )
        except ValueError as exc:
            raise ToolError("历史检索请求无效。") from exc

        text, included = _bounded_history_lines(hits)
        return ToolResult.from_text(
            text,
            metadata={
                "hit_count": len(included),
                "entry_ids": [hit.entry_id for hit in included],
            },
        )

    return Tool(
        ToolDefinition(
            name=SEARCH_HISTORY_TOOL,
            description=(
                "只读检索当前角色的历史聊天原文（含已压缩早期对话），用于回溯具体讨论细节；"
                "建议使用 2–4 个匹配原对话语种的核心实词检索（未命中时可换词重试），单次最多返回 2500 字符。"
            ),
            parameters=build_tool_parameters(_SearchHistoryInput),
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
        input_model=_SearchHistoryInput,
    )
