# 轮间转向、排队续接与模型轮次上限架构设计

Verified against: main@0a17a6f (2026-12-06)

上游产品决策、安全边界与分片验收标准见 [轮间转向、排队续接与模型轮次上限设计决策记录](../decisions-mid-run-steering.md)、[领域术语](../../GLOSSARY.md)、[首版架构](../architecture.md)、[桌面指南](../desktop.md)、[后台任务、事件收件箱与自主唤醒架构设计](background-tasks.md)、[ADR 0006（持续角色聊天）](../adr/0006-continuous-role-chat.md)、[ADR 0007（有限模型轮次与工具调用成对落库）](../adr/0007-bounded-tool-loop.md)、[ADR 0010（统一只增会话记录流与双视图投影）](../adr/0010-unified-conversation-entries.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 整体分层与零库变更原则

本设计严格遵守仓库 `import-linter` 分层边界与模型/持久化分离规范，**不新增 SQLite 表、不变更 `SCHEMA_VERSION = 9`**：

```text
src/renderer/ (ChatPanel.tsx, PendingInputsBar.tsx, SettingsPanel.tsx, state.ts, api.ts)
  └─▶ src/desktop/main.cjs (IPC methods allowlist)
        └─▶ virtualmate.desktop (protocol.py, __main__.py)
              └─▶ virtualmate.application (chat.py, _turn_runner.py, settings.py)
                    ├─▶ virtualmate.agent (harness.py, loop.py, permission/models.py)
                    │     └─▶ virtualmate.messages (UserMessage, ToolResultMessage)
                    └─▶ virtualmate.settings (GlobalCapabilitySettings -> app_settings JSON)
```

1. **配置层（[settings.py](../../src/virtualmate/settings/settings.py)）**：`GlobalCapabilitySettings` 新增可选字段 `max_model_requests: Annotated[int, Field(ge=1, le=1000)] | None = None`，继续由 `AppSettings` 序列化进既有 `app_settings` 单行 JSON `payload`，零 DDL 改动。
2. **Agent 运行时（[loop.py](../../src/virtualmate/agent/loop.py)、[harness.py](../../src/virtualmate/agent/harness.py)、[permission/models.py](../../src/virtualmate/agent/permission/models.py)）**：保持零持久化和零 `application` 依赖，仅通过窄回调 `has_steering` 与 `consume_steering` 与应用层交互。
3. **应用编排层（[chat.py](../../src/virtualmate/application/chat.py)、[\_turn\_runner.py](../../src/virtualmate/application/_turn_runner.py)）**：持有单角色纯内存待发队列（上限 `10` 条）与暂停状态，负责因果顺序写库、统一排水调度、审批联动与实时通知。
4. **桌面协议与渲染层（[protocol.py](../../src/virtualmate/desktop/protocol.py)、[\_\_main\_\_.py](../../src/virtualmate/desktop/__main__.py)、[main.cjs](../../src/desktop/main.cjs)、`src/renderer/`）**：暴露受严格 Pydantic 校验的队列控制 IPC 方法并驱动前端条件状态栏、输入区快捷键与全局设置面板。

---

## 2. 核心数据模型与状态归属

### 2.1 数据模型定义

1. **全局轮次上限配置（[settings.py](../../src/virtualmate/settings/settings.py)）**：
   - `GlobalCapabilitySettings.max_model_requests: Annotated[int, Field(ge=1, le=1000)] | None = None`
   - 语义：`None` 表示交互式对话不设固定模型请求轮次上限；整数 `1..1000` 表示显式轮次上限。
2. **待发输入队列模型（[chat.py](../../src/virtualmate/application/chat.py) / [application/\_\_init\_\_.py](../../src/virtualmate/application/__init__.py)）**：
   - `PendingInputMode = Literal["steer", "queue"]`
   - `PendingInputView`（冻结 Pydantic 模型）：
     - `id: str` — 队列条目唯一标识；
     - `role_id: str` — 所属角色标识；
     - `text: str` — 非空待发送纯文本内容；
     - `mode: PendingInputMode` — `"steer"` 或 `"queue"`；
     - `created_at: str` — 入队 UTC ISO-8601 时间戳。
   - `PendingInputsState`（冻结 Pydantic 模型）：
     - `items: list[PendingInputView] = Field(default_factory=list)` — 按入队先后排列的待发条目；
     - `paused: bool = False` — 队列是否因 `cancelled`/`error` 而处于暂停状态。
   - `EnqueueInputResult`（冻结 Pydantic 模型）：
     - `disposition: Literal["started", "queued"]`（或等价触发结果语义：空闲未暂停时立即启动运行返回 `run_id`，忙碌或暂停时入队返回 `None`）；
     - `run_id: str | None = None` — 立即触发新轮次时的运行标识；
     - `pending_inputs: PendingInputsState` — 操作后该角色最新的待发队列快照。
3. **历史与实时推送扩展**：
   - `ChatHistory.pending_inputs: PendingInputsState = Field(default_factory=PendingInputsState)` — 供切回角色或前端重载时一次同步队列与暂停状态；
   - `ChatUpdate.pending_inputs: PendingInputsState | None = None` — 每次入队、编辑、切换模式、撤回、暂停、恢复或消费出队时推送增量快照。

### 2.2 状态归属表

| 状态维度 | 权威归属组件 | 持久化介质 | 生命周期与一致性职责 |
| --- | --- | --- | --- |
| 待消费 `steer` / `queue` 队列与 `paused` 标记 | `Chat`（[chat.py](../../src/virtualmate/application/chat.py)） | 纯内存（按 `role_id` 隔离，上限 `10` 条） | 不写 `inbox` 与 `conversation_entries`；应用重启自然清空；角色删除或 `close()` 时清理 |
| 已消费用户输入消息 | `Conversations`（[conversations/repository.py](../../src/virtualmate/conversations/repository.py)） | `conversation_entries`（`kind = 'message'`） | 严格在先序轮次 `AssistantMessage` + `ToolResultMessage` 批落盘**之后**顺序写入，生成标准 `UserMessage` |
| 单轮安全状态与循环熔断计数 | `run_agent_loop` / `RunSecurityState`（[permission/models.py](../../src/virtualmate/agent/permission/models.py)） | 纯内存单次运行态 | `steer` 调用 `reset_loop_guard()` 清零重复/失败计数，同时单调保留 `tainted`、`local_tainted`、`taint_sources` 与 `search_result_urls` |
| 全局模型请求轮次上限 | `AppSettings` / `SettingsLifecycle`（[settings.py](../../src/virtualmate/settings/settings.py)） | `app_settings` 表 JSON `payload` | 默认 `None`；`settings.update` 校验并持久化，下一轮运行读取生效 |

---

## 3. Agent Loop 转向接缝与循环上限机制

### 3.1 `harness.py` 与 `loop.py` 接口扩展

- 在 [harness.py](../../src/virtualmate/agent/harness.py) 的 `run_turn` 与 `run_observed_turn` 透传三个可选关键字参数至 `run_agent_loop`：
  - `max_model_requests: int | None = None`
  - `has_steering: Callable[[], bool] | None = None`
  - `consume_steering: Callable[[], Sequence[UserMessage]] | None = None`
- `run_agent_loop` 保留 `MAX_MODEL_REQUESTS = 8` 导出兼容旧调用，若传入非 `None` 且 `< 1` 则抛出 `ValueError("max_model_requests 必须大于或等于 1。")`。

### 3.2 两阶段转向探测、配对跳过与因果顺序

```text
Round N (model emits AssistantMessage + [T0, T1, T2])
  ├─▶ T0 执行中（或等待 ApprovalCard）
  │     └─ 用户提交 steer ──▶ 若存在挂起 ApprovalCard，自动 reject("用户已发送转向消息")
  ├─▶ T0 完成，产出 ToolResultMessage(T0)
  ├─▶ idx=1 (T1) 执行前：has_steering() == True ──▶ 置 steered = True
  ├─▶ T1, T2 不再调用 execute_tool，改为生成 _steered_tool_result(call)
  │     (is_error=True, error_type="interrupted", metadata={"error_type": "interrupted", "steered": True})
  ├─▶ MessageEndEvent 集齐 [AssistantMessage, R0, R1, R2] ──▶ _ChatTurnRunner._flush_message_batch() 落盘
  ├─▶ yield TurnEndEvent(round_number=N, status="ok", ...)
  ├─▶ consume_steering() 被调用：
  │     ├─ _ChatTurnRunner 仅在未发生写库失败且未触发 stop 时弹出内存 steer 项
  │     ├─ 原子写入 UserMessage(s) 到 conversation_entries（position 严格位于 R2 之后）并推送 MessageEntry
  │     └─ 返回 UserMessage 列表给 loop.py
  └─▶ loop.py 更新 history / URL 白名单 / loop_guard / 轮次预算，进入 Round N+1
```

关键边界规则：

1. **只读探针 `has_steering()` 位置**：仅在同批多个工具调用之间（`idx > 0` 准备启动下一工具前）检查，确保**当前正在执行的单次工具调用**自然完成并保留实际产出，不强行丢弃进行中工具的副作用；若批次仅含单个工具 `T0`，则 `T0` 正常完成后于 `TurnEndEvent` 之后由 `consume_steering()` 消费转向。
2. **跳过工具结果格式（`_steered_tool_result`）**：使用与 `interrupted` 一致的配对语义，构造 `ToolResult.from_text(..., is_error=True, metadata={"error_type": "interrupted", "steered": True})`，既防止悬空 `tool_call_id` 破坏模型上下文配对，又使 `RunSecurityState.record_tool_outcome` 识别 `error_type == "interrupted"` 而**不将其误计入连续工具失败次数**。
3. **纯文本轮次路径（`not calls`）**：当模型未输出工具调用时，`loop.py` **不调用** `consume_steering()`。当前文本流正常完成并落盘收口后，外层 `Chat.drive` 通过 `_drain_next(role_id)` 立即取出待消费的 `steer` 项启动下一轮，从而避免任何流式中断竞态。

### 3.3 URL 白名单合并、单调污点保持与 `loop_guard` 复位

在 `calls` 分支拿到非空 `steered_messages` 后，`run_agent_loop` 顺序执行：

1. **历史追加**：将 `steered_messages` 依次追加到 `history` 与 `messages_added`。
2. **用户 URL 白名单热合并**：遍历每条 `steered_messages` 的 `TextContent`，通过 `extract_user_urls` 提取用户显式提供的 URL 并合并到运行策略：
   `resolved_policy = replace(resolved_policy, user_provided_urls=resolved_policy.user_provided_urls | new_urls)`
   （使转向消息中用户新提供的链接在后续 `web_fetch` 中即时获得白名单放行资格，而无需重启整次运行）。
3. **单调污点与 `loop_guard` 复位**：
   - 在 [permission/models.py](../../src/virtualmate/agent/permission/models.py) 为 `RunSecurityState` 新增 `reset_loop_guard(self) -> RunSecurityState`，仅将 `last_call_signature=None`、`consecutive_repeats=0`、`consecutive_failures=0` 归零，**原封不动保留** `tainted`、`local_tainted`、`taint_sources` 与 `search_result_urls`，保证运行期污点升级不可通过转向洗白。
   - 同时在 `loop.py` 清除 `wrap_up_only = False` 与 `finalize_reason = None`，并在重建下一轮 `ModelInput` 时恢复 `visible_tools`（解除此前 `wrap_up_only` 对 `tools=()` 的剥离）。

### 3.4 `max_model_requests: int | None = None` 循环控制与预算顺延

- `run_agent_loop` 使用 `number = 0; initial_limit = max_model_requests; round_limit = max_model_requests` 与 `while True:` 循环：
  - 若 `round_limit is not None` 且 `number >= round_limit`，进入既有 `capped` 截断收尾并报错 `_request_limit_message(round_limit)`；
  - 若 `final_round_wrap_up` 为真且 `round_limit is not None and number == round_limit and round_limit > 1`，剥离工具强制文本收尾；
  - 上下文超限自动压缩恢复条件由 `number < max_model_requests` 放宽为 `(round_limit is None or number < round_limit)`；
  - 当消费 `steered_messages` 且 `round_limit is not None and initial_limit is not None` 时，若剩余轮次 `(round_limit - number) < 4`，自动顺延：
    `round_limit = min(max(round_limit, number + 4), max(initial_limit * 2, 16))`。
- **各触发来源的轮次上限映射**：
  - 交互运行（`send` / `continue` / `retry`）：直接读取 `GlobalCapabilitySettings.max_model_requests`（默认 `None` 不限轮次）；
  - 自主事件唤醒（`trigger="wakeup"`）：取 `min(configured, 24)`（当 `configured is None` 时为 `24`）；
  - 只读子代理（[subagent.py](../../src/virtualmate/agent/subagent.py)）：固定传入 `max_model_requests=SUBAGENT_MAX_MODEL_REQUESTS`（`6`）。

---

## 4. 应用层队列编排与并发不变量

### 4.1 `_drain_next(role_id)` 统一排水优先级

当 `Chat.drive` 完成一次运行并释放 `ActiveRun` 锁，或 `unregister_external_run` 释放记忆整理锁，或用户显式调用 `pending_resume` 解除暂停时，由统一调度入口 `_drain_next(role_id)` 在无 `await` 临界区内按严格优先级决定下一步动作：

1. **最高优先级 — `steer` 批消费**：若队列未处于 `paused` 状态且存在至少一条 `mode == "steer"` 的待发项，一次性弹出全部 `steer` 项（保持相对顺序），并在同一事务内同时吸收 `inbox` 中的 `pending` 事件（若有，先落 `SystemEventEntry` 再顺序落 `UserMessage`），立即启动下一次运行。
2. **次优先级 — `queue` FIFO 单条消费**：若无 `steer` 项、队列未处于 `paused` 且存在 `mode == "queue"` 的待发项，仅弹出队首 **1 条**（`[0]`）`queue` 项，并在同一事务吸收 `inbox` `pending` 事件后启动下一次运行；其余 `queue` 项留在内存等待下一轮完成后依次推进。
3. **最低优先级 — `inbox` 自主唤醒**：若内存用户队列为空（或当前没有待消费用户项且无运行中任务），当 `inbox.has_pending(role_id)` 为真时，回落至 `_start_wakeup_run(role_id)`（`trigger="wakeup"`）。

> **不变量**：任何由用户主动触发或由 `_drain_next` 消费的用户轮次（`send` / `continue` / `retry` / 排空的 `steer` 或 `queue`），均在启动事务内原子调用 `inbox.claim_pending_in_tx(...)` 吸收积压的系统事件，绝不产生重复的独立唤醒运行。
> 若角色处于暂停态（`paused == True`），用户队列暂停出队，等待用户显式操作（恢复、编辑/切换或清空）。

### 4.2 入队分流、审批自动拒绝与暂停规则

1. **`Chat.enqueue_input(role_id, text, *, mode)` 行为矩阵**：
   - 校验文本去空白后非空且无控制字符违规；若单角色待发队列长度已达 `10`，抛出受控中文 `ValueError`；
   - **空闲且非暂停且无外部整理运行（`not has_active_run(role_id)` 且 `not paused`）**：若队列无阻塞，直接启动新运行（等同立即 `send`，返回 `disposition="started"` 与 `run_id`）；
   - **记忆整理运行中（`role_id in external_runs`）**：`mode == "queue"` 允许入队并推送 `pending_inputs` 更新；`mode == "steer"` 直接抛出 `ValueError` 拒绝（记忆整理期间不支持轮间转向）；
   - **对话/唤醒运行中（`role_id in active`）或当前队列处于 `paused`**：将新条目追加至内存队列末尾；若 `mode == "steer"`，立即检查并自动拒绝当前挂起的 `ApprovalCard`（调用 `run.approval.resolve(details.approval_id, "rejected", "用户已发送转向消息")`），随后广播 `ChatUpdate(..., pending_inputs=...)`。
2. **`Chat.update_pending_input`（行内编辑与模式切换）**：
   - 允许修改队列中指定 `input_id` 的文本（非空校验）和/或切换 `mode`（`"steer" | "queue"`）；
   - 当某条条目从 `"queue"` 切换为 `"steer"` 时，若当前存在活跃运行与挂起 `ApprovalCard`，同样触发以 `"用户已发送转向消息"` 自动拒绝挂起审批；若角色处于空闲暂停态（`paused == True`），切换模式仍保持 `paused == True`。
3. **`Chat.remove_pending_input` / 清空 与 `Chat.resume_pending_inputs`**：
   - 撤回指定 `input_id`；若传 `input_id=None`（清空整个队列），原子移除全部条目并将 `paused` 复位为 `False`；
   - 当运行中仅剩待发队列且用户从 `paused=True` 点击「立即发送」调用 `resume_pending_inputs(role_id)` 时，置 `paused = False`，广播最新 `pending_inputs` 并调用 `_drain_next(role_id)`（若此时仍存在挂起审批且队列首波为 `steer`，同步触发自动拒绝）。
4. **`cancelled` / `error` 暂停不变量**：
   - 在 `Chat.drive` 收尾判定中，若 `outcome.status in ("cancelled", "error")` 且当前角色内存队列非空，立即设置 `paused = True` 并随 `ChatOutcome` 或后续更新推送 `pending_inputs`，**不触发**用户队列的自动排水；仅当 `outcome.status == "ok"` 时才自动执行 `_drain_next(role_id)`。
5. **退出与删角清理**：
   - `Chat.clear_role_state(role_id)` 与 `Chat.close()` 同步清空对应角色的纯内存待发队列与 `paused` 状态，保证零跨重启或删角残留。

---

## 5. 桌面 IPC 与前端交互契约

### 5.1 JSON-RPC 协议与 Electron 白名单

在 [protocol.py](../../src/virtualmate/desktop/protocol.py)、[\_\_main\_\_.py](../../src/virtualmate/desktop/__main__.py) 与 [main.cjs](../../src/desktop/main.cjs) `methods` 集合中扩展以下契约：

| 方法名 | 请求参数模型 | 返回结果 | 核心行为 |
| --- | --- | --- | --- |
| `chat.enqueue` | `EnqueueInput` (`role_id`, `text`, `mode: Literal["steer", "queue"]`) | `EnqueueInputResult` | 校验非空纯文本（拒收图片）；空闲且非暂停时直接发起运行，否则入队（`steer` 自动拒绝挂起审批；整理中拒收 `steer`） |
| `chat.pending_update` | `UpdatePendingInput` (`role_id`, `input_id`, `text?: str`, `mode?: Literal["steer", "queue"]`) | `PendingInputsState` | 行内更新待发文本或切换 `steer`/`queue` 模式；切至 `steer` 时自动拒绝挂起审批 |
| `chat.pending_remove` | `RemovePendingInput` (`role_id`, `input_id?: str \| None`) | `PendingInputsState` | `input_id` 存在时撤回单条；为 `None` 时原子清空全部并复位 `paused = False` |
| `chat.pending_resume` | `ForRole` (`role_id`) | `EnqueueInputResult` | 解除 `paused` 状态并在空闲时立即调度 `_drain_next(role_id)` |
| `settings.update` | `UpdateSettings`（新增 `max_model_requests: Annotated[int, Field(ge=1, le=1000)] \| None = None`） | `DesktopSettingsState` | 更新并持久化全局能力开关及可选模型轮次上限，下一轮起生效 |

`ChatHistory`（`chat.history` 返回）与 `ChatUpdate`（`Notification.update` 推送）同步携带 `pending_inputs` 字段，使前端无需轮询即可在切换角色、重连或增量通知时准确渲染队列状态。

### 5.2 前端渲染器契约（`src/renderer/`）

1. **键盘快捷键与输入区状态（[ChatPanel.tsx](../../src/renderer/chat/ChatPanel.tsx)、[state.ts](../../src/renderer/chat/state.ts)、[api.ts](../../src/renderer/api.ts)）**：
   - 空闲（无活动运行且未整理记忆）时：`Enter` 仍执行常规发送（`chat.send`，支持图文）；
   - 角色活动运行中（或记忆整理中仅允许 `queue`）：
     - **`Enter`**：以 `mode = "queue"` 提交至 `chat.enqueue`（排队续接）；
     - **`Ctrl+Enter` / `Cmd+Enter`**：以 `mode = "steer"` 提交至 `chat.enqueue`（轮间转向）；
     - 提供显式的「排队」与「转向」操作按钮及快捷键提示（记忆整理中仅显示「排队」按钮并禁用切换为转向）；
     - **v1 运行中禁用图片上传**：活动运行或记忆整理期间禁用图片选择按钮、拖拽与粘贴附图，并展示中文提示说明运行或整理中仅支持纯文本。
2. **待发队列条组件（[PendingInputsBar.tsx](../../src/renderer/chat/PendingInputsBar.tsx)）**：
   - 仅当 `pending_inputs.items.length > 0` 时在输入区上方条件渲染，无条目时零占位；
   - 逐条展示模式徽章（「转向」vs「排队」）、文本预览，支持点击行内编辑文本、一键切换模式（`steer` ↔ `queue`）、撤回单条以及点击「清空」原子移除全部条目（调用 `chat.pending_remove` 传 `input_id=null`）；
   - 当 `pending_inputs.paused === true` 时展示明显暂停提示与「立即发送」（调用 `chat.pending_resume`）操作。
3. **全局设置面板（[SettingsPanel.tsx](../../src/renderer/settings/SettingsPanel.tsx)）**：
   - 在「能力与权限」设置标签页新增「单次运行模型请求轮次上限」数字输入项：留空表示不限制（`null`），输入 `1..1000` 整数则通过 `settings.update` 持久化并在提示文案中说明「后台自主唤醒运行最高仍受 24 轮安全网保护」。

---

## 6. 分层验证计划

1. **Agent 层单测（`tests/test_mid_run_steering.py`）**：
   - 验证 `max_model_requests=None` 支持超过 8 轮（如 11 轮）完整执行，显式 `max_model_requests=3` 精确触发 `request_limit`，`explore` 子代理仍维持 `6` 轮上限；
   - 验证多工具批次 `[T1, T2, T3]` 中 `T1` 期间 `has_steering()` 置真时，`T1` 完成、`T2/T3` 跳过并产生 `error_type="interrupted"` 且 `metadata["steered"] is True` 的配对结果；
   - 验证 `consume_steering()` 严格在 `TurnEndEvent` 之后调用，注入的 `UserMessage` 按因果顺序排在 `[AssistantMessage, R1, R2, R3]` 之后；
   - 验证 `steer` 合并用户 URL 至 `user_provided_urls`、重置 `loop_guard`（`wrap_up_only` / 重复 / 失败计数）且单调保持 `tainted` / `local_tainted` / `search_result_urls`，以及显式上限不足 4 轮时顺延至 `min(max(round_limit, number + 4), max(initial_limit * 2, 16))`。
2. **应用层与桌面协议集成测试**：
   - 验证 `Chat` 内存队列上限 `10`、`steer` 合批与 `queue` FIFO 1 条优先于 `inbox` 唤醒的 `_drain_next` 顺序、用户轮次同事务吸收 `inbox`；
   - 验证 `steer` 入队与 `queue -> steer` 切换自动以 `"用户已发送转向消息"` 拒绝挂起 `ApprovalCard`，而 `queue` 不影响审批；
   - 验证纯文本流式响应收到 `steer` 后自然落盘再立即转向；
   - 验证 `cancelled`/`error` 自动置 `paused=True` 且不丢弃条目，`pending_resume` / 编辑 / 撤回 / 清空工作正常；
   - 验证 `external_runs` 下 `queue` 允许而 `steer` 被拒、`trigger="wakeup"` 应用 `min(configured, 24)` 上限，以及 `protocol.py` + `__main__.py` 对全部新增 IPC 方法与 `settings.update(max_model_requests=...)` 的完整编解码。
3. **Electron E2E 测试（`src/desktop/tests/`）**：
   - 使用状态转换等待（禁止固定 `waitForTimeout`）验证：运行中 `Ctrl/Cmd+Enter` 转向跳过后续工具、`Enter` 排队顺序执行、`ApprovalCard` 被 `steer` 自动拒绝、停止运行暂停队列后点击「立即发送」恢复、运行中禁用附图提示以及全局设置保存/重载 `max_model_requests`。
4. **静态门禁与快速全套验证**：
   - 执行 `uv run --locked python scripts/verify.py --fast`，确保 `verify_python_docstrings`、`verify_doc_links`、`ruff`、双平台 `mypy --strict`、`lint-imports`、`npm run check:fast` 与全部快速单测全绿。
