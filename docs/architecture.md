# VirtualMate 首版架构

Electron 管理窗口和本机 Python 后端的生命周期，React 负责界面。后端负责协调对话、保存业务数据和调用模型。部署与数据流见 [ADR 0001](adr/0001-local-single-user-desktop.md)。

当前桌面应用支持持续角色聊天、统一消息（含直接发图与独立识图转译）、可中断流式回复、显式后台任务与自主事件唤醒、多模型配置与运行时动态切换（含独立识图模型中转）、两层上下文治理（历史工具结果水位裁剪与长对话滚动摘要压缩）、可治理长期角色记忆（双级上下文注入、热窗缓存冻结、主动工具/冲刷写入与可控整理）、模型/工具错误弹性治理以及独立本机运行轨迹观测。设计取舍见[设计记录](data-model-redesign.md)、[ADR 0005](adr/0005-messages-entries-and-events.md)、[ADR 0006](adr/0006-continuous-role-chat.md)、[ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0010](adr/0010-unified-conversation-entries.md)、[ADR 0012](adr/0012-background-tasks-and-event-inbox.md)、[后台任务与事件唤醒决策](decisions-background-tasks.md)、[后台任务与事件唤醒架构设计](design/background-tasks.md)、[模型设置设计决策](decisions-model-settings.md)、[模型设置与运行时动态切换架构设计](design/model-settings.md)、[聊天框直接发送图片设计决策](decisions-chat-images.md)、[聊天发图架构设计](design/chat-images.md)、[Trace 与 Eval 架构设计](design/trace-eval.md)、[历史工具结果裁剪设计](design/tool-result-pruning.md)、[长对话摘要压缩设计](design/compaction.md)、[压缩设计决策](decisions-compaction.md)、[记忆治理设计](design/memory-governance.md)、[记忆治理决策](decisions-memory-governance.md)、[System Prompt 分层装配与热窗缓存设计](design/prompt-cache-and-system-prompt.md)、[模型与运行弹性设计](design/resilience.md)、[弹性设计决策](decisions-resilience.md)、[轮间转向与排队续接设计决策](decisions-mid-run-steering.md)、[轮间转向与排队续接架构设计](design/mid-run-steering.md)、[通用子代理工具（spawn）设计决策](decisions-spawn.md)与[通用子代理工具（spawn）架构设计](design/spawn.md)。

## Python 包布局

所有应用源码位于 `src/` 下，包含 Python 包 `virtualmate/`、React 界面 `renderer/` 和 Electron 容器 `desktop/`。文档、配置与验证脚本分别放在仓库根目录对应的位置。

