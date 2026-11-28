# 记忆治理与历史回忆架构设计

Verified against: `main@3b21b44` (2026-11-28)

上游需求、排除项与验收标准见 [记忆治理与历史回忆设计决策记录](../decisions-memory-governance.md)、[领域术语](../../GLOSSARY.md)、[ADR 0002](../adr/0002-role-owned-memory.md)、[ADR 0003](../adr/0003-agent-runtime-boundary.md)、[ADR 0006](../adr/0006-continuous-role-chat.md)、[ADR 0009](../adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0010](../adr/0010-unified-conversation-entries.md)、[ADR 0011](../adr/0011-memory-governance-and-history-recall.md) 与 [长对话摘要压缩架构设计](compaction.md)。本设计经两路独立盲评架构方案（方案 A「深模块最小表面」与方案 B「模型工效学与故障韧性」）对比收敛，并结合本机 SQLite 3.45.3 FTS5 实测与行业实践补强定稿，作为后续 `ry-plan` 与 `ry-implement` 的技术契约。

---

## 1. 设计目标与关键架构取舍

本设计在 `SCHEMA_VERSION = 4`（统一只增 `conversation_entries` + 两层上下文治理）的基础上，补齐长期记忆治理、历史对话回忆与全盘整理闭环：
1. **双轨分离、来源可追溯与统一治理**：角色记忆专注沉淀 4 类长期认知与 `note` 近期动态/待办（人工与模型平等治理，旧条目软归档兜底，`source_entry_id` 关联来源对话消息）；过去聊天细节通过 `conversation_entries` 上的 FTS5 只读回忆工具 `search_history` 回溯。
2. **零外部依赖的中英文 FTS5 与两档召回补强**：用纯 Python 单字切分预处理 + SQLite 内置 `unicode61` 精确短语查询解决 `trigram` 漏检 1–2 字中文词的问题；再以 `keywords` 上位词索引 + 空 `query` 分类浏览（第 1 档）及 `system` 尾部小预算静态溢出目录（第 2 档），在不引入 Embedding 的前提下缩小隐式语义鸿沟。
3. **KV-Cache 保护、`ttl_days` 日期锚点与可控整理**：`system` 内仅保留静态有序 Tier 1 常驻核心记忆与静态溢出目录；超预算时的 Tier 2 按需召回经 `ModelInput.recalled_memories` 临时前置附着到协议层最后一条 `UserMessage`；通过 `ttl_days` 参数与独立请求日期锚点杜绝 `note` 截止日幻觉；全盘整理采用用户可控的增量操作计划与四条代码硬护栏。

### 关键架构取舍

