# 历史工具结果裁剪与统一会话记录架构设计

Verified against: `main@eda6744` (2026-11-27)

上游需求、排除项与验收标准见 [历史工具结果裁剪与统一会话记录设计决策记录](../decisions-tool-result-pruning.md)、[领域术语](../../GLOSSARY.md)、[ADR 0005](../adr/0005-messages-entries-and-events.md)、[ADR 0006](../adr/0006-continuous-role-chat.md)、[ADR 0007](../adr/0007-bounded-tool-loop.md) 与 [ADR 0009](../adr/0009-local-sqlite-trace-and-opt-in-content.md)。本设计作为后续 `ry-plan` 切片与 `ry-implement` 实现的技术契约。

---

## 1. 设计目标与关键架构取舍

本次设计解决三个紧密耦合的问题：
1. **统一持久化与重启恢复**：将业务库升级为单一只增 `conversation_entries` 事实流（`SCHEMA_VERSION = 4`、`virtualmate-v4.sqlite3`），统一承载原始消息与上下文变换事实，做到**完整历史可翻看**与**重启无损恢复运行时消息列表**两不误，且未来引入摘要压缩等任意上下文操作均不再建新表；
2. **精确锚定 + 校准估算的高/低水位裁剪**：优先用上轮服务端实测 `AssistantMessage.usage` 锚定有效上下文触发高水位（无有效 `usage` 时回退校准后的中文/混合文本估算），并先回放已持久化的裁剪记录再判水位，确保高/低水位滞回带真正生效、跨多轮任务不被误裁且最大化 Prompt Cache 稳定；
3. **零正文轨迹观测与评估闭环**：在 `ContextBudget` / `RunTrace` 中记录裁剪指标，并通过 `context/v1` 评估套件与 `evaluation compare` 完成改造前后确定性对比。

### 关键架构取舍

| 决策点 | 选定方案 | 备选方案与淘汰原因 | 已接受成本 / 风险 |
| --- | --- | --- | --- |
| 持久化统一模型 | 将 `message_entries` 升级为单一只增表 `conversation_entries`（`kind` 区分 `message` / `tool_result_pruned` / 未来 `compaction` 等），共享单调 `position` 时间线，由纯函数分别投影「用户历史视图」与「运行时模型视图」 | (a) 每种操作各自建表（表膨胀且跨操作时序割裂）；(b) 覆写运行时消息快照表（双写漂移、写放大，且业界 Codex `replacement_history` 原地重写曾导致历史丢失与 UI 渲染异常）；(c) 无状态每轮重算（首次裁剪后高/低水位滞回带失效，有效上下文 20.1K 就会误裁次旧工具结果，且可能因改短 `soul` 反向恢复已裁内容破缓存） | 业务库升级 `SCHEMA_VERSION = 4`（`virtualmate-v4.sqlite3`），同步更新既有 4 个测试中的旧表名与版本断言；记录为新 ADR |
| 触发水位 token 计算 | 混合锚定：优先取最近一条有效 `AssistantMessage.usage`（`input_tokens + output_tokens`）+ 其后新增消息估算；当 `usage` 缺失或偏离本地估算合理区间 `[0.35x, 3.0x]` 时（如离线 `fixture` 固定 `usage=10` 或大幅改写 `soul`）自动回退到校准后的中文/混合文本全量估算 | 纯本地估算（在真实模型下不如服务端实测 `prompt_tokens` 准）；盲信 `usage` 不做合理性校验（离线 `fixture` 返回 `10` 或异常代理返回 `0` 时裁剪永远不触发）；引入 `tiktoken`（违背零重依赖原则且对 DeepSeek 等非 OpenAI 模型词表仍不精确） | 单条工具结果被裁时省下的 token 差值仍由本地校准估算计算（因供应商 API 不返回按消息拆分的 `prompt_tokens`） |
| 中文/混合本地估算 | 纯标准库确定性字符分类：ASCII 计 `1` 单位（1/4 token），非 ASCII（CJK/全角标点/Emoji）计 `4` 单位（1 token），`tokens = (units + 3) // 4`，走 `str.isascii()` 与 `encode("ascii", "ignore")` C 路径 | 保留旧 `(char_count + 3) // 4`（对中文低估 2–4 倍，触发水位与单条差值严重失真） | 对中文约保守高估 20%–35%，在兜底防爆场景下偏安全 |
| 裁剪执行时机与持久化点 | 每次 Agent 运行在 `harness.py`（`model_history` 之后、`run_agent_loop` 之前）执行一次：先回放 `already_pruned_ids`，若仍达到高水位再增量裁剪出 `newly_pruned_ids`；`Chat.drive` 在收到 `ContextPrepared` 后、发起模型流之前将 `ToolResultPrunedEntry` 落盘 | 在 `agent/loop.py` 轮间重裁（运行中途改写历史前缀会击穿同轮多步 Prompt Cache 并破坏轮内递增约束）；在模型响应完成后才持久化（若中途取消或失败，该轮实际发给模型的裁剪边界会丢失） | 若某次运行启动时恰低于高水位、轮内又读入大文件，需等到下一轮发送时才裁剪（32K 默认高水位对 64K–128K 模型已有充裕缓冲） |
| 占位内容来源 | 仅从 `ToolResultMessage` 自身属性与受控标量白名单 `metadata` 组装占位，绝不截取原文残片，且保证替换后严格更短 | 截取正文头尾预览（易引入残缺噪声且对 `read` 多为无用头部）；全量转储 `metadata`（可能泄露或反向膨胀） | 未知自定义工具若 `metadata` 为空，仅保留工具名、状态、原始字符数与可重调提示 |
| `ContextBudget` 与评估组织 | 在 `ContextBudget` 末尾追加默认 `0` 的 `pruned_tool_result_count` 与 `pruned_chars`（保持 `TRACE_SCHEMA_VERSION = 1` 向后兼容）；新增独立 `context`（`context/v1`）评估套件接入 `suite="all"` | 升级轨迹库表结构（无必要迁移成本）；把案例塞进 `tool-loop`（污染既有稳定基线） | 既有 `eval_traces.jsonl` 与旧轨迹库自动向后兼容 |