```text
src/virtualmate/
├── application/
│   ├── chat.py           # 协调持续角色聊天门面、活动运行锁、纯内存待发 steer/queue 队列（上限 10 条）与统一排水调度、事件唤醒与零 await 认领、纯内存 Tier 1 热窗冻结快照、runtime_resolver 轮次冻结快照、历史/后台任务/待发队列视图投影、审批裁决与 steer 自动拒绝、停止/关闭钩子与增量通知
│   ├── _approval.py      # _RunApprovalCoordinator：实现 ApprovalGate 窄协议的同步 Future 注册、等待与停止中断唤醒
│   ├── _tasks.py         # BackgroundTaskCoordinator：管理每角色最多 3 并发（bash 与后台 spawn 共享）与 1800s 上限、进程树与异步子代理协程托管、单事务完成+入队（含子代理动态污点与 result_urls）、冷启动静默对账与关闭/删角回收屏障
│   ├── _tool_assembly.py # 融合全局设置与工作区优先级投影 RunPermissionPolicy 与规范序内置工具（含注入 BackgroundTaskPort、4 域暴露 spawn 及按需装配 task_output/task_stop），并在 continue/wakeup 恢复初始污点与兼容旧 explore 历史回放
│   ├── _timeline.py      # 统一会话时间线的活跃窗口投影（含 SystemEventEntry->SystemEventMessage、PersonaUpdatedEntry/MemoryUpdatedEntry 锚定分组）与恢复动作判定（recovery_for_timeline）
│   ├── _memory_adapters.py # 角色记忆与历史 FTS5 检索的 Agent 侧窄协议适配器及工具合并
│   ├── _observers.py     # 主轨迹观察者与额外运行订阅者的隔离扇出中心
│   ├── _turn_runner.py   # 单次聊天或唤醒运行的事件消费（即时转发审批事件）、批原子持久化与轨迹终态收口
│   ├── memories.py       # RoleMemoryLifecycle：记忆 CRUD、软归档/恢复、可控异步整理调度与零正文轨迹记录
│   ├── settings.py       # SettingsLifecycle：全局能力开关、信任目录白名单、全局模型配置池 CRUD/切换及内存凭据同步编排
│   └── roles.py          # 角色生命周期编排、运行中编辑/删除保护、RoleTaskGuard 与 delete_async 先停进程树再清工作区/头像/附件/数据库
├── agent/
│   ├── instructions.py   # RoleProfile 五层模块化系统指令装配、<persona_update>、<memory_update> 与 <system_event>（含 external 围栏）渲染
│   ├── context/          # 纯函数上下文策略子包（零持久化依赖）
│   │   ├── tokens.py     # 中文/混合 token 估算与模型上下文窗口解析
│   │   ├── pruning.py    # L1 历史工具结果水位裁剪与用量锚定（支持 ContextMessage）
│   │   └── splitting.py  # L2 安全切分（仅以真实 UserMessage 计自然轮次）、文件轨迹提取与滚动摘要转写构造
│   ├── compaction/       # L1/L2 上下文压缩治理子包（零记忆依赖，通过 BeforeCompactionHook 扩展）
│   │   ├── models.py     # 压缩尝试/步骤/预算快照模型、ContextCompactor 与 BeforeCompactionHook 契约
│   │   ├── summarizer.py # 双模滚动摘要提示词（以最新 system 角色设定为准）、无状态摘要流生成与净收益门控
│   │   └── governor.py   # ContextGovernor 轮前/轮间/超限压缩治理状态机与压缩后提醒清理/指令刷新
│   ├── harness.py        # 组装双级记忆与运行上下文（ContextMessage）、装配 BeforeCompactionHook 与 ContextGovernor 并发出边界事实，提供 run_observed_turn
│   ├── loop.py           # 唯一 AgentEvent 生成点（含 ModelRetryEvent），编排模型、可配/默认不限工具轮次、两阶段转向探测（has_steering/consume_steering）、双保险循环熔断（含 reset_loop_guard）与轮前/轮间/超限治理（零 trace 依赖）
│   ├── events.py         # 对应用层发布的 AgentEvent（含 ModelRetryEvent）
│   ├── provider_events.py # Provider 交给 Agent 的助手流事件（含 12 类 ProviderErrorKind 与 AssistantRetryEvent）
│   ├── tasks.py          # 受保护的 BackgroundTaskPort 窄协议与只读 DTO（BackgroundBashLaunchRequest / BackgroundSubagentLaunchRequest / BackgroundSubagentOutcome / BackgroundTaskSnapshot / BackgroundTaskStopResult）
│   ├── tool.py           # 工具接口（含审批前 check_availability 预检钩子）、ImageDescriber 窄协议、ToolMetadata（含三态 idempotency）、max_content_trust、tool_execution_scope / run_subagent_trace_scope、TransientToolError 与调用结果构造
│   ├── vision.py         # ModelImageDescriber：通过独立视觉模型为纯文本主对话转译本地或用户直发图片客观描述（支持 StopSignal，零 Base64 落库）
│   ├── tool_execution.py # 单次工具调用完整三段顺序生命周期（策略校验与 check_availability → 顺序人工审批 → 幂等门控外层重试、执行、流式/终态脱敏、动态可信度与 local_tainted 提升、单调污点更新）
│   ├── subagent.py       # 通用子代理（spawn）同步与后台异步运行时编排：3 档 Profile（research / scripting / general）、预授权隔离（host_command_preapproved）、双向污点（含 local_tainted 与 search_result_urls）、同步 12/后台 24 轮（受全局上限约束）末轮强制收尾、StopSignal 级联、独立 trigger="subagent" 轨迹与嵌套子轨迹（SubagentRecorded）发射
│   ├── permission/       # 纯同步零 I/O 权限判定子包（models、path_guard、shell_guard、evaluator 含双区写入与 D11 核心硬底线、bash 后台审批模式展示、spawn 纵深暴露门禁与 scripting/general 授予 bash 一次性 L3 预审批、tool_search 自动隐藏与 tool_not_loaded 门控、连续相同签名与连续失败次数熔断阈值）
│   ├── tools/            # 19 枚内置工具（18 枚常驻业务工具：get_local_time / memory 4 枚 / list_dir, glob, grep, read_file / write_file, edit_file, delete_file / web_search, web_fetch / 双模式 bash / task_output, task_stop / 双模式 spawn，外加条件自动隐藏元工具 tool_search）与 _bash_process/_file_io/_dir_walk/_env/_ssrf/_web_search_providers/_tool_catalog/_image_io 辅助模块
│   ├── memory/
│   │   ├── context.py    # Tier 1 预算裁剪/溢出目录与 Tier 2 recalled_memories 渲染纯函数
│   │   ├── store.py      # Agent 侧 MemoryStore/HistoryReader 窄协议与交互值模型
│   │   ├── flush.py      # Pre-Compaction Flush 计划模型、执行器与 make_pre_compaction_memory_hook
│   │   └── consolidation.py # 可取消、按分类分批的记忆整理执行器
│   ├── trace/            # 运行轨迹与边界事实子包（零 sqlite3 依赖）
│   │   ├── models.py     # RunTrace/TraceSpan/ContextBudget/SpanPayload、边界事实（含 SubagentRecorded）与 RunObserver/TraceSink 协议
│   │   ├── _inference.py # 错误归因、停止原因推导（过滤 subagent_* 跨度）与脱敏载荷构造纯函数
│   │   └── observer.py   # TraceObserver 增量状态机（含嵌套 subagent_chat/subagent_execute_tool 挂载、边界夹紧与 Token 一次汇总）
│   └── _redaction.py     # 先脱敏后截断的纯函数（仅受控开启正文捕获时使用）
├── adapters/
│   ├── provider.py       # 供应商无关的模型请求与流式接口（ModelInput.messages: tuple[ContextMessage, ...]）
│   ├── openai_chat.py    # OpenAI 请求、reasoning_effort 与 test_connection() 探针、分段 httpx.Timeout、SDK 单层重试收口（max_retries=0）、12 类模型错误分类与 Retry-After 解析、SystemEventMessage 投影与相邻事件/用户消息合并、user 层级摘要/Tier 2 召回注入
│   ├── _provider_events.py # 适配器内部的解析事件
│   └── provider_stream.py # 归并解析事件，执行首字输出前可取消等幅抖动指数退避重试，管理流交接和停止
├── roles/                # 角色与纯粹角色卡模型、可选工作区及持久化
│   ├── role.py           # 角色字段模型与单对象文本/头像文件名/可选工作区目录校验
│   ├── repository.py     # 角色 SQLite CRUD 与 RETURNING 级联删除
│   ├── workspaces.py     # 角色默认托管工作区目录（<data_dir>/workspaces/<role_id>/）创建与安全清理
│   └── avatars.py        # 本机头像 Base64 校验、原子写入、删除与孤儿清理
├── settings/             # 应用全局能力总开关、信任目录白名单、ModelProfile 模型配置池、mask_api_key 与纯内存 SecretVault（GlobalCapabilitySettings / AppSettings）
├── conversations/        # 对话、统一只增 ConversationEntry 判别联合（含 SystemEventEntry、PersonaUpdatedEntry 与 MemoryUpdatedEntry）、双视图/FTS5 检索仓储与托管附件存储（attachments.py）
├── messages/             # 统一消息（Message）、只读上下文系统事件消息（SystemEventMessage / ContextMessage）与内容块（含 ImageContent / UserContent / ImageAttachment 与占位格式化辅助）
├── role_memory/          # 记忆模型（category/keywords/pinned/expires_at/source_entry_id/superseded_by）、准入与整理护栏及仓储（含 _helpers/_search/_writes 内部拆分）
├── tasks/                # 独立后台任务业务包：task.py（TaskKind / RecoveryPolicy / TaskStatus / BackgroundTask / BackgroundTaskView / StartupTaskReconciliation）与零模型 TaskRegistry（repository.py）
├── inbox/                # 独立事件收件箱业务包：event.py（InboxSource / EventTrust / InboxStatus / InboxEvent / StartupInboxReconciliation）与零模型 EventInbox（repository.py，(role_id, dedupe_key) 幂等入队）
├── storage/              # 业务库 virtualmate-v9.sqlite3（SCHEMA_VERSION = 9，含 app_settings 全局配置表、带可选 workspace_dir 的纯人设 roles 表、task_registry 与 inbox）建表、_fts.py FTS5 索引与触发器、user_version 校验与外键级联
├── traces/               # 独立轨迹库 traces.sqlite3（WAL，runs.trigger 含 'wakeup' 与 'subagent'）建表、TraceStore、淘汰与导出 CLI
├── desktop/              # 桌面 JSON-RPC 协议校验（protocol.py，含 chat.send 多图载荷、chat.enqueue / chat.pending_* 队列控制、UpdateSettings.max_model_requests 与 tasks.list / tasks.get / tasks.stop）、DesktopModelRuntimeManager 与服务端入口（__main__.py，含冷启动任务/收件箱对账、附件孤儿回收与先停进程树后关库顺序）
└── evaluation/           # 统一评估引擎、会话驱动、确定性/LLM 评分器（graders/）、人机校准（calibration.py）、assets/ 报告静态资源、LongMemEval 基准（benchmarks/）与 suites/{memory,role,tool-loop,context,tools,capability} 评估套件
```

