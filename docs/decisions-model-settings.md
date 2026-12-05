# 前端模型设置界面、运行时动态切模型与独立识图模型中转设计决策记录

Verified against: feat/tools-v2@9576328 (2026-12-05)

本文记录 VirtualMate 模型设置界面、运行时动态切换模型与独立识图模型中转升级在架构与安全对齐阶段确认的产品决策、凭据隔离底线、明确排除项（Non-Goals）与垂直切片验收标准，作为 [模型设置与运行时动态切换架构设计](design/model-settings.md) 及各实施分片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[桌面指南](desktop.md)、[工程协作与记录](engineering-workflow.md)、[工具体系 v2 设计决策记录](decisions-tools-v2.md) 与 [ADR 0004（SQLite 与桌面进程生命周期）](adr/0004-sqlite-and-desktop-process.md)。

---

## 已确认产品与安全边界决策

### 1. 全局设置二级分区与模型配置管理

- **二级侧栏分区**：将「全局设置」拆分为两个清晰分区——**「模型」**（模型卡片列表、`+ 添加模型`、编辑、删除、测试连接）与**「能力与目录」**（既有全局能力总开关、信任目录白名单与 `VIRTUALMATE_PROJECT_ROOT` 覆盖提示）。
- **预设供应商与字段契约**：
  - 支持 `ProviderPreset`：`deepseek`、`openai`、`gemini`、`claude`、`qwen`、`custom`；
  - 每条 `ModelProfile` 包含：`id`、`name`（1–80 字符去首尾空白）、`provider`、`base_url`（校验为 `http://` 或 `https://`，严禁嵌入 `user:pass@` 凭据）、`model_id`、`context_window`（可选正整数覆盖，缺省按 `resolve_model_context_window` 自动解析）、`supports_vision`（支持视觉）、`supports_reasoning`（支持思考强度）；
  - 单应用最多保存 `32` 条模型配置（`id` 全局唯一），全应用所有角色共享同一份模型配置池与全局激活选择。
- **连接测试（`test_connection`）**：编辑或新建模型卡片时支持一键「测试连接」，在短超时（默认 `15.0s`）内发起最小非流式探针请求（`max_tokens=1, stream=False`），返回 `(ok, latency_ms, message)`；异常经受控分类映射为清晰中文诊断提示，绝不透传原始响应体或 API Key。

### 2. 聊天底栏 `ModelPicker` 运行时动态切换

- **快捷切换入口**：在聊天输入区左下角提供 `ModelPicker` 浮层，支持一键切换：
  1. **激活聊天模型（`active_chat_model_id`）**：切换全局当前使用的聊天模型；
  2. **思考强度（`reasoning_effort`）**：`off`（关闭）/ `low`（低）/ `medium`（中）/ `high`（高）；当所选模型 `supports_reasoning=True` 且强度非 `off` 时，向 OpenAI 兼容接口的 `extra_body` 注入 `reasoning_effort`（同时保留 `api.deepseek.com` 工具轮次 `thinking={"type": "disabled"}` 兼容保护）；
  3. **识图模型（`vision_model_id`）**：默认为 `None`（「沿用聊天模型」），或指定一条独立的视觉模型配置（`supports_vision=True`）。
- **轮次边界与实时上下文刷新**：
  - **进行中运行隔离**：每次运行在 `Chat.start` 时将解析后的 `ResolvedModelRuntime`（模型实例、策略、上下文窗口与工具能力）冻结到 `_PreparedTurn` 中；运行期间切换模型绝不中断或篡改正在生成的回复，新配置从下一轮对话自动生效；
  - **上下文栏即时同步**：`Chat.context_stats`（及 `chat.history`）实时读取 `runtime_resolver()`，切换模型后底栏上下文窗口容量、压缩触发阈值与当前模型名立即刷新。

### 3. 独立识图模型中转（`ImageDescriber` 桥接）

- **解决纯文本模型读图痛点**：当当前激活的聊天模型为纯文本模型（`supports_vision=False`），但用户配置并选择了独立的视觉模型（`vision_model_id` 指向 `supports_vision=True` 且具备有效 API Key 的模型配置）时：
  - `read_file` 读取 `PNG/JPEG/WebP/GIF` 位图后，不向纯文本聊天模型附带 `ImageAttachment`（避免非多模态接口报错），而是通过注入的 `ImageDescriber` 桥接协议调用独立识图模型，提取客观、准确的纯文本图片描述返回给主对话；
  - 识图请求严格响应 `StopSignal` 中断取消，且延续**零 Base64 落库**硬红线（图片字节仅在内存瞬态传递，不写入 `virtualmate-v8.sqlite3`、`traces.sqlite3` 或桌面 IPC）；
  - 当激活的聊天模型自身 `supports_vision=True` 且未显式覆盖时（或沿用自身时），`read_file` 维持既有瞬态 `ImageAttachment` 多模态直传路径。

### 4. 安全边界、凭据存储与环境变量兜底

- **零 SQLite 升版与零明文密钥**：
  - `virtualmate-v8.sqlite3` 保持 **`SCHEMA_VERSION = 8` 不变**，不新增表也不改表结构；
  - `ModelProfile`、激活模型 ID、思考强度与识图模型 ID 存入既有单行 `app_settings` JSON；**`ModelProfile` 严禁定义 `api_key` 字段**（`extra="forbid"` 硬拒绝）；
  - 明文 API Key **绝不**进入 `virtualmate-v8.sqlite3`、`traces.sqlite3`、日志文件或任何发往渲染层的 JSON-RPC/IPC 响应。
