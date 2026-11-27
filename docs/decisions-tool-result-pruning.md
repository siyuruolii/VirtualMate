# 历史工具结果裁剪与统一会话记录设计决策记录

Verified against: `main@eda6744` (2026-11-27)

本文记录 `ry-grill` 与设计校准阶段确认的产品与数据边界决策、取舍理由、明确排除项（Non-Goals）与验收标准，供后续 `ry-design` 与 `ry-plan` 直接继承。

## 已确认产品与架构边界决策

### 1. 统一只增会话记录流与双视图分离（Q1 + 统一持久化修订）
- **决定**：将业务库的线性消息表升级为统一的只增会话记录流 `conversation_entries`（`SCHEMA_VERSION = 4`、`virtualmate-v4.sqlite3`），通过判别联合类型 `ConversationEntry` 统一承载原始消息（`MessageEntry`）、历史工具结果裁剪事实（`ToolResultPrunedEntry`）以及未来的摘要压缩（`CompactionEntry`）与其它上下文变换事实，**不为每种上下文操作单独建表，也绝不原地修改或覆写原始消息**。
- **双视图投影**：
  - **用户历史视图**：仅读取 `MessageEntry`，无论发生过多少次剪枝或未来摘要压缩，用户在聊天窗口中始终可完整翻看从第一天起的全部消息与工具结果原文。
  - **运行时模型上下文视图**：每次运行（包括应用重启重新打开角色后）从 `conversation_entries` 按顺序确定性重放既有上下文变更记录，无损恢复最近一次运行时消息列表状态；同时保证已裁剪的工具结果单调保持已裁剪、不回退。
- **理由**：延续并正式落地 [ADR 0005](adr/0005-messages-entries-and-events.md)（Entry 统一承载消息及其他会话事实）、[ADR 0006](adr/0006-continuous-role-chat.md)（用户可见历史与模型上下文分离）与 [ADR 0007](adr/0007-bounded-tool-loop.md)（工具调用成对落库与界面折叠规则），并与业界 Pi / Claude Code 的只增事件流 + 重放投影实践一致。

### 2. 首版裁剪对象范围（Q2）
- **决定**：首版**仅裁剪过旧的 `ToolResultMessage`（工具返回正文）**；所有 `UserMessage`、`AssistantMessage` 文字回复以及 `ToolCallContent`（工具名和调用参数）保持原样。
- **理由**：`read` 与 `bash` 单次最高 50 KiB 的返回正文是当前最主要的上下文膨胀源；保留工具调用名与参数能让模型清楚历史调用轨迹，并在需要细节时重新调用工具核对。

### 3. 触发边界：精确 `usage` 锚定 + 模型自适应高/低水位线与当前轮保护（Q3 / Q5 + 估算与滞回修订）
- **决定**：采用**先回放既有裁剪 → 再检查高/低水位线 → 按需增量裁剪并持久化**的三步机制，暂不引入「任务（Task）」实体与状态机：
  - **模型自适应水位派生**：默认按模型上下文窗口比例派生高/低水位（`50% / 30%`，超大窗口高水位封顶 `128K` 并按同比例缩放低水位至 `76.8K`）；通过 `resolve_model_context_window(model_name)` 按常见模型前缀解析保守窗口（`gpt-4` 32K → `16K / 9.6K`，未知/`fixture` 回退 `64K` → `32K / 19.2K`，`deepseek-*` / `gpt-4o` / `qwen*` 等 128K → `64K / 38.4K`，`claude-*` 200K → `100K / 60K`，`gpt-4.1` / `gpt-5` / `gemini-*` 1M 封顶至 `128K / 76.8K`），并支持通过 `VIRTUALMATE_MODEL_CONTEXT_WINDOW` 显式覆盖模型窗口大小。
  - **精确 `usage` 锚定 + 校准估算兜底**：判断高水位触发时，优先以最近一条有效 `AssistantMessage.usage`（服务端实测 `input_tokens + output_tokens`）加该消息之后新增内容的本地估算作为本轮预计输入 token；首轮无 `usage`、供应商未返回 `usage` 或 `usage` 明显失真时，平滑回退到校准后的中文/混合文本本地估算；单条工具结果裁剪节省量由校准后的本地估算计算。
  - **未超水位零新增裁剪**：回放既有裁剪状态后，只要有效上下文低于高水位，就不触发新一轮裁剪——既保护跨多轮任务在窗口宽裕时零误伤，也保证高/低水位滞回带在重启与多轮对话间真正生效，最大化前缀稳定（利于 Prompt Cache）。
  - **超高水位批量裁剪并落盘**：当有效上下文达到或超过高水位时，跳过已裁剪项，按时间**从最旧到最新**批量裁剪符合条件的未裁剪 `ToolResultMessage` 直至压回低水位（或无更多可裁剪项），并将本次新裁掉的 `target_message_ids` 追加写入 `ToolResultPrunedEntry`。
  - **当前轮绝不裁剪**：当前正在执行的 **Agent 运行**以及通过「继续」/「重试」恢复中的当前未完成轮（最后一条 `UserMessage` 之后尚未闭合的工具调用与结果）绝不参与裁剪。