同一套目录原则适用于 Agent 运行包和各业务包。业务数据模型与规则放在对应的业务包内。模块长出多项职责时，在模块内部按职责组织子目录或文件，保持模块的公开入口清晰。文件同时承担多个独立职责时，沿职责边界拆分，并把经常一起修改的代码留在同一模块。文件长度由评审结合职责判断。

## 数据模型与持久化分离

数据模型在所属业务包内按领域概念命名文件。能独立演进的模型按职责拆分，例如对话与会话记录项。共同定义一个结构的模型放在一起，例如消息及其内容块。跨业务与 Agent 共用的消息类型归独立 `messages/` 包。`repository.py` 负责数据库读写、事务及数据库记录与模型之间的映射，不定义业务数据模型。

依赖方向为 repository 导入模型。模型文件不导入 repository、数据库连接、SQLite 或 ORM 的持久化实现，也不执行查询或提交事务。运行轨迹遵循相同边界：`RunTrace`、`TraceSpan`、`ContextBudget`、`SpanPayload` 与脱敏函数留在 `virtualmate.agent.trace` 和 `virtualmate.agent._redaction`（零 `sqlite3` 与 `virtualmate.traces` 导入），SQLite 持久化由 `virtualmate.traces.repository` 中的 `TraceStore` 和 `FailingTraceSink` 承担。模型可以定义字段结构与单个对象的不变量，跨对象业务规则由相应业务逻辑处理，数据库约束负责存储完整性。Pydantic 或 dataclass 的选择不改变这一职责边界。

模型通过所属业务包的公开接口导出。无需为每层复制内容相同的模型；确需数据库专用映射类型时，将其留在持久化实现内部，不作为领域模型或公开接口。

### 数据校验

本次重构引入 Pydantic v2，校验和序列化角色、消息、内容块、entry、事件、运行轨迹及桌面协议等数据。纯内部配置、计时或辅助状态可继续使用 dataclass；不因采用 Pydantic 就将每层转换成重复的数据模型。

联合类型使用明确的 `role` 或 `type` 标记。桌面请求按操作校验必填项、字段类型并拒绝未知字段；边界显式规定类型转换策略，避免默认转换掩盖输入错误。内容文本保持原文，不通过全局去空白配置改变用户消息或工具结果；角色名称等字段的规范化按各字段规则处理。

Pydantic 校验结构与单个对象的不变量（如 `RunTrace.validate_invariants` 校验唯一根 `invoke_agent` 跨度、连续 `sequence` 及零正文模式下的空 `payload` 约束），业务逻辑检查归属、运行状态等跨对象规则，数据库通过外键、唯一性和事务维护存储完整性。将持久化记录转换为公开模型仍是 repository 的职责，模型不承担数据库操作。非法请求回归和静态依赖检查已接入共用验证。

## 一次对话如何执行

