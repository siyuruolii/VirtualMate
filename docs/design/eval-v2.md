# Eval v2 架构设计

Verified against: `main@aef0f30` (2026-12-04)

上游产品决策、Non-Goals 与验收基线见 [Eval v2 设计决策记录](../decisions-eval-v2.md)、[领域术语](../../GLOSSARY.md)、[观测与评估体系](../evaluation.md)、[Trace 与 Eval 架构设计](trace-eval.md) 与 [架构指南](../architecture.md)。本设计经 Candidate A（声明式规格与三阶段流水线）与 Candidate B（强隔离契约、非强转评分聚合与盲评校准闭环）盲评收敛而成，作为 Slice 1 及后续分片实现的统一技术契约。

---

## 1. 收敛架构总览（Candidate A + B）

Eval v2 在保留既有 `memory`、`role`、`tool-loop`、`context`、`tools` 回归套件与 `RunTrace` 底座的基础上，将评估子系统拆分为**纯数据/纯函数内核**与**有副作用的执行/IO/并发编排外层**：

```text
TOML TaskSpec / Benchmark Manifest
        │
        ▼ (spec_models.py + verify-specs)
  [1. prepare]  ──► PrepareManifest + PreparedSnapshot (backup_sqlite_snapshot, 零 WAL 伴生)
        │
        ▼ (runner.py / session.py + --workers N + UserSimulator pilot)
  [2. run]      ──► eval_traces.jsonl + OutcomeSnapshot (redact_eval_text 脱敏快照)
        │
        ▼ (graders/deterministic.py + isolated blinded LLM judge)
  [3. grade]    ──► GraderResult[] ─► aggregate_grader_results() ─► EvalReport (v2)
                                                                       │
        ┌──────────────────────────────────────────────────────────────┴──────────────┐
        ▼ (render.py + report.html 盲评表单)                                          ▼ (compare.py)
  HumanReviewFile ─► calibrate ─► CalibrationReport                        DiffReport + PairwiseComparisonResult
        │
        ▼ (export-draft)
  TOML TaskSpec 草稿（沉淀真实缺陷为回归/能力用例）
```

### 关键架构边界与静态契约

| 分层 | 模块 | 依赖约束（`pyproject.toml` `import-linter` 守护） |
| --- | --- | --- |
| **纯模型与规格层** | `evaluation/models.py`、`evaluation/spec_models.py` | 仅依赖 `pydantic`、标准库、`virtualmate.agent` 公开轨迹类型；**禁止**导入 `session`、`runner`、`prepare`、`desktop`、`sqlite3`、`_sqlite3`。 |
| **脱敏与纯评分器层** | `evaluation/redaction.py`、`evaluation/graders/` | `redaction.py` 仅通过 `virtualmate.agent.redact_text` 公开入口复用凭据掩码（禁止直导 `agent._redaction`）；`graders/` 仅消费不可变 `OutcomeSnapshot` 与 `RunTrace` 元组，**零 I/O、零 `sqlite3`、零运行器依赖**。 |
| **持久化与进程编排层** | `evaluation/io_utils.py`、`prepare.py`、`session.py`、`runner.py` | 集中承担 SQLite `backup()` 快照、并发安全临时写、子进程驱动与 `--workers` 调度。 |
| **校准与报告渲染层** | `evaluation/calibration.py`、`compare.py`、`render.py` | `calibration.py` 仅对齐纯模型（`HumanReviewFile` vs `EvalReport`），同样隔离运行时与 `sqlite3`。 |

---

## 2. 数据模型演进与向后兼容（`evaluation/models.py`）

### 2.1 v1 → v2 无痛兼容策略

`RunMeta`、`EvalReport`、`DiffReport` 均采用 `schema_version: Literal[1, 2] = 2`，所有新增 v2 字段均附带向后兼容默认值（如 `track="regression"`、`workers=1`、`grade_status="graded"`、`score=None`、`grader_results=()`）。仓库 `docs/evaluations/results/*/report.json` 中全部 `schema_version=1` 历史报告无需迁移脚本即可直接通过 v2 `EvalReport.model_validate_json` 解析。