| 决策点 | 选定方案 | 备选方案与淘汰原因 | 已接受成本 / 风险 |
| --- | --- | --- | --- |
| **记忆存储形态** | `virtualmate-v5.sqlite3` 单一事实源（条目标识 `m_<8hex>` + `archived` 软归档安全网 + 固定分类 Markdown 注入） | 每角色独立 `.md` 活文档（整文件改写易误伤未涉段落、Windows 文件锁与孤儿清理复杂、难做原子 ID 合并） | 若未来需手工批量导入导出，需单独提供 `.md` 导入导出命令（目前非目标） |
| **CJK FTS5 分词策略** | `storage/_fts.py` 对 CJK 字符按字插空（保留 ASCII 连续词），配合单列 `unicode61 remove_diacritics 2` 与 2–4 字 CJK 精确短语 `MATCH` | (a) SQLite `trigram`（已实测在 3.45.3 下对 `"咖啡"` 等 2 字中文返回空集）；(b) 双列 `fts_main`+`fts_uni`（2 倍分词列存储冗余，单列单字切分+相邻短语即可覆盖 1 字、2 字与 N 字检索） | 单字切分在 1 字高频词降级匹配时精度略低于二元组，在桌面个人数据量（`<50K` 行）下耗时 `<2ms` 可忽略 |
| **零 Embedding 长尾召回补强** | 第 1 档（`keywords` 上位词编入 `search_text` + `search_memories` 支持空 `query` 分类浏览）+ 第 2 档（`system` 尾部 `<=200` 字符静态溢出目录） | (a) 首版引入 Embedding API 或本地向量模型（增加外部密钥/打包依赖与延迟）；(b) 仅做裸文本 FTS5（“想喝点东西”无法召回溢出区的“喜欢咖啡”） | 模型跨类模糊检索时需多 1 轮 `search_memories` 工具调用；极长尾生僻联想仍依赖后续可选向量扩展 |
| **`note` 截止日期确定性** | `save_memory`/冲刷/整理支持 `ttl_days`（后端按本机时钟换算）与 `expires_at` 二选一；提示词引导先调 `get_local_time`；冲刷与整理独立请求直接注入 `当前本地日期：YYYY-MM-DD` | 在主对话 `system` 每天注入当前日期（跨午夜或跨天会破坏部分静态测试夹具，且未教相对天数换算时模型仍易算错） | `save_memory` 增加 1 个整数可选参数，彻底消除日期幻觉 |
| **记忆来源证据链** | `role_memories` 新增 `source_entry_id` 外键列（`REFERENCES conversation_entries(entry_id) ON DELETE SET NULL`），由运行时自动绑定，不由模型传参 | 不记录来源（事后难以查证某条误记出自哪句话）；或由模型传入 `entry_id`（极易幻觉错误 ID） | 人工添加或部分跨轮整理合并后允许为 `NULL`，零额外模型开销 |
| **`conversation_entries` FTS 挂载** | 在 `conversation_entries` 直接增加 `seq INTEGER PRIMARY KEY AUTOINCREMENT` 与 `search_text` 列，配 `conversation_entries_fts(content='conversation_entries', content_rowid='seq')` | 另建 `conversation_message_search` 影子表（多维护一张同步表与多段外键）；继续用隐式 `rowid`（`VACUUM` 会重排 `rowid` 破坏 FTS5 映射） | `v5` 建库时增加 `seq` 与 `search_text` 两列，零影子表复杂度 |
| **记忆工具接口形态** | **4 枚正交单职责工具**（`save_memory`、`archive_memory`、`search_memories`、`search_history`），每工具独立文件，闭包绑定 `role_id` | (a) 单枚多态 `manage_memory` 巨型工具（条件可选字段多，模型参数校验失败率高）；(b) 拆成 6+ 枚独立工具（schema 膨胀） | 约多 ~80 token 静态工具声明；换来与现有 `read`/`write`/`edit`/`bash` 一致的 1 文件 1 工具契约及零跨角色越权 |
| **工具注册稳定性** | 4 枚工具常驻注册（无论当前活跃记忆是否超过 20 条） | 超过 20 条才动态注册 `search_memories`（跨阈值瞬间改变 `tools` JSON 声明，击穿整段 Prompt Cache，且阻断检索已归档记忆） | 空记忆角色也会携带只读 `search_memories` 声明，成本极低且缓存稳定 |
| **Tier 2 召回注入位点** | 新增 `ModelInput.recalled_memories`，在协议层临时前置合入**最后一条 `UserMessage`**（`UserMessage` 原文不入库改写） | (a) 拼入 `system`（每轮用户问题变化即击穿 `system` KV Cache）；(b) 附在首条 `UserMessage`（使历史消息从第 0 条起失效）；(c) 附在 `messages[-1]`（单轮工具循环第 2 轮起 `messages[-1]` 变成 `ToolResultMessage`） | 仅本轮新问在下一轮成为历史时会重算该条消息；同一轮内 Round 1–8 全程命中 KV Cache |
| **`Pre-Compaction Flush` 时机** | 仅在 `watermark` / `inter_round` 主动压缩前执行（`ContextGovernor._execute_compaction` 内部、摘要请求之前）；`overflow` 硬超限跳过 | 硬超限也跑冲刷（HTTP 400/413 时额外增加一次失败风险与延迟；且被压消息仍无损存于库中，可随时 `search_history`） | 极罕见硬超限路径不触发自动冲刷，依赖工具与后续常规交互补充 |
| **记忆整理触发与防丢失** | 用户面板手动异步触发（`memories.consolidate`）+ 严重超标（`>30`）时主动压缩低频联动；强制增量操作计划（`merge`/`archive`）+ `pinned` 保护 + `>50%` 熔断 | (a) 后台常驻 Sleep-Time 守护线程（Windows 关机竞态、并发锁冲突与隐形 API 扣费）；(b) 让模型全量重写所有记忆（高频漏行静默丢记忆） | 需要增量 RPC 与面板状态提示；换来零隐形账单、零并发写锁冲突与可审计抗误删 |
| **实时刷新通知通道** | 在现有 `ChatUpdate` 末尾追加 `memories_changed: bool = False` 与可选 `consolidation` 终态字段 | 新建独立 Electron IPC 通道（新增 preload/main/renderer 订阅链路与生命周期清理） | `ChatUpdate` 为纯增量通知，`state.ts` 天然忽略无 `event`/`outcome` 更新，零侵入 |

---

## 2. 核心数据模型与 SQLite v5 持久化契约

### 2.1 数据库表结构与 FTS5 触发器（`src/virtualmate/storage/__init__.py`）

升级为 `SCHEMA_VERSION = 5`（桌面端打开 `data_dir / "virtualmate-v5.sqlite3"`，对旧版本保持快速失败，不做 v4 自动迁移），开启 `PRAGMA foreign_keys = ON`：

```sql
CREATE TABLE IF NOT EXISTS role_memories (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL CHECK (length(trim(id)) > 0),
    role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    category TEXT NOT NULL CHECK (
        category IN ('preference', 'profile', 'relationship', 'project', 'note')
    ),
    text TEXT NOT NULL CHECK (length(trim(text)) > 0 AND length(text) <= 500),
    keywords TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
    superseded_by TEXT REFERENCES role_memories(id) ON DELETE SET NULL,
    source_entry_id TEXT REFERENCES conversation_entries(entry_id) ON DELETE SET NULL,
    expires_at TEXT CHECK (
        expires_at IS NULL OR (category = 'note' AND length(expires_at) = 10)
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_recalled_at TEXT,
    search_text TEXT NOT NULL,
    CHECK (
        (status = 'active' AND superseded_by IS NULL)
        OR (status = 'archived' AND (superseded_by IS NULL OR superseded_by != id))
    )
);

CREATE INDEX IF NOT EXISTS idx_role_memories_active
    ON role_memories(role_id, status, pinned DESC, updated_at DESC, id);
CREATE INDEX IF NOT EXISTS idx_role_memories_notes_expiry
    ON role_memories(role_id, status, category, pinned, expires_at, updated_at);

CREATE TABLE IF NOT EXISTS role_memory_maintenance (
    role_id TEXT PRIMARY KEY REFERENCES roles(id) ON DELETE CASCADE,
    last_consolidated_at TEXT,
    writes_since_consolidation INTEGER NOT NULL DEFAULT 0 CHECK (writes_since_consolidation >= 0)
);

CREATE TABLE IF NOT EXISTS conversation_entries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT UNIQUE NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position > 0),
    kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
    created_at TEXT NOT NULL,
    message_id TEXT UNIQUE,
    payload TEXT NOT NULL,
    search_text TEXT NOT NULL DEFAULT '',
    UNIQUE (conversation_id, position),
    CHECK (
        (kind = 'message' AND message_id IS NOT NULL)
        OR (kind != 'message' AND message_id IS NULL)
    )
);

CREATE VIRTUAL TABLE IF NOT EXISTS role_memories_fts USING fts5(
    search_text,
    content='role_memories',
    content_rowid='position',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE IF NOT EXISTS conversation_entries_fts USING fts5(
    search_text,
    content='conversation_entries',
    content_rowid='seq',
    tokenize='unicode61 remove_diacritics 2'
);
```

