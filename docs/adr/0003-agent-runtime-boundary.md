# Agent 运行与业务数据分离

应用层通过业务模块的公开接口读取角色设定和当前对话，由 `agent/harness.py` 组装运行上下文。`agent/loop.py` 接收上下文和显式传入的模型接口，持有本次运行的局部状态。应用层负责保存消息。

最小 Harness 跑通后，应用层读取用户手动维护的角色记忆，`agent/memory/` 将其组织成模型上下文。角色记忆模块拥有归属、添加、查看、编辑、删除和存储规则。这个分工让单次运行可以用替代模型接口独立测试，同时让业务模块统一管理记忆的持久化规则。

应用层通过公开接口协调 Agent 与业务模块。CI 检查运行包与业务实现的依赖方向，拦截 `agent/` 对角色、对话、角色记忆业务实现及数据库代码的直接导入，也拦截业务模块对 Agent 运行时的依赖。

具体内置工具归 `agent/tools/`，共用工具接口和结果构造归 `agent/tool.py`。Loop 编排轮次，将单次工具调用交给 `agent/tool_execution.py`，由它在执行前应用 `agent/permission/` 的权限判定，并处理进度和取消。

Agent 只通过注入的 Provider 接口取流，以运行标识和消息状态生成运行事件，并根据结果编排后续工具和模型轮次。Provider 接口、供应商 SDK 调用、工具声明的协议格式、响应解析和流的逐条交接归模型适配层。这一依赖方向支持用替代模型测试整个运行。

## 模型流与运行事件

参照 Tau，将流式事件分成适配器解析事件、统一助手流、运行事件。`adapters/_provider_events.py` 定义私有 `ProviderEvent`，`adapters/provider_stream.py` 将它归并为助手流。`adapters/provider.py` 定义 `stream_response` 接口，交付 `agent/provider_events.py` 定义的 `AssistantMessageEvent`。Agent 再发布 `AgentEvent`。三份事件定义从 Tau 的 MIT 源码移植，保留 Tau 的事件类、判别值和嵌套事件结构。事件载荷接入 VirtualMate 的消息类型，运行和消息标识、轮次状态以及中断语义由 VirtualMate 补充。见 [Tau 许可证](../licenses/tau-MIT.txt)。

| 私有 Provider 事件 | 载荷 |
| --- | --- |
| `ProviderResponseStartEvent` | 供应商报告的模型名。 |
| `ProviderTextDeltaEvent` | 新收到的文本。 |
| `ProviderToolCallEvent` | 完整工具调用的 ID、名称和参数。适配器组装供应商发送的参数片段，工具执行前另行校验参数。 |
| `ProviderResponseEndEvent` / `ProviderErrorEvent` | 响应的结束原因与可用用量，或供应商侧失败。 |

模型边界统一累积有序内容，向 Agent 发出助手消息开始、文本增量或完整工具调用。每次请求只交付一个助手流终态。`AssistantDoneEvent` 携带最终内容和结束原因，用户主动停止走同一类型并标记 `interrupted`。`AssistantErrorEvent` 表示供应商失败或无终态断流，保留已交付的部分内容。正常终态已交付后收到停止信号，保留已完成的模型回复。Agent 将中断映射为运行取消，有可保存内容时保存中断消息并允许继续。

| Agent 事件 | 载荷 |
| --- | --- |
| `AgentStartEvent` / `AgentEndEvent` | 运行 ID，结束时带本次新增消息、状态及可用的错误。仅由 `agent/loop.py` 生成。 |
| `TurnStartEvent` / `TurnEndEvent` | 运行 ID 和从 1 开始的轮次序号，结束时带轮次状态。 |
| `MessageStartEvent` / `MessageUpdateEvent` / `MessageEndEvent` | 运行 ID 和消息 ID。更新包含 Tau 的 `assistantMessageEvent` 和当前助手快照，结束带完整会话消息。 |
| `ToolExecutionStartEvent` / `ToolExecutionUpdateEvent` / `ToolExecutionEndEvent` | 运行 ID、调用 ID 和工具名。更新带部分结果快照，结束带错误标记。最终结果正文由工具结果消息承载。 |

模型流取消以适配器向 Agent 交接事件为界，不以供应商生成或界面显示为准。已交接的正常终态保持原样；没有已交接终态时，仅有可保存内容才保存中断回复，不创建空助手消息。正常终态包含工具调用时，保留助手消息，按 [ADR 0007](0007-bounded-tool-loop.md) 为未执行的调用补齐结果。

每轮在模型请求前开始，在助手消息和该轮所有工具结果产出后结束。停止与模型请求上限触发时，先补齐相应结果。可交给模型处理的单个工具错误通过工具结果报告。轮次和工具进度透传桌面协议，运行中的工具状态显示最新部分结果。进度只作为预览，应用层保存最终消息。

应用层将同轮助手调用消息和工具结果成批提交，成功后发布对应会话记录项。轮次状态表达 Agent 的运行结果，提交失败、轨迹写入警告与恢复动作由应用层通过 `ChatUpdate.outcome` 报告，不改写或伪造 `AgentEvent`，并阻止后续模型请求。聊天内容以已提交的记录项为准。

整次运行是否为「已停止」，以停止信号是否阻止了原本仍需进行的工作为准，而不是以运行结束通知是否已发布为准。最终回复已交接且无需后续工具或模型请求时，迟到的停止信号不改变运行结论：保存成功为完成，保存失败为失败。如果停止阻止了下一次模型请求，即使本轮工具结果已全部取得，仍以「已停止」结束并保留本轮结果；保存失败仍由应用层报告为失败。

工具结果就绪后，Agent 用同一个消息 ID 依次发出消息开始和结束事件，无需内容增量。应用层在事务提交后一起转发这两个事件。

桌面在匹配的活动运行内接收消息结束事件附带的已保存记录，不要求先收到同一消息的开始事件。消息 ID 的匹配只决定是否清除当前助手预览。没有可保存内容的助手流不创建空消息，也不补发消息结束事件；运行结束时统一清理临时状态。
