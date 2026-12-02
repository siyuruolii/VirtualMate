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

应用默认使用 DeepSeek 兼容接口和 `deepseek-flash`。凭据由后端从进程环境读取。创建角色时必填名称和灵魂设定（身份、性格、语气和价值倾向），还可选填一句话简介（仅用于聊天顶部与角色概览展示，不发给模型）、与你的关系与称呼、说话示例以及本地头像图片（PNG/JPG/WebP，不超过 2 MiB）。每个角色有一个持续聊天窗口。切换角色或重新打开应用后，可以继续原来的聊天。

选择角色后，点击右上角「角色卡」可随时查看完整角色设定；当角色空闲时可编辑设定、更换或移除头像（保存后从下一轮回复起生效），也可通过行内二次确认删除角色并级联清空该角色的聊天记录、记忆与托管头像文件。角色正在回复时仍可查看角色卡，但暂不可编辑或删除。

用户消息在请求模型前保存，助手回复逐段出现。点击「停止」后，界面显示「正在停止」，已收到的内容保留为中断回复。「继续」会基于现有历史生成一条新回复；模型在输出前失败时可「重试」。切换角色后，之前角色的回复可在后台继续生成。正常关闭应用会尝试取消活动回复并保存已收到的内容。

界面按 SQLite 中的统一只增记录流 `conversation_entries` 展示 100% 原始历史。Harness 每次运行按完整时间线重放既有上下文事实，并在上下文达到模型自适应高水位线时分两层治理：第一层仅在模型上下文副本中将过旧且超长的历史工具结果折叠为结构化元数据占位（持久化 `tool_result_pruned` 事实），第二层在达到窗口 `75%` 水位（封顶 `160K`）时生成滚动摘要并落盘 `compaction` 事实，折叠早期对话而保持界面完整记录；可通过环境变量 `VIRTUALMATE_MODEL_CONTEXT_WINDOW`（正整数 token 数）覆盖模型上下文窗口。模型请求弹性支持通过环境变量 `VIRTUALMATE_MODEL_TIMEOUT_SECONDS`（正浮点数，默认 `90.0` 秒，控制分段 HTTP 读取超时）与 `VIRTUALMATE_MODEL_MAX_RETRIES`（`0..5` 闭区间整数，默认 `2`，控制首字输出前可重试错误的最大指数退避重试次数）调节（详见[模型与运行弹性设计](design/resilience.md)）。曾中断的回复也会在模型副本中标明，独立轨迹库记录实际选用的消息/记忆 ID 与裁剪、压缩统计（默认零正文落盘）。

选择角色后，点击右上角「角色记忆」可管理当前角色的记忆（支持分类、检索词 `keywords`、`pinned` 置顶、近期便签 `note` 时效、软归档/恢复与手动物理删除，更新保留原 ID）。日常对话中，模型也通过受控记忆工具（`save_memory`、`archive_memory`、`search_memories`、`search_history`）以及主动摘要压缩前的 `Pre-Compaction Flush` 协同更新与淘汰记忆，并由用户可通过界面主动触发可取消的分批记忆整理（`memories.consolidate` / `memories.consolidate_cancel`）。角色空闲时才可写入或整理记忆，且所有被模型替代或淘汰的条目一律进入「已归档」安全网供随时恢复。

## 工作区、网页工具与三层权限治理

内置 13 枚工具分属 6 个能力域，运行前由「应用全局开关（`settings.get`/`settings.update`）× 角色能力配置（`companion`/`assistant`/`developer`/`custom`）× 运行期 HITL 审批」三层正交求值（设计见[工具体系、安全护栏与权限架构设计](design/tools-and-permissions.md)）：

- **工作区目录解析优先级**：`role.capabilities.workspace_dir`（角色独立目录） > 环境变量 `$env:VIRTUALMATE_PROJECT_ROOT`（自动映射为 `<root>/.virtualmate/workspace`） > 全局默认工作区 `default_workspace_dir` > `None`（无可用工作区时自动剔除工作区读写与宿主命令工具，可在全局设置面板查看 `VIRTUALMATE_PROJECT_ROOT` 覆盖提示）。角色正在回复或处于待审批状态时锁定能力配置与工作区目录编辑。
- **只读与写入工作区工具（`workspace_read` / `workspace_write`）**：`find_files` 列出普通文件（跳过符号链接、重解析点、敏感路径与 `.virtualmate_trash/`）；`search_files` 检索文本或正则；`read` 按行读取 UTF-8 文本（单文件上限 8 MiB，每次最多返回 2,000 行 / 50 KiB）；`write` 与 `edit` 执行受控创建覆盖与精确替换；`delete_file` 仅允许原子将工作区内单个非敏感常规文件软删移入 `<workspace_root>/.virtualmate_trash/`，且每次必须经界面行内审批确认。
- **公开网页工具（`web`）**：`web_fetch` 优先发起 `Accept: text/markdown` 协商并用标准库清洗 HTML，连接前与逐跳重定向强制执行 DNS/IP 钉扎防 SSRF 护栏（拦截内网、回环、`169.254.169.254` 等非公网地址与 IPv4 映射 IPv6）；触发污点后，非本轮 `UserMessage` 原文精确 URL 的抓取将自动升级为人工审批。
- **`bash` 宿主命令工具（`host_command`）**：全局总闸 `host_command_enabled` 默认保守关闭；开启并授权后每次执行前弹出突出展示原始 `command` 与解析后 `cwd`（及可选污点警示）的行内非阻塞审批卡，并剥离常见云/AI/Git 凭据环境变量且硬拦截敏感路径与灾难/挂死命令。[宿主命令工具](adr/0008-host-command-tool.md)

## 数据与兼容

持续聊天、全局设置与角色记忆使用 Electron 用户数据目录中的 `virtualmate-v6.sqlite3`（`SCHEMA_VERSION = 6`，含 `app_settings` 全局开关表、`roles.capabilities`、统一只增 `conversation_entries`、CJK FTS5 索引与 `role_memories` 表，详见 [ADR 0010](adr/0010-unified-conversation-entries.md)、[ADR 0011](adr/0011-memory-governance-and-history-recall.md) 与 [Tools & Permissions v6 设计](design/tools-and-permissions.md)）。Windows 默认目录为 `%APPDATA%/virtualmate-desktop/`，托管头像文件位于该目录的 `avatars/`，运行轨迹位于该目录的 `traces.sqlite3`。使用 `VIRTUALMATE_DATA_DIR` 可以指定其他目录。新文件从空库开始，原 `virtualmate.sqlite3` 至 `virtualmate-v5.sqlite3` 及历史评估证据保留在原处。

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
