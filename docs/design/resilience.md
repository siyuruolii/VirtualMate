# 模型与运行弹性（Resilience）架构设计

Verified against: `main@bd6f6bb` (2026-12-02)

上游决策、排除项与演进路线见 [弹性设计决策记录](../decisions-resilience.md)、[领域术语](../../GLOSSARY.md) 以及 [ADR 0003](../adr/0003-agent-runtime-boundary.md)、[ADR 0007](../adr/0007-bounded-tool-loop.md)、[ADR 0008](../adr/0008-host-command-tool.md)、[ADR 0009](../adr/0009-local-sqlite-trace-and-opt-in-content.md)、[长对话摘要压缩架构设计](compaction.md)、[工具与权限架构设计](tools-and-permissions.md) 与 [Trace 与 Eval 架构设计](trace-eval.md)。

---

## 1. 整体分层与依赖边界

模型弹性体系严格遵循 `import-linter` 包边界契约，职责按层切分：

```text
desktop/__main__.py & smoke.py
  ├─ 读取 VIRTUALMATE_MODEL_TIMEOUT_SECONDS / VIRTUALMATE_MODEL_MAX_RETRIES
  └─ 构造分段 httpx.Timeout + AsyncOpenAI(..., max_retries=0) -> OpenAIChatModel
          │
          ▼
adapters/openai_chat.py (OpenAIChatModel)
  ├─ 二次兜底 client.with_options(max_retries=0) 确保单层重试归属
  ├─ 本地分类异常为 _ClassifiedProviderError (error_kind, status_code, retryable, retry_after_seconds)
  └─ 解析 Retry-After (秒数 / HTTP-Date，钳制至 [0.0, 30.0]) -> ProviderErrorEvent
          │
          ▼
adapters/provider_stream.py (StreamingProvider.stream_response)
  ├─ 单次调用最多发 1 次 AssistantStartEvent (started)
  ├─ 追踪 has_emitted_content (首条非空 text_delta / thinking_delta / tool_call)
  ├─ 仅首字前 + retryable + 未超 effective_max_retries + not stop -> 退避重试 (AssistantRetryEvent)
  └─ 空回复终态区分 content_filter -> content_safety；stop/length/tool_calls -> empty_response
          │
          ▼
agent/loop.py (_stream_message & run_agent_loop)
  ├─ AssistantRetryEvent -> 唯一事件源构造 ModelRetryEvent
  ├─ context_overflow -> 触发 ContextGovernor.recover_overflow
  └─ (error_kind, status_code, retry_attempts) -> 零正文泄露的中文可操作错误提示
          │
          ▼
agent/trace/observer.py (TraceObserver)
  └─ 消费 ModelRetryEvent 与 TurnEndEvent -> 写入 chat span attributes (retry_count, last_retry_error_kind, provider_error_kind, http_status)
```

---

## 2. 模型错误分类矩阵（12 类 `ProviderErrorKind`）

定义于 `src/virtualmate/agent/provider_events.py`：

| `ProviderErrorKind` | 触发条件（`openai_chat.py` / `provider_stream.py`） | 可重试 | 典型 HTTP 状态码 | 中文错误提示策略（`agent/loop.py`） |
| --- | --- | --- | --- | --- |
| `config_error` | `OpenAIChatModel.client is None`（缺失 API 密钥） | 否 | `None` | 提示先配置模型 API 密钥或服务地址 |
| `auth_error` | `APIStatusError` 且 `status_code in (401, 403)` | 否 | `401`, `403` | 提示鉴权失败及状态码，检查密钥或权限 |
| `not_found` | `APIStatusError` 且 `status_code == 404` | 否 | `404` | 提示模型或服务地址不存在，核对模型名与地址 |
| `context_overflow` | `status_code in (400, 413)` 且命中上下文超限错误码或模式 | 否 | `400`, `413` | 触发 `ContextGovernor.recover_overflow`；无法恢复时提示上下文超长 |
| `content_safety` | `status_code in (400, 413)` 命中安全/审核模式；或空回复 `finish_reason == "content_filter"` | 否 | `400`, `413`, `None` | 提示未通过模型安全审核，请调整表述 |
| `bad_request` | `status_code in (400, 413, 422)` 且非超限与安全审核 | 否 | `400`, `413`, `422` | 提示请求参数被服务端拒绝及状态码 |
| `rate_limit` | `APIStatusError` 且 `status_code == 429` | **是** | `429` | 限流提示（附带已重试次数），建议稍后再试 |
| `server_error` | `APIStatusError` 且 `status_code >= 500`（含 `500/502/503/504/529`） | **是** | `>= 500` | 服务暂不可用提示（附带状态码与已重试次数） |
| `timeout` | `openai.APITimeoutError` 或 `TimeoutError`（优先于连接错误判断） | **是** | `None` | 响应超时提示（附带已重试次数） |
| `network_error` | `openai.APIConnectionError`、`ConnectionError` 或 `OSError` | **是** | `None` | 网络连接失败提示（附带已重试次数） |
| `empty_response` | `ProviderResponseEndEvent` 无有效内容且 `finish_reason in ("stop", "length", "tool_calls")` | 否 | `None` | 提示模型未返回有效内容，请重试 |
| `provider_error` | 其他未归类状态码或内部解析异常 | 否 | 其他/`None` | 通用失败提示（保持 `"模型回复失败…"` 以兼容现有界面断言） |

