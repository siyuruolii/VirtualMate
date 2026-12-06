# 在本机运行 VirtualMate

需要 Python 3.13、`uv` 和 Node.js 24。当前从源码运行桌面应用。

```powershell
uv sync --locked
npm ci
$env:OPENAI_API_KEY = '<你的本机凭据>'
$env:OPENAI_BASE_URL = 'https://api.deepseek.com'
$env:OPENAI_MODEL = 'deepseek-flash'
npm start
```

应用默认以环境变量配置的 DeepSeek 兼容接口（`deepseek-flash`）作为兜底；同时支持直接在界面 **「全局设置 -> 模型」** 中添加、测试并切换多个 OpenAI 兼容模型（设计见[模型设置设计决策](decisions-model-settings.md)与[模型设置与运行时动态切换架构设计](design/model-settings.md)）。桌面界面采用统一柔和浅色三栏布局（`36px` 一体化标题栏 + `56px` 左侧导航轨「聊天 / 角色中心 / 全局设置」+ `260px` 侧边栏 + 主工作区；设计决策与架构见 [UI 设计决策](decisions-ui.md) 与 [桌面端 UI 重构设计](design/ui-redesign.md)）。每个角色拥有一个持续聊天窗口，切换角色或重新打开应用后均可继续原对话。

在「聊天」侧边栏可按关键字搜索角色，并查看基于 `chat.previews` 的最新消息摘要与相对时间（无消息时回退展示角色一句话简介）。在「角色中心」点击「+ 新建」可创建角色，必填名称和灵魂设定（身份、性格、语气和价值倾向），还可选填一句话简介（仅用于聊天顶部与角色概览展示，不发给模型）、与你的关系与称呼、说话示例以及本地头像图片（PNG/JPG/WebP，不超过 2 MiB）。选中角色后，顶部 Hero 卡片支持即时预览更换或移除头像；可在「资料」标签页行内编辑设定（「保存」后从下一轮回复起生效、「重置」恢复已保存内容、底部行内二次确认删除角色并级联清空聊天记录、记忆与托管头像），或点击「去聊天」直接进入对话。角色正在回复或处于待审批状态时仍可查看资料，但暂不可编辑或删除。

用户消息在请求模型前保存，助手回复逐段出现；消息流按 5 分钟阈值展示居中时间戳分割线与左右头像气泡。聊天输入区支持通过 `+` 按钮选择、`Ctrl+V`/`Cmd+V` 粘贴与拖拽添加最多 4 张图片（PNG / JPEG / WebP / GIF，单张原始数据上限 20 MiB；支持纯图片或图文混发），提供待发缩略图预览条；若当前聊天模型未开启视觉且未选择独立识图模型，输入区展示内联提示并禁用发送；已发送图片在用户气泡以缩略图网格展示并支持点击 Lightbox 放大查看，侧栏摘要对纯图片消息展示 `[图片]`（仅最新一轮用户图片在发往模型时带图，更早历史轮次自动退化为文本占位；设计见[聊天框直接发送图片设计决策记录](decisions-chat-images.md)与[聊天发图架构设计](design/chat-images.md)）。输入框在空闲时支持 `Enter` 发送、`Shift+Enter` 换行（带输入法组合输入防误发守卫）；**运行中或记忆整理期间输入框保持解锁**（仅暂不支持图片附件并在粘贴/拖拽附图时展示提示）：运行中按 `Enter`（或点击「排队」）将纯文本加入 `PendingInputsBar` 内存待发队列按 FIFO 顺序续接，按 `Ctrl+Enter` / `Cmd+Enter`（或点击「转向」）立即发起轮间转向（多工具批次在当前工具完成后跳过剩余工具并在下一轮注入，若存在挂起审批卡则自动拒绝审批并继续）；记忆整理期间支持 `Enter` /「排队」预约后续回复；点击「停止」或运行异常结束时若仍有待发消息，队列自动暂停并保留条目，支持在 `PendingInputsBar` 中行内编辑、切换「转向 / 排队」模式、单条撤回、清空或点击「立即发送」恢复（详见[轮间转向与排队续接设计决策](decisions-mid-run-steering.md)）。底栏左侧在「上下文与 Token 用量」状态条旁提供 **`ModelPicker` 快捷模型切换浮层**（支持实时切换全局「聊天模型」、「思考强度（关闭 / 低 / 中 / 高）」与「识图模型（沿用聊天模型或指定独立视觉模型）」，并通过「管理模型」直达设置页；运行中对话保持本轮冻结配置，新选择自下一轮生效，且底栏上下文窗口容量与压缩阈值立即同步刷新）。点击「上下文与 Token 用量」可展开向上详情浮层，实时展示上下文窗口占用（优先使用最近压缩点后的实测 `input_tokens`，否则回退估算值）、75%（封顶 `160K`）压缩水位与次数、最近与累计输入/输出/缓存命中率以及当前模型名称。点击「停止」后，界面显示「正在停止」，已收到的内容保留为中断回复。「继续」会基于现有历史生成一条新回复；模型在输出前失败时可「重试」。切换角色后，之前角色的回复可在后台继续生成。正常关闭应用会尝试取消活动回复并保存已收到的内容。

