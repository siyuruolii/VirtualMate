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

应用默认使用 DeepSeek 的兼容接口与 `deepseek-flash`。凭据由后端读取进程环境。界面支持创建角色、选择角色、新对话、发送消息和浏览历史。角色创建时填写名称和性格设定。发送失败时界面提示原因并保留输入。

选择角色后，点击右上角「角色记忆」，输入一段纯文本并点击「添加记忆」。保存后出现在当前角色的记忆列表，重启后仍可查看；点击「返回聊天」后可以开启新对话使用记忆。其他角色分别维护自己的记忆。每轮回复都读取当前保存的记忆，聊天中的偏好不会自动写入记忆。

每条记忆旁可点击「编辑」修改正文，保存后新对话使用更新后的内容；也可取消编辑。点击「删除」后需在该条记忆内确认，取消则保留。删除不影响旧聊天记录，旧对话仍可使用自身历史；新对话不再注入已删除的信息。查看或继续旧聊天不会自动恢复记忆。

默认数据库为 Electron 用户数据目录中的 `virtualmate.sqlite3`。Windows 的默认位置为 `%APPDATA%/virtualmate-desktop/`，运行轨迹位于该目录的 `traces/` 子目录。可通过 `VIRTUALMATE_DATA_DIR` 显式指定其他数据目录。应用每次启动读取同一个目录，角色卡和历史聊天在重启后恢复。

## 代码与验证入口

Python 位于 `src/virtualmate/`，React 位于 `src/renderer/`，Electron 位于 `src/desktop/`。Python 测试位于 `tests/`，Electron 端到端测试位于桌面模块的测试目录。

```powershell
uv run --locked python scripts/verify.py
```

该入口运行 Python 格式、lint、类型、架构与应用协议测试，再运行前端格式、lint、类型、构建和 Electron 端到端测试。Linux CI 使用 `xvfb-run -a` 提供显示环境。桌面测试通过实际 preload、主进程和 Python 协议调用应用，启动替代模型，并在临时目录保存数据后关闭重开。`VIRTUALMATE_MODEL_MODE=fixture` 用于这项离线验证。

桌面测试覆盖创建角色、两轮聊天、重启恢复、开启独立新对话、回看旧对话，以及缺少模型凭据时保留草稿。测试截图写到被 Git 忽略的 `test-results/desktop-chat.png`。

手动记忆的桌面测试覆盖添加、重启查看、跨会话注入、角色隔离、聊天不写记忆和 trace 元数据隐私。合成用例和判定标准见[记忆评估基线](evaluations/manual-memory-v1.md)，界面截图为 `test-results/desktop-memory.png`。替代模型的回复展示收到的角色设定、记忆和用户消息，供自动检查输入链路，仅在显式设置 `VIRTUALMATE_MODEL_MODE=fixture` 时启用。

编辑、删除的桌面回归额外验证取消操作、空内容拒绝、保存后重启、删除后的旧聊天保留和新对话隔离。五类评估及真实模型运行方式见[完整记忆评估 v2](evaluations/manual-memory-v2.md)。