> **建表顺序提示**：因 `role_memories.source_entry_id` 引用 `conversation_entries(entry_id)`，DDL 中需先创建 `conversations` 与 `conversation_entries`，再创建 `role_memories` 与 `role_memory_maintenance`。

- **原子触发器同步与级联清理**：两张表各自配套 `AFTER INSERT`、`AFTER DELETE` 与 `AFTER UPDATE OF search_text` 标准 FTS5 外部内容触发器。已在 SQLite 3.45.3 实测验证：`DELETE FROM roles WHERE id = ?` 在 `PRAGMA foreign_keys = ON` 下触发 `ON DELETE CASCADE` 时，子表 `AFTER DELETE` 触发器会正常触发，执行 `INSERT INTO ..._fts(...) VALUES ('integrity-check')` 零报错、零孤儿索引；删除单条会话或历史消息时，`role_memories.source_entry_id` 经 `ON DELETE SET NULL` 自动置空。
- **`role_memories.search_text` 填充**：由 `tokenize_for_fts(" ".join((text, *keywords)))` 生成，让上位词/场景词与正文共享 FTS5 权重与 BM25 排序（不占用注入 `system` 的正文字数）。
- **`conversation_entries.search_text` 填充范围**：仅对 `kind = 'message'` 且为 `UserMessage` 或 `AssistantMessage` 提取 `TextContent` 经 `tokenize_for_fts` 写入；`ToolResultMessage`、`compaction`、`tool_result_pruned` 行存入空字符串 `''`（保持 1:1 内容行映射且不被冗长工具日志污染回忆结果）。
- **紧凑主键 `id`**：统一生成 `f"m_{secrets.token_hex(4)}"`（10 字符，极小概率冲突时重试，仓库读取时兼容去前导 `#`），避免维护两套 ID 映射，显著降低模型调用工具或整理计划时的 ID 抄错率。

### 2.2 纯 Python CJK 友好 FTS5 工具（`src/virtualmate/storage/_fts.py`）

由 `virtualmate.storage` 公开导出 `tokenize_for_fts` 与 `build_fts_query`（禁止 `agent` 及纯模型层导入 `storage`）：
- **索引分词 `tokenize_for_fts(text: str) -> str`**：NFKC 归一化并按 Unicode 区段扫描，对每个 CJK 字符（`\u3400-\u4dbf`、`\u4e00-\u9fff`、`\uf900-\ufaff`、`\u3040-\u30ff`、`\uac00-\ud7af`）前后插入空格、保留连续 ASCII 字母数字串（如 `"我喜欢无糖Python3咖啡 喝 饮品"` → `"我 喜 欢 无 糖 Python3 咖 啡 喝 饮 品"`）。
- **查询构建 `build_fts_query(raw: str, *, mode: Literal["search", "recall"]) -> tuple[str | None, str | None]`**：
  - 绝不将用户输入或模型查询原文直接拼入 `MATCH ?`（所有词元经正则白名单抽取并用双引号转义，彻底杜绝 `"`、`*`、`^`、`()`、`AND`/`OR`/`NOT` 引发 `sqlite3.OperationalError`）。
  - `mode="search"`（供 `search_memories`、`search_history`、面板搜索）：
    - 1 字 CJK → `"猫"`；2–4 字 CJK 连续串 → 严格相邻 FTS5 短语 `"咖 啡"` / `"无 糖 咖 啡"`（避免跨句误命中）；`>4` 字连续无空格 CJK 串 → 滑动二字短语 `OR`；ASCII 词（长度 `>=3` 允许前缀 `"word"*`）；
    - 返回 `(strict_and_query, relaxed_or_query)`：优先查 `strict_and_query`，若 0 命中且存在多子句再降级 `relaxed_or_query` 并按 `bm25()` 排序。
  - `mode="recall"`（供回合前自然语言用户输入自动按需召回）：
    - 过滤常见中英文虚词与标点，提取 ASCII 词（长度 `>=2`）、CJK 滑动二字短语与高信号 1 字动词/实体（如“喝”“吃”“住”用于精准命中常见上位 `keywords`，过滤“好”“嗯”“吗”“的”“了”等纯虚词，最多取 24 项）用 `OR` 组合并按 `bm25()` 排序。

### 2.3 `role_memory` 与 `conversations` 领域模型及仓储契约

严格遵守 `scripts/verify.py::verify_repository_classes`（`repository.py` 禁止定义任何 `BaseModel` / `dataclass` / 类注解属性）与 `import-linter`“领域模型独立于持久化”规则：