界面按 SQLite 中的统一只增记录流 `conversation_entries` 展示 100% 原始历史。Harness 每次运行按完整时间线重放既有上下文事实，并在上下文达到模型自适应高水位线时分两层治理：第一层仅在模型上下文副本中将过旧且超长的历史工具结果折叠为结构化元数据占位（持久化 `tool_result_pruned` 事实），第二层在达到窗口 `75%` 水位（封顶 `160K`）时生成滚动摘要并落盘 `compaction` 事实，折叠早期对话而保持界面完整记录；可通过环境变量 `VIRTUALMATE_MODEL_CONTEXT_WINDOW`（正整数 token 数）覆盖模型上下文窗口。模型请求弹性支持通过环境变量 `VIRTUALMATE_MODEL_TIMEOUT_SECONDS`（正浮点数，默认 `90.0` 秒，控制分段 HTTP 读取超时）与 `VIRTUALMATE_MODEL_MAX_RETRIES`（`0..5` 闭区间整数，默认 `2`，控制首字输出前可重试错误的最大指数退避重试次数）调节（详见[模型与运行弹性设计](design/resilience.md)）。曾中断的回复也会在模型副本中标明，独立轨迹库记录实际选用的消息/记忆 ID 与裁剪、压缩统计（默认零正文落盘）。

在「角色中心」选中角色并切换到「记忆」标签页，可管理当前角色的记忆（支持分类、检索词 `keywords`、`pinned` 置顶、近期便签 `note` 时效、软归档/恢复与手动物理删除，更新保留原 ID）。日常对话中，模型也通过受控记忆工具（`save_memory`、`archive_memory`、`search_memories`、`search_history`）以及主动摘要压缩前的 `Pre-Compaction Flush` 协同更新与淘汰记忆，并由用户可通过界面主动触发可取消的分批记忆整理（`memories.consolidate` / `memories.consolidate_cancel`）。角色空闲时才可写入或整理记忆，且所有被模型替代或淘汰的条目一律进入「已归档」安全网供随时恢复。

## 模型设置、全局设置二级分区与权限治理

「全局设置」面板采用左侧二级导航，分为 **「模型」** 与 **「能力与目录」** 两个分区：

- **「模型」分区**：全局管理最多 32 条 OpenAI 兼容模型配置（所有角色共享），支持 DeepSeek / OpenAI / Gemini / Claude / 通义千问 / 自定义 6 个供应商预设快速填充、可选自定义上下文窗口、`支持视觉（识图）` 与 `支持思考强度` 能力开关、API 密钥显隐与清除控制（已保存密钥仅回显如 `sk-***1234` 的脱敏提示）、一键「测试连接」探针（15 秒短超时并输出受控中文诊断与耗时）以及二次确认删除。当模型列表为空时自动回退环境变量配置并展示兜底摘要。
- **「能力与目录」分区**：内置 18 枚常驻业务工具（含 `web_search`、`spawn`、`task_output` 与 `task_stop`）及 1 枚条件暴露的延迟发现元工具 `tool_search`（无延迟工具时自动隐藏），分属 6 个能力域，运行前由「应用全局开关（`settings.get`/`settings.update`）× 运行期 HITL 审批与污点底线」求值，统一作用于全部角色（背景见[角色权限去标签化与只读子代理决策](decisions-subagent.md)、[通用子代理工具（spawn）设计决策记录](decisions-spawn.md)、[文件系统工具与工作区/白名单决策](decisions-filesystem-tools.md)、[工具体系 v2 设计决策记录](decisions-tools-v2.md)与[后台任务、事件收件箱与自主唤醒设计决策记录](decisions-background-tasks.md)）；同时提供可选的「运行轮次限制」（`max_model_requests`：`1..1000` 整数或留空不限，主对话默认不设硬上限，自主事件唤醒 `wakeup` 始终受 `min(configured, 24)` 安全网保护，通用子代理 `spawn` 同步默认 `12` 轮、后台默认 `24` 轮，均受配置上限 `min(configured, default)` 约束）：

