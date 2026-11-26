# Trace 与 Eval 设计决策记录

Verified against: `main@e361f47` (2026-11-26)

本文记录 `ry-grill` 需求对齐阶段确认的产品决策、取舍理由、明确排除项（Non-Goals）与验收标准，供后续 `ry-design` 与 `ry-plan` 直接继承。

## 已确认产品决策

### 1. 统一重构目标与本轮范围（Q1 / Q8）
- **定位**：对 VirtualMate 的 **Trace（运行轨迹）** 与 **Eval（评估体系）** 进行统一重构，建立一套可扩展的本地观测与受控迭代调优闭环，同时支撑日常本地排错以及记忆、角色、工具循环与后续长对话上下文压缩的持续评估。
- **本轮落地范围**：新 Trace 底座 + 新 Eval 框架 + 迁移既有 `memory`（5 例）与 `role`（4 例）评估套件 + 新增 **3 个代表性工具循环（`tool-loop`）评估用例**（验证多轮工具链、错误/拒绝/参数校验恢复、取消与 8 次模型请求上限）。
- **明确分期**：完整的工作区文件/宿主命令（`read`/`write`/`edit`/`bash`）专项评估与长对话上下文压缩专项评估，留待各自专题直接复用本轮底座建设。

### 2. 统一树形 Span 模型与显式内容捕获开关（Q2）
- **统一模型**：采用一套对齐 OpenTelemetry GenAI 语义的层级 Run + Span 模型（`invoke_agent` 根跨度 + `user_persistence` / `context` / `chat` / `execute_tool` / `persistence` 子跨度 + 数值化上下文预算指标）。
- **日常默认关闭（严格零正文）**：默认仅记录标识（`run_id`、`role_id`、`conversation_id`、`message_ids`、`memory_ids`）、起止时间与耗时、运行终态与停止原因、分轮模型名与 token / 上下文预算数值、工具名与执行状态/错误类型等元数据；**绝不落盘任何角色设定、用户输入、模型回复、记忆正文、工具参数或工具输出**。
- **显式开启开关（评估或本机调试）**：通过显式开关（如评估默认或本机环境变量 `VIRTUALMATE_TRACE_CAPTURE_CONTENT=1`）在同一套 Span 模型上附加经过敏感信息脱敏与长度截断的正文及工具参数/结果摘要。

### 3. 纯本地零外部服务与精简依赖（Q3）
- **决定**：保持纯本地运行与极简 Python 依赖（仅维持既有 `openai`、`pydantic` 与 Python 3.13 标准库），命名、指标与流程对齐 OpenTelemetry GenAI 与 `ry-eval`。
- **取舍**：不引入外部 SaaS 观测平台、Docker 服务或重型第三方观测/评估框架（如 Langfuse、Arize Phoenix、Braintrust、Inspect AI、Pydantic Evals 或 OTel SDK）。

### 4. 独立本地 SQLite 存储与生命周期（Q5 / Q9 / Q10）
- **独立存储**：日常运行轨迹写入独立本地 SQLite 数据库 `<data_dir>/traces.sqlite3`（WAL 模式），与业务数据库 `virtualmate-v3.sqlite3` 物理隔离。
- **采集边界**：严格聚焦 Agent 运行与 Span 树记录；**不做**进程级全局异常劫持（不接管 root `logging`、`sys.excepthook` 或事件循环未捕获异常钩子）。
- **保留与淘汰策略**：正常终态（`ok`）轨迹默认保留 **90 天**；异常或中断终态（`error` / `cancelled`）轨迹**永久保留**。
- **角色删除隔离**：用户删除角色（`roles.delete`）时，**不级联删除** `traces.sqlite3` 中已脱敏的元数据轨迹，保持排错统计完整性并避免删角事务反向耦合独立观测库。
- **故障隔离**：观测库初始化失败或运行时写盘失败绝不阻断正常对话或业务数据提交，仅通过 `ChatOutcome.warning` 向桌面端报告警告。