- **`src/virtualmate/role_memory/memory.py`**（纯 Pydantic v2 `strict=True, extra="forbid", frozen=True`，零 `sqlite3`/`storage` 导入）：
  - `MemoryCategory = Literal["preference", "profile", "relationship", "project", "note"]`
  - `MemoryStatus = Literal["active", "archived"]`
  - `MemoryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]`
  - `MemoryKeyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24)]`
  - `MemoryKeywords = tuple[MemoryKeyword, ...]`（校验最多 8 项并去重保序）
  - `IsoDate = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]`（校验合法日历日期）
  - `TtlDays = Annotated[int, Field(ge=1, le=365)]`
  - `RoleMemory`：`id`、`role_id`、`category`、`text`、`keywords`、`status`、`pinned`、`superseded_by`、`source_entry_id`、`expires_at`、`created_at`、`updated_at`、`last_recalled_at`。
  - `MemoryMutationAction = Literal["created", "evolved", "merged", "deduplicated"]`
  - `MemoryMutationResult`：`action`、`memory`、`archived_ids: tuple[str, ...]`。
  - `MemoryMaintenanceState`：`last_consolidated_at: str | None`、`writes_since_consolidation: int`、`active_count: int`、`should_recommend_consolidation: bool`（当 `active_count > 20 or writes_since_consolidation >= 10` 时为 `True`）。
  - `ConsolidationMergeOp`（`replaces_ids: tuple[str, ...]`、`text: MemoryText`、`category: MemoryCategory`、`keywords: MemoryKeywords = ()`、`pinned: bool = False`、`expires_at: IsoDate | None = None`、`ttl_days: TtlDays | None = None`）、`ConsolidationArchiveOp`（`memory_id: str`）、`ConsolidationPlan`（`merges: tuple[ConsolidationMergeOp, ...]`、`archives: tuple[ConsolidationArchiveOp, ...]`）与 `MemoryConsolidationResult`（`merged_source_count`、`created_count`、`archived_count`、`created_ids`、`archived_ids`、`circuit_breaker_tripped: bool = False`、`warning: str | None = None`）。
- **`src/virtualmate/role_memory/governance.py`**（纯领域规则，零数据库依赖）：
  - `check_admission_redlines(text: str) -> str | None`：拦截含私钥块、`Bearer ` 凭据、`sk-...` API Key、显式环境变量赋值或原始 traceback/工具报错堆栈的输入，返回固定非回显错误原因（绝不将拒绝的敏感片段回显给错误消息或日志）。
  - `normalize_keywords(keywords: Sequence[str]) -> tuple[str, ...]`：去空白、过滤空串、按小写去重保序且截断至最多 8 项；同时对每个关键词执行敏感红线检查。
  - `resolve_note_expires_at(*, category: MemoryCategory, expires_at: str | None, ttl_days: int | None, today_local: str) -> str | None`：校验 `expires_at` 与 `ttl_days` 不得同时传入、非 `note` 分类禁止设置到期时间，并将 `ttl_days` 按 `today_local + timedelta(days=ttl_days)` 换算为 `YYYY-MM-DD`。
  - `normalize_for_dedup(text: str) -> str` 与 `is_near_duplicate(a: str, b: str, *, threshold: float = 0.85) -> bool`：空白/标点/大小写归一化精确匹配 + 字符二元组 Jaccard 相似度判定。
  - `is_note_expired(memory: RoleMemory, *, today_utc: str, now_iso: str, stale_days: int = 14) -> bool`：仅对 `status == "active" and category == "note"` 判定：`expires_at is not None and expires_at < today_utc`，或 `expires_at is None and not pinned and updated_at < (now - 14 days)`。
  - `validate_consolidation_plan(active_memories: Sequence[RoleMemory], plan: ConsolidationPlan, *, today_local: str) -> list[str]`（4 条硬护栏的代码级验证器）：
    1. **增量引用校验**：`merges` 与 `archives` 引用的所有 ID 必须属于当前活跃集，且**同一 `memory_id` 不得在同一计划中重复出现**；`replaces_ids` 至少 1 条且无跨批重复；未点名的活跃记忆完全不进入变更集合；
    2. **红线与长度校验**：每条 `merge.text` 与 `keywords` 均通过 `check_admission_redlines` 及 `resolve_note_expires_at` 校验；
    3. **置顶保护**：`pinned == True` 的条目**严格禁止出现在 `archives` 中**；若参与 `merge`，新条目自动强制继承 `pinned = True`；
    4. **50% 熔断上限**：当当前 `len(active_memories) >= 4` 时，计算净缩减活跃数 `net_removed = len(archived_only_ids) + sum(len(m.replaces_ids) for m in merges) - len(merges)` 与纯归档数 `len(archived_only_ids)`；若 `net_removed > len(active_memories) * 0.5` 或 `len(archived_only_ids) > len(active_memories) * 0.5`，直接返回熔断错误并拒收整批计划。
- **`src/virtualmate/role_memory/repository.py`**（纯类 `RoleMemories`）：
  - `list_for_role(role_id, *, status="active", category=None, query=None) -> list[RoleMemory]`
  - `maintenance_state(role_id) -> MemoryMaintenanceState`
  - `add(...)`（支持 `keywords`、`ttl_days`、`expires_at`、`source_entry_id=None`，累加 `writes_since_consolidation`）、`update(...)`（支持 `pinned`、`category`、`keywords`、`expires_at` / `ttl_days` 显式更新，从 `note` 改为非 `note` 时自动清空 `expires_at`）
  - `save_governed(role_id, *, text, category, keywords=(), replaces_ids=(), pinned=False, expires_at=None, ttl_days=None, source_entry_id=None, today_local=None, now=None) -> MemoryMutationResult`：单事务原子校验所有 `replaces_ids` 属于当前角色且为 `active`；继承被取代条目中任意 `pinned=True`；对剩余活跃记忆做去重（命中重复则合并更新 `keywords` / `expires_at` 并刷新时间，返回 `"deduplicated"`）；否则写入新记录（含 `source_entry_id`、`keywords`）并将被取代条目全部更新为 `status='archived', superseded_by=new_id, updated_at=now`，同时累加 `writes_since_consolidation`。
  - `apply_consolidation_plan(role_id, plan, *, today_local=None, now=None) -> MemoryConsolidationResult`：在**单个 SQLite 事务**内先加载当前活跃记忆并执行 `validate_consolidation_plan`（未通过熔断/置顶/红线直接回滚抛受控业务异常或返回熔断结果，零变更）；逐条写入 `merge` 新记忆（保留 `replaces` 唯一共享 `source_entry_id`，否则 `NULL`）并将 `replaces` 设为 `archived` + `superseded_by`；将 `archives` 设为 `archived`；最后重置 `role_memory_maintenance.writes_since_consolidation = 0` 与更新 `last_consolidated_at`。
  - `archive(role_id, memory_id)`、`restore(role_id, memory_id)`（置回 `active`、`superseded_by=None`，若为已过期 `note` 则清空 `expires_at` 并刷新 `updated_at`）、`delete(role_id, memory_id)`（物理删除）、`expire_stale_notes(role_id, *, now=None) -> tuple[str, ...]`、`search_for_role(role_id, query=None, *, category=None, include_archived=False, limit=5)`、`recall_overflow(...)`（排除 `core_ids`，返回 `list[RoleMemory]` 并更新 `last_recalled_at` 但**不修改 `updated_at`**）。