- **每角色工作区优先级与全局目录白名单**：环境变量 `$env:VIRTUALMATE_PROJECT_ROOT`（自动映射为 `<root>/.virtualmate/workspace`） > 角色自定义工作区 `role.workspace_dir`（可在创建/编辑角色时配置，若外部目录失效则 fail-closed 返回 `None`）> 角色专属托管默认工作区 `<data_dir>/workspaces/<role_id>/`（清空自定义目录即恢复默认；删除角色仅清理托管默认目录，绝不触碰任何自定义外部目录）。全局设置面板提供 `allowed_directories` 全局信任目录白名单（最多 32 个已存在绝对目录），并展示 `VIRTUALMATE_PROJECT_ROOT` 覆盖提示。角色正在回复或处于待审批状态时锁定角色编辑与删除。
- **只读与写入文件工具（`workspace_read` / `workspace_write`）**：`list_dir` 单层浏览目录直属子项；`glob` 广度优先按模式查找文件（默认忽略 `.git`、`node_modules`、`.venv` 等噪声目录）；`grep` 检索文本或正则；`read_file` 按行流式读取文本（支持 `N→` 行号、每次最多 400 行 / 50 KiB、突破 8 MiB 整文件限制并支持游标续读与 20,000 字符超长单行分页），同时基于文件头魔数支持本地 `PNG/JPEG/WebP/GIF` 位图读取——由当前激活模型视觉能力、独立 `vision_model_id` 与环境变量兜底 `VIRTUALMATE_MODEL_VISION`（默认 `false`）共同决定：主模型支持视觉且未选独立识图模型时经 EXIF 校正、`1568px` 长边等比缩放与 `<= 2 MiB` 压缩编码后通过纯内存瞬态旁路直传多模态模型；主模型为纯文本但选定了独立识图模型时，通过 `ImageDescriber` 桥接调用该视觉模型提取客观文字描述传给主对话（支持中断，同样零 Base64 落库）；二者皆未开启时仅返回格式与尺寸元信息。4 枚只读工具可在全局开启后安全读取本机非敏感路径（词法与真实路径双层拦截凭据与 `.virtualmate_trash/`，读取后触发本轮本地污点 `local_tainted` 升级）。`write_file` 与 `edit_file`（支持 `replace_all`、保留 UTF-8 BOM/CRLF 并输出有界 unified diff）在「当前角色有效工作区 ∪ 全局 `allowed_directories`」内免审自动放行，区外写入则弹出高亮目标路径（及可选污点警示）的行内审批卡片；`delete_file` 仍严格限于当前角色有效工作区内软删至 `<workspace_root>/.virtualmate_trash/`，且每次必须经人工确认。
- **公开网页工具（`web`）**：`web_search` 默认零配置直连 Exa 公开 MCP 端点（`https://mcp.exa.ai/mcp`），支持通过环境变量 `VIRTUALMATE_WEB_SEARCH_PROVIDER`（`auto | exa | tavily | brave`，默认 `auto`）与 `TAVILY_API_KEY` / `BRAVE_API_KEY` 切换搜索源；`web_fetch` 优先发起 `Accept: text/markdown` 协商并用标准库清洗 HTML。全链路执行 DNS/IP 钉扎防 SSRF 护栏（拦截内网、回环、`169.254.169.254` 等非公网地址与 IPv4 映射 IPv6），同时支持系统代理与 `VIRTUALMATE_WEB_PROXY`（HTTP 转发与 HTTPS `CONNECT` 隧道）以及 `VIRTUALMATE_WEB_ALLOW_FAKE_IP`（默认开启，兼容 `198.18.0.0/15` TUN Fake-IP）；未触发本地文件/命令污点（`local_tainted=False`）时，`web_search` 与命中其结果 URL（`search_result_urls`）或本轮 `UserMessage` 原文 URL 的 `web_fetch` 可流畅免审执行，一旦触发 `local_tainted=True` 则后续 `web_search` 与非用户原文 URL 的 `web_fetch` 一律升级为人工审批。
- **`bash` 宿主命令工具（`host_command`）、`spawn` 子代理与后台任务**：全局总闸 `host_command_enabled` 默认保守关闭；开启并拥有有效工作区后支持 `bash` 显式双模式（默认 `background=False` 同步最长 `600s`，不自动转后台；显式 `background=True` 最长 `1800s`），通用子代理 `spawn` 在工作区读写、网页或有效命令域任一开启时自动暴露并支持 `research` / `scripting` / `general` 三档 Profile（`scripting` / `general` 实际授予 `bash` 时在启动前弹出一次性 L3 预审批卡，`general` 额外附带命令 + 联网组合风险警示，子代理内部 `bash` 免逐条弹窗但保留全部 D11 硬底线与 `local_tainted` 联网拦截；同步默认 `12` 轮、`<= 600s`，显式 `background=true` 默认 `24` 轮、`<= 1800s`）。后台 `bash` 与后台 `spawn` 共享每角色 `3` 并发上限，配套角色隔离且免二次审批的 `task_output` 与 `task_stop` 工具，及桌面端条件展示的后台任务状态条 `BackgroundTasksBar`（以 `后台命令` / `后台子代理` 类型标签区分展示并支持 `tasks.list` / `tasks.get` / `tasks.stop`）。任务完成后通过收件箱触发不产生伪造用户气泡的自主唤醒回复（后台子代理同时以 `trigger="subagent"` 记录独立零正文 `RunTrace`）；点击「停止回复」（`chat.stop`）仅中断主运行或同步 `spawn`，不停止运行中的后台任务；应用正常退出时先回收全部后台进程树与子代理协程，再关闭轨迹与业务数据库；冷启动静默将上次未完成的临时后台任务标记为 `interrupted`。[宿主命令工具](adr/0008-host-command-tool.md)、[通用子代理工具（spawn）架构设计](design/spawn.md)与[后台任务、事件收件箱与自主唤醒架构设计](design/background-tasks.md)

