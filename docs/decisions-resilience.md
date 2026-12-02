# 模型与运行弹性（Resilience）设计决策记录

Verified against: `main@bd6f6bb` (2026-12-02)

本文记录 VirtualMate 在模型调用与工具执行弹性治理（Error Resilience）中已确认的产品与架构边界决策、明确排除项（Non-Goals）与未来演进路线，作为 [弹性架构设计](design/resilience.md) 与实现切片的依据。上游基线见 [领域术语](../GLOSSARY.md)、[ADR 0003](adr/0003-agent-runtime-boundary.md)、[ADR 0007](adr/0007-bounded-tool-loop.md)、[ADR 0009](adr/0009-local-sqlite-trace-and-opt-in-content.md)、[长对话摘要压缩架构设计](design/compaction.md)、[工具与权限架构设计](design/tools-and-permissions.md) 与 [Trace 与 Eval 架构设计](design/trace-eval.md)。

---

## 已确认产品与架构边界决策

### 1. 模型侧单层重试归属（Single-Layer Retry Ownership）
- **决定**：将 OpenAI SDK 客户端配置固定为 `AsyncOpenAI(..., max_retries=0)`（并在 `OpenAIChatModel.__init__` 中通过 `client.with_options(max_retries=0)` 兜底收口），将全部重试决策、等幅抖动退避与可取消等待统一收归 `StreamingProvider.stream_response`。
- **理由**：SDK 内置自动重试与外层流式封装叠乘会导致实际请求次数放大（最高 `(1+2)×(1+2)`）、退避时序对 `stop` 取消信号不透明、且无法向 `AgentEvent` 发出重试中状态。收归单层后，单轮模型的每次重试均严格受 `stop: asyncio.Event` 约束并向运行流发布 `AssistantRetryEvent -> ModelRetryEvent`。

### 2. 分段 HTTP 超时与可配置环境变量
- **决定**：将固定 `timeout=30` 替换为分段 `httpx.Timeout(connect=min(15.0, read_timeout), read=read_timeout, write=30.0, pool=15.0)`，默认 `read_timeout = 90.0` 秒（经 `VIRTUALMATE_MODEL_TIMEOUT_SECONDS` 配置，`> 0` 浮点数），最大重试次数默认 `2` 次（经 `VIRTUALMATE_MODEL_MAX_RETRIES` 配置，`0..5` 整数）。
- **理由**：建立连接卡死应在 15 秒内快速失败并进入可重试路径，而长推理/长上下文生成需要更宽松的读取（TTFT / chunk 间隔）窗口（90 秒）。将读取超时与建连超时解耦可避免慢推理误触发建连超时或坏网络长时间卡死。

### 3. 12 类细粒度 `ProviderErrorKind` 与用户可见中文错误映射
- **决定**：保持 [ADR 0003](adr/0003-agent-runtime-boundary.md) 的 `ErrorReason = Literal["aborted", "error"]` 不变，将 `ProviderErrorKind` 扩展为 12 个受控枚举值：
  `config_error`、`auth_error`、`content_safety`、`not_found`、`bad_request`、`context_overflow`、`rate_limit`、`server_error`、`timeout`、`network_error`、`empty_response`、`provider_error`。
- **隐私红线（ADR 0009）**：`adapters/` 仅在本地提取错误码与小写文本用于分类，绝不将原始供应商异常体（`exc.body`、`exc.message`）、密钥或本机绝对路径透传进 `ProviderErrorEvent.message`、`AgentEndEvent.error` 或零正文轨迹中。`agent/loop.py` 仅依据受控 `(error_kind, status_code, retry_attempts)` 生成清晰可操作的中文用户提示。

