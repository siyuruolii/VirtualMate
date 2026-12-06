# 通用子代理工具（`spawn`）设计决策记录

Verified against: `main@affd9e2` (2026-12-06)

本文记录通用子代理工具 `spawn` 在 Gate 1 需求与边界对齐阶段确认的产品定位、能力分级、一次性启动预审批、显式同步/后台双模式、预算上限、防递归边界、轨迹隐私契约、明确排除项（Non-Goals）与三切片验收标准，作为 [通用子代理工具（spawn）架构设计](design/spawn.md) 及后续实施分片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[工程协作与记录](engineering-workflow.md)、[角色权限去标签化与 V1 只读子代理决策记录](decisions-subagent.md)、[V1 只读子代理架构设计](design/subagent.md)、[后台任务、事件收件箱与自主唤醒设计决策记录](decisions-background-tasks.md)、[后台任务、事件收件箱与自主唤醒架构设计](design/background-tasks.md)、[ADR 0003（Agent 运行与业务数据分离）](adr/0003-agent-runtime-boundary.md)、[ADR 0007（有限模型轮次与成对落库）](adr/0007-bounded-tool-loop.md)、[ADR 0008（单次执行的宿主命令工具）](adr/0008-host-command-tool.md)、[ADR 0009（本地运行轨迹与零正文隐私）](adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0010（统一只增会话记录流与双视图投影）](adr/0010-unified-conversation-entries.md) 与 [ADR 0012（后台任务注册表、事件收件箱与内部系统事件记录）](adr/0012-background-tasks-and-event-inbox.md)。

---

## 已确认产品与边界决策

### 1. 工具演进：`spawn` 完全取代 `explore`（保留历史重放兼容）

- **单工具取代**：使用通用子代理工具 `spawn`（`SPAWN_TOOL = "spawn"`）完全取代 V1 只读子代理工具 `explore`；删除 `explore` 工具定义与暴露入口，主对话不再同时存在两枚子代理工具。
- **历史兼容不断档**：既有聊天数据库中已落盘的 `explore` 历史 `ToolCallContent` / `ToolResultMessage` 保持可读取与安全状态重放兼容——`analyze_history_security_since_last_user` 等历史安全分析继续识别 `"explore"` 与 `"spawn"` 的 `untrusted` / `local_tainted` / `result_urls` 元数据，确保旧对话在「继续（`continue`）」时污点与搜索结果白名单不失效。

### 2. 三档 Profile 分级能力矩阵

`spawn` 通过 `profile` 参数（默认值 `"research"`，遵循最小权限原则）显式声明本次子代理的能力边界，所有 Profile 的实际可用工具均严格取自「当前父运行冻结有效能力域 ∩ Profile 允许工具集」，且一律禁用 `delete_file`、记忆写入工具（`save_memory` / `archive_memory`）、`spawn` 自身、`task_output` / `task_stop`、`tool_search` 与后台 `bash`：

| Profile | 定位 | 允许的能力域子集 | 允许的内置叶工具（与父有效域取交集） | 禁用工具与硬约束 | 是否触发启动预审批 |
| --- | --- | --- | --- | --- | --- |
| **`research`**（默认） | 上下文隔离调研与跨源查证 | `core`、`memory`、`workspace_read`、`web` | `get_local_time`、`search_memories`、`search_history`、`list_dir`、`glob`、`read_file`、`grep`、`web_search`、`web_fetch` | 禁用所有工作区写/删工具与 `bash` | **否**（免启动预审批） |
| **`scripting`** | 工作区脚本编写、文件批改与本地命令执行 | `core`、`memory`、`workspace_read`、`workspace_write`、`host_command` | `get_local_time`、`search_memories`、`search_history`、`list_dir`、`glob`、`read_file`、`grep`、`write_file`、`edit_file`、**同步 `bash`**（`background_port=None`） | **禁用 `web` 域**（阻断联网外泄面）；**禁用 `delete_file`**；若父运行未启用 `workspace_write` 且未启用有效 `host_command` 则预检拒绝 | 当实际授予 `bash` 时触发 **L3 一次性启动预审批** |
| **`general`** | 兼顾资料检索与工作区修改/命令执行 | `core`、`memory`、`workspace_read`、`workspace_write`、`web`、`host_command` | `research` ∪ `scripting`（`write_file` / `edit_file` + 同步 `bash` + 联网/工作区只读 + 只读记忆/时间） | **禁用 `delete_file`**；同步 `bash` 不可转后台 | 当实际授予 `bash` 时触发 **L3 一次性启动预审批（附命令 + 联网组合风险警示）** |

