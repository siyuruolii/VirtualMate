# 轮间转向、排队续接与模型轮次上限设计决策记录

Verified against: main@0a17a6f (2026-12-06)

本文记录 VirtualMate「轮间转向（Mid-run Steering）、排队续接（Follow-up Queue）与模型请求轮次上限可配化」在 Gate 1 与 Gate 2 阶段确认的产品边界、并发与因果序不变量、安全污点约束、明确排除项（Non-Goals）与垂直切片验收标准，作为 [轮间转向与排队续接架构设计](design/mid-run-steering.md) 及各实施分片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[桌面指南](desktop.md)、[后台任务、事件收件箱与自主唤醒设计决策记录](decisions-background-tasks.md)、[ADR 0006（持续角色聊天）](adr/0006-continuous-role-chat.md)、[ADR 0007（有限模型轮次与工具调用成对落库）](adr/0007-bounded-tool-loop.md)、[ADR 0010（统一只增会话记录流与双视图投影）](adr/0010-unified-conversation-entries.md) 与 [ADR 0012（后台任务注册表、事件收件箱与内部系统事件记录）](adr/0012-background-tasks-and-event-inbox.md)。

---

## 已确认产品与架构决策

### 1. 显式双模式：`steer`（轮间转向）与 `queue`（排队续接）

- **显式双模式语义分离**：在角色存在活动运行时，用户通过输入区或快捷键显式选择两种截然不同的投递语义：
  - **`steer`（轮间转向）**：用于在工具循环进行中即时纠偏或补充方向。若角色当前处于工具调用循环，系统在当前正在执行的这 1 个工具调用完成后跳过同批剩余尚未执行的工具，并立即将该转向输入送入下一轮模型请求；若角色当前已无待执行工具（纯文本流式输出），则在当前文本自然完成后立即开启下一轮响应。
  - **`queue`（排队续接）**：用于在不打断当前任务的前提下预约后续指令。排队消息静默等待当前运行（或记忆整理）完整结束并落定终态后，再按顺序独立发起下一轮对话。
- **单轮合批与先进先出规则**：
  - **`steer` 单轮合批**：同一消费窗口内若累积多条待处理 `steer` 消息，将**合并为同一轮次**一起注入模型上下文（按提交先后顺序连续落盘为 `UserMessage`），避免多条纠偏碎裂成多次冗余转向。
  - **`queue` 严格 FIFO 单条消费**：多条 `queue` 消息严格按**先进先出（FIFO）每次仅消费队首 1 条**发起独立运行，待该轮彻底结束后再推进下一条，保证每条排队任务拥有完整的请求—响应边界。

### 2. 纯内存瞬态队列与无早期落库

- **单角色纯内存队列（上限 `10` 条）**：待发送的 `steer` / `queue` 项在消费前仅存于应用层 `Chat`（[chat.py](../src/virtualmate/application/chat.py)）按 `role_id` 隔离的内存队列中，每个角色最多保留 **`10` 条**待发条目（超限时 fail-closed 拒绝入队）。
- **零 `inbox` 写入与零提前写 `conversation_entries`**：待发用户输入**绝不**写入 SQLite `inbox` 表（`inbox` 专用于后台任务与异步外部通知的 `SystemEventEntry`），也**绝不**在真正被模型轮次消费前提前写入 `conversation_entries`。
- **跨重启瞬态（Ephemeral）**：应用退出或重启时，内存中尚未被消费的 `steer` / `queue` 条目自然丢弃，不在冷启动后自动重放未发出的草稿指令，避免过时操作在重启后误触发工具执行。

### 3. 因果持久化顺序与两阶段转向探测

- **严格因果顺序不变量**：任何在运行途中被消费的 `steer` 消息，其在 `conversation_entries` 中的 `position` 必须**严格大于**上一模型轮次的 `AssistantMessage` 及整批配对 `ToolResultMessage`（含被跳过工具的 `interrupted` 占位结果），严禁在工具结果批提交前提前插入 `UserMessage`。
- **两阶段循环接缝（`has_steering` + `consume_steering`）**：
  - **阶段一（工具循环内只读探测 `has_steering()`）**：在 [loop.py](../src/virtualmate/agent/loop.py) 串行执行工具批次时，当前工具执行完毕并准备启动下一个工具前调用只读探针 `has_steering()`；一旦返回 `True`，同批剩余未执行的工具不再调用 `execute_tool`，而是按顺序生成配对的 `ToolResultMessage`（`error_type="interrupted"`、`metadata={"error_type": "interrupted", "steered": True}`），保证调用与结果成对完整。
  - **阶段二（`TurnEndEvent` 落盘后消费 `consume_steering()`）**：仅在工具分支发出 `TurnEndEvent`（此时 [\_turn\_runner.py](../src/virtualmate/application/_turn_runner.py) 已完成 `[AssistantMessage, *tool_results]` 的原子批写库与通知）且运行未处于 `cancelled`/`error` 状态之后，才调用 `consume_steering()` 原子认领全部 `steer` 项并顺序落盘为 `UserMessage`（若上批写库已失败或已收到停止信号则跳过消费）。