1. **应用层投影、纯内存热窗冻结与运行锁（[chat.py](../src/virtualmate/application/chat.py)）**：
   - `Chat` 从 `conversation_entries` 的完整时间线（`timeline_for_role`）通过 `_project_runtime_timeline` 投影：提取完整 `full_history` 供 `recovery_for_timeline` 恢复判定，将 `SystemEventEntry`（`kind = 'system_event'`，界面 `entries_for_role` 与 FTS5 检索不可见）映射为 `SystemEventMessage`（纳入 `ContextMessage = Message | SystemEventMessage`），定位最新 `CompactionEntry` 及其 `first_kept_message_id`（支持锚定 `MessageEntry.message.message_id` 或 `SystemEventEntry.entry_id`）切片出活跃模型窗口（`active_history`）与初始 `CompactionState`（含 `read_files`/`modified_files`），仅保留落于活跃切片内的 `ToolResultPrunedEntry` 作为 `already_pruned_ids`，将最新压缩点之后的 `PersonaUpdatedEntry` 与 `MemoryUpdatedEntry` 按后续首条活跃 `UserMessage` 或 `SystemEventEntry` 稳定锚定投影为过渡分组（`persona_update` / `memory_updates`），并通过比对所有裁剪/压缩/过渡记录与有效 `AssistantMessage.usage` 的 `position` 隔离陈旧 `usage` 锚点（`allow_usage_anchor`）。
   - **轮间转向、排队续接与可配轮次上限（[设计决策](decisions-mid-run-steering.md)、[架构设计](design/mid-run-steering.md)）**：`Chat` 按角色在纯内存中维护上限 `10` 条的待发用户输入队列（`PendingInputsState`，绝不写入 SQLite `inbox` 或提前落盘 `conversation_entries`，跨重启自然清空）：`steer`（轮间转向）在同批多工具之间由只读探针 `has_steering` 触发跳过后续尚未执行的工具（生成 `error_type="interrupted"`、`metadata["steered"]=True` 的配对占位结果），并在 `TurnEndEvent` 落盘后由 `consume_steering` 原子弹出全部 `steer` 项写为 `UserMessage`、合并用户 URL 白名单并调用 `RunSecurityState.reset_loop_guard()`（严格保持污点单调不降级）；纯文本流自然完成后由 `_drain_next_user_or_inbox` 按 `steer 整批 > queue FIFO 单条 > inbox 唤醒` 优先级接力调度。当存在挂起 `ApprovalCard` 时提交或切换为 `steer` 会自动以 `"用户已发送转向消息"` 拒绝审批以解除阻塞；运行以 `cancelled` / `error` 收尾时保留待发条目并置 `paused=True` 暂停自动发送直至用户编辑/切换/撤回或点击「立即发送」恢复（记忆整理 `external_runs` 期间仅允许 `queue` 排队并拒绝 `steer`）。交互式聊天默认不设固定模型请求轮次硬上限（`GlobalCapabilitySettings.max_model_requests = None`），可于设置页配置 `1..1000` 整数；`wakeup` 自主唤醒始终受 `min(configured, 24)` 安全网保护，`spawn` 通用子代理按同步默认 `12` 轮、后台默认 `24` 轮并同样受 `min(configured, default)` 约束（[通用子代理决策](decisions-spawn.md)、[通用子代理架构设计](design/spawn.md)）。
   - **显式双模式后台任务与事件唤醒**：`bash` 与 `spawn` 均支持显式 `background: bool = False`（拒绝同步超时自动升级）：`bash` 共用 `_bash_process.py` 跨平台进程树与 `50 KiB` 滚动尾窗辅助；后台 `spawn`（`kind="subagent"`、`recovery_policy="ephemeral"`）由同一 `BackgroundTaskCoordinator`（`application/_tasks.py`）托管并**共享每角色最多 `3` 个并发上限与 `1800s`（30 分钟）上限**（`wakeup` 轮次禁止启动后台 `spawn` 以防链式雪崩），启动前在审批前通过 `Tool.check_availability` 预检并发上限与环境可用性，审批卡片标示后台模式指示器；配套角色隔离且免二次审批的通用 `task_output`（list 保持 `trusted`，读取尾部按任务动态传递污点）与 `task_stop`（只要 `host_command` 或 `spawn` 可用或存在历史任务即向主对话暴露）。后台任务在非删除/非关闭状态正常终态（`succeeded`/`failed`/`timed_out`）时，在**同一事务**内调用 `TaskRegistry.complete_in_tx` 与 `EventInbox.enqueue_in_tx`（`(role_id, dedupe_key)` 幂等去重；后台子代理通过 `source="subagent"` 载荷携带动态 `content_trust`、`local_tainted` 与 `result_urls`）；`Chat.schedule_wakeup` 通过 `loop.call_soon` 在 `Chat.drive` 释放运行锁并发送 `ChatOutcome` 后合并调度，`_start_wakeup_run` 在**零 `await`** 临界区内原子认领待消费事件、写入 `SystemEventEntry`（投影为含 `local_tainted` 与 `result_urls` 的 `SystemEventMessage`）并占位 `ActiveRun` 发起 `trigger="wakeup"` 运行（单调继承污点并保留完整审批门禁）；若用户在唤醒前发起 `Chat.start`，同一事务直接吸收 `pending` 收件箱事件；`Chat.stop` 绝不终止后台任务，而 `Chat.close()` 首先取消挂起唤醒与活动运行并最先 `await task_coordinator.close()` 回收全部进程树与后台子代理协程，再执行其余关闭钩子与 SQLite 关库。
   - 界面与 `Chat.history` 始终通过 `entries_for_role`（`kind = 'message'`）读取 100% 原始消息，不在聊天流插入摘要卡片、人设提醒或记忆变更系统提示条。
   - `Chat` 维护纯内存 Tier 1 热窗冻结快照（`_FrozenMemorySnapshot`，默认 5 分钟滑动 TTL）：在连续热聊窗口内命中快照时复用已冻结的 `(core_memories, overflow_memories)`，使 `system` 保持前缀缓存稳定；冷启动首轮、超过空闲 TTL、待锚定人设修改（`roles.update`）、手动物理删除（`memories.delete`，单事务物理擦除同 `memory_id` 的历史 `MemoryUpdatedEntry`（`kind = 'memory_updated'`）原文并追加零正文删除提醒）、手动整理写入（`consolidate` 且 `memories_changed=True`）以及触发 Layer 2 摘要压缩后当轮均立即合拢刷新最新 Tier 1；模型工具自写（`save_memory`/`archive_memory`）与轮前 `note` 惰性过期保持冻结且不追加尾部提醒。
   - `Chat` 通过可选 `runtime_resolver: Callable[[], ResolvedModelRuntime]`（桌面端由 `DesktopModelRuntimeManager.resolve` 提供）在 `Chat.start` 时将解析后的模型实例、上下文窗口、裁剪/压缩策略、视觉开关与可选 `image_describer` 冻结到 `_PreparedTurn` 中；进行中运行绝不受前端切换模型影响，新配置自下一轮自动生效，而 `Chat.context_stats` 与 `Chat.history` 实时读取最新上下文窗口供底栏 `ContextUsageBar` 即时刷新。当模型配置池为空时自动平滑回退到环境变量配置，在 `--fixture` 测试模式下始终隔离保持 `FixtureModel`。
   - `Chat` 协调[记忆生命周期](../src/virtualmate/application/memories.py)（`RoleMemoryLifecycle`）与同角色单活动运行锁（`register_external_run` / `unregister_external_run` / `register_close_hook`）：在 `Chat.start` 中先惰性清理过期 `note` 并按热窗状态选用或切片 Tier 1 记忆；存在溢出或新增未冻结记忆时调用 `self.memories.recall_overflow(..., limit=5)`（排除 `core_memories` 与活跃窗口 `<memory_update>` 中的 `memory_id`）传入运行链路，并将 `persona_update` 与 `memory_updates` 组装为统一 `inline_notices` 元组，同时保存新用户消息并生成 `user_persistence` 持久化事实；单轮以 `"ok"` 收敛后在 `Chat.drive` 刷新热窗滑动 TTL。
   - **直接发图附件托管与仅最新轮次投递**：`Chat.start` / `Chat.send` 支持每条 `UserMessage` 附带最多 `4` 张图片（`MAX_USER_IMAGES = 4`，允许纯图或图文混发）。当附带图片时先校验当前 `runtime.vision_enabled` 或 `runtime.image_describer` 可用，再通过 `AttachmentStore`（[attachments.py](../src/virtualmate/conversations/attachments.py)）对 Base64 载荷执行魔数嗅探与 Pillow 格式校验、解压炸弹拦截、EXIF 方向校正、动图首帧提取、长边 `1568px` 等比缩放与 `<= 2 MiB` 渐进压缩后原子落盘至 `<dataDir>/attachments/<32hex>.<ext>`（写库失败或任一张校验失败立即回滚已写文件），`conversation_entries` 仅保存轻量 `ImageContent` 元数据（零 Base64 落库，不向聊天流或轨迹写入 Base64）。运行期由 [\_turn\_runner.py](../src/virtualmate/application/_turn_runner.py) 定位 `active_history` 最新一条 `UserMessage` 的图片块：直连视觉模式（`vision_enabled=True`）从 `AttachmentStore` 按需读取为内存瞬态 `ImageAttachment` 并通过 `ModelInput.ephemeral_user_images` 侧信道送模；纯文本主模型搭配独立识图模型（`image_describer is not None`）时，在 `run_agent_loop` 启动后的可取消钩子 `prepare_context` 中调用 `ImageDescriber` 提取客观描述，作为瞬态 `InlineUserNotice` 锚定到该 `UserMessage.message_id` 注入模型上下文（遵循 ADR 0010 零改库约束）。
   - [角色生命周期](../src/virtualmate/application/roles.py)负责角色创建、查看、编辑与级联删除编排，活动对话/整理运行期间拒绝编辑或删除（仅后台任务运行不阻塞人设编辑）、写入 `PersonaUpdatedEntry` 并失效内存快照；`RoleLifecycle.delete_async` 先通过 `RoleTaskGuard`（`begin_role_delete` → `await stop_role_tasks`）强制回收该角色名下全部后台任务进程树以释放 Windows 工作目录 `cwd` 句柄，随后再清理托管默认工作区、聊天附件（删前收集，删库后尽力删除；启动时通过 `AttachmentStore.prune_orphans` 非递归回收孤儿）与托管头像（删角通过 `ON DELETE CASCADE` 级联清理 `task_registry`、`inbox` 与 `conversation_entries`，不删除独立轨迹库记录）。