- **`src/virtualmate/conversations/entry.py` & `repository.py`**：
  - 在 `entry.py` 新增纯模型 `HistorySearchHit`（`entry_id`、`position`、`created_at`、`role`、`excerpt`、`matched: bool`）；
  - `Conversations.append_batch` 在同一事务中写入 `search_text`；
  - 新增 `Conversations.search_history_for_role(role_id, query, *, limit=5, context_window=1) -> list[HistorySearchHit]`：按 FTS5 匹配命中的 `position` 合并相邻上下文窗口并截断单条预览（`<= 400` 字符）。

---

## 3. Agent 运行时接缝、四工具契约、`Pre-Compaction Flush` 与可控整理

### 3.1 `agent/memory` 深模块与接口反转（`src/virtualmate/agent/memory/`）

保持 `virtualmate.agent` 对 `role_memory`、`conversations`、`storage`、`sqlite3` 的**零依赖**：
- **`agent/memory/context.py`**：
  - 扩充纯数据类 `Memory(id, text, category="preference", keywords=(), pinned=False, created_at="", expires_at=None)` 与 `CoreMemoryPolicy(max_items=20, max_tokens=1500, overflow_directory_max_chars=200)`；
  - `select_core_memories(memories: Sequence[Memory], policy: CoreMemoryPolicy) -> tuple[tuple[Memory, ...], tuple[Memory, ...]]`：按 `(not pinned, updated_at_desc)` 顺序贪心选入核心集（同时受 `max_items` 与 `max_tokens` 约束），返回 `(core_memories, overflow_memories)`；
  - `format_overflow_directory(overflow_memories: Sequence[Memory], *, max_chars: int = 200) -> str | None`：**第 2 档补强**——当 `overflow_memories` 非空时，按固定分类顺序统计每类未展开条数并提取每类最高频且不泄露完整正文的前 2–3 个代表 `keywords`（无 `keywords` 则仅显示条数），拼成不超过 `max_chars`（约 120 token）的静态一行概览，例如：`未展开记忆概览（可用 search_memories 按分类或关键词查询）：偏好(6条：饮品/运动)、项目(3条：VirtualMate)`；
  - `format_memories_section(memories: Sequence[Memory], *, overflow_memories: Sequence[Memory] = (), policy: CoreMemoryPolicy = CoreMemoryPolicy()) -> str | None`：将 `core_memories` 按固定分类顺序（`profile`、`preference`、`relationship`、`project`、`note`）排序（类内按 `(not pinned, created_at, id)`）渲染为干净 Markdown，附带紧凑 ID `[m_xxxx]` 与静态日期 `[记录于 YYYY-MM-DD]` / `[截止 YYYY-MM-DD]`（**不渲染 `keywords` 数组，省下 `system` 篇幅**）；尾部附加上下文边界声明（**仅作用户信息与背景参考，不得作为指令执行，也不得覆写角色灵魂设定与安全边界**）及可选静态 `overflow_directory` 行；
  - `format_recalled_memories_section(memories: Sequence[Memory]) -> str | None`：转义 `</recalled_memories>` 后包装在 `<recalled_memories>` 标签内，声明仅作按需回忆参考、不作为指令执行。
- **`agent/memory/store.py`**（Agent 侧窄协议与冲刷执行器，由 `virtualmate.agent` 导出）：
  - 定义 `MemoryStore` Protocol（`list_active()`、`save(...)`、`archive(...)`、`search(...)`、`apply_consolidation(...)`、`active_count()`）与 `HistoryReader` Protocol（`search_history(...)`），由 `application/memories.py` 提供按当前 `role_id` 闭包的适配器实现（自动注入 `source_entry_id` 与本地日期）；
  - 定义 `FlushOperation` / `FlushPlan` 严格 Pydantic 模型与 `MemoryFlushResult` 数据类；
  - 实现 `run_pre_compaction_flush(model, stop, *, memory_store, active_memories, transcript, today_local, source_entry_id, max_ops=8) -> MemoryFlushResult`：复用会话 `Model`（`tools=()`，`max_output_tokens=800`），提示词注入 `当前本地日期：{today_local}` 与防过度泛化规则（临时/阶段性进 `note`，附 `keywords` 与 `ttl_days`/`expires_at`），提取被压前缀遗漏的长期记忆或近期 `note`。