- **演进路径**：后续若正式立项「临时任务 / 委托任务」产品能力，可将「已完成任务」作为更高优先级裁剪信号叠加至同一管线；后续做长对话摘要压缩时直接在同一 `conversation_entries` 表中新增 `CompactionEntry` 变体。

### 4. 单条裁剪门槛、失败结果与占位内容（Q6）
- **最小长度门槛**：仅当 `ToolResultMessage` 正文超过 **500 字符**时才裁剪；短结果（如 `get_local_time`、`write`/`edit` 确认回执或简短报错）直接保留原文。
- **失败工具结果**：适用相同的水位与长度门槛（超长失败日志同样会被裁剪），但占位内容必须保留失败状态与关键错误/终止信息。
- **占位文案**：以**紧凑的结构化元数据占位**替代完整正文（不截取原文片段），包含工具名、成功/失败状态、关键元信息（如 `read` 的 `path`/`next_offset`、`bash` 的 `exit_code`/`termination`，或 `error_type`）、原始字符数，以及「历史输出已省略，如需核对细节可重新调用工具」的明确提示。

### 5. 界面透明、运行轨迹观测与评估验收（Q4 / Q7）
- **界面透明**：延续 [ADR 0006](adr/0006-continuous-role-chat.md)，不在 Electron / React 桌面聊天界面新增提示条或改写展示。
- **轨迹观测**：在 `RunTrace` / `ContextBudget` 中如实记录裁剪后的预算与裁剪统计，默认零正文模式下仍严守 [ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md) 零正文契约。
- **评估闭环**：按 [evaluation.md](evaluation.md#长对话上下文压缩) 在统一评估体系中补齐多轮工具调用、水位裁剪与重启恢复案例，先跑改造前基线，再用 `evaluation compare` 完成 `fixture` 确定性前后对比；是否追加真实模型（`--mode real`）对比由用户在实现验证后按 API 成本拍板。

## 明确排除项（Non-Goals）

- 不修改或删减业务库中已持久化的原始 `MessageEntry` / `ToolResultMessage` 正文，不改动 Electron / React 桌面前端界面。
- 首版不裁剪 `UserMessage`、`AssistantMessage` 文本或 `ToolCallContent` 参数（例如 `write` / `edit` 的大段入参正文）。
- 本轮不引入「任务（Task）」领域实体、状态机、界面任务开关或由模型调用的任务完成标记工具。
- 本轮不实现 `CompactionEntry` 的 LLM 滚动摘要压缩逻辑（仅通过统一 `conversation_entries` 结构为后续专题留出无表结构变更的扩展位）。
- 本轮不新增供应商上下文超长错误细分与自动降级重试（留待后续专题）。
- 开发期沿用 [engineering-workflow.md](engineering-workflow.md#开发数据重置与证据保留) 规则升级为 `virtualmate-v4.sqlite3`，不做旧 v3 业务库自动迁移。

## 验收标准

1. **统一持久化与双视图恢复**：`conversation_entries` 统一承载 `MessageEntry` 与 `ToolResultPrunedEntry`；应用重启后重新打开角色，聊天历史界面仍展示 100% 完整原始消息与工具结果，而下一轮发给模型的上下文能确定性还原既有裁剪状态，不回退原文、不击穿滞回带（有效上下文处于低水位与高水位之间时不触发新一轮裁剪）。
2. **未超水位零误伤**：有效上下文低于高水位时，跨多轮工具任务的历史 `ToolResultMessage` 全部原样送给模型，不触发裁剪。
3. **超高水位正确裁剪、精确 `usage` 锚定与保护边界**：优先使用上轮有效 `AssistantMessage.usage` 锚定加增量估算触发高水位（无有效 `usage` 时回退校准后的中文/混合文本估算）；仅对早于当前轮、尚未裁剪且正文超过 500 字符的 `ToolResultMessage` 从旧到新批量替换为结构化元数据占位，压回低水位即止并持久化 `ToolResultPrunedEntry`；短结果与当前轮（含「继续」/「重试」恢复中的未消费工具结果）绝不裁剪。
4. **失败结果与观测隐私不变量**：超长失败工具结果裁剪后仍保留失败状态及关键错误/终止元数据；`RunTrace` / `ContextBudget` 如实反映裁剪状态与预算，默认关闭内容捕获时继续通过零正文校验。
5. **评估对比与全量回归**：新增 `context/v1` 评估案例在 `fixture` 模式下完成改造前基线与改造后 `evaluation compare`（验证关键事实保留、超水位体积显著下降且重启恢复无退化），且 `uv run --locked python scripts/verify.py` 全部通过。
