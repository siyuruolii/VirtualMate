# 后台任务、事件收件箱与自主唤醒架构设计

Verified against: main@996427d (2026-12-06)

上游产品决策、安全边界与分片验收标准见 [后台任务、事件收件箱与自主唤醒设计决策记录](../decisions-background-tasks.md)、[领域术语](../../GLOSSARY.md)、[首版架构](../architecture.md)、[ADR 0008（单次执行的宿主命令工具）](../adr/0008-host-command-tool.md)、[ADR 0010（统一只增会话记录流与双视图投影）](../adr/0010-unified-conversation-entries.md)、[ADR 0012（后台任务注册表、事件收件箱与内部系统事件记录）](../adr/0012-background-tasks-and-event-inbox.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 包边界与依赖方向

本架构严格遵守仓库 `import-linter` 跨包分层与“数据模型和持久化分离”（见 [architecture.md](../architecture.md#数据模型与持久化分离)）规则：

```text
desktop (__main__.py, protocol.py)
  └─▶ application (chat.py, _turn_runner.py, _tasks.py, roles.py, _timeline.py)
        ├─▶ agent (tool.py, tasks.py, tools/{bash,_bash_process,task_output,task_stop}.py, context/, compaction/, loop.py)
        │     └─▶ adapters.provider / messages (仅窄协议与值模型，零 sqlite3 / business repo 导入)
        ├─▶ tasks (task.py, repository.py)        # 独立业务包：受 import-linter 保护
        ├─▶ inbox (event.py, repository.py)       # 独立业务包：受 import-linter 保护
        ├─▶ conversations (entry.py, repository.py)
        └─▶ storage (__init__.py, SCHEMA_VERSION = 9)
```

1. **独立业务包 `virtualmate.tasks`**（规划路径 `src/virtualmate/tasks/`）：
   - 对外仅通过 `src/virtualmate/tasks/__init__.py` 导出公开符号（纳入 `pyproject.toml` `protected` 契约）；禁止依赖 `agent`、`application`、`desktop`、`adapters`、`traces` 或 `evaluation`。
   - `task.py`（纯冻结 Pydantic v2 模型，零 `sqlite3` / 仓储导入）：定义 `TaskKind`、`RecoveryPolicy`、`TaskStatus`、`BackgroundTask`、`BackgroundTaskView`、`StartupTaskReconciliation`。
   - `repository.py`：`TaskRegistry(connection)`（零模型定义、零模型定义原语导入，纳入 [verify.py](../../scripts/verify.py) `PERSISTENCE_HELPER_PACKAGES`），提供 `create`、`get`、`list_for_role`、`count_active_for_role`、`update_output_tail`、`complete_in_tx`、`complete`、`reconcile_startup_in_tx`。
2. **独立业务包 `virtualmate.inbox`**（规划路径 `src/virtualmate/inbox/`）：
   - 同样受 `import-linter` 业务隔离与公开入口保护，禁止反向依赖 `agent`、`application`、`desktop` 等层。
   - `event.py`（纯冻结 Pydantic v2 模型，零 `sqlite3` / 仓储导入）：定义 `InboxSource`、`EventTrust`、`InboxStatus`、`InboxEvent`、`StartupInboxReconciliation`。
   - `repository.py`：`EventInbox(connection)`（零模型定义、零模型定义原语导入，纳入 `PERSISTENCE_HELPER_PACKAGES`），提供 `enqueue_in_tx`（基于 `(role_id, dedupe_key)` 执行 `INSERT OR IGNORE`）、`enqueue`、`has_pending`、`list_pending`、`claim_pending_in_tx`、`expire_non_restartable_in_tx`。
3. **Agent 运行时窄端口与共享进程辅助**：
   - `src/virtualmate/agent/tasks.py`（规划）：定义 `BackgroundTaskPort` 协议及最小输入/输出值模型，使工具层仅通过注入端口与后台任务子系统交互，保持 `virtualmate.agent` 对 `tasks` / `inbox` / `sqlite3` / `application` 的零导入隔离。
   - `src/virtualmate/agent/tools/_bash_process.py`（规划）：从 [bash.py](../../src/virtualmate/agent/tools/bash.py) 抽离跨平台进程树启动、输出尾窗缓冲与终止回收逻辑，供同步 `bash` 与后台协调器共用，消除重复代码。内容涵盖：
     - 平台命令装配（Windows PowerShell `-EncodedCommand` / macOS Zsh / Linux Bash）与最小安全环境变量（`_env.py`）；
     - Windows `_WINDOWS_LAUNCHER` + [WindowsJob](../../src/virtualmate/agent/tools/_windows_job.py)（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）与 POSIX 独立进程组（`start_new_session=True` / `os.killpg`）完整进程树回收；
     - `50 KiB`（`50 * 1024` 字节）UTF-8 安全边界截断滚动尾部缓冲与节流进度快照。
   - 内置工具遵循单工具单文件规则（`verify_tool_modules`）：[bash.py](../../src/virtualmate/agent/tools/bash.py) 仅定义 `bash`（新增 `background: bool = False`），`src/virtualmate/agent/tools/task_output.py` 与 `src/virtualmate/agent/tools/task_stop.py` 各自仅定义一个 `Tool(...)`。
4. **应用层后台协调器**：
   - `src/virtualmate/application/_tasks.py`（规划）：`BackgroundTaskCoordinator`，受 `virtualmate.application` 公开入口契约保护，统筹：
     - 内存态运行句柄表（异步任务、`WindowsJob`/进程组句柄、超时控制）；
     - 每角色 `3` 并发配额与 `1800s`（30 分钟）后台最大运行时长强制回收；
     - 单事务任务终态更新 + 收件箱事件入队；
     - 唤醒防重调度与 `RoleLifecycle` / 桌面退出时的进程树停止及等待屏障。

---

## 2. SQLite `SCHEMA_VERSION = 9` DDL 与状态归属表

### 2.1 `task_registry` 与 `inbox` 表结构

在 [storage/\_\_init\_\_.py](../../src/virtualmate/storage/__init__.py) 将 `SCHEMA_VERSION` 升至 `9`，追加以下表与索引：

```sql
CREATE TABLE IF NOT EXISTS task_registry (
    id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
    recovery_policy TEXT NOT NULL DEFAULT 'ephemeral' CHECK (recovery_policy IN ('ephemeral', 'resumable')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted')),
    summary TEXT NOT NULL CHECK (length(trim(summary)) > 0),
    origin_run_id TEXT,
    origin_tool_call_id TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    output_tail TEXT NOT NULL DEFAULT '',
    output_truncated INTEGER NOT NULL DEFAULT 0 CHECK (output_truncated IN (0, 1)),
    checkpoint_json TEXT,
    exit_code INTEGER,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    updated_at TEXT NOT NULL,
    CHECK (
        (status IN ('pending', 'running') AND ended_at IS NULL)
        OR (status NOT IN ('pending', 'running') AND ended_at IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_task_registry_role_status_started
    ON task_registry(role_id, status, started_at);
CREATE INDEX IF NOT EXISTS idx_task_registry_role_updated
    ON task_registry(role_id, updated_at DESC, id);

CREATE TABLE IF NOT EXISTS inbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL CHECK (length(trim(id)) > 0),
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (length(trim(source)) > 0),
    kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
    trust TEXT NOT NULL CHECK (trust IN ('trusted', 'workspace', 'external')),
    dedupe_key TEXT,
    task_id TEXT REFERENCES task_registry(id) ON DELETE CASCADE,
    deliver_on_restart INTEGER NOT NULL DEFAULT 0 CHECK (deliver_on_restart IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'consumed', 'expired', 'dropped')),
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    consumed_run_id TEXT,
    consumed_entry_id TEXT,
    UNIQUE (role_id, dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_inbox_role_pending
    ON inbox(role_id, status, seq);
```

### 2.2 状态归属表（State Ownership）

| 状态维度 | 权威归属组件 | 持久化介质 | 生命周期与一致性职责 |
| --- | --- | --- | --- |
| 任务记录、终态与尾部输出 | `TaskRegistry`（`virtualmate.tasks`） | `task_registry` 表 | 记录跨轮次可查询的权威状态；每 100ms 节流或终态刷盘 `output_tail`（`<= 50 KiB`）；角色删除时随 `ON DELETE CASCADE` 自动清理 |
| OS 子进程、管道与超时任务 | `BackgroundTaskCoordinator`（`application/_tasks.py`） | 纯内存句柄表 | 持有活动 `asyncio.Task`、`WindowsJob`/PGID 句柄与实时字节尾窗；应用重启时全部清零并由冷启动对账将遗留 `ephemeral` 任务置为 `interrupted` |
| 待投递/已消费异步事件 | `EventInbox`（`virtualmate.inbox`） | `inbox` 表 | 通过 `UNIQUE (role_id, dedupe_key)` + `INSERT OR IGNORE` 幂等入队；冷启动将 `deliver_on_restart=0` 置为 `expired`；认领与入账同事务置为 `consumed` |
| 对话时间线已消费事件事实 | `Conversations`（[conversations/repository.py](../../src/virtualmate/conversations/repository.py)） | `conversation_entries` 表 | 以 `kind = 'system_event'` 永久保留事件消费顺序（`message_id IS NULL`，`search_text = ''`），供模型上下文重放而不暴露给界面与 FTS5 |
| 单角色活动运行锁与唤醒合并 | `Chat`（[application/chat.py](../../src/virtualmate/application/chat.py)） | 纯内存 `ActiveRun` 与唤醒标记 | 保证同一角色同一时刻至多存在 1 个 `ActiveRun`（普通对话或自主唤醒二选一），运行结束后合并消费剩余 `pending` 事件 |

---

## 3. `SystemEventEntry` → `SystemEventMessage` 与上下文/适配器全链路

### 3.1 领域模型与双视图隔离

```text
inbox (pending)
  │  claim_pending_in_tx() + append SystemEventEntry (同事务)
  ▼
conversation_entries (kind='system_event', message_id=NULL, search_text='')
  ├─▶ entries_for_role()   [kind='message']            ──▶ UI 聊天流 & ChatHistory（不可见）
  └─▶ timeline_for_role()  [ORDER BY position]         ──▶ _project_runtime_timeline()
                                                             └─▶ ContextMessage = Message | SystemEventMessage
                                                                   └─▶ OpenAIChatModel._build_provider_messages()
```

1. **会话记录项扩展（[conversations/entry.py](../../src/virtualmate/conversations/entry.py)）**：
   - 新增 `SystemEventEntry`（`type: Literal["system_event"] = "system_event"`），纳入 `ConversationEntry` 判别联合，携带 `event_id`、`source`、`kind`、`trust`、`summary`、`payload` 及可选 `task_id`。
   - 数据库约束复用 `(kind != 'message' AND message_id IS NULL)`；写库时 `search_text` 恒为 `""`，确保 `conversation_entries_fts` 不索引系统事件技术文本。
   - `entries_for_role`（以及 `Chat.history` / `ConversationPreview`）继续仅读取 `kind = 'message'`，保证聊天界面与侧栏预览完全纯净。
2. **上下文消息模型扩展（[messages/message.py](../../src/virtualmate/messages/message.py)）**：
   - 保持持久会话消息联合 `type Message = UserMessage | AssistantMessage | ToolResultMessage` 不变；
   - 新增只读上下文消息模型 `SystemEventMessage`（`role: Literal["system_event"] = "system_event"`，包含稳定标识、来源、类型、可信度与格式化文本载荷），并定义上下文专用联合 **`type ContextMessage = Message | SystemEventMessage`**，显式区分“用户与角色对话记录”与“送往模型的运行上下文序列”。

### 3.2 为什么拒绝伪造 `UserMessage`

在架构评审中，将异步事件直接伪装成 `UserMessage` 入库或送模会导致四类结构性缺陷，因此被明确否决：

1. **URL 白名单安全绕过**：[chat.py](../../src/virtualmate/application/chat.py) 与权限层通过 `extract_user_urls` 提取 `UserMessage` 中用户原文给出的 URL，作为后续 `web_fetch` 免审放行依据。若后台命令输出或外部事件伪装为 `UserMessage`，攻击者诱导注入的任意 URL 将直接进入用户 URL 白名单并穿透 `local_tainted` 围栏。
2. **主语种检测与记忆召回偏移**：[language.py](../../src/virtualmate/agent/context/language.py) 的 `detect_messages_language` 刻意跳过 `ToolResultMessage` 而优先提取 `UserMessage` 文本判断语言提示；同时 `_latest_user_text` 驱动 Tier 2 溢出记忆召回。伪造 `UserMessage` 会用英文进程输出或系统结构文本覆盖中文对话语种并误导记忆检索词。
3. **L2 压缩回合计数与过渡锚点破坏**：[splitting.py](../../src/virtualmate/agent/context/splitting.py) 的 `min_keep_complete_turns` 与切分边界将 `UserMessage` 视为自然人提问轮次起点，[\_timeline.py](../../src/virtualmate/application/_timeline.py) 也将 `PersonaUpdatedEntry` / `MemoryUpdatedEntry` 锚定至后续首条 `UserMessage`。伪造 `UserMessage` 会虚增轮次计数挤占真实用户历史，并把人设/记忆提醒错位锚定到机器事件上。
4. **UI 与全文检索污染**：伪造 `UserMessage` 若进入 `conversation_entries` 势必污染用户聊天记录、侧栏预览与 `search_history`（FTS5），需引入大量特判过滤；采用独立 `SystemEventEntry` → `SystemEventMessage` 则在数据模型层天然隔离。

### 3.3 OpenAI 协议投影与连续 `role="user"` 消息合并

在 [openai\_chat.py](../../src/virtualmate/adapters/openai_chat.py) 的 `_build_provider_messages` 中：

- **角色投影**：由于 OpenAI Chat Completions 仅支持 `system` / `user` / `assistant` / `tool` 角色，`SystemEventMessage` 在协议边界被包装为结构化围栏文本（例如 `<system_event source="..." trust="...">...</system_event>`，不可信来源附加 `<untrusted_content>` 隔离提示），并投影为 `{"role": "user", "content": ...}` 消息项（`SystemEventMessage` 的 `trust` 不受模型文本混淆，依然独立保留在运行时污点计算中）。
- **连续 `user` 角色消息合并（Consecutive user-role coalescing）**：当上下文序列出现连续多条均投影为 `role="user"` 的消息时（常见场景：连续积累多条 `SystemEventMessage`、一条 `SystemEventMessage` 后紧跟用户吸收并发出的 `UserMessage`、或工具图片合成的 `role="user"` 消息紧跟 `SystemEventMessage`），`_build_provider_messages` 在输出前执行合并通道：
  - 将连续 `role="user"` 消息按时间顺序合并为单条 `{"role": "user", ...}` 消息；
  - 纯文本片段按 `"\n\n"` 顺序拼接；若其中包含多模态图片 `parts`（如 `ephemeral_user_images` 或 `ephemeral_tool_images`），则保留列表结构，将前序合并文本作为首段 `text` part 后再拼入其余文本与 `image_url` parts，保证既兼容严格要求 `user/assistant` 交替的 OpenAI 兼容供应商，又不丢失任何文本或图片内容。

### 3.4 上下文治理、锚定与恢复适配

- **L1 历史工具结果裁剪（[pruning.py](../../src/virtualmate/agent/context/pruning.py)）**：`SystemEventMessage` 计入上下文总 token 估算，但不参与 `ToolResultMessage` 水位裁剪替换（本身即为有界摘要，保留完整事件边界）。
- **L2 滚动摘要压缩（[splitting.py](../../src/virtualmate/agent/context/splitting.py)）**：
  - `select_compaction_split` 计算 `min_keep_complete_turns` 时仅统计真实 `UserMessage` 发起的完整对话回合，不将孤立 `SystemEventMessage` 算作人类用户回合；同时允许切分点落在独立 `SystemEventMessage` 边界上（保证 `ToolCall` 与 `ToolResult` 不被拆散，且压缩前事件能正常进入前缀摘要）；
  - `build_compaction_transcript` 将 `SystemEventMessage` 渲染为 `[系统事件（source/kind）]: ...`，防止摘要模型将后台通知误总结为用户亲自提出的新需求。
- **人设/记忆变更锚定（[\_timeline.py](../../src/virtualmate/application/_timeline.py)）**：`PersonaUpdatedEntry` 与 `MemoryUpdatedEntry` 继续优先锚定到其后的首条真实 `UserMessage.message_id`；若某段变更之后仅存在 `SystemEventMessage` 而尚无新 `UserMessage`，则保持未锚定状态（`target_message_id=None`）作为尾部 `inline_notices` 随当前唤醒轮或下一条真实用户消息注入，不改写锚定语义。
- **中断与失败恢复判定（`recovery_for_timeline`）**：
  - 从历史末尾回溯确定恢复动作：若末尾为完整 `AssistantMessage(finish_reason="stop")` 则返回 `None`；
  - 若末尾为 `ToolResultMessage` 或 `finish_reason` 为 `"interrupted"` / `"error"` / `"length"` / `"content_filter"` / `"tool_calls"` 的 `AssistantMessage`，返回 `"continue"`；
  - 若末尾为 `UserMessage`（尚未产生助手输出）或未收到助手响应即失败的 `SystemEventEntry`，返回 `"retry"` 以重新请求模型响应既有输入/系统事件。

---

## 4. 并发、竞态不变量与接口契约

### 4.1 关键并发与竞态不变量

1. **审批前工具可用性预检（`Tool.check_availability`）**：
   - 在 [tool.py](../../src/virtualmate/agent/tool.py) 为 `Tool` 新增可选同步/异步前置检查回调 `check_availability(normalized_args) -> str | None`（或在 `tool_execution.py` Stage 1 策略校验前调用）。
   - 当 `bash(..., background=True)` 执行时，首先在审批卡弹出**之前**通过 `BackgroundTaskPort.can_start_for_role(role_id)` 核验当前角色活动后台任务数 `< 3`；超限时直接返回拒绝错误给模型（可选择停止旧任务或改用同步执行），绝不向用户弹出注定失败的人工审批窗。
2. **单事务任务完成与事件入队**：
   - 当后台任务退出、被停止或超时时，`BackgroundTaskCoordinator` 在**单个 SQLite 事务**内同时执行 `TaskRegistry.complete_in_tx(...)` 与 `EventInbox.enqueue_in_tx(..., dedupe_key=f"task_terminal:{task_id}")`，保证任务终态与收件箱唤醒事件“全成功或全回滚”，彻底消除双步写库间崩溃导致的漏唤醒。
3. **`call_soon` 唤醒合并与 `ChatOutcome` 时序顺序**：
   - 任务终态事务提交后，不立即同步重入运行锁，而是通过 `loop.call_soon` 注册角色级唤醒调度检查（与普通运行的 `ChatOutcome` 发布解耦）。
   - 若正在进行中的 `Chat.drive` 在同一事件循环周期内刚发布 `ChatOutcome` 并释放 `ActiveRun`，随后的 `call_soon` 回调统一检查 `EventInbox.has_pending(role_id)` 与 `not has_active_run(role_id)`：若期间积压了多个后台事件，自动合并为单次唤醒；若用户恰好抢先通过 `chat.send` 占锁并吸收了事件，则 `has_pending` 已为 `False`，调度自动空转退出。
4. **零 `await` 认领（`_start_wakeup_run`）**：
   - `_start_wakeup_run(role_id)` 的临界区遵循严格零让渡原则：在同一同步无 `await` 片段内完成：
     1. 检查 `role_id` 无活动 `ActiveRun`（否则直接返回等待当前运行结束再合并）；
     2. 在单事务内调用 `EventInbox.claim_pending_in_tx(role_id, run_id=...)` 将全部 `pending` 事件原子标为 `consumed` 并追加对应 `SystemEventEntry`；
     3. 立即构建并注册 `ActiveRun` 占用单角色运行锁，之后才异步启动后台推理任务。
   - 因此并发到来的 `chat.send`（同样在无 `await` 片段中检查 `has_active_run` 或在未锁时原子吸收 `claim_pending_in_tx`）绝不可能与唤醒运行同时认领同一批事件或双双启动运行。
5. **`RoleLifecycle.delete_async` 与 Windows `cwd` 句柄释放**：
   - Windows 进程以工作区目录为 `cwd` 启动后，OS 会持有目录句柄锁定，直接删除工作区会抛出 `PermissionError`。
   - `RoleLifecycle.delete_async(role_id)` 严格按四步执行：① 请求后台任务协调器停止并 **`await`** 该角色名下全部后台进程树完全退出（确保子进程 `cwd` 目录句柄已由内核释放）；② 删除角色托管默认工作区与（删库后的）附件/头像文件；③ 执行 `roles.delete(role_id)`（外键 `ON DELETE CASCADE` 同步级联清理 `task_registry`、`inbox` 与 `conversation_entries`）；④ 清理内存派生状态。
6. **轨迹隐私边界（`traces.sqlite3` `trigger="wakeup"`）**：
   - [agent/trace/models.py](../../src/virtualmate/agent/trace/models.py) 与 [traces/schema.py](../../src/virtualmate/traces/schema.py) 扩展 `RunTrigger` 与 `runs.trigger` CHECK 约束，新增 `'wakeup'`（对于旧版已存在的 `traces.sqlite3` 沿用 `_ensure_runs_trigger_supports_*` 风格在启动时幂等重建 `runs` 表并校验外键）。
   - 唤醒运行完全遵守 `TraceCaptureConfig(capture_content=False)` 零正文契约：`SpanPayload` 保持 `None`，`attributes` 严禁记录命令原文、`output_tail`、事件正文或文件路径原文，仅允许记录脱敏计数（如 `wakeup_event_count`、`wakeup_max_trust` 等受控枚举与整数）。

### 4.2 桌面 `tasks.*` IPC 与 React UI 契约（Slice 4 规划）

- **JSON-RPC 请求与响应（[desktop/protocol.py](../../src/virtualmate/desktop/protocol.py)）**：
  - `tasks.list`：按 `role_id` 返回该角色当前活动及最近终态 `BackgroundTaskView` 列表（包含 `id`、`kind`、`status`、`summary`、`started_at`、`ended_at`、`exit_code`、`output_truncated`）；
  - `tasks.stop`：接受 `role_id` 与 `task_id`，调用协调器强制终止对应运行中后台任务进程树并回收句柄（向前端直接暴露止损能力，避免模型未响应时用户无法手动停任务）；
  - **通知推送**：复用/扩展桌面通知通道推送后台任务状态变更通知（创建、完成、超时、取消），驱动前端无轮询即时更新。
- **React UI 契约**：
  - **审批卡片**：识别 `bash` 参数中的 `background: true`，渲染明确中文标签（如「后台执行模式 · 最长 30 分钟」）与提示；
  - **条件背景任务状态条**：位于聊天主工作区输入区上方或头部下方，仅当当前角色存在运行中后台任务（或刚结束的最近关注任务）时显示，展示任务数量、摘要与运行耗时，支持展开详情或一键停止；无后台任务时完全隐藏，主消息流不插入额外系统气泡。