2. **Harness 五层指令装配、双级记忆与上下文装配（[harness.py](../src/virtualmate/agent/harness.py)）**：
   - `run_turn` 在运行前通过[记忆上下文投影](../src/virtualmate/agent/memory/context.py)完成双级记忆投影，并按[指令组装](../src/virtualmate/agent/instructions.py)的五层模块化顺序（静态置顶、半静态记忆沉底）组装 `ModelInput.instructions`：① 身份框架 → ② `## 角色灵魂` / `## 与用户的关系与称呼` / `## 说话示例`（不包含仅用于界面展示的 `summary`）→ ③ 经 `permits_tool` 过滤后的 `tool_names` 条件装配 `## 行动、工具与记忆准则` → ④ `## 优先级与安全边界` → ⑤ `## 角色记忆`（保留 [context.py](../src/virtualmate/agent/memory/context.py) 段尾近端防覆写声明作为双重兜底）。
   - Tier 2 将 `Chat.start` 传入的 `recalled_memories`（上限 5 条）经 `format_recalled_memories_section` 格式化写入 `ModelInput.recalled_memories`（不改动 `system` 前缀，保护 KV-cache），并将全部 `inline_notices`（`<persona_update>` 与 `<memory_update>`）计入 `prompt_base_token_units`。
   - 随后通过 `make_pre_compaction_memory_hook` 将[记忆冲刷与钩子模块](../src/virtualmate/agent/memory/flush.py)注入 `ContextGovernor` 的 `BeforeCompactionHook`（压缩子包本身零记忆依赖），经 `ContextGovernor.prepare_initial_context`（定义于[压缩治理模块](../src/virtualmate/agent/compaction/governor.py)，策略与纯函数位于[上下文子包](../src/virtualmate/agent/context/__init__.py)）将既有 `CompactionState` 包装为 `<conversation_summary>` 边界段置入 `ModelInput.compaction_summary`。
   - 完成轮前 L1 历史工具结果裁剪后通过 `on_context` 发出 `ContextPrepared`（含 `message_ids`、`memory_ids`、双级记忆计数与 `newly_pruned_tool_result_ids`）；若产生新增裁剪，`Chat` 在模型请求发出前追加持久化 `ToolResultPrunedEntry`（详见 [ADR 0010](adr/0010-unified-conversation-entries.md)），并由 `Chat` 注入基于 `role_memory/` 与 `conversations/`（FTS5）的 `MemoryStore` / `HistoryReader` 适配器，经 `_turn_runner.py` 传入 `on_refresh_memories` 至 `run_turn`（由 `harness.py` 适配为 `ContextGovernor(on_refresh_instructions=...)`）进入 `run_agent_loop`。