### 3. 一次性启动预审批与子代理零嵌套交互审批

- **子代理内部零嵌套人工审批（`approval_gate=None`）**：
  - 子代理运行循环固定传 `approval_gate=None`，绝不在子代理执行过程中挂起弹出交互审批卡片。
  - 若子代理内部某次工具调用按策略判定为 `RequireApproval`（例如在污点状态下试图抓取非本轮用户原文提供 URL 且未获搜索白名单放行的网页、试图在 `local_tainted=True` 时执行 `web_search`、或在工作区与全局 `allowed_directories` 之外执行 `write_file` / `edit_file`），`tool_execution` 立即按安全默认拒绝（`error_type="denied"`）并将原因回送子代理，由其收敛总结并将受限目标汇报给主对话处理。
- **授予 `bash` 时触发一次性启动预审批**：
  - 当且仅当 `profile in ("scripting", "general")` 且父策略启用 `host_command` 且 `workspace_root is not None`（即子代理将实际获得 `bash` 工具）时，在启动子代理前向主对话触发一次 **`L3`（`domain="host_command"`）启动预审批**；
  - 审批详情清晰展示 `profile`、运行模式（同步或后台异步）、`task`、工作区目录、授予能力清单与超时设置；
  - **`general` 组合风险提示**：当 `profile == "general"` 且授予 `bash` 时，审批卡显式附带**命令 + 联网组合风险提示**（明确提示该子代理同时具备本机命令执行与外部网页访问能力，存在间接提示词注入导致本地数据外泄的组合风险）；若父运行已经处于 `tainted` / `local_tainted` 状态，同步叠加展示污点来源警示；
  - **预审批生效范围与不可绕过底线**：用户批准启动后，子代理运行策略携带 `host_command_preapproved=True`，仅免除子代理内部同步 `bash` 的 `requires_approval_always=True` 逐条弹窗；**D11 全部核心硬底线保持不可绕过**（包括灾难命令、交互式命令、工作区外 `cwd`、敏感凭据路径、`web_fetch` SSRF 与污点非白名单 URL 阻断、子代理内部禁止 `bash(background=true)`、工作区+白名单外写拦截等）；
  - **`local_tainted` 外泄防线不放松**：只要运行或子代理已接触本地工作区/命令输出（`local_tainted=True`），`web_search` 仍需审批（在 `approval_gate=None` 下被安全拒绝），`web_fetch` 对非本轮用户原文提供 URL 的外部抓取依然严格拦截，绝不因预审批而放宽外部请求外泄闸门。

### 4. 显式双模式（`background: bool = False`）与后台任务生命周期

- **显式双模式，严禁静默升级**：
  - `spawn` 沿用单一工具名与显式布尔参数 `background: bool = False`（与 `bash` 保持一致，见 [ADR 0012](adr/0012-background-tasks-and-event-inbox.md)）；
  - **绝不**在同步 `spawn` 超时后静默转入后台运行；同步超时直接返回受控超时错误或部分已收集信息由主模型决策。
- **同步模式（`background=False`）**：
  - 在当前主模型轮次内阻塞执行并直接返回 `ToolResult`；
  - 内部对话零落盘至 `conversation_entries`，仅在主对话按 [ADR 0007](adr/0007-bounded-tool-loop.md) 成对落盘 `ToolCallContent` + `ToolResultMessage`；
  - 当主对话收到 `chat.stop` 或轮间转向（`steer`）中断信号时，即时级联终止同步子代理。
