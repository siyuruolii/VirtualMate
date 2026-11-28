# 长对话摘要压缩（Compaction）设计决策记录

Verified against: `main@1e54be2` (2026-11-28)

本文记录 `ry-grill` 与架构对齐阶段确认的产品与边界决策、明确排除项（Non-Goals）与验收标准，作为后续 [架构设计](design/compaction.md)、`ry-plan` 切片与 `ry-implement` 实现的依据。上游基线见 [领域术语](../GLOSSARY.md)、[ADR 0002](adr/0002-role-owned-memory.md)、[ADR 0003](adr/0003-agent-runtime-boundary.md)、[ADR 0005](adr/0005-messages-entries-and-events.md)、[ADR 0006](adr/0006-continuous-role-chat.md)、[ADR 0007](adr/0007-bounded-tool-loop.md)、[ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0010](adr/0010-unified-conversation-entries.md)、[历史工具结果裁剪决策记录](decisions-tool-result-pruning.md) 与 [历史工具结果裁剪架构设计](design/tool-result-pruning.md)。

## 已确认产品与架构边界决策

### 1. 触发方式与执行时机（Q1）
- **决定**：首版采用**全自动、回合内同步触发**。延续 [ADR 0006](adr/0006-continuous-role-chat.md) 的连续聊天体验，不在桌面界面增加手动「压缩对话」按钮，也不引入回合结束后的后台异步线程。当对话推进到超过压缩水位时，在当前这次 `Agent` 运行内部同步先完成摘要压缩并落盘 `CompactionEntry`，再发起模型回复请求。
- **理由**：回合内同步执行天然复用现有的每角色单活动运行锁（`Chat.active`）、`chat.stop` 取消检查点、`Chat.close()` 退出等待链以及同一 `RunTrace` 归因（[architecture.md](architecture.md#独立运行轨迹与隐私边界) 已为 `compaction` 跨度预留 `parent_span_id`），彻底消除后台异步任务与新消息并发写入 `conversation_entries.position` 或 Windows 关机锁竞争的风险。内部策略函数保持独立，未来确有手动触发需求时可平滑挂载。

### 2. 两层上下文治理衔接、轮间检查与 Provider 超限兜底（Q2 + 单轮工具链放宽修订）
- **决定**：形成「**Layer 1 工具结果裁剪（`50%/30%`）→ Layer 2 滚动摘要压缩（`75%`）→ Provider 超限应急压缩重试**」的渐进闭环：
  - **Layer 1 优先执行与单轮长工具链放宽**：保留现有 `50%/30%` 高低水位（高水位封顶 `128K`、`min_result_chars = 500`）作为第一道零额外模型调用防线；同时补齐**轮间检查与硬超限急救时**的单轮长工具链放宽——仅当裁剪 `last_user_index` 之前历史仍高于目标水位时，允许对当前轮内**早于最新一批工具调用**（已被模型消费过）的超大 `ToolResultMessage`（`> 500` 字符）折叠为结构化元数据占位并持久化 `ToolResultPrunedEntry`，始终保留最新一批工具结果原文与全部 `ToolCallContent`。
  - **Layer 2 自动升级触发**：经过 Layer 1 裁剪后，若有效上下文仍达到模型上下文窗口的 **`75%`**（超大窗口封顶 **`160K`**；如 64K 回退 → `48K`，128K → `96K`，32K → `24K`），自动触发摘要压缩。
  - **三处检查点**：覆盖**轮前**（Round 1 发出模型请求前）、**8 轮工具循环轮间**（Round `k` 工具结果入库后、Round `k + 1` 请求前），以及 **Provider 上下文超限应急压缩重试（Overflow Recovery）**。
  - **超限重试与轮次预算**：扩展 `adapters/` 错误分类以识别供应商上下文长度超限（如 HTTP 400 / 413、`context_length_exceeded` 等）。命中超限后，失败请求闭合为第 `k` 轮（`chat` 跨度记 `error_type="context_overflow"`），完成应急压缩后作为第 `k + 1` 轮重发，严格受限于既有的 `MAX_MODEL_REQUESTS = 8`（[ADR 0007](adr/0007-bounded-tool-loop.md)），且单次运行最多允许 **2 次**超限恢复、无进展不连续重试，防止死循环。

### 3. 尾部原文保护窗口与防震荡净收益门控（Q7 + 净收益门控修订）
- **决定**：
  - **尾部保护窗口**：绝不压缩当前未完成轮（最后一条 `UserMessage` 起）。主动触发模式下，保护最近约 **`25%`** 模型窗口预算（封顶 **`32K`**）且至少保留最近 **2 个完整历史用户轮次**；切分点只落在完整 `UserMessage` 边界，绝不拆散 `ToolCallContent` 与配对 `ToolResultMessage`。
  - **硬超限放宽**：当供应商已返回上下文超限错误（`overflow`）时，允许按 `2 -> 1 -> 0` 逐步放宽历史完整轮保护，最极限时仅保留当前未完成轮；若整段超限完全由当前单轮自身塞满而没有任何安全前缀可压，则明确报错终止，绝不强行切碎当前轮。
  - **两道防震荡净收益门控（Compression Gain Check）**：
    1. **最小可压缩前缀门槛**：按窗口比例派生 `min_prefix_tokens = min(max(1_000, int(window * 0.10)), 8_000)`（32K → `3.2K`、64K → `6.4K`、128K+ → `8K`）。主动模式下，若可压缩前缀低于该门槛则跳过本次压缩，避免为回收少量 token 击穿 Prompt Cache；硬超限模式跳过此门槛。
    2. **摘要净缩减校验**：计算被替代体积 `replaced_tokens = previous_summary_section_tokens + prefix_tokens` 与新摘要段体积 `new_summary_section_tokens`（含确定性文件附录）。主动模式下要求新摘要至少净缩减 **`20%`**（`new <= int(replaced * 0.80)`）；硬超限模式下要求严格更短（`new < replaced`）。不达标即拒收不落盘，转入失败降级流程。

### 4. 统一只增持久化、无损历史、确定性文件轨迹与组合重放（Q3 / Q8 + 文件轨迹修订）
- **决定**：
  - **零改表复用 v4 业务库**：继续使用 `virtualmate-v4.sqlite3`（`SCHEMA_VERSION = 4`）的只增表 `conversation_entries`，写入 `kind = 'compaction'`、`message_id = NULL` 的 `CompactionEntry`（[ADR 0010](adr/0010-unified-conversation-entries.md)）。以 `first_kept_message_id`（恒指向真实入库的 `UserMessage`）为切分锚点，以 `previous_compaction_entry_id` 串联不可变滚动审计链。
  - **确定性工作区文件轨迹**：在纯函数上下文层确定性扫描被压缩前缀中 **`is_error == False`** 的 `ToolResultMessage`，从 `metadata["path"]` 提取 `read` 路径与 `write`/`edit` 路径，并与上一条 `CompactionEntry` 合并去重为 `read_files`（仅读未改）与 `modified_files`（已写/改），存入 `CompactionEntry` 并在注入摘要尾部确定性附带，零额外模型成本且多次滚动零漂移。
  - **双视图与重启/叠加重放**：
    - `entries_for_role`（用户历史视图）仅查 `kind = 'message'`，保证界面永久无损展示从第一天起的全部消息与工具结果原文，**不在聊天流中插入摘要卡片或分割线**；
    - `timeline_for_role`（运行时重放视图）在每次运行（含应用重启、`chat.retry`、`chat.continue`）从**最新一条** `CompactionEntry` 起步，加载其摘要、文件轨迹与 `first_kept_message_id` 起的保留消息切片，仅叠加上锚点之后仍位于活跃切片内的 `ToolResultPrunedEntry` 单调保持占位；
    - 通过比较最近一次裁剪/压缩记录与最近一次有效 `AssistantMessage.usage` 的相对位置（并在运行内推进 `usage_anchor_min_index`），严格隔离压缩或裁剪前的陈旧 `usage` 锚点。

### 5. 摘要生成机制、双模提示词、`user` 层级注入与 `RoleMemory` 隔离（Q4 / Q6 / Q8 + 双模 Prompt 与 `user` 层级修订）
- **决定**：
  - **摘要模型与输入上限**：首版直接复用当前注入的会话 `Model`，调用时强制 `tools=()` 禁用工具并限制输出篇幅（`max_output_tokens = 1_500`）；对送入摘要模型的转写文本设置安全上限（窗口 **`65%`**、封顶 **`120K`**），防止摘要请求自身先超限。
  - **两套结构化提示词（客观第三人称中文）**：
    - **首次压缩**：从零提炼四维结构——① 互动近况与约定（声明仅限本对话接力，非长期记忆）、② 关键事实与用户决策、③ 工作区与工具状态（显式列出**已尝试但失败或被否决的方案**，防止后续循环重复踩坑）、④ 当前待续事项；
    - **二次及以上滚动压缩（Anchored Iterative Summarization）**：将 `<previous_summary>` 作为锚定基线，指令模型保留仍有效的硬事实、约定与已否决方案，将 `<new_messages>` 的新进展增量合入对应章节，仅对已完成或被推翻项做显式更新或移除，禁止自由重写基线以防信息漂移。
  - **`user` 层级注入（不拼入 `system` prompt）**：
    - 领域内以 `ModelInput.compaction_summary` 独立承载；在模型适配协议层发送请求时，将包装在 `<conversation_summary>...</conversation_summary>` 明确分隔标签（含反注入转义及从属优先级声明）的摘要段**前置合入首条保留的 `user` 消息内容**（极端情况若非 `user` 开头则退化为独立前置 `user` 消息）；
    - 由此保证 `system` 消息 100% 纯净，仅含动态组装的 `RoleProfile` + `RoleMemory`（防止外部工具内容经摘要变相提权注入 `system`、不稀释角色人设、护住 `system` 级 KV Cache），同时严格满足 `[system, user, assistant, ...]` 角色交替并彻底避免假 `assistant` 应答台词带来的破功风险。
  - **与 `RoleMemory` 严格隔离**：摘要压缩**绝不自动写入、修改或删除 `RoleMemory`**（坚守 [ADR 0002](adr/0002-role-owned-memory.md) 与 `chat-no-write` 基线）；用户手动删改某条记忆后，系统指令区立即反映最新记忆集合，而历史对话已产出的压缩摘要可继续保持自身会话连续性，新摘要不再混入系统指令区记忆。

### 6. 界面轻量状态、取消与分级降级、零正文隐私边界（Q3 / Q5 / Q9）
- **决定**：
  - **轻量运行中提示**：仅在摘要生成期间，在聊天面板 `.thinking` 状态栏显示「**正在整理早期对话…**」（此时「停止」按钮可操作）；压缩成功后自动切回「正在回复…」，不向聊天流或顶部保留任何常驻横幅。
  - **取消边界**：压缩期间用户点击「停止」时，立即取消摘要模型流，**不落盘** `CompactionEntry`，不发起角色回复，状态收敛为 `cancelled`，已入库的用户消息保持完整并允许用户点击「重试」。
  - **失败分级降级**：
    - 主动水位触发（`watermark` / `inter_round`）时若摘要生成失败、返回空白或未通过净收益门控：绝不落盘损坏记录，在轨迹记录失败的 `compaction` 跨度，当次运行在内存中按安全切分点临时丢弃该旧前缀（`dropped_message_count > 0`）继续完成角色回复，并通过 `ChatOutcome.warning` 向桌面端给出非致命提示；
    - 硬超限应急压缩（`overflow`）失败或无安全前缀可压时：不静默丢弃当前轮，直接报错终止并保留用户输入供「重试」。
  - **零正文轨迹隐私**：`traces.sqlite3` 维持 `TRACE_SCHEMA_VERSION = 1`，新增 `compaction` 跨度与预算字段（`compacted_message_count`、`summary_chars`）；默认 `capture_content=False` 时严格执行零正文不变量——**摘要正文与工作区文件路径原文绝不写入轨迹表或 `attributes`**（仅记录文件计数、消息计数、token 与受控枚举）。

### 7. 评测闭环与核心检查点（Q10 + 行业基线补强）
- **决定**：将 `context` 评估套件从 `context/v1` 升级为 `context/v2`，保留既有 2 例工具裁剪回归护栏不变，新增 4 例确定性可验证案例（覆盖剪枝升级压缩、多次滚动叠加与重启、Provider 超限恢复、失败降级/门控拒收/中断取消），并纳入**反破功（Anti-OOC）**、**反重复踩坑**、**确定性文件轨迹**、**低重查率（Re-fetch rate）**、`memory/chat-no-write` 零回归以及 `--metadata-only` 全表零正文/零路径泄露检查。沿用 [evaluation.md](evaluation.md#长对话上下文压缩) 流程在改造前后跑 `fixture` 基线对比（`evaluation compare`）；是否追加 `--mode real` 对比由用户在实现验收后按 API 成本拍板。

## 明确排除项（Non-Goals）

- 不修改或删减业务库中已持久化的原始 `MessageEntry` / `ToolResultMessage`，不升级业务库 `SCHEMA_VERSION = 4` 或轨迹库 `TRACE_SCHEMA_VERSION = 1` 表结构。
- 不在聊天消息流中渲染摘要卡片或分割线，不支持用户查看/编辑内部压缩摘要，不新增手动压缩 UI 按钮或命令行入口，不引入回合后后台异步压缩线程。
- 本轮不新增独立摘要模型环境变量或双模型客户端配置（仅在内部策略参数预留演进位）。
- 严禁在压缩过程中自动提取、写入或改写 `RoleMemory`。
- 首版不引入切分半截单轮的二次摘要（`splitTurn`），改用轮间/超限时对本轮早期已消费大工具批次放宽裁剪来化解单轮长工具链。
- 首版不采用 *Cache-Safe Fork*（复用主对话热前缀 + `tool_choice="none"`）生成摘要，将其明确留作二期成本与延迟优化专项。

## 验收标准

1. **两层阶梯治理与轮内/超限兜底**：低于 75% 压缩水位的工具裁剪场景保持 `compaction_applied` 仅反映剪枝、零额外摘要请求；超过 75%（封顶 160K）时先完成 L1 裁剪再升级 L2 摘要压缩；8 轮工具循环轮间与单轮多步大工具输出场景能正确放宽并触发治理；命中供应商上下文超限错误时能在同一次运行内自动应急压缩并重发成功。
2. **保护窗口、净收益门控与无损重放**：尾部保护窗口（当前轮 + 25%/32K + ≥2 完整轮）与工具调用/结果配对在任何场景不被破坏；过短前缀跳过主动压缩，反膨胀摘要拒收并安全降级；`conversation_entries` 只增写入含确定性 `read_files`/`modified_files` 的 `CompactionEntry`，多次滚动压缩后第 1 阶段硬事实与已否决路径不丢失，应用重启后 UI 仍 100% 展示原始消息而模型仅消费最新摘要与有效裁剪后的保留窗口。
3. **`user` 层级注入与 `RoleMemory` 隔离**：`system` 消息严格只含动态 `RoleProfile` + `RoleMemory`，摘要前置合入首条保留 `user` 消息内容（满足严格角色交替且无假助手台词）；长对话压缩不会自动向 `RoleMemory` 写入任何条目，且压缩后首条回复不出现出戏套话。
4. **状态提示、取消与异常降级**：摘要生成中 `.thinking` 显示「正在整理早期对话…」并支持随时「停止」取消（零 `CompactionEntry` 落盘，保留用户消息可「重试」）；主动压缩失败或膨胀拒收时不落盘损坏记录、降级为当次内存截断继续回复并附 `ChatOutcome.warning`；持久化异常同样不阻断已降级/进行中的回复并正确归类 `stop_reason`。
5. **轨迹零正文隐私边界**：`traces.sqlite3` 新增 `compaction` 跨度与预算统计；在默认 `capture_content=False` 及 `--metadata-only` 模式下全表严格不包含任何摘要正文或文件路径原文。
6. **评估对比与全量回归**：`context/v2`（6 例）在 `fixture` 模式下完成改造前后 `evaluation compare` 且 `memory` 套件（含 `chat-no-write`）零回归；`uv run --locked python scripts/verify.py` 全量通过。