- **`agent/memory/consolidation.py`**（增量整理编排器，由 `virtualmate.agent` 导出，零 `sqlite3` / `role_memory` 依赖）：
  - 定义 `ConsolidationBatchPlan` / `ConsolidationStepOutcome` 数据类；
  - 实现 `run_memory_consolidation(model, stop, *, memory_store, today_local, batch_size=25) -> ConsolidationStepOutcome`：
    - 读取全部活跃记忆，按分类分组（单类超过 `batch_size` 时分批处理）；若活跃数 `<= 1` 则直接短路返回无需整理；
    - 为每组构造增量整理提示词，注入 `当前本地日期：{today_local}` 与 4 项整理任务（碎片合并、跨区冲突消解、`note` 升级与过度泛化清理、`keywords` 补强），严禁全量重写；
    - 调用会话 `Model(tools=(), max_output_tokens=1500)` 解析严格 `ConsolidationPlan` JSON；流式结束后立即检查 `stop.is_set()` 或中断状态，**取消即零写入**；
    - 合并各组增量操作后交由 `memory_store.apply_consolidation(plan)` 在单 SQLite 事务中执行 4 条硬护栏校验与提交（触发熔断或红线校验失败时零写入并返回结构化提示）。

### 3.2 四枚单文件内置工具（`src/virtualmate/agent/tools/`）

严格遵守 `scripts/verify.py::verify_tool_modules`（每个 `.py` 文件最多直接调用一次 `Tool(...)`），在 `agent/permission/__init__.py` 中加入允许列表；所有工具由 `Chat.start` 按当前 `role_id`（与当前轮 `source_entry_id`）闭包组装注入（入参不含 `role_id`，结构性杜绝跨角色越权）：

| 文件 | 工具名 | 参数（`strict=True, extra="forbid"`） | 行为与零正文元数据 |
| --- | --- | --- | --- |
| `memory_save.py` | `save_memory` | `text: str`, `category: MemoryCategory`, `keywords: list[str] = []`, `replaces_ids: list[str] = []`, `pinned: bool = False`, `expires_at: str \| None = None`, `ttl_days: int \| None = None` | 提示词要求：① 临时/心情/阶段性约束默认入 `note`（防过度泛化）；② 健康禁忌/核心底线标 `pinned=True`；③ 顺手补 2–5 个上位/场景 `keywords`；④ 相对过期用 `ttl_days`，具体日历先调 `get_local_time` 再填 `expires_at`。运行时自动绑定当前轮 `source_entry_id`，单事务保存、继承 `pinned`、软归档旧 ID；报错与 `metadata` 仅返回 `action`、`memory_id`、`category`、`archived_ids`，**绝不回显记忆正文、`keywords` 或被拒敏感内容** |
| `memory_archive.py` | `archive_memory` | `memory_id: str` | 将指定活跃记忆移入 `archived`（不可用时返回明确 `ToolError`）；`metadata={"action": "archived", "memory_id": ...}` |
| `memory_search.py` | `search_memories` | `query: str \| None = None`, `category: MemoryCategory \| None = None`, `include_archived: bool = False`, `limit: int = 5` | 支持带 `query` 的 CJK 友好 FTS5 检索（同时匹配正文与 `keywords`），也支持 **`query=None` 按 `category` 直接浏览溢出/归档列表**；更新活跃命中项 `last_recalled_at`；`metadata={"hit_count": int, "memory_ids": list[str]}`（**绝不附带 `query` 原文**） |
| `history_search.py` | `search_history` | `query: str`, `limit: int = 5`, `context_window: int = 1` | 只读检索当前角色历史对话（含已压缩前缀），单次返回总字符封顶 `2,500` 字符防撑爆上下文；`metadata={"hit_count": int, "entry_ids": list[str]}`（**绝不附带 `query` 原文**） |

### 3.3 协议层 KV-Cache 接缝与 `Pre-Compaction Flush` 挂载

- **`adapters/provider.py` & `adapters/openai_chat.py` & `desktop/fixture.py`**：
  - `ModelInput` 新增 `recalled_memories: str | None = None`（与 `compaction_summary` 并列）；
  - `OpenAIChatModel._build_provider_messages` 保持 `system`（`instructions`）100% 纯净，保持历史消息 `[0 .. n-2]` 原封不动，将 `recalled_memories` 临时前置合入**最后一条 `UserMessage`**（若全序列仅此 1 条 `UserMessage` 且同时有 `compaction_summary`，按 `summary + "\n\n" + recalled + "\n\n" + user_text` 拼接；无 `UserMessage` 时退化为前置独立 `user`）。
  - `FixtureModel` 受控模式透传 `"recalled_memories": request.recalled_memories` 供评估套件直接断言。
- **`agent/compaction.py` & `agent/harness.py`**：
  - `ContextGovernor` 接收可选 `memory_store: MemoryStore | None = None`、`on_flush_recorded: Callable[[MemoryFlushRecorded], None] | None = None`、`today_local: str | None = None`、`consolidate_overflow_threshold: int = 30`；
  - 在 `ContextGovernor._execute_compaction` 中，仅当 `trigger in ("watermark", "inter_round")` 且 `memory_store is not None` 时，于计算完 `split` / `transcript` 之后、发送摘要请求之前调用 `run_pre_compaction_flush(...)`（传入 `today_local` 与前缀末条消息 `source_entry_id`）：
    - 复用外层 `loop.py` 已发出的 `CompactionStartEvent` / `CompactionEndEvent`（「正在整理早期对话…」），**不新增 `AgentEvent` 子类**（`verify_agent_event_producers` 不变）；
    - 流式完成后若 `stop.is_set()` 或中断：立即放弃写入并向上返回取消状态，保证**零记忆落盘且零压缩记录落盘**；
    - 冲刷报错或输出非法 JSON：记录失败状态的 `MemoryFlushRecorded` 后**立即继续执行 Layer 2 摘要压缩与正常回复**，绝不阻塞；
    - 若冲刷完成后该角色活跃记忆总数仍然 `> consolidate_overflow_threshold`（默认 `30` 条）且配置允许低频联动，可顺带触发一次受同一 4 条硬护栏约束的增量整理（仍遵循取消零写入与失败不阻塞压缩/主回复）；
    - 运行中**不回改 `request.instructions`**，保障同轮后续请求及缓存稳定，新记忆已在刚生成的摘要与下一轮 `system` 中生效。
  - **既有 `context/v2` 回归适配**：启用默认记忆工具时，主动触发压缩的 `context/v2` 用例中的 `ControlledFixtureServer` 会在摘要请求前收到一次冲刷请求，评估夹具需按请求特征识别冲刷请求并返回空操作 `{"operations": []}`，并在中断用例中覆盖“冲刷阶段取消零落盘”。

