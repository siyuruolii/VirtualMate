# 记忆治理与历史回忆（Memory Governance & History Recall）设计决策记录

Verified against: `main@3b21b44` (2026-11-28)

本文记录 `ry-grill` 与架构对齐阶段确认的产品与边界决策、明确排除项（Non-Goals）与验收标准，作为后续 [架构设计](design/memory-governance.md)、`ry-plan` 切片与 `ry-implement` 实现的依据。上游基线见 [领域术语](../GLOSSARY.md)、[ADR 0002](adr/0002-role-owned-memory.md)、[ADR 0003](adr/0003-agent-runtime-boundary.md)、[ADR 0006](adr/0006-continuous-role-chat.md)、[ADR 0007](adr/0007-bounded-tool-loop.md)、[ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md)、[ADR 0010](adr/0010-unified-conversation-entries.md)、[ADR 0011](adr/0011-memory-governance-and-history-recall.md)、[长对话摘要压缩设计决策记录](decisions-compaction.md) 与 [记忆治理与历史回忆架构设计](design/memory-governance.md)。

## 已确认产品与架构边界决策

### 1. 双轨分离（角色长期记忆 vs 历史对话回忆）与存储形态（Q1 / Q3 / Q4 / 路线讨论）
- **决定**：
  - **双轨职责分离**：
    - **角色长期记忆（Semantic + Note）**：沉淀并持续演进对用户的长期认知与近期动态/待办，不承担“历史对话流水账”职责；
    - **历史对话回忆（Episodic Recall）**：直接利用已有无损 `conversation_entries` 经本地 SQLite FTS5 提供只读 `search_history` 检索工具，在早年对话被 Layer 2 摘要压缩出活跃窗口后仍能精准回查当时说过的具体细节。
  - **单角色隔离与 SQLite 单一事实源**：继续坚持**严格按角色隔离**（不引入跨角色共享的「全局用户记忆池」）与**本机 SQLite 单一事实源**，零外部新依赖（不引入 Embedding API、外部向量库或每角色独立 Markdown 文件双写）。
  - **数据库升级**：遵循 [engineering-workflow.md](engineering-workflow.md#开发数据重置与证据保留) 开发期约定，升级至 **`virtualmate-v5.sqlite3`（`SCHEMA_VERSION = 5`）** 重建 `role_memories` 表、新增轻量维护状态表 `role_memory_maintenance`、扩充 `conversation_entries` 检索索引并挂载同库 FTS5 虚表（本轮不做 v4 旧库自动迁移）。
- **理由**：SQLite 行级 ACID 事务、外键级联删除（`ON DELETE CASCADE`）与 Windows 锁安全在高频局部更新/归档场景远优于整文件重写，同时内置 FTS5 无需任何外部服务即可支撑中文与英文检索。

### 2. 统一平等记忆模型、来源可追溯与归档安全网（Q2 / Q9 + 检索与溯源补强）
- **决定**：
  - **不区分人工 / 模型来源权限**：废弃早期纯手动写入限制（见 [ADR 0011](adr/0011-memory-governance-and-history-recall.md)），不设 `manual` 与 `auto` 双权限层级或界面来源标签。人工添加用于初始化或随时修正角色记忆，模型在后续对话中对所有记忆拥有平等的治理能力（新增、演进更新、合并多条冲突记忆、淘汰移除）。
  - **统一结构化字段**：
    - **5 类受控分类**：`preference`（偏好）、`profile`（个人事实）、`relationship`（互动约定）、`project`（长期事项）、`note`（近期动态与待办）；
    - **检索词垫片 `keywords`**：每条记忆附带可选关键词列表（最多 8 个上位词/场景词，如“喜欢咖啡”附 `["喝", "饮品", "饮料", "提神"]`），编入 FTS5 `search_text` 参与检索但**不占 Tier 1 `system` 正文篇幅**；
    - **来源指针 `source_entry_id`**：可选关联 `conversation_entries(entry_id)`（`ON DELETE SET NULL`）。人工添加为 `NULL`；聊天中调用 `save_memory` 由运行时自动绑定本轮触发的 `UserMessage` `entry_id`；`Pre-Compaction Flush` 写入绑定被压前缀末条消息 `entry_id`；整理合并保留唯一共享来源或置 `NULL`（原旧条来源随 `archived` + `superseded_by` 完整留存，便于面板追溯出处）；
    - **生命周期与追溯字段**：`status`（`active` 生效中 / `archived` 已归档）、`pinned`（置顶标记，优先保留在常驻核心层）、`superseded_by`（可选，指向取代它的新记忆 ID）、`expires_at`（可选 `YYYY-MM-DD`，仅 `note` 允许设置），以及 `created_at` / `updated_at` / `last_recalled_at`。
  - **冲突解决与合并继承**：新旧事实演进或发现多条已有记忆冲突时（例如旧记忆“喜欢无糖咖啡”遇上新对话“最近戒咖啡改喝豆浆了”），模型可将其整合为演进后的单一活跃记忆（如“曾经喜欢无糖咖啡，现在戒咖啡改喝豆浆了”），并将被取代的旧记忆立即移出活跃集合；若被取代条目中包含 `pinned=True`，新条目自动继承置顶。
  - **归档安全网（Soft-Archive Safety Net）**：模型执行演进更新、冲突合并、移除或全盘整理时，旧条目一律转为 `status = 'archived'`（立刻退出活跃上下文与冲突集合，但保留在桌面面板「已归档」视图供用户找回恢复，防止模型偶发误删不可逆）；**物理删除仅限用户在桌面面板手动确认执行**。

### 3. `note` 近期便签的差异化时效治理与日期锚点（新增 `note` 形态 + `ttl_days` 补强）
- **决定**：
  - **`note` 定位**：专门记录跨几天到几周的近期事件与待办（如出差、面试、等体检报告、报销提醒），保存时尽量写明具体日期而非模糊相对词（如“明天”“下周”）。
  - **`ttl_days` 与日期锚点（解决模型盲区）**：
    - 因主对话 `system` 为保护 KV Cache 不注入动态日期，为避免模型填写 `expires_at` 时幻觉日期，为 `save_memory`、冲刷与整理计划增加可选整数 **`ttl_days`（`1..365` 天，仅 `note` 可用，与 `expires_at` 二选一）**，由后端按本机当前本地日期确定性换算为准确的 `YYYY-MM-DD`；
    - 工具描述明确提示：涉及具体日历日期（如“下周三”）时先调用 `get_local_time` 再落绝对日期 `expires_at`，相对天数（如“7 天后过期”）可直接使用 `ttl_days`；
    - `Pre-Compaction Flush` 与「记忆整理」本身是独立请求，不伤主对话 KV Cache，因此直接在其提示词注入 **`当前本地日期：YYYY-MM-DD`** 锚点。
  - **差异化自动过期与完成归档**：
    - 对话中确认事项已完成时，模型主动将其归档（若产生长期影响可顺手沉淀至 `profile` / `project`）；
    - 若设置了 `expires_at` 且已过截止日期，或未设置 `expires_at` 且未置顶（`pinned=False`）超过默认保质期 **14 天**未更新，系统在轮前/列表查询时惰性将其温和转入 `archived`（退出活跃上下文，仍可在「已归档」找回，不自动物理删除）；
    - 用户手动恢复已过期的 `note` 时，系统自动清除已过期的 `expires_at` 并刷新 `updated_at`，防止下一次检查立刻重归档。

### 4. 双路径写入触发、准入与防过度泛化治理（Q5 / Q6 / Q10 + 规则膨胀防御）
- **决定**：
  - **两路触发共用同一套治理规则**：
    1. **主路径（日常闲聊零额外请求）**：为角色配备受控记忆工具（新增/演进合并、归档移除、检索记忆、回忆历史对话），模型在对话中按需即时调用；
    2. **兜底路径（低频防稀释 `Pre-Compaction Flush`）**：仅在长对话即将触发 Layer 2 主动滚动摘要压缩（`watermark` / `inter_round`）前，对即将被压掉的早期前缀原文补跑一次记忆冲刷，捞出自然对话中流露但未及时调用工具记下的长期事实与近期便签；修订 [decisions-compaction.md](decisions-compaction.md) 中“压缩链路零触碰记忆”的旧约束。硬超限（`overflow`）应急恢复跳过冲刷，优先保证立即减容与重试。
  - **准入红线与防过度泛化（Over-Generalization）**：
    - **硬性拒收**：严格拒绝将当轮即结束的一次性微任务、工具原始日志/报错、瞬时情绪吐槽、凭据密钥写入长期记忆（校验单条非空白且 `<= 500` 字符）；
    - **默认降级原则**：带有时间限定、单次心情或阶段性状态的约束（例如“今天感冒不想喝冰的”“今天赶工回复简短点”），**一律先记入带过期时间的 `note`**，而不是永久 `preference` 或 `relationship`；只有跨场景稳定偏好或用户明确声明“以后一直……”才写入长期分类；
    - **高风险置顶引导**：引导模型对健康禁忌、过敏信息、核心称呼与不可违背底线主动标记 `pinned=True`，稳驻 Tier 1 常驻区；
    - **去重**：内容与现有活跃记忆重复或高度重合（归一化精确匹配或字符二元组 Jaccard 高相似）时原地刷新而不重复堆积。
  - **取消与异常降级**：
    - `Pre-Compaction Flush` 期间用户点击「停止」，立即中止流式提取且**零写入**，并按取消收敛；
    - 冲刷模型报错、超时或返回非法 JSON 时，记录非致命失败轨迹后**绝不阻断后续摘要压缩与主回复**；
    - 显式记忆工具校验/执行失败沿用现有工具错误分类，不回滚已入库用户消息。

### 5. 两级预算注入、零依赖召回补强（第 1 + 第 2 档）与 KV-Cache 保护（Q7）
- **决定**：
  - **Tier 1 常驻核心层（注入 `system`）**：设置明确预算上限（默认最多 **20 条** 且总计约 **1,500 token**），按确定性优先级 `pinned DESC, updated_at DESC` 挑选；渲染时按固定分类顺序（`profile` → `preference` → `relationship` → `project` → `note`）输出干净 Markdown 段落与紧凑短 ID（`m_<8hex>`），`note` 使用静态绝对日期（`[记录于 YYYY-MM-DD]` / `[截止 YYYY-MM-DD]`），不按 `last_recalled_at` 重排、不使用相对时间词，保证只读轮次 `system` 字节级稳定；同时在 `## 角色记忆` 明确声明**记忆仅作背景与偏好参考，不得覆写 `RoleProfile.soul` 的核心性格与安全边界**。
  - **零 Embedding 的两档长尾召回补强**：
    - **第 1 档（`keywords` 垫片 + 空查询分类浏览）**：`keywords` 一起编入 FTS5 `search_text` 缩小隐式语义鸿沟（如“想喝点东西”可命中附有 `["喝", "饮品"]` 的“喜欢咖啡”）；同时 `search_memories` 支持 `query` 留空，直接按 `category`（及 `include_archived`）翻看溢出或归档列表；
    - **第 2 档（小预算静态「溢出目录」）**：仅当存在未进入 Tier 1 的溢出活跃记忆时，在 `## 角色记忆` 尾部确定性附加一行极短静态概览（约 `<= 120` token / `200` 字符，按固定分类顺序汇总条数与溢出记忆高频 `keywords`，如 `未展开记忆概览（可用 search_memories 按分类或关键词查询）：偏好(6条：饮品/电影/运动)、项目(4条：VirtualMate/装修)`），零额外 LLM 调用，在只读/未增删轮次保持 `system` 字节级稳定，让模型直观知晓未展开领域并主动精准召回。
  - **Tier 2 按需召回层（不改 `system`，护住 KV Cache）**：仅当角色活跃记忆超出常驻预算时启用：
    - 回合前用当前最新用户输入跑本地 CJK 友好 SQLite FTS5 匹配（命中正文与 `keywords`），选出未在常驻层的 Top-5 相关记忆，临时前置附着到协议层**最后一条 `UserMessage`**（不修改 `system`、不改动历史消息前缀、不入库 `conversation_entries`，既保跨轮前缀缓存又保单轮多工具轮次缓存）；
    - 四枚工具常驻注册（不随是否超 20 条动态增减 schema），避免跨阈值时击穿工具声明缓存。

### 6. 桌面治理面板、运行中写保护、轨迹零正文与评估升级（Q8 / Q10 / Q11）
- **决定**：
  - **桌面治理界面**：`MemoryPanel` 升级为统一治理视图——支持 5 类标签/筛选、生效中/已归档视图切换、关键词搜索、展示/编辑 `keywords` 与可选来源记录标识、置顶切换、一键归档/完成、恢复已归档与物理删除二次确认（不显示人工/自动标签）；顶部展示非阻塞整理建议条与「整理记忆」入口；后端产生自动写入/归档/整理或惰性过期时，通过 `ChatUpdate.memories_changed` 推送实时刷新。聊天流保持克制（工具调用沿用默认折叠卡片，`Pre-Compaction Flush` 并入现有「正在整理早期对话…」提示）。
  - **运行中写保护**：沿用并扩展 `RoleRunGuard` 为每角色统一互斥守卫——角色正在回复或正在执行记忆整理期间，暂禁该角色的冲突写操作（手动增删改置顶归档恢复、发起聊天、编辑/删除角色与另一路并发整理），只允许只读查看，杜绝并发竞态。
  - **轨迹零正文隐私**：`traces.sqlite3` 维持 `TRACE_SCHEMA_VERSION = 1`，新增 `memory_flush` 与 `memory_consolidation` 跨度及纯数值/ID/枚举元数据；默认 `capture_content=False` 与 `--metadata-only` 下**严禁任何记忆正文、`keywords` 原文、检索关键词原文或被拒凭据落盘轨迹表**。
  - **评估套件升级**：将 `memory` 评估套件由 `manual-memory/v4` 升级为 **`memory/v5`**，并兼容既有 `context/v2` 压缩夹具；实现后沿用 `evaluation compare`（`fixture` 模式）对照验收，是否追加 `--mode real` 由项目负责人结合 API 成本确认。

### 7. 用户可控触发的记忆整理（Memory Consolidation）与 4 条硬护栏
- **决定**：
  - **整理职责（全盘上帝视角治理）**：解决长期累积导致 Tier 1 拥挤或跨区隐性冲突，聚焦四件事——① 碎片合并（如“喜欢美式”+“不加糖”+“早上喝”→“习惯每天早上喝无糖美式”）；② 跨 Tier 1/溢出区冲突消解；③ `note` 升级沉淀至 `profile`/`project` 与清理过期/过度泛化条目；④ 为长尾记忆补强 `keywords`。
  - **用户可控触发（不做隐形后台守护线程）**：
    - **主入口**：`MemoryPanel` 提供「整理记忆」按钮（受每角色互斥运行锁保护；整理过程中支持用户随时取消，取消即零写入）；当某角色活跃记忆 `> 20` 条或距上次整理累积写入 `>= 10` 条时，面板顶部展示非阻塞温和提醒（「当前已有 N 条记忆，建议整理合并」），由用户自主拍板本次模型调用；
    - **可选低频联动**：仅当长对话本身已触发主动 Layer 2 摘要压缩且活跃记忆严重超标（`> 30` 条）时，才在冲刷/压缩链路低频联动一次整理；平时闲聊零后台开销与隐形账单。
  - **4 条代码级硬护栏（防止「越整理越失忆」）**：
    1. **只输出增量操作计划，绝不全量重写**：按分类分组（超大分类分批）传入活跃记忆，模型只能输出严格 JSON 操作指令 `merge(replaces_ids, text, category, keywords, pinned, ttl_days/expires_at)` 与 `archive(memory_id)`；**凡是操作计划里未点名的记忆，代码层 100% 原样不动**；
    2. **全部走 `archived` 安全网 + 单事务原子提交 + 结果回显**：整批操作在单个 SQLite 事务内提交，被合并/淘汰的旧条目统一转入 `archived` 并写入 `superseded_by`，面板清晰反馈本次合并/归档统计并提示可在「已归档」恢复；
    3. **代码层硬性门控**：`pinned=True` 的记忆**禁止单独 `archive`**，参与 `merge` 时新记忆强制继承 `pinned=True`；**50% 熔断上限**（当活跃记忆 `>= 4` 条时，单次整理若试图纯归档或净减少超过当前活跃总数 `50%`，整批熔断拒收、零写入并提示异常）；新条目同步通过长度与敏感凭据红线；
    4. **复用会话 `Model` 与零正文观测**：整理调用强制 `tools=()`，仅向 `traces.sqlite3` 写入耗时、token、合并/归档/熔断计数，严守默认零正文契约。

## 明确排除项（Non-Goals）

- 不做跨角色共享的「全局用户记忆池」。
- 不引入 Embedding 模型、外部向量数据库（`sqlite-vec` 等）或每角色独立 `.md` 文件双写同步。
- 不引入 Letta 风格的后台常驻异步 Sleep-Time 守护线程。
- 不做人工/模型双权限分级，不引入「待审批候选收件箱」或「冲突待审队列」。
- 不做按时间自动物理硬删（模型仅软归档，物理清除仅限用户在界面手动触发）。
- 不做 `virtualmate-v4.sqlite3` 到 `v5` 的旧库数据迁移（按开发期约定直接建 `v5` 库）。
- 不新增独立记忆提取/整理模型环境变量（继续复用会话 `Model`）。

## 验收标准

1. **SQLite v5、级联与 CJK 检索**：`virtualmate-v5.sqlite3`（`SCHEMA_VERSION = 5`）正常建库，删角时 `ON DELETE CASCADE` 同步清理 `role_memories`、`role_memory_maintenance`、`conversation_entries` 与两张 FTS5 虚表（`integrity-check` 零孤儿）；`source_entry_id` 随对应消息删除自动置 `NULL`；1 字、2 字及多字中文、英文、混合及恶意符号查询稳定可用。
2. **统一治理、防过度泛化、`ttl_days` 与安全网**：支持 5 类受控记忆、`keywords` 与 `source_entry_id`；`ttl_days` 按本地日期准确换算 `expires_at` 且与 `expires_at` 互斥校验；凭据/日志与当轮微任务被红线拒绝，临时阶段性约束默认降级为 `note`；重复记忆原地去重；模型演进与多条冲突合并继承 `pinned` 且旧条目转 `archived`（可恢复），物理删除仅由用户手动触发。
3. **`note` 生命周期与历史回忆**：`note` 到期或未置顶超 14 天惰性归档、恢复时清除过期截止日；`Pre-Compaction Flush` 与记忆整理提示词均携带当前本地日期锚点；早年对话被摘要压缩后，模型可通过 `search_history` 从 `conversation_entries` 召回当时讨论的原始细节。
4. **双层注入、两档召回补强与 `Pre-Compaction Flush` 边界**：超 20 条/1,500 token 时 Tier 1 与小预算静态溢出目录稳定在 `system`（含不覆写 `RoleProfile.soul` 声明），`keywords` 命中隐式语义召回且 `search_memories` 支持空 `query` 按分类浏览；Tier 2 Top-5 经最后一条 `UserMessage` 临时注入且不破坏只读轮 `system` 与多轮工具前缀稳定性；主动压缩前 `Pre-Compaction Flush` 能补记遗漏事实，冲刷中取消零落盘，报错/非法 JSON 不阻断摘要压缩与主回复。
5. **用户可控记忆整理与 4 条硬护栏**：`MemoryPanel` 展示门槛提醒与「整理记忆」异步可取消入口；整理仅执行增量 `merge`/`archive`（未点名记忆 100% 不动）、单事务走 `archived` 安全网并回显统计、`pinned` 禁单独归档并继承、`>50%` 熔断零写入、取消零写入，且与角色聊天/编辑互斥。
6. **零正文轨迹与全量回归**：默认 `capture_content=False` 与 `--metadata-only` 下 `traces.sqlite3` 全表零记忆正文、零 `keywords` 原文、零检索词原文、零被拒凭据；`memory/v5` 与 `context/v2` 等全套 `fixture` 评估及 `uv run --locked python scripts/verify.py` 全量通过。
