# Tau 工具接入与 Agent 循环

2026-11-19，研究本机 `C:/Users/Lenovo/Desktop/learn-tau/tau-source`。`pyproject.toml:5-7` 声明 `tau-ai` 版本 `0.4.7`，目录没有 Git 元数据，无法确认对应提交或正式发布版本。以下 Tau 路径相对于该快照。结论来自源码和测试静态阅读，未运行 Tau 测试或真实模型。

## 模型流与运行事件

Tau 的 OpenAI 兼容适配器先解析传输数据，产出 `tau_ai/_provider_events.py` 中的事件，再由 `tau_ai/stream.py` 的 `canonicalize_provider_stream` 转成 `AssistantMessageEvent`。`tau_agent/loop.py` 消费这些助手流事件，记录等待时间并发布 `tau_agent/events.py` 中的消息开始、更新与结束事件。对应链路见 `src/tau_ai/openai_compatible.py:99-127`、`src/tau_ai/stream.py:87-148` 和 `src/tau_agent/loop.py:211-274`。

| 事件 | 生命周期与载荷 | 源码 |
| --- | --- | --- |
| `ProviderEvent` | 单次供应商响应。涵盖响应开始、重试、文本增量、思考增量、完整工具调用、响应结束和错误。重试留在适配器内部。工具调用事件已含完整调用，参数碎片由具体适配器处理。 | `src/tau_ai/_provider_events.py:14-93`，`src/tau_ai/openai_compatible.py:548-570,706-739`，`src/tau_ai/stream.py:110-114` |
| `AssistantMessageEvent` | 单条助手消息的生成过程。文本、思考和工具调用有各自的事件，内容事件携带块索引和消息快照。正常结束携带最终消息，失败携带已生成的部分消息。若供应商流直接耗尽，则转换为缺失终态的错误。 | `src/tau_agent/provider_events.py:13-98`，`src/tau_ai/stream.py:125-232` |
| `AgentEvent` | 一次运行及其中的轮次、消息和工具执行。消息更新同时包含当前消息和原助手流事件。轮次结束带助手消息与该轮的工具结果；工具执行可独立发布进度。 | `src/tau_agent/events.py:15-88`，`src/tau_agent/loop.py:125-172,247-274` |

VirtualMate 将 Tau 的三段职责映射到私有 `ProviderEvent`、公开 `AssistantMessageEvent` 和 `AgentEvent`。Provider 接口归 `adapters/provider.py`，私有解析与归并同属 `adapters/`。Agent 更新事件采用 Tau 的嵌套助手流事件和消息快照，并带本地消息 ID。用户主动停止在助手流中交付带 `interrupted` 原因的完成事件，Agent 运行标记为取消。工具进度在执行中向桌面转发，最终工具消息照常成对保存。见 [Agent 运行边界](../adr/0003-agent-runtime-boundary.md)。

## 工具如何进入模型请求

| 环节 | 快照中的行为 | 源码 |
| --- | --- | --- |
| 定义 | `AgentTool` 持有名称、描述、JSON 输入 schema 和异步执行器，另有提示词、渲染与执行模式等元数据。执行器接收调用 ID、参数、取消 token 和可选进度回调。`AgentToolResult` 提供结构化 `content`、`details` 等字段。核心执行方法直接委托给执行器，所读路径未统一按 JSON Schema 校验参数，也未调用 `prepare_arguments`。 | `src/tau_agent/tools.py:21-43,57-105`，`src/tau_agent/loop.py:350-370` |
| 注册与装配 | CodingSession 把显式配置或默认的 `read`、`write`、`edit`、`bash` 与扩展工具合并，然后按 `allowed_tool_names` 过滤。扩展同名注册由第一个生效并记录诊断，扩展可覆盖同名内置工具。最终工具列表交给 Harness，并可用于生成默认系统提示。内置 `ToolDefinition` 转接器只把参数和 token 传给底层执行器。 | `src/tau_coding/session.py:710-759,4694-4700`，`src/tau_coding/extensions/runtime.py:535-554,1017-1029`，`src/tau_coding/tools.py:96-132,164-185` |
| 供应商映射 | Harness 将工具传给循环，循环每轮把同一配置列表交给 `ModelProvider.stream_response`，同时按名称索引可执行工具。以 OpenAI Chat Completions 为例，请求把 `name`、`description`、`input_schema` 序列化为 function `tools`。适配器按索引累计调用参数片段并组装 `ToolCall`。无效 JSON 保留到 `_raw_arguments`，缺 ID 时生成按索引的 ID。再次请求时，以相同方式转换 assistant call 和 tool result 的对应 ID。 | `src/tau_agent/harness.py:174-188`，`src/tau_agent/loop.py:93,122-134,211-228`，`src/tau_ai/openai_compatible.py:548,706-739,849-850,1145-1187,1236-1254` |

## 一次运行如何推进

