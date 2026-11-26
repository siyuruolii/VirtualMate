# VirtualMate 首版架构

Electron 管理窗口和本机 Python 后端的生命周期，React 负责界面。后端负责协调对话、保存业务数据和调用模型。部署与数据流见 [ADR 0001](adr/0001-local-single-user-desktop.md)。

当前桌面应用支持持续角色聊天、统一消息和可中断的流式回复。设计取舍见[设计记录](data-model-redesign.md)、[ADR 0005](adr/0005-messages-entries-and-events.md) 与 [ADR 0006](adr/0006-continuous-role-chat.md)。

## Python 包布局

所有应用源码位于 `src/` 下，包含 Python 包 `virtualmate/`、React 界面 `renderer/` 和 Electron 容器 `desktop/`。文档、配置与验证脚本分别放在仓库根目录对应的位置。

```text
src/virtualmate/
├── application/
│   ├── chat.py           # 协调一次回复并保存业务结果
│   └── roles.py          # 角色生命周期编排、运行中编辑/删除保护与头像清理
├── agent/
│   ├── instructions.py   # RoleProfile 角色设定投影与系统指令组装
│   ├── harness.py        # 组装单次运行上下文
│   ├── loop.py           # 将模型事件转为运行事件，编排模型与工具轮次
│   ├── events.py         # 对应用层发布的 AgentEvent
│   ├── provider_events.py # Provider 交给 Agent 的助手流事件
│   ├── tool.py           # 工具接口与调用结果构造
│   ├── tool_execution.py # 单次工具调用的执行、进度与取消
│   ├── tools/            # 具体内置工具，每个工具独立文件
│   └── memory/
│       └── context.py    # 把已有记忆组织成模型输入
├── adapters/
│   ├── provider.py       # 供应商无关的模型请求与流式接口
│   ├── openai_chat.py    # OpenAI 请求、SDK 生命周期及响应解析
│   ├── _provider_events.py # 适配器内部的解析事件
│   └── provider_stream.py # 归并解析事件，管理流交接和停止
├── roles/                # 角色与角色卡
│   ├── role.py           # 角色字段模型与单对象文本/头像文件名校验
│   ├── repository.py     # 角色 SQLite CRUD 与 RETURNING 级联删除
│   └── avatars.py        # 本机头像 Base64 校验、原子写入、删除与孤儿清理
├── conversations/        # 对话与线性消息记录
├── messages/             # 统一消息与内容块
├── role_memory/          # 记忆归属与手动添加、查看、编辑和删除
└── storage/              # SQLite v3 建表、user_version 校验与外键级联
```

同一套目录原则适用于 Agent 运行包和各业务包。业务数据模型与规则放在对应的业务包内。模块长出多项职责时，在模块内部按职责组织子目录或文件，保持模块的公开入口清晰。文件同时承担多个独立职责时，沿职责边界拆分，并把经常一起修改的代码留在同一模块。文件长度由评审结合职责判断。

## 数据模型与持久化分离

数据模型在所属业务包内按领域概念命名文件。能独立演进的模型按职责拆分，例如对话与会话记录项。共同定义一个结构的模型放在一起，例如消息及其内容块。跨业务与 Agent 共用的消息类型归独立 `messages/` 包。`repository.py` 负责数据库读写、事务及数据库记录与模型之间的映射，不定义业务数据模型。

依赖方向为 repository 导入模型。模型文件不导入 repository、数据库连接、SQLite 或 ORM 的持久化实现，也不执行查询或提交事务。模型可以定义字段结构与单个对象的不变量，跨对象业务规则由相应业务逻辑处理，数据库约束负责存储完整性。Pydantic 或 dataclass 的选择不改变这一职责边界。

模型通过所属业务包的公开接口导出。无需为每层复制内容相同的模型；确需数据库专用映射类型时，将其留在持久化实现内部，不作为领域模型或公开接口。

### 数据校验

本次重构引入 Pydantic v2，校验和序列化角色、消息、内容块、entry、事件及桌面协议等数据。纯内部配置、计时或辅助状态可继续使用 dataclass；不因采用 Pydantic 就将每层转换成重复的数据模型。

联合类型使用明确的 `role` 或 `type` 标记。桌面请求按操作校验必填项、字段类型并拒绝未知字段；边界显式规定类型转换策略，避免默认转换掩盖输入错误。内容文本保持原文，不通过全局去空白配置改变用户消息或工具结果；角色名称等字段的规范化按各字段规则处理。