### 5. 统一 Eval 框架、随机性度量与报告产出（Q5 / Q6 / Q7）
- **运行与归档隔离**：评估每个试验在独立隔离数据目录内使用 `traces.sqlite3`；评估 CLI 统一导出便携产物 **`report.json` + `eval_traces.jsonl`**，并自动生成 **Markdown 摘要报告** 与 **单文件零依赖 HTML 交互轨迹/对比报告**。日常调优运行放在被忽略的 `.scratch/eval/`，达标后归档至 `docs/evaluations/results/`（归档目录不含 `.sqlite3`）。
- **评估方法**：以**确定性规则与 Span 树断言 + 人工评审清单**为主；本轮**不内置 LLM-as-a-Judge**（避免额外调用成本与裁判偏差）。
- **实验迭代能力**：CLI 原生支持 `--repeat N`（统计通过率、`pass@k`、`pass^k` 与延迟/token 中位数及波动区间）、`--resume` 断点续跑、自动记录 `git_sha` / `variant`，以及 **Before / After 成对对比**（兼容 `.scratch/eval/decision.tsv` 决策台账）。
- **界面范围**：本轮专注后端、CLI 与静态离线报告，不改动 Electron / React 桌面前端 UI。

### 6. 迁移与兼容策略（Q4）
- **历史归档只读**：`docs/evaluations/results/` 下已有历史评估归档保持原样只读不动。
- **现行体系统一迁移**：现行 `memory`（5 例）与 `role`（4 例）评估套件、桌面端轨迹写入、`smoke.py`、Python 单元测试以及 Electron Node E2E 测试（`chat.test.mjs`、`streaming.test.mjs`）**全部统一迁移**到新 Trace/Eval 体系，不长期保留两套并行旧格式。

## 明确排除项（Non-Goals）

- 不引入外部观测平台（Langfuse / Arize Phoenix / Braintrust）或重型观测/评估框架（Inspect AI / Pydantic Evals / OTel SDK）。
- 本轮不内置 LLM-as-a-Judge 自动打分器。
- 本轮不改动 Electron / React 桌面界面（不在聊天页展示每轮耗时/token 或内嵌 Trace 浏览器）。
- 不做进程级全局错误收集器（不接管 root `logging`、`sys.excepthook`、`threading.excepthook` 或 asyncio loop exception handler）。
- 本轮不建设完整的工作区文件/命令工具评估套件或长对话上下文压缩评估套件。

## 验收标准

1. **日常零正文与完整元数据**：默认关闭内容捕获时，`traces.sqlite3`（WAL）完整记录 `run_id`、`role_id`、`conversation_id`、起止时间/耗时、终态/停止原因、分轮模型名与 token/上下文预算数值、工具调用名/状态/耗时/错误类型；自动化测试校验默认轨迹不含任何角色设定、用户输入、回复、记忆正文、工具参数或输出。
2. **显式开关与脱敏截断**：显式开启内容捕获后，同一套 Span 模型记录经凭据脱敏与长度截断的正文及工具参数/结果摘要，并稳定导出到 `eval_traces.jsonl`；轨迹写盘失败时对话与业务入库仍正常完成并给出 `ChatOutcome.warning`。
3. **架构边界与生命周期**：`traces.sqlite3` 与 `virtualmate-v3.sqlite3` 物理隔离，满足 `import-linter` 与仓库静态分离约束；超过 90 天的 `ok` 轨迹被自动清理，超过 90 天的 `error` / `cancelled` 轨迹永久保留；`roles.delete` 不清除 `traces.sqlite3` 记录；Windows 下关闭桌面后端后可立即清理数据目录，无句柄残留。
4. **评估闭环与套件迁移**：`memory`（5 例）、`role`（4 例）与新增 `tool-loop`（3 例）均在新体系下通过 `fixture` 离线回归；CLI 完整跑通 `--repeat N`（含 `pass@k` 与 `pass^k`）、`--resume`、`compare`（Markdown + 单文件 HTML + `decision.tsv`）与 `promote`（零 `.sqlite3` 归档）。
5. **全量验证门禁**：`uv run --locked python scripts/verify.py` 全部通过（含 Python 静态/单测及 Electron Node E2E），且历史归档 `docs/evaluations/results/` 未被改动。
