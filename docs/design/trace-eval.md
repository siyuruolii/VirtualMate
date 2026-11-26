# Trace 与 Eval 子系统架构设计

Verified against: `main@e361f47` (2026-11-26)

上游需求与验收基线见 [Trace 与 Eval 设计决策记录](../decisions-trace-eval.md)、[领域术语](../../GLOSSARY.md) 与 [ADR 0009](../adr/0009-local-sqlite-trace-and-opt-in-content.md)。本设计经两份独立盲评方案（Candidate A / Candidate B）对比收敛而成，作为后续 `ry-plan` 拆解与 `ry-implement` 实现的技术契约。

---

## 1. 设计目标与关键架构取舍

本轮重构将原本分散在 `agent/trace.py`（扁平阶段清单，缺工具执行、缺时间戳与运行终态）、`chat.py`（单文件 JSON 落盘）与 `evaluation/`（只读局部元数据、缺少步骤回放与前后对比）的观测与评估能力，收敛为**纯本地、零外部服务、零 UI 改动、默认零正文隐私安全**的统一基础设施，并遵守仓库既有边界（[架构指南](../architecture.md)、[ADR 0003](../adr/0003-agent-runtime-boundary.md)、[ADR 0007](../adr/0007-bounded-tool-loop.md)、[pyproject.toml](../../pyproject.toml)、[verify.py](../../scripts/verify.py)）。

### 关键架构取舍

| 决策点 | 选定方案 | 备选方案与淘汰原因 | 已接受成本 / 风险 |
| --- | --- | --- | --- |
| 模型与持久化分层 | 纯 Pydantic 模型、脱敏、边界事实、`RunObserver` / `TraceObserver` 与 `TraceSink` 协议留在 `virtualmate.agent.trace`；SQLite WAL 建表、CRUD、淘汰与导出归独立新包 `virtualmate.traces` | 全放进 `traces` 并由 `agent` 导入（违反 `agent` 禁止直连/传递依赖 `sqlite3` 与业务持久化）；放进 `virtualmate.storage`（违反业务/存储包与 `agent` 独立原则，且将业务库迁移与观测库演化耦合） | `application/chat.py` 依赖窄协议 `TraceSink`，由 `desktop/__main__.py` 完成装配 |
| 跨度采集接缝 | 外部事件流订阅者（`TraceObserver` 实现 `RunObserver` 协议）：`agent/loop.py` 彻底移除旧 `record_model` 回调与全部 trace 依赖，仅发布标准 `AgentEvent`（工具失败分类写入 `ToolResultMessage.metadata["error_type"]`）；`TraceObserver` 在运行外层订阅 `AgentEvent` 流，并接收 `harness.py`（`ContextPrepared`）与 `chat.py`（`PersistenceRecorded`）两条极简边界事实，自动计时、增量计算每轮 `ContextBudget` 并按真实时序组装 `RunTrace` 交给 `TraceSink` | (a) 显式向 `Chat -> harness -> loop` 透传 `TraceCollector` 主动打点（采集代码侵入核心循环，新增观测消费者需改运行代码）；(b) 新增 `AgentEvent` 子类携带轨迹/持久化数据（违反 `verify_agent_event_producers` 约束并污染桌面 JSON-RPC 线协议）；(c) 建设完整插件宿主与通用领域事件总线（超出当前单体桌面应用体量） | `failed_tool_result()` 在 `ToolResultMessage.metadata` 中附加封闭枚举 `error_type` 字段（沿用 ADR 0007 结构化元数据契约，不改变模型适配层或前端展示）；多轮 `ContextBudget` 由 `TraceObserver` 基于 `ContextPrepared` 与后续 `MessageEndEvent` 增量推算 |
| Span 层级与时序 | 单一根跨度 `invoke_agent`（`parent_span_id=None, sequence=0`），按真实因果时序平铺 `user_persistence`、`context`、`chat`、`execute_tool`、`persistence` 子跨度并标记 `round_number`，保留通用 `parent_span_id` 承接未来 `compaction` 等嵌套跨度 | 将 `execute_tool` 挂在 `chat` 下（`chat` 在工具启动前已结束，违反父子时间包含约束）；每轮包一层虚拟 `turn` Span（增加约 1/3 跨度行噪声且未提供超出 `round_number` 的有效信息） | 读取时按 `round_number` 即可聚合每轮视图，无需解析多余中间层 |
| SQLite 表结构 | 混合结构：高频过滤/统计字段（`status`、`stop_reason`、`model`、token、耗时、`ttft_ms`、`tool_name`、`error_type`）建为强类型索引列；低频元属性与预算存 JSON 列，可选正文存 `payload_json` | 单表 `runs(run_id, blob_json)`（无法走索引做 90 天淘汰或工具错误聚合，且 Node 测需整表解析 JSON）；EAV 属性表（本地单机库过度范式化，读写事务与 SQL 查询繁琐） | 若后续新增核心查询维度需做局部列或 `user_version` 升级 |
| 淘汰执行方式 | 桌面启动时尽力执行一次 `prune_expired(90d)`，并在后续 `TraceStore.record()` 中以至多每 24 小时一次的节流执行，仅删除 `status = 'ok'` 且过期记录 | 后台常驻定时线程（增加应用退出竞争与 Windows SQLite 锁冲突风险）；每次写盘都执行 `DELETE + VACUUM`（热路径写放大与抖动） | 长期只删 `ok` 行且不自动 `VACUUM`，磁盘空间通过 WAL 复用释放 |
| Node E2E 检查方式 | 在 `src/desktop/tests/trace-helpers.mjs` 复用 Node 24 内置 `node:sqlite` 的 `DatabaseSync` 直接查询 `traces.sqlite3`，`finally` 中立即关闭连接 | 新增 `traces.list` 桌面 RPC 接口（为测试暴露生产协议面）；从 Node 每次拉起 Python 子进程查库（Windows 下慢且转义脆弱）；引入 `better-sqlite3` 原生 npm 依赖（违背零外部重依赖原则） | 要求测试运行环境保持 Node 24+（已与 `.github/workflows/verify.yml` 及既有 `streaming.test.mjs` 对齐） |
| 工具循环离线确定性评估 | 复用 `desktop` 既有 `VIRTUALMATE_MODEL_MODE=fixture-controlled` 端口协议，在 `evaluation` 内用标准库 `socket/asyncio` 编写轻量 `ControlledFixtureServer` 驱动真实全栈 | 在进程内直调 `run_turn()` 测工具循环（绕过 `Chat` 批提交、`Chat.stop()` 与桌面协议，容易与实际桌面端产生行为漂移） | 仅增加约百行标准库本地回环脚本服务，无外部端口冲突（`127.0.0.1:0`） |

