# 工具体系 v2（规范更名、联网搜索、延迟发现与多模态读图）设计决策记录

Verified against: main@6dda379 (2026-12-05)

本文记录 VirtualMate 工具体系 v2 升级在需求与安全边界对齐阶段确认的产品决策、安全底线、明确排除项（Non-Goals）与垂直切片验收标准，作为 [工具体系 v2 架构设计](design/tools-v2.md) 及各实施分片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[工程协作与记录](engineering-workflow.md)、[工具体系与权限决策记录](decisions-tools.md)、[文件系统工具与工作区/白名单决策记录](decisions-filesystem-tools.md)、[角色权限去标签化与 V1 只读子代理决策记录](decisions-subagent.md)、[ADR 0003（Agent 运行与业务数据分离）](adr/0003-agent-runtime-boundary.md) 与 [ADR 0007（有限模型轮次与成对落库）](adr/0007-bounded-tool-loop.md)。

---

## 已确认产品与安全边界决策

### 1. 文件工具规范更名：`read` / `write` / `edit` → `read_file` / `write_file` / `edit_file`

- **消除命名歧义、统一动宾命名规范**：将内置文件操作工具 `read`、`write`、`edit` 分别更名为 `read_file`、`write_file`、`edit_file`，与既有 `list_dir`、`delete_file` 及行业主流命名保持一致，降低模型在多工具场景下的名称混淆。
- **同步范围与历史保护**：
  - 同步更新全部现行代码、工具模块文件名（`src/virtualmate/agent/tools/read_file.py`、`write_file.py`、`edit_file.py`）、导出符号（`READ_FILE_TOOL` / `read_file_tool`、`WRITE_FILE_TOOL` / `write_file_tool`、`EDIT_FILE_TOOL` / `edit_file_tool`）、权限求值、指令提示词、只读子代理、上下文轨迹提取、`evaluation/` 评估套件及 TOML 规格、桌面与渲染器测试、以及现行架构/桌面/评估文档。
  - **严格保留历史证据与非工具概念命名**：不改写 `docs/adr/`、历史 `docs/decisions-*.md`、`docs/evaluations/`、`docs/failure-log.md`，亦不修改表达 UI 编辑状态或协议动词的非工具用语（如 `RoleForm.tsx` 的 `"edit"` 模式、`memory` 评估套件中的 `"edit"` 用例 ID、HTTP/文件操作常规动词）。

### 2. `web_search` 联网搜索工具与纯联网调研链放行

- **能力域与风险定位**：新增内置联网只读检索工具 `web_search`（`domain="web"`、`risk_level="L2"`、`content_trust="external"`、`idempotency="read_only"`、`requires_approval_always=False`），挂载于现有全局 `web_enabled` 开关之下（不新增前端设置项或数据库字段），并由 `explore` 只读子代理同步继承。
- **零配置可用默认源与多供应商路由**：
  - **默认免费端点**：未配置外部 API Key 时，默认直连 Exa 公开 MCP JSON-RPC 搜索端点（`https://mcp.exa.ai/mcp`），实现零凭据开箱即用；
  - **环境变量覆盖与优先级**：新增 `VIRTUALMATE_WEB_SEARCH_PROVIDER`（允许值 `auto | exa | tavily | brave`，默认 `auto`）。在 `auto` 模式下按 `TAVILY_API_KEY` → `BRAVE_API_KEY` → Exa 默认端点的顺序自动选择；显式指定 `tavily` 或 `brave` 时要求对应 Key 已配置（缺失时 fail-closed 返回可自愈的明确配置错误提示，不静默回退）；
  - 全部搜索请求复用并遵守 SSRF 安全边界（含 `VIRTUALMATE_WEB_PROXY` 系统代理/显式代理隧道与 `VIRTUALMATE_WEB_ALLOW_FAKE_IP` TUN Fake-IP `198.18.0.0/15` 兼容，默认开启），返回结果清洗后包裹 `<untrusted_content source="web_search">` 数据围栏。
