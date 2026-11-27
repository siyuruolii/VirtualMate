# 在本机运行 VirtualMate

需要 Python 3.13、uv 和 Node.js 24。当前从源码运行桌面应用。

```powershell
uv sync --locked
npm ci
$env:OPENAI_API_KEY = '<你的本机凭据>'
$env:OPENAI_BASE_URL = 'https://api.deepseek.com'
$env:OPENAI_MODEL = 'deepseek-flash'
npm start
```

应用默认使用 DeepSeek 兼容接口和 `deepseek-flash`。凭据由后端从进程环境读取。创建角色时必填名称和灵魂设定（身份、性格、语气和价值倾向），还可选填一句话简介（仅用于聊天顶部与角色概览展示，不发给模型）、与你的关系与称呼、说话示例以及本地头像图片（PNG/JPG/WebP，不超过 2 MB）。每个角色有一个持续聊天窗口。切换角色或重新打开应用后，可以继续原来的聊天。

选择角色后，点击右上角「角色卡」可随时查看完整角色设定；当角色空闲时可编辑设定、更换或移除头像（保存后从下一轮回复起生效），也可通过行内二次确认删除角色并级联清空该角色的聊天记录、记忆与托管头像文件。角色正在回复时仍可查看角色卡，但暂不可编辑或删除。

用户消息在请求模型前保存，助手回复逐段出现。点击「停止」后，界面显示「正在停止」，已收到的内容保留为中断回复。「继续」会基于现有历史生成一条新回复；模型在输出前失败时可「重试」。切换角色后，之前角色的回复可在后台继续生成。正常关闭应用会尝试取消活动回复并保存已收到的内容。

界面按 SQLite 中的统一只增记录流 `conversation_entries` 展示全部原始历史。Harness 每次运行按完整时间线重放既有上下文事实，并在总上下文达到模型自适应高水位线时，仅在发给模型的上下文副本中将过旧且超过 500 字符的历史工具结果正文折叠为结构化元数据占位（同时追加写入 `tool_result_pruned` 事实以支持重启后无损恢复，界面展示的原始历史始终完整保留）；可通过环境变量 `VIRTUALMATE_MODEL_CONTEXT_WINDOW`（正整数 token 数）显式覆盖模型上下文窗口以调整裁剪水位。曾中断的回复也会在模型副本中标明，trace 记录实际使用的消息和记忆 ID 与裁剪统计。

选择角色后，点击右上角「角色记忆」可查看、添加、编辑和删除手动记忆。更新保留原记忆 ID。后续回复只从记忆模块读入当前保存的内容；已写入聊天历史的信息仍随历史传给模型。聊天不会自动写入记忆。

## 工作区工具

在启动前设置 `$env:VIRTUALMATE_PROJECT_ROOT = 'C:\path\to\project'`。路径必须是已存在的绝对目录。所有角色共享其下的 `.virtualmate/workspace`，可手动创建，`write` 也会在首次写入时创建。未配置时不启用工作区工具。

`read` 按行读取 UTF-8 文本，`write` 创建或完整覆盖文件，`edit` 在单个文件内执行唯一匹配的精确替换。单文件处理上限为 8 MiB，`read` 每次最多返回 2,000 行和 50 KiB 正文。

`bash` 非交互执行本机命令，使用 `cwd`、`command` 和以秒计的 `timeout`。Windows 使用 PowerShell，macOS 使用 Zsh，Linux 使用 Bash。工作区须已存在，`cwd` 用 `.` 表示工作区根目录。命令以当前系统账号执行，并具备该账号的文件和网络权限。命令输出保留末尾至多 50 KiB。工具的参数和结果会保存到聊天历史，界面默认折叠。[宿主命令工具](adr/0008-host-command-tool.md)

## 数据与兼容

持续聊天使用 Electron 用户数据目录中的 `virtualmate-v4.sqlite3`（`SCHEMA_VERSION = 4`，统一只增 `conversation_entries` 表，详见 [ADR 0010](adr/0010-unified-conversation-entries.md)）。Windows 默认目录为 `%APPDATA%/virtualmate-desktop/`，托管头像文件位于该目录的 `avatars/`，运行轨迹位于该目录的 `traces.sqlite3`。使用 `VIRTUALMATE_DATA_DIR` 可以指定其他目录。新文件从空库开始，原 `virtualmate.sqlite3`、`virtualmate-v2.sqlite3`、`virtualmate-v3.sqlite3` 及历史评估证据保留在原处。

桌面请求按操作严格校验，拒绝缺失字段、非预期类型和多余字段。角色名称、soul、选填角色卡文本与手动记忆按字段裁剪首尾空白（空白选填文本归一化为 `null`），消息和工具结果保留原文。旧的同角色多对话命令已移除，读取消息和发送请求都使用角色 ID。

Harness、流式模型适配器和 SQLite 统一使用 `UserMessage`、`AssistantMessage`、`ToolResultMessage`。`Model.stream` 异步输出模型事件，Harness 将其转换为关联 run_id 和稳定 message_id 的运行事件。应用层负责消息保存和收尾，Electron 订阅独立的通知通道。[流式运行验收](evaluations/streaming-v1.md)记录取消策略、接口迁移和复跑方式。

## 验证

```powershell
uv run --locked python scripts/verify.py
```

本地与 CI 使用同一入口运行 Python 格式检查、lint、类型、架构检查与测试，再运行前端格式检查、lint、类型、构建和 Electron 端到端测试。Linux CI 使用 `xvfb-run -a` 提供显示环境。桌面测试通过正常 Electron 入口，在临时目录创建角色、发送消息、关闭重开并检查历史和记忆。评估定义及新旧版本的判定边界见[手动记忆 v3](evaluations/manual-memory-v3.md)。