- **后台异步模式（`background=True`）**：
  - **任务注册与共享配额**：登记到 `task_registry`，固定 `kind="subagent"`、`recovery_policy="ephemeral"`；与后台 `bash` **共享每角色最多 `3` 个活动后台任务配额**（`MAX_BACKGROUND_TASKS_PER_ROLE = 3`），在触发任何启动预审批前通过 `check_availability` 预检并发上限与环境可用性；
  - **立即返回句柄**：启动成功即向主轮次返回包含 `task_id`、`status`、`profile`、超时上限与 `task_output` / `task_stop` 指引的紧凑摘要，不阻塞主对话；
  - **观测、止损与 `chat.stop` 隔离**：运行期间主角色可通过 `task_output` 观测最新进度与尾部输出、通过 `task_stop` 取消正在执行的后台子代理（均角色隔离且免二次审批）；点击主聊天 `chat.stop` **仅中断主运行或同步子代理，绝不杀死已启动的后台子代理**；
  - **终态投递与动态污点/URL 继承**：后台子代理结束（`succeeded` / `failed` / `timed_out` / `cancelled`）后，在单事务内更新 `task_registry`（`output_tail` / 终态 / 错误信息）并向 `inbox` 入队 `task_terminal` 事件（`deliver_on_restart=False`，基于 `(role_id, dedupe_key)` 幂等防重）；事件负载携带子代理运行期间观测到的最高 `content_trust`、`local_tainted`、`taint_sources` 与安全搜索获得的 `result_urls`，在后续 `wakeup` 轮次被认领并写入 `SystemEventEntry` → `SystemEventMessage` 后，自动恢复对应的污点状态与 `local_tainted` 隔离，并将 `result_urls` 纳入唤醒运行搜索结果白名单（但仍服从 `local_tainted` 阻断规则）；
  - **关闭与冷启动对账**：应用退出与角色删除前必须先取消并等待全部活动后台子代理结束再关库/删目录；冷启动时自动将遗留未结束的 `ephemeral` 后台子代理静默收敛为 `interrupted`（不向 `inbox` 入队虚假事件），并将 `deliver_on_restart=0` 的遗留事件标为 `expired`。

### 5. 预算上限、强行收尾与确定性截断

- **轮次预算与全局配置收敛**：
  - 同步模式默认上限：**`12` 轮**模型请求（`SPAWN_SYNC_MAX_MODEL_REQUESTS = 12`）；
  - 后台模式默认上限：**`24` 轮**模型请求（`SPAWN_BACKGROUND_MAX_MODEL_REQUESTS = 24`）；
  - 当应用全局配置了 `GlobalCapabilitySettings.max_model_requests`（非 `None`）时，子代理轮次上限取 **`min(configured, default)`**（即用户下调全局上限时子代理同步收紧，用户调高或未设时仍受 12 / 24 保护上限封顶）。
- **最后 1 轮强制综合收尾（`final_round_wrap_up=True`）**：
  - 同步与后台子代理均开启 `final_round_wrap_up=True`：到达最后一轮时自动剥离全部工具声明，促使子代理基于前序轮次已获取的证据收敛输出最终结论；不启用 `Pre-Compaction Flush` 与 L2 摘要压缩（`compactor=None`）。
- **超时上限**：
  - 同步模式：`timeout` 可选，若提供须满足 `0 < timeout <= 600` 秒（`SPAWN_SYNC_MAX_TIMEOUT_SECONDS = 600.0`），超时后停止子代理并以受控超时结果收敛；
  - 后台模式：`timeout` 默认且最大为 **`1800` 秒**（`SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS = 1800.0`），若提供须满足 `0 < timeout <= 1800` 秒；
  - 同步模式传入 `timeout > 600` 直接在 Schema 校验阶段拒绝（`invalid_args`）。
- **输出长度硬上限**：
  - 单次 `spawn` 返回正文（含后台任务交付到收件箱的结论正文）在脱敏后确定性截断至 **`<= 6000` 字符**（`SUBAGENT_MAX_OUTPUT_CHARS = 6000`），避免冗长子代理回报反灌主上下文。

### 6. 自动暴露条件与控制工具联动

