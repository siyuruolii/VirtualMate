"""提供保存、演进或合并当前角色长期记忆与近期便签的内置工具。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..memory import MemoryCategory, MemoryStore
from ..tool import (
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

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

    text: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "简洁陈述的记忆正文（1–500 字），尊重用户所用语种与核心实体原文，"
            "相对时间需结合当前日期写为具体日期，勿含密钥或密码。"
        ),
    )
    category: MemoryCategory = Field(
        description=(
            "记忆分类：preference(偏好)、profile(个人事实)、"
            "relationship(互动约定)、project(长期事项)、note(临时动态/待办，默认避免过度泛化)。"
        )
    )
    keywords: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="2–8 个检索关键词或上位场景词（保留原文核心词），便于后续召回。",
    )
    replaces_ids: list[str] = Field(
        default_factory=list,
        description="要取代或合并的旧记忆 ID 列表；涉及状态、数量增减或计划演进时填入并写出最新汇总状态，旧条目会自动归档。",
    )
    pinned: bool = Field(
        default=False,
        description="是否置顶常驻；仅用于长期健康禁忌、过敏与核心底线（设为 true），category='note' 临时便签请保持 false。",
    )
    expires_at: str | None = Field(
        default=None,
        description="具体过期日期（YYYY-MM-DD），仅 category='note' 时可用；需先调 get_local_time 确认日期。",
    )
    ttl_days: int | None = Field(
        default=None,
        ge=1,
        le=365,
        description="相对过期天数（1–365 天），仅 category='note' 时可用；与 expires_at 二选一，相对期限（如‘这三四天’）可直接传 ttl_days。",
    )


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
                "保存、演进或合并当前角色记忆。用户提及重要偏好/事实/健康禁忌或持续数天的短期状态/忌口时应主动静默调用落盘"
                "（短期状态用 note + ttl_days）；勿存一次性闲聊、微任务或密钥。"
            ),
            parameters=build_tool_parameters(_SaveMemoryInput),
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
        input_model=_SaveMemoryInput,
    )
