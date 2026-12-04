# Eval v2（能力评估、离线复评与人机校准）设计决策记录

Verified against: `main@aef0f30` (2026-12-04)

本文记录 Eval v2 在 Gate 1 阶段确认的产品目标、评估哲学、架构取舍、明确排除项（Non-Goals）与验收标准，作为 [Eval v2 架构设计](design/eval-v2.md) 及后续分片实现的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[观测与评估体系](evaluation.md)、[Trace 与 Eval 设计决策记录](decisions-trace-eval.md)、[Trace 与 Eval 架构设计](design/trace-eval.md)、[ADR 0002](adr/0002-role-owned-memory.md)、[ADR 0003](adr/0003-agent-runtime-boundary.md)、[ADR 0007](adr/0007-bounded-tool-loop.md) 与 [ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md)。

---

## 已确认产品与评估体系决策

### 1. 双轨评估定位：回归评估（Regression）与能力评估（Capability）+ 基准赛道（Benchmark）

- **回归评估轨（`track="regression"`）**：延续既有 5 个回归套件（`memory/v5`、`role-interaction/v2`、`tool-loop/v1`、`context/v2`、`tools/v1`，共 29 例），支持 `fixture` 离线快速回归与 `real` 真实模型校验，默认可靠性指标采用 `pass^k`（`pass_pow_k`），强调已知底线零退化与确定性门控。
- **能力评估轨（`track="capability"`）**：面向存在提升空间的真实复杂场景（非饱和 headroom），显式覆盖三类任务极性（`positive` 正向完成、`negative` 拒答/防越权/零误写、`boundary` 边界模糊/冲突/超限恢复），默认采用 `pass@k`（或按任务显式配置 `pass^k`），由声明式 TOML `TaskSpec` 驱动。
- **外部基准轨（`track="benchmark"`）**：引入 **LongMemEval 40 题开发子集（40-Q dev subset）**，严格区分两条对比摄取路径——`history_seed`（预埋多轮历史对话条目，重点检验长对话压缩与 `search_history` 回溯）与 `memory_extract`（预置提取后的角色记忆，重点检验双级记忆召回 `search_memories` 与记忆治理）。

### 2. 混合评分体系：硬门控（Gate）+ 连续分（Scored）+ 隔离盲评 LLM 裁判 + 离线 `grade`

- **混合评分模型**：单次试验同时支持两类评分角色（`GraderRole`）：
  1. `gate`（硬门控）：任一门控返回 `fail` 或 `unknown` 即一票否决 `passed=False`（记录 `hard_gates_passed=False`），防止局部高分掩盖安全越权、幻觉承诺或轨迹不变量破坏；
  2. `scored`（连续分）：按权重计算 `[0.0, 1.0]` 加权连续得分（离散档位映射 `pass=1.0 / partial=0.5 / fail=0.0`），并与任务 `pass_threshold`（默认 `0.75`）比较。
- **`unknown` 非强转不变量与 `> 34%` 不完整门限**：
  - 当裁判模型报错、超时、拒答或返回无法解析结果时，必须严格记为 `verdict="unknown", score=None`，**严禁强转为 `0` 或 `1`**；
  - 计算连续得分时仅将 `unknown` 从已知权重分母中剔除；
  - 若任意 `gate` 返回 `unknown`，或 `unknown` 占总权重比例 `unknown_weight_ratio > 0.34`（如 3 维度中 ≥ 2 维未知、2 维度中 ≥ 1 维未知），自动将试验标记为 `grade_status="incomplete"`、`needs_human_review=True` 且 `passed=False`。
- **隔离盲评 LLM 裁判与成对比较**：
  - 裁判仅接收脱敏后的 `OutcomeSnapshot` 与可选 `reference_answer` / `reference_fixtures`，剥离 `variant`、`git_sha` 等候选身份标签（`blinded=True`）；
  - Before/After 对照支持位置交换（position-swapped）成对比较（`PairwiseComparisonResult`），显式检测前后换位不一致以抑制位置偏好。
- **离线 `grade` 子命令**：将执行与评分彻底解耦，可针对已落盘的 `OutcomeSnapshot` + `eval_traces.jsonl` 反复调整 Rubric 或切换裁判模型重新评分，无需重跑被测对话。

### 3. 三阶段流水线（`prepare` / `run` / `grade`）与 `--workers` 并发执行

- **`prepare`**：按任务规格预构造隔离的初始环境快照（`PrepareManifest` / `PreparedSnapshot`），使用 `sqlite3.Connection.backup()` 导出纯净单文件 SQLite 快照（零 `-wal`/`-shm` 伴生文件并计算 SHA-256），使同一基线快照可复用到多个变体对比。
- **`run`**：在各自隔离工作目录执行试验，通过 `--workers N` 并发加速真实模型评估；所有检查点与报告写入使用含 `pid`、`tid` 与随机后缀的同目录临时文件 + `os.replace` 原子落盘，并导出脱敏后的 `OutcomeSnapshot`。
- **`grade`**：离线或运行末段执行确定性评分器与 LLM Rubric 评分器，汇总产出 v2 `EvalReport`。

