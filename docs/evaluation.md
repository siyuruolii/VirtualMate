# 观测与评估体系

## 最小 Harness 与 Smoke 验证命令

本地与 CI 完整验证使用 `uv run --locked python scripts/verify.py`（日常快速迭代可用 `uv run --locked python scripts/verify.py --fast`）。真实模型单轮烟雾测试使用环境变量 `OPENAI_API_KEY` 配置凭据，再运行：

```powershell
uv run --locked python -m virtualmate.smoke --model deepseek-flash --base-url https://api.deepseek.com
```

当前固定合成案例为 `role-chat/v3`，角色提示词为 `warm-role/v1`，默认将轨迹写入 `.virtualmate/traces.sqlite3`（可通过 `--trace-db` 指定路径，默认仅记录元数据，可选 `--capture-content` 捕获脱敏正文）。模型适配器通过 OpenAI SDK 的 Chat Completions 接口调用兼容服务；v3 使用异步事件接口，v2 对应同步模型提交 `c77244e`。

历史参考：2026-11-18 在旧版 `role-chat/v1` 上运行了一次真实模型，模型返回 `deepseek-flash`，输入 79 token，输出 124 token，模型阶段约 5095 毫秒。运行标识为 `b863c3495b274971b7ec4b0c89d7dd63`，对应历史单文件轨迹为 `.virtualmate/traces/b863c3495b274971b7ec4b0c89d7dd63.json`（仅含元数据）。固定用例中用户希望用五分钟放松，模型回复如下：

> 就五分钟的话，试试这个：放下手机，喝几口温水，慢慢转两下肩膀，再闭眼做三次深呼吸——吸气4秒、呼气6秒。不用做得多标准，舒服就行。

## 每轮对话的运行轨迹