- **Electron `safeStorage` + Python 内存 `SecretVault`**：
  - Electron 主进程使用系统级 `safeStorage`（Windows DPAPI / macOS Keychain / Linux Secret Service）将各模型的 API Key 加密持久化到 `<dataDir>/model-secrets.json`；
  - Electron 主进程在启动与密钥变更时通过**内部专用 RPC `models.hydrate_secrets`** 将解密后的键值注入 Python 后端纯内存 `SecretVault`；主进程 `ipcMain` 白名单禁止渲染进程调用 `models.hydrate_secrets` 或取回明文密钥；
  - 后端与主进程仅向渲染层返回 `has_api_key: bool` 与脱敏提示 `api_key_hint: str | None`（经 `mask_api_key` 掩码，如 `sk-***1234`，对短密钥亦保证安全不回显全文）。
- **无配置环境变量兜底与 `--fixture` 保护**：
  - 当 `GlobalCapabilitySettings.models` 为空（尚未在 UI 添加任何模型）时，运行时自动平滑回退到现有环境变量配置（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL`、`VIRTUALMATE_MODEL_CONTEXT_WINDOW`、`VIRTUALMATE_MODEL_VISION`、`VIRTUALMATE_MODEL_TIMEOUT_SECONDS`、`VIRTUALMATE_MODEL_MAX_RETRIES`），保证 CLI/测试/老用户开箱即用；
  - 在 `--fixture` / `VIRTUALMATE_MODEL_MODE`（`fixture`、`fixture-error`、`fixture-controlled`）测试模式下，`FixtureModel` 保持原样不被 UI 模型配置覆盖。

---

## 明确排除项（Non-Goals）

- 不支持按单个角色覆写模型（模型配置、思考强度与识图模型均为全局生效）。
- 不将 `virtualmate-v8.sqlite3` 升级到 `v9`（`SCHEMA_VERSION` 保持 `8`）。
- 不允许任何明文 API Key 进入 SQLite、Trace、日志或前端渲染进程状态。
- 不为 Gemini / Claude 引入各自原生专有 SDK（统一通过 OpenAI 兼容 Chat Completions 端点接入）。

---

## 分片验收标准

### Slice 1：决策/设计文档、模型配置模型、内存凭据库与运行时动态解析

1. 落盘 [前端模型设置设计决策记录](decisions-model-settings.md) 与 [模型设置与运行时动态切换架构设计](design/model-settings.md)，通过 `verify_doc_links`。
2. 在 [settings.py](../src/virtualmate/settings/settings.py) 与 [settings/\_\_init\_\_.py](../src/virtualmate/settings/__init__.py) 实现 `ProviderPreset`、`ReasoningEffort`、`ModelProfile`、`GlobalCapabilitySettings` 向后兼容扩展、`mask_api_key` 与纯内存 `SecretVault`。
3. 在 [openai_chat.py](../src/virtualmate/adapters/openai_chat.py) 支持 `reasoning_effort` 与 `test_connection()`。
4. 在 [chat.py](../src/virtualmate/application/chat.py)、[\_turn\_runner.py](../src/virtualmate/application/_turn_runner.py) 与 [desktop/\_\_main\_\_.py](../src/virtualmate/desktop/__main__.py) 实现 `ResolvedModelRuntime`、`Chat(..., runtime_resolver=...)` 轮次冻结快照、即时 `context_stats` 刷新以及 `DesktopModelRuntimeManager`（含缓存、替换客户端清理、环境变量兜底与 `--fixture` 保护）。
5. 新增 [test_model_settings.py](../tests/test_model_settings.py) 并通过 `uv run --locked python scripts/verify.py --fast`。

### Slice 2：独立识图模型中转（`ImageDescriber`）、桌面 `models.*` 协议与 Electron `safeStorage` 凭据加密

1. 在 Agent 与 Tool 执行上下文引入 `ImageDescriber` 窄协议，并在 `read_file` 中实现纯文本主模型 + 独立识图模型中转描述路径（支持 `StopSignal`，零 Base64 落库）。
2. 在桌面 JSON-RPC 协议与后端入口补齐 `models.*` 方法（`models.list`、`models.upsert`、`models.delete`、`models.test`、`models.select` 与仅限主进程的 `models.hydrate_secrets`）。
3. 在 Electron 主进程实现基于 `safeStorage` 的 `<dataDir>/model-secrets.json` 加密读写与启动/变更水合同步，确保渲染层仅见 `has_api_key` 与 `api_key_hint`。

### Slice 3：前端设置页「模型」管理界面与聊天底栏 `ModelPicker` 快捷切换浮层

1. 将设置面板改造为「模型」+「能力与目录」二级侧栏布局，实现模型卡片、预设填充、表单校验、测试连接状态反馈与删除确认。
2. 在聊天输入区底栏新增 `ModelPicker` 浮层，联动切换激活聊天模型、思考强度与识图模型，并即时刷新 `ContextUsageBar`。

### Slice 4：桌面 E2E 回归测试、架构文档同步与独立审查收口

1. 补充覆盖模型增删改切、密钥隔离、底栏 `ModelPicker` 与独立识图降级的 Playwright Electron E2E 测试。
2. 同步更新 [architecture.md](architecture.md) 与 [desktop.md](desktop.md)，并通过完整 `uv run --locked python scripts/verify.py` 及独立审查。