### 4. 声明式 TOML `TaskSpec`、`verify-specs` 与 `UserSimulator` 试点

- **TOML `TaskSpec` + `verify-specs`**：能力评估任务以 TOML 声明（存放在 `src/virtualmate/evaluation/suites/capability/*.toml`），经严格 Pydantic 模型 `TaskSpec` 校验，并提供 `verify-specs` CLI 静态验证所有规格文件的字段合法性、确定性评分器注册存在性与 Rubric 维度唯一性。
- **`UserSimulator` 试点**：除固定脚本轮次（`turns`）外，通过 `UserSimulationSpec` 支持由独立模拟用户模型按人设（`persona`）、目标（`goal`）、停机短语（`stop_phrases`）与轮次上限（`max_turns`）驱动多轮自然对话。

### 5. `report.html` 盲评标注、`calibrate` 人机校准与 `export-draft` 闭环

- **`report.html` 盲评标注**：单文件零依赖交互式报告内嵌匿名盲评卡片，评审人可在隐藏 `variant` 信息的前提下逐条给出 `verdict`、分维度评分与批注，导出便携 JSON（`HumanReviewFile`）。
- **`calibrate` 子命令**：将人工盲评结果（`HumanReviewFile`）与自动评分器输出对齐，逐维度计算精确一致率（`exact_agreement`）、Cohen's Kappa（`cohen_kappa`）及均值偏差（`mean_bias`），输出 `CalibrationReport`。
- **`export-draft` 子命令**：将失败试验或待复核案例的脱敏快照一键导出为 TOML `TaskSpec` 草稿，沉淀真实缺陷为可复用回归/能力测试。

### 6. 种子缺陷优先治理与安全 PR 边界

- **代表性种子缺陷——记忆“言行不一致”（Say-vs-Do Discrepancy）**：例如用户告知 `“我对花生过敏”` 时，模型在回复中口头承诺 `“记住了”` / `“记下了”` / `“已帮你记”` / `“会记住”`，但未真正调用 `save_memory` 或未留下匹配的活跃 `RoleMemory`。Slice 1 即落地确定性硬门控评分器 `say_vs_do_memory_audit` 自动捕获该类缺陷。
- **延后至独立 PR 的安全项**：`web_fetch` 的 Fake-IP / DNS 重绑定进阶 SSRF 漏洞修复及对应对抗测试拆出至单独安全 PR，不与 Eval v2 改造耦合。

---

## 明确排除项（Non-Goals）

- 不引入任何新的第三方 Python 依赖（仅使用既有的 `openai`、`pydantic` 与 Python 3.13 标准库，包括 `tomllib`、`sqlite3`、`hashlib` 等）。
- 不破坏已有 `docs/evaluations/results/*/report.json`（`schema_version = 1`）的解析兼容性；v2 仅以向后兼容的附加默认字段演进 `EvalReport` / `RunMeta` / `DiffReport`。
- 不允许 `evaluation.models`、`evaluation.spec_models`、`evaluation.graders` 或 `evaluation.calibration` 反向依赖 `session`、`runner`、`prepare`、`desktop` 或 `sqlite3`。
- 不在本轮内修复 `web_fetch` Fake-IP SSRF（由独立安全 PR 专项处理）。
- 不将人工盲评标注、LLM 裁判提示词调整与被测应用代码绑定到 Electron/React 桌面 UI（保持纯后端与零外部依赖静态 HTML 闭环）。

---

## 验收标准

1. **v1 向后兼容与严格模型契约**：历史 `docs/evaluations/results/*/report.json`（`schema_version=1`）全部通过 v2 `EvalReport` 校验；所有 v2 新增模型严格启用 `ConfigDict(strict=True, extra="forbid", frozen=True)`。
2. **硬门控、连续分与 `unknown` 非强转**：`say_vs_do_memory_audit` 可准确捕获口头“记住了”但未持久化匹配活跃记忆的假通过；`aggregate_grader_results` 正确执行门控一票否决、`unknown` 剔除分母计算以及 `gate unknown` 或 `unknown_weight_ratio > 0.34` 强制标记 `incomplete` + `needs_human_review=True`。
3. **跨平台静态门禁与零依赖隔离**：Windows 并发下 `backup_sqlite_snapshot` 产出零 `-wal`/`-shm` 单文件库且可立即删除临时目录；`redact_eval_text` 委托公开 `virtualmate.agent.redact_text` 并清除 Windows/POSIX 用户主目录；`scripts/verify.py --fast`（含 win32/linux 双平台 `mypy --strict`、`ruff`、`import-linter`、`verify_python_docstrings`、`verify_doc_links`）100% 通过。