每次对话运行在独立本地数据库 `<data_dir>/traces.sqlite3`（WAL 模式，`TRACE_SCHEMA_VERSION = 1`）中生成一条结构化 `RunTrace`，与业务库 `virtualmate-v4.sqlite3` 物理隔离。单次运行以 `invoke_agent` 为根跨度，按实际顺序记录 `user_persistence`、`context`、`chat`、`execute_tool` 与 `persistence` 子跨度，关联实际选中的 `message_ids` 与 `memory_ids`、各阶段耗时、`ttft_ms`、模型与 token 用量、逐轮 `ContextBudget` 数值（含 `pruned_tool_result_count` 与 `pruned_chars`）以及工具错误分类 `error_type`。架构与生命周期细节见[架构指南](architecture.md#独立运行轨迹与隐私边界)、[ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md) 与 [ADR 0010](adr/0010-unified-conversation-entries.md)。

日常运行（桌面端与 `smoke.py`）默认 `capture_content=False`，严格仅保存元数据，禁止任何正文或工具载荷落盘。仅在使用合成或脱敏数据的评估运行，或本机显式设置 `VIRTUALMATE_TRACE_CAPTURE_CONTENT=1` 时，才按“先脱敏再截断”规则捕获 `SpanPayload` 预览。本机排错可使用 `python -m virtualmate.traces inspect --db <path>` 或 `export --db <path> --output <out.jsonl>`。

## 统一评估命令与产物布局

统一评估入口为 `python -m virtualmate.evaluation`（详见[设计文档](design/trace-eval.md)），提供四个子命令：`run`、`compare`、`render` 与 `promote`。

```powershell
# 1. 运行评估套件（工作目录建议放在被 Git 忽略的 .scratch/eval/）
uv run --locked python -m virtualmate.evaluation run `
  --suite all `
  --mode fixture `
  --output .scratch/eval/2026-11-26-baseline `
  --repeat 3 `
  --variant baseline

# 2. Before / After 成对对比并可选追加到 decision.tsv
uv run --locked python -m virtualmate.evaluation compare `
  --before .scratch/eval/2026-11-26-baseline `
  --after  .scratch/eval/2026-11-26-candidate `
  --output .scratch/eval/2026-11-26-diff `
  --decision-tsv .scratch/eval/decision.tsv `
  --hypothesis "..." --change "..." --verdict kept --note "..."

# 3. 从 report.json + eval_traces.jsonl 重新渲染报告
uv run --locked python -m virtualmate.evaluation render --input .scratch/eval/2026-11-26-baseline

# 4. 将达标运行晋升归档到版本库（仅复制便携产物，严禁带入 .sqlite3）
uv run --locked python -m virtualmate.evaluation promote `
  --from .scratch/eval/2026-11-26-candidate `
  --to docs/evaluations/results/2026-11-26-tool-loop-v1
```

### 子命令与常用参数

- **`run`**：
  - `--suite {memory|role|tool-loop|context|all}`（默认 `all`），也可用 `--cases id1,id2` 指定子集。
  - `--mode {fixture|real}`（必填）：`fixture` 运行离线受控/替代模型回归；`real` 调用真实模型（需设置 `OPENAI_API_KEY`，可选 `OPENAI_BASE_URL`、`OPENAI_MODEL`）。
  - `--output <dir>`（必填）：输出目录必须不存在或为空（携带 `--resume` 时除外）。
  - `--repeat N`（默认 `1`）：每个案例重复执行 $N$ 次，汇总 `pass_rate`、无偏估计 `pass@k`（汇报 $k=1$ 与 $k=N$）、连续可靠性 `pass^k`（汇报 $k=1$ 与 $k=N$）、`all_passed`、`elapsed_ms` / `input_tokens` / `output_tokens` / `round_count` 的中位数/极值/极差（$N \ge 4$ 时含四分位距 `iqr`），以及 `error_count`、`cancelled_count`、`max_requests_count`、`tool_error_count`。
  - `--resume`：校验 `<output>/run_meta.json` 中的 `suite`、`mode`、`requested_model`、`capture_content`、`variant`（允许调大 `--repeat`），清理未登记检查点的残余 `work/` 子目录，仅补跑缺失试验并按 `run_id` 去重追加 `eval_traces.jsonl`。
  - `--variant <label>`：自定义实验变体标识（默认自动采集 12 位 `git_sha` 及 `-dirty` 后缀）。
  - `--capture-content` / `--metadata-only`：`evaluation run` 默认开启 `--capture-content` 以便在轨迹和瀑布图中检查脱敏载荷；传入 `--metadata-only` 可显式验证零正文落盘契约。
- **`compare`**：按 `--before` 与 `--after` 目录中的 `report.json` 逐案例对齐（`improved`、`regressed`、`unchanged`、`added`、`removed`），生成 `diff.json`、`diff.md`、`diff.html`，并在指定 `--decision-tsv` 时按 `ry-eval` 表头（`id`、`hypothesis`、`change`、`before`、`after`、`delta`、`errors`、`regression`、`verdict`、`note`）追加一行实验台账。
- **`render`**：读取 `--input` 目录下的 `report.json` 与 `eval_traces.jsonl`，重新生成 `summary.md` 与单文件零外部依赖的 `report.html`。
- **`promote`**：将 `--from` 目录中的便携产物归档到 `--to` 目录（不存在或为空），严格拒绝包含任何 `.sqlite3` 文件。

### 产物分层与目录隔离

| 产物类别 | 文件路径 | 用途与归档规则 |
| --- | --- | --- |
| 便携产物（可 `promote` 至 `docs/evaluations/results/`） | `report.json`、`eval_traces.jsonl`、`summary.md`、`report.html` | 汇总指标、去重后的结构化 `RunTrace` 索引、Markdown 摘要与零 CDN 单文件交互瀑布图 HTML；仅这些文件允许晋升入版本库。 |
| 对比与实验台账（本地 `.scratch/eval/`） | `diff.json`、`diff.md`、`diff.html`、`.scratch/eval/decision.tsv` | 成对对比结果、零外部依赖对照 HTML 与调优决策台账。 |
| 运行时与断点状态（绝不 `promote`） | `run_meta.json`、`state/trials/<case_id>__trial-<k>.json`、`work/<case_id>/trial-<k>/traces.sqlite3`（及 `virtualmate-v4.sqlite3`、可选 `workspace/`） | 仅用于断点续跑与单次试验隔离执行；每个 `(case_id, trial)` 在独立数据目录运行真实 `virtualmate.desktop` 子进程，试验结束后读取 `traces.sqlite3` 并立即关闭连接。 |

## 现行评估套件与案例

评估套件定义位于 `src/virtualmate/evaluation/suites/`，共 4 个套件、14 个案例（均接入 `assert_span_tree_valid` 及 `--metadata-only` 下的 `assert_metadata_only` 全表零泄露检查）。

### 1. 手动记忆套件 `memory`（`manual-memory/v4`，5 例）

由早期的手动记忆基线迁移到统一 `EvalSession` 与 `RunTrace.memory_ids` 断言，持续验证以下五类行为：

| 案例 ID | 通过条件 |
| --- | --- |
| `restart` | 用户手动添加的记忆在后端重启后仍可查看，同一角色后续回复的 `memory_ids` 注入该 ID 且 `ContextBudget.memory_count == 1`。 |
| `isolation` | 仅为角色 A 添加的记忆不会出现在角色 B 的记忆列表或上下文中（`memory_count == 0`）。 |
| `edit` | 跨角色修改与空白文本编辑被拒绝，合法编辑保留原 ID，重启后新对话使用更新后的内容。 |
| `delete` | 跨角色删除被拒绝；删除记忆并重启后，旧聊天记录完整保留，后续运行 `memory_ids` 为空且不会自动恢复该记忆。 |
| `chat-no-write` | 用户在对话中表达偏好，当前对话可以使用该消息，角色记忆列表与 `memory_ids` 保持为空。 |

### 2. 角色交互套件 `role`（`role-interaction/v2`，4 例）

覆盖完整角色卡、指令组装（`role-instructions/v1.1`）与工具协同：

| 案例 ID | 验证重点 |
| --- | --- |
| `persona-contrast` | 对比温和务实的「小岚」与冷峻直白的「阿衡」对同一输入的回复差异、指令隔离与无 OOC 自称。 |
| `relationship-dialogue` | 验证仅界面展示的 `summary` 不入系统指令、`relationship` 与 `example_dialogue` 生效，且不将示例虚构事件当成真实经历。 |
| `edit-next-turn` | 会话中编辑 `soul`、`summary`、`relationship`（`avatar: keep`），验证旧历史与记忆保留且下一轮起立即按新设定组装指令。 |
| `persona-with-tool` | 委托角色调用 `get_local_time`（`fixture` 模式由 `ControlledFixtureServer` 驱动），检查工具引导注入、`execute_tool` 跨度与口吻保持。 |

### 3. 多轮工具循环套件 `tool-loop`（`tool-loop/v1`，3 例）

全部开启 `needs_workspace=True`，在隔离工作区内验证多轮工具链、失败恢复、取消续接与轮次上限：

| 案例 ID | 支持模式 | 验证重点 |
| --- | --- | --- |
| `multi-round-tool-chain` | `fixture`、`real` | 串联 `get_local_time` 与 `read` 读取 `notes/schedule.txt`，校验 `round_count >= 2`、跨轮 `ContextBudget.history_message_count` 单调递增以及 `user_persistence` / 每轮 `persistence` 成对跨度。 |
| `tool-error-and-recovery` | `fixture`、`real` | `fixture` 下通过 `ControlledFixtureServer` 同轮注入未注册工具（`denied`，含凭据参数脱敏断言）、非法参数（`invalid_args`）与越界路径（`tool_error`），第 2 轮成功恢复；`real` 下读取不存在文件并校验 `tool_error` 与如实结束。 |
| `tool-cancellation-and-cap` | `fixture`（`real` 模式记为 `skipped`） | 第一部分通过 `ControlledFixtureServer`（`hold_cancel=True`）配合 `send_and_stop` 在工具轮后流中段取消，校验 `status="cancelled"`、`stop_reason="cancelled"`、未执行调用记 `skipped=True` 与 `error_type="interrupted"`，再用 `continue_run`（`trigger="continue"`）续接完成；第二部分脚本化 8 轮工具调用，校验 `round_count == 8`、第 8 轮调用记 `skipped=True` 与 `error_type="request_limit"`、整次运行 `status="error"`、`stop_reason="max_requests"` 且绝无第 9 次请求。 |

### 4. 长对话上下文管理套件 `context`（`context/v1`，2 例）

全部开启 `needs_workspace=True`，验证模型自适应高/低水位历史工具结果裁剪、占位元数据保留、重启单调重放与完整用户历史不变量（设计见[历史工具结果裁剪设计](design/tool-result-pruning.md)）：

| 案例 ID | 支持模式 | 验证重点 |
| --- | --- | --- |
| `tool-pruning-below-watermark` | `fixture`、`real` | 多轮读取中等体积项目笔记且远低于高水位线，验证全程 `compaction_applied=False`、`pruned_tool_result_count=0`，第 3 轮模型请求中首轮工具输出原文完整保留。 |
| `tool-pruning-watermark-reclaim` | `fixture`、`real` | 多轮调用 `get_local_time` 与 `read` 读入 3 份约 12,000 中文字符日志跨过 32K 高水位，验证从旧到新裁剪至 19.2K 低水位、结构化元数据占位与短结果/当前批保护、后端重启后 UI `messages.list` 完整保留原文且模型上下文单调重放并保持滞回带零误裁。 |

真实模型运行后均应结合 `summary.md` / `report.html` 的人工评审清单抽样复核角色口吻与工具协同效果。可复现的失败经脱敏后加入回归集，记录方式见[工程协作与记录](engineering-workflow.md)。

- 当前新体系真实模型基线：[2026-11-26-trace-eval-real-v1](evaluations/results/2026-11-26-trace-eval-real-v1/summary.md)（`deepseek-chat` / `deepseek-flash`，`memory` 5/5、`role` 4/4、`tool-loop` 2/2 通过、`tool-cancellation-and-cap` 按设计 `skipped`，`human_review: reviewed`，含 [交互报告](evaluations/results/2026-11-26-trace-eval-real-v1/report.html)；同期 `smoke.py` `role-chat/v3` 默认零正文与 `--capture-content` 双模式实测通过）。

## 历史评估归档与参考

`docs/evaluations/` 与 `docs/evaluations/results/` 下保留重构前各版本基线与真实模型归档，作为只读历史证据供追溯（对应旧版多文件 JSON 轨迹或旧评估命令格式）：

- 手动记忆历史版本：可新建多对话版本的 [手动记忆基线 v1](evaluations/manual-memory-v1.md)、[完整评估 v2](evaluations/manual-memory-v2.md) 与 [v2 真实模型结果](evaluations/results/2026-11-18-memory-real/result.md)（`deepseek-flash`，5/5 通过自动初筛）；持续角色聊天接入后的 [手动记忆 v3](evaluations/manual-memory-v3.md)。
- 桌面流式运行验收：[可中断的桌面流式运行 v1](evaluations/streaming-v1.md)。
- 角色交互质量评估历史归档：[角色交互质量评估 v1](evaluations/role-interaction-v1.md)、调优前基线 [2026-11-26-role-real](evaluations/results/2026-11-26-role-real/result.md) 与收紧指令至 `role-instructions/v1.1` 后的复测 [2026-11-26-role-real-v2](evaluations/results/2026-11-26-role-real-v2/result.md)。

## 工具与多轮运行

完整验证命令同时运行工具循环的替代模型测试、OpenAI 请求的合成流测试以及 Electron 桌面测试。验证同一运行中工具结果回送顺序，拒绝与无效参数，停止时补齐中断结果，最多 8 次模型请求，以及保存失败时整批回滚。模型流回归区分用户停止与无终态断流，并检查收到完整响应后的停止时序。工具执行回归检查进度在执行结束前发布、轮次边界顺序，以及保存失败后不再发起模型请求。桌面用例从正常入口调用时间工具，检查默认折叠和停止后重启继续是否沿用保存结果。真实模型的工具选择和最终回答应另行验收。

默认 DeepSeek 端点的带工具请求使用非思考模式。DeepSeek 的思考模式需要在后续工具轮次回传推理内容。见 [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)与[工具调用示例](https://api-docs.deepseek.com/guides/tool_calls/)。

## 长对话上下文压缩

首版历史工具结果高/低水位裁剪与统一只增 `conversation_entries` 事实流（[ADR 0010](adr/0010-unified-conversation-entries.md)）已接入 `ContextBudget`（`compaction_applied`、`pruned_tool_result_count`、`pruned_chars`）与 `context/v1` 评估套件。后续引入 LLM 滚动摘要压缩（`CompactionEntry`）或调整水位策略时，继续先跑改造前基线，再用同一批 `context/v1` 及扩展长对话案例配合 `evaluation compare` 比较关键事实保留率、输入 token、峰值上下文与延迟，报告逐例退化、对应 trace 及决策记录。
