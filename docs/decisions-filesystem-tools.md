# 文件系统工具与工作区/白名单升级（v8）设计决策记录

Verified against: main@14b7e64 (2026-12-05)

本文记录 VirtualMate 文件系统工具、每角色工作区恢复与全局目录白名单升级（v8）在需求与边界对齐阶段确认的产品决策、安全底线、明确排除项（Non-Goals）与垂直切片验收标准，作为 [文件系统工具与工作区/白名单架构设计](design/filesystem-tools.md) 及后续实施分片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[工程协作与记录](engineering-workflow.md)、[工具体系与权限决策记录](decisions-tools.md)、[角色权限去标签化与 V1 只读子代理决策记录](decisions-subagent.md)、[ADR 0003（Agent 运行与业务数据分离）](adr/0003-agent-runtime-boundary.md)、[ADR 0007（有限模型轮次与成对落库）](adr/0007-bounded-tool-loop.md) 与 [ADR 0008（宿主命令工具）](adr/0008-host-command-tool.md)。

---

## 已确认产品与安全边界决策

### 1. 解锁主代理本机文件系统能力：全机只读 + 双区写入与审批门控

- **打破“纯工作区封闭”对日常协助的限制**：此前所有文件工具均被死锁在单一工作区内且强依赖配置工作区目录，导致用户请伙伴帮忙查看桌面/下载目录文档或整理指定文件夹时频繁受阻。本次升级将主代理的文件访问从“单工作区封闭”演进为**双区受控开放模型**：
  - **全机安全只读（自动放行 + 污点升级）**：在全局启用 `workspace_read_enabled` 后，主代理可通过 `list_dir`、`glob`、`grep`、`read` 读取本机任意非敏感目录或文件（支持工作区相对路径、绝对路径与 `~` 展开）；读取仍维持 `content_trust="workspace"`，产生输出后立即将当前运行标记为 `tainted`，收紧同轮后续 `bash` 与非用户原文 URL 的 `web_fetch` 审批。
  - **信任写区（Trusted Write Zone，自动放行）**：当全局启用 `workspace_write_enabled` 时，目标路径落入「当前角色有效工作区 ∪ 全局目录白名单（`allowed_directories`）」内的 `write` 与 `edit` 默认免审自动放行，保持日常工作流顺畅。
  - **区外写入（HITL 行内审批高亮）**：当 `write` 或 `edit` 的目标路径位于信任写区之外时，不再直接拒绝，而是触发运行时 HITL 人工审批卡片（`RequireApproval`），在卡片中置顶高亮完整规范化目标路径（若当前运行已污点，同步展示 `taint_warning`），由用户明确批准、带理由拒绝或停止。
  - **全机不可绕过敏感凭据拒绝清单（双层真实路径核验）**：维持并强化 D11 核心硬底线，全局封禁敏感凭据路径与恢复区——包括 `.env`、`.env.*`、`.ssh`、`.aws`、`.gnupg`、`.git/config`、`.pem`/`.key`/`.p12`/`.pfx`/`.jks`、`id_rsa*`/`id_ed25519*`/`id_ecdsa*`、`.npmrc`/`.pypirc`/`.netrc`/`credentials.json`、`service-account*.json` 与 `.virtualmate_trash/`。校验必须同时覆盖**词法路径**与**解析后真实路径**（对尚不存在的新建目标文件解析至最深已存在祖先），彻底封堵通过符号链接/目录联接指向 `.ssh/id_rsa` 或 `.env` 的绕过路径。
  - **`delete_file` 保持最严隔离边界**：`delete_file` 严格保持**仅限当前角色有效工作区内**（不开放给区外或全局 `allowed_directories`）、仅支持单个常规非敏感文件原子软删除至 `<workspace_root>/.virtualmate_trash/`、**永远要求 HITL 人工审批**，并严格逐段校验拒绝符号链接、Windows 重解析点与硬链接（`st_nlink != 1`）。

### 2. 恢复每角色工作区并引入全局目录白名单（SQLite v8）

- **在保留角色纯粹人设的同时恢复每角色独立工作区**：`v7` 移除了角色预设标签与工程权限，使角色回归纯粹人设；在此前提下恢复轻量的 `Role.workspace_dir: OptionalWorkspaceDir = None`（默认 `None`，表示使用应用为该角色托管的专属默认工作区），既让不同伙伴拥有彼此隔离的默认文件空间，又不把复杂权限开关重新绑回角色卡。
- **托管默认工作区与用户自定义目录的生命周期规则**：
  - **创建角色**：当未指定自定义 `workspace_dir`（即 `None`）时，在 `<data_dir>/workspaces/<role_id>/` 下创建托管默认工作区目录（若角色写库失败则尽力回滚清理）。
  - **配置与清除自定义目录**：用户可为单个角色手动配置已存在的绝对路径作为自定义 `workspace_dir`；也可随时清空该配置（设回 `None`），恢复使用该角色的托管默认工作区（`<data_dir>/workspaces/<role_id>/`）。
  - **删除角色绝对不误删外部目录**：删除角色时，仅尽力清理属于该角色的托管默认目录 `<data_dir>/workspaces/<role_id>/`（且严格验证位于托管根目录内、非符号链接/重解析点），**绝不触碰或删除任何用户自定义的外部工作区目录**。
  - **加载容错**：从数据库读取角色时跳过目录存在性校验（`check_dir_exists=False`），避免用户在外部分删掉自定义目录后导致角色列表或详情无法打开。