- **纯联网调研链免审放行与本地污点隔离（`local_tainted` vs 网页污点）**：
  - 此前一旦调用 `web_fetch` 产生网页污点，后续即使在同一轮纯联网调研中继续抓取搜索结果 URL 也会触发审批疲劳；但若放宽本地文件污点后的联网请求，则会重新打开「读取本地敏感/工作区数据 → 通过 URL 查询参数外泄」的致命三角通道。
  - 因此将污点判定拆分为**两类正交事实**：
    1. **本地数据污点（`local_tainted`）**：一旦运行中通过 `workspace_read`（`list_dir` / `glob` / `grep` / `read_file`）、`bash` 或仅含本地工作区读污点的 `explore` 接触了本机文件/命令输出，立即标记 `local_tainted=True`。此后同一运行中的**所有 `web_search`** 与**非本轮用户原文明确给出的 `web_fetch`** 一律升级为人工审批（`RequireApproval`）并附带污点警示。
    2. **纯联网调研链放行（`search_result_urls` 白名单）**：当运行**不存在 `local_tainted`** 时，`web_search` 自身自动放行，且其返回结果中的结构化搜索结果 URL 自动纳入当前运行的 `search_result_urls` 允许集（`RunSecurityState` 单调追加，并在 `explore` 只读子代理与主对话之间按相同隔离规则双向或子域生效）；紧接的 `web_fetch` 若命中 `user_provided_urls` **或** `search_result_urls`（且未触发 `local_tainted`）即免审放行，使 `web_search` → `web_fetch` → `web_search` 纯联网调研闭环流畅执行而不牺牲防数据外泄底线。

### 3. `tool_search` 元工具与按需延迟发现底座

- **为未来工具规模扩展铺设零依赖延迟加载底座**：
  - 新增 `tool_search` 元工具（`domain="core"`、`risk_level="L0"`、`content_trust="trusted"`、`always_on=True`、`idempotency="read_only"`），基于零外部依赖的词元匹配（含英文词切分与 **CJK 双字 bigram** 分词）及精确批量加载语法 `select:ToolA,ToolB`，从当前运行策略允许但标记为 `always_on=False` 的延迟工具池中检索并解锁工具。
- **现阶段全部 16 枚业务内置工具保持常驻与自动隐藏**：
  - 本版本中全部 16 枚业务内置工具（含新增 `web_search` 与 `explore`）**依然保持 `always_on=True`**，连同条件暴露的 `tool_search` 元工具共 17 枚内置工具；
  - **自动隐藏机制**：当当前运行策略过滤后不存在任何延迟工具（0 个 `always_on=False` 可用工具）时，`filter_permitted_tools` / 装配层自动隐藏 `tool_search`（不向模型下发、也不浪费系统提示词与工具 schema token）。
- **Fail-Closed 运行时守卫与尾部追加保缓存**：
  - 若模型在未加载某个延迟工具时直接幻觉调用该工具，权限求值器必须 **fail-closed** 返回 `Deny(code="tool_not_loaded", error_type="denied")`，提示其先通过 `tool_search` 检索加载；
  - 一旦通过 `tool_search` 解锁延迟工具，记录进本次运行的动态解锁集合并在后续模型轮次中**严格追加至 `request.tools` 列表尾部**（按首次加载顺序），绝不插入或重排前方常驻工具序列，从而保护 Prompt Cache 前缀命中率。

### 4. `read_file` 多模态图片支持（Pillow + 瞬态旁路 + 跨供应商投影）

- **能力边界与环境开关**：
  - 扩展 `read_file` 支持读取常见位图图片（PNG、JPEG、WebP、GIF），通过 **`Pillow`** 读取文件头魔数识别真实图像格式（而非仅信扩展名），防止伪装扩展名或畸形载荷；
  - 新增环境变量 `VIRTUALMATE_MODEL_VISION`（布尔解析支持 `1/true` 与 `0/false`，**默认 `false`**）：当关闭时，`read_file` 识别到图片文件后安全返回图片格式、尺寸、文件大小等文本元数据及开启视觉能力的提示，**不向模型发送图片字节**，确保不具备多模态能力的文本模型（如纯文本推理模型）稳定工作。
- **安全预处理与尺寸/体积上限**：
  - 启用 `Pillow` 解压炸弹像素上限防护（`Image.MAX_IMAGE_PIXELS`）；
  - 自动执行 EXIF 方向校正（`ImageOps.exif_transpose`），并将长边等比缩放至 **最大 `1568px`**，编码控制目标体积 **`<= 2 MiB`**（超限时按格式质量/尺寸降级压缩，仍不可达时返回明确可自愈错误）；
  - 注意：`read_file` 对图片的读取与文本同样遵循全机安全只读路径校验（双层敏感路径拦截）及 `content_trust="workspace"` 污点传播。
- **严格瞬态旁路（Zero Persistence Contract）**：
  - 新增轻量的 `ImageAttachment` 值对象，仅通过瞬态内存旁路传递：`ToolResult.ephemeral_images` → `ToolCallOutcome` → `ModelInput.ephemeral_tool_images`；
  - **硬性隔离红线**：Base64 图片载荷**严禁**进入 `ToolResultMessage`（`messages` 持久模型）、`virtualmate-v8.sqlite3`（保持 `SCHEMA_VERSION = 8` 不升版）、`traces.sqlite3`、上下文压缩/裁剪状态以及桌面 JSON-RPC IPC 协议；多轮结束后瞬态图像即自然消亡，历史记录中仅保留对应 `read_file` 的文本说明占位。
