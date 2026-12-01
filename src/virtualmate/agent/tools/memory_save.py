"""提供保存、演进或合并当前角色长期记忆与近期便签的内置工具。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..memory import MemoryCategory, MemoryStore
from ..tool import StopSignal, Tool, ToolError, ToolMetadata, ToolProgress

SAVE_MEMORY_TOOL = "save_memory"

_ACTION_LABELS: dict[str, str] = {
    "created": "保存",
    "evolved": "演进更新",
    "merged": "合并更新",
    "deduplicated": "去重刷新",
}


class _SaveMemoryInput(BaseModel):
    """校验保存或演进角色记忆的输入参数，不包含 role_id 以防止跨角色越权。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    text: str
    category: MemoryCategory
    keywords: list[str] = Field(default_factory=list)
    replaces_ids: list[str] = Field(default_factory=list)
    pinned: bool = False
    expires_at: str | None = None
    ttl_days: int | None = None


def save_memory_tool(memory_store: MemoryStore) -> Tool:
    """为已绑定当前角色的 MemoryStore 构造 save_memory 内置工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """校验参数并调用受控存储，返回不含正文与关键词的安全元数据。"""
        parsed = _SaveMemoryInput.model_validate(arguments)
        try:
            result = memory_store.save(
                text=parsed.text,
                category=parsed.category,
                keywords=parsed.keywords,
                replaces_ids=parsed.replaces_ids,
                pinned=parsed.pinned,
                expires_at=parsed.expires_at,
                ttl_days=parsed.ttl_days,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        label = _ACTION_LABELS.get(result.action, "保存")
        return ToolResult.from_text(
            f"已{label}记忆（id={result.memory_id}, category={result.category}）。",
            metadata={
                "action": result.action,
                "memory_id": result.memory_id,
                "category": result.category,
                "archived_ids": list(result.archived_ids),
            },
        )

    return Tool(
        ToolDefinition(
            name=SAVE_MEMORY_TOOL,
            description=(
                "保存、演进或合并当前角色的记忆。临时心情或阶段性约束默认用 category='note' 避免过度泛化；"
                "健康禁忌、过敏与核心底线请设 pinned=true；顺手补充 2-5 个上位或场景 keywords；"
                "相对天数过期用 ttl_days（1-365），具体日历日期请先调用 get_local_time 再填 expires_at（YYYY-MM-DD）；"
                "取代旧记忆时将旧 ID 填入 replaces_ids。"
            ),
            parameters=_SaveMemoryInput.model_json_schema(),
        ),
        execute,
        ToolMetadata(
            domain="memory",
            risk_level="L1",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
        ),
    )