- **暴露条件（不新增设置开关与能力域枚举）**：
  - 不在 `CapabilityDomain` 新增子代理域，也不在设置页/角色卡新增子代理开关；
  - 当且仅当父运行有效能力域启用了 `workspace_read`、`workspace_write`、`web`、`host_command` **任意一项**（其中若仅启用 `host_command`，须同时存在有效 `workspace_root`）时，自动装配并暴露 `spawn`；纯聊天（仅 `core` + `memory`）不暴露 `spawn`；
  - `spawn` 固定排布在规范工具列表末尾独立槽位（位于全部内置域之后），确保开关外读/写/命令域时不击穿 `core + memory` 前序工具定义的 Prompt Cache 前缀。
- **`task_output` / `task_stop` 联动暴露**：
  - 只要 `spawn` 可用（且运行时注入了 `background_port`），即使应用未开启 `host_command` 域，也同步向主对话暴露 `task_output` 与 `task_stop`（与 `host_command` 启用或当前角色存在历史/活动后台任务并列），保证模型启动后台 `research` / `scripting` 子代理后始终具备查看与止损手段。

### 7. 防递归与子代理内工具隔离硬边界

- **唤醒轮次禁止后台 `spawn`**：在自主事件唤醒（`trigger == "wakeup"`）运行中，严禁调用 `background=true` 的 `spawn`（在 `check_availability` 预检中明确拒绝），防止“后台子代理完成 → 唤醒 → 再派后台子代理”的无界后台链式雪崩；唤醒轮次内允许调用同步 `spawn`（`background=false`）在有限轮次内辅助消化事件。
- **子代理内部防递归与工具隔离**：
  - 子代理工具集严禁包含 `spawn`（杜绝子代理再派生子代理）；
  - 严禁包含 `delete_file`、`save_memory`、`archive_memory`、`task_output`、`task_stop`、`tool_search`；
  - `scripting` / `general` 内部装配的 `bash` 固定剥离后台端口（`background_port=None`），并在策略硬底线（`check_core_invariants`）兜底拒绝 `host_command_preapproved=True` 下传入 `bash(background=true)` 的任何调用。

### 8. 运行轨迹（Trace）与零正文隐私契约

- **同步模式嵌套轨迹**：沿用 `subagent_chat` 与 `subagent_execute_tool` 子跨度挂载于父 `execute_tool:spawn` 跨度之下，`SubagentRecorded` 携带 `tool_name="spawn"` 与 `profile`，Token 一次性汇总入父 `RunTrace`（零重复计数），子代理局部异常不劫持父运行 `stop_reason`。
- **后台异步模式独立轨迹**：每次后台子代理执行均以独立 `run_id` 记录一条顶层 `RunTrace`，采用专属触发来源 **`trigger="subagent"`**（对 `traces.sqlite3` 执行幂等 `runs` 表重建迁移以纳入 `'subagent'`，保持 `TRACE_SCHEMA_VERSION = 1`）；在 `attributes` 中记录脱敏后的关联元数据（`origin_run_id`、`task_id`、`profile`），其生命周期与主运行、唤醒运行解耦，各自独立计费与归因。
- **零正文隐私不变**：无论同步或异步子代理，均严格遵循默认 `capture_content=False` 零正文隐私契约（`payload=None`，不记录用户/角色/工具原始正文），全部进度预览、摘要与错误信息均先经 `scrub_text` 凭据脱敏。

---

## 明确排除项（Non-Goals）

- 不支持子代理内部挂起弹出嵌套交互式人工审批卡片（`approval_gate=None` 固定）。
- 不允许任何 Profile 的子代理获得 `delete_file`、记忆写入（`save_memory` / `archive_memory`）、递归 `spawn`、`task_output` / `task_stop` 或子代理内后台 `bash`。
- 不允许同步 `spawn` 在超时后静默自动升级为后台任务。
- 不支持后台 `spawn` 跨应用重启断点续传（固定 `recovery_policy="ephemeral"`，冷启动统一静默收敛为 `interrupted`）。
- 不新增独立 Subagent 模型选择界面、Subagent 开关或跨角色相互委派（Role-to-Role）。
- 不升级 `traces.sqlite3` 的 `TRACE_SCHEMA_VERSION`（维持 `1`）与默认 `capture_content=False` 隐私契约，也不破坏业务库 `virtualmate-v9.sqlite3` 的 `SCHEMA_VERSION = 9`。