- **OpenAI 兼容跨供应商投影策略**：
  - OpenAI Chat Completions 规范中 `role: "tool"` 消息仅支持纯文本内容；为兼容 OpenAI 及各类中转/多模态兼容接口，`OpenAIChatModel` 在转换完一批 `ToolResultMessage` 后，若当轮存在关联的 `ephemeral_tool_images`，在其后**紧跟生成一条合成 `role: "user"` 消息**，将图片编码为 `image_url`（`data:<mime>;base64,...`）内容块附带来源文件名文本提示送往模型。

---

## 明确排除项（Non-Goals）

- 不引入无头浏览器（Playwright/Chromium）或 JS 渲染用于 `web_search` / `web_fetch`。
- 本阶段不实现真实的外部 MCP 客户端连接器或远程工具目录拉取（`tool_search` 仅面向本机注册工具池提供延迟发现基础设施，外部工具默认保持严格受控策略）。
- 不将 `virtualmate-v8.sqlite3` 升级到 `v9`（`SCHEMA_VERSION` 保持 `8`），也不修改 `traces.sqlite3` 的 `TRACE_SCHEMA_VERSION = 1` 与零正文默认隐私契约。
- 不修改 React 前端全局设置界面（不新增搜索引擎选择或视觉开关的 UI 表单，配置全部通过环境变量生效）。
- 本阶段不将任何现有 16 枚内置工具改为 `always_on=False`（延迟加载基础设施就绪但默认全部常驻）。

---

## 分片验收标准

### Slice 1：决策/设计文档与 `read`/`write`/`edit` → `read_file`/`write_file`/`edit_file` 规范更名

1. 落盘 [工具体系 v2 设计决策记录](decisions-tools-v2.md) 与 [工具体系 v2 架构设计](design/tools-v2.md)，准确完整覆盖 4 项工具升级决策与接口契约。
2. 完成 `read_file.py` / `write_file.py` / `edit_file.py` 重命名并移除旧文件，同步全仓代码、指令、子代理、评估套件、前端/桌面测试、Python 单测与现行文档，保持历史记录与非工具概念（如 `RoleForm.tsx` `"edit"` 模式）原样不动。
3. `uv run --locked python scripts/verify.py --fast` 全量通过。

### Slice 2：`web_search` 联网搜索与纯联网调研链放行（含 `explore` 继承）

1. 实现 `src/virtualmate/agent/tools/web_search.py`（单文件单 `Tool`、Exa MCP 默认端点 + `VIRTUALMATE_WEB_SEARCH_PROVIDER` + Tavily/Brave 支持、SSRF/超时护栏、结果结构化 URL 列表返回与 `<untrusted_content>` 围栏）。
2. `RunSecurityState` 与 `evaluator.py` 拆分 `local_tainted` 与 `search_result_urls`：纯联网调研链（`web_search` → 命中结果 URL 的 `web_fetch` → `web_search`）免审；一旦触发 `local_tainted`，后续 `web_search` 与非用户原文 URL 的 `web_fetch` 均升级人工审批。
3. `explore` 子代理同步装配 `web_search` 并继承相应污点与白名单隔离边界；补充完整单测并通过 `verify.py --fast`。

### Slice 3：`tool_search` 元工具与按需延迟发现底座

1. 实现 `src/virtualmate/agent/tools/tool_search.py`（零外部依赖关键词 + CJK bigram 检索、`select:A,B` 精确加载）。
2. `filter_permitted_tools` 在无延迟工具时自动隐藏 `tool_search`；`RunSecurityState` 维护运行时已解锁工具集合，未加载工具被直接调用时 fail-closed 返回 `Deny(code="tool_not_loaded")`，已解锁工具在 `loop.py` 中尾部追加到 `request.tools` 保护前缀缓存。
3. 补充完整单测并通过 `verify.py --fast`。

### Slice 4：`read_file` 多模态读图与全量回归收口

1. 添加 `Pillow` 依赖并实现图片预处理（魔数校验、解压炸弹防护、EXIF 校正、`1568px` 长边缩放、`<= 2 MiB` 目标控制）与 `VIRTUALMATE_MODEL_VISION` 开关（默认关闭仅返回元数据与提示）。
2. 实现 `ImageAttachment` 瞬态旁路（`ToolResult.ephemeral_images` → `ToolCallOutcome` → `ModelInput.ephemeral_tool_images`）及 `OpenAIChatModel` 在工具结果批次后追加合成 `role: "user"` `image_url` 消息块，确保零 Base64 落库或进 trace/IPC。
3. 更新评估套件、现行文档并跑通完整验证收口。