3. **Loop 多轮编排、三处治理检查点与弹性熔断（[loop.py](../src/virtualmate/agent/loop.py)）**：
   - `run_agent_loop`（唯一 `AgentEvent` 生成点，零 `trace` 依赖）在发出 `AgentStartEvent` 后进入可配置轮次上限（主对话默认不设硬上限，`wakeup` 受 `min(configured, 24)` 保护）的模型与工具循环。内置工具除工作区文件/命令与 `web_search` / `web_fetch` 联网工具外，还提供 `save_memory`、`archive_memory`、`search_memories`、`search_history`、按需自动隐藏的延迟发现元工具 `tool_search` 以及专职上下文隔离与任务委派的双模式通用子代理工具 `spawn`（各自独立文件位于 `agent/tools/`）：当且仅当父运行有效能力域开启了 `workspace_read`、`workspace_write`、`web`、`host_command` 任意一项时，应用层与 `permission/evaluator.py` 自动向主对话暴露置于内置域末尾槽位的 `spawn`，支持 `research`（默认纯只读调研，免预审批）、`scripting`（工作区读写与同步 `bash`，禁用联网）与 `general`（读写、同步 `bash` 与受限网页，附命令+联网组合风险提示）三档 Profile；当 `scripting`/`general` 实际授予 `bash` 时在启动前触发一次性 `L3` 预审批并向子代理策略注入 `host_command_preapproved=True`（仅免逐条 `requires_approval_always` 弹窗，D11 硬底线与 `local_tainted` 联网拦截依然不可绕过）。内部经 `agent/subagent.py` 派生剥离人设与记忆写入、禁用 `delete_file` / `spawn` / `task_output` / `task_stop` / `tool_search` / 后台 `bash` 与 `approval_gate=None` 的内存隔离循环（同步默认 12 轮、`<=600s` 超时；后台默认 24 轮、`<=1800s` 超时，均受 `min(configured, default)` 约束、最后一轮剥离工具强制收敛、输出 `<= 6000` 字符、同步模式支持 `StopSignal` 级联中断而后台模式不受 `chat.stop` 影响），绝不写入主 `conversation_entries`，并单调继承/回传污点（`trusted < workspace < external`、`local_tainted` 隔离及纯联网 `search_result_urls` 白名单、`external` 输出包裹 `<untrusted_content source="spawn">`，历史重放兼容旧 `"explore"` 记录）；`read_file` 在主模型启用视觉且未指定独立识图模型时经纯内存 `ephemeral_images` → `ModelInput.ephemeral_tool_images` 瞬态旁路向多模态适配器提供位图（零 Base64 落库）；当主聊天模型为纯文本且用户在 `ModelPicker` 指定了支持视觉的 `vision_model_id` 时，由桌面运行时注入 `ModelImageDescriber`（实现 `ImageDescriber` 窄协议）流式调用独立视觉模型提取客观文字描述返回主对话（同样响应 `StopSignal` 且零 Base64 落库）；记忆工具通过注入的 `MemoryStore` / `HistoryReader` 适配器调用 `role_memory/`、`storage/_fts.py` 与 `conversations/` 完成准入红线（拦截凭据/密钥并避免原样回显）、`ttl_days` 本地日期换算、`source_entry_id` 校验、语义近重去重更新与 `pinned` 保护，以及按 FTS5 召回已被摘要压缩折叠的 `conversation_entries` 原始消息。
   - **模型侧错误分类与首字前重试**：[OpenAIChatModel](../src/virtualmate/adapters/openai_chat.py) 强制 `max_retries=0` 并将异常统一归类为 12 类 `ProviderErrorKind`（区分 `config_error`、`auth_error`、`content_safety`、`not_found`、`bad_request`、`context_overflow`、`rate_limit`、`server_error`、`timeout`、`network_error`、`empty_response` 与 `provider_error`），配置分段 `httpx.Timeout`（`connect<=15s`、`read` 默认 `90s`、`write=30s`、`pool=15s`）；[StreamingProvider](../src/virtualmate/adapters/provider_stream.py) 仅在**首字输出前**对可重试错误执行可受 `stop` 信号立即中断的等幅抖动指数退避重试（尊重钳位至 `30s` 的 `Retry-After`），并经 `AssistantRetryEvent` 由 `loop.py` 转发为 `ModelRetryEvent`，终态按受控 `(error_kind, status_code, retry_attempts)` 生成零正文泄露的中文可操作提示（详见[弹性架构设计](design/resilience.md)与[弹性设计决策](decisions-resilience.md)）。
   - **工具三态幂等重试与双保险循环熔断**：[tool.py](../src/virtualmate/agent/tool.py) 为工具定义三态 `ToolMetadata.idempotency`（`read_only` / `idempotent_write` / `non_idempotent`，默认 `non_idempotent`）与 `TransientToolError(side_effect_state=...)`；[tool_execution.py](../src/virtualmate/agent/tool_execution.py) 严格在 Stage 1 策略与 Stage 2 人工审批之后、Stage 3 执行外层按幂等性及副作用提交状态执行有界可取消退避重试（`read_only` 最多 2 次、`idempotent_write` 仅限 `"not_committed"`、`"non_idempotent"` 或 `"uncertain"` 永不自动重试）。每次工具调用终态后，`loop.py` 均通过 `RunSecurityState.record_tool_outcome` 更新连续失败计数（成功清零、`"interrupted"` 忽略），与既有**连续相同参数签名熔断**（[evaluator.py](../src/virtualmate/agent/permission/evaluator.py)：忽略 `intent`，第 3 次软警告、第 4 次熔断）形成双保险——当连续工具失败达到 `MAX_CONSECUTIVE_TOOL_FAILURES`（`4` 次）且未取消时，同样跳过同批剩余调用（填充 `veto_code="loop_guard"`、`loop_guard_triggered=True`），设置 `wrap_up_only=True` 并在下一轮剥离 `tools=()` 促使模型直接向用户总结说明。
   - `ContextGovernor` 在三处检查点协同治理：
     - **轮前**（Round 1）：达到 `75%` 窗口水位（封顶 `160K`）且存在满足尾部保护与最小前缀门槛的安全切分时，**先**执行 `Pre-Compaction Flush`（`"长期记忆提取器"` 提示词含本地日期锚点、`tools=()`，取消零落盘，失败或无效 JSON 不阻塞后续压缩；若冲刷后活跃记忆 `> 30` 且配置回调，则按 4 条硬护栏执行非阻塞溢出联动整理），再触发 `watermark` 滚动摘要压缩；
     - **多轮工具循环轮间**（Round `>= 2`）：先跑 L1 裁剪，仍超水位则同样先 `Pre-Compaction Flush` 再触发 `inter_round` 压缩；
     - **`context_overflow` 应急恢复**：当[模型适配器](../src/virtualmate/adapters/openai_chat.py)（`OpenAIChatModel`）返回 `error_kind="context_overflow"` 时，跳过冲刷直接执行强制放宽 L1 裁剪与按 `2 -> 1 -> 0` 放宽历史轮保护的应急压缩（`trigger="overflow"`，单次运行最多 2 次）。
   - 摘要调用复用会话 `Model`（`tools=()`、`max_output_tokens=1500`），明确历史对话称呼与约定若冲突则以最新 `system` 角色设定为准，校验净收益门控并在落盘前二次拦截 `stop.is_set()` 取消。`ContextGovernor` 同时通过 `estimate_ephemeral_images_tokens` 将 `ephemeral_tool_images` 与 `ephemeral_user_images` 计入上下文估算，并在压缩切分（`prefix` / `kept`）后按保留的用户消息 ID 同步裁剪 `ephemeral_user_images`（压缩转写将用户图片统一渲染为 `[用户发送了图片]`，将 `SystemEventMessage` 渲染为 `[系统事件（trust=...）] ...`）。当发生压缩切分或非超限尾部截断降级时，`ContextGovernor` 仅保留锚定在 `kept[1:]` 内的 `inline_notices` 并通过 `on_refresh_instructions` 在当轮重建最新 `system`（取消或超限失败时保持原样不动）。协议发送时，`OpenAIChatModel` 保持 `system` 纯净，将 `SystemEventMessage` 投影为 `role="user"` 并合并连续 `SystemEventMessage`（及紧随其后的 `UserMessage`）为单条 `user` 消息以兼容严格交替协议，同时在命中 `UserMessage` 上严格按 `summary -> inline_notices（persona_update -> memory_update） -> recalled -> user_text` 注入（命中 `ephemeral_user_images` 时拼装多模态 `image_url` 数组，未命中的更早历史用户图片自动退化为 `user_image_placeholder` 轻量占位文本）；[适配器的流处理](../src/virtualmate/adapters/provider_stream.py)按[模型适配层的 Provider 接口](../src/virtualmate/adapters/provider.py)交付助手流。

4. **外层观察者与轨迹持久化（`TraceObserver`）**：
   - `Chat` 在运行外层创建 `TraceObserver`（实现 `RunObserver` 协议）及可选 `observer_factories` 额外订阅者，按实际发生顺序扇出 `ContextPrepared`、`MemoryFlushRecorded`、`CompactionRecorded`、`SubagentRecorded`、每个 `AgentEvent`（含 `ModelRetryEvent`）以及带 `PersistenceKind`（`user_message`、`messages`、`tool_result_pruned`、`compaction`）的 `PersistenceRecorded` 边界事实。
   - `TraceObserver` 在 `chat` 跨度 `attributes` 中记录模型重试与错误归因（`retry_count`、`last_retry_error_kind`、`provider_error_kind`、`http_status`），在 `execute_tool` 跨度 `attributes` 中记录正整数工具重试次数（`retry_count`），在 `execute_tool:spawn` 下挂载由 `SubagentRecorded` 递交的嵌套 `subagent_chat`（`context_budget=None`，不污染主对话 TTFT 与峰值上下文统计）与 `subagent_execute_tool` 跨度（同步子代理 Token 仅一次性计入父 `RunTrace` 总用量，局部异常不劫持父运行 `stop_reason`；后台 `spawn` 则以独立 `run_id` 和 `trigger="subagent"` 写入独立 `RunTrace`，`attributes` 携带 `origin_run_id`、`task_id` 与 `profile`），并记录 `memory_flush` 跨度（`saved_count`/`archived_count`/`deduplicated_count`/`rejected_count`/`skipped_count` 等受控整数，零记忆正文与零 `keywords`）与 `compaction` 跨度；对于桌面端或溢出触发的可控记忆整理，`RoleMemoryLifecycle` 与 `Chat.record_consolidation_trace` 写入 `trigger="consolidate"` 的 `RunTrace` 与 `memory_consolidation` 跨度，并通过 `ChatUpdate`（`memories_changed`、`consolidation`）通知界面。
   - 默认 `capture_content=False` 下 `SpanPayload` 恒为 `None`，`attributes` 严守零记忆正文、零 `keywords` 原文、零检索词原文、零摘要正文与零路径原文契约。

流式复现入口见[流式运行验收](evaluations/streaming-v1.md)。`evaluation/` 通过桌面协议子进程运行合成与真实模型用例，详见[评估指南](evaluation.md)。

