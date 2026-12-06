# 后台任务注册表、事件收件箱与内部系统事件记录

Verified against: main@996427d (2026-12-06)

本决定承接并扩展 [ADR 0008](0008-host-command-tool.md)（单次执行的宿主命令工具）与 [ADR 0010](0010-unified-conversation-entries.md)（统一只增会话记录流与双视图投影），为长耗时工具执行与异步事件唤醒建立持久化边界、进程树生命周期与模型上下文投影规范：

- **扩展 ADR 0008，为宿主命令引入显式双模式与通用任务控制工具**：保留默认同步 `bash`（`background: bool = False`，最大 `600s`），明确禁止同步超时自动静默升级为后台运行；仅当模型显式传入 `background=True` 且经包含后台模式标示的人工审批后，才启动受管后台进程树（共享跨平台 `WindowsJob`/进程组回收与 `50 KiB` 尾窗缓冲辅助）。后台任务受每角色最多 **`3` 个**并发（在审批前通过工具可用性钩子预检）及最长 **`30` 分钟（`1800s`）**运行上限约束；配套新增角色隔离、免二次审批的通用 `task_output` 与 `task_stop` 工具。应用退出前必须先回收全部 `bash` 进程树再关闭数据库，角色删除前也必须先等待后台任务彻底退出以释放 Windows 工作目录句柄。
- **业务数据库升级至 `SCHEMA_VERSION = 9`，新增 `task_registry` 与 `inbox`**：采用 `virtualmate-v9.sqlite3`（沿用开发期[工程协作规则](../engineering-workflow.md#开发数据重置与证据保留)干净重建，对旧版库快速失败），引入独立业务包 `virtualmate.tasks`（纯模型 `task.py` 与零模型仓储 `repository.py`）和 `virtualmate.inbox`（纯模型 `event.py` 与零模型仓储 `repository.py`），严格维持模型与持久化隔离。`task_registry` 与 `inbox` 均外键关联 `roles(id) ON DELETE CASCADE`；`inbox` 通过 `UNIQUE (role_id, dedupe_key)` 与单事务“更新任务终态 + 入队事件”保证幂等防重；冷启动时静默将 `ephemeral` 遗留运行任务收敛为 `interrupted`（预留 `resumable` 恢复钩子）并将 `deliver_on_restart = 0` 的待投递事件标为 `expired`。
- **扩展 ADR 0010，以 `SystemEventEntry` → `SystemEventMessage` 承载事件消费并拒绝伪造 `UserMessage`**：后台任务完成或外部事件被认领时，在同一事务内作为 `kind = 'system_event'`（`message_id IS NULL`、`search_text = ''`）写入 `conversation_entries`，既不出现在 `entries_for_role` 用户聊天流，也不污染 FTS5 历史检索；运行期投影为 `SystemEventMessage`（`ContextMessage = Message | SystemEventMessage`），杜绝伪造 `UserMessage` 带来的 URL 白名单穿透、主语种检测/记忆召回偏移与 L2 压缩轮次锚点破坏。在适配器边界投影为 `role="user"` 并合并连续 `user` 角色消息；同时保持 `chat.stop` 不杀死后台任务、事件唤醒单调继承污点（`bash` → `workspace`/`local_tainted`，外部事件 → `external`）与全部审批门禁，并将运行轨迹以 `trigger="wakeup"` 按零正文隐私契约记入独立 `traces.sqlite3`。
