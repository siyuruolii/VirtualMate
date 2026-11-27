# 统一只增会话记录流与双视图投影

本决定延续并落地 [ADR 0005](0005-messages-entries-and-events.md)（Entry 承载会话事实）与 [ADR 0006](0006-continuous-role-chat.md)（用户可见历史与模型上下文分离）。随着历史工具结果裁剪与未来长对话摘要压缩等上下文变换能力引入，业务库不能原地改写或删减原始消息，也不应为每种上下文操作单独建表造成时序割裂。

业务数据库升级为 `SCHEMA_VERSION = 4`（桌面端数据文件为 `virtualmate-v4.sqlite3`，沿用开发期[工程协作规则](../engineering-workflow.md#开发数据重置与证据保留)，对旧版本库保持快速失败，不做 v3 自动迁移），将原 `message_entries` 表替换为统一的只增记录表 `conversation_entries`：

- 同一对话内所有记录共享单调递增的 `position` 时间线，通过 `kind` 区分事实类型，当前包含 `message` 与 `tool_result_pruned`，未来引入 `compaction` 等新变体无需改表或新增表；
- 当 `kind = 'message'` 时，`message_id` 非空且全局唯一，`payload` 存储完整原始 `Message` JSON；当 `kind != 'message'` 时，数据库约束强制 `message_id IS NULL`，`payload` 存储该事实的结构化载荷（如 `{"target_message_ids": [...]}`）；
- 删除角色时继续沿 `roles -> conversations -> conversation_entries` 外键级联清理该角色的全部原始消息与上下文事实记录，不影响独立轨迹库 `traces.sqlite3`。

领域模型层在 `virtualmate.conversations` 中以判别联合 `ConversationEntry = MessageEntry | ToolResultPrunedEntry`（按 `type` 区分）表达统一记录流，仓储层 `Conversations` 提供明确的双视图投影：

- **用户历史视图（`entries_for_role`）**：仅按 `kind = 'message' ORDER BY position` 返回 `MessageEntry`，保证聊天界面与 `messages.list` / `chat.history` 始终完整展示从第一天起的全部消息与工具结果原文，对用户透明；
- **完整时间线视图（`timeline_for_role`）**：按 `ORDER BY position` 返回包含消息与上下文事实的完整 `ConversationEntry` 序列，供应用层与 Agent 运行时在每次运行（含应用重启后）确定性重放既有上下文变换状态，确保已裁剪边界单调保持、不回退。
