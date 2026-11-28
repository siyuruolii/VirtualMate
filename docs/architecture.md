# VirtualMate 首版架构

Electron 管理窗口和本机 Python 后端的生命周期，React 负责界面。后端负责协调对话、保存业务数据和调用模型。部署与数据流见 [ADR 0001](adr/0001-local-single-user-desktop.md)。

当前桌面应用支持持续角色聊天、统一消息、可中断流式回复、两层上下文治理（历史工具结果水位裁剪与长对话滚动摘要压缩）与独立本机运行轨迹观测。设计取舍见[设计记录](data-model-redesign.md)、[ADR 0005](adr/0005-messages-entries-and-events.md)、[ADR 0006](adr/0006-continuous-role-chat.md)、[ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0010](adr/0010-unified-conversation-entries.md)、[Trace 与 Eval 架构设计](design/trace-eval.md)、[历史工具结果裁剪设计](design/tool-result-pruning.md)、[长对话摘要压缩设计](design/compaction.md)与[压缩设计决策](decisions-compaction.md)。

## Python 包布局

所有应用源码位于 `src/` 下，包含 Python 包 `virtualmate/`、React 界面 `renderer/` 和 Electron 容器 `desktop/`。文档、配置与验证脚本分别放在仓库根目录对应的位置。

```text
src/virtualmate/
├── application/
│   ├── chat.py           # 协调一次回复、保存业务结果、扇出运行观察者并写盘轨迹
│   └── roles.py          # 角色生命周期编排、运行中编辑/删除保护与头像清理
├── agent/
│   ├── instructions.py   # RoleProfile 角色设定投影与系统指令组装
│   ├── context.py        # 中文/混合 token 估算、模型窗口水位派生、L1 裁剪、安全切分与文件轨迹提取（零持久化依赖）
│   ├── compaction.py     # 双模滚动摘要提示词、净收益门控与 ContextGovernor（零 trace/持久化依赖）
│   ├── harness.py        # 组装单次运行上下文、接入 ContextGovernor 并发出 ContextPrepared / CompactionRecorded，提供 run_observed_turn
│   ├── loop.py           # 唯一 AgentEvent 生成点，编排模型、工具轮次与轮前/轮间/超限治理（零 trace 依赖）
│   ├── events.py         # 对应用层发布的 AgentEvent
│   ├── provider_events.py # Provider 交给 Agent 的助手流事件
│   ├── tool.py           # 工具接口与调用结果构造（含 error_type 元数据）
│   ├── tool_execution.py # 单次工具调用的权限检查、执行、进度与取消（零 trace 依赖）
│   ├── permission/       # 工具执行前的权限判定
│   ├── tools/            # 具体内置工具，每个工具独立文件
│   ├── memory/
│   │   └── context.py    # 把已有记忆组织成模型输入
│   ├── trace.py          # RunTrace/TraceSpan/ContextBudget/SpanPayload 模型与 TraceObserver
│   └── _redaction.py     # 先脱敏后截断的纯函数（仅受控开启正文捕获时使用）
├── adapters/
│   ├── provider.py       # 供应商无关的模型请求与流式接口
│   ├── openai_chat.py    # OpenAI 请求、SDK 生命周期、响应解析、user 层级摘要注入与超限错误分类
│   ├── _provider_events.py # 适配器内部的解析事件
│   └── provider_stream.py # 归并解析事件，管理流交接和停止
├── roles/                # 角色与角色卡
│   ├── role.py           # 角色字段模型与单对象文本/头像文件名校验
│   ├── repository.py     # 角色 SQLite CRUD 与 RETURNING 级联删除
│   └── avatars.py        # 本机头像 Base64 校验、原子写入、删除与孤儿清理
├── conversations/        # 对话、统一只增 ConversationEntry 判别联合与双视图仓储
├── messages/             # 统一消息与内容块
├── role_memory/          # 记忆归属与手动添加、查看、编辑和删除
├── storage/              # 业务库 virtualmate-v4.sqlite3 建表（conversation_entries）、user_version 校验与外键级联
├── traces/               # 独立轨迹库 traces.sqlite3（WAL）建表、TraceStore、淘汰与导出 CLI
└── evaluation/           # 统一评估引擎、会话驱动、确定性断言与评估套件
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

1. [应用层](../src/virtualmate/application/chat.py)（`Chat`）从 `conversation_entries` 的完整时间线（`timeline_for_role`）通过 `_project_runtime_timeline` 投影：提取完整 `full_history` 供 `recovery_for` 恢复判定，定位最新 `CompactionEntry` 及其 `first_kept_message_id` 切片出活跃模型窗口（`active_history`）与初始 `CompactionState`（含 `read_files`/`modified_files`），仅保留落于活跃切片内的 `ToolResultPrunedEntry` 作为 `already_pruned_ids`，并通过比对所有裁剪/压缩记录与有效 `AssistantMessage.usage` 的 `position` 隔离陈旧 `usage` 锚点（`allow_usage_anchor`）；界面与 `Chat.history` 始终通过 `entries_for_role` 读取 100% 原始消息（不在聊天流插入摘要卡片或分割线）。`Chat` 读取角色最新设定与手动记忆，调用模型前保存新用户消息并生成 `user_persistence`（`persistence_kind="user_message"`）持久化事实，同时管理每角色单活动运行；[角色生命周期](../src/virtualmate/application/roles.py)负责角色创建、查看、编辑与级联删除编排，活动运行期间拒绝编辑或删除并协调托管头像写入清理（删角仅作用于业务库，不删除轨迹库记录）。
2. [Harness](../src/virtualmate/agent/harness.py)（`run_turn`）通过[指令组装](../src/virtualmate/agent/instructions.py)将角色设定（`name`、`soul`、`relationship`、`example_dialogue`，不包含仅用于界面展示的 `summary`）与 `RoleMemory` 组装为纯动态的 `ModelInput.instructions`（摘要压缩**绝不自动写入、修改或删除 `RoleMemory`**），并经 `ContextGovernor.prepare_initial_context`（定义于[压缩治理模块](../src/virtualmate/agent/compaction.py)，策略与纯函数位于[上下文模块](../src/virtualmate/agent/context.py)）将既有 `CompactionState` 包装为 `<conversation_summary>` 边界段（附确定性工作区文件轨迹）置入 `ModelInput.compaction_summary`，先同步完成轮前 Layer 1 历史工具结果裁剪（`allow_intra_turn_earlier_batches=False`），再通过 `on_context` 回调发出只读 `ContextPrepared` 边界事实（含 `message_ids`、`memory_ids`、初始 `ContextBudget`、`base_token_units` 与 `newly_pruned_tool_result_ids`）；若产生新增裁剪，`Chat` 在模型请求发出前追加持久化 `ToolResultPrunedEntry`（详见 [ADR 0010](adr/0010-unified-conversation-entries.md)）。曾中断的回复在模型上下文的历史副本中标注，随后将 `ContextGovernor` 传入 `run_agent_loop`。
3. [Loop](../src/virtualmate/agent/loop.py)（`run_agent_loop`，唯一 `AgentEvent` 生成点，零 `trace` 依赖）在发出 `AgentStartEvent` 后进入最多 8 轮的模型与工具循环，并由 `ContextGovernor` 在三处检查点协同治理：（a）**轮前**（Round 1）：若 L1 裁剪后有效上下文仍达到 `75%` 窗口水位（封顶 `160K`）且存在满足尾部保护（当前轮 + 最近 `25%`/`32K` + 至少 2 个完整历史轮）与最小前缀门槛的安全 `UserMessage` 切分，触发 `watermark` 滚动摘要压缩；（b）**8 轮工具循环轮间**（Round `>= 2`）：先对已消费的旧工具结果跑 Layer 1 裁剪（必要时开启 `allow_intra_turn_earlier_batches=True` 折叠当前轮内早于最新工具批次的超大结果并增量落盘 `ToolResultPrunedEntry`），仍超水位则触发 `inter_round` 压缩；（c）**`context_overflow` 应急恢复**：当[模型适配器](../src/virtualmate/adapters/openai_chat.py)（`OpenAIChatModel`）将 HTTP 400/413 超限错误分类为 `error_kind="context_overflow"`（`assistant is None`）时，先闭合本轮 `TurnEndEvent`，再执行强制放宽 L1 裁剪与按 `2 -> 1 -> 0` 放宽历史轮保护的应急压缩（`trigger="overflow"`，单次运行最多 2 次且无进展不连试），成功后作为第 `k + 1` 轮重发。摘要调用复用会话 `Model`（`tools=()`、`max_output_tokens=1500`）按双模中文提示词生成首次四维摘要或 `<previous_summary>` 锚定增量摘要，校验净收益门控（主动至少净缩减 20%，超限严格更短）并在落盘前二次拦截 `stop.is_set()` 取消：成功则写入 `CompactionEntry`；取消则零落盘并中止运行；主动失败或未过门控时仅当次在内存中安全截断旧前缀继续回复并附非致命 `warning`。协议发送时，`OpenAIChatModel` 保持 `system` 仅含纯动态 `RoleProfile + RoleMemory`，将 `compaction_summary` 归入 `user` 对话历史层级并**前置合入首条保留 `user` 消息**（无 `UserMessage` 开头时退化为前置独立 `user` 消息）；[适配器的流处理](../src/virtualmate/adapters/provider_stream.py)按[模型适配层的 Provider 接口](../src/virtualmate/adapters/provider.py)交付助手流。`loop.py` 在压缩起止发出零正文的 `CompactionStartEvent` / `CompactionEndEvent`，驱动[渲染状态](../src/renderer/chat/state.ts)与[聊天面板](../src/renderer/chat/ChatPanel.tsx)在 `.thinking` 状态栏展示「正在整理早期对话…」轻量提示；`agent/tool_execution.py` 串行执行工具，失败或跳过仅通过 `failed_tool_result(..., error_type=...)` 在元数据中附带受控错误分类（`denied`、`invalid_args`、`tool_error`、`interrupted`、`request_limit`、`incomplete_call`、`unexpected_error`）。
4. `Chat` 在运行外层创建 `TraceObserver`（实现 `RunObserver` 协议）及可选 `observer_factories` 额外订阅者，按实际发生顺序向全部订阅者扇出 `ContextPrepared`、`CompactionRecorded`、每个 `AgentEvent` 以及带 `PersistenceKind`（`user_message`、`messages`、`tool_result_pruned`、`compaction`）的 `PersistenceRecorded` 边界事实（额外订阅者异常被隔离，不中断主轨迹与对话）。`TraceObserver.on_compaction` 记录 `compaction` 跨度与前后 `ContextBudget` 落差、累计摘要调用 token，并在上下文收缩后同步重置后续轮次的 `ContextBudget` 增量基准；`TraceObserver` 仅将 `user_message` 与 `messages` 写库失败判定为致命 `persistence_error`，隔离轮间裁剪与 `CompactionEntry` 非致命写库失败导致的 `stop_reason` 误判；默认 `capture_content=False` 下 `CompactionPayload` 恒为 `None`，`attributes` 仅记录 `read_file_count` / `modified_file_count` 等受控整数、ID 与枚举，严守零摘要正文与零路径原文隐私契约。运行结束由 `observer.finalize(...)` 组装 `RunTrace` 并调用 `TraceSink.record(...)` 落盘，通过 `ChatOutcome` 报告终态、非致命警告与恢复动作。

流式复现入口见[流式运行验收](evaluations/streaming-v1.md)。`evaluation/` 通过桌面协议子进程运行合成与真实模型用例，详见[评估指南](evaluation.md)。

角色记忆由用户手动写入，聊天路径只读取记忆。记忆的更新与删除按角色 ID 和记忆 ID 定位，更新保留记忆 ID。trace 的 `memory_ids` 表示实际传给模型的记忆，正文保留在业务数据中。

记忆的产品行为见 [ADR 0002](adr/0002-role-owned-memory.md)，运行与业务的分工见 [ADR 0003](adr/0003-agent-runtime-boundary.md)。`agent/tool.py` 定义工具接口和结果构造，`agent/tools/` 放具体工具，`agent/tool_execution.py` 执行单次调用并在执行前应用 `agent/permission/` 的权限判定；轮次由 `agent/loop.py` 编排。轮次上限、工具结果配对及恢复行为见 [ADR 0007](adr/0007-bounded-tool-loop.md)。

## 独立运行轨迹与隐私边界

### 独立 SQLite 轨迹库与生命周期（`virtualmate.traces`）

- **独立 WAL 数据库**：运行轨迹落盘到 `<data_dir>/traces.sqlite3`（`TRACE_SCHEMA_VERSION = 1`，开启 `PRAGMA journal_mode = WAL`、`synchronous = NORMAL`、`foreign_keys = ON`、`busy_timeout = 5000`），与业务库 `virtualmate-v4.sqlite3` 物理隔离。`runs` 与 `spans` 表保留通用 `parent_span_id` 与无硬编码枚举约束的 `operation` 列，以承接后续上下文压缩等嵌套跨度。
- **保留与淘汰策略**：`TraceStore.prune_expired(retention_days=90)` 仅清理超过 90 天的 `status = 'ok'` 运行记录（通过外键 `ON DELETE CASCADE` 级联删除对应 `spans`），`error` 与 `cancelled` 运行永久保留。桌面后端启动时尽力执行一次清理，之后由 `TraceStore.record()` 按单调时钟至多每 24 小时节流触发一次，不引入后台定时线程。
- **角色删除隔离**：`roles.delete` 仅删除 `virtualmate-v4.sqlite3` 中的角色、会话记录（含 `conversation_entries` 全部消息与上下文事实）、记忆与托管头像；`traces.sqlite3` 中的 `runs.role_id` 无跨库外键，不会被级联删除。
- **故障降级**：`open_traces_best_effort` 在打开或校验 `traces.sqlite3` 失败（`sqlite3.Error`、`OSError`、`ValueError`）时降级返回 `(None, FailingTraceSink(...))`；`FailingTraceSink.record()` 抛出 `OSError`，`Chat.record()` 捕获 `(sqlite3.Error, OSError, ValueError)` 后通过 `ChatOutcome.warning` 向桌面端提示非致命警告，不阻断对话与业务数据提交。
- **Windows WAL 关闭顺序**：[桌面后端入口](../src/virtualmate/desktop/__main__.py)严格按 `await chat.close()` → `close_traces(trace_conn)`（在 `try` 块中尽力执行 `PRAGMA wal_checkpoint(TRUNCATE)`，再在 `finally` 中 `connection.close()`）→ 关闭业务库 `virtualmate-v4.sqlite3` 的顺序退出，避免 Windows 文件句柄残留。
- **本机排查与导出**：`python -m virtualmate.traces` 提供 `inspect` 与 `export` 子命令（标准输出使用 `ensure_ascii=True`），`export.py` 提供 UTF-8 JSONL 流式导出与导入（`export_runs_jsonl`、`iter_runs_jsonl`、`import_runs_jsonl`）。

### 隐私契约与先脱敏后截断

- **默认严格零正文**：`TraceCaptureConfig(capture_content=False)` 为桌面后端与 `smoke.py` 的默认配置。此时仅记录 `run_id`、`trace_id`、`role_id`、`conversation_id`、`trigger`、`status`、`stop_reason`、起止时间/耗时/`ttft_ms`、分轮模型与 token/`ContextBudget` 数值、`message_ids`、`memory_ids` 以及工具名/调用 ID/错误分类等元数据；`RunTrace.validate_invariants` 强制拒绝 `content_captured=False` 下任何非空的 `SpanPayload`。
- **受控正文捕获与脱敏截断**：仅当设置 `VIRTUALMATE_TRACE_CAPTURE_CONTENT=1`（或 `true`）或在评估场景显式开启时才采集 `SpanPayload`。[脱敏工具](../src/virtualmate/agent/_redaction.py)严格按**先脱敏、再截断**执行：先对 `tool_args` 递归掩码敏感键名（深度上限 6 层、列表上限 20 项）并对字符串中的私钥块、`Bearer` 凭据、`sk-...` 密钥及常见环境变量赋值进行正则掩码，再按字符上限（文本 `max_text_chars=2000`、工具参数/结果 `max_tool_chars=1000`）截断并标记 `*_truncated`。

## 依赖与验证

应用层通过公开接口调用 Agent、业务模块与 `TraceSink`。Agent 通过上下文接收业务数据，通过注入的模型接口执行。共用验证检查模型与数据库分离、包公开入口、依赖方向、`AgentEvent` 仅由 `agent/loop.py` 生成，并检查内置工具每个文件最多直接构造一次 `Tool(...)`。规则位于 [pyproject.toml](../pyproject.toml) 与 [scripts/verify.py](../scripts/verify.py)。

`import-linter` 在既有架构契约基础上明确了以下轨迹与评估边界：
- `virtualmate.agent` 禁止依赖 `virtualmate.traces`、`virtualmate.evaluation`、`sqlite3`、`openai`、各业务包与 `application`/`desktop`（仅通过 `ignore_imports` 为 `virtualmate.agent`、`compaction`、`harness`、`loop`、`tool` 与 `tools.*` 保留 `adapters.provider` 接口）。
- `virtualmate.agent.compaction`、`virtualmate.agent.context`、`virtualmate.agent.trace` 与 `virtualmate.agent._redaction` 均受 `virtualmate.agent` 保护边界约束（外部通过 `virtualmate.agent` 公开接口访问），禁止被 `adapters.provider` 与 `agent/provider_events.py` 导入，并纳入“领域模型独立于持久化”契约（禁止依赖 `virtualmate.traces*`、`conversations.repository` 与 `sqlite3`）。
- 业务模块（`roles`、`conversations`、`role_memory`、`messages`、`storage`）禁止依赖 `virtualmate.traces` 与 `virtualmate.evaluation`。
- `virtualmate.traces` 内部模块（`schema`、`repository`、`export`）仅允许由 `virtualmate.traces` 导入；`virtualmate.traces` 禁止依赖 `application`、`desktop`、`adapters`（经 `virtualmate.agent`、`compaction`、`harness`、`loop`、`tool` 与 `tools.*` 传递引用的 `adapters.provider` 除外）、各业务包、`evaluation`、`smoke` 与 `openai`。

Provider 接口、私有解析事件和流处理归 `adapters/`。Agent 依赖模型适配层的 Provider 契约，模型适配层交付 `agent/provider_events.py` 定义的助手流。桌面入口创建适配器并注入运行链路。

完整验证使用 `uv run --locked python scripts/verify.py`（先执行双端静态检查与渲染器单测，再运行完整 Python 单测与桌面 E2E）；日常迭代可使用 `uv run --locked python scripts/verify.py --fast` 仅跑双端静态检查与纯内存单测。CI 另在 Windows 验证非 UTF-8 标准输出环境下的中文协议响应，以及文件工具拒绝通过目录联接访问工作区外的文件。日常运行、数据路径和复跑命令见[桌面指南](desktop.md)，持久化与进程生命周期背景见 [ADR 0004](adr/0004-sqlite-and-desktop-process.md)。