- **工作区解析优先级（Fail-Closed）**：
  - `VIRTUALMATE_PROJECT_ROOT/.virtualmate/workspace` > `role.workspace_dir`（若配置的外部目录在磁盘上缺失或不可访问，**fail-closed** 解析为 `None`，不静默回退到托管默认目录以免误写错目录）> 托管默认工作区 `<data_dir>/workspaces/<role_id>/`。
  - 仅 `host_command`（`bash`）与 `delete_file` 强依赖 `workspace_root is not None`；全局 `workspace_read` 与 `workspace_write` 即使在 `workspace_root is None`（例如自定义目录暂时缺失的 fail-closed 状态）下依然可用（相对路径会明确报错提示需要绝对路径或有效工作区，绝对/`~` 路径仍可按双区规则安全读写或经审批执行）。
- **移除全局 `default_workspace_dir`，替换为全局 `allowed_directories`**：
  - `GlobalCapabilitySettings` 移除单一 `default_workspace_dir`，新增 `allowed_directories`（全局信任写入目录白名单，最多 **32** 个已存在绝对目录，按解析规范化路径保序去重；从持久化读取时同样跳过目录存在性校验以免应用启动受阻）。
- **SQLite 升级至 `SCHEMA_VERSION = 8`**：
  - 遵循 [工程协作与记录](engineering-workflow.md#开发数据重置与证据保留) 开发阶段数据重置约定，业务库切换至 `virtualmate-v8.sqlite3`（`SCHEMA_VERSION = 8`），`roles` 表新增 `workspace_dir TEXT CHECK (workspace_dir IS NULL OR length(trim(workspace_dir)) > 0)`，不做 `v7 -> v8` 自动迁移或旧字段兼容垫片。

### 3. 文件工具集合重构与能力升级（7 枚工具）

在规范序中重构并升级工作区/文件系统工具（`list_dir`、`glob`、`grep`、`read`、`write`、`edit`、`delete_file`），全面对齐现代桌面编码与个人助手的文件操作手感：

1. **`list_dir`（新增）**：单层目录浏览工具，避免为了看清某一级目录结构而全盘扫描或回退到 `bash ls`；跳过敏感凭据条目与 `.virtualmate_trash/`，区分目录与文件并支持有界条目限制。
2. **`glob`（由 `find_files` 更名升级）**：按目录与 glob 模式查找文件，改为 **BFS（广度优先）** 遍历使浅层结构优先呈现，默认忽略常见噪声目录（`.git`、`node_modules`、`.venv`、`venv`、`__pycache__`、`dist`、`build`）以及敏感路径与 `.virtualmate_trash/`。
3. **`grep`（由 `search_files` 更名升级）**：按字面子串或正则检索文本文件内容，默认忽略同一组噪声目录（`.git`、`node_modules`、`.venv`、`venv`、`__pycache__`、`dist`、`build`）以及敏感路径、恢复区与二进制文件，保留原有 ReDoS 防护（正则长度上限、嵌套量词检测、量词总数上限）与单行/总字节截断。
4. **`read`（流式分级读取升级）**：
   - 输出采用 `1-based` 行号前缀 `N→...`（方便模型定位并与 `edit` 配合）；
   - 默认单次读取上限为 **400 行 / 50 KiB**；
   - **移除 `8 MiB` 整文件硬拒限制**，改为流式逐行读取超大文件：对 `<= 8 MiB` 文件计算并反馈精确总行数与总字节数，对 `> 8 MiB` 文件返回文件总字节数与续读游标（不强求扫描整文件全部行数）；
   - 保留前段二进制探针拦截（拒绝包含 NUL 字节的二进制文件），非纯二进制但偶发非法 UTF-8 字节序列采用 `errors="replace"` 容错解码，不再因单个损坏字符阻断读取；
   - 新增 `char_offset` 分页参数，对单行超长文本（如压缩 JSON、单行大日志）按 **20,000 字符**分片续读。
5. **`edit`（原子多段替换增强）**：
   - 保留多段替换同事务原子校验与写入语义；
   - 每条替换项新增可选 `replace_all: bool = False`（默认仍要求唯一精确匹配，显式设为 `True` 时替换该原文全部非重叠出现且至少命中 1 次）；
   - 保留 UTF-8 BOM（`\ufeff`）与纯 CRLF（`\r\n`）文件兼容（写回时不破坏原有 BOM 与行尾风格）；
   - 明确区分「`0` 处匹配（原文未找到）」与「多处匹配（非唯一，提示补充上下文或启用 `replace_all`）」错误文案；
   - 成功修改后输出**有界 unified diff** 反馈（带行数/字符上限截断），让模型直接核验实际变更。
6. **`write`（Read-before-Write 提示词引导）**：
   - 保持原子临时文件替换写入，并在工具描述与系统指令中明确引导模型“覆盖已有文件前应先调用 `read` 确认文件内容（Read-before-Write）”；此约束通过提示词引导而非代码状态锁强制执行。
7. **`delete_file`**：保持工作区独占软删除至 `.virtualmate_trash/` 与强制 HITL 审批。

### 4. `explore` 只读子代理继承扩展

- `explore` 子代理同步继承升级后的 4 枚只读文件系统工具（`list_dir`、`glob`、`read`、`grep`），替换原 `find_files` / `search_files` 引用，依然排除任何写/删除/命令工具与 `explore` 自身，并保持原有双向污点单调传递与免嵌套审批（`approval_gate=None`）契约不变。

---

## 明确排除项（Non-Goals）

- 不在 `read` 工具中支持多模态图片/二进制视觉读取。
- 不改变 `bash` 工具的 `cwd` 边界（依然严格限制在有效工作区根目录内部，并保持强制逐次人工审批与灾难/挂死命令拦截）。
- 不在代码中强制维护 `read_files` 集合去阻断未先读取的 `write` / `edit` 调用（Read-before-Write 仅作工具描述与系统指令引导）。
- 不提供 `virtualmate-v7.sqlite3` 到 `v8` 的自动旧库数据迁移脚本或兼容垫片。

---

## 验收标准

### Slice 1：角色工作区恢复（`v8`）、全局目录白名单与双区路径护栏底座

1. `virtualmate-v8.sqlite3`（`SCHEMA_VERSION = 8`）的 `roles` 表包含 `workspace_dir`；`WorkspaceStore` 为无自定义路径的角色自动创建并托管 `<data_dir>/workspaces/<role_id>/`，清除自定义 `workspace_dir` 后恢复托管默认路径；删除角色仅清理托管默认目录，绝不触碰任何用户自定义外部目录；外部目录被删除时 `Roles.list()` / `get()` 不崩溃，且 `resolve_workspace_root` 对缺失的自定义目录严格 fail-closed 返回 `None`。
2. `GlobalCapabilitySettings` 移除 `default_workspace_dir`、新增 `allowed_directories`（上限 32 项、解析归一化去重），`RunPermissionPolicy` 持有冻结后的 `allowed_directories`。
3. `path_guard` 与 `evaluator` 实现双区规则：全机只读放行（带污点升级）；信任写区内 `write`/`edit` 免审、区外返回带目标路径高亮的 `RequireApproval`；敏感凭据清单在词法路径与解析后真实路径上双层拦截（含通过符号链接绕过）；`delete_file` 仍严格工作区内、禁符号链接/硬链接、强制审批；`compute_effective_domains` 仅对 `host_command` 要求有效 `workspace_root`。

### Slice 2：7 枚文件系统工具重构、`explore` 继承与指令同步

1. 新增 `list_dir`，将 `find_files` / `search_files` 完整更名升级为 `glob`（BFS + 默认忽略噪声目录）与 `grep`（默认忽略噪声目录 + ReDoS 防护），并满足单文件单 `Tool(...)` 门禁。
2. `read` 输出 `N→...` 行号、400 行 / 50 KiB 限制、流式支持 `> 8 MiB` 大文件、区分 `<= 8 MiB` 与 `> 8 MiB` 统计/游标、支持 `char_offset` 20,000 字符超长行分页、UTF-8 `errors='replace'` 容错与二进制拦截；`edit` 支持 `replace_all`、保留 UTF-8 BOM 与 CRLF、区分 0/多匹配错误并输出有界 unified diff；`write` 包含 Read-before-Write 引导；`delete_file` 保持工作区软删除契约。
3. `explore` 子代理装配 `list_dir` / `glob` / `read` / `grep` 且双向污点传递正确；`instructions.py` 与旧测试引用全部切换至新工具集合。

### Slice 3：桌面协议、React UI 与桌面端 E2E

1. 桌面入口使用 `virtualmate-v8.sqlite3` 并注入 `WorkspaceStore`；`CreateRole` / `UpdateRole` 支持配置与清空 `workspace_dir`；`settings.get` / `settings.update` 切换为 `allowed_directories`。
2. React 界面中角色创建/编辑支持设置与清空恢复默认工作区（运行中锁定）；全局设置面板移除旧默认工作区输入、提供最多 32 项全局目录白名单管理；聊天流审批卡片清晰高亮区外 `write` / `edit` 的目标路径。
3. 桌面端协议与 Playwright E2E 测试全部通过。

### Slice 4：评估套件、架构文档与全量门禁收口

1. `evaluation/` 套件、任务配置与会话驱动同步更新至 `v8`、`allowed_directories` 与 `list_dir`/`glob`/`grep`。
2. 仓库现行架构文档与指南与 `v8` 实现完全一致，`uv run --locked python scripts/verify.py --fast` 与完整验证门禁全量通过，零破损 Markdown 链接与零废弃引用残留。
