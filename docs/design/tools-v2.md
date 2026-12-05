# 工具体系 v2 架构设计

Verified against: main@6dda379 (2026-12-05)

上游产品决策、明确排除项与分片验收标准见 [工具体系 v2 设计决策记录](../decisions-tools-v2.md)、[领域术语](../../GLOSSARY.md)、[工具体系、安全护栏与权限架构设计](tools-and-permissions.md)、[文件系统工具与工作区/白名单架构设计](filesystem-tools.md)、[角色权限简化与 V1 同步只读子代理架构设计](subagent.md)、[VirtualMate Tool Schema 编写与生成规范](tool-schema.md)、[首版架构](../architecture.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 演进目标与模块边界总览

Tools v2 在既有 6 能力域、双区写权限、只读子代理与三段式工具执行生命周期之上，完成四项架构升级而不破坏既有架构红线（`SCHEMA_VERSION = 8`、`TRACE_SCHEMA_VERSION = 1`、`AgentEvent` 仅在 [loop.py](../../src/virtualmate/agent/loop.py) 构造、单工具文件最多一个 `Tool(...)`、纯函数权限判定零 I/O、`import-linter` 跨包隔离）：

1. **规范工具命名统一**：`read` / `write` / `edit` 统一更名为 `read_file` / `write_file` / `edit_file`（对应模块 `read_file.py` / `write_file.py` / `edit_file.py`），消除与动作动词混用导致的模型调用与策略判断歧义。
2. **`web_search` 与污点正交拆分**：在 `web` 域新增只读联网搜索工具（默认零 Key Exa MCP 端点，支持环境变量切换 Tavily / Brave），并将 `RunSecurityState` 污点模型拆分为**本地污点（`local_tainted`）**与**网页调研 URL 白名单（`search_result_urls`）**，同时支持主对话与 `explore` 子代理。
3. **`tool_search` 延迟发现基础设施**：在 `core` 域新增零外部依赖元工具，支持关键词 / CJK bigram 匹配与 `select:A,B` 精确加载，配合 `filter_permitted_tools` 自动隐藏、未加载调用 fail-closed 拦截与 `loop.py` 尾部追加保前缀缓存机制。
4. **`read_file` 多模态读图瞬态旁路**：通过 `Pillow` 与 `VIRTUALMATE_MODEL_VISION` 开关支持本地位图读取，经 `ImageAttachment` 纯内存瞬态旁路送达 `OpenAIChatModel` 并投射为工具批次后的合成 `user` 多模态消息，零 Base64 落盘。

---

## 2. 文件工具规范更名契约（Slice 1）

### 2.1 模块与符号映射

| 原模块与工具名 | 新模块路径 | 新导出常量与工厂函数 | 能力域 / 规范序 |
| --- | --- | --- | --- |
| `read.py` (`"read"`) | [read_file.py](../../src/virtualmate/agent/tools/read_file.py) | `READ_FILE_TOOL = "read_file"`, `read_file_tool` | `workspace_read` / 槽位 2 |
| `write.py` (`"write"`) | [write_file.py](../../src/virtualmate/agent/tools/write_file.py) | `WRITE_FILE_TOOL = "write_file"`, `write_file_tool` | `workspace_write` / 槽位 0 |
| `edit.py` (`"edit"`) | [edit_file.py](../../src/virtualmate/agent/tools/edit_file.py) | `EDIT_FILE_TOOL = "edit_file"`, `edit_file_tool` | `workspace_write` / 槽位 1 |

### 2.2 全链路同步边界

- **工具注册与导出**：[tools/\_\_init\_\_.py](../../src/virtualmate/agent/tools/__init__.py) 与 [agent/\_\_init\_\_.py](../../src/virtualmate/agent/__init__.py) 全面切换为新工厂与常量（移除旧 `read.py` / `write.py` / `edit.py`）。
- **权限与执行核心**：[permission/\_\_init\_\_.py](../../src/virtualmate/agent/permission/__init__.py)（`FILE_TOOL_NAMES`）、[evaluator.py](../../src/virtualmate/agent/permission/evaluator.py)（`WORKSPACE_PATH_TOOLS`、`_CANONICAL_TOOL_ORDER`、`_build_approval_display` 与信任写区判定）、[instructions.py](../../src/virtualmate/agent/instructions.py)、[subagent.py](../../src/virtualmate/agent/subagent.py)（`SUBAGENT_READ_ONLY_TOOLS` 与 `_TOOL_PROGRESS_LABELS`）、[splitting.py](../../src/virtualmate/agent/context/splitting.py)（读写文件轨迹提取）。
- **评估、测试与文档**：同步 `src/virtualmate/evaluation/`（含 TOML 能力规格、`suites/`、`task_executor.py`、`draft_export.py`）、`src/desktop/tests/`、`src/renderer/chat/state.test.mjs`、`src/renderer/settings/SettingsPanel.tsx`、全部 `tests/test_*.py` 与现行文档；**保留** `docs/adr/`、历史 `docs/decisions-*.md`、`docs/evaluations/`、`docs/failure-log.md` 以及 UI 编辑态词（如 `RoleForm.tsx` `"edit"` 模式）。

---

## 3. `web_search` 联网搜索与纯联网调研链（Slice 2）

### 3.1 工具声明与多供应商路由

- **目标文件**：`src/virtualmate/agent/tools/web_search.py`（单文件单 `Tool(...)`），导出 `WEB_SEARCH_TOOL = "web_search"`、`web_search_tool()`。
- **ToolMetadata**：`domain="web"`, `risk_level="L2"`, `source="builtin"`, `requires_approval_always=False`, `content_trust="external"`, `mutates_workspace=False`, `always_on=True`, `idempotency="read_only"`。
- **输入模型（`ConfigDict(extra="forbid", strict=True)`）**：
  - `query: str`（`min_length=1, max_length=500`）：联网检索关键词或问题。
  - `max_results: int = 8`（`ge=1, le=20`）：期望返回条目数上限。
- **供应商选择环境变量与优先级**：
  - `VIRTUALMATE_WEB_SEARCH_PROVIDER`：支持 `auto`（默认）、`exa`、`tavily`、`brave`（大小写不敏感；非法值抛出清晰配置错误）。
  - `auto` 模式路由表：`TAVILY_API_KEY` 非空 → Tavily API；否则 `BRAVE_API_KEY` 非空 → Brave Search API；否则 Exa 公开 MCP 端点（`https://mcp.exa.ai/mcp`，JSON-RPC `tools/call` `web_search_exa`，零 API Key 即可用）。
  - 显式指定 `tavily` 或 `brave` 时若对应环境变量为空，立即返回可自愈 `ToolError` 提示缺失密钥；不静默降级至未声明供应商。
- **网络与安全护栏**：
  - 全链路遵守公网 HTTPS 校验、响应体体积上限与分段超时控制，响应 `StopSignal` 中断；通过 [\_ssrf.py](../../src/virtualmate/agent/tools/_ssrf.py) 统一支持 `VIRTUALMATE_WEB_PROXY` / 系统代理（HTTP 转发与 HTTPS `CONNECT` 隧道端到端 TLS + 本地 DNS SSRF 校验）以及 `VIRTUALMATE_WEB_ALLOW_FAKE_IP`（默认开启以兼容 `198.18.0.0/15` TUN Fake-IP 代理）。
  - 返回前清洗摘要文本并对 URL 做合法性校验（仅保留 `http`/`https` 公开 URL），正文包裹 `<untrusted_content source="web_search">` 数据围栏（且内部转义闭合标签）。
  - 结构化返回值中在受控白名单字段 `metadata["result_urls"]`（`list[str]`，经 `normalize_url` 规范化）附带搜索命中的公网 URL 列表，供运行循环更新纯联网白名单；同时在结果摘要中清晰呈现标题、URL 与片段，方便模型按需调用 `web_fetch` 深入阅读。

### 3.2 正交污点模型（`local_tainted` vs 网页污点）与 `search_result_urls`

为了既消除纯联网调研的审批疲劳，又死守“本地数据不可静默外泄”红线，[models.py](../../src/virtualmate/agent/permission/models.py) 与 [evaluator.py](../../src/virtualmate/agent/permission/evaluator.py) 按如下矩阵演进：

1. **`RunSecurityState` 新增字段（保持冻结不可变 dataclass）**：
   - `local_tainted: bool = False`：仅当来自本地工作区/文件（`content_trust="workspace"`）或宿主命令（`bash`），或来自携带了本地污点的子代理调用时标记为 `True`；
   - `search_result_urls: frozenset[str] = frozenset()`：记录当前运行内 `web_search` 返回并经 `normalize_url` 规范化的 URL 集合（单调并集扩展，跨 `continue` 不清除仅当同用户消息续聊保持或按安全状态延续）。
   - 既有 `tainted`（反映任意不可信输入 `workspace | external`）与 `taint_sources` 继续保留，用于 `bash` 审批升级与 `taint_warning` 来源说明。
2. **Stage 1B（不可绕过底线）与 Stage 1C（审批判定）矩阵**：

| 当前调用 | `local_tainted == False`（无本地污点） | `local_tainted == True`（已触碰本地文件/命令） |
| --- | --- | --- |
| `web_search` | **`Allow`（免审自动放行）**；即使此前已有 `web_fetch`/`web_search` 网页污点依然免审 | **`RequireApproval`**（置顶展示 `query`，附带 `taint_warning`） |
| `web_fetch(url)`（命中 `user_provided_urls`） | **`Allow`**（经 SSRF 预检） | **`Allow`**（用户当前消息原文明确提供的 URL，经 SSRF 预检） |
| `web_fetch(url)`（命中 `search_result_urls` 且非 `user_provided_urls`） | **`Allow`**（纯联网调研链放行，需通过 SSRF 预检且非污点跨源任意 URL） | **`RequireApproval`**（已本地污点，不可自动外发搜索拼接 URL） |
| `web_fetch(url)`（既非用户输入也非搜索结果） | 干净轮次 `Allow`；已网页污点（`tainted=True`）时 **`RequireApproval`** | **`RequireApproval`**（附带本地污点警示） |
| `bash` | 仍始终 `RequireApproval`（`tainted=True` 时附带警示） | 始终 `RequireApproval`（附带本地污点警示） |

3. **`_build_approval_display` 扩展**：新增 `web_search` 分支，摘要为 `f"联网搜索：{query}"`，`display={"query": query}`（若未来有其他参数同样原始置顶）。
4. **`explore` 子代理同步继承（[subagent.py](../../src/virtualmate/agent/subagent.py)）**：
   - `SUBAGENT_READ_ONLY_TOOLS` 新增 `WEB_SEARCH_TOOL`（`"web_search"`，共 9 枚只读叶工具），`_TOOL_PROGRESS_LABELS` 新增 `"web_search": "联网搜索公开资料"`；
   - 子代理循环与主运行共享同一套 `evaluate_decision` 与 `RunSecurityState` 语义：纯联网模式下子代理内部可执行 `web_search` → `web_fetch` 调研链（`approval_gate=None`，受控只读收敛）；若主运行在调用 `explore` 前已 `local_tainted=True`，或子代理内部读取了本地文件触发 `local_tainted=True`，则子代理内部后续 `web_search` 与非用户输入 URL 的 `web_fetch` 同样被 fail-closed 拒绝（无审批门控），防止通过 `explore` 旁路外泄本地文件；
   - 子代理结束后将 `effective_content_trust` 与 `local_tainted` 事实（如存在本地污点来源）单调回传主运行状态。

---

## 4. `tool_search` 元工具与延迟发现底座（Slice 3）

### 4.1 工具声明与匹配算法

- **目标文件**：`src/virtualmate/agent/tools/tool_search.py`（单文件单 `Tool(...)`），导出 `TOOL_SEARCH_TOOL = "tool_search"`、`tool_search_tool()`。
- **ToolMetadata**：`domain="core"`, `risk_level="L0"`, `source="builtin"`, `requires_approval_always=False`, `content_trust="trusted"`, `mutates_workspace=False`, `always_on=True`, `idempotency="read_only"`。
- **输入模型**：
  - `query: str`（`min_length=1, max_length=200`）：支持两类语法：
    1. **精确选择加载**：`select:NameA,NameB`（按逗号分隔工具名，精确匹配当前运行可授权的延迟工具池，返回已找到与未找到清单）；
    2. **零依赖关键词 + CJK bigram 检索**：先对查询文本提取 ASCII/数字词元（小写分词）与相邻中文字符 **2-gram（bigram）** 词组，与延迟工具池中每个工具的 `name`、`description`、`search_hint` 及参数名/描述进行重合打分排序，返回 `top_k`（`1..10`，默认 `5`）匹配工具及其完整用途摘要。
- **现阶段默认配置**：全部 16 枚业务内置工具（含 `web_search` 与 `explore`）在 `ToolMetadata` 中**均保持 `always_on=True`**，连同条件暴露的元工具 `tool_search` 共 17 枚内置工具，不改变现行开箱工具可见性。

### 4.2 自动隐藏、Fail-Closed 门控与尾部追加保缓存

1. **自动隐藏（`should_expose_tool_search`）**：
   - 仅当策略过滤后的已授权工具集合中**存在至少 1 枚 `always_on=False` 的延迟工具**时，才向模型暴露 `tool_search`；
   - 当延迟工具数为 `0`（当前 16 枚业务工具全常驻场景即如此）时，自动隐藏 `tool_search`，避免向模型暴露无用元工具并零开销保持现有提示词前缀。
2. **运行时动态解锁与尾部追加（[loop.py](../../src/virtualmate/agent/loop.py) & [\_tool\_catalog.py](../../src/virtualmate/agent/tools/_tool_catalog.py)）**：
   - `loop.py` 维护当前已见工具列表 `visible_tools` 与名称集合 `visible_name_set`，初始下发 `request.tools` 仅包含 `always_on=True` 工具（存在延迟工具时含 `tool_search`）；
   - 调用 `tool_search` 时通过 `tool_search_visibility_scope(catalog=permitted_tools, visible_names=...)` 传入可用目录与已加载状态；当其执行成功返回新解锁工具名（存放在结果受控元数据 `metadata["unlocked_tools"]` 中）时，`loop.py` 将新解锁工具按首次解锁顺序**严格追加在 `visible_tools` 尾部**并在下一轮更新 `ModelInput.tools`，绝不插入前方常驻段，保证已有 KV-cache 前缀零失效。
3. **Fail-Closed 直接调用拦阻**：
   - [models.py](../../src/virtualmate/agent/permission/models.py) 的 `DenyCode` 新增 `"tool_not_loaded"`；
   - 当存在延迟工具时，`loop.py` 将当前 `loaded_tool_names` 传入 `execute_tool` -> `evaluate_decision`；在 [evaluator.py](../../src/virtualmate/agent/permission/evaluator.py) Stage 1A 中，若命中工具 `always_on is False` 且未出现在 `loaded_tool_names` 中，立即返回 `Deny(reason=..., error_type="denied", code="tool_not_loaded")`，引导模型先调用 `tool_search` 检索并加载后再调用。

---

## 5. `read_file` 多模态图片支持与瞬态旁路（Slice 4）

### 5.1 开关、格式白名单与 `Pillow` 处理管线

- **环境开关**：[desktop/\_\_main\_\_.py](../../src/virtualmate/desktop/__main__.py) 中的 `parse_model_vision()` 解析 `VIRTUALMATE_MODEL_VISION`（支持 `1/true` 与 `0/false`，**默认 `false`**，非法值抛出清晰 `ValueError`），经 `Chat(..., vision_enabled=...)` 与 `assemble_turn_tools` 注入 `read_file_tool`；图片魔数探测、像素防护、EXIF 校正、缩放与编码辅助位于 [\_image\_io.py](../../src/virtualmate/agent/tools/_image_io.py)。
- **魔数识别（Magic Header）与解压炸弹防护**：
  - 优先用前段文件头魔数识别真实格式（PNG `\x89PNG\r\n\x1a\n`、JPEG `\xff\xd8\xff`、WebP `RIFF....WEBP`、GIF `GIF87a`/`GIF89a`），绝不信任文件扩展名；非支持位图且含二进制探针时仍沿用既有二进制拒绝提示（`read_file` 仅支持文本与 PNG/JPEG/WebP/GIF 图片）。
  - 通过 `Pillow` 设置安全像素上限（不超过 `50_000_000` 像素并启用 `DecompressionBombWarning` 严格拦截）与原始文件 `20 MiB` 上限，在 `asyncio.to_thread` 中完成读取与校验。
- **行为分支**：
  - **当 `VIRTUALMATE_MODEL_VISION` 为 `false`**：安全读取图片基本信息（格式、EXIF 校正后宽高像素、原始字节大小），返回纯文本元数据与明确提示（如开启 `VIRTUALMATE_MODEL_VISION=true` 提示），不加载也不传递 Base64 载荷。
  - **当 `VIRTUALMATE_MODEL_VISION` 为 `true`**：
    1. 使用 `ImageOps.exif_transpose` 校正方向（动图提取首帧）；
    2. 若最长边 `> 1568px`，按 `LANCZOS` 等比缩放至长边 `<= 1568px`；
    3. 编码输出并控制结果字节大小 **`<= 2 MiB`**（原格式 PNG/WebP 或动图首帧 PNG 在 `2 MiB` 内直接保留，否则按 `85/75/65/55/45` 质量阶梯执行渐进式 JPEG 压缩；仍超出上限时返回清晰 `ToolError`）；
    4. 生成纯内存 `ImageAttachment(mime_type=..., data_base64=..., width=..., height=..., label=...)`，文本正文返回简洁图片描述信息（格式、尺寸、压缩情况及来源路径），并在 `ToolResult.ephemeral_images` 附带该附件。

### 5.2 `ImageAttachment` 瞬态旁路与零落盘保证

数据流向严格限定在内存运行态，**完全绕过**持久化与桌面协议：

```text
read_file.py
  └─ ToolResult(content=..., metadata=..., ephemeral_images=(ImageAttachment(...),))
       │
       ▼  [tool_execution.py: 剥离并暂存，绝不写入 ToolResultMessage]
ToolCallOutcome(message=ToolResultMessage(...), security=..., ephemeral_images=(...))
       │
       ├──► message (纯文本 ToolResultMessage) ──► AgentEvent / conversation_entries / SQLite v8 / traces / IPC
       │
       ▼  [loop.py: 收集当前批次工具调用返回的 ephemeral_images]
ModelInput(..., ephemeral_tool_images=(...))
       │
       ▼  [adapters/openai_chat.py: _build_provider_messages]
OpenAI Chat Completions payload:
  ... -> assistant(tool_calls) -> tool(...) -> [synthetic user: text + image_url blocks]
```

关键边界约束：
1. **[message.py](../../src/virtualmate/messages/message.py)**：
   - 定义不可变 `ImageAttachment` 模型（`mime_type` 限 `image/png | image/jpeg | image/webp | image/gif`、`data_base64: str`、`width: PositiveInt`、`height: PositiveInt`、`label: str = ""`）；
   - 仅在 `ToolResult` 新增可选瞬态字段 `ephemeral_images: tuple[ImageAttachment, ...] = Field(default=(), exclude=True)`；`ToolResultMessage`（继承或投影）显式保证在持久化与序列化侧**永不携带 `ephemeral_images`**（构造 `ToolResultMessage` 时固定置空或不接收图像载荷）。
2. **[provider.py](../../src/virtualmate/adapters/provider.py)**：
   - `ModelInput` 新增 `ephemeral_tool_images: tuple[tuple[str, tuple[ImageAttachment, ...]], ...] = ()`（按 `tool_call_id` 索引）。
3. **[loop.py](../../src/virtualmate/agent/loop.py)**：
   - 在运行期内存中以 `run_ephemeral_images` 映射记录本次运行内非错误工具调用返回的 `ToolCallOutcome.ephemeral_images`，每轮通过 `_select_ephemeral_tool_images` 按当前活跃消息窗口中仍存活（未被摘要压缩或裁剪移除）的 `ToolResultMessage` 筛选传入 `ModelInput.ephemeral_tool_images`；仅保留在单次运行内存中，绝不写入数据库、轨迹或 IPC。
4. **[openai_chat.py](../../src/virtualmate/adapters/openai_chat.py)**：
   - `_build_provider_messages(request)` 在按顺序转换完每一组连续 `ToolResultMessage` 后，若该批次命中 `request.ephemeral_tool_images`，在紧跟其后追加一条合成多模态消息：
     - `{"role": "user", "content": [{"type": "text", "text": "...附带刚读取的图片内容..."}, {"type": "image_url", "image_url": {"url": f"data:{img.mime_type};base64,{img.data_base64}"}}, ...]}`（确保 `role: "tool"` 保持纯字符串）。

---

## 6. 依赖、评估与验证规划

- **新增运行时依赖**（Slice 4 引入）：[pyproject.toml](../../pyproject.toml) 添加 `"pillow>=11,<13"`（同步更新 `uv.lock`）。
- **模块边界维护**：所有新工具模块仅在各自单文件内调用一次 `Tool(...)`，全模块与函数（含嵌套函数）提供准确中文 docstring，`AgentEvent` 依然仅在 [loop.py](../../src/virtualmate/agent/loop.py) 构造。
- **跨切片验证节奏**：
  - Slice 1–3 每片完成后运行对应新增/受影响单测 + `uv run --locked python scripts/verify.py --fast`；
  - Slice 4 完成后同步更新评估套件与现行文档（[architecture.md](../architecture.md)、[desktop.md](../desktop.md)、[evaluation.md](../evaluation.md)、[tools-and-permissions.md](tools-and-permissions.md) 等）并执行全量验证收口。