### 4. 纯文本流式输出不强行掐断

- **纯文本生成自然收尾**：当模型当前轮次仅流式生成纯文本而未发起任何 `ToolCallContent` 时，即使期间收到 `steer` 入队，**也不强行中断**底层的模型流或发信号中止生成；待该段文本响应自然完成、`MessageEndEvent` / `TurnEndEvent` 落盘后，外层调度器（`_drain_next`）立即优先排空待处理的 `steer` 消息并开启下一轮模型调用。

### 5. 挂起审批（`ApprovalCard`）联动策略

- **`steer` 自动拒绝挂起审批**：当角色当前存在挂起中的工具审批请求（`ApprovalCard`）时：
  - 若用户通过 `steer` 模式入队消息，或将已有待发条目从 `queue` 切换为 `steer`，系统立即以固定拒绝理由 **`"用户已发送转向消息"`** 自动拒绝当前挂起审批。当前被拒工具生成受控拒绝结果并结束本步，随后的工具调用由 `has_steering()` 跳过，待本轮批提交后立即消费转向消息进入下一轮。
- **`queue` 不触碰挂起审批**：入队 `queue` 模式消息或将条目从 `steer` 切换为 `queue` 时，**完全保留**当前挂起的 `ApprovalCard` 等待用户正常批准或拒绝。

### 6. 停止（`cancelled`）或异常（`error`）后的暂停与恢复控制

- **中止/出错自动暂停队列而不丢弃条目**：当活动运行以 `status="cancelled"`（用户点击停止）或 `status="error"` 结束时，若该角色内存中仍有未消费的 `steer` / `queue` 条目，系统将队列置为 **`paused = True`（已暂停）**，完整保留队列中的所有条目及模式，绝不自动清空、也绝不在失败或手动停止后擅自自动续发。
- **暂停期间的完整人工控制**：队列处于 `paused` 状态期间，用户仍可执行：
  - **显式恢复（`立即发送`）**：解除暂停并立即按统一排水优先级触发下一轮执行；
  - **模式切换与行内编辑**：在 `steer` 与 `queue` 间切换单条模式（切换到 `steer` 同样遵循审批联动规则）、修改待发文本、或撤回单条；
  - **显式清空**：一键移除全部待发条目并将 `paused` 状态复位为 `False`。

### 7. 记忆整理（`external_runs`）并发边界

- **允许 `queue`，拒绝 `steer`**：当角色正在执行独立记忆整理（登记于 `Chat.external_runs`）时，允许用户以 `queue` 模式入队后续对话消息，待整理完成释放锁后由统一排水调度自动发起聊天运行；但在此期间显式拒绝 `steer` 模式请求（因记忆整理并非交互式工具循环，不存在轮间转向边界）。

### 8. v1 运行中仅支持纯文本输入

- **运行中禁用图片附件**：在角色存在活动运行期间，通过 `steer` 或 `queue` 入队的消息在 v1 仅接受非空纯文本。前端输入区在运行中禁用图片选择、拖拽与粘贴附图并展示明确提示；桌面协议校验层面 `chat.enqueue` 也不接受图片载荷（空文本直接拒绝）。

### 9. 模型请求轮次上限（Option A）与循环熔断复位

- **可配置的全局请求轮次上限（Option A）**：
  - 在 [settings.py](../src/virtualmate/settings/settings.py) 的 `GlobalCapabilitySettings` 新增 `max_model_requests: Annotated[int, Field(ge=1, le=1000)] | None = None`，默认值为 **`None`**（即交互式聊天运行 `send` / `continue` / `retry` **不设固定轮次硬上限**，依靠双保险循环熔断 `loop_guard` 与用户主动停止控制边界）。
  - **零 SQLite 架构版本升级**：`max_model_requests` 直接随 `GlobalCapabilitySettings` 序列化进现有 `app_settings` 表的 JSON `payload`，保持 `SCHEMA_VERSION = 9` 不变。
  - **自主唤醒与只读子代理安全网**：由后台任务/事件收件箱发起的自主唤醒运行（`trigger="wakeup"`）强制施加 **`min(configured, 24)`**（未配置上限时为 `24` 轮）的安全网，防止无人值守自主唤醒无限消耗配额；只读子代理（`explore`）保持 **`SUBAGENT_MAX_MODEL_REQUESTS = 6`** 不变。