## 数据与兼容

持续聊天、全局设置、角色记忆、后台任务与事件收件箱使用 Electron 用户数据目录中的 `virtualmate-v9.sqlite3`（`SCHEMA_VERSION = 9`，含 `app_settings` 全局开关、目录白名单与非敏感模型元数据表、带可选 `workspace_dir` 的纯人设 `roles` 表、统一只增 `conversation_entries`（含对 UI 与 FTS5 不可见的 `kind = 'system_event'`）、CJK FTS5 索引、`role_memories`、`task_registry` 与 `inbox` 表，详见 [ADR 0010](adr/0010-unified-conversation-entries.md)、[ADR 0011](adr/0011-memory-governance-and-history-recall.md)、[ADR 0012](adr/0012-background-tasks-and-event-inbox.md)、[角色权限简化设计](design/subagent.md)、[文件系统工具与工作区/白名单架构设计](design/filesystem-tools.md)与[后台任务、事件收件箱与自主唤醒架构设计](design/background-tasks.md)）。模型 API 密钥绝不写入 SQLite 或轨迹库，而是由 Electron 主进程使用系统 `safeStorage`（不可用时回退本地编码并在设置页提示）加密持久化到数据目录下的 `model-secrets.json`，并在启动与变更时经主进程内部专用 `models.hydrate_secrets` 注入 Python 纯内存 `SecretVault`；向渲染进程开放的 `models.state` / `models.create` / `models.update` / `models.delete` / `models.select` / `models.test` IPC 仅返回 `has_api_key` 与脱敏 `api_key_hint`。Windows 默认目录为 `%APPDATA%/virtualmate-desktop/`，托管头像文件位于该目录的 `avatars/`，聊天发送的托管图片附件经 EXIF 校正、长边 `<= 1568px` 缩放与 `<= 2 MiB` 压缩后保存在 `attachments/`（SQLite `conversation_entries` 仅保存轻量 `ImageContent` 元数据，零 Base64 落库；渲染层通过受控只读协议 `virtualmate-attachment://file/<filename>` 读取，删角时级联清理并在启动时非递归回收孤儿附件），角色托管默认工作区位于 `workspaces/`，运行轨迹位于该目录的 `traces.sqlite3`。使用 `VIRTUALMATE_DATA_DIR` 可以指定其他目录。新文件从空库开始，原 `virtualmate.sqlite3` 至 `virtualmate-v8.sqlite3` 及历史评估证据保留在原处。

桌面请求按操作严格校验，拒绝缺失字段、非预期类型和多余字段。角色名称、`soul`、选填角色卡文本与记忆文本按字段裁剪首尾空白（空白选填文本归一化为 `null`），消息和工具结果保留原文。读取消息和发送请求均使用角色 ID。

Harness、流式模型适配器和 SQLite 统一使用 `UserMessage`、`AssistantMessage`、`ToolResultMessage`。`Model.stream` 异步输出模型事件，Harness 将其转换为关联 `run_id` 和稳定 `message_id` 的运行事件。应用层负责消息保存和收尾，Electron 订阅独立的通知通道。[流式运行验收](evaluations/streaming-v1.md)记录取消策略、接口迁移和复跑方式。

## 验证

```powershell
# 日常开发：静态检查、前端快速检查与全部非子进程 Python 单测
uv run --locked python scripts/verify.py --fast

# 完整回归：追加慢速子进程/评估测试与 Playwright Electron 桌面 E2E
uv run --locked python scripts/verify.py
```

本地与 CI 使用同一入口运行静态检查（模型分离、单工具单文件、`AgentEvent` 单点生成、docstring 覆盖、文档断链、`ruff`、Windows/Linux 双平台 `mypy`、`import-linter`、前端格式/lint/构建与渲染器单测），再按模式运行 Python 单测与桌面端到端测试。Linux CI 使用 `xvfb-run -a` 提供显示环境。评估套件与双模式验证约定见[观测与评估体系](evaluation.md)。