> **分类优先级约定**：
> 1. Python / OpenAI SDK 继承关系中 `APITimeoutError` 继承自 `APIConnectionError`，`TimeoutError` 继承自 `OSError`，因此必须先判定超时再判定网络错误；
> 2. `400`/`413` 状态码下先判定 `context_overflow`，再判定 `content_safety`（覆盖 `content_filter`、`content_policy_violation`、`safety`、`data_inspection_failed`、`inappropriate_content`、`moderation`、`sensitive_words`），最后兜底为 `bad_request`。

---

## 3. 分段超时、退避重试与取消规则

### 3.1 分段 HTTP 超时
入口 `src/virtualmate/desktop/__main__.py` 与 `src/virtualmate/smoke.py` 读取环境变量：
- `VIRTUALMATE_MODEL_TIMEOUT_SECONDS`：正浮点数，默认 `90.0`；
- `VIRTUALMATE_MODEL_MAX_RETRIES`：`0..5` 闭区间整数，默认 `2`。

客户端构造分段超时：
```python
httpx.Timeout(
    connect=min(15.0, read_timeout),
    read=read_timeout,
    write=30.0,
    pool=15.0,
)
```

### 3.2 首字前退避算法与可取消睡眠
- **有效重试上限**：`effective_max_retries = configured_max_retries if request.max_retries_override is None else min(configured_max_retries, request.max_retries_override)`。
  - 主循环（`agent/loop.py`）与记忆整理（`agent/memory/consolidation.py`）不设覆盖（使用默认 `2`）；
  - 摘要压缩（`agent/compaction/summarizer.py`）与压缩前冲刷（`agent/memory/flush.py`）传入 `max_retries_override=1`。
- **等幅抖动（Equal Jitter）**：给定 `initial = 1.0`、`max_delay = 30.0`，第 `attempt`（从 1 开始）次指数基数为 `base = min(30.0, 1.0 * 2^(attempt - 1))`，抖动区间为 `[0.5 * base, base]`。
- **`Retry-After` 尊重与封顶**：若响应头包含 `Retry-After`（相对秒数或 RFC HTTP-Date），解析并钳制至 `[0.0, 30.0]`，实际等待取 `min(30.0, max(jittered, retry_after_seconds))`。
- **可取消等待**：默认通过 `asyncio.wait_for(stop.wait(), timeout=delay)` 等待；若用户在退避睡眠期间触发 `stop.set()`，立即唤醒并以 `AssistantDoneEvent(reason="interrupted", ...)` 终止，不发起下一次请求。
- **单次 `AssistantStartEvent` 不变量**：若第 1 次尝试已收到 `response_start` 但尚未输出任何内容即发生可重试错误，重试成功后的后续尝试不再重复发射 `AssistantStartEvent`，保证上游 `MessageStartEvent` 严格只发一次。

---

## 4. 工具执行重试与幂等性契约（协同切面）

工具调用的弹性治理位于 `agent/tool.py`、`agent/tool_execution.py` 及内置工具实现（参见 [工具与权限架构设计](tools-and-permissions.md)）：
- **三段执行闸门不可绕过**：重试循环严格置于 Stage 1（权限策略）与 Stage 2（人工审批）之后、Stage 3 工具体执行外层；批准一次仅对当次瞬时重试生效。
- **幂等性 × 副作用状态矩阵**：
  - `read_only`（如 `read`、`find_files`、`search_files`、`web_fetch`、`memory_search`、`history_search`、`local_time`）：允许对 `TransientToolError` 最多重试 2 次；
  - `idempotent_write`（如 `write`、`edit`、`delete_file`、`memory_save`、`memory_archive`）：仅当 `side_effect_state == "not_committed"`（例如预提交文件锁冲突或 SQLite busy）时允许重试，一旦进入 `"uncertain"` 状态立即停止重试并要求模型核查；
  - `non_idempotent`（如 `bash`）：`max_retries = 0`，永不自动重试。

---

## 5. 可观测性与隐私不变量

1. **`ModelRetryEvent`**：仅在 `src/virtualmate/agent/loop.py` 中构造，包含 `round_number`、`attempt`、`max_attempts`、`delay_seconds`、`error_kind` 与可选 `status_code`，经 `AgentEvent` 透传至应用层与轨迹观察者。
2. **`chat` 跨度属性**：`TraceObserver` 在 `chat` 跨度的 `attributes` 中记录：
   - `retry_count`：本轮实际执行的重试次数（默认 `0`）；
   - `last_retry_error_kind`（若发生过重试）：最后一次触发重试的 `ProviderErrorKind`；
   - `provider_error_kind`（若该轮模型调用以错误结束）：终态的 `ProviderErrorKind`；
   - `http_status`（若存在状态码）：终态的 HTTP 状态码。
3. **零正文保证**：上述所有事件与跨度属性均只包含受控枚举与整数计数，绝不写入供应商原始报错正文、请求头、密钥或宿主绝对路径。