1. `AgentHarness.prompt_message()` 加入用户消息，`continue_()` 复用当前历史直接发起新运行。Harness 拒绝并发启动，并为每次运行创建取消 token。循环发出 Agent/Turn 开始事件，把 prompt 和排队的 steering 消息加入上下文，然后请求模型。模型流以消息开始、更新、结束事件转发，助手完成消息追加到运行历史。`AgentEndEvent` 带本次新增消息。`src/tau_agent/harness.py:147-205,213-232`，`src/tau_agent/loop.py:70-110,125-147,172-182,221-274`。
2. 助手 `stop_reason` 为 `error` 或 `aborted` 时立即结束，跳过工具。其余终态按完成消息中的 `tool_calls` 决定是否执行工具。循环将本批工具结果追加到同一份历史，同一运行内再请求模型。无调用且无 steering 时检查 follow-up，队列也为空则结束。`max_turns` 默认 `None`，设定上限后超出时追加助手错误并结束，前一轮的工具可能已经执行。CodingSession 所读构造路径沿用默认值。`src/tau_agent/loop.py:61,83-91,98-182`，`src/tau_agent/harness.py:39-48`，`src/tau_coding/session.py:750-759`。
3. 单个工具先发 `ToolExecutionStartEvent`，再走前置钩子、取消检查、名称查找、执行和可选后置钩子。拒绝、执行前取消、未知工具和执行器普通异常变为 `is_error=True` 的工具结果。之后发 `ToolExecutionEndEvent` 及工具结果的消息开始和结束事件，以原调用 ID 串起各事件。核心 `before_tool_call` / `after_tool_call` 具备阻止执行和改写结果的接缝；调用这两个钩子的代码在执行器异常捕获范围之外。`src/tau_agent/loop.py:290-370`。
4. `execution_mode` 声明默认 `parallel`，核心循环仍逐个等待调用，按助手消息的调用顺序收集结果。工具进度回调把快照深拷贝到列表，工具退出后才逐条发布更新，随后发布结束事件。`src/tau_agent/tools.py:72-90`，`src/tau_agent/loop.py:153-172,320-327,350-370`。

## 权限、取消与结果配对

- CodingSession 默认通过扩展包装器实现 `tool_call` / `tool_result` 钩子。前者可以阻止执行或逐层改写参数，前置扩展钩子抛出普通异常时也会阻止执行。阻止时包装器返回带错误文字的普通 `AgentToolResult`，所以当前核心层把该结果标为 `is_error=False`。按名称过滤决定模型可见工具，核心阻止钩子决定单次调用是否执行。Tau CLI 的 `--approve` 声明用于信任受保护的项目输入，与这里的执行钩子职责不同。本次所读核心链路未发现通用的逐次人工授权流程。`src/tau_coding/session.py:710-759`，`src/tau_coding/extensions/runtime.py:1017-1123`，`src/tau_agent/loop.py:303-330,362-368`，`src/tau_coding/cli.py:368-374,399-403`。
- Harness `cancel()` 设置 token，工具按自身实现响应，循环执行前检查 token 并将其传给工具。`asyncio.CancelledError` 会继续向外传播。Harness 在运行前补齐已知悬空调用，token 被标记取消时也在 `finally` 中补齐，并通知持久化订阅者。CodingSession 在 `MessageEndEvent` 持久化，消息终态与界面迭代消费分开。补出的中断结果证明调用缺少已记录结果，无法判定工具副作用是否已发生。`src/tau_agent/harness.py:117-119,160-205,234-258`，`src/tau_agent/loop.py:311-320,350-370`，`src/tau_coding/session.py:3630-3651`。部分输出和主动停止的详细路径见 [Tau 取消信号与继续运行](tau-cancellation.md)。
- 每轮请求前，模型上下文滤掉空的 `error` / `aborted` 助手消息，再运行 `repair_tool_history`。修复为每次工具调用保留紧邻助手调用批次、按调用顺序排列的一条结果，补缺失结果，丢弃孤儿或冗余结果。有重复 ID 时优先保留已相邻的配对，适当用真实结果替换合成中断。Harness 的即时补齐依据历史上的 ID 集合，完整修复按调用出现位置配对。CodingSession 另外会把发现的持久化错配写成带诊断条目的修复分支。`src/tau_agent/loop.py:185-208`，`src/tau_agent/harness.py:239-258`，`src/tau_agent/tool_history.py:40-165`，`src/tau_coding/session.py:3558-3628,5215-5248`。

## 测试证据

- `tests/test_agent_loop.py:190-312,384-489` 检查调用和结果消息事件、调用 ID/token/进度、未知工具错误、历史修复、队列插入和轮次上限。
- `tests/test_tool_history.py:23-144` 覆盖有效历史、缺失与孤儿结果、迟到与重复结果、跨轮重用 ID，以及同批结果的排序。
- `tests/test_agent_harness.py:247-275` 与 `tests/test_coding_session.py:786-877` 涵盖取消后发布并持久化补齐结果。`tests/test_extensions.py:1103,1215,2506` 涵盖扩展钩子拒绝、异常时阻止，以及拒绝文字作为工具结果进入会话且 `is_error=False`。

## 对照 VirtualMate

接入工具之前，`ModelInput` 只传指令和消息。OpenAI 适配器能读取最终响应中的工具调用、映射调用和结果历史，但尚未随请求声明工具。原有循环每次运行只消费一次模型流。本轮决策见 [ADR 0007](../adr/0007-bounded-tool-loop.md)。

| 选择 | 取舍与可观察结果 |
| --- | --- |
| 首个工具与可见范围 | 已确认首个内置工具查询桌面机器本地时间，返回 UTC 偏移。只提供已注册的内置工具，执行前检查权限。工具是否向模型声明和是否允许执行本次调用是两个检查点。 |
| 多轮续跑的约束 | 已确认每次运行最多 8 次模型请求，同轮工具按调用顺序串行执行。工具调用与结果按顺序保存为会话记录项，聊天界面折叠展示。验收时在 trace 中核对实际请求次数和用量。 |
| 停止和恢复 | 已确认同轮调用和结果一起提交。停止时保留已完成结果，为其余调用配对中断结果。结果已保存但最终回复尚未完成时可继续，继续使用已有结果。 |
| 验收 | 用替代模型从正常入口复跑无工具对话、多轮工具调用、同轮多个调用、无效参数、拒绝、取消和耗尽上限。核对每条结果的调用 ID、后续请求历史、桌面终态和重启后历史。真实模型另验工具选择、参数、最终回复及角色表现。见 [评估约定](../evaluation.md)。 |
