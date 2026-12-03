# 角色权限去标签化与 V1 只读子代理（Subagent）设计决策记录

Verified against: `main@997781d` (2026-12-03)

本文记录 `ry-grill` 需求与边界对齐阶段确认的产品定位校准、权限简化决策、V1 只读子代理范围、明确排除项（Non-Goals）与验收标准，作为 [角色权限简化与 V1 同步只读子代理架构设计](design/subagent.md) 及后续 `ry-plan`、`ry-implement` 的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[工程协作与记录](engineering-workflow.md)、[工具体系与权限决策记录](decisions-tools.md)、[角色设计决策记录](decisions-role.md)、[工具体系与权限架构设计](design/tools-and-permissions.md)、[ADR 0003（Agent 运行与业务数据分离）](adr/0003-agent-runtime-boundary.md)、[ADR 0007（有限模型轮次与成对落库）](adr/0007-bounded-tool-loop.md) 与 [ADR 0009（本地运行轨迹与零正文隐私）](adr/0009-local-sqlite-trace-and-opt-in-content.md)。

---

## 已确认产品与边界决策

### 1. 产品定位校准与分阶段交付路线

- **核心定位**：VirtualMate 是以角色为核心的本地单用户聊天产品——用户创建性格鲜明的虚拟伙伴并与之持续聊天，顺手完成用户委托的小任务；产品的重心在自然陪伴与连续对话，而不是面向工程任务的“开发工作台”。
- **按两切片顺序交付（先减后加）**：
  - **切片 1**：去掉偏工程/开发心智的角色预设标签与按角色工具开关，让角色模型与界面回归纯粹人设，工具开关收归应用全局设置；
  - **切片 2**：在清爽的权限底座上引入 V1 同步只读子代理工具（`explore`），专职做**上下文隔离**。

### 2. 切片 1：角色权限去标签化与全局总开关收口

- **彻底移除角色预设标签、按角色能力域开关及角色专属目录**：
  - 移除 `RoleCapabilityPreset`（`companion` / `assistant` / `developer` / `custom`）、`RoleCapabilities`、`enabled_domains` 与 `workspace_dir`；角色不再背负工程身份标签，也不单独绑定目录。
  - 角色卡回归 100% 纯粹人设（名称、灵魂、简介、与用户的关系与称呼、说话示例、头像），`Role` 与 `roles` 表不再包含任何工具权限或工作区路径字段。
- **应用全局开关与全局工作区成为唯一权威**：
  - `GlobalCapabilitySettings`（`default_workspace_dir`、`workspace_read_enabled`、`workspace_write_enabled`、`web_enabled`、`host_command_enabled`，默认 `host_command_enabled=False`）统一管控全部角色的可用工具能力域与工作区根目录；
  - 运行安全底线继续由「全局开关 + 不可绕过核心硬底线（D11） + 逐次人工审批 + 污点升级」完整兜底，不靠“给角色贴标签或分目录”实现权限治理。
- **工作区解析优先级保持 fail-closed**：
  - 简化为 `VIRTUALMATE_PROJECT_ROOT/.virtualmate/workspace > 全局 default_workspace_dir > 未配置`；当全局配置的 `default_workspace_dir` 在磁盘上已不存在或不可访问时，运行时直接解析为 `None` 并安全禁用工作区工具，同时配置读取阶段不因目录失效而无法启动应用。
