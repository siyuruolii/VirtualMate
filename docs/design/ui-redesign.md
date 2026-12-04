# 桌面端 QQ 风格聊天与统一角色中心（Role Hub）架构设计

Verified against: `main@3e62693` (2026-12-04)

上游产品决策、明确排除项与验收标准见 [桌面端 UI 设计决策记录](../decisions-ui.md)。相关架构与工程基线见 [首版架构](../architecture.md)、[桌面端运行指南](../desktop.md)、[领域术语](../../GLOSSARY.md)、[角色子系统架构设计](role.md)、[角色权限简化架构设计](subagent.md)、[长对话摘要压缩架构设计](compaction.md)、[工程协作与记录](../engineering-workflow.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 架构取舍与模块接缝

| 决策点 | 选定方案 | 备选方案与淘汰原因 | 已接受成本 / 风险 |
| --- | --- | --- | --- |
| **会话预览与上下文统计数据源** | 保持 `virtualmate-v7.sqlite3` 零 DDL 变更；新增只读 `chat.previews` RPC（`Conversations.latest_previews`）与 `ChatHistory.context_stats` 只读投影 | 在 `conversations` 表新增缓存列或引入 `v8` 迁库（需要重置开发库并增加写路径维护复杂度） | 每次加载列表/切换角色时执行一次轻量索引查询与内存时间线投影（单角色毫秒级） |
| **模型位置与静态边界合规** | `ConversationPreview` 放在 [entry.py](../../src/virtualmate/conversations/entry.py)，`ContextStats` 放在 [chat.py](../../src/virtualmate/application/chat.py) | 放在 `repository.py` 或 `_timeline.py`（违反 `verify_repository_classes` 禁止在持久化模块定义模型类的 AST 门禁） | 严格遵守 `lint-imports` 与 `verify_repository_classes`，零跨层依赖 |
| **前端导航状态建模** | 正交状态：`section`（`"chat" \| "roles" \| "settings"`）+ `previousSection` + `roleHubMode`（`"detail"` 含 `profile \| memory` 或 `"create"`） | 单一扁平 `ViewMode` 联合类型（无法自然保留「角色中心」内部子页与从「设置」返回来源页） | `App.tsx` 多维护 2 个小状态字段，换来清晰的三栏联动与零路由库依赖 |
| **角色详情/编辑组件收口** | 删除 `src/renderer/roles/RoleDetail.tsx`，统一由 `RoleHubPanel`（Hero 卡 + `资料`/`记忆` tab）+ `RoleProfileEditor`（`key={role.id}`）承担 | 保留“只读详情页 → 点击编辑切表单页”双视图（增加一次多余点击且与 QQ/Role Hub 卡片心智割裂） | 需更新依赖旧两步编辑按钮的桌面 E2E 用例选择器 |
| **上下文占用口径** | 优先取最近一次压缩之后最新 `AssistantMessage.usage.input_tokens`（实测），缺失时回退 `ContextStats.active_estimated_tokens`（估算） | 全程仅估算（忽略服务端真实计费输入及提示词缓存）或全程仅用 `usage`（压缩刚完成或首轮前为空） | 压缩后若尚未发新请求会显示估算值并在浮层明确标注「估算」 |

---

## 2. 统一柔和浅色设计令牌（`src/renderer/tokens.css`）

在 `src/renderer/main.tsx` 中先于 [style.css](../../src/renderer/style.css) 导入 `src/renderer/tokens.css`，并令 [memory.css](../../src/renderer/role-memory/memory.css) 与 `style.css` 统一消费 CSS 自定义属性：

| 语义分组 | 令牌与值 | 用途 |
| --- | --- | --- |
| **壳层与表面** | `--titlebar-height: 36px`、`--bg-rail: #eef0f7`、`--bg-list: #f6f7fb`、`--bg-canvas: #f9f7fb`、`--bg-surface: #ffffff`、`--bg-surface-hover: #f1f3fa`、`--bg-selected: #ffffff` | 标题栏、左侧导航轨、侧边栏、主画布与白色卡片表面 |
| **文字与分割线** | `--text-primary: #1f2433`、`--text-secondary: #5e667b`、`--text-muted: #8d95aa`、`--border-subtle: #e6e9f2`、`--border-strong: #d5dae8` | 主/次/弱化文本与细分割线 |
| **强调与消息气泡** | `--accent: #2f7cf6`、`--accent-hover: #226ae0`、`--accent-soft: #e8f2ff`、`--bubble-user: #e8f2ff`、`--bubble-assistant: #ffffff` | 主按钮、高亮态与用户/助手气泡底色 |
| **语义警示与状态** | 审批 `#fffbf2` / `#f0c46c`；危险与污点 `#fef2f4` / `#c93b55`；成功 `#eefaf3` / `#1f6642` | 工具审批卡、污点警示、安全删除与成功提示 |

---

## 3. Electron 一体化浅色标题栏与 IPC 接缝（[main.cjs](../../src/desktop/main.cjs)）

1. **窗口背景与平台一体化标题栏**：
   - `BrowserWindow` 初始化设置 `backgroundColor: "#f6f7fb"`，避免首帧闪烁。
   - `process.platform === "darwin"` 时使用 `titleBarStyle: "hiddenInset"`。
   - Windows/Linux 使用 `titleBarStyle: "hidden"` 与 `titleBarOverlay: { color: "#f6f7fb", symbolColor: "#4b556b", height: 36 }`，并调用 `window.setMenuBarVisibility(false)` 防止 `Alt` 键弹出旧式菜单栏。
2. **前端标题栏安全区（`src/renderer/layout/TitleBar.tsx`）**：
   - 顶栏高度锁定 `var(--titlebar-height)`（`36px`），设置 `-webkit-app-region: drag` 并在右侧预留不少于 `145px` 的内边距，避免 Windows 系统窗口控制按钮（`- □ ×`）遮挡任何品牌文本或交互控件；可点击元素显式设置 `-webkit-app-region: no-drag`。
3. **IPC 通道白名单**：`main.cjs` 的 `methods` 集合补充 `"chat.previews"`。

---

## 4. 后端只读契约（零 SQLite `v7` Schema 变更）

### 4.1 `ConversationPreview` 与 `chat.previews` RPC

- **领域模型（[entry.py](../../src/virtualmate/conversations/entry.py)，由 `virtualmate.conversations` 导出）**：
  ```python
  class ConversationPreview(BaseModel):
      model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
      role_id: str
      preview_text: str | None = None
      last_message_at: str | None = None
  ```
- **只读聚合查询（[conversations/repository.py](../../src/virtualmate/conversations/repository.py)）**：
  - 新增 `Conversations.latest_previews() -> dict[str, ConversationPreview]`：联表 `conversations` 与 `conversation_entries`，筛选 `kind = 'message'` 且 `json_extract(ce.payload, '$.role') IN ('user', 'assistant')` 的记录，取每个 `role_id` 的最高 `position` 行（自动跳过中间 `tool` 结果消息）。
  - 使用 `message_adapter.validate_json` 安全反序列化：合并 `TextContent` 文本并折叠空白（`" ".join(raw.split())`），若长度 `> 80` 则截断为 `collapsed[:79] + "…"`（总长 `<= 80`）；若无文本但包含 `ToolCallContent`，回退为 `"[工具调用]"`；否则为 `None`。无用户/助手消息的角色从返回字典中省略。
- **协议与分发（[protocol.py](../../src/virtualmate/desktop/protocol.py)、[__main__.py](../../src/virtualmate/desktop/__main__.py)）**：
  - `Request.method` 扩展 `"chat.previews"`，`Result` 联合类型扩展 `dict[str, ConversationPreview]`；分发层校验无参空载荷并返回 `conversations.latest_previews()`。

### 4.2 `ContextStats` 与 `ChatHistory.context_stats`

- **只读统计模型（[chat.py](../../src/virtualmate/application/chat.py)，由 `virtualmate.application` 导出）**：
  - `ContextStats`（`ConfigDict(strict=True, extra="forbid", frozen=True)`）：
    - `model_name: str | None = None`
    - `context_window_tokens: int`
    - `compaction_trigger_tokens: int`
    - `compaction_count: int = 0`
    - `last_compaction_position: int | None = None`
    - `active_estimated_tokens: int = 0`
  - `ChatHistory` 新增可选字段 `context_stats: ContextStats | None = None`。
- **模型窗口注入与时间线投影**：
  - `Chat.__init__` 接收可选 `model_name: str | None = None` 与 `context_window_tokens: int | None = None`（缺省时调用 `virtualmate.agent.resolve_model_context_window(model_name)`），由 [__main__.py](../../src/virtualmate/desktop/__main__.py) 将当前配置模型与覆盖窗口注入 `Chat(...)`。
  - `Chat.history(role_id)` 复用 `_project_runtime_timeline(timeline)`：统计 `CompactionEntry` 数量与最高压缩 `position`（`last_compaction_position`），按 `CompactionPolicy.from_context_window(...)`（默认 `75%` 水位、封顶 `160K`）计算 `compaction_trigger_tokens`，并通过 `virtualmate.agent` 公开出口的 `tokens_from_units`、`estimate_message_token_units` 与 `estimate_text_tokens` 核算 `projection.active_history`（及 `projection.initial_compaction.summary`）的 `active_estimated_tokens`。

---

## 5. 前端组件架构、状态流与纯函数接缝

### 5.1 组件职责划分

```text
src/renderer/
├── tokens.css                 # 统一柔和浅色 CSS 设计令牌
├── style.css                  # 三栏布局、标题栏、QQ 气泡、ContextUsageBar 与 Role Hub 样式
├── main.tsx                   # 按 tokens.css -> style.css 顺序挂载
├── api.ts                     # ConversationPreview、ContextStats、api.chatPreviews() 与 history 扩展
├── App.tsx                    # 正交导航状态、previews / contextStatsByRole 同步与生命周期协调
├── layout/
│   ├── TitleBar.tsx           # 36px 一体化浅色拖拽标题栏（避让右侧系统按钮）
│   └── NavRail.tsx            # 56px 左侧主导航轨（聊天 / 角色中心 / 全局设置）
├── chat/
│   ├── ChatSidebar.tsx        # 聊天侧边栏（角色搜索、+ 新建、排序预览与相对时间）
│   ├── ChatPanel.tsx          # QQ 聊天气泡区、时间分割线与 IME 守卫输入区
│   ├── ContextUsageBar.tsx    # 输入区底栏颜色分级状态条与「上下文与 Token 详情」向上浮层
│   ├── timeFormat.ts          # 相对时间、5 分钟分割线判定与前端消息预览提取纯函数
│   ├── usage.ts               # computeChatUsageMetrics（实测/估算切换与缓存命中率）与紧凑 Token 格式化
│   ├── state.ts               # 消息流与活动运行状态归约
│   └── state.test.mjs         # 状态归约、timeFormat 与 usage 纯函数单测
├── roles/
│   ├── RoleSidebar.tsx        # 角色中心侧边栏（+ 新建 与全部角色卡片列表）
│   ├── RoleHubPanel.tsx       # Hero 头像卡 + 资料/记忆 tabs + 去聊天/重置/保存 + 锁定提示
│   ├── RoleProfileEditor.tsx  # 行内分块资料编辑卡与行内二次确认安全删除（key={role.id} 隔离草稿）
│   ├── RoleForm.tsx           # 角色中心创建模式表单
│   └── RoleAvatar.tsx         # 沙盒头像与首字配色兜底（sm / md / lg）
├── role-memory/
│   ├── MemoryPanel.tsx        # 嵌入角色中心「记忆」标签页（保留 aria-label="角色记忆管理"）
│   ├── MemoryItem.tsx
│   └── memory.css             # 适配 tokens.css 浅色体系
└── settings/
    └── SettingsPanel.tsx      # 浅色卡片化的全局能力开关与默认工作区设置
```

### 5.2 正交状态同步与实时更新（[App.tsx](../../src/renderer/App.tsx)）

1. **启动加载**：并行拉取 `roles.list`、`chat.previews`、`chat.pending_approvals` 与 `settings.get`，若存在角色则选中首项并拉取其 `chat.history`。
2. **预览实时同步**：
   - `syncHistory` 与 `onChatUpdate` 收到新 `user` 或 `assistant` `MessageEntry` 时，即时通过 `extractEntryPreview` 更新对应角色的 `previews[role_id]`，无需等待二次 RPC。
   - 创建或删除角色时同步维护 `previews` 与 `contextStatsByRole`。
3. **压缩后统计刷新**：当 `onChatUpdate` 收到 `compaction_end` 事件时，静默调用 `api.history(update.role_id)` 刷新 `contextStatsByRole[role_id]`，使状态条与详情浮层立即反映最新 `compaction_count`、`last_compaction_position` 与压缩后 `active_estimated_tokens`。
4. **草稿与运行锁隔离**：`RoleProfileEditor` 使用 `key={role.id}` 挂载以隔离跨角色表单草稿；角色存在 `active_run` 或 `pending_approval` 时，在 `RoleHubPanel` 顶部展示 `role="status"` 状态提示并禁用编辑与删除操作。

### 5.3 纯函数规则与 IME 防误发守卫

- **相对时间与分割线（`src/renderer/chat/timeFormat.ts`）**：
  - `formatSessionTime`：当天 `HH:mm`、昨天 `昨天 HH:mm`、7 天内 `周X`、同年 `MM/DD`、更早 `YYYY/MM/DD`。
  - `shouldShowTimeDivider`：前条为空或两条消息时间差 `>= 5 * 60 * 1000` ms 时渲染居中时间分割线（`formatMessageDividerTime`）。
- **用量归约（`src/renderer/chat/usage.ts`）**：
  - `computeChatUsageMetrics(entries, contextStats)` 查找 `entry.position > (contextStats?.last_compaction_position ?? 0)` 的最新非空 `AssistantMessage.usage`：命中时取 `usage.input_tokens` 并标记 `contextSource = "measured"`，否则取 `contextStats?.active_estimated_tokens ?? 0` 并标记 `contextSource = "estimated"`；同时汇总最新请求与整段对话累计的 `input_tokens`、`output_tokens`、`cached_tokens` 及缓存命中率（`formatCompactTokens` 格式化展示）。
- **输入法组合输入守卫（[ChatPanel.tsx](../../src/renderer/chat/ChatPanel.tsx)）**：
  - `textarea#message` 的 `onKeyDown` 仅在 `!e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229` 时触发发送，`Shift+Enter` 插入换行，避免中文/日文/韩文输入法上屏按键误提交消息。

---

## 6. 分层验证与 E2E 策略

1. **后端单测**：`tests/test_chat.py` 与 `tests/test_desktop.py` 验证 `Conversations.latest_previews`（空对话、跳过工具结果、多条取最新位置、80 字符截断、`[工具调用]` 兜底、删角级联清理）、`Chat.history().context_stats`（默认与自定义窗口、压缩后统计）以及 `chat.previews` 协议校验。
2. **渲染器纯函数单测**：[state.test.mjs](../../src/renderer/chat/state.test.mjs) 覆盖 `timeFormat.ts`、`usage.ts` 与 `state.ts` 归约逻辑，由 `npm run test:renderer` 执行。
3. **Playwright Electron 桌面 E2E（`src/desktop/tests/*.test.mjs`）**：
   - 严格遵守 [测试同步与防竞态约定](../engineering-workflow.md#测试同步与防竞态约定)（禁止 `waitForTimeout`，使用 `waitForCount` 与状态收敛断言）；
   - 通过语义无障碍标签验证三栏导航（`聊天` / `角色中心` / `全局设置`）、角色搜索与会话预览、QQ 气泡与 `Enter` 发送 / `Shift+Enter` 换行 / IME `isComposing` 拦截、`ContextUsageBar` 与浮层开关、Role Hub 行内编辑/保存/重置/安全删除/运行锁、记忆内嵌页以及浅色一体化标题栏无遮挡布局。
4. **全量门禁**：`uv run --locked python scripts/verify.py`（静态边界检查、`ruff`、双平台 `mypy`、`lint-imports`、`npm run check:fast`、全部 Python 单测与 Electron 桌面 E2E）。
