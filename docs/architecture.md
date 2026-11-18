# VirtualMate 首版架构

Electron 管理窗口和本机 Python 后端的生命周期，React 负责界面。后端负责协调对话、保存业务数据和调用模型。部署与数据流见 [ADR 0001](adr/0001-local-single-user-desktop.md)。

## Python 包布局

所有应用源码位于 `src/` 下，包含 Python 包 `virtualmate/`、React 界面 `renderer/` 和 Electron 容器 `desktop/`。文档、配置与验证脚本分别放在仓库根目录对应的位置。

```text
src/virtualmate/
├── application/
│   └── chat.py           # 协调一次回复并保存业务结果
├── agent/
│   ├── harness.py        # 组装单次运行上下文
│   ├── loop.py           # 执行单次运行
│   └── memory/
│       └── context.py    # 把已有记忆组织成模型输入
├── roles/                # 角色与角色卡
├── conversations/        # 对话与消息
└── role_memory/          # 记忆归属与手动添加、查看、编辑和删除
```

同一套目录原则适用于 Agent 运行包和各业务包。业务数据模型与规则放在对应的业务包内。模块长出多项职责时，在模块内部按职责组织子目录或文件，保持模块的公开入口清晰。文件同时承担多个独立职责时，沿职责边界拆分，并把经常一起修改的代码留在同一模块。文件长度由评审结合职责判断。

## 一次对话如何执行

先用 Python 入口跑通 `harness.py` 和 `loop.py`，再由桌面聊天复用这条运行路径。手动角色记忆在这条路径验证后接入。

1. `application/chat.py` 从业务模块读取角色设定和当前对话。最小 Harness 跑通后，再接入该角色由用户手动维护的有效记忆。
2. `agent/harness.py` 组装运行上下文。`agent/loop.py` 接收上下文与显式注入的模型接口，运行状态仅在本次调用内有效。
3. 应用层负责保存聊天消息。角色记忆的写入由用户在记忆管理界面发起。

记忆的产品行为见 [ADR 0002](adr/0002-role-owned-memory.md)，运行与业务的分工见 [ADR 0003](adr/0003-agent-runtime-boundary.md)。接入首个实际工具时，在 `agent/tools/` 实现工具接入，在 `agent/permission/` 实现执行前的权限判定。

## 依赖与验证

- 应用层通过公开接口调用 Agent 和业务模块。Agent 通过上下文接收业务数据，通过注入的模型接口执行。
- 首批实现的架构检查应拦截 `agent/` 直接导入角色、对话、角色记忆的业务实现或数据库代码，也应拦截业务模块导入 Agent 运行时及跨模块导入私有实现。
- 首批实现提供本地与 CI 共用的验证入口，运行格式检查、lint、测试和架构检查。入口随首批代码落地后记录在这里。

当前验证入口为 `uv run --locked python scripts/verify.py`。架构检查已约束 Agent 对适配器、运行入口、OpenAI SDK 和 SQLite 的导入，并要求包外调用方使用 Agent 的公开入口。后续业务模块落地时扩展契约。

桌面实现已接入 SQLite 存储、角色、对话、角色记忆和应用协调层，七条导入契约覆盖当前模块。`role_memory/` 的公开接口负责手动添加、按角色查看、编辑、删除与持久化；修改和删除同时限定角色 ID 与记忆 ID，更新保留原记忆 ID，删除只移除记忆行。`application/chat.py` 每轮读取当前角色的记忆，转换为 Agent 的 `Memory(id, text)` 输入；`agent/memory/context.py` 将记忆组织为带说明的 JSON 数据段，Harness 在角色设定后附加该段，loop 保持无状态。当前完整注入该角色的全部记忆，后续需要筛选或压缩时另行评估。

记忆存于同一个 SQLite 文件中的 `role_memories` 表，以外键归属角色。启动时使用 `CREATE TABLE IF NOT EXISTS` 增量创建表与索引，既有角色和聊天记录继续保留。只有手动管理接口更改记忆，聊天路径仅查询。trace 的 `memory_ids` 对应实际交给模型的记忆，正文不进入 trace。

桌面进程协议只暴露角色、对话、聊天与手动管理记忆的允许操作。`evaluation/` 从该正常应用入口执行合成用例，负责评估数据与报告，不参与日常运行。运行与测试方式见[桌面指南](desktop.md)，持久化及生命周期决策见 [ADR 0004](adr/0004-sqlite-and-desktop-process.md)。