---

## 2. 核心数据模型与持久化契约

### 2.1 统一表结构（`src/virtualmate/storage/__init__.py`）

`SCHEMA_VERSION = 4`，桌面端数据文件为 `virtualmate-v4.sqlite3`（开发期按 [engineering-workflow.md](../engineering-workflow.md#开发数据重置与证据保留) 规则对旧版本数据库保持快速失败）：

```sql
CREATE TABLE IF NOT EXISTS conversation_entries (
    entry_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position > 0),
    kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
    created_at TEXT NOT NULL,
    message_id TEXT UNIQUE,
    payload TEXT NOT NULL,
    UNIQUE (conversation_id, position),
    CHECK (
        (kind = 'message' AND message_id IS NOT NULL)
        OR (kind != 'message' AND message_id IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_conversation_entries_kind
    ON conversation_entries(conversation_id, kind, position);
```

* `kind = 'message'`：`message_id` 非空且全局唯一，`payload` 存储 `Message` JSON。
* `kind = 'tool_result_pruned'`：`message_id` 为 `NULL`，`payload` 存储 `{"target_message_ids": [...]}` JSON。
* 未来扩展（如 `kind = 'compaction'`）：直接在同一张表写入新 `kind` 与对应 `payload`，无需再建表或改表结构；删除角色时 `roles -> conversations -> conversation_entries` 自动级联清理全部消息与上下文记录。

### 2.2 会话记录项模型与仓储（`src/virtualmate/conversations/`）

`src/virtualmate/conversations/entry.py`（纯 Pydantic 模型，零数据库依赖）：

```python
class MessageEntry(BaseModel):
    """承载对话中一条原始不可变会话消息的记录项。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["message"] = "message"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    message: Message


class ToolResultPrunedEntry(BaseModel):
    """记录一次历史工具结果正文已被折叠为占位的上下文事实。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["tool_result_pruned"] = "tool_result_pruned"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    target_message_ids: tuple[str, ...] = Field(min_length=1)


type ConversationEntry = Annotated[
    MessageEntry | ToolResultPrunedEntry,
    Field(discriminator="type"),
]
```

* `MessageEntry` 新增 `type: Literal["message"] = "message"` 默认字段，遵守仓库判别联合约定，同时与前端 TypeScript `MessageEntry`（结构类型）和现有 `MessageEntry(...)` 构造调用完全兼容；前端 `mergeEntries` 按 `position` 升序合并，天然兼容非连续 `position`（例如中间插入了 `ToolResultPrunedEntry`）。
* `src/virtualmate/conversations/repository.py`（`Conversations`）：
  * `entries_for_role(role_id) -> list[MessageEntry]`：**用户历史视图**，按 `kind = 'message' ORDER BY position` 返回全部原始消息，保持 `Chat.history()`、`messages.list` 与界面零改动；
  * `timeline_for_role(role_id) -> list[ConversationEntry]`：**完整事实流**，按 `ORDER BY position` 返回所有 `MessageEntry` 与上下文变更 Entry，供应用层重建运行时模型上下文；
  * `append(conversation_id, message)` / `append_batch(conversation_id, messages)`：写入 `kind = 'message'` 记录项；
  * `append_tool_result_pruned(conversation_id, target_message_ids: Sequence[str]) -> ToolResultPrunedEntry`：校验非空并去重保序后写入 `kind = 'tool_result_pruned'` 记录项（`message_id = NULL`）。

### 2.3 Agent 上下文裁剪模型与 Token 估算（`src/virtualmate/agent/context.py`）

新建纯函数深模块 `src/virtualmate/agent/context.py`（零 `sqlite3`、零 `conversations`、零 `adapters.provider` 依赖）：

```python
DEFAULT_MODEL_CONTEXT_WINDOW = 64_000

def resolve_model_context_window(model_name: str | None) -> int: ...

@dataclass(frozen=True)
class ToolResultPruningPolicy:
    """控制历史工具结果按总上下文高/低水位线触发裁剪的策略参数。"""

    high_watermark_tokens: int = 32_000
    low_watermark_tokens: int = 19_200
    min_result_chars: int = 500

    @classmethod
    def for_context_window(
        cls,
        context_window_tokens: int,
        *,
        high_ratio: float = 0.50,
        low_ratio: float = 0.30,
        max_high_watermark_tokens: int = 128_000,
        min_result_chars: int = 500,
    ) -> ToolResultPruningPolicy: ...

    @classmethod
    def for_model(
        cls,
        model_name: str | None,
        *,
        context_window_tokens: int | None = None,
        high_ratio: float = 0.50,
        low_ratio: float = 0.30,
        max_high_watermark_tokens: int = 128_000,
        min_result_chars: int = 500,
    ) -> ToolResultPruningPolicy: ...


@dataclass(frozen=True)
class ToolResultPruningResult:
    """单次运行时上下文回放与增量裁剪的输出副本及统计汇总。"""

    messages: tuple[Message, ...]
    already_pruned_count: int = 0
    newly_pruned_ids: tuple[str, ...] = ()
    pruned_tool_result_count: int = 0
    pruned_chars: int = 0
```

模型自适应窗口与水位派生约定：
* `resolve_model_context_window(model_name)` 规范化模型名（去空白、小写、若含 `/` 取末段）并按保守前缀表映射：`gpt-4.1` / `gpt-5` / `gemini-` → `1_000_000`；`claude-` → `200_000`；`deepseek-` / `gpt-4o` / `gpt-4-turbo` / `o1` / `o3` / `o4-` / `qwen` → `128_000`；`gpt-4` → `32_000`；`None` / 空串 / `fixture` / 未知模型回退 `DEFAULT_MODEL_CONTEXT_WINDOW`（`64_000`）。
* `for_context_window` / `for_model` 按默认 `50% / 30%` 派生高/低水位，并将高水位封顶于 `max_high_watermark_tokens = 128_000` 后等比缩放低水位（32K → 16K/9.6K、64K 回退 → 32K/19.2K、128K → 64K/38.4K、200K → 100K/60K、1M → 128K/76.8K）；`ToolResultPruningPolicy()` 默认值与 64K 回退（`32_000 / 19_200`）对齐。

Token 估算纯函数：
* `text_token_units(text: str) -> int`：ASCII 计 1 单位，非 ASCII 计 4 单位（`len(text) + 3 * non_ascii`）；
* `tokens_from_units(units: int) -> int`：`(units + 3) // 4`；
* `estimate_text_tokens(text: str) -> int`；
* `estimate_message_chars(message: Message) -> int`；
* `estimate_message_token_units(message: Message) -> int`。

### 2.4 `ContextBudget` 与 `ContextPrepared` 扩展（`src/virtualmate/agent/trace.py`）

* `ContextBudget` 末尾向后兼容追加：
  * `pruned_tool_result_count: NonNegativeInt = 0`（本次发给模型的消息列表中处于已折叠状态的 `ToolResultMessage` 总数）
  * `pruned_chars: NonNegativeInt = 0`（相对原始正文净节省字符总数）
  * 当 `pruned_tool_result_count > 0` 时 `compaction_applied = True`、`dropped_message_count = 0`，`history_chars` / `total_input_chars` / `estimated_input_tokens` 反映**裁剪后实际模型输入**。
* `ContextPrepared` 新增只读元数据：
  * `base_token_units: int = 0`（供 `TraceObserver` 增量推算多轮 `estimated_input_tokens`）
  * `newly_pruned_tool_result_ids: tuple[str, ...] = ()`（供 `Chat.drive` 持久化新产生的 `ToolResultPrunedEntry`）
* `traces.sqlite3` 保持 `TRACE_SCHEMA_VERSION = 1`，全字段纯数值/ID，零正文隐私契约不受影响。

---

## 3. 核心算法与模块接线

### 3.1 运行时上下文重放与增量裁剪（`prune_historical_tool_results`）

```python
def format_pruned_tool_result(message: ToolResultMessage) -> str: ...

def prune_historical_tool_results(
    messages: Sequence[Message],
    *,
    base_token_units: int,
    already_pruned_ids: frozenset[str] = frozenset(),
    policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
) -> ToolResultPruningResult: ...
```

严格按 3 步执行（纯函数，不修改原消息对象）：
1. **步骤 1 — 单调回放既有裁剪状态**：
   * 扫描 `messages`，凡 `isinstance(msg, ToolResultMessage)` 且 `msg.message_id in already_pruned_ids`，立即用 `format_pruned_tool_result(msg)` 构造副本替换其 `content`（保留原 `message_id`、`tool_call_id`、`name`、`is_error`、`metadata`），并计入 `already_pruned_count`、`pruned_tool_result_count` 与 `pruned_chars`（安全兜底：`len(placeholder) < original_chars` 时才替换）。
2. **步骤 2 — 计算本轮有效输入 token（精确 `usage` 锚定 + 合理性校验回退）**：
   * 计算回放后的校准估算：`estimated_units = base_token_units + sum(estimate_message_token_units(m) for m in replayed)`、`estimated_tokens = tokens_from_units(estimated_units)`。
   * 反向查找最后一条带有效 `usage`（`usage.input_tokens > 0`）的 `AssistantMessage`（索引 `idx`）：
     * 若存在，计算该消息之后所有消息的增量估算 `tail_tokens = tokens_from_units(sum(estimate_message_token_units(m) for m in replayed[idx + 1 :]))`；
     * `anchored_tokens = last_assistant.usage.input_tokens + last_assistant.usage.output_tokens + tail_tokens`；
     * 当 `int(estimated_tokens * 0.35) <= anchored_tokens <= max(estimated_tokens * 3, 1)` 时采用 `trigger_tokens = anchored_tokens`，否则平滑回退到 `trigger_tokens = estimated_tokens`。
3. **步骤 3 — 高水位判定、当前轮保护与增量裁剪至低水位**：
   * 若 `trigger_tokens < policy.high_watermark_tokens`，直接返回（**滞回带生效，零新增裁剪**）。
   * 反向查找最后一条 `UserMessage` 的索引 `last_user_index`；若不存在 `UserMessage`，视为全部受保护直接返回。
   * 从 `0` 到 `last_user_index - 1` 按时间从旧到新遍历：
     * 若 `current_tokens <= policy.low_watermark_tokens`，停止裁剪；
     * 跳过非 `ToolResultMessage`、已在 `already_pruned_ids` 中、或 `original_chars <= policy.min_result_chars` 的消息；
     * 生成 `placeholder = format_pruned_tool_result(msg)`；若 `len(placeholder) >= original_chars`，跳过；
     * 替换副本，计算单条节省的估算 token `saved_tokens = tokens_from_units(old_units) - tokens_from_units(new_units)` 并从 `current_tokens` 中扣减（下界 `0`），记录 `newly_pruned_ids`、`pruned_tool_result_count` 与 `pruned_chars`。
   * 返回 `ToolResultPruningResult`。

### 3.2 占位格式约定（`format_pruned_tool_result`）

仅从受控标量白名单按固定顺序提取元数据（忽略缺失/`None`/非标量值）：
`path`、`next_offset`、`exit_code`、`termination`、`truncated`（仅 `True`）、`cleanup_timed_out`（仅 `True`）、`error_type`、`characters`、`replacements`。

```text
[历史工具输出已省略 | tool=<name> | status=<ok|error> | <可选白名单键值> | original_chars=<N> | 如需核对细节可重新调用工具]
```

### 3.3 `Harness`、`Chat` 与 `import-linter` 接线

* **`agent/harness.py`**：
  * `run_turn(...)` 与 `run_observed_turn(...)` 新增可选参数 `already_pruned_ids: frozenset[str] = frozenset()` 与 `pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy()`。
  * 在 `model_history(messages)` 之后调用 `prune_historical_tool_results(...)`，将裁剪后的 `messages` 送入 `run_agent_loop`，并通过 `ContextPrepared` 透传 `base_token_units` 与 `newly_pruned_tool_result_ids`。
* **`application/chat.py`**：
  * `Chat.__init__` 新增可选参数 `pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy()`。
  * `Chat.history(role_id)` 继续调用 `conversations.entries_for_role(role_id)`（完整原始消息视图）。
  * `Chat.start(role_id, ...)` 调用 `conversations.timeline_for_role(role_id)` 一次性还原 `history` 与 `already_pruned_ids` 并传入 `Chat.drive` → `run_turn`。
  * `Chat.drive` 的 `handle_context(fact)` 在收到非空 `fact.newly_pruned_tool_result_ids` 时，在模型请求发出前调用 `conversations.append_tool_result_pruned(conversation_id, fact.newly_pruned_tool_result_ids)` 并通过 `PersistenceRecorded` 向观察者汇报（若该记录落盘异常，捕获 `sqlite3.Error`/`ValueError` 记录错误跨度并经 `ChatOutcome.warning` 告警，不丢失已入库的用户消息）。
* **`desktop/__main__.py`**：
  * 读取可选环境变量 `VIRTUALMATE_MODEL_CONTEXT_WINDOW`（非空时严格解析为正整数，非法值快速失败抛出 `ValueError`），并结合当前模型名（fixture 模式为 `"fixture"`，真实模式为 `OPENAI_MODEL`，默认 `"deepseek-flash"`）调用 `ToolResultPruningPolicy.for_model(model_name, context_window_tokens=...)` 注入 `Chat`。
* **`agent/__init__.py` & `conversations/__init__.py` & `pyproject.toml`**：
  * `conversations/__init__.py` 公开导出 `ConversationEntry` 与 `ToolResultPrunedEntry`；`agent/__init__.py` 公开导出 `ToolResultPruningPolicy` 与 `resolve_model_context_window`。
  * `pyproject.toml` 将 `virtualmate.agent.context` 加入 `protected_modules`（`Agent callers use its public interface`）、`forbidden_modules`（`Provider contracts are independent of Agent execution`）与 `source_modules`（`Domain models are independent of persistence`）。

---

## 4. 边界条件、兼容性与验证计划

* **边界与隐私**：
  * `chat.continue` / `chat.retry` 恢复中的当前轮工具结果位于最后一条 `UserMessage` 之后，绝不裁剪；
  * `ToolCallContent` 与 `ToolResultMessage.tool_call_id` 严格配对完整；
  * `system`（角色灵魂 + 记忆）始终动态组装，绝不混入 `conversation_entries` 持久化快照；
  * `traces.sqlite3` 默认零正文不变量保持不变。
* **分层验证**：
  1. **Slice 1 验证**：`tests/test_roles_storage.py`、`tests/test_chat.py`、`tests/test_desktop.py` 与 Electron `roles.test.mjs` / `streaming.test.mjs` 全面迁至 `SCHEMA_VERSION = 4` / `conversation_entries`，验证 `entries_for_role` 与 `timeline_for_role` 双视图及删角级联。
  2. **Slice 2 验证**：`tests/test_context_pruning.py`、`tests/test_harness.py`、`tests/test_chat.py` 与 `tests/test_traces.py` 覆盖中文估算、`usage` 锚定与回退、高/低水位裁剪、滞回带跨轮防抖（20.5K 不误裁）、应用重启恢复既有裁剪且 UI 完整翻看历史、失败大日志与 `continue` 保护。
  3. **Slice 3 验证**：`src/virtualmate/evaluation/suites/context.py`（`context/v1`，含 `tool-pruning-below-watermark` 与 `tool-pruning-watermark-reclaim`，后者包含重启后端后验证运行时上下文恢复与完整历史保留）在 `.scratch/eval/` 跑改造前基线与改造后对比（`evaluation compare` 输出 `diff.md`/`diff.html`/`decision.tsv`），同步文档并全量通过 `uv run --locked python scripts/verify.py`。