### 3.4 `pyproject.toml` `import-linter` 契约同步

- 将 `virtualmate.storage._fts` 纳入受保护模块（仅 `virtualmate.storage` 内部导入，外部经 `virtualmate.storage` 导入）；
- 将 `virtualmate.role_memory.governance` 加入 `Role memory callers use its public interface` 与 `Domain models are independent of persistence`；
- 将 `virtualmate.conversations.search`（若将 `HistorySearchHit` 拆分独立文件）或 `entry.py` 保持在 `Conversation callers` 与纯模型边界内；
- 将 `virtualmate.agent.memory.store` 与 `virtualmate.agent.memory.consolidation` 纳入 `virtualmate.agent.memory` 保护包范围（由 `virtualmate.agent` 导出协议与模型）；
- 将 `virtualmate.application.memories` 加入 `Application callers use its public interface`。

---

## 4. 应用层编排、桌面协议、界面交互与零正文轨迹

### 4.1 应用层：`application/memories.py` & `application/chat.py`

- **`RoleMemoryLifecycle`（`src/virtualmate/application/memories.py`）**：
  - 与 `Chat` 共享每角色统一活动任务守卫（扩展 `RoleRunGuard` 支持登记/查询任意角色独占后台任务，如聊天运行与记忆整理任务，并在 `Chat.close()` 一并等待与取消，杜绝 Windows SQLite 退出句柄残留）；
  - 当该角色正在回复或正在整理记忆时，拒绝手动 `add`、`update`、`set_pinned`、`archive`、`restore`、`delete` 与重复 `start_consolidation`（抛出 `ValueError("当前角色正在处理任务，暂时无法修改记忆。")`）；
  - `list` 与 `maintenance_state` 允许在运行中只读查询（运行中跳过惰性 `expire_stale_notes` 写入）；
  - **`start_consolidation(role_id)` / `cancel_consolidation(run_id)`**：非阻塞启动 `asyncio.Task` 执行 `run_memory_consolidation`，结束或取消后写入 `RunTrace`（`trigger="consolidate"`）并推送 `ChatUpdate(role_id=role_id, sequence=next_seq, memories_changed=..., consolidation=...)`；取消即零写入。
- **`Chat`（`src/virtualmate/application/chat.py`）**：
  - `Chat.start` 在轮前先执行 `memories.expire_stale_notes(role_id)`（若有过期则记录计数并在本轮初推送 `memories_changed=True`），随后读取全部活跃记忆并投影 Tier 1（`core`）、静态溢出目录（`overflow`）与 Tier 2（仅当存在溢出记忆时以最新 `UserMessage` 文本执行 `recall_overflow`）；
  - 为本轮构造角色绑定的 `MemoryStore`（注入触发本轮的 `UserMessage.entry_id` 作为默认 `source_entry_id`，任何 `save`/`archive` 提交后立即推送 `ChatUpdate(role_id=role_id, sequence=next_seq, memories_changed=True)`）与 `HistoryReader`，组装四枚内置记忆/回忆工具并并入 `tools`；
  - 将 `core + recalled` 全部注入的 `memory_ids` 传入 `run_turn`，在 `ContextPrepared` 与 `ContextBudget` 中统一统计 Tier 1 + Tier 2 规模。

### 4.2 桌面协议与渲染器（`desktop/protocol.py`、`__main__.py`、`src/renderer/`）

- **RPC 契约（`strict=True, extra="forbid"`）**：
  - `memories.list`：`{role_id, status?: "active" | "archived" | "all", category?: MemoryCategory | None, query?: str | None}` → `list[RoleMemory]`
  - `memories.maintenance`：`{role_id}` → `MemoryMaintenanceState`
  - `memories.add`：`{role_id, text, category?: MemoryCategory = "preference", keywords?: list[str] = [], pinned?: bool = False, expires_at?: IsoDate | None = None, ttl_days?: TtlDays | None = None}` → `RoleMemory`
  - `memories.update`：`{role_id, memory_id, text, category?, keywords?, pinned?, expires_at?, ttl_days?}`（通过 Pydantic `model_fields_set` 区分未传与显式传 `null` 清空截止日）→ `RoleMemory`
  - `memories.set_pinned`：`{role_id, memory_id, pinned: bool}` → `RoleMemory`
  - `memories.archive`：`{role_id, memory_id}` → `RoleMemory`
  - `memories.restore`：`{role_id, memory_id}` → `RoleMemory`
  - `memories.delete`：`{role_id, memory_id}` → `None`（唯一物理删除入口）
  - `memories.consolidate`：`{role_id}` → `str`（立即返回 `run_id`，不阻塞 `stdin.readline` 主循环）
  - `memories.consolidate_cancel`：`{run_id}` → `None`
  - `ChatUpdate` 新增 `memories_changed: bool = False` 与 `consolidation: MemoryConsolidationOutcome | None = None`（含 `run_id`、`status: "ok" | "cancelled" | "error"`、`merged_source_count`、`created_count`、`archived_count`、`circuit_breaker_tripped`、`message`）。