角色记忆已演进为可控治理架构：支持用户手动增改删/置顶/归档与恢复（`memories.*`）、模型受控工具写入/检索与 `Pre-Compaction Flush` 自动提取，以及用户主动触发的可取消分批整理（`memories.consolidate` / `memories.consolidate_cancel`）。记忆更新、归档与整理均按角色 ID 和记忆 ID 隔离，并由代码级硬护栏兜底（凭据红线拦截、`pinned` 禁单独归档且合并继承、`>50%` 净减少/归档熔断零写入、未点名条原样保留、取消与报错零写入）。

记忆与治理的产品及架构设计见 [ADR 0002](adr/0002-role-owned-memory.md)、[记忆治理设计](design/memory-governance.md)与[记忆治理决策](decisions-memory-governance.md)，运行与业务的分工见 [ADR 0003](adr/0003-agent-runtime-boundary.md)。`agent/tool.py` 定义工具接口和结果构造，`agent/tools/` 放具体工具，`agent/tool_execution.py` 执行单次调用并在执行前应用 `agent/permission/` 的权限判定；轮次由 `agent/loop.py` 编排。轮次上限、工具结果配对及恢复行为见 [ADR 0007](adr/0007-bounded-tool-loop.md)。

## 模型配置、凭据隔离与桌面协议

- **配置与密钥严格隔离**：`virtualmate-v9.sqlite3`（`SCHEMA_VERSION = 9`）中非敏感 `ModelProfile` 列表（`extra="forbid"` 禁止 `api_key` 字段）、`active_chat_model_id`、`reasoning_effort` 与 `vision_model_id` 随 `GlobalCapabilitySettings` 存入 `app_settings` 单行 JSON。明文 API Key 绝不进入 SQLite、轨迹库、日志或任何渲染层响应：Electron 主进程通过 `src/desktop/secrets.cjs`（基于系统 `safeStorage`，不可用时回退本地 `plain_base64` 编码并在设置页给出提示）原子加密写入 `<dataDir>/model-secrets.json`，并在启动与变更时通过**仅限主进程内部调用**的 `models.hydrate_secrets` 注入 Python 纯内存 `SecretVault`。
- **`models.*`、`chat.enqueue` / `chat.pending_*` 与 `tasks.*` IPC 协议**：`src/desktop/main.cjs` 向渲染进程开放 `models.state`、`models.create`、`models.update`、`models.delete`、`models.select` 与 `models.test`（`models.hydrate_secrets` 严禁进入渲染进程 IPC 白名单），返回值仅携带 `has_api_key` 与 `mask_api_key` 脱敏提示 `api_key_hint`（如 `sk-***1234`）；同时开放 `chat.enqueue`、`chat.pending_update`、`chat.pending_remove`、`chat.pending_resume`（返回 `EnqueueInputResult` / `PendingInputsState`）与 `tasks.list`、`tasks.get`、`tasks.stop`（返回 `BackgroundTaskView`），`ChatHistory`（`pending_inputs`、`background_tasks`）负责切换角色时初始水合，运行期通过 `ChatUpdate.pending_inputs` 与 `ChatUpdate.task` 实时推送增量状态。`settings.update` 支持可选 `max_model_requests`（`1..1000` 或 `null`）。桌面服务端在进入 RPC 循环前执行 `task_coordinator.reconcile_startup()` 静默清理过期 `ephemeral` 任务并淘汰 `deliver_on_restart=0` 的待投递事件；优雅退出时通过 `await chat.close()` 首先停止全部后台进程树，随后关闭轨迹库与业务库。
- **前端界面分区与底栏切换**：全局设置面板（`src/renderer/settings/SettingsPanel.tsx`）采用左侧二级导航，拆分为「模型」（`ModelSettingsTab.tsx`，支持 6 个供应商预设、显隐/清除密钥、连接测试探针、卡片与删除确认）与「能力与目录」（含目录白名单、能力域开关与「运行轮次限制」）；聊天输入区上方在存在待发条目时条件渲染 `PendingInputsBar`（`src/renderer/chat/PendingInputsBar.tsx`，支持模式徽章、行内编辑、模式切换、撤回与暂停态「立即发送」/「清空」），底栏（`src/renderer/chat/ModelPicker.tsx`）提供 `ModelPicker` 向上浮层，用于实时切换激活聊天模型、思考强度与独立识图模型并同步刷新 `ContextUsageBar`。
- **聊天图片 IPC 与 `virtualmate-attachment://` 只读协议**：`SendMessage`（`chat.send`）支持 `text: str = ""` 与最多 4 张 `ChatImageUpload`（单张 Base64 长度受控）；渲染进程通过 `src/desktop/main.cjs` 注册的特权只读协议 `virtualmate-attachment://file/<filename>` 加载气泡缩略图与 Lightbox 大图（仅放行 `GET`、限定 `hostname === "file"` 与 `^[0-9a-f]{32}\.(png|jpg|webp|gif)$` 正则、执行 `lstat` + `realpath` 防符号链接与目录穿越，附带 `X-Content-Type-Options: nosniff` 与长效不可变缓存头）。

## 独立运行轨迹与隐私边界

### 独立 SQLite 轨迹库与生命周期（`virtualmate.traces`）

- **独立 WAL 数据库**：运行轨迹落盘到 `<data_dir>/traces.sqlite3`（`TRACE_SCHEMA_VERSION = 1`，开启 `PRAGMA journal_mode = WAL`、`synchronous = NORMAL`、`foreign_keys = ON`、`busy_timeout = 5000`），与业务库 `virtualmate-v9.sqlite3` 物理隔离。`runs` 表支持 `'send'`、`'continue'`、`'retry'`、`'direct'`、`'consolidate'`、`'wakeup'` 与 `'subagent'`（经 `_ensure_runs_trigger_schema` 幂等迁移旧库）触发类型，`spans` 表保留通用 `parent_span_id` 与开放 `operation` 列，承接 `memory_flush`、`memory_consolidation`、`compaction`、`tool_approval`、`subagent_chat` 与 `subagent_execute_tool` 等嵌套跨度。
- **保留与淘汰策略**：`TraceStore.prune_expired(retention_days=90)` 仅清理超过 90 天的 `status = 'ok'` 运行记录（通过外键 `ON DELETE CASCADE` 级联删除对应 `spans`），`error` 与 `cancelled` 运行永久保留。桌面后端启动时尽力执行一次清理，之后由 `TraceStore.record()` 按单调时钟至多每 24 小时节流触发一次，不引入后台定时线程。
- **角色删除隔离**：`roles.delete` 仅删除 `virtualmate-v9.sqlite3` 中的角色、会话记录（含 `conversation_entries` 全部消息/系统事件、FTS5 索引与上下文事实）、记忆、维护统计、`task_registry`、`inbox` 及托管头像、聊天附件文件（`<dataDir>/attachments/`）与托管默认工作区；`traces.sqlite3` 中的 `runs.role_id` 无跨库外键，不会被级联删除。
- **故障降级**：`open_traces_best_effort` 在打开或校验 `traces.sqlite3` 失败（`sqlite3.Error`、`OSError`、`ValueError`）时降级返回 `(None, FailingTraceSink(...))`；`FailingTraceSink.record()` 抛出 `OSError`，`Chat.record()` 捕获 `(sqlite3.Error, OSError, ValueError)` 后通过 `ChatOutcome.warning` 向桌面端提示非致命警告，不阻断对话与业务数据提交。
- **Windows WAL 关闭顺序**：[桌面后端入口](../src/virtualmate/desktop/__main__.py)严格按 `await chat.close()`（内部先取消挂起唤醒与活动运行、最先 `await task_coordinator.close()` 回收全部后台进程树，再依次 `await` 已注册的 `memory_lifecycle.close` 等关闭钩子）→ `close_traces(trace_conn)`（在 `try` 块中尽力执行 `PRAGMA wal_checkpoint(TRUNCATE)`，再在 `finally` 中 `connection.close()`）→ 关闭业务库 `virtualmate-v9.sqlite3` 的顺序退出，避免 Windows 文件句柄残留。
- **本机排查与导出**：`python -m virtualmate.traces` 提供 `inspect` 与 `export` 子命令（标准输出使用 `ensure_ascii=True`），`export.py` 提供 UTF-8 JSONL 流式导出与导入（`export_runs_jsonl`、`iter_runs_jsonl`、`import_runs_jsonl`）。

