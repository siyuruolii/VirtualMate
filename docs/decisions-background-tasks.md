# 后台任务、事件收件箱与自主唤醒设计决策记录

Verified against: main@996427d (2026-12-06)

本文记录 VirtualMate「后台任务（Background Task）、事件收件箱（Event Inbox）与自主事件唤醒（Event Wakeup）」在 Gate 1 与 Gate 2 阶段确认的产品边界、并发安全底线、生命周期契约、明确排除项（Non-Goals）与垂直切片验收标准，作为 [后台任务、事件收件箱与自主唤醒架构设计](design/background-tasks.md) 及各实施分片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[桌面指南](desktop.md)、[工程协作与记录](engineering-workflow.md)、[ADR 0003（Agent 运行与业务数据分离）](adr/0003-agent-runtime-boundary.md)、[ADR 0008（单次执行的宿主命令工具）](adr/0008-host-command-tool.md)、[ADR 0010（统一只增会话记录流与双视图投影）](adr/0010-unified-conversation-entries.md) 与 [ADR 0012（后台任务注册表、事件收件箱与内部系统事件记录）](adr/0012-background-tasks-and-event-inbox.md)。

---

## 已确认产品与安全边界决策

### 1. 显式双模式 `bash`、人工审批与并发/超时上限

- **显式 `background: bool = False` 双模式**：沿用单一 `bash` 工具名，新增可选布尔参数 `background`（默认 `False`）。
  - `background=False`：保持 [ADR 0008](adr/0008-host-command-tool.md) 的同步单次执行路径与 `600s`（10 分钟）超时上限。
  - `background=True`：立即启动受管异步进程树并在注册表登记为运行中后台任务，向当前模型轮次返回紧凑的任务句柄（`task_id`、状态与查看指引）以便当前轮次收敛，不阻塞对话流。
- **严禁同步超时自动升级（No sync timeout auto-promote）**：同步调用超时后仍按既有策略终止进程树并返回超时终态，**绝不**静默转为后台任务；是否改为后台运行必须由模型在明确意图下显式传入 `background=True`。
- **保留人工审批并标示后台模式**：`bash` 属于 `host_command` 能力域且保持 `requires_approval_always=True`。当 `background=True` 时，审批详情与前端审批卡片显式标示**后台运行模式指示器**（含后台上限提示），使用户在批准前清晰知晓该命令将在本轮结束后继续运行；若当前角色后台任务并发数已满，在**弹出审批前**即快速失败拒绝，避免用户批准后立即被并发限制驳回。
- **单角色并发上限与后台运行超时硬上限**：
  - 每个角色同一时刻最多同时拥有 **`3` 个**活动后台任务（`pending` 与 `running` 合计 `MAX_CONCURRENT_TASKS_PER_ROLE = 3`），角色之间互不挤占；
  - 后台 `bash` 任务最大运行时长硬上限为 **`30` 分钟（`1800` 秒）**（可通过 `timeout` 参数设定不超过 `1800s` 的值，未提供时默认 `1800s`）；超时后强制回收完整进程树，任务状态记为 `timed_out` 并入队事件唤醒角色。

### 2. 通用后台任务控制工具：`task_output` 与 `task_stop`

- **通用命名与多类型扩展性**：新增 `task_output` 与 `task_stop` 两枚独立内置工具（遵循单工具单文件规范，挂载至通用能力边界），面向后台 `bash` 与未来其它后台任务类型统一暴露，不以 `bash_output` / `bash_kill` 绑定单一实现。
- **严格按角色隔离（Role-scoped）**：两条工具均只允许访问或停止归属当前会话角色（`role_id`）的后台任务；传入不存在或归属其它角色的 `task_id` 时一律 fail-closed 拒绝。
- **免二次审批（No secondary approval）**：`task_output`（只读 `L0` 查询任务状态、增量与尾部输出）与 `task_stop`（终止本角色名下的后台任务进程树并记为 `cancelled`）**不触发二次人工审批**，确保模型可自主观测进展并及时止损。

### 3. SQLite `SCHEMA_VERSION = 9` 干净建库与约束设计

