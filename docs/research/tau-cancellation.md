# tau 取消信号与继续运行

2026-11-18，读取本地 `C:/Users/Lenovo/Desktop/learn-tau/tau-source` 源码与测试；该目录没有可用 Git 版本信息。本次只做静态研究，没有运行测试或真实模型。结论用于讨论 VirtualMate 的取消和重试，不是本项目已实现行为。

## 取消链路

- `src/tau_agent/harness.py:51-59,117-119`：cancel 设置当前运行的布尔 token；`src/tau_coding/session.py:1544-1546` 转发调用。
- `src/tau_coding/tui/app.py:6393-6414`：界面同时调用 session.cancel 和 worker.cancel，更新界面运行标识以忽略迟到事件，并清空 assistant_buffer。
- `src/tau_ai/openai_compatible.py:330-332`：HTTP 流在收到下一行后检查 token 并 return；单独设置 token 不会主动唤醒正在阻塞的读取。
- `src/tau_agent/loop.py:311-320,362-370`：工具执行前检查 token，并将 token 传给工具；CancelledError 继续抛出。具体工具需要实现资源清理。`src/tau_coding/tools.py:775-814` 中 Bash 轮询 token 或捕获任务取消，然后杀进程树。

## 部分输出的结果取决于退出路径

不能概括为“tau 取消后总会保存半条回复”。

任务取消路径：`src/tau_agent/loop.py:221-269` 等待 provider 下一事件时，没有捕获 CancelledError 并构造助手消息终态；助手只在 MessageEnd 后追加到运行消息列表（134-147）。流式中段被强取消时，只有增量的 partial 可能没有 MessageEnd，也就没有进入消息持久化。

合作 token 路径：provider 正常 return 但没有终态时，`src/tau_ai/stream.py:227-232` 生成携带已有 partial 的 error 终态，stop_reason 为 error 而非 aborted。该消息可以通过 MessageEnd 持久化。`src/tau_agent/loop.py:185-208` 仅过滤内容为空的 error/aborted 消息，非空中断消息仍进入模型上下文；OpenAI 转换没有另外按 stop_reason 丢弃消息（`openai_compatible.py:1209-1227`）。

## 持久化和工具修复

Harness 在 yield 给消费者前通知订阅者（`harness.py:190-191`）；CodingSession 订阅 MessageEnd 保存消息（`session.py:3630-3651`）。这使已终结消息的持久化不依赖界面消费，但不自动保护没有终态的流式中间态。

token 已取消时，Harness finally 补齐悬空工具调用对应的错误结果，直接通知持久化订阅者；下一次运行前也修复（`harness.py:168-173,192-205,239-258`）。仅关闭生成器而未设置 token，不满足 finally 中这条即时修复路径的条件。

## continue 的含义

`harness.py:147-165` 中 continue_ 不添加用户消息，prompt 添加用户消息；二者均发起一次新运行和新模型请求，使用同一份当前历史。continue_ 不恢复旧 HTTP 流，也不保证从旧输出的下一个字继续；未形成终态的 partial 可能不在历史中。

## 测试依据与边界

- `tests/test_agent_harness.py:247-275`：token 加任务取消后，工具修复结果通知监听器。
- `tests/test_coding_session.py:789-877`：中断工具后结果落库，后续请求中修复结果恰好出现一次。
- `tests/test_agent_harness.py:58-82`：prompt 后 continue_ 发起第二次模型调用，沿用 session ID。
- `tests/test_coding_tools.py:471-487`：Bash token 取消结束 shell 子进程。
- `tests/test_tau_ai.py:348-386`：已有 partial 的网络失败不自动重试，partial 保留于 error。此测试不能证明界面任务取消也保留 partial。

## 对 VirtualMate 的待决问题

已确认 VirtualMate 在正常失败或取消时保存已收到的助手内容。因此需要显式的终结和持久化路径，不能直接复制 tau 的任务取消并假设它满足这一约定。

重试原输入、基于现有历史继续、用户发出新输入是不同意图。研究后的讨论已确认：VirtualMate 中断回复进入后续上下文，消息显式标记中断结束原因，Harness 同时向模型说明中断状态。有部分回复时“继续”，无助手内容的失败“重试”，均发起新运行且不重复原用户消息；本轮不提供排除旧回复的重新生成操作。项目决定见[设计讨论](../data-model-redesign.md)，不改变上文对 tau 现状的事实描述。