### 4. 首字输出前重试边界与部分内容保护（Pre-First-Byte Retry）
- **决定**：`StreamingProvider.stream_response` 追踪 `has_emitted_content`（首次非空文本 delta、思考 delta 或工具调用即置为 `True`）与 `started`（单次调用最多发射一次 `AssistantStartEvent`）。仅当**同时满足**以下条件时触发退避重试：
  1. `not has_emitted_content`（未向调用方输出任何正文、思考或工具调用）；
  2. 终态为 `ProviderErrorEvent` 且 `terminal.retryable is True`（即 `rate_limit` / `server_error` / `timeout` / `network_error`）；
  3. `retry_attempts < effective_max_retries`（其中 `effective_max_retries = min(configured_max_retries, max_retries_override)`）；
  4. `not stop.is_set()`。
- **中流失败保护**：一旦已有部分内容（`has_emitted_content == True`），即使遇到 `timeout` 或 `network_error` 也**绝不重试**，直接收口已接收内容并交付 `AssistantErrorEvent`，避免向前端或记忆重放重复拼接半截回复。
- **辅助调用方降级预算**：摘要压缩（`agent/compaction/summarizer.py`）与压缩前记忆冲刷（`agent/memory/flush.py`）均存在非阻塞降级兜底，通过 `ModelInput.max_retries_override = 1` 收敛尾延迟；主对话循环（`agent/loop.py`）与记忆整理（`agent/memory/consolidation.py`）保留默认上限 `2`。

### 5. 工具执行幂等性分层与安全重试边界
- **决定**：工具侧采用三级幂等性分类 `ToolIdempotency = Literal["read_only", "idempotent_write", "non_idempotent"]`（`ToolMetadata.idempotency` 默认值为 fail-safe 的 `"non_idempotent"`）与瞬时错误副作用状态 `SideEffectState = Literal["not_committed", "uncertain"]`。仅当工具为 `"read_only"` 或确认 `"not_committed"` 时才在 Stage 3（策略校验与人工审批通过之后）执行有界重试；`"non_idempotent"` 或 `"uncertain"` 永不自动重试，而是将不确定状态明确反馈给模型核查后再行动。

### 6. 零正文轨迹归因扩展
- **决定**：在不升级 `TRACE_SCHEMA_VERSION = 1`、不改变现有 `ErrorType` 与 `StopReason` 归因逻辑的前提下，由 `agent/loop.py` 转发 `ModelRetryEvent` 并在 `TurnEndEvent` 附带 `status_code: int | None = None`；`TraceObserver` 在 `chat` 跨度的 `attributes` 中记录 `retry_count`，并在存在时记录 `last_retry_error_kind`、`provider_error_kind` 与 `http_status`，严格维持默认 `capture_content=False` 下的零正文、零密钥与零本机绝对路径不变量。

---

## 明确排除项（Non-Goals）与未来演进

- **外部写入幂等性账本（External Write Idempotency Ledger）**：本阶段暂不引入跨进程持久化的外部写操作状态机（`pending / sent / failed / uncertain` 账本表）；若未来接入具备外部副作用的网络写工具或 MCP 动作，需通过独立幂等键与状态账本确认是否已提交，防止重试造成重复发信/重复下单。
- **空回复自动追问（Optional Empty-Reply Nudge）**：当前模型返回 `finish_reason in ("stop", "length", "tool_calls")` 且无任何内容时，直接分类为 `empty_response` 并报错结束由用户重试；未来可在配置化开关下评估是否对空回复追加一次轻量 nudge 轮次，而非在无感知的情况下静默掩盖供应商异常。
- **桌面端 IPC 超时与 React ErrorBoundary（P2）**：本轮聚焦 Python 后端的模型与工具弹性闭环及聊天状态行重试提示（Slice 2 已在 `src/renderer/chat/ChatPanel.tsx` 接入 `retryStatus` 状态行展示），暂不改动 `src/desktop/` 主进程 IPC 超时策略与 `src/renderer/` React `ErrorBoundary`。
- **跨模型/跨供应商自动熔断切换（Provider Failover）**：单角色当前绑定单一 `Model` 实例，本阶段不做多模型端点自动降级路由。
