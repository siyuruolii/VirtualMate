# 独立本机 SQLite 轨迹库与按需内容捕获

运行轨迹统一落盘到本机独立数据库 `<data_dir>/traces.sqlite3`（WAL 模式，`PRAGMA user_version = 1`），与业务数据库 `virtualmate-v3.sqlite3` 物理隔离。轨迹结构的演化、写入失败和定期清理不会影响角色、对话或记忆的事务完整性，删除角色时也不级联清除已脱敏的运行元数据。

轨迹采用对齐 OpenTelemetry GenAI 语义的层级 Run 与 Span 模型：单次运行以 `invoke_agent` 为根跨度，按实际发生顺序记录 `user_persistence`、`context`、`chat`、`execute_tool` 与 `persistence` 子跨度，并保留通用 `parent_span_id` 以承接后续上下文压缩等嵌套步骤。

隐私边界通过模型构造约束直接保证，而非事后过滤。默认关闭内容捕获（`capture_content=False`）时，仅允许记录标识、时间、终态、停止原因、分轮模型与 token/上下文预算数值、工具名与错误类型，校验器拒绝任何非空 `SpanPayload`；仅在合成评估或显式开启本机环境变量 `VIRTUALMATE_TRACE_CAPTURE_CONTENT=1` 时，才在同一 Span 模型上附加经过凭据脱敏与长度截断的正文预览。

轨迹采集通过外部事件流订阅者（`TraceObserver` 实现 `RunObserver` 协议）与核心运行循环解耦：`agent/loop.py` 与 `agent/tool_execution.py` 保持零轨迹依赖，移除旧 `record_model` 回调，仅按既有边界发射标准 `AgentEvent`（并将工具失败分类写入 `ToolResultMessage.metadata["error_type"]`，延续 [ADR 0007](0007-bounded-tool-loop.md) 的结构化元数据约定）。运行外层仅由 `agent/harness.py`（`ContextPrepared`）与 `application/chat.py`（`PersistenceRecorded`）补充两条极简、不进桌面协议的边界事实，由 `TraceObserver` 订阅拼装完整时序的 Span 树，避免污染桌面 JSON-RPC 协议。

代码依赖沿运行时与持久化边界切分：纯 Pydantic 轨迹模型、脱敏逻辑、边界事实、`RunObserver` / `TraceObserver` 与窄协议 `TraceSink` 位于 `virtualmate.agent.trace` 并经 `virtualmate.agent` 公开，运行时包保持零 `sqlite3` 导入；SQLite 建表、仓储 `TraceStore`、淘汰策略、JSONL 导出与本机排查命令行位于独立的 `virtualmate.traces` 包。

轨迹保留期按终态区分：`status = 'ok'` 的运行默认保留 90 天（通过外键级联清理对应 `spans`），`error` 与 `cancelled` 运行永久保留以便故障回溯。清理在桌面后端启动时尽力执行一次，并在后续写入路径上以至多每 24 小时一次的节流执行，不引入后台定时线程，以消除关机竞态与额外的数据库锁竞争。

为避免 Windows 环境下 SQLite WAL 句柄残留导致临时数据目录无法清理，桌面后端严格按先 `await chat.close()`、再对 `traces.sqlite3` 执行 `PRAGMA wal_checkpoint(TRUNCATE)` 并关闭连接、最后关闭业务库的顺序退出；Electron E2E 测试通过 Node 24 内置 `node:sqlite` 的 `DatabaseSync` 直接只读查询并在 `finally` 中关闭句柄，不引入原生 npm 依赖或测试专用协议接口。