- **转向复位 `loop_guard` 与显式预算顺延**：
  - 成功消费 `steer` 消息开启新一轮时：清除 `wrap_up_only` 与 `finalize_reason`，并调用 `RunSecurityState.reset_loop_guard()` 清零 `last_call_signature`、`consecutive_repeats` 与 `consecutive_failures`；同时**严格保持 `tainted`、`local_tainted`、`taint_sources` 与 `search_result_urls` 单调不降级**，并将用户转向文本中的 URL 提取合并至 `RunPermissionPolicy.user_provided_urls`。
  - 当该次运行配置了显式轮次上限（`round_limit is not None`）且剩余轮次不足 `4` 轮时，动态将本轮运行上限顺延至至少保留 **`4` 轮**可用预算，但受 **`max(initial_limit * 2, 16)`** 封顶约束，避免用户转向后在次轮立即撞到原先的剩余配额而无法回应。

---

## 明确排除项（Non-Goals）

- 不将尚未消费的 `steer` / `queue` 消息持久化到 SQLite（应用重启后自然清空，不纳入 `virtualmate-v9.sqlite3`）。
- 不升级 SQLite `SCHEMA_VERSION`（维持 `v9`，不新增数据库表或变更 `conversation_entries` 约束）。
- 不在 v1 支持于活动运行期间通过 `steer` / `queue` 携带图片附件或编辑已落盘历史消息。
- 不在模型仅输出纯文本流（无工具调用）时通过底层信号强行打断或丢弃正在生成的文本流。
- 不支持在记忆整理（`external_runs`）或只读子代理（`explore`）内部执行轮间 `steer` 干预。
- 不使用 `SystemEventEntry` 或伪造内部系统消息承载用户转向/排队输入（消费后均作为标准 `UserMessage` 进入 `conversation_entries`）。

---

## 分片验收标准

### Slice 1：Agent 循环接缝、循环熔断复位与可配模型轮次上限

1. [settings.py](../src/virtualmate/settings/settings.py) 的 `GlobalCapabilitySettings` 新增 `max_model_requests: Annotated[int, Field(ge=1, le=1000)] | None = None`。
2. [permission/models.py](../src/virtualmate/agent/permission/models.py) 新增 `RunSecurityState.reset_loop_guard()`，复位循环/失败计数并严格保留全部单调污点与搜索白名单状态。
3. [loop.py](../src/virtualmate/agent/loop.py) 与 [harness.py](../src/virtualmate/agent/harness.py) 支持 `max_model_requests: int | None = None`、`has_steering` 与 `consume_steering`，实现 `_steered_tool_result`（`error_type="interrupted"`、`metadata["steered"]=True`）、`TurnEndEvent` 后置消费、URL 白名单合并、`loop_guard` 复位与显式上限顺延，保持 [subagent.py](../src/virtualmate/agent/subagent.py) `SUBAGENT_MAX_MODEL_REQUESTS = 6` 不变，并通过新增 `tests/test_mid_run_steering.py` 与 `verify.py --fast`。

### Slice 2：应用层队列调度、排水优先级、审批联动与桌面 IPC

1. 在 [chat.py](../src/virtualmate/application/chat.py) 与 [\_turn\_runner.py](../src/virtualmate/application/_turn_runner.py) 实现单角色纯内存待发队列（上限 `10` 条）、因果持久化回调、统一 `_drain_next(role_id)` 优先级（`steer` 合批 > `queue` FIFO 1 条 > `inbox` 唤醒，用户轮次同事务吸收 `inbox`）、`steer` 自动拒绝挂起 `ApprovalCard`（`"用户已发送转向消息"`）、`cancelled`/`error` 暂停与恢复语义、`external_runs` 下 `queue` 允许/`steer` 拒绝，以及 `trigger="wakeup"` 的 `min(configured, 24)` 上限。
2. 扩展 [protocol.py](../src/virtualmate/desktop/protocol.py)、[\_\_main\_\_.py](../src/virtualmate/desktop/__main__.py) 与 [main.cjs](../src/desktop/main.cjs) 白名单，接入 `chat.enqueue`、`chat.pending_update`、`chat.pending_remove`、`chat.pending_resume`、`settings.update` 扩展字段，并在 `ChatHistory` / `ChatUpdate` 暴露 `pending_inputs`。

### Slice 3：React 界面交互、快捷键、全局设置与端到端收口

1. 在 `src/renderer/` 实现 `PendingInputsBar` 组件（模式徽章、行内编辑、模式切换、单条撤回、暂停态「立即发送」与「清空」）、`ChatPanel` 快捷键（运行中 `Enter` 排队 / `Ctrl/Cmd+Enter` 转向、禁用运行中附图并提示）及 `SettingsPanel` 全局模型轮次上限配置项。
2. 补充 Playwright Electron E2E 测试覆盖转向跳过剩余工具、FIFO 排队、审批自动拒绝、停止暂停与恢复及设置持久化，并同步更新 [首版架构](architecture.md) 与 [桌面指南](desktop.md)。