### 隐私契约与先脱敏后截断

- **默认严格零正文**：`TraceCaptureConfig(capture_content=False)` 为桌面后端与 `smoke.py` 的默认配置。此时仅记录 `run_id`、`trace_id`、`role_id`、`conversation_id`、`trigger`（含 `'wakeup'` 与 `'subagent'`）、`status`、`stop_reason`、起止时间/耗时/`ttft_ms`、分轮模型与 token/`ContextBudget` 数值、`message_ids`、`memory_ids`、受控非正文唤醒统计（`wakeup_event_count`、`wakeup_max_trust`）以及工具名/调用 ID/错误分类等元数据；`RunTrace.validate_invariants` 强制拒绝 `content_captured=False` 下任何非空的 `SpanPayload`。
- **受控正文捕获与脱敏截断**：仅当设置 `VIRTUALMATE_TRACE_CAPTURE_CONTENT=1`（或 `true`）或在评估场景显式开启时才采集 `SpanPayload`。[脱敏工具](../src/virtualmate/agent/_redaction.py)严格按**先脱敏、再截断**执行：先对 `tool_args` 递归掩码敏感键名（深度上限 6 层、列表上限 20 项）并对字符串中的私钥块、`Bearer` 凭据、`sk-...` 密钥及常见环境变量赋值进行正则掩码，再按字符上限（文本 `max_text_chars=2000`、工具参数/结果 `max_tool_chars=1000`）截断并标记 `*_truncated`。

## 依赖与验证

应用层通过公开接口调用 Agent、业务模块与 `TraceSink`。Agent 通过上下文接收业务数据，通过注入的模型接口执行。共用验证检查模型与数据库分离、包公开入口、依赖方向、`AgentEvent` 仅由 `agent/loop.py` 生成、内置工具每文件最多直接构造一次 `Tool(...)`、`src/virtualmate/` 全模块与函数 docstring 覆盖、Windows/Linux 双平台 `mypy --strict`、文档相对链接完整性以及前端 E2E/报告资产规范。规则位于 [pyproject.toml](../pyproject.toml)、[eslint.config.mjs](../eslint.config.mjs) 与 [scripts/verify.py](../scripts/verify.py)。

`import-linter` 在既有架构契约基础上明确了以下轨迹与评估边界：
- `virtualmate.agent` 禁止依赖 `virtualmate.traces`、`virtualmate.evaluation`、`sqlite3`、`openai`、各业务包与 `application`/`desktop`（仅通过 `ignore_imports` 为 `virtualmate.agent`、`compaction.*`、`harness`、`loop`、`memory.*`（含 `memory.consolidation`）、`subagent`、`tool`、`tools.*` 与 `vision` 保留 `adapters.provider` 接口）。
- `virtualmate.agent.compaction` 禁止依赖 `virtualmate.agent.memory`（二者通过领域无关的 `BeforeCompactionHook` 解耦，由 `agent/harness.py` 装配）。
- `virtualmate.agent.compaction`、`virtualmate.agent.context`、`virtualmate.agent.memory`、`virtualmate.agent.permission`、`virtualmate.agent.subagent`、`virtualmate.agent.tasks`、`virtualmate.agent.trace` 与 `virtualmate.agent._redaction` 均受 `virtualmate.agent` 保护边界约束（外部通过 `virtualmate.agent` 公开接口访问），禁止被 `adapters.provider` 与 `agent/provider_events.py` 导入，并纳入“领域模型独立于持久化”契约（禁止依赖 `virtualmate.traces*`、`settings.repository`、`roles.repository`、`conversations.repository`、`tasks.repository`、`inbox.repository`、`role_memory._*` 与 `sqlite3`）。
- 业务模块（`settings`、`roles`、`conversations`、`role_memory`、`messages`、`tasks`、`inbox`、`storage`）禁止依赖 `virtualmate.agent`、`virtualmate.traces` 与 `virtualmate.evaluation`；其中 `virtualmate.settings`（`settings`、`repository`）、`virtualmate.tasks`（`task`、`repository`）与 `virtualmate.inbox`（`event`、`repository`）各自内部模块仅允许由所属包公开入口导出。
- `virtualmate.traces` 内部模块（`schema`、`repository`、`export`）仅允许由 `virtualmate.traces` 导入；`virtualmate.traces` 禁止依赖 `application`、`desktop`、`adapters`（经 `virtualmate.agent`、`compaction.*`、`harness`、`loop`、`memory.*`、`subagent`、`tool`、`tools.*` 与 `vision` 传递引用的 `adapters.provider` 除外）、各业务包、`evaluation`、`smoke` 与 `openai`。

Provider 接口、私有解析事件和流处理归 `adapters/`。Agent 依赖模型适配层的 Provider 契约，模型适配层交付 `agent/provider_events.py` 定义的助手流。桌面入口创建适配器并注入运行链路。

完整验证使用 `uv run --locked python scripts/verify.py`（先执行双端静态检查与渲染器单测，再运行完整 Python 单测与桌面 E2E）；日常迭代可使用 `uv run --locked python scripts/verify.py --fast` 仅跑双端静态检查与纯内存单测。CI 另在 Windows 验证非 UTF-8 标准输出环境下的中文协议响应，以及文件工具拒绝通过目录联接访问工作区外的文件。日常运行、数据路径和复跑命令见[桌面指南](desktop.md)，持久化与进程生命周期背景见 [ADR 0004](adr/0004-sqlite-and-desktop-process.md)。