---

## 2. 核心数据模型与隐私/脱敏契约（`src/virtualmate/agent/trace.py` & `_redaction.py`）

### 2.1 Pydantic 模型与不变量（`src/virtualmate/agent/trace.py`）

所有对外序列化或持久化的模型严格遵循 `ConfigDict(strict=True, extra="forbid", frozen=True)`；联合类型使用明确 `type` 判别字段（与 [架构指南](../architecture.md#数据校验) 一致）。

```python
type TraceStatus = Literal["ok", "error", "cancelled"]
type SpanOperation = Literal[
    "invoke_agent",
    "user_persistence",
    "context",
    "chat",
    "execute_tool",
    "persistence",
]
type RunTrigger = Literal["send", "continue", "retry", "direct"]
type StopReason = Literal[
    "completed",
    "length",
    "content_filter",
    "cancelled",
    "max_requests",
    "model_error",
    "incomplete_tool_call",
    "persistence_error",
    "internal_error",
]
type ErrorType = Literal[
    "denied",
    "invalid_args",
    "tool_error",
    "interrupted",
    "request_limit",
    "incomplete_call",
    "model_error",
    "storage_error",
    "validation_error",
    "unexpected_error",
]


@dataclass(frozen=True)
class TraceCaptureConfig:
    """运行轨迹内容捕获开关与截断上限，默认严格关闭正文采集。"""

    capture_content: bool = False
    max_text_chars: int = 2000
    max_tool_chars: int = 1000


class ContextBudget(BaseModel):
    """纯数值上下文预算指标；零正文模式下安全记录，用于监控与压缩评估。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    instructions_chars: NonNegativeInt
    memory_count: NonNegativeInt
    memory_chars: NonNegativeInt
    history_message_count: NonNegativeInt
    history_chars: NonNegativeInt
    tool_definition_count: NonNegativeInt
    tool_definitions_chars: NonNegativeInt
    total_input_chars: NonNegativeInt
    estimated_input_tokens: NonNegativeInt
    compaction_applied: bool = False
    dropped_message_count: NonNegativeInt = 0


class InvokeAgentPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["invoke_agent"] = "invoke_agent"
    user_input_preview: str | None = None
    final_reply_preview: str | None = None
    truncated: bool = False


class ContextPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["context"] = "context"
    instructions_preview: str | None = None
    instructions_truncated: bool = False
    user_input_preview: str | None = None
    user_input_truncated: bool = False


class ChatPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["chat"] = "chat"
    reply_preview: str | None = None
    reply_truncated: bool = False
    tool_calls_requested: tuple[str, ...] = ()


class ExecuteToolPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["execute_tool"] = "execute_tool"
    tool_args: dict[str, JsonValue] | str | None = None
    tool_args_truncated: bool = False
    tool_result_summary: str | None = None
    tool_result_truncated: bool = False


type SpanPayload = Annotated[
    InvokeAgentPayload | ContextPayload | ChatPayload | ExecuteToolPayload,
    Field(discriminator="type"),
]


class TraceSpan(BaseModel):
    """对齐 OpenTelemetry GenAI 语义的单个执行跨度。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    span_id: str                           # 16 位 hex（OTel 8 字节 span_id）
    parent_span_id: str | None = None      # 仅根 invoke_agent 为 None
    sequence: NonNegativeInt               # 根为 0，子跨度按实际发生时序 1..N 递增
    operation: SpanOperation
    name: str                              # 如 "invoke_agent"、"chat"、"execute_tool:get_local_time"
    status: TraceStatus
    error_type: ErrorType | None = None
    round_number: PositiveInt | None = None
    started_at: str                        # 固定宽度 UTC ISO-8601: %Y-%m-%dT%H:%M:%S.%fZ
    ended_at: str
    elapsed_ms: NonNegativeFloat
    ttft_ms: NonNegativeFloat | None = None
    model: str | None = None
    finish_reason: Literal[
        "stop", "length", "tool_calls", "content_filter", "error", "interrupted"
    ] | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_is_error: bool | None = None
    context_budget: ContextBudget | None = None   # 记录于 context 与每轮 chat 跨度
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    payload: SpanPayload | None = None     # content_captured=False 时恒为 None


class RunTrace(BaseModel):
    """单次 Agent 运行的完整结构化轨迹。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    run_id: str                            # 32 位 hex
    trace_id: str                          # 32 位 hex（默认等于 run_id）
    role_id: str | None = None
    conversation_id: str | None = None
    trigger: RunTrigger = "direct"
    status: TraceStatus
    stop_reason: StopReason
    started_at: str
    ended_at: str
    elapsed_ms: NonNegativeFloat
    model: str | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    round_count: NonNegativeInt = 0
    tool_call_count: NonNegativeInt = 0
    tool_error_count: NonNegativeInt = 0
    message_ids: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    context_budget: ContextBudget | None = None
    content_captured: bool = False
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    spans: tuple[TraceSpan, ...]

    @model_validator(mode="after")
    def validate_invariants(self) -> Self:
        """强制校验根跨度拓扑完整性及零正文模式下禁止任何 SpanPayload。"""
        if not self.content_captured and any(span.payload is not None for span in self.spans):
            raise ValueError("content_captured=False 时所有 span.payload 必须为 None。")
        if not self.spans:
            raise ValueError("RunTrace 至少应包含根 invoke_agent 跨度。")
        roots = [span for span in self.spans if span.parent_span_id is None]
        if len(roots) != 1 or roots[0].operation != "invoke_agent" or roots[0].sequence != 0:
            raise ValueError("RunTrace 必须以 sequence=0 且无父节点的 invoke_agent 作为唯一根跨度。")
        span_ids = {span.span_id for span in self.spans}
        sequences = [span.sequence for span in self.spans]
        if len(set(sequences)) != len(sequences):
            raise ValueError("同一 RunTrace 内的 span sequence 不能重复。")
        for span in self.spans:
            if span.parent_span_id is not None and span.parent_span_id not in span_ids:
                raise ValueError(f"引用了不存在的 parent_span_id: {span.parent_span_id}")
        return self
```

**边界事实、订阅者协议与核心不变量（同定义于 `agent/trace.py`）**：
- `ContextPrepared`（冻结 dataclass）：由 `harness.run_turn()` 在组装完模型输入后发出的只读事实，包含 `run_id`、`started_at`、`ended_at`、`elapsed_ms`、`message_ids`、`memory_ids`、`context_budget`，以及仅供 opt-in 开关开启时读取的 `instructions` 与 `latest_user_text`；`harness` 自身不感知 `RunTrace` 或 `TraceSpan`。
- `PersistenceRecorded`（冻结 dataclass）：由 `application/chat.py` 在写库完成后发出的只读事实，包含 `operation: Literal["user_persistence", "persistence"]`、`status: TraceStatus`、`started_at`、`ended_at`、`elapsed_ms`、`round_number: int | None`、`saved_message_ids: tuple[str, ...]` 与 `error_type: ErrorType | None`。
- `RunObserver(Protocol)`：外部事件流订阅者契约，提供 `on_context(fact: ContextPrepared) -> None`、`on_event(event: AgentEvent) -> None` 与 `on_persistence(fact: PersistenceRecorded) -> None`。
- `TraceObserver`：实现 `RunObserver` 的纯内存状态机订阅者，持有 `TraceCaptureConfig` 与运行标识元数据，并提供 `finalize(status: TraceStatus, *, stop_reason: StopReason | None = None, error_type: ErrorType | None = None) -> RunTrace` 产出最终轨迹。
- `TraceSink(Protocol)`：定义于 `agent/trace.py` 并经 `virtualmate.agent` 导出：`def record(self, trace: RunTrace) -> None: ...`。
- 时间戳统一采用固定宽度 UTC 格式 `%Y-%m-%dT%H:%M:%S.%fZ`（如 `2026-11-26T12:30:00.123456Z`），确保 SQLite 字符串字典序比较与时间序严格一致。
- `attributes` 与 `error_type` 在任何模式下只存放封闭枚举、ID 列表（如 `saved_message_ids`）、整数计数（如 `progress_count`、`batch_size`、`skipped`）或纯异常类名（`type(exc).__name__`），绝不写入未受控异常文本、路径原文或设定内容。
- `ContextBudget` 在 `context` 阶段与每轮 `chat` 请求前计算，提供零正文可观测的预算演化视图（`estimated_input_tokens` 使用与模型无关的确定性字符启发式，便于追踪多轮工具回送与未来压缩前后对比）。

### 2.2 内容捕获开关与先脱敏后截断规则（`src/virtualmate/agent/_redaction.py`）

- **默认关闭（`capture_content=False`）**：桌面端与 `smoke.py` 默认关闭；`TraceObserver` 不构造任何 `SpanPayload` 实例，即使外部传入内容也无法突破 `RunTrace.validate_invariants`。
- **显式开启（`VIRTUALMATE_TRACE_CAPTURE_CONTENT` 为 `"1"` / `"true"`，或 CLI 显式开启）**：
  - 所有正文与工具载荷必须执行 **先脱敏 → 再截断**：
    1. **JSON 键名递归掩码**（针对 `tool_args`）：键名匹配 `(?i)(api[_-]?key|token|secret|password|passwd|authorization|cookie|credential|private[_-]?key)` 时，其值替换为 `"<REDACTED>"`；递归深度上限 6 层，列表元素上限 20 项。
    2. **文本正则脱敏**（针对字符串及 JSON 内所有字符串值）：
       - `Bearer\s+[A-Za-z0-9._\-+/=]{8,}` → `Bearer <REDACTED>`
       - `\bsk-[A-Za-z0-9_\-]{12,}\b` → `<REDACTED>`
       - `(?i)\b(OPENAI_API_KEY|API_KEY|AUTH_TOKEN|SECRET_KEY)\s*[=:]\s*\S+` → `\1=<REDACTED>`
       - `-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----` → `<REDACTED_PRIVATE_KEY>`
    3. **显式截断**：按字符数上限（文本 2000 字符、工具载荷 1000 字符）保留前缀并拼接 `f"... [truncated {n} chars]"`，同时置位对应的 `*_truncated = True`。
  - 评估时通过 `VIRTUALMATE_TRACE_CAPTURE_CONTENT` 传递至子进程，UI 仅展示用字段（如 `summary`）仍不进入 `build_instructions`，确保不被任何跨度捕获。

---

## 3. 独立观测数据库与生命周期（`src/virtualmate/traces/`）

### 3.1 SQLite 连接与表结构（`<data_dir>/traces.sqlite3`，`TRACE_SCHEMA_VERSION = 1`）

`schema.py::connect_traces(path: Path)` 创建目录并应用以下连接配置：
```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
```
版本校验沿用 `storage/__init__.py` 原则：若数据库已存在业务表且 `PRAGMA user_version != 1`，或 `user_version not in (0, 1)`，立即关闭连接并抛出 `ValueError`。

```sql
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    role_id TEXT,
    conversation_id TEXT,
    trigger TEXT NOT NULL CHECK (trigger IN ('send', 'continue', 'retry', 'direct')),
    status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
    stop_reason TEXT NOT NULL CHECK (length(trim(stop_reason)) > 0),
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
    model TEXT,
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
    round_count INTEGER NOT NULL DEFAULT 0 CHECK (round_count >= 0),
    tool_call_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_call_count >= 0),
    tool_error_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_error_count >= 0),
    message_ids_json TEXT NOT NULL DEFAULT '[]',
    memory_ids_json TEXT NOT NULL DEFAULT '[]',
    context_budget_json TEXT,
    content_captured INTEGER NOT NULL DEFAULT 0 CHECK (content_captured IN (0, 1)),
    attributes_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    parent_span_id TEXT REFERENCES spans(span_id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    operation TEXT NOT NULL CHECK (length(trim(operation)) > 0),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
    error_type TEXT,
    round_number INTEGER CHECK (round_number IS NULL OR round_number >= 1),
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
    ttft_ms REAL CHECK (ttft_ms IS NULL OR ttft_ms >= 0),
    model TEXT,
    finish_reason TEXT,
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
    tool_name TEXT,
    tool_call_id TEXT,
    tool_is_error INTEGER CHECK (tool_is_error IS NULL OR tool_is_error IN (0, 1)),
    context_budget_json TEXT,
    attributes_json TEXT NOT NULL DEFAULT '{}',
    payload_json TEXT,
    UNIQUE (run_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_status_started_at ON runs(status, started_at);
CREATE INDEX IF NOT EXISTS idx_runs_role_started_at ON runs(role_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_spans_run_seq ON spans(run_id, sequence);
CREATE INDEX IF NOT EXISTS idx_spans_op_tool ON spans(operation, tool_name, status);

PRAGMA user_version = 1;
```

*前向兼容设计*：`spans.operation` 在 SQLite 约束层面使用 `length(trim(operation)) > 0`（精确枚举由 Pydantic `SpanOperation` 校验），后续引入 `compaction` 等新跨度类型时无需破坏既有表结构。

### 3.2 `TraceStore`、淘汰与安全生命周期
- `src/virtualmate/traces/repository.py` 定义纯方法类 `class TraceStore:`（不继承基类、不使用装饰器或类级类型注解、不定义任何模型类，满足 `scripts/verify.py::verify_repository_classes`）：
  - `record(trace: RunTrace) -> None`：在单事务内插入 `runs` 与有序 `spans`，并在每次成功写入后按单调时钟检查是否距上次淘汰已超过 24 小时（若超过则顺带触发一次非关键淘汰）。
  - `get_run(run_id: str) -> RunTrace | None` 与 `list_runs(*, status=None, role_id=None, limit=50) -> tuple[RunTrace, ...]`：按 `sequence` 重建完整 `RunTrace`。
  - `prune_expired(*, retention_days: int = 90, now: datetime | None = None) -> int`：按固定宽度 UTC 字符串计算 `cutoff`，执行 `DELETE FROM runs WHERE status = 'ok' AND started_at < ?`，依靠外键 `ON DELETE CASCADE` 原子清理对应 `spans`，`error` 与 `cancelled` 运行永久保留。
- **独立性与故障降级**：
  - `open_traces_best_effort(db_path: Path)` 在启动打开 `traces.sqlite3` 抛出 `(sqlite3.Error, OSError, ValueError)` 时返回 `(None, FailingTraceSink())`；`FailingTraceSink.record()` 抛出 `OSError`，使对话照常进行并在每轮 `ChatOutcome.warning` 报告 `"运行轨迹写入失败，请检查数据目录权限。"`。
  - `roles.delete` 仅作用于 `virtualmate-v3.sqlite3`，`runs.role_id` 无跨库外键，不被级联删除。
- **Windows WAL 清理纪律**：`schema.py::close_traces(connection)` 先在 `try` 块中尽力执行 `PRAGMA wal_checkpoint(TRUNCATE)`，再在 `finally` 中 `connection.close()`；`desktop/__main__.py` 严格保证 `await chat.close()` 结束后再调用 `close_traces(trace_conn)`，最后关闭业务库连接。
- **本机排查工具（`python -m virtualmate.traces`）**：提供 `inspect --db <path> [--status ...] [--limit 20]` 与 `export --db <path> --output <out.jsonl>` 子命令方便日常排错。

---

## 4. 模块布局、公开接缝与静态依赖契约

### 4.1 目录与文件规划

```text
src/virtualmate/
├── agent/
│   ├── __init__.py          # 导出 RunTrace, TraceSpan, SpanOperation, RunTrigger, StopReason,
│   │                        #   ErrorType, ContextBudget, SpanPayload, InvokeAgentPayload,
│   │                        #   ContextPayload, ChatPayload, ExecuteToolPayload,
│   │                        #   TraceCaptureConfig, ContextPrepared, PersistenceRecorded,
│   │                        #   RunObserver, TraceObserver, TraceSink（移除旧 Stage）
│   ├── trace.py             # 纯 Pydantic 模型、ContextBudget 计算、边界事实、RunObserver/TraceObserver/TraceSink
│   ├── _redaction.py        # [新增] 凭据脱敏与截断纯函数（受保护私有模块）
│   ├── tool.py              # failed_tool_result 增加可选 error_type 参数写入 ToolResult.metadata
│   ├── tool_execution.py    # 零 trace 依赖；按失败原因向 failed_tool_result 传入 error_type
│   ├── loop.py              # 零 trace 依赖；移除 record_model 与 Stage，仅发射标准 AgentEvent
│   └── harness.py           # 替换为轻量只读 on_context 回调；提供 run_observed_turn 供直调入口复用
├── traces/                  # [新增] 独立观测持久化、查询、淘汰与导出包
│   ├── __init__.py          # 公开 TRACE_SCHEMA_VERSION, connect_traces, close_traces,
│   │                        #   open_traces_best_effort, TraceStore, FailingTraceSink, export_runs_jsonl
│   ├── schema.py            # DDL、user_version=1 校验、WAL 连接与 checkpoint+close
│   ├── repository.py        # 纯类 TraceStore（零模型定义，通过 verify_repository_classes）
│   ├── export.py            # 流式 RunTrace <-> JSONL 读写
│   └── __main__.py          # 本地排查 CLI：inspect / export
├── application/
│   └── chat.py              # 接收 TraceSink 与 TraceCaptureConfig（可选额外 RunObserver），
│                            #   向外层订阅者扇出上下文、持久化与 AgentEvent，并负责最终轨迹落盘
├── desktop/
│   └── __main__.py          # 管理 traces.sqlite3 生命周期、90d 启动清理与 VIRTUALMATE_TRACE_CAPTURE_CONTENT
├── smoke.py                 # 迁移到 --trace-db（默认 .virtualmate/traces.sqlite3）+ --capture-content
└── evaluation/              # [重构] 统一评估引擎
    ├── __init__.py
    ├── __main__.py          # CLI: run | compare | render | promote
    ├── models.py            # EvalReport, CaseSummary, TrialResult, CheckResult, EvalTraceRecord, DiffReport
    ├── assertions.py        # 确定性规则、Span 树拓扑、工具序列、隐私/脱敏断言
    ├── session.py           # EvalSession + ControlledFixtureServer（标准库 localhost TCP 模型脚本桩）
    ├── runner.py            # --repeat N 统计、--resume 检查点、git_sha/variant 自动采集
    ├── compare.py           # Before/After 对比引擎 + decision.tsv 台账写入
    ├── render.py            # Markdown 摘要 + 零依赖单文件交互 HTML（瀑布图/Before-After 对照）
    └── suites/
        ├── __init__.py      # 注册 memory, role, tool-loop, all
        ├── memory.py        # 迁移 5 例（manual-memory/v4）
        ├── role.py          # 迁移 4 例（role-interaction/v2）
        └── tool_loop.py     # 新增 3 例代表性工具循环用例（tool-loop/v1）
```

### 4.2 跨层采集与静态不变量保持
- **核心运行循环彻底去耦（`agent/tool.py`、`tool_execution.py`、`loop.py`、`harness.py`）**：
  - `agent/tool.py`：`failed_tool_result(call, text, *, error_type: str | None = None)` 在 `error_type` 非空时将其写入 `ToolResult.metadata`（延续 ADR 0007 结构化元数据契约，不改 `ToolResultMessage` 或模型适配器输出）。
  - `agent/tool_execution.py`：不导入任何 `trace` 符号，按拒绝（`"denied"`）、参数无效（`"invalid_args"`）、停止（`"interrupted"`）、工具业务失败（`"tool_error"`）与意外异常（`"unexpected_error"`）透传 `error_type`。
  - `agent/loop.py`：**零 `trace` 导入**，删除旧 `record_model` 参数与 `Stage` 依赖，保持全部 `AgentEvent` 构造的唯一源头（`verify_agent_event_producers` 无条件通过）；被跳过的调用（中断、`max_requests` 上限、未完成调用）通过 `failed_tool_result` 附带 `"interrupted"` / `"request_limit"` / `"incomplete_call"`。
  - `agent/harness.py`：`run_turn()` 不再感知 `RunTrace` 或 `TraceSink`，仅接受可选只读回调 `on_context: Callable[[ContextPrepared], None] | None = None`；同时提供轻量辅助入口 `run_observed_turn(...)`（内部装配 `TraceObserver` 并消费 `on_context` + `AgentEvent` 流，运行结束交付 `RunTrace`），供 `smoke.py` 与纯内存单测复用。
- **`TraceObserver` 事件流 → Span 树映射规则**：
  - `on_persistence(PersistenceRecorded)`：按调用时机顺序写入 `user_persistence` 或对应轮次的 `persistence` 跨度。
  - `on_context(ContextPrepared)`：写入 `context` 跨度，记录初始 `ContextBudget`、`message_ids`、`memory_ids` 及（若 opt-in）脱敏 `ContextPayload`。
  - `on_event(AgentStartEvent)`：打开根 `invoke_agent` 跨度并开始整体计时。
  - `on_event(TurnStartEvent(round_number))`：开启当前轮次的 `chat` 跨度计时，并基于初始 `ContextPrepared` 预算与此前各轮 `MessageEndEvent` 新增消息增量推算本轮请求对应的 `ContextBudget`。
  - `on_event(MessageStartEvent)` / 首个 `MessageUpdateEvent`：捕获初始 `model` 与首字/首个工具片段到达耗时 `ttft_ms`。
  - `on_event(MessageEndEvent(AssistantMessage))`：关闭当前 `chat` 跨度，记录 `model`、`usage`、`finish_reason` 与 opt-in `ChatPayload`；若某轮因供应商错误或早停未产出 `MessageEndEvent`，在随后的 `TurnEndEvent` 或 `AgentEndEvent` 中自动补闭该轮 `chat` 跨度并标记对应 `error`/`cancelled` 状态。
  - `on_event(ToolExecutionStartEvent)` / `ToolExecutionUpdateEvent` / `ToolExecutionEndEvent`：记录实际执行工具的 `execute_tool` 跨度（精确耗时、`progress_count`、`is_error`、`result.details["error_type"]` 及 opt-in 脱敏 `ExecuteToolPayload`）。
  - `on_event(TurnEndEvent)`：核对 `tool_results` 中未触发 `ToolExecutionStartEvent` 的 `ToolResultMessage`（因停止、触顶 8 次请求上限或模型未完成调用而跳过），补齐 `elapsed_ms=0.0`、`attributes={"skipped": True}`、`error_type` 取自 `metadata` 的 `execute_tool` 跨度。
- **`Chat` 外层扇出与容错（`application/chat.py`）**：
  - `Chat.__init__(..., trace_sink: TraceSink, capture: TraceCaptureConfig = TraceCaptureConfig(), observer_factories: Sequence[Callable[[str, str, RunTrigger], RunObserver]] = ())`。
  - 每次运行创建 `TraceObserver`（及可选额外订阅者），在 `Chat.start()` 向订阅者扇出 `user_persistence`，在 `Chat.drive()` 向订阅者扇出 `on_context`、每个 `AgentEvent` 以及每次 `append_batch` 后的 `persistence` 事实，保证跨度严格按真实时间顺序落盘；最后调用 `trace = observer.finalize(...)` 并通过 `self.record(trace)` 写入 `TraceSink`（捕获 `(sqlite3.Error, OSError, ValueError)` 转为 `ChatOutcome.warning`）。新增日志/统计订阅者无需修改 `loop.py`、`harness.py` 或 `chat.py`。

### 4.3 `pyproject.toml` `import-linter` 契约同步
1. **`"Agent runtime depends on injected interfaces"`**：`forbidden_modules` 新增 `"virtualmate.traces"`、`"virtualmate.evaluation"`。
2. **`"Agent callers use its public interface"`**：`protected_modules` 新增 `"virtualmate.agent._redaction"`。
3. **`"Provider contracts are independent of Agent execution"`**：`forbidden_modules` 新增 `"virtualmate.agent._redaction"`。
4. **`"Business modules are independent of Agent runtime"`**：`forbidden_modules` 新增 `"virtualmate.traces"`、`"virtualmate.evaluation"`。
5. **`"Domain models are independent of persistence"`**：`source_modules` 新增 `"virtualmate.agent.trace"`、`"virtualmate.agent._redaction"`；`forbidden_modules` 新增 `"virtualmate.traces"`、`"virtualmate.traces.repository"`、`"virtualmate.traces.schema"`。
6. **新增 `"Trace callers use its public interface"`（`protected`）**：保护 `virtualmate.traces.schema`、`virtualmate.traces.repository`、`virtualmate.traces.export`，仅允许 `virtualmate.traces` 内部导入。
7. **新增 `"Traces is independent of app, desktop, adapters, and business repos"`（`forbidden`）**：`source_modules = ["virtualmate.traces"]`，禁止依赖 `application`、`desktop`、`adapters`、`roles`、`conversations`、`role_memory`、`storage`、`evaluation`、`smoke` 与 `openai`。

---

## 5. 统一评估框架与报告闭环（`src/virtualmate/evaluation/`）

### 5.1 CLI 子命令设计（`python -m virtualmate.evaluation`）

```powershell
# 1. 运行评估套件（工作产物推荐放在 .scratch/eval/）
uv run --locked python -m virtualmate.evaluation run `
  --suite {memory|role|tool-loop|all} `
  --mode {fixture|real} `
  --output .scratch/eval/2026-11-26-baseline `
  [--repeat 3] [--resume] [--variant baseline] [--cases id1,id2] `
  [--capture-content | --metadata-only]

# 2. Before / After 成对对比 + 可选写入 decision.tsv
uv run --locked python -m virtualmate.evaluation compare `
  --before .scratch/eval/2026-11-26-baseline `
  --after  .scratch/eval/2026-11-26-candidate `
  --output .scratch/eval/2026-11-26-diff `
  [--decision-tsv .scratch/eval/decision.tsv --hypothesis "..." --change "..." --verdict kept --note "..."]

# 3. 从 report.json + eval_traces.jsonl 重渲染 Markdown / HTML
uv run --locked python -m virtualmate.evaluation render --input .scratch/eval/2026-11-26-baseline

# 4. 归档达标评估结果到版本库（仅复制便携文件，严禁复制 .sqlite3）
uv run --locked python -m virtualmate.evaluation promote `
  --from .scratch/eval/2026-11-26-candidate `
  --to docs/evaluations/results/2026-11-26-tool-loop-v1
```

*内容捕获默认策略*：`evaluation run` 在合成评估场景下默认开启 `--capture-content`（以便在 `eval_traces.jsonl` 与 HTML 瀑布图查看工具参数、结果和回复），同时支持 `--metadata-only` 用于专门验证零正文契约；`desktop` 后端与 `smoke.py` 则默认严格关闭正文捕获。

### 5.2 用例模型、会话驱动与确定性断言
- `EvalCase(id, suite, description, run, modes=("fixture", "real"), needs_workspace=False, human_review_prompts=())`。
- `EvalSession`：
  - 每个 `(case_id, trial)` 启动独立数据目录 `<output>/work/<case_id>/trial-<k>/` 下的 `virtualmate.desktop` 真实子进程（若 `needs_workspace=True` 则挂载专属隔离工作区目录）。
  - 支持 `fixture`、`fixture-controlled`（通过内置 `ControlledFixtureServer` 在 `127.0.0.1:0` 上按脚本推送多轮工具调用、错误和 `hold_cancel` 时序）以及 `real` 三种模型模式。
  - 每次 `send()` / `send_and_stop()` / `continue_run()` / `retry_run()` 完成后，短暂打开该目录的 `traces.sqlite3` 读取对应 `run_id` 的完整 `RunTrace` 并**立即关闭连接**（`with closing(...)`），保证 `restart()` 与测试目录清理零锁冲突。
- `evaluation/assertions.py` 确定性断言库：
  - `assert_span_tree_valid(trace)`：校验根跨度、递增序列、父子时间边界及 `content_captured=False => payload is None`。
  - `assert_run_status(trace, status, stop_reason=None)`、`assert_round_count(trace, min_rounds=..., max_rounds=...)`。
  - `assert_tool_sequence(trace, expected: Sequence[tuple[str, bool, ErrorType | None]])`。
  - `assert_memory_ids(trace, expected_ids)`、`assert_context_budget(trace, ...)`（含多轮历史增长断言）。
  - `assert_metadata_only(db_path, traces, sensitive_texts)`（同时扫描序列化 JSON 与 `traces.sqlite3` 原始行）与 `assert_redacted_payload(trace, forbidden_texts)`。

### 5.3 `--repeat N` 统计与 `--resume` 断点续跑
- **自动来源元数据**：`run_meta.json` 与 `report.json` 自动记录 `git_sha`（`git rev-parse --short=12 HEAD`）、`git_dirty`、`variant`（默认 `<git_sha>` 或 `<git_sha>-dirty`）、`suite`、`mode`、`requested_model`、`base_url`、`capture_content`、`repeats`、`recorded_at`。
- **重复试验统计指标**（针对单个案例 $N$ 次试验中通过 $c$ 次）：
  - `pass_rate = c / N`
  - `pass_at_k`（分别汇报 $k=1$ 与 $k=N$）：无偏估计 $\text{pass}@k = 1 - \frac{\binom{N-c}{k}}{\binom{N}{k}}$（$N=k$ 时即 $c \ge 1$ 为 `1.0`，否则 `0.0`）
  - `pass_pow_k`（分别汇报 $k=1$ 与 $k=N$）：连续可靠性 $\text{pass}^k = (c / N)^k$，加布尔字段 `all_passed = (c == N)`
  - 分布与异常计数：`elapsed_ms`、`input_tokens`、`output_tokens`、`round_count` 汇报 `median`、`min`、`max`、`spread = max - min`（$N \ge 4$ 时补充 `iqr`），并汇总 `error_count`、`cancelled_count`、`max_requests_count`、`tool_error_count`。
- **`--resume` 原子检查点状态机**：
  1. 未带 `--resume` 时要求 `--output` 不存在或为空目录。
  2. 每个试验完成后先原子写入 `<output>/state/trials/<case_id>__trial-<k>.json`（写 `.tmp` 后 `os.replace`），再追加去重写入 `eval_traces.jsonl`（按 `run_id` 去重）并原子更新 `report.json`。
  3. 带 `--resume` 启动时校验 `<output>/run_meta.json` 中的 `suite`、`mode`、`requested_model`、`capture_content`、`variant` 与当前命令一致（禁止混跑不同变体；允许把 `--repeat` 调大续跑），清理未登记完成的残余 `work/<case_id>/trial-<k>/` 目录，仅补跑缺失试验；全部完成后重新生成 `summary.md` 与 `report.html`。

### 5.4 `eval_traces.jsonl` 结构与三类报告格式
- **`eval_traces.jsonl`**（每条 `RunTrace` 占一行）：
  ```json
  {
    "schema_version": 1,
    "suite": "tool-loop",
    "case_id": "multi-round-tool-chain",
    "repeat_index": 1,
    "round_index": 1,
    "variant": "baseline",
    "git_sha": "e361f47",
    "trace": {
      "schema_version": 1,
      "run_id": "...",
      "trace_id": "...",
      "status": "ok",
      "stop_reason": "completed",
      "round_count": 2,
      "tool_call_count": 1,
      "tool_error_count": 0,
      "content_captured": true,
      "spans": []
    }
  }
  ```
- **`summary.md`**：包含运行头信息、套件汇总 KPI 表、逐案例指标表（`pass_rate` / `pass@k` / `pass^k` / 中位数耗时与 token / 失败断言）与 `- [ ]` 人工评审清单。
- **`report.html` / `diff.html`（单文件零外部依赖）**：内联 CSS + 原生 JS + 转义嵌入 JSON 数据，所有 DOM 文本使用 `textContent` 安全渲染（杜绝 XSS）：
  - 顶部 KPI 卡片（通过率、`pass@k` / `pass^k`、中位耗时/token 及 Delta、错误与触顶数）；
  - 筛选标签（`All` / `Improved` / `Regressed` / `Unchanged` / `Failed`）；
  - 可折叠案例卡片，内含按 `elapsed_ms` 比例绘制的交互式 **Span 瀑布图**（按 `operation`/`status` 着色、标出 TTFT 刻度、点击节点展开 `ContextBudget` 与脱敏 `SpanPayload`）、Before/After 并排工具调用轨迹与回复对照，以及支持一键复制 Markdown 的人工复核清单。
- **`compare` 与 `.scratch/eval/decision.tsv`**：按 `case_id` 对齐输出 `diff.json`、`diff.md`、`diff.html`（标出通过→失败、工具报错上升或耗时/token 显著退化），可选自动追加一行至 `.scratch/eval/decision.tsv`，严格兼容 `ry-eval` 表头：
  `id	hypothesis	change	before	after	delta	errors	regression	verdict	note`。

### 5.5 评估套件清单与新增 `tool-loop` 代表用例
- **`memory`（`manual-memory/v4`，5 例）**：`restart`、`isolation`、`edit`、`delete`、`chat-no-write` 全量迁移到 `EvalSession` 与 `RunTrace.memory_ids` / `assert_span_tree_valid` / `assert_metadata_only`。
- **`role`（`role-interaction/v2`，4 例）**：`persona-contrast`、`relationship-dialogue`、`edit-next-turn`、`persona-with-tool` 迁移到 `EvalSession`，利用 `execute_tool` 跨度直接校验 `get_local_time` 调用与元数据零泄露。
- **`tool-loop`（`tool-loop/v1`，新增 3 例）**：
  1. `multi-round-tool-chain`（`fixture` + `real`，`needs_workspace=True`）：工作区预置 `notes/schedule.txt`，要求查询当前时间并读取笔记；校验 `round_count >= 2`、有序 `execute_tool` 跨度（`get_local_time`、`read` 均为 `is_error=False`）、`context_budget.history_message_count` 跨轮单调递增以及每轮成对 `persistence` 跨度。
  2. `tool-error-and-recovery`（`fixture` + `real`，`needs_workspace=True`）：`fixture-controlled` 下在同一轮注入未注册工具（`error_type="denied"`）、非法参数（`error_type="invalid_args"`）与越界路径（`error_type="tool_error"`），随后第 2 轮成功恢复；`real` 下请求读取不存在的文件，校验 `execute_tool(read)` 记为 `is_error=True, error_type="tool_error"` 且后续恢复完成（`stop_reason="completed"`）。
  3. `tool-cancellation-and-cap`（`fixture`，`needs_workspace=True`；`real` 模式记为 `skipped`）：Part A 用 `hold_cancel` + `send_and_stop` 在工具轮次后流中段取消，校验 `status="cancelled"`、`stop_reason="cancelled"`、未执行调用记 `error_type="interrupted"` 及 `chat.continue` 续接成功；Part B 连续脚本化 8 轮工具调用，校验 `round_count == 8`、第 8 轮调用记 `skipped=True, error_type="request_limit"`、整次运行 `status="error", stop_reason="max_requests"` 且绝无第 9 次请求。

---

## 6. 迁移清单、Windows 安全与验证计划

### 6.1 完整迁移清单（零并行旧格式）
- **保持只读不动**：`docs/evaluations/results/2026-11-18-memory-real/`、`2026-11-26-role-real/`、`2026-11-26-role-real-v2/`；`src/renderer/**`、`src/desktop/*.cjs`。
- **源码与配置迁移**：
  1. `src/virtualmate/agent/{trace.py,_redaction.py,tool.py,tool_execution.py,loop.py,harness.py,__init__.py}`
  2. `src/virtualmate/traces/{__init__.py,schema.py,repository.py,export.py,__main__.py}`
  3. `src/virtualmate/application/chat.py`、`src/virtualmate/desktop/__main__.py`、`src/virtualmate/smoke.py`
  4. `src/virtualmate/evaluation/**`
  5. `pyproject.toml`（同步 `import-linter` 契约）与 `scripts/verify.py`（`FAST_PYTHON_TESTS` 纳入 `tests.test_traces`）
- **测试迁移与新增**：
  - 迁移既有 Python 测试：`tests/test_harness.py`、`tests/test_agent_tools.py`、`tests/test_streaming_harness.py`、`tests/test_chat.py`、`tests/test_desktop.py`、`tests/test_memory_evaluation.py`、`tests/test_role_evaluation.py`。
  - 新增 Python 测试：`tests/test_traces.py`（DDL/`user_version`、90d 淘汰/`error`+`cancelled` 永存、`roles.delete` 不级联、`capture_content=False` 不变量、脱敏截断、WAL 清理）、`tests/test_tool_loop_evaluation.py`（`tool-loop` 套件、`--repeat`、`--resume`、`compare`、`promote`、`decision.tsv`）。
  - 迁移 Electron Node E2E 测试：新增 `src/desktop/tests/trace-helpers.mjs`（使用 `node:sqlite` `DatabaseSync` + `PRAGMA busy_timeout = 5000`，默认模式打开后立即在 `finally` 关闭，避免 Windows WAL `-shm` 只读边角与 `EBUSY`），迁移 `src/desktop/tests/chat.test.mjs` 与 `src/desktop/tests/streaming.test.mjs` 放弃 `readdir(dataDir/traces)`，改为校验 `runs`、`spans`、`memory_ids_json`、`status`、`stop_reason`、`content_captured === 0`、`payload_json === null` 及零正文泄露。
- **文档更新**：同步更新 `docs/architecture.md` 与 `docs/evaluation.md`（历史 `result.md` 与 `manual-memory-v1/v2` 等归档说明保留不动）。

### 6.2 Windows 安全与编码注意事项
- `.git/info/exclude` 已包含 `.scratch/`；本地实验输出统一落在 `.scratch/eval/`，不污染 `git status`。
- 遵循 `.github/workflows/verify.yml` 的 Windows 非 UTF-8 控制台要求：`evaluation` CLI 与 `smoke.py` 所有文件读写显式指定 `encoding="utf-8"`，JSON-RPC 管道保持 `ensure_ascii=True`，面向控制台的终端打印确保在 `PYTHONIOENCODING=cp1252` 下不触发 `UnicodeEncodeError`。

### 6.3 验证计划
1. **静态与快速单测**：`uv run --locked python scripts/verify.py --fast`（覆盖 `verify_repository_classes`、`verify_tool_modules`、`verify_agent_event_producers`、`ruff`、`mypy --strict`、`lint-imports`、前端静态与快速 Python 单测）。
2. **全量自动化与桌面 E2E**：`uv run --locked python scripts/verify.py`（跑通全部 Python 单测/集成测试与 Electron Playwright E2E，确认 Windows 下 `rm(dataDir)` 零 `EBUSY` / `WinError 32`）。
3. **非 UTF-8 环境与 Eval CLI 冒烟验证**：
   - `PYTHONIOENCODING=cp1252` 下跑 `test_desktop.py` 与 `evaluation run --suite all --mode fixture --repeat 2`；
   - 测试 `--metadata-only` 零正文保证、删除单个 trial 检查点后 `--resume` 幂等续跑、`compare` 生成 `diff.md`/`diff.html` + `decision.tsv`、以及 `promote` 零 `.sqlite3` 归档；
   - 在 `OPENAI_API_KEY` 可用时执行一次真实模型 `role` / `tool-loop` 评估与 `smoke.py` 检查，核对人工评审清单。