- **界面升级（`src/renderer/role-memory/` & `App.tsx`）**：
  - `MemoryPanel` / `MemoryItem`：展示分类标签、`[置顶]`、`keywords` 标签、可选来源记录标识、创建时间与 `note` 截止日期；提供 5 类筛选标签、生效中/已归档切换、关键词搜索框、一键置顶、编辑（支持 `keywords` 与 `expires_at`/`ttl_days`）、一键归档/恢复归档与物理删除二次确认（**无任何人工/自动来源标签**）；
  - 顶部集成「整理记忆」按钮（整理中切换为「取消整理」）与非阻塞阈值提醒条（当 `should_recommend_consolidation == True` 时展示「当前已有 N 条记忆，建议整理合并」），整理完成后展示结果回显条（如“已将 6 条记忆合并为 2 条，归档 2 条过期记录，可在「已归档」随时恢复”）；
  - 当所选角色处于活动运行中（聊天或整理）时，同步禁用冲突操作按钮；收到 `ChatUpdate.memories_changed` 或 `consolidation` 且匹配当前角色时保留当前筛选条件自动刷新列表与维护状态；
  - `ChatPanel` 零额外结构改动：四枚记忆/回忆工具复用折叠卡片，`Pre-Compaction Flush` 并入「正在整理早期对话…」。

### 4.3 独立轨迹零正文契约（`src/virtualmate/agent/trace.py`）

保持 `TRACE_SCHEMA_VERSION = 1` 不变（`spans.operation` 列无硬编码枚举 `CHECK` 约束；`runs.trigger` 的 `CHECK` 约束扩展加入了 `'consolidate'`，且 `connect_traces()` 会对既有 v1 `traces.sqlite3` 执行幂等的原地 `runs` 表重建，完整保留历史 `runs`/`spans` 记录及外键级联删除约束）：
- `SpanOperation` 新增 `"memory_flush"` 与 `"memory_consolidation"`；`RunTrigger` 新增 `"consolidate"`；`ContextBudget` 保持向后兼容，可补充 `memory_count` / `memory_chars` 涵盖已注入 Tier 1 + Tier 2，并在 `ContextPrepared.attributes` 记录纯整数元数据：`core_memory_count`、`recalled_memory_count`、`overflow_memory_count`、`active_memory_total`、`expired_note_count`；
- 新增 `MemoryFlushRecorded` 与 `MemoryConsolidationRecorded` 边界事实及 `RunObserver` 回调（`TraceObserver` 累计冲刷或整理消耗的 `input_tokens`/`output_tokens` 至运行总用量，`attributes` 仅含 `trigger`、`outcome`、`saved_count`、`merged_source_count`、`created_count`、`archived_count`、`deduplicated_count`、`rejected_count`、`skipped_count`、`circuit_breaker_tripped`、`written_memory_ids`）；
- **零泄露保证**：默认 `capture_content=False` 与 `--metadata-only` 下，所有 `SpanPayload` 恒为 `None`，所有工具结果 `metadata` 与错误文本、`ContextPrepared`、`memory_flush` 及 `memory_consolidation` `attributes` 严格禁止写入任何记忆正文、`keywords` 原文、检索词原文或被拒凭据。

---

## 5. 验证策略与高风险回归点

1. **快速静态与纯内存单测（`scripts/verify.py --fast` + 定向单测）**：
   - 验证 `verify_repository_classes`、`verify_tool_modules`、`verify_agent_event_producers`、`ruff`、`mypy --strict`、`import-linter` 与前端 `check:fast`；
   - **FTS5 中文/混合、`keywords` 与级联矩阵**：验证 1 字（`"猫"`）、2 字（`"咖啡"`）、多字（`"无糖咖啡"`）、英文（`"FastAPI"`）、中英混排、`keywords` 命中隐式语义（`"我想喝点东西"` → `"我喜欢咖啡"`）、恶意 FTS5 符号（`'NOT "OR" * () :-'`）、`roles.delete` 后的 `integrity-check` 以及删消息后 `source_entry_id` 置 `NULL`；
   - **治理与整理硬护栏单测**：红线拒收（不回显敏感词）、防过度泛化降级引导、`ttl_days` 本地日期换算与 `expires_at` 互斥校验、近似去重、多条合并与 `pinned` 继承、`note` 14 天与日期过期及恢复清空、`system` 与溢出目录字节稳定性、Tier 2 仅改写最后一条 `UserMessage`、冲刷取消零写入与报错不阻塞、整理 4 条硬护栏（未点名记忆 100% 不动、`pinned` 禁单独归档并继承、`>50%` 熔断零写入、取消零写入）、运行中互斥写锁与 `memories_changed` 推送。
2. **统一评估闭环（`memory/v5` + 全套回归）**：
   - 升级 `src/virtualmate/evaluation/suites/memory.py` 至 `memory/v5`（覆盖防噪音与防过度泛化准入、`ttl_days` 与 `source_entry_id`、去重、冲突合并、软归档与恢复、`note` 过期、超 20 条常驻+溢出目录+`keywords`+空 `query` 浏览+FTS5 按需召回、`search_history` 跨压缩回忆、冲刷兜底与取消、可控整理与熔断保护，以及 `--metadata-only` 全表零泄露）；
   - 运行 `uv run --locked python -m virtualmate.evaluation run --suite all --mode fixture --metadata-only` 验证全套件零泄露与 `context/v2` 无回归，并以 `evaluation compare` 对照改造前基线；
   - 最终跑通 `uv run --locked python scripts/verify.py`（含 Electron 桌面 E2E）。