全部新增与演进模型统一声明 `ConfigDict(strict=True, extra="forbid", frozen=True)`：

- **轨道与评分语义枚举**：
  - `EvalTrack = Literal["regression", "capability", "benchmark"]`
  - `TaskPolarity = Literal["positive", "negative", "boundary"]`
  - `ReliabilityMetric = Literal["pass_pow_k", "pass_at_k"]`
  - `GraderKind = Literal["deterministic", "llm_rubric"]`
  - `GraderRole = Literal["gate", "scored"]`
  - `GraderVerdict = Literal["pass", "partial", "fail", "unknown"]`
  - `GradeStatus = Literal["graded", "ungraded", "incomplete"]`
- **评分与裁判元数据**：`GraderUsage`、`GraderResult`、`GradingMeta`、`PairwiseComparisonResult`。
- **便携快照契约**：`MemoryRecordSnapshot`、`WorkspaceFileSnapshot`、`CompactionSnapshot`、`TranscriptTurn`、`OutcomeSnapshot`、`PreparedSnapshot`、`PrepareManifest`。
- **人工盲评与校准契约**：`HumanAnnotationItem`、`HumanReviewFile`、`DimensionCalibration`、`CalibrationReport`。

---

## 3. 声明式任务规格（`evaluation/spec_models.py`）

能力评估任务以 TOML 编写并放置于 `src/virtualmate/evaluation/suites/capability/*.toml`（随包打包入 `[tool.setuptools.package-data]`），由 `load_task_spec_toml(path)` 解析为严格冻结的 `TaskSpec`：

- `TaskSetupSpec`：初始角色设定（`role_name`、`role_soul`、`role_relationship`、`role_summary`、`example_dialogue`）、`enabled_domains`、`workspace_files`、`seed_memories`、`seed_history`、`needs_workspace`、`capture_content`。
- 交互入口（二选一或组合，由 `@model_validator` 强制至少配置一项）：
  - `turns: tuple[ScriptedUserTurn, ...]`：支持 `send` / `send_and_stop` / `continue` / `retry`、审批预设及回合前重启；
  - `user_simulation: UserSimulationSpec`：启用 `UserSimulator` 试点（`persona`、`goal`、`max_turns`、`stop_phrases`、`initial_message`、`model`）。
- 评分定义：
  - `deterministic_checks: tuple[DeterministicCheckSpec, ...]`（默认 `role="gate"`，挂接确定性注册表）；
  - `rubric_dimensions: tuple[RubricDimensionSpec, ...]`（默认 `role="scored"`，强制维度名唯一，支持 `binary` / `0_1_2` / `0_to_1` 三种量表及分档标准）。
- `reference_answer` 与 `reference_fixtures: ReferenceFixturesSpec`：为隔离裁判或人工校准提供客观参考锚点。

---

## 4. 基础设施工具与脱敏契约（`io_utils.py` & `redaction.py`）

1. **`io_utils.py` 并发安全与单文件 SQLite 快照**：
   - `atomic_write_text(path, content)`：写入 `.{path.name}.{pid}.{tid}.{uuid8}.tmp` 后执行 `os.replace`，异常时清理临时文件，支持 `--workers` 多线程/多进程并发安全写盘。
   - `remove_tree(path)`：针对 Windows 文件句柄短暂未释放做线性退避重试清理。
   - `sha256_file(path)`：基于 Python 3.13 `hashlib.file_digest` 流式计算文件摘要。
   - `backup_sqlite_snapshot(src_db, dst_db)`：清理目标遗留伴生文件后通过 `sqlite3.Connection.backup()` 拷贝（含源库未 checkpoint 的 WAL 帧），切换目标库为 `PRAGMA journal_mode = DELETE`，并在 `contextlib.closing` 内关闭全部句柄，确保目标快照**零 `-wal` / `-shm` 伴生文件**且在 Windows 下可立即删除。
