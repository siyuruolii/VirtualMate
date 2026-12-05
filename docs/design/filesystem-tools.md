# 文件系统工具与工作区/白名单（v8）架构设计

Verified against: main@14b7e64 (2026-12-05)

上游产品决策、明确排除项与验收标准见 [文件系统工具与工作区/白名单升级设计决策记录](../decisions-filesystem-tools.md)、[领域术语](../../GLOSSARY.md)、[工具体系、安全护栏与权限架构设计](tools-and-permissions.md)、[角色权限简化与 V1 同步只读子代理架构设计](subagent.md)、[首版架构](../architecture.md)、[工程协作与记录](../engineering-workflow.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 架构目标与核心变更总览

本次升级在 `v7` 全局能力开关与纯粹人设底座之上，从三个维度演进本地文件系统能力：

1. **每角色独立工作区 + 全局目录白名单（`SCHEMA_VERSION = 8`）**：恢复轻量的 `Role.workspace_dir: OptionalWorkspaceDir = None` 与按角色托管默认目录 `<data_dir>/workspaces/<role_id>/`，将全局单一 `default_workspace_dir` 替换为全局信任写入目录白名单 `GlobalCapabilitySettings.allowed_directories`（上限 32 项）。
2. **双区路径护栏与全机安全只读**：将 [path_guard.py](../../src/virtualmate/agent/permission/path_guard.py) 与 [evaluator.py](../../src/virtualmate/agent/permission/evaluator.py) 从“死锁单工作区相对路径”演进为「全机安全只读（带污点升级）+ 信任写区自动放行 + 区外写/改触发 HITL 审批 + 词法/真实路径双层敏感凭据硬拦截 + `delete_file` 工作区内软删除隔离」。
3. **7 枚文件系统工具重构与 `explore` 继承**：新增 `list_dir`，将 `find_files`/`search_files` 重构为 `glob`（BFS + 默认忽略噪声目录）与 `grep`（默认忽略噪声目录 + ReDoS 防护），流式升级 `read`（`N→...` 行号、400 行 / 50 KiB、突破 8 MiB 整文件拒绝、20k 字符行分页），增强 `edit`（`replace_all`、BOM/CRLF 兼容、有界 unified diff），补充 `write` Read-before-Write 引导，并让 `explore` 子代理同步继承只读四件套。

---

## 2. 数据形状、持久化与模块边界（`v8`）

### 2.1 SQLite `SCHEMA_VERSION = 8`（`src/virtualmate/storage/__init__.py`）

- 升级 `SCHEMA_VERSION = 8`（桌面库文件名切换为 `virtualmate-v8.sqlite3`，遵循开发期重置约定，不做 `v7 -> v8` 自动迁移）。
- `roles` 表结构新增可选非空空白受限的 `workspace_dir` 列：

```sql
CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    soul TEXT NOT NULL CHECK (length(trim(soul)) > 0),
    summary TEXT CHECK (summary IS NULL OR length(trim(summary)) > 0),
    relationship TEXT CHECK (relationship IS NULL OR length(trim(relationship)) > 0),
    example_dialogue TEXT CHECK (example_dialogue IS NULL OR length(trim(example_dialogue)) > 0),
    avatar TEXT CHECK (avatar IS NULL OR length(avatar) > 0),
    workspace_dir TEXT CHECK (workspace_dir IS NULL OR length(trim(workspace_dir)) > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

### 2.2 角色模型与托管工作区存储（`src/virtualmate/roles/`）

1. **[role.py](../../src/virtualmate/roles/role.py)**（纯 Pydantic v2，零持久化导入）：
   - 新增 `OptionalWorkspaceDir`：空白/空字符串归一化为 `None`；非空值禁止 `\0`，校验为绝对路径；默认检查目录存在且为目录，当传入 `context={"check_dir_exists": False}` 时跳过存在性检查。
   - `Role` 新增字段 `workspace_dir: OptionalWorkspaceDir = None`（仅表达路径配置，不含任何能力域开关或预设标签）。
2. **`src/virtualmate/roles/workspaces.py`**（新增持久化模块，严守 `verify_repository_classes`：零 `BaseModel`/`dataclass`/`TypedDict` 定义与导入）：
   - `WorkspaceStore(root: Path)` 负责管理 `<data_dir>/workspaces/<role_id>/`：
     - `default_dir(role_id: str) -> Path`：严格校验 `role_id` 为单段非空安全标识（禁止 `..`、`/`、`\`、`\0`、驱动器前缀），返回 `root / role_id`。
     - `ensure_default(role_id: str) -> Path`：确保 `root` 与 `default_dir(role_id)` 存在，逐段通过 `lstat` 结合 `stat.S_ISLNK` 与 `getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT`（兼容 `win32` 与 `linux` 跨平台严格 `mypy`）拒绝符号链接与重解析点，非目录或链接时拒绝操作。
     - `delete_managed_best_effort(role_id: str) -> None`：仅当目标位于 `root` 之内且通过 `lstat` 确认是真实目录（非符号链接/重解析点）时递归清理；**绝不接触任何 `role.workspace_dir` 外部自定义目录**。
3. **[repository.py](../../src/virtualmate/roles/repository.py) & [__init__.py](../../src/virtualmate/roles/__init__.py)**：
   - `_ROLE_COLUMNS`、`Roles.create(..., workspace_dir: str | None = None)` 与 `Roles.update(..., workspace_dir: str | None | object = _KEEP_WORKSPACE_DIR)` 读写 `workspace_dir`；
   - `_row_to_role` 通过 `Role.model_validate(..., context={"check_dir_exists": False})` 构建对象，确保外部目录被手动删掉后 `Roles.list()` / `get()` 不崩溃；
   - 公开导出 `WorkspaceStore` 与 `OptionalWorkspaceDir`。
4. **[pyproject.toml](../../pyproject.toml) `import-linter` 契约**：
   - `"Role callers use its public interface"` 的 `protected_modules` 增加 `"virtualmate.roles.workspaces"`；
   - `"Domain models are independent of persistence"` 的 `forbidden_modules` 增加 `"virtualmate.roles.workspaces"`。

### 2.3 全局设置模型与生命周期（`src/virtualmate/settings/`、`src/virtualmate/application/`）

1. **[settings.py](../../src/virtualmate/settings/settings.py)**：
   - 移除 `default_workspace_dir`；
   - 新增 `allowed_directories: tuple[AllowedDir, ...] = ()`（`MAX_ALLOWED_DIRECTORIES = 32`）：校验每项非空、无 `\0`、为绝对路径，默认要求存在且为目录（当 `context={"check_dir_exists": False}` 时允许跳过存在性校验，防止设置加载失败），对路径执行规范化并在序列中**保序去重**。
   - 保留 `workspace_read_enabled: bool = True`、`workspace_write_enabled: bool = True`、`web_enabled: bool = True`、`host_command_enabled: bool = False`。
2. **[roles.py](../../src/virtualmate/application/roles.py)**（`RoleLifecycle`）：
   - 注入可选 `workspaces: WorkspaceStore | None = None`；
   - `create(..., workspace_dir=None)`：当 `workspace_dir is None` 且配置了 `workspaces` 时创建托管默认目录（若随后数据库写入失败则尽力清理刚建目录及头像）；
   - `update(..., workspace_dir=_KEEP_WORKSPACE_DIR)`：支持修改或清空（传 `None`）`workspace_dir`；`workspace_dir` 变化不进入 `_diff_persona_fields`（不生成 `<persona_update>` 对话锚点，也不破坏人设对话节奏）；若清空为 `None` 且配置了 `workspaces`，确保托管默认目录就绪；
   - `delete(role_id)`：先删库记录与运行状态，再仅调用 `workspaces.delete_managed_best_effort(role_id)`，**绝不触碰用户外部自定义目录**。
3. **[_tool_assembly.py](../../src/virtualmate/application/_tool_assembly.py) & [chat.py](../../src/virtualmate/application/chat.py)**：
   - **工作区解析优先级（Fail-Closed）**：
     ```text
     VIRTUALMATE_PROJECT_ROOT/.virtualmate/workspace
       > role_workspace_dir（非 None 时：若磁盘缺失或非目录，直接 fail-closed 返回 None）
       > workspaces.ensure_default(role_id)（仅当 role_workspace_dir is None 且提供了 workspaces）
       > None
     ```
   - **全局白名单投影**：将 `GlobalCapabilitySettings.allowed_directories` 中当前在磁盘上仍存在的真实目录规范化后去重写入 `RunPermissionPolicy.allowed_directories`。
   - **能力域可用性**：`compute_effective_domains(global_settings, workspace_root)` 仅在 `workspace_root is None` 时移除 `"host_command"`；**不再剥离 `"workspace_read"` 与 `"workspace_write"`**。
   - **工具装配**：`workspace_read_tools(workspace_root: Path | None)` 与 `workspace_write_tools(workspace_root: Path | None)` 均接受 `Path | None`；`workspace_root is None` 时，读写工具正常装配（只读与信任/审批写区仍可工作），仅省略强依赖工作区的 `delete_file` 与 `bash`。`Chat.start()` 向 `assemble_turn_tools` 传入 `role_id`、`role_workspace_dir=role.workspace_dir` 与 `workspaces`。

---

## 3. 双区 `path_guard` 与 `evaluator` 审批矩阵

### 3.1 `RunPermissionPolicy` 与 `path_guard.py`

1. **[models.py](../../src/virtualmate/agent/permission/models.py)**：
   - `RunPermissionPolicy` 新增 `allowed_directories: tuple[Path, ...] = ()`。
2. **[path_guard.py](../../src/virtualmate/agent/permission/path_guard.py)**：
   - 新增 `resolve_fs_path(raw: str, workspace_root: Path | None, *, allow_dot: bool = False) -> tuple[Path | None, str | None]`：
     - **输入卫生检查**：拒绝空串、`\0` 字节、Windows ADS（驱动器前缀之外的 `:`）、非法段（Windows 系统保留名 `CON`/`NUL` 等、末尾点或空格）；
     - **路径基准解析**：支持 `~` 家目录展开（`expanduser()`）与绝对路径；若输入为相对路径（含 `"."`），要求 `workspace_root is not None`（否则返回清晰中文错误，引导提供绝对路径或配置工作区）；
     - **不可绕过双层敏感凭据校验（D11 核心硬底线）**：同时检查**词法路径**（规范化拆分段）与**解析后真实路径**（对已存在路径执行 `resolve()`，对尚不存在的新建路径解析其最深已存在祖先并拼接剩余段），任一层命中下列拒绝清单即硬拒绝：
       - 目录段：`.ssh`、`.aws`、`.gnupg`、`.virtualmate_trash`；
       - 复合段：`.git/config`；
       - 文件名/前后缀/扩展名：`.env`、`.env.*`、`.npmrc`、`.pypirc`、`.netrc`、`credentials.json`、`service-account*.json`、`.pem`/`.key`/`.p12`/`.pfx`/`.jks`、`id_rsa*`/`id_ed25519*`/`id_ecdsa*`。
     - 此双层校验可阻断「在允许目录内放置符号链接指向 `~/.ssh/id_rsa` 或 `~/.aws/credentials`」的绕过攻击，同时允许正常的非敏感符号链接用于日常只读/编辑。
   - 新增 `is_in_trusted_write_zone(resolved: Path, workspace_root: Path | None, allowed_directories: tuple[Path, ...]) -> bool`：
     - 将 `resolved`（不存在文件取已解析最深祖先 + 剩余段）与解析后的 `workspace_root` 及每项 `allowed_directories` 逐一通过 `is_relative_to` 比对，命中任一即判定位于信任写区内。
   - 保留 `check_workspace_path` 专供 `delete_file` 严格相对路径与禁止绝对路径校验。

### 3.2 `evaluator.py` 权限与审批决策矩阵

- `WORKSPACE_PATH_TOOLS` 覆盖：`list_dir`、`glob`、`grep`、`read`、`write`、`edit`、`delete_file`（Slice 1 过渡期间临时兼容尚未更名的 `find_files`/`search_files`）。
- `_WORKSPACE_REQUIRED_DOMAINS` 收窄为 `frozenset({"host_command"})`；在单工具粒度中仅 `delete_file` 与 `bash` 强要求 `workspace_root is not None`（缺工作区时返回 `Deny(code="workspace_unconfigured")`）。
- `is_explore_permitted(policy)` 放宽为 `"workspace_read" in policy.enabled_domains or "web" in policy.enabled_domains`（不再因 `workspace_root is None` 隐藏 `explore`）。

| 工具 | 前置硬底线（1B） | 路径范围 | 审批策略（1C） | 污点行为 |
| --- | --- | --- | --- | --- |
| `list_dir` / `glob` / `grep` / `read` | `resolve_fs_path` 双层防敏感路径 | 全机非敏感路径（相对路径需有效工作区） | `Allow`（自动放行） | `content_trust="workspace"`；有输出即标记 `tainted` |
| `write` / `edit` | `resolve_fs_path` 双层防敏感路径 | 信任写区内（有效工作区 ∪ `allowed_directories`） | `Allow`（自动放行） | 不染污运行 |
| `write` / `edit` | `resolve_fs_path` 双层防敏感路径 | 信任写区之外的本机非敏感路径 | `RequireApproval`（`_build_approval_display` 高亮 `display={"path": str(resolved)}` 与摘要「写入/编辑工作区外文件：...」，污点时附 `taint_warning`） | 不染污运行；拒绝则返回 `denied` 供模型自愈 |
| `delete_file` | `check_workspace_path` + 逐段 `lstat` 禁链接/硬链接 | 仅限当前角色有效工作区内 | `RequireApproval`（始终强制确认） | 不染污运行 |
| `bash` | `resolve_workspace_cwd` + `check_shell_command` | `cwd` 必须位于有效工作区内 | `RequireApproval`（始终强制确认） | 产生输出即标记 `tainted` |

- **`_file_io.py` 共享支撑层**：`target`、`resolve_workspace_entry`、`file_lock`、`read_text`、`replace_text` 签名适配 `root: Path | None`，底层改为调用 `resolve_fs_path`（允许正常符号链接并由双层敏感清单保护）；`delete_regular_file` 保持独有的严格逐段 `lstat`、禁符号链接/重解析点、禁硬链接（`st_nlink != 1`）与 `.virtualmate_trash/` 原子 `os.replace`。

---

## 4. 7 枚文件系统工具详细契约

在 `filter_permitted_tools`（[evaluator.py](../../src/virtualmate/agent/permission/evaluator.py)）中保持固定规范序：
`workspace_read`: `list_dir(0)` → `glob(1)` → `grep(2)` → `read(3)`；`workspace_write`: `write(0)` → `edit(1)` → `delete_file(2)`。
所有参数模型继续遵循 `ConfigDict(extra="forbid", strict=True)`，并由外部统一注入可选展示短语 `intent`。

### 4.1 `list_dir`（新增：`src/virtualmate/agent/tools/list_dir.py`）

- **元数据**：`domain="workspace_read"`, `risk_level="L0"`, `content_trust="workspace"`, `idempotency="read_only"`。
- **输入**：`path: str = "."`（目录路径，支持相对、绝对或 `~`），`limit: int = 200`（`ge=1, le=500`）。
- **行为与输出**：仅列举单层直属子项（不递归），按目录优先或稳定字典序排序，目录名后缀 `/`；跳过命中敏感路径拒绝清单或 `.virtualmate_trash/` 的子项；超过 `limit` 截断并提示剩余或截断说明；响应 `StopSignal`。

### 4.2 `glob`（由 `find_files.py` 重构：`src/virtualmate/agent/tools/glob.py`）

- **元数据**：`domain="workspace_read"`, `risk_level="L0"`, `content_trust="workspace"`, `idempotency="read_only"`。
- **输入**：`path: str = "."`，`pattern: str = "*"`，`max_results: int = 200`（`ge=1, le=500`）。
- **行为与输出**：
  - 使用 **BFS（广度优先）** 遍历目录树，让浅层目录文件优先被发现；
  - 默认跳过噪声目录集合 `DEFAULT_IGNORE_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}`（仅当用户 `path` 显式指向其中某目录内部时才允许扫描该起点，否则剪枝不进入）；同时跳过敏感条目、`.virtualmate_trash/` 与指向敏感路径的链接；
  - 匹配结果按规范路径排序并按 `max_results` 截断提示，支持 `StopSignal` 周期检查。

### 4.3 `grep`（由 `search_files.py` 重构：`src/virtualmate/agent/tools/grep.py`）

- **元数据**：`domain="workspace_read"`, `risk_level="L0"`, `content_trust="workspace"`, `idempotency="read_only"`。
- **输入**：`query: str`（`min_length=1`），`path: str = "."`，`glob: str | None = None`，`is_regex: bool = False`，`max_matches: int = 50`（`ge=1, le=200`）。
- **行为与输出**：
  - 默认忽略与 `glob` 相同的 `DEFAULT_IGNORE_DIRS`、敏感路径与 `.virtualmate_trash/`，跳过二进制文件（NUL 字节）与超过单文件扫描上限（`8 MiB`）的大文件；
  - 保留原有 ReDoS 防护：`MAX_REGEX_CHARS = 256`、`_has_nested_quantifier` 与 `_MAX_QUANTIFIERS = 8`；
  - 文本解码在不可严格 UTF-8 处兼容或安全跳过二进制；输出格式 `display_path:lineno: text`，单行上限 `500` 字符，总输出上限 `50 KiB`，响应 `StopSignal`。

### 4.4 `read`（升级：`src/virtualmate/agent/tools/read.py`）

- **元数据**：`domain="workspace_read"`, `risk_level="L0"`, `content_trust="workspace"`, `idempotency="read_only"`。
- **输入**：`path: str`，`offset: int = 1`（`ge=1`，1-based 起始行），`limit: int | None = None`（`ge=1`，默认按单次上限 400 行），`char_offset: int = 0`（`ge=0`，单行字符分页起始偏移）。
- **核心行为契约**：
  1. **行号格式**：每行输出严格使用 `f"{lineno}→{content}"`（1-based，`→` 为 `U+2192` 箭头，保留行内原始缩进并剥离行尾换行展示）。
  2. **双维度有界上限**：`MAX_READ_LINES = 400`，`MAX_READ_BYTES = 50 * 1024`（`50 KiB`）。
  3. **流式读取与解除 8 MiB 硬拒**：不再在读取前因文件 `> 8 MiB` 直接报错；打开文件先读取前段探针（如前 `8192` 字节）检测 `\0` 字节拦截二进制文件，随后流式按行推进至 `offset` 并采样至多 `400` 行或 `50 KiB`；解码采用 UTF-8 `errors="replace"` 容错回退。
  4. **分级文件体量元数据提示**：
     - 当文件大小 `<= 8 MiB` 时，统计并输出精确的总行数与总字节数（及续读提示 `next_offset`）；
     - 当文件大小 `> 8 MiB` 时，跳过剩余全文件计数，直接报告已知总字节数（`file_size`）与下一页游标（`next_offset`）。
  5. **超长单行分页（`MAX_LINE_CHARS_PER_PAGE = 20_000`）**：当某单行（如压缩 JSON 或单行日志）长度超过单次字符/字节窗时，按 `char_offset` 起每页输出至多 **20,000 字符**，并在尾部提示下一次续读所需的 `(offset, char_offset)` 游标。

### 4.5 `edit`（增强：`src/virtualmate/agent/tools/edit.py`）

- **元数据**：`domain="workspace_write"`, `risk_level="L2"`, `requires_approval_always=False`, `content_trust="trusted"`, `mutates_workspace=True`, `idempotency="idempotent_write"`。
- **输入**：`path: str`，`edits: list[_Replacement]`（`min_length=1`）；其中 `_Replacement` 包含 `oldText: str`（`min_length=1`）、`newText: str` 与 `replace_all: bool = False`。
- **核心行为契约**：
  1. **原子批处理**：所有替换项在同一份原文快照上先校验全部区间并检查区间不重叠，任一替换项失败则整批放弃、原文件零修改。
  2. **`replace_all` 语义**：`replace_all=False`（默认）要求 `oldText` 在文件中恰好出现 1 次；`replace_all=True` 查找 `oldText` 全部非重叠出现（至少 1 次）并批量收集对应替换区间。
  3. **明确错误区分**：`0` 次匹配报错明确指出“未在文件中找到对应原文（0 处匹配）”；`>= 2` 次匹配（在 `replace_all=False` 时）明确指出“匹配到 N 处，请补充前后文使其唯一或设置 `replace_all=true`”。
  4. **BOM 与 CRLF 兼容**：保留原文件开头 UTF-8 BOM（`\ufeff`）不被破坏；若原文件采用纯 `\r\n` 行尾且 `oldText` 未直接命中，支持按 `\n` 规范化定位并将 `newText` 适配为 `\r\n` 后写回，同时保持原有行尾一致性。
  5. **有界 unified diff 反馈**：提交成功后计算修改前后的 `difflib.unified_diff` 并按合理行/字符上限截断附在工具结果文本中，方便模型确认实际修改结果。

### 4.6 `write`（引导升级：`src/virtualmate/agent/tools/write.py`）

- **元数据**：`domain="workspace_write"`, `risk_level="L2"`, `requires_approval_always=False`, `content_trust="trusted"`, `mutates_workspace=True`, `idempotency="idempotent_write"`。
- **契约**：保持原子临时文件写入（落于信任写区免审，落于区外触发 HITL 审批高亮目标路径）；在工具定义描述与系统指令中补充引导：「覆盖已有文件前请先用 `read` 读取确认原内容，局部修改优先使用 `edit`」。不设代码状态锁强制拦截。

### 4.7 `delete_file`（维持严守：`src/virtualmate/agent/tools/delete_file.py`）

- **元数据**：`domain="workspace_write"`, `risk_level="L2"`, `requires_approval_always=True`, `content_trust="trusted"`, `mutates_workspace=True`, `idempotency="idempotent_write"`。
- **契约**：强制要求有效 `workspace_root` 且仅接受工作区相对路径；保持 `delete_regular_file` 逐段 `lstat`、禁符号链接/重解析点、禁硬链接、原子移入 `<workspace_root>/.virtualmate_trash/` 与强制人工审批不变。

---

## 5. `explore` 子代理继承与系统指令更新

1. **[subagent.py](../../src/virtualmate/agent/subagent.py)**：
   - `SUBAGENT_READ_ONLY_TOOLS` 同步更新为：`{"get_local_time", "search_memories", "search_history", "list_dir", "glob", "read", "grep", "web_fetch"}`；
   - 更新 `_TOOL_PROGRESS_LABELS` 与子代理系统提示词中的工具名（`list_dir` / `glob` / `grep` / `read`）；
   - `build_subagent_policy` 继承父策略的 `allowed_directories`（虽然子代理无写工具，保持策略一致性），并继续维持 `approval_gate=None` 与双向污点单调传递（触碰 `list_dir`/`glob`/`grep`/`read` 任一输出均回传 `content_trust="workspace"` 染污父运行）。
2. **[instructions.py](../../src/virtualmate/agent/instructions.py)**：
   - `_WORKSPACE_READ_TOOL_NAMES` 更新为 `{"list_dir", "glob", "grep", "read"}`；
   - 准则文案同步更新为全机安全只读（绝对/`~` 或工作区相对路径）、工作区与全局目录白名单内写入免审、区外写入将触发人工确认、以及覆盖已有文件前先 `read`（Read-before-Write）引导。

---

## 6. 桌面协议、UI 与分层验证计划

### 6.1 桌面协议与 React UI 联动

- **[protocol.py](../../src/virtualmate/desktop/protocol.py) & [__main__.py](../../src/virtualmate/desktop/__main__.py)**：
  - `CreateRole` / `UpdateRole` 增加 `workspace_dir: OptionalWorkspaceDir = None`（更新时允许传字符串或 `None` 以恢复托管默认工作区）；
  - 桌面数据目录中实例化 `WorkspaceStore(data_dir / "workspaces")`，业务库切换为 `data_dir / "virtualmate-v8.sqlite3"`。
- **前端（[api.ts](../../src/renderer/api.ts)、[RoleForm.tsx](../../src/renderer/roles/RoleForm.tsx)、[RoleProfileEditor.tsx](../../src/renderer/roles/RoleProfileEditor.tsx)、[RoleHubPanel.tsx](../../src/renderer/roles/RoleHubPanel.tsx)、[SettingsPanel.tsx](../../src/renderer/settings/SettingsPanel.tsx)、[ChatPanel.tsx](../../src/renderer/chat/ChatPanel.tsx)）**：
  - 角色创建与编辑卡片新增可选「工作区目录」选择/输入框与「恢复默认」按钮（显示“留空则使用角色专属托管工作区”，运行中禁止修改）；
  - 全局设置页移除 `default_workspace_dir`，替换为「全局信任目录白名单（最多 32 个）」增删列表与文件夹选择器，更新能力描述为 `list_dir / glob / grep / read` 与 `write / edit / delete_file`；
  - 聊天流 `ApprovalCard` 针对区外 `write` / `edit` 高亮展示 `approval.display.path` 与风险说明。

### 6.2 分层验证计划

1. **Slice 1（后端底座）**：`uv run --locked pytest tests/test_roles_storage.py tests/test_settings_and_assembly.py tests/test_permission_policy.py`（或 `python -m unittest`）+ `scripts/verify.py --fast`（不含暂未适配的旧工具/桌面测试）。
2. **Slice 2（工具与子代理）**：更新并扩展 `tests/test_tools_workspace.py`、`tests/test_subagent.py`、`tests/test_permission_policy.py`，覆盖 `list_dir`/`glob`（BFS+忽略目录）/`grep`（ReDoS+忽略目录）/`read`（`N→`、400 行/50 KiB、`>8 MiB` 流式、`char_offset` 20k 分页、`errors='replace'`、二进制拒接）/`edit`（`replace_all`、BOM/CRLF、0 vs 多匹配、unified diff）及 `explore` 继承与污点；跑 `scripts/verify.py --fast`。
3. **Slice 3（桌面与 UI）**：运行 `tests/test_desktop.py`、`npm run check:fast`、`npm run test:desktop`（覆盖角色工作区 CRUD/清空/外部目录防误删、全局白名单增删、区外写入审批卡高亮与批准/拒绝流程）。
4. **Slice 4（评估与收口）**：同步 `evaluation/` 与现行文档后，运行完整 `uv run --locked python scripts/verify.py`（全量单测、静态检查、AST 门禁、`verify_doc_links`、桌面 E2E）验证通过。
