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

应用默认使用 DeepSeek 兼容接口和 `deepseek-flash`。凭据由后端从进程环境读取。创建角色时填写名称和灵魂设定（身份、性格、语气和价值倾向）。每个角色有一个持续聊天窗口。切换角色或重新打开应用后，可以继续原来的聊天。

用户消息在请求模型前保存。模型失败时，界面显示已保存的原消息和错误提示；收到的完整助手回复及其模型、用量和结束原因在回复结束后保存。界面按 SQLite 中的线性记录展示全部历史。当前 Harness 使用该角色的完整消息序列作为模型上下文，trace 记录实际发送的消息和记忆 ID。

选择角色后，点击右上角「角色记忆」可查看、添加、编辑和删除手动记忆。更新保留原记忆 ID。后续回复只从记忆模块读入当前保存的内容；已写入聊天历史的信息仍随历史传给模型。聊天不会自动写入记忆。

## 数据与兼容

持续聊天使用 Electron 用户数据目录中的 `virtualmate-v2.sqlite3`。Windows 默认目录为 `%APPDATA%/virtualmate-desktop/`，运行轨迹位于该目录的 `traces/`。使用 `VIRTUALMATE_DATA_DIR` 可以指定其他目录。新文件从空库开始，原 `virtualmate.sqlite3` 及历史评估证据保留在原处。

桌面请求按操作严格校验，拒绝缺失字段、非预期类型和多余字段。角色名称、soul 和手动记忆按字段裁剪首尾空白，消息和工具结果保留原文。旧的同角色多对话命令已移除，读取消息和发送请求都使用角色 ID。

Harness、同步模型适配器和 SQLite 统一使用 `UserMessage`、`AssistantMessage`、`ToolResultMessage`；旧的 `Message` 记录类、`ModelReply` 和 `StoredMessage` 已移除。同步注入接口 `Model.reply` 返回统一的助手消息。后续流式工单在模型适配器、Harness 和应用层都能消费统一流式事件，且终结路径通过回归后，再移除同步模型入口。

## 验证

```powershell
uv run --locked python scripts/verify.py
```

本地与 CI 使用同一入口运行 Python 格式检查、lint、类型、架构检查与测试，再运行前端格式检查、lint、类型、构建和 Electron 端到端测试。Linux CI 使用 `xvfb-run -a` 提供显示环境。桌面测试通过正常 Electron 入口，在临时目录创建角色、发送消息、关闭重开并检查历史和记忆。评估定义及新旧版本的判定边界见[手动记忆 v3](evaluations/manual-memory-v3.md)。
