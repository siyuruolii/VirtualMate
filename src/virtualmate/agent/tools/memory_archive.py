"""提供将当前角色失效或已完成记忆移入已归档安全网的内置工具。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..memory import MemoryStore
from ..tool import (
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

ARCHIVE_MEMORY_TOOL = "archive_memory"


class _ArchiveMemoryInput(BaseModel):
    """校验归档角色记忆的输入参数，不包含 role_id。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    memory_id: str = Field(
        min_length=1,
        description="要归档的活跃记忆 ID（可从当前记忆列表或 search_memories 获取）。",
    )


def archive_memory_tool(memory_store: MemoryStore) -> Tool:
    """为已绑定当前角色的 MemoryStore 构造 archive_memory 内置工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """将指定活跃记忆软归档，返回不含正文的安全元数据。"""
        parsed = _ArchiveMemoryInput.model_validate(arguments)
        try:
            archived_id = memory_store.archive(parsed.memory_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return ToolResult.from_text(
            f"已归档记忆（id={archived_id}）。",
            metadata={"action": "archived", "memory_id": archived_id},
        )

    return Tool(
        ToolDefinition(
            name=ARCHIVE_MEMORY_TOOL,
            description="将当前角色不再适用、已过期或已完成的活跃记忆软归档（可恢复，不物理删除）。",
            parameters=build_tool_parameters(_ArchiveMemoryInput),
        ),
        execute,
        ToolMetadata(
            domain="memory",
            risk_level="L1",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            idempotency="idempotent_write",
        ),
        input_model=_ArchiveMemoryInput,
    )
