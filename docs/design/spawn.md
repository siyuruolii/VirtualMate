# 通用子代理工具（`spawn`）架构设计

Verified against: `main@affd9e2` (2026-12-06)

上游产品决策、边界与三切片验收标准见 [通用子代理工具（spawn）设计决策记录](../decisions-spawn.md)、[领域术语](../../GLOSSARY.md)、[首版架构](../architecture.md)、[工具体系、安全护栏与权限架构设计](tools-and-permissions.md)、[角色权限简化与 V1 同步只读子代理架构设计](subagent.md)、[后台任务、事件收件箱与自主唤醒架构设计](background-tasks.md)、[ADR 0003（Agent 运行与业务数据分离）](../adr/0003-agent-runtime-boundary.md)、[ADR 0007（有限模型轮次与成对落库）](../adr/0007-bounded-tool-loop.md)、[ADR 0008（单次执行的宿主命令工具）](../adr/0008-host-command-tool.md)、[ADR 0009（本地运行轨迹与零正文隐私）](../adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0012（后台任务注册表、事件收件箱与内部系统事件记录）](../adr/0012-background-tasks-and-event-inbox.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 关键架构取舍与核心接缝

| 决策点 | 选定方案 | 备选方案与淘汰原因 | 已接受成本 / 风险 |
| --- | --- | --- | --- |
| **纯叶工具模块拆分** | 以规划叶模块 `src/virtualmate/agent/tools/spawn.py` 取代 [explore.py](../../src/virtualmate/agent/tools/explore.py)（仅调用 1 次 `Tool(...)`，零 `loop` / `trace` / `tasks` 仓储导入）；全部子代理循环编排、Profile 裁剪与指令构建留在 [subagent.py](../../src/virtualmate/agent/subagent.py)。 | 把循环编排与任务调度逻辑直接放进 `agent/tools/`（`loop.py` 导入 `.permission`，`permission` 导入 `..tools.*` 常量，直接导入 `loop` 会触发循环导入，且违反 `verify_tool_modules` 与深模块边界）。 | `spawn` 工具通过注入的 `SubagentRunner` 与可选 `BackgroundSubagentLauncher` 回调解耦，保持零循环导入与 `import-linter` 零例外增长。 |
| **一次性预审批投影字段** | 在 [permission/models.py](../../src/virtualmate/agent/permission/models.py) 的 `RunPermissionPolicy` 新增 `host_command_preapproved: bool = False`，仅由 `build_subagent_policy` 在 `spawn_grants_host_command(profile, parent_policy)` 为真时置 `True`。 | 新增一套独立子代理权限求值器，或绕过 `evaluate_decision` 直接放行 `bash`（会拆裂 D11 校验链路，容易遗漏灾难命令、交互命令、路径边界或循环熔断）。 | 仅增加 1 个布尔字段并在 `evaluator.py` 做条件跳过 `requires_approval_always` 弹窗；D11 硬底线、循环熔断与 `bash(background=true)` 防御拦截全部复用同一条纯同步求值管线。 |
| **Agent 侧后台子代理窄端口** | 在 [agent/tasks.py](../../src/virtualmate/agent/tasks.py) 定义 `BackgroundSubagentLaunchRequest` 与 `BackgroundSubagentOutcome`，扩展 `BackgroundTaskPort`（`check_subagent_launch_available` / `launch_subagent`），由 [application/_tasks.py](../../src/virtualmate/application/_tasks.py) 实现并注入。 | 让 `agent/subagent.py` 直接操作 `TaskRegistry` / `EventInbox` / `sqlite3`（直接击穿 `import-linter` 的「Agent runtime depends on injected interfaces」与「Business modules are independent of Agent runtime」契约）。 | 需在 `agent/tasks.py` 与 `application/_tasks.py` 之间定义清晰的跨包 DTO；换来 `virtualmate.agent` 对持久化和应用层的完全隔离。 |
| **后台唤醒的动态安全状态传递** | 扩展 [SystemEventMessage](../../src/virtualmate/messages/message.py)（`local_tainted: bool = False`、`result_urls: tuple[str, ...] = ()`）与相应事件入账/投影链路，并在 [analyze_history_security_since_last_user](../../src/virtualmate/application/_tool_assembly.py) 同步消费。 | 仅依赖 `SystemEventEntry.effective_trust` 粗粒度三态（无法区分 `external` 与 `workspace+external` 混合产生的 `local_tainted`，会导致 `general` 后台子代理返回后唤醒轮次丢失本地污点锁，或丢失安全搜索 URL 白名单）。 | 需为 `SystemEventMessage`（及 `SystemEventEntry` / `inbox` payload 投影）增加 2 个带默认值的字段；换来与同步 `spawn` 完全一致的 `local_tainted` 防外泄与 `result_urls` 继承语义。 |
| **后台 Trace 触发来源幂等演进** | 在 [agent/trace/models.py](../../src/virtualmate/agent/trace/models.py) 将 `RunTrigger` 扩展为包含 `"subagent"`，并在 [traces/schema.py](../../src/virtualmate/traces/schema.py) 的 `_ensure_runs_trigger_schema` 检测 `"'subagent'" in ddl_sql` 执行幂等重建迁移，保持 `TRACE_SCHEMA_VERSION = 1`。 | 将后台 `spawn` 伪装为 `trigger="wakeup"` 或 `trigger="direct"`（无法在指标看板与评估断言中区分角色自主唤醒与后台子代理独立执行，也容易混用轮次语义），或强升 `TRACE_SCHEMA_VERSION = 2`（破坏既有离线轨迹库）。 | 启动期首次打开旧 `traces.sqlite3` 时执行一次受外键校验保护的表重建；保留全部历史轨迹与 `TRACE_SCHEMA_VERSION = 1` 契约。 |
| **独立超时定时器 vs 父 `StopSignal`** | 同步 `run_subagent` 使用独立 `timeout_task` 触发内部 `child_stop` 并设本地 `timed_out` 标志，仅在父 `stop` 被置位或异步任务本身被取消时向上抛出 `ToolError(INTERRUPTED)`。 | 将子代理超时直接复写父 `stop` 或统一抛 `INTERRUPTED`（会导致主循环把子代理超时误归因为用户取消运行，从而错误中止主对话）。 | `run_subagent` 多维护一个 `timed_out` 状态位与 `timeout_task` `finally` 清理；精确区分「用户停止（中断主轮次）」与「子代理自身超时（返回 `is_error=True, metadata["timed_out"]=True` 由主模型收尾）」。 |

---

## 2. 模块布局与包边界合规

```text
src/virtualmate/
├── agent/
│   ├── tools/
│   │   ├── spawn.py          # [替代 explore.py] 纯叶模块：SPAWN_TOOL、SubagentProfile、_SpawnInput、SubagentOutcome、SubagentRunner、spawn_tool（仅 1 次 Tool(...)）
│   │   └── __init__.py       # 移除 explore 导出，导出 SPAWN_TOOL 与 spawn_tool
│   ├── subagent.py           # 深模块：3 档 Profile 裁剪、build_subagent_policy（含 host_command_preapproved）、动态轮次/指令构建、run_subagent（含 timeout_seconds 与 wakeup 禁后台）、create_spawn_tool
│   ├── tasks.py              # 窄协议扩展：BackgroundSubagentLaunchRequest、BackgroundSubagentOutcome、BackgroundTaskPort.launch_subagent / check_subagent_launch_available
│   ├── tool.py               # 上下文作用域扩展：current_run_trigger / run_trigger_scope（供唤醒轮次禁止后台 spawn 与预检使用）
│   ├── tool_execution.py     # 将 EXPLORE_TOOL 切换为 SPAWN_TOOL（历史分析另保留 "explore" 兼容），沿用动态 ContentTrust / local_tainted / result_urls 闭环
│   ├── instructions.py       # 主角色系统指令从 EXPLORE_TOOL 切换为 SPAWN_TOOL，引导三档 Profile 与显式同步/后台选择
│   ├── permission/
│   │   ├── models.py         # RunPermissionPolicy 新增 host_command_preapproved: bool = False
│   │   └── evaluator.py      # is_spawn_permitted、spawn_grants_host_command、_SPAWN_DOMAIN_RANK = 6、D11 防后台 bash 拦截、bash 预审批条件跳过与 L3 预审批卡片构造
│   └── trace/
│       └── models.py         # RunTrigger 增加 "subagent"；SubagentRecorded 携带 tool_name="spawn" 与可选 profile 元数据
├── messages/
│   └── message.py            # SystemEventMessage 新增 local_tainted: bool = False 与 result_urls: tuple[str, ...] = ()
├── conversations/
│   └── entry.py              # SystemEventEntry / SystemEventItem 透传或持久化承载事件衍生安全状态
├── application/
│   ├── _tasks.py             # BackgroundTaskCoordinator 泛化：_LiveSubagentTask、launch_subagent、3 并发共享计数、单事务更新 + inbox 入队、优雅关闭等待
│   ├── _tool_assembly.py     # 暴露条件扩展为 4 域任一有效 + 联动暴露 task_output/task_stop；传入 global_settings.max_model_requests；analyze_history_security_since_last_user 兼容 "explore" & "spawn" 及 SystemEventMessage.local_tainted/result_urls
│   └── chat.py               # 传递 subagent_model / background_port / trigger 作用域；认领后台 subagent 终态事件生成含 local_tainted/result_urls 的 SystemEventEntry
├── traces/
│   └── schema.py             # runs.trigger CHECK 纳入 'subagent' 并在 _ensure_runs_trigger_schema 幂等重建迁移
└── desktop/ & evaluation/ & renderer/
    └── ...                   # Slice 3 同步审批卡展示、任务面板支持 kind="subagent"、评估套件迁移与 E2E
```

**静态架构门禁合规（[pyproject.toml](../../pyproject.toml) & [scripts/verify.py](../../scripts/verify.py)）**：
- `verify_tool_modules`：`agent/tools/spawn.py` 仅调用一次 `Tool(...)`，删除 `explore.py` 后无多余工具构造；
- `verify_agent_event_producers`：`agent/subagent.py` 与 `application/_tasks.py` 仅模式匹配消费 `run_agent_loop` 产出的 `AgentEvent`，不构造或 `model_copy` 任何 `RunEvent`；
- `verify_repository_classes`：数据模型（`BackgroundSubagentLaunchRequest`、`BackgroundSubagentOutcome`、`SystemEventMessage` 等）均停留在模型与端口层，不侵入 `tasks/repository.py` / `inbox/repository.py` / `conversations/repository.py`；
- `import-linter`：`virtualmate.agent.subagent` 已登记于 `pyproject.toml` 既有 4 项合约；`agent` 层仅通过 `agent/tasks.py` 窄协议与 `application/_tasks.py` 交互，零新增跨层违规导入；
- `verify_python_docstrings`、`ruff`、`mypy --strict`（`win32` + `linux`）与 `verify_doc_links` 全量保持通过。

---

## 3. 核心数据形状与关键接口

### 3.1 叶工具模块（规划：`src/virtualmate/agent/tools/spawn.py`）

- **核心常量与类型**：
  - `SPAWN_TOOL = "spawn"`
  - `type SubagentProfile = Literal["research", "scripting", "general"]`
  - `SPAWN_SYNC_MAX_MODEL_REQUESTS = 12`
  - `SPAWN_BACKGROUND_MAX_MODEL_REQUESTS = 24`
  - `SPAWN_SYNC_MAX_TIMEOUT_SECONDS = 600.0`
  - `SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS = 1800.0`
- **入参校验模型 `_SpawnInput(BaseModel)`**（`ConfigDict(extra="forbid", strict=True)`）：
  - `task: str`（`min_length=1, max_length=2000`）：具体子任务目标与期望回报要点；
  - `context: str | None = None`（`max_length=4000`）：精简上下文线索（目录、目标 URL、约束条件等）；
  - `profile: SubagentProfile = "research"`：能力分级；
  - `background: bool = False`：显式同步/后台异步开关；
  - `timeout: FiniteFloat | None = None`（`gt=0, le=1800.0`）：
    - 模型校验器规则：`not background and timeout is not None and timeout > 600.0` 时抛出 `ValueError`（拒绝同步超限）；
    - `background and timeout is None` 时自动收敛为 `1800.0`（`SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS`）。
- **结果与执行协议**：
  - `SubagentOutcome`（`@dataclass(frozen=True)`）：保留 `text`、`is_error`、`effective_content_trust`、`taint_sources`、`local_tainted`、`result_urls`、`metadata`，并新增 `timed_out: bool = False`；
  - `SubagentRunner`（`Protocol`）：接收 `(*, task, context, profile, timeout_seconds, progress, stop) -> SubagentOutcome`；
  - `BackgroundSubagentLauncher`（`Protocol` / 注入回调）：接收 `(*, task, context, profile, timeout_seconds) -> ToolResult`，在 `parsed.background` 为 `True` 且未注入 `launch_background` 时抛出 `ToolError("当前运行环境不支持后台异步子代理，请改用同步模式（background=false）。")`；
  - `spawn_tool(runner, *, check_availability=None, launch_background=None) -> Tool`：
    - `ToolMetadata`：`domain="core"`、`risk_level="L0"`、`source="builtin"`、`requires_approval_always=False`、`content_trust="trusted"`、`mutates_workspace=False`、`always_on=True`、`idempotency="non_idempotent"`。

### 3.2 后台任务端口扩展（[src/virtualmate/agent/tasks.py](../../src/virtualmate/agent/tasks.py)）

- **`BackgroundSubagentLaunchRequest`**（`@dataclass(frozen=True)`）：
  - `task: str`
  - `context: str | None = None`
  - `profile: SubagentProfile = "research"`
  - `timeout_seconds: float = 1800.0`
  - `max_model_requests: int = 24`
  - `initial_tainted: bool = False`
  - `initial_local_tainted: bool = False`
  - `initial_search_result_urls: frozenset[str] = frozenset()`
  - `origin_run_id: str | None = None`
  - `origin_tool_call_id: str | None = None`
- **`BackgroundSubagentOutcome`**（`@dataclass(frozen=True)`）：
  - `text: str`
  - `is_error: bool`
  - `timed_out: bool = False`
  - `effective_content_trust: ContentTrust = "trusted"`
  - `local_tainted: bool = False`
  - `taint_sources: tuple[str, ...] = ()`
  - `result_urls: tuple[str, ...] = ()`
  - `subagent_run_id: str | None = None`
  - `metadata: dict[str, JsonValue] = field(default_factory=dict)`
- **`BackgroundTaskPort` 新增方法**：
  - `check_subagent_launch_available(self) -> str | None`：校验并发配额（`MAX_BACKGROUND_TASKS_PER_ROLE = 3`，与后台 `bash` 共享计数），超限时返回中文拒绝原因；
  - `launch_subagent(self, request: BackgroundSubagentLaunchRequest) -> BackgroundTaskSnapshot`：登记 `task_registry`（`kind="subagent"`, `recovery_policy="ephemeral"`）并启动受管后台协程，立即返回初始快照。

### 3.3 权限策略与预审批（[permission/models.py](../../src/virtualmate/agent/permission/models.py) & [permission/evaluator.py](../../src/virtualmate/agent/permission/evaluator.py)）

- **`RunPermissionPolicy`**：新增 `host_command_preapproved: bool = False`。
- **暴露与命令授予判定**：
  - `SPAWN_EXPOSURE_DOMAINS = frozenset({"workspace_read", "workspace_write", "web", "host_command"})`；
  - `is_spawn_permitted(policy: RunPermissionPolicy) -> bool`：当存在非 `host_command` 的暴露域（`workspace_read` / `workspace_write` / `web`）或 `("host_command" in policy.enabled_domains and policy.workspace_root is not None)` 时返回 `True`；
  - `spawn_grants_host_command(profile: str, policy: RunPermissionPolicy) -> bool`：当且仅当 `profile in ("scripting", "general")` 且 `"host_command" in policy.enabled_domains` 且 `policy.workspace_root is not None` 时返回 `True`；
  - `_SPAWN_DOMAIN_RANK = 6`：维持 `spawn` 在规范排序末尾的固定槽位。
- **`evaluate_decision` 与 `check_core_invariants` 行为**：
  - **防御性禁后台 `bash`**：在 `check_core_invariants` 中，若 `tool_name == "bash"` 且（需从策略上下文或子代理构造双保险保证）检测到 `host_command_preapproved` 运行内传入 `background=True`，直接返回 `Deny(..., error_type="invalid_args", code="invalid_args")`；
  - **子代理内 `bash` 免逐条弹窗**：当 `tool_name == "bash"` 时，仅在 `not policy.host_command_preapproved` 时保留 `requires_approval_always=True`；`policy.host_command_preapproved is True` 时跳过该弹窗，但前面所有 D11 校验（`cwd`、灾难命令、交互命令、循环熔断）均完整执行；
  - **`spawn` 启动预审批**：当 `tool_name == SPAWN_TOOL` 且 `spawn_grants_host_command(profile, policy)` 为 `True` 时，返回 `RequireApproval`，构造：
    - `ApprovalDetails`：`domain="host_command"`、`risk_level="L3"`、`source="builtin"`；
    - `_build_approval_display`：`summary` 明确标注启动同步或后台子代理与 `profile`，`display` 包含 `profile`、`mode`（同步 / 后台异步）、`task`、`workspace`、`capabilities` 与 `timeout`；
    - `taint_warning`：若 `profile == "general"`，即使父运行尚未污点也显式填充**命令 + 联网组合风险提示**；若父运行已存在 `tainted` / `local_tainted`，合并展示污点来源警示，提醒用户核实任务描述后再授权。

### 3.4 子代理运行时裁剪（[src/virtualmate/agent/subagent.py](../../src/virtualmate/agent/subagent.py)）

- **Profile 域与工具集常量**：
  - `RESEARCH_ALLOWED_DOMAINS = frozenset({"core", "memory", "workspace_read", "web"})`
  - `SCRIPTING_ALLOWED_DOMAINS = frozenset({"core", "memory", "workspace_read", "workspace_write", "host_command"})`
  - `GENERAL_ALLOWED_DOMAINS = RESEARCH_ALLOWED_DOMAINS | SCRIPTING_ALLOWED_DOMAINS`
  - `SUBAGENT_READ_ONLY_TOOLS`（9 枚：`get_local_time`、`search_memories`、`search_history`、`list_dir`、`glob`、`read_file`、`grep`、`web_search`、`web_fetch`）
  - `SUBAGENT_SCRIPTING_TOOLS`（`SUBAGENT_READ_ONLY_TOOLS` 去除 `web_search` / `web_fetch`，加入 `write_file`、`edit_file`、`bash`；**不含 `delete_file`**）
  - `SUBAGENT_GENERAL_TOOLS`（`SUBAGENT_READ_ONLY_TOOLS | {"write_file", "edit_file", "bash"}`；**不含 `delete_file`**）
- **`build_subagent_policy(parent_policy, profile="research") -> RunPermissionPolicy`**：
  - `enabled_domains = parent_policy.enabled_domains & profile_domains`；
  - 当 `enabled_domains & {"workspace_read", "workspace_write", "host_command"}` 非空时保留 `parent_policy.workspace_root`（否则置 `None`）；
  - 透传 `allowed_directories` 与 `user_provided_urls`；固定 `allow_external_tools=False`；
  - 设置 `host_command_preapproved = spawn_grants_host_command(profile, parent_policy)`。
- **`filter_subagent_tools(parent_tools, parent_policy, profile="research") -> tuple[Tool, ...]`**：
  - 仅筛选 `tool.metadata.source == "builtin"` 且在对应 Profile 工具白名单与 `sub_policy.enabled_domains` 内的工具；
  - 若 `"bash"` 在选定集合中，使用 `bash_tool(sub_policy.workspace_root, background_port=None)` **强制重建** `bash` 工具实例，从工具入参/执行源头上剥离后台模式能力，并经 `filter_permitted_tools` 按规范序输出。
- **动态轮次解析**：
  - `resolve_subagent_max_rounds(configured_max_model_requests: int | None, *, background: bool) -> int`：
    - `default = SPAWN_BACKGROUND_MAX_MODEL_REQUESTS if background else SPAWN_SYNC_MAX_MODEL_REQUESTS`；
    - 若 `configured_max_model_requests is not None`，返回 `max(1, min(configured_max_model_requests, default))`，否则返回 `default`。
- **可用性预检（`check_availability`）**：
  1. 若 `profile == "scripting"` 且 `("workspace_write" not in parent_policy.enabled_domains)` 且 `not ("host_command" in parent_policy.enabled_domains and parent_policy.workspace_root is not None)`，返回中文拒绝原因（无法写入文件也无命令执行权，建议改用 `research`）；
  2. 若 `background is True`：
     - 若 `current_run_trigger() == "wakeup"`，直接拒绝（唤醒轮次禁止再派生后台子代理）；
     - 若未注入 `launch_background` / `background_port`，直接拒绝；
     - 调用 `background_port.check_subagent_launch_available()`，若达到每角色 3 个并发上限，在预审批弹出前即拒绝。

### 3.5 消息、应用协调与轨迹模式演进

- **[SystemEventMessage](../../src/virtualmate/messages/message.py)**：
  - 新增 `local_tainted: bool = False` 与 `result_urls: tuple[str, ...] = ()`（保持向后兼容默认值）。
- **[application/_tasks.py](../../src/virtualmate/application/_tasks.py)**：
  - `BackgroundTaskCoordinator` 维护 `_live_subagents: dict[str, _LiveSubagentTask]` 与统一角色活动任务计数（`_live_bashes` + `_live_subagents` + 数据库 `count_active_for_role` 共同受 `MAX_BACKGROUND_TASKS_PER_ROLE = 3` 约束）；
  - 后台子代理以独立 `asyncio.Task` 执行独立 `run_subagent`（传入 `trigger="subagent"` 独立 `TraceObserver` 与 `TraceCaptureConfig` 落盘 `traces.sqlite3`），内部禁用 `chat.stop` 关联的父停止信号，仅响应 `task_stop`、超时定时器和应用关闭信号；
  - 终态时在单事务内更新 `task_registry`（状态、`output_tail` <= 50 KiB、`output_truncated`、`error_message`、`metadata_json` 含 `profile` / `subagent_run_id` / 统计）并入队 `inbox`（`source="subagent"`、`kind="task_terminal"`、`trust=outcome.effective_content_trust`、`deliver_on_restart=False`，`payload_json` 携带完整 `local_tainted`、`taint_sources`、`result_urls`、截断至 `<= 4000` 字符的尾部/摘要结果或结构化总结与 `profile`）。
- **[application/_tool_assembly.py](../../src/virtualmate/application/_tool_assembly.py)**：
  - `task_output` / `task_stop` 暴露条件扩展为：`background_port is not None and ("host_command" in enabled_domains or is_spawn_permitted(policy) or bool(background_port.list_tasks(limit=1)))`；
  - `analyze_history_security_since_last_user`：对 `SystemEventMessage` 同时读取 `message.local_tainted` 与 `message.result_urls`（经 SSRF 预检加入 `search_urls`）；对 `ToolResultMessage` 同时兼容 `("web_search", "explore", "spawn")` 提取 `result_urls` 并识别 `untrusted` / `local_tainted`。
- **[traces/schema.py](../../src/virtualmate/traces/schema.py)**：
  - `_build_runs_table_ddl` 将 `runs.trigger` 的 `CHECK` 约束更新为 `('send', 'continue', 'retry', 'direct', 'consolidate', 'wakeup', 'subagent')`；
  - `_ensure_runs_trigger_schema` 将判定条件升级为 `"'consolidate'" in ddl_sql and "'wakeup'" in ddl_sql and "'subagent'" in ddl_sql`，在既有库上幂等表重建迁移并执行 `PRAGMA foreign_key_check`。

---

## 4. 安全、污点、预审批与 Trace 不变量

1. **三档 Profile 与防越权不变量**：
   - 任何 Profile 均无法获取 `delete_file`、`save_memory`、`archive_memory`、`spawn`、`task_output`、`task_stop`、`tool_search` 与后台 `bash`；
   - `research` 与 `scripting` 互不越界：`research` 零写/零命令，`scripting` 零联网；
   - 工作区与 `allowed_directories` 之外的 `write_file` / `edit_file` 在 `approval_gate=None` 下必被安全拒绝，不可借由子代理静默写工作区外路径。
2. **一次性预审批与不可绕过 D11 底线**：
   - `host_command_preapproved=True` 仅在 `spawn_grants_host_command(profile, parent_policy)` 经用户明确批准（或测试显式注入已预审批策略）后生效；
   - 即使 `host_command_preapproved=True`，`bash` 仍受灾难命令拦截、交互命令拦截、工作区 `cwd` 校验与禁 `background=true` 约束，且 `local_tainted=True` 仍拦截未批准的非用户直供外部网页读取。
3. **双向污点与 `local_tainted` / `result_urls` 单调不变量**：
   - **父 → 子**：同步 `spawn` 继承父运行当刻 `tainted`、`local_tainted` 与 `search_result_urls`；后台 `spawn` 在启动请求冻结启动当刻的 `initial_tainted`、`initial_local_tainted`、`initial_search_result_urls` 与父 `user_provided_urls`（绝不从 `task`/`context` 文本提取免审 URL）；
   - **子 → 父（同步与异步一致）**：子代理内部只要消费到工作区文件（含 `read_file` / `list_dir` / `glob` / `grep`）、工作区写入结果（`write_file` / `edit_file`）或 `bash` 输出，即单调置位 `observed_local_tainted=True` 与 `observed_trust >= "workspace"`；若还消费了 `web_search` / `web_fetch` 非错误输出，则 `observed_trust` 升为 `"external"` 且保留 `observed_local_tainted=True`；
   - 同步模式由 `tool_execution.py` 动态应用 `_resolve_effective_content_trust` 与 `<untrusted_content source="spawn">` 围栏；异步模式通过 `inbox` → `SystemEventEntry` → `SystemEventMessage`（携带 `trust`、`local_tainted`、`result_urls`）→ `analyze_history_security_since_last_user` 在唤醒轮次完整还原相同状态与 `<system_event>` 外部围栏。
4. **并发与防递归不变量**：
   - 单角色活动后台 `bash` 与后台 `spawn` 合计严格 `<= 3`；
   - `trigger == "wakeup"` 运行内禁止发起 `background=true` 的 `spawn`；
   - `chat.stop` 与轮间 `steer` 仅中断同步 `spawn`，绝不终止已登记的后台 `spawn`。
5. **Trace 与隐私不变量**：
   - 同步 `spawn` 的子跨度（`subagent_chat` / `subagent_execute_tool`）时间戳夹紧在父 `execute_tool:spawn` 内且 Token 一次汇总，不污染主循环 `round_count` 与 `stop_reason`；
   - 后台 `spawn` 以 `trigger="subagent"` 写入独立 `RunTrace`，仅保留脱敏关联属性（`origin_run_id` / `task_id` / `profile`），并在默认 `capture_content=False` 下确保全库零正文落盘。

---

## 5. 故障与边界场景处理矩阵

| 场景 | 处理方式与预期结果 |
| --- | --- |
| 用户点击 `chat.stop` 或发送 `steer` | 同步 `spawn`：`parent_stop` 级联置位 `child_stop`，记为 `error_type="interrupted"` 并保留部分子轨迹后中断主运行。后台 `spawn`：不受 `chat.stop` 影响继续在后台运行，仅 `task_stop`、超时或应用关闭可终止它。 |
| 后台 `spawn` 并发达到上限（含后台 `bash` 共 3 个） | 在弹出 `L3` 预审批卡前由 `check_availability` 直接拦截并返回中文提示，不弹出无效审批卡也不消耗配额。 |
| `wakeup` 唤醒轮次尝试调用 `spawn(background=true)` | `check_availability` 检测到 `current_run_trigger() == "wakeup"` 立即拒绝（`error_type="denied"`），提示改用同步模式或直接处理事件，阻断链式唤醒递归。 |
| `scripting` / `general` 子代理内部尝试写工作区外路径或污点状态抓取非用户 URL | `approval_gate=None` 立即触发 fail-closed 拒绝（`error_type="denied"`）；子代理收到拒绝原因后停止重试，收敛总结并把受限目标交还主对话请用户审批。 |
| `scripting` / `general` 子代理内部尝试 `bash(background=true)` | `bash_tool(..., background_port=None)` 与 `check_core_invariants` 双重拒绝，确保子代理内命令仅同步运行。 |
| `spawn` 同步超时（`<= 600s`）或后台超时（`<= 1800s`） | 独立 `timeout_task` 触发内部 `child_stop` 收尾：同步返回 `is_error=True, metadata["timed_out"]=True`（保留已观测污点，不误改父运行为取消）；后台状态记为 `timed_out` 并写入 `inbox` 唤醒角色汇报进度/原因。 |
| `spawn` 达到轮次上限（同步 12 / 后台 24 或 `min(configured, default)`） | `final_round_wrap_up=True` 在最后一轮剥离工具声明强制总结输出；标记 `metadata["partial"]=True`，返回或投递前统一脱敏并截断至 `<= 6000` 字符。 |
| 主运行开启 `scripting` 但全局未开启 `workspace_write` 且无有效 `host_command` | `check_availability` 在预审批前提示改用 `research` 或开启对应能力域，避免空转一轮模型请求。 |
| 应用带活动后台 `spawn` 关闭并冷启动重启 | 应用关闭阶段先取消并等待全部活动后台 `spawn` 协程与子进程退出，之后再关数据库；若进程异常崩溃后重启，冷启动对账将遗留 `ephemeral` 后台 `spawn` 静默置为 `interrupted`（不触发虚假唤醒）。 |

---

## 6. 分层验证计划

遵循 [工程协作与记录](../engineering-workflow.md#验证分层与提速约定) 分层验证机制：

1. **Slice 1 验证**：
   - 定向单测：`tests.test_subagent`、`tests.test_permission_policy`、`tests.test_tool_approval`、`tests.test_traces`、`tests.test_harness`（覆盖 3 档 Profile、一次性预审批与 `general` 组合风险提示、`host_command_preapproved` + D11 底线 + `local_tainted` 阻断、`approval_gate=None`、同步 12 轮与 `<= 600s` 超时隔离、6000 字符截断、legacy `explore` 历史兼容、嵌套 Trace）。
   - 静态与快测门禁：`uv run --locked python scripts/verify.py --fast`。
2. **Slice 2 验证**：
   - 定向单测：`tests.test_background_tasks`、`tests.test_subagent`、`tests.test_traces`、`tests.test_settings_and_assembly`（覆盖 `kind="subagent"` 登记、共享 3 并发配额、`task_output`/`task_stop`、`chat.stop` 隔离、`wakeup` 禁后台 `spawn`、`inbox` + `SystemEventMessage` 的 `local_tainted`/`result_urls` 继承、冷启动 `interrupted` 对账、`traces.sqlite3` 幂等 `'subagent'` 迁移与独立 `RunTrace`）。
   - 静态与快测门禁：`uv run --locked python scripts/verify.py --fast`。
3. **Slice 3 最终全量回归**：
   - 定向评估与桌面：`uv run --locked python -m unittest tests.test_desktop tests.test_tools_evaluation tests.test_tool_loop_evaluation`；
   - 全量门禁：`uv run --locked python scripts/verify.py`（含 `mypy` 双平台、`ruff`、`lint-imports`、AST 检查、`npm run check:fast`、全部 Python 单元测试与 Playwright Electron E2E `npm run test:desktop`）。