- **开发期库结构与无兼容垫片迁移**：
  - 遵循 [工程协作与记录](engineering-workflow.md#开发数据重置与证据保留) 开发阶段数据重置约定：将业务库升级至 `SCHEMA_VERSION = 7`（`virtualmate-v7.sqlite3`），直接从 `roles` 表移除 `capabilities` 列（也不新增 `workspace_dir` 列）；
  - 不做 `v6 -> v7` 自动旧库数据迁移，不保留双轨兼容字段或旧预设垫片，同步迁移前后端协议、桌面界面、评估套件与单元测试。

### 3. 切片 2：V1 同步只读子代理工具（`explore`）

- **唯一核心目的：上下文隔离**：
  - 当角色需要翻阅多个工作区文件、消化长网页或跨源核对资料再回来聊天时，由内部一次性、无角色包袱的只读子代理消化探索噪音，仅向主角色返回精炼结论；
  - 从而守卫主对话上下文窗口，保护角色人设连贯性与主对话 Prompt Cache，不让冗长探索过程过早触发主对话 L1 裁剪或 L2 滚动摘要。
- **V1 产品形态（同步单工具）**：
  - 以单枚内置同步工具 `explore` 接入主代理现有的有限工具循环（[ADR 0007](adr/0007-bounded-tool-loop.md)），不引入工具返回后仍在后台运行的异步任务或独立子代理面板；
  - 子代理内部历史仅存在于当次调用内存中，**零落盘至主聊天库 `conversation_entries`**；对主对话而言，一次 `explore` 调用按标准成对 `ToolCallContent` + `ToolResultMessage` 事务提交，完全兼容现有 `continue` 恢复与历史回溯语义。
- **严格只读工具子集与防递归**：
  - 子代理可用工具严格取「当前运行有效能力 ∩ 7 枚内置只读叶工具（`find_files`、`read`、`search_files`、`web_fetch`、`search_history`、`search_memories`、`get_local_time`）」；
  - 严禁装配任何工作区写入/删除（`write`、`edit`、`delete_file`）、记忆写入（`save_memory`、`archive_memory`）、宿主命令（`bash`）或未来外部写工具，且严禁装配 `explore` 自身，彻底杜绝递归调用。
- **V1 免嵌套人工审批（Fail-Closed）**：
  - 子代理内部运行不连接人工审批通道（`approval_gate=None`）；
  - 若在子代理内触发需要人工审批的动作（例如在污点状态下试图抓取非本轮用户原文提供的 URL 的 `web_fetch`），立即按安全默认拒绝并反馈给子代理，令其停止重复尝试、基于已掌握事实收敛总结，并将受限链接交回主角色向用户确认。
- **自动暴露（不新增能力域或界面开关）**：
  - 不新增 `CapabilityDomain` 枚举值，也不在设置页或角色页新增子代理开关；
  - 当且仅当当前运行的全局有效能力实际启用了 `workspace_read`（且解析出有效工作区）或 `web` 任一外部读取域时，系统自动装配 `explore`；纯聊天或未开启任何外部只读能力时不暴露。
- **双向污点单调传递与数据围栏**：
  - **父 → 子（防污点洗白）**：若父运行在调用 `explore` 前已处于 `tainted` 状态，子代理必须以 `initial_tainted=True` 启动，并严格只继承父运行本轮用户消息的 `user_provided_urls`（不从 `explore` 工具参数文本提取免审 URL）；
  - **子 → 父（防间接注入）**：只要子代理内部从 `workspace`（`find_files` / `read` / `search_files`）或 `external`（`web_fetch`）工具取得了输出，其返回给主代理的结论必须单调继承对应最高非信任等级（`trusted < workspace < external`）：
    - 仅用纯可信工具（`search_memories` / `search_history` / `get_local_time`）：返回 `content_trust="trusted"`，不染污父运行，不包裹 XML 标签；
    - 触碰 `workspace` 输出且无 `external` 输出：返回 `content_trust="workspace"` 与 `untrusted=True`，染污父运行 `RunSecurityState`，不包裹 `<untrusted_content>`（与直接调用 `read` / `search_files` 保持一致）；
    - 触碰 `external` 输出（即使混用工作区/可信工具）：返回 `content_trust="external"` 与 `untrusted=True`，染污父运行，且非错误正文包裹 `<untrusted_content source="explore">` 数据围栏（转义内嵌闭合标签，与 `web_fetch` 一致）；
  - 持久化 `ToolResultMessage.metadata["untrusted"] = True` 使主对话「停止后继续（`continue`）」自动继承污点状态。
- **模型复用、局部预算与触发自律**：
  - **模型**：V1 直接复用当前主会话 `Model`（架构层保留可注入独立 `subagent_model` 的接口，暂不做界面双模型配置）；
  - **预算**：单次 `explore` 内部最多 **6 轮**模型请求（若运行至第 6 轮则剥离工具强制收敛总结），输出上限 **6000 字符**；不启用 `Pre-Compaction Flush` 与 L2 摘要压缩；
  - **停止穿透**：主运行收到停止请求时，`StopSignal` 必须即时级联终止子代理内模型流与在途只读工具；
  - **自律指引**：在主角色系统指令中（仅当 `explore` 暴露时）引导角色在多文件浏览、长网页阅读或跨源查证等会产生大量噪音时委派 `explore`，读取单一已知短文件或查时间/单条记忆时直接调用原工具，避免无谓延迟与 Token 开销。
- **轨迹观测、零正文隐私与前端复用**：
  - 保持 `traces.sqlite3` 的 `TRACE_SCHEMA_VERSION = 1` 与默认 `capture_content=False` 零正文契约，在父 `execute_tool:explore` 跨度下记录嵌套子跨度，并准确计入父运行 Token 总消耗（零重复计数），且不让子代理局部结束状态劫持父运行 `stop_reason`；
  - V1 界面复用聊天流现有折叠工具调用卡片，通过 `ToolExecutionUpdateEvent` 实时预览子代理推进阶段（轮次与子动作意图），不新增侧边子任务面板。

---

## 明确排除项（Non-Goals）

- 不引入支持工作区写操作、删除文件或执行 `bash` 命令的可写/命令型 Subagent。
- V1 不支持子代理内部挂起弹出人工审批卡片（嵌套 HITL 审批流）。
- V1 不支持多子代理并发调度，也不支持 `explore` 工具返回后仍在后台运行的异步子代理（维持 [ADR 0007](adr/0007-bounded-tool-loop.md) 无后台游离工具契约）。
- 不做跨角色相互委派/多角色聊天协作（Role-to-Role）。
- 不在设置或角色配置界面新增 Subagent 独立模型选择器、Subagent 开关或独立的子任务管理侧边栏。
- 不做 `virtualmate-v6.sqlite3` 到 `v7` 的自动旧库数据迁移。
- 不更改 `traces.sqlite3` 的 `TRACE_SCHEMA_VERSION = 1` 与默认 `capture_content=False` 零正文隐私边界。

---

## 验收标准

### 切片 1：角色权限去标签化与全局开关收口

1. **存储与模型收口**：`virtualmate-v7.sqlite3`（`SCHEMA_VERSION = 7`）中 `roles` 表仅存纯粹人设字段（彻底移除 `capabilities` / `preset` / `enabled_domains` / `workspace_dir`）；全局能力开关与工作区统一由 `GlobalCapabilitySettings` 持久化并直接投影至 `RunPermissionPolicy`，工作区解析遵循「`VIRTUALMATE_PROJECT_ROOT` > 全局默认 > 未配置」，且全局工作区目录失效时运行时 fail-closed 禁用工作区工具、设置读取不崩溃。
2. **协议与前端清理**：桌面协议与 React 界面彻底移除角色预设下拉框、按角色能力勾选框与角色工作区目录配置；新建与编辑角色只包含纯粹人设字段（名称、灵魂、简介、关系与称呼、说话示例、头像），全局设置文案准确反映全部角色共用全局能力开关与工作区目录。
3. **全量门禁**：`scripts/verify.py --fast` 与桌面角色/权限 E2E 测试全部通过，代码与现行文档中无残留 `RoleCapabilityPreset` / `companion` / `developer` 废弃概念引用。

### 切片 2：V1 同步只读子代理（`explore`）

1. **自动暴露与工具边界**：仅在 `workspace_read`（配有效工作区）或 `web` 任一域启用时向主角色暴露 `explore`，且按固定规范序稳定排布；子代理内部工具严格限于「父有效域 ∩ 7 枚只读叶工具」，不包含写/命令/记忆写工具与 `explore` 自身。
2. **安全隔离、双向污点与免嵌套审批**：父运行已污点时子代理继承 `initial_tainted=True` 且不扩大 `user_provided_urls`；子代理在污点状态下试图抓取非用户 URL 的 `web_fetch` 时因 `approval_gate=None` 立即 fail-closed 拒绝并收敛收尾；子代理触碰 `workspace` / `external` 输出后按最高可信度回传父运行、`external` 正文包裹 `<untrusted_content source="explore">`、父级 `RunSecurityState` 标为 `tainted`（同轮后续 `bash` 触发污点警示），且 `chat.continue` 自动继承污点。
3. **预算控制、取消清理与无污染持久化**：子代理最多 6 轮模型请求（第 6 轮剥离工具收尾）、输出截断 `<= 6000` 字符、不触发 `Pre-Compaction Flush` 或主对话 L2 压缩；中途点击停止立即级联中断子代理并完整提交主对话成对历史，主 `conversation_entries` 不写入子代理内部轮次。
4. **嵌套轨迹与实时进度**：`RunTrace.validate_invariants()` 与树形拓扑校验通过，`traces.sqlite3` 正确记录嵌套父子跨度且无外键/时间序违例；默认 `capture_content=False` 下所有嵌套跨度均保持 `payload=None` 与零正文 `attributes`；总 Token 准确汇总无重复计数，子代理局部异常不误改父运行 `stop_reason`；运行中通过 `ToolExecutionUpdateEvent` 推送经脱敏的子阶段进度。