Pydantic 校验结构与单个对象的不变量，业务逻辑检查归属、运行状态等跨对象规则，数据库通过外键、唯一性和事务维护存储完整性。将持久化记录转换为公开模型仍是 repository 的职责，模型不承担数据库操作。非法请求回归和静态依赖检查已接入共用验证。

## 一次对话如何执行

1. [应用层](../src/virtualmate/application/chat.py)读取当前角色最新设定、历史与手动记忆，在调用模型前保存新用户消息，并管理每个角色的活动运行；[角色生命周期](../src/virtualmate/application/roles.py)负责角色创建、查看、编辑与级联删除编排，在活动运行期间拒绝编辑或删除并协调托管头像写入与清理。
2. [Harness](../src/virtualmate/agent/harness.py)通过[指令组装](../src/virtualmate/agent/instructions.py)将角色设定（`name`、`soul`、`relationship`、`example_dialogue`，不包含仅用于界面展示的 `summary`）与角色记忆组装为本轮模型的系统指令（`ModelInput.instructions`）。曾中断的回复会在模型上下文的历史副本中标注。
3. [模型适配器](../src/virtualmate/adapters/openai_chat.py)发送供应商请求、管理 SDK 流并产生私有解析事件。[适配器的流处理](../src/virtualmate/adapters/provider_stream.py)按 [模型适配层的 Provider 接口](../src/virtualmate/adapters/provider.py)归并内容，交付统一的助手流并管理停止。[Loop](../src/virtualmate/agent/loop.py)作为唯一 `AgentEvent` 生成点，将助手流包装为运行事件，在一次运行内发布模型轮次、串行执行获准的工具、转发工具进度，并用带有工具结果的输入开启下一轮。
4. 应用层保存已收到的助手内容，同一轮的调用消息和工具结果在一个事务中提交，并通过 `ChatUpdate.outcome` 报告持久化结果、轨迹写入警告与恢复动作。[渲染状态](../src/renderer/chat/state.ts)按角色、运行标识与事件顺序处理更新。

流式复现入口见[流式运行验收](evaluations/streaming-v1.md)。`evaluation/` 通过桌面协议运行合成用例。

角色记忆由用户手动写入，聊天路径只读取记忆。记忆的更新与删除按角色 ID 和记忆 ID 定位，更新保留记忆 ID。trace 的 `memory_ids` 表示实际传给模型的记忆，正文保留在业务数据中。

记忆的产品行为见 [ADR 0002](adr/0002-role-owned-memory.md)，运行与业务的分工见 [ADR 0003](adr/0003-agent-runtime-boundary.md)。`agent/tool.py` 定义工具接口和结果构造，`agent/tools/` 放具体工具，`agent/tool_execution.py` 执行单次调用并在执行前应用 `agent/permission/` 的权限判定；轮次由 `agent/loop.py` 编排。轮次上限、工具结果配对及恢复行为见 [ADR 0007](adr/0007-bounded-tool-loop.md)。

## 依赖与验证

应用层通过公开接口调用 Agent 和业务模块。Agent 通过上下文接收业务数据，通过注入的模型接口执行。共用验证检查模型与数据库分离、包公开入口、依赖方向、`AgentEvent` 仅由 `agent/loop.py` 生成，并检查内置工具每个文件最多直接构造一次 `Tool(...)`。规则位于 [pyproject.toml](../pyproject.toml) 与 [scripts/verify.py](../scripts/verify.py)。

Provider 接口、私有解析事件和流处理归 `adapters/`。Agent 依赖模型适配层的 Provider 契约，模型适配层交付 `agent/provider_events.py` 定义的助手流。桌面入口创建适配器并注入运行链路。

完整验证使用 `uv run --locked python scripts/verify.py`（先执行双端静态检查与渲染器单测，再运行完整 Python 单测与桌面 E2E）；日常迭代可使用 `uv run --locked python scripts/verify.py --fast` 仅跑双端静态检查与纯内存单测。CI 另在 Windows 验证非 UTF-8 标准输出环境下的中文协议响应，以及文件工具拒绝通过目录联接访问工作区外的文件。日常运行、数据路径和复跑命令见[桌面指南](desktop.md)，持久化与进程生命周期背景见 [ADR 0004](adr/0004-sqlite-and-desktop-process.md)。
