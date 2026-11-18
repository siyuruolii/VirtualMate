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

默认数据库为 Electron 用户数据目录中的 `virtualmate.sqlite3`。Windows 的默认位置为 `%APPDATA%/virtualmate-desktop/`，运行轨迹位于该目录的 `traces/` 子目录。可通过 `VIRTUALMATE_DATA_DIR` 显式指定其他数据目录。应用每次启动读取同一个目录，角色卡和历史聊天在重启后恢复。

## 代码与验证入口

Python 位于 `src/virtualmate/`，React 位于 `src/renderer/`，Electron 位于 `src/desktop/`。Python 测试位于 `tests/`，Electron 端到端测试位于桌面模块的测试目录。

```powershell
uv run --locked python scripts/verify.py
```

该入口运行 Python 格式、lint、类型、架构与应用协议测试，再运行前端格式、lint、类型、构建和 Electron 端到端测试。Linux CI 使用 `xvfb-run -a` 提供显示环境。桌面测试通过实际 preload、主进程和 Python 协议调用应用，启动替代模型，并在临时目录保存数据后关闭重开。`VIRTUALMATE_MODEL_MODE=fixture` 用于这项离线验证。

桌面测试覆盖创建角色、两轮聊天、重启恢复、开启独立新对话、回看旧对话，以及缺少模型凭据时保留草稿。测试截图写到被 Git 忽略的 `test-results/desktop-chat.png`。