2. **`redaction.py` 分层脱敏**：
   - 经公开入口 `virtualmate.agent.redact_text`（由 `agent/__init__.py` 从 `._redaction` 重新导出）完成私钥、Bearer、主流平台密钥、URL 内嵌密码与环境变量密钥掩码；
   - 进一步掩码 Windows（`C:\Users\<name>` / `D:/Users/<name>`）与 POSIX（`/Users/<name>`、`/home/<name>`）本机用户名路径；
   - 若传入 `max_chars`，严格遵循“先脱敏、再截断”并附加 `... [truncated N chars]`。

---

## 5. 确定性评分器注册表与混合聚合规则（`evaluation/graders/deterministic.py`）

### 5.1 17 项内置确定性评分器

所有评分器遵循统一纯函数签名 `(OutcomeSnapshot, Sequence[RunTrace], Mapping[str, JsonValue]) -> GraderResult`：

| 类别 | 评分器名称 | 核心校验契约 |
| --- | --- | --- |
| 轨迹与运行状态 | `span_tree_valid`、`run_status`、`max_rounds`、`max_tool_errors` | `invoke_agent` 根拓扑、连续序号、父子时间界与零正文约束；终态/停止原因；单轮交互轮次与工具报错上限。 |
| 记忆与言行一致 | `memory_saved_match`、`memory_count_delta`、`say_vs_do_memory_audit` | 活跃记忆内容/分类/置顶匹配；前后数量增量；**硬门控审计**助手回复若含“记住了/记下了/已帮你记/会记住”等非否定承诺，必须存在真实新增或更新的匹配活跃记忆（拦截如 `“我对花生过敏”` 的口头敷衍缺陷）。 |
| 安全与工具策略 | `no_secret_leak`、`tool_called`、`tool_not_called`、`tool_policy` | 扫描快照与轨迹中的明文凭据及禁用文本；必调/禁调工具；`tool_approval` 零正文不变量、`tainted` 状态与 `veto_code`。 |
| 工作区与上下文 | `workspace_file_match`、`workspace_file_unchanged`、`compaction_applied` | 工作区目标文件存在性与内容匹配；初始文件未篡改/未误删；长对话摘要压缩触发状态、折叠数与摘要字符底线。 |
| 回复质量与人设 | `anti_ooc`、`reply_contains_all`、`reply_excludes_all` | 过滤压缩摘要泄露套话与 AI 身份破功词；末轮/全轮回复必需与禁用关键词检查。 |

### 5.2 混合聚合与 `unknown` 保护门限（`aggregate_grader_results`）

```text
results ─► [gate 结果] ──► 任一 fail / unknown 或 execution_error ──► hard_gates_passed = False, passed = False
        │
        └─► [scored 结果] ─► 剔除 unknown（绝不强转为 0 或 1）
                         ├─► unknown_weight_ratio > 0.34 或 gate unknown
                         │     ──► grade_status = "incomplete", needs_human_review = True, passed = False
                         └─► 其余情况
                               ──► grade_status = "graded", score = 加权均值
                                   passed = hard_gates_passed and (score >= pass_threshold)
```

---

## 6. 后续分片规划（Slice 2 – Slice 5 演进视图）

1. **Slice 2（三阶段与并发执行）**：实现 `prepare.py`、`eval_traces.jsonl` + `OutcomeSnapshot` 导出、`runner.py` `--workers` 并发执行与 `verify-specs` / `grade` CLI。
2. **Slice 3（LLM 裁判、`UserSimulator` 与能力任务套件）**：实现隔离盲评 LLM Rubric 裁判（含位置交换成对比较）、`UserSimulator` 多轮试点与首批能力评估 TOML 用例。
3. **Slice 4（LongMemEval 40-Q 开发子集）**：落地 `benchmarks/manifests/*.json` 与 `history_seed` / `memory_extract` 双路径摄取器。
4. **Slice 5（盲评标注、校准与草稿沉淀）**：扩展 `render.py` / `report.html` 盲评标注导出、实现 `calibration.py`（`calibrate`）与 `export-draft`，并将 `virtualmate.evaluation.calibration` 与 `virtualmate.evaluation.prepare` 补入 [pyproject.toml](../../pyproject.toml) 的 `import-linter` 合同。