---

## 验收标准（3 个垂直切片）

### Slice 1：决策/设计文档、`spawn` 权限与预审批内核及同步多 Profile 子代理

1. **文档与领域术语完备**：`docs/decisions-spawn.md`、`docs/design/spawn.md` 与 `GLOSSARY.md` 完整落地并精确对齐 Gate 1 决议，`verify_doc_links` 零断裂链接。
2. **叶工具与权限预审批内核**：`explore.py` 被 `spawn.py` 取代；`RunPermissionPolicy.host_command_preapproved` 就绪；`is_spawn_permitted` 在 4 域任一有效时暴露 `spawn` 并保持规范工具序末尾稳定槽位；`scripting` / `general` 授予 `bash` 时触发 `L3` 一次性启动预审批且 `general` 附带命令+联网组合风险警告；子代理内 `bash` 免逐条 `requires_approval_always` 但仍严格执行 D11 硬底线（含防御性拒绝 `bash(background=true)`）与 `local_tainted` 联网拦截。
3. **同步多 Profile 与兼容性**：`research` / `scripting` / `general` 工具集严格隔离（无 `delete_file`/记忆写/递归 `spawn`/后台 `bash`），同步默认 12 轮（`min(configured, 12)`）+ 最后一轮强制收尾 + `<= 600s` 超时控制 + `<= 6000` 字符截断；旧历史 `explore` 记录安全重放兼容；同步嵌套 `Trace`（`execute_tool:spawn`）校验通过；`scripts/verify.py --fast` 全绿。

### Slice 2：后台异步 `spawn`、`BackgroundTaskCoordinator` 泛化、`inbox` 唤醒与独立 `subagent` Trace

1. **后台任务生命周期与共享配额**：`spawn(background=true)` 通过 `BackgroundTaskPort` 启动 `kind="subagent"`、`recovery_policy="ephemeral"` 后台任务，与后台 `bash` 共享每角色 3 并发上限并在审批前预检；`wakeup` 轮次严格禁止 `background=true` `spawn`；默认/最大 `1800s` 超时与 `min(configured, 24)` 轮次上限生效。
2. **控制隔离、取消与冷启动**：`task_output` / `task_stop` 支持查询与止损后台 `spawn`（当 `spawn` 可用时自动暴露）；`chat.stop` 仅取消同步 `spawn` 而不杀死后台 `spawn`；应用退出前等待全部后台 `spawn` 回收；冷启动将遗留 `ephemeral` 后台 `spawn` 静默收敛为 `interrupted`。
3. **`inbox` 唤醒、动态污点/URL 继承与独立 Trace**：后台 `spawn` 终态单事务入队 `inbox` 并调度 `wakeup`，经 `SystemEventMessage`（含 `local_tainted` 与 `result_urls`）将动态最高可信度、本地污点隔离与安全搜索结果 URL 准确传递至唤醒轮次；`traces.sqlite3` 幂等迁移支持 `trigger="subagent"` 并记录独立 `RunTrace`（保持 `capture_content=False` 零正文）；`scripts/verify.py --fast` 全绿。

### Slice 3：React UI 适配、评估套件迁移、桌面 E2E 回归与架构文档收口

1. **前端与桌面联调**：React 审批卡（`ApprovalCard`）与任务面板（`TasksPanel`）完整支持 `spawn` 启动预审批详情（含 `profile`、模式、能力清单与 `general` 组合风险/污点警告）及 `kind="subagent"` 后台任务展示、进度与停止交互；桌面端实时流与 `explore` → `spawn` 文案/图标/测试全部同步。
2. **评估套件与架构文档收口**：`src/virtualmate/evaluation/` 及相关回归/能力评估套件完成 `explore` → `spawn` 迁移并保持旧历史评估兼容；[首版架构](architecture.md) 等现行文档同步反映 `spawn` 布局与职责。
3. **全量门禁与桌面 E2E**：`uv run --locked python scripts/verify.py`（含 `mypy --strict` 双平台、`ruff`、`lint-imports`、AST 检查、全量 Python 单元测试/评估与 Playwright Electron E2E `npm run test:desktop`）全部通过。
