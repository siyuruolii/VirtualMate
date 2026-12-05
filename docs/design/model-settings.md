# 模型设置、运行时动态切换与独立识图模型中转架构设计

Verified against: feat/tools-v2@9576328 (2026-12-05)

上游产品决策、安全底线与分片验收标准见 [模型设置设计决策记录](../decisions-model-settings.md)、[领域术语](../../GLOSSARY.md)、[首版架构](../architecture.md)、[桌面指南](../desktop.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 架构目标与包边界守恒

本次演进在不破坏既有 `import-linter` 跨包边界与持久化隔离规则的前提下，完成四部分扩展：

1. **配置与凭据严格分离**：非敏感模型元数据存入 `virtualmate.settings`（随 `GlobalCapabilitySettings` 持久化到 SQLite `v8` `app_settings` 单行 JSON，零数据库升版）；明文 API Key 仅由 Electron `safeStorage` 加密存于 `<dataDir>/model-secrets.json`，运行期经主进程水合进 Python 纯内存 `SecretVault`。
2. **适配器能力增强**：`OpenAIChatModel` 新增 `reasoning_effort` 与最小探针 `test_connection()`，严守 `virtualmate.adapters` 不反向依赖 `settings` 或 `agent`（`provider_events` 除外）。
3. **应用层轮次快照与即时统计**：`Chat` 通过 `runtime_resolver: Callable[[], ResolvedModelRuntime] | None` 在 `Chat.start` 将生效模型、裁剪/压缩策略与视觉开关冻结进 `_PreparedTurn`（保障进行中运行不被篡改），并在 `Chat.context_stats` / `Chat.history` 中实时解析最新上下文窗口供前端刷新。
4. **桌面运行时管理器与独立识图桥接**：`DesktopModelRuntimeManager` 集中管理 `AsyncOpenAI` / `OpenAIChatModel` 实例缓存、生命周期清理、环境变量回退与 `--fixture` 隔离；Slice 2 在此之上通过领域无关的 `ImageDescriber` 窄协议桥接 `read_file` 与独立识图模型。

---

## 2. 设置域模型与内存凭据库（Slice 1）

### 2.1 `src/virtualmate/settings/settings.py` & `__init__.py`

- **类型别名**：
  - `type ProviderPreset = Literal["deepseek", "openai", "gemini", "claude", "qwen", "custom"]`
  - `type ReasoningEffort = Literal["off", "low", "medium", "high"]`
  - `MAX_MODEL_PROFILES = 32`
- **`class ModelProfile(BaseModel)`**（`ConfigDict(strict=True, extra="forbid", frozen=True)`）：
  - `id: ModelProfileId`（非空去首尾空白字符串，禁止 `\0`、换行）
  - `name: ModelDisplayName`（1..80 字符去首尾空白）
  - `provider: ProviderPreset`
  - `base_url: HttpBaseUrl`（校验为 `http://` 或 `https://`，有效 `hostname`/端口，禁止空白/控制字符/`#fragment`，严禁 `username`/`password`/`@` 内嵌凭据）
  - `model_id: ModelIdentifier`（非空去首尾空白，禁止 `\0`/换行）
  - `context_window: PositiveInt | None = None`（严格正整数；缺省为 `None` 时由运行时按 `model_id` 推断）
  - `supports_vision: bool = False`
  - `supports_reasoning: bool = False`
  - 严禁包含 `api_key` 字段，确保任何序列化路径都不会落盘密钥。
- **`class GlobalCapabilitySettings` 向后兼容扩展**：
  - 新增字段（全部带安全默认值，不破坏既有 SQLite `v8` `app_settings` 行反序列化）：
    - `models: tuple[ModelProfile, ...] = ()`（校验长度 `<= 32` 且 `id` 全局唯一）
    - `active_chat_model_id: str | None = None`（空白字符串归一化为 `None`）
    - `reasoning_effort: ReasoningEffort = "off"`
    - `vision_model_id: str | None = None`（空白字符串归一化为 `None`）
  - 对缺失或悬空（指向已删除模型）的 `active_chat_model_id` / `vision_model_id` 在运行时做安全回退，保证老库或部分删除操作不触发崩溃。
- **凭据脱敏与内存库**：
  - `mask_api_key(key: str | None) -> str | None`：空串或 `None` 返回 `None`；`<= 6` 字符短密钥统一返回 `"***"`；`7..10` 字符返回 `"***" + key[-4:]`；更长密钥返回 `key[:3] + "***" + key[-4:]`（如 `sk-***1234`），杜绝前缀与后缀重叠泄露原文。
  - `class SecretVault`：纯内存 `dict[str, str]`（零 `sqlite3`、零文件 I/O），提供 `set(model_id, api_key)`、`get(model_id)`、`delete(model_id)`、`hydrate(secrets, *, replace=True)`、`hint(model_id)`、`has_key(model_id)`，并覆写 `__repr__` 仅输出条目数而不泄露密钥值。

---

## 3. 模型适配器扩展（Slice 1）

### 3.1 [openai_chat.py](../../src/virtualmate/adapters/openai_chat.py)

1. **`reasoning_effort` 支持**：
   - `OpenAIChatModel.__init__` 新增关键字参数 `reasoning_effort: Literal["off", "low", "medium", "high"] = "off"`；
   - 在 `_stream_provider_events` 中：当 `self.reasoning_effort != "off"` 时，将 `provider_options["reasoning_effort"] = self.reasoning_effort` 放入 `extra_body`；
   - 保留既有的 `api.deepseek.com` 工具调用兼容保护：当 `tools` 非空且 `base_url.host == "api.deepseek.com"` 时，仍设置 `provider_options["thinking"] = {"type": "disabled"}`。
2. **`test_connection` 最小探针**：
   - 新增 `async def test_connection(self, timeout_seconds: float = 15.0) -> tuple[bool, int, str]`；
   - 当 `self.client is None` 时立即返回 `(False, 0, "尚未配置模型 API 密钥或服务地址，请先填写后重试。")`；
   - 构造短超时客户端并执行 `chat.completions.create(model=self.model, max_tokens=1, messages=[{"role": "user", "content": "hi"}], stream=False)`，测量 `latency_ms`；
   - 捕获任意异常后仅通过 `_classify_provider_exception` 映射到受控中文提示，绝不回显异常正文、请求头或 API Key。

---

## 4. 运行时动态解析与桌面管理器（Slice 1）

### 4.1 应用层动态解析与轮次快照（[chat.py](../../src/virtualmate/application/chat.py)、[\_turn\_runner.py](../../src/virtualmate/application/_turn_runner.py)）

```text
Chat.history(role_id) / Chat.context_stats(role_id)
  └─> _resolve_runtime() ──> ContextStats(model_name, context_window_tokens, compaction_trigger_tokens, ...)

Chat.start(role_id, ...)
  └─> runtime = _resolve_runtime()
        ├─> assemble_turn_tools(..., subagent_model=override or runtime.model, vision_enabled=runtime.vision_enabled)
        └─> _PreparedTurn(..., model=runtime.model, pruning_policy=..., compaction_policy=runtime.compaction_policy)
              └─> _ChatTurnRunner.run() 使用 _PreparedTurn 冻结快照，隔离运行期切换
```

- **`ResolvedModelRuntime`**（冻结 `dataclass`，由 [application/\_\_init\_\_.py](../../src/virtualmate/application/__init__.py) 导出）：
  - `model: Model`
  - `model_name: str | None`
  - `context_window_tokens: int`
  - `compaction_policy: CompactionPolicy`
  - `vision_enabled: bool = False`
  - `pruning_policy: ToolResultPruningPolicy | None = None`
  - `image_describer: object | None = None`（为 Slice 2 独立识图桥接预留）
- **`Chat(..., runtime_resolver: Callable[[], ResolvedModelRuntime] | None = None)`**：
  - 未传入 `runtime_resolver` 时自动包装构造期静态 `model` / `compaction_policy` / `pruning_policy` / `vision_enabled`，保持所有既有单测与调用方 100% 兼容。
- **`RoleMemoryLifecycle(..., model_resolver=...)`**（[memories.py](../../src/virtualmate/application/memories.py)）：
  - 可选 `model_resolver` 使手动记忆整理也能跟随 UI 模型配置更新，未传入时沿用静态 `model`。

### 4.2 桌面运行时管理器（[desktop/\_\_main\_\_.py](../../src/virtualmate/desktop/__main__.py)）

`DesktopModelRuntimeManager` 按以下优先级解析当前运行时配置并缓存客户端：

1. **`--fixture` 模式保护**：若处于 `fixture` / `fixture-error` / `fixture-controlled` 模式，始终直接返回原 `FixtureModel`，忽略 UI 模型设置，确保所有桌面确定性 E2E 测试不受影响。
2. **UI 模型模式（`len(settings.models) > 0`）**：
   - 按 `active_chat_model_id` 匹配 `ModelProfile`；若未设置或已悬空（不存在），回退到 `settings.models[0]`；
   - 从内存 `SecretVault` 读取对应 `api_key`（缺失时 `client=None`，运行触发受控 `config_error`）；
   - 按 `(slot_id, base_url, api_key, read_timeout)` 缓存并复用 `AsyncOpenAI` 客户端，按 `(client, model_id, effective_effort, max_retries)` 缓存 `OpenAIChatModel`；当某槽位的凭据或地址变化时，将旧客户端移入退役列表延迟至 `await manager.close()` 统一关闭，绝不误杀仍在收尾的在途请求；
   - 仅当 `profile.supports_reasoning` 为真时透传 `settings.reasoning_effort`，否则降级为 `"off"`；
   - 上下文窗口优先取 `profile.context_window`，否则回退 `resolve_model_context_window(profile.model_id)`。
3. **环境变量兜底（`len(settings.models) == 0`）**：
   - 若外部调用方向 `serve()` 注入了非 Fixture 自定义 `Model` 则使用之；否则读取 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL`、`VIRTUALMATE_MODEL_CONTEXT_WINDOW`、`VIRTUALMATE_MODEL_VISION`、`VIRTUALMATE_MODEL_TIMEOUT_SECONDS` 与 `VIRTUALMATE_MODEL_MAX_RETRIES` 构造并缓存 `OpenAIChatModel`。

---

## 5. 独立识图模型中转、IPC 与 UI 演进规划（Slice 2–3）

### 5.1 独立识图桥接 `ImageDescriber`（Slice 2）

- 在 `virtualmate.agent` 定义窄协议 `ImageDescriber`（例如 `async def describe(self, image: ImageAttachment, *, prompt: str, stop: StopSignal) -> str`），不引入任何 `adapters`/`openai` 依赖；
- `read_file` 在检测到图片文件时分三路处理：
  1. 当前模型 `vision_enabled=True` 且未切离直传路径 → 沿用既有 `ephemeral_images` 瞬态旁路；
  2. 当前模型 `vision_enabled=False` 但存在可用的 `ImageDescriber`（对应 `vision_model_id` 所指视觉模型及有效 API Key）→ 在内存压缩为 `ImageAttachment` 后调用 `ImageDescriber` 产出客观文字描述（包裹受控工作区说明，响应 `StopSignal`），**零 Base64 落库**；
  3. 二者皆无 → 返回既有静态元数据与引导开启提示。

### 5.2 桌面 JSON-RPC 与 `safeStorage` 凭据同步（Slice 2）

- **新增方法**：
  - `models.list`：返回全部 `ModelProfileView`（仅含 `has_api_key` 与 `api_key_hint`，绝无明文密钥）、`active_chat_model_id`、`reasoning_effort`、`vision_model_id` 与环境兜底状态；
  - `models.upsert`：更新/新增 `ModelProfile` 至 `app_settings`，并在内存中更新 `SecretVault`（若提供新 `api_key`），主进程同步加密落盘 `<dataDir>/model-secrets.json`；
  - `models.delete`：移除指定模型配置并清理对应加密密钥；
  - `models.test`：使用表单提供的临时参数或已水合密钥构造探针调用 `OpenAIChatModel.test_connection()`；
  - `models.select`：原子更新 `active_chat_model_id`、`reasoning_effort`、`vision_model_id`；
  - `models.hydrate_secrets`：**仅限 Electron 主进程内部调用**，不在 `src/desktop/main.cjs` 暴露给渲染进程的 IPC `methods` 白名单中注册。

### 5.3 渲染层 UI 布局（Slice 3）

- **全局设置二级侧栏**（`src/renderer/settings/`）：左侧二级导航切换「模型」与「能力与目录」；「模型」视图支持供应商预设快速填充（DeepSeek / OpenAI / Gemini / Claude / Qwen / Custom）、密钥占位提示与显隐切换、测试连接延迟反馈及当前激活标识。
- **聊天底栏 `ModelPicker`**（`src/renderer/chat/`）：位于输入框左下方，与 `ContextUsageBar` 相邻，支持快速切换激活聊天模型、思考强度与识图模型，切换后立即拉取 `chat.history` 刷新上下文容量指示条。

---

## 6. 跨切片验证规划

- **Slice 1**：`tests/test_model_settings.py`（模型校验、URL 防内嵌凭据、向后兼容 `v8` 加载、`SecretVault` 脱敏与零 SQLite 泄露、`OpenAIChatModel` `reasoning_effort` 与 `test_connection`、动态切换跨轮生效与在途冻结、环境变量兜底）+ `tests.test_openai_chat`、`tests.test_chat`、`tests.test_settings_and_assembly` + `uv run --locked python scripts/verify.py --fast`。
- **Slice 2**：新增桌面协议、`ImageDescriber` 中转与 `safeStorage` 隔离单测 + `verify.py --fast`。
- **Slice 3**：前端 `npm run check:fast`（prettier / eslint / tsc / vite / 渲染器单测）+ 后端联动验证。
- **Slice 4**：Playwright Electron E2E（设置页模型管理、底栏切换、`test_desktop` 回归）+ 全量 `uv run --locked python scripts/verify.py` + 独立代码审查。