- **升级业务库至 `SCHEMA_VERSION = 9`**：桌面端数据文件切换为 `virtualmate-v9.sqlite3`。依据开发期[工程协作规则](engineering-workflow.md#开发数据重置与证据保留)，对旧版本业务库（`v1..v8`）保持版本检查快速失败，不做自动迁移。
- **核心表与外键级联**：
  - `task_registry`：按角色持久化任务标识、类型（`kind`）、恢复策略（`recovery_policy`）、状态（`status`）、简述、来源调用标识、有界尾部输出（`output_tail` / `output_truncated`）、检查点/退出码与生命周期时间戳，`role_id REFERENCES roles(id) ON DELETE CASCADE`。
  - `inbox`：按角色排队持久化待投递事件，`role_id REFERENCES roles(id) ON DELETE CASCADE`，`task_id REFERENCES task_registry(id) ON DELETE CASCADE`，提供单调自增序列 `seq`、事件来源（`source`）、类型（`kind`）、可信度标签（`trust`）、重启投递策略（`deliver_on_restart`）及消费追踪字段。
- **幂等去重契约**：`inbox` 声明 `UNIQUE (role_id, dedupe_key)` 唯一约束，配合 `INSERT OR IGNORE` 保证同一角色在同一幂等键下至多入队一条事件（`dedupe_key IS NULL` 时允许多次独立入队）。

### 4. 应用关闭、冷启动对账与可恢复扩展钩子

- **优雅关闭严格顺序**：应用关闭时先通知并等待全部活动后台 `bash` 进程树彻底终止（Windows 关闭 `WindowsJob` 句柄，POSIX 终止独立进程组）及后台协调器收尾完毕，**之后**才关闭 `traces.sqlite3` 与 `virtualmate-v9.sqlite3`，严禁在子进程或异步收尾任务仍在写库时提前关闭数据库连接。
- **冷启动对账（Cold Startup Reconciliation）**：应用启动连接数据库后，立即在单事务内执行确定性对账：
  - 对 `status IN ('pending', 'running')` 且 `recovery_policy = 'ephemeral'` 的任务（如随上一进程退出已消亡的本机 `bash` 任务），**静默**收敛为 `interrupted`（不向 `inbox` 入队虚假终态事件，避免冷启动唤醒风暴）；
  - 对 `recovery_policy = 'resumable'` 的任务保留扩展恢复钩子与分流路径（当前 v9 默认不自动拉起本机子进程，为后续可断点续传作业预留接口）；
  - 对 `inbox` 中 `status = 'pending'` 且 `deliver_on_restart = 0` 的瞬态待投递事件统一标记为 `expired`，防止过时的上轮本地事件在重启后误触发模型回复；`deliver_on_restart = 1` 的持久外部事件保留 `pending` 等待后续消费。

### 5. 事件唤醒、纯对话流、污点继承与交互生命周期

- **唤醒调度与竞态收敛**：
  - **空闲立即唤醒**：当角色当前无活动运行（聊天、恢复或其它唤醒）且 `inbox` 存在 `pending` 事件时，立即调度一次自主唤醒运行（`trigger = "wakeup"`）。
  - **忙碌合并延后（Coalesce）**：若事件入队时角色正在运行，**不打断**当前运行，也不并发启动第二个运行；待当前运行以终态（`ChatOutcome`）落定后，将期间累积的全部 `pending` 事件**合并为单次**唤醒运行。
  - **与 `chat.send` 竞态吸收**：若用户在唤醒尚未抢占运行锁前发起 `chat.send`（或 `retry` / `continue`），该次用户运行在启动窗口内**直接吸收**当前全部 `pending` 收件箱事件作为上下文前置内部系统事件一并提交，不再额外触发冗余的独立唤醒运行。
- **纯对话流与零 UI/FTS5 污染（拒绝伪造 `UserMessage`）**：
  - 已消费的收件箱事件在 `conversation_entries` 中落盘为 **`SystemEventEntry`（`kind = 'system_event'`）**，并在运行时投影为 **`SystemEventMessage`**（纳入 `ContextMessage = Message | SystemEventMessage`）；
  - **严格拒绝伪造 `UserMessage`**：`SystemEventEntry` 对聊天 UI 历史视图（`entries_for_role` 仅读取 `kind = 'message'`）、侧栏会话摘要（`ConversationPreview`）与历史检索索引（`conversation_entries_fts` 的 `search_text` 为空）**完全不可见**；同时避免污染用户 URL 免审白名单、主语种检测（`detect_messages_language`）与记忆召回查询。
- **污点继承与审批保留**：
  - 唤醒运行严格保持常规工具审批策略，**不赋予**任何免审特权（高风险动作依然通过标准 `ApprovalDetails` 推送界面等待人工裁决）；
  - 唤醒运行单调继承被消费事件的 `trust` 等级作为运行初始安全污点：来自 `bash` 后台任务的事件默认携带 **`workspace`（并同步设置 `local_tainted=True`）**，来自外部 webhook 等外部源的事件携带 **`external`**，防止不可信后台产出或外部通知诱导模型静默外泄本机数据。
- **与停止、人设编辑及删除角色的协同边界**：
  - **`chat.stop` 不终止后台任务**：用户点击「停止」仅中断当前对话生成或当前唤醒运行，后台正在执行的任务继续独立运行；终止后台任务必须显式通过 `task_stop` 工具（或角色删除/应用关闭）触发。
  - **人设编辑不阻塞**：仅存在后台运行任务但当前无活动对话/记忆整理运行时，不锁定角色卡人设编辑（人设变更仍按既有人设锚定规则生效）。
  - **删除角色先停后清**：执行删除角色时，先强制停止并等待该角色名下全部后台任务进程树退出及 Windows `cwd` 目录句柄彻底释放，再清理托管默认工作区、聊天附件与头像，最后通过 `roles.delete` 级联清空 `task_registry`、`inbox` 与 `conversation_entries`。
- **条件渲染的 React 状态栏**：聊天界面顶部/输入区上方仅在当前角色存在活动或待关注的后台任务时条件渲染紧凑的状态条，实时展示任务摘要、状态与耗时；无后台任务时零占位。

---

## 明确排除项（Non-Goals）

- 不支持跨应用重启自动复活或接管上一进程启动的本机 `bash` 进程（重启统一收敛为 `interrupted`）。
- 不支持 `bash` 同步执行（`background=False`）超时后自动静默升级为后台任务。
- 不支持跨角色共享后台任务配额或通过 `task_output` / `task_stop` 跨角色操作任务。
- 不在聊天消息流 UI 中渲染伪造的用户气泡或独立的“系统事件卡片”（任务状态仅通过条件状态栏与角色自然回复体现）。
- 不在本阶段实现外部 HTTP Webhook 接收服务、通用 Cron/定时任务调度器或持久 `resumable` 任务断点恢复执行器（仅在数据模型与对账逻辑中预留枚举与扩展钩子）。
- 不在 `roles.delete` 时跨库清除 `traces.sqlite3` 中已记录的 `trigger="wakeup"` 运行轨迹。

---

## 分片验收标准

### Slice 1：决策/设计文档、SQLite v9、`tasks` / `inbox` 业务包与契约单测

1. 落盘 [后台任务、事件收件箱与自主唤醒设计决策记录](decisions-background-tasks.md)、[后台任务、事件收件箱与自主唤醒架构设计](design/background-tasks.md)、[ADR 0012](adr/0012-background-tasks-and-event-inbox.md)，并更新 [GLOSSARY.md](../GLOSSARY.md)，通过 `verify_doc_links`。
2. [storage/\_\_init\_\_.py](../src/virtualmate/storage/__init__.py) 升级至 `SCHEMA_VERSION = 9`，新增 `task_registry` 与 `inbox` DDL 及索引。
3. 新增独立业务包 `src/virtualmate/tasks/`（纯模型 `task.py` 与零模型仓储 `repository.py`）和 `src/virtualmate/inbox/`（纯模型 `event.py` 与零模型仓储 `repository.py`），纳入 `pyproject.toml` `import-linter` 边界与 `scripts/verify.py` `PERSISTENCE_HELPER_PACKAGES`。
4. 新增 `tests/test_tasks_and_inbox.py`，覆盖任务注册、3 并发统计、单事务完成+入队、幂等去重、级联删除与冷启动对账，通过 `uv run --locked python scripts/verify.py --fast`。

### Slice 2：`SystemEventEntry` → `SystemEventMessage`、OpenAI 投影与上下文治理

1. 在 [entry.py](../src/virtualmate/conversations/entry.py) 与 [repository.py](../src/virtualmate/conversations/repository.py) 新增 `SystemEventEntry`（`entries_for_role` 不可见、FTS5 `search_text` 为空）。
2. 在 [message.py](../src/virtualmate/messages/message.py) 新增 `SystemEventMessage` 与 `ContextMessage = Message | SystemEventMessage`，并保持 `UserMessage` 独立纯净。
3. 更新 [openai\_chat.py](../src/virtualmate/adapters/openai_chat.py) `_build_provider_messages` 投影与连续 `user` 角色消息合并，更新 L1 裁剪、L2 压缩边界、`PersonaUpdatedEntry` / `MemoryUpdatedEntry` 锚定、`recovery_for_timeline` 及语言/URL 隔离。

### Slice 3：`BackgroundTaskPort`、`bash` 后台模式、`task_output` / `task_stop` 与应用编排协调

1. 抽离 `src/virtualmate/agent/tools/_bash_process.py`，定义 `src/virtualmate/agent/tasks.py`（`BackgroundTaskPort`）及 [tool.py](../src/virtualmate/agent/tool.py) `Tool.check_availability`，实现 `bash(background=True)`、`task_output` 与 `task_stop`。
2. 实现 `src/virtualmate/application/_tasks.py`（`BackgroundTaskCoordinator`）并在 [chat.py](../src/virtualmate/application/chat.py)、[\_turn\_runner.py](../src/virtualmate/application/_turn_runner.py) 与 [roles.py](../src/virtualmate/application/roles.py) 接入空闲唤醒、忙碌合并、`chat.send` 吸收、零 `await` 认领、污点继承、`RoleLifecycle.delete_async` 与 `traces.sqlite3` `trigger="wakeup"`。

### Slice 4：桌面 `tasks.*` IPC、优雅关闭、React 条件状态栏、E2E 回归与文档收口

1. 扩展 [protocol.py](../src/virtualmate/desktop/protocol.py) 与 [\_\_main\_\_.py](../src/virtualmate/desktop/__main__.py) 接入 `tasks.*` 查询/取消与后台任务更新通知，落实冷启动对账与“先停任务树、再关 DB”关闭顺序。
2. 在渲染层实现条件显示的后台任务状态栏与 `bash` 后台审批模式指示器，补充 Playwright Electron E2E 测试，并同步更新 [首版架构](architecture.md) 与 [桌面指南](desktop.md)。
