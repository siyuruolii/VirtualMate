# Bash 工具在不同 Agent Harness 中的实现

调研日期为 2026-11-19。Codex 以开源主分支的固定提交为依据，Claude Code 与 Claude API 以各自的官方文档为依据。Shell 进程、工作目录与环境、命令执行期限、输出回传和权限边界都可以分别定义。

## Codex

- **进程与工作目录**。交互版 `exec_command` 每次创建一个命令进程，`workdir` 未指定时用本轮工作目录。Bash/Zsh/Sh 通过 `-c` 或 `-lc` 执行脚本文本，PowerShell 使用 `-Command`。据此可推断，同一个命令内的 `cd` 和 `export` 对该进程生效，后续新开的 `exec_command` 会重新选择目录及启动环境。 [工具参数](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/tools/handlers/shell_spec.rs) · [启动参数组装](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/shell.rs)
- **交互版的等待期限**。`yield_time_ms` 控制当前工具调用等待输出的时间。进程仍在运行时可返回 `session_id`，后续用 `write_stdin(session_id, chars)` 读取增量输出或发送输入，空字符串表示轮询。默认用管道，`tty: true` 分配 PTY。这个会话 ID 指向刚启动的命令进程。 [工具参数](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/tools/handlers/shell_spec.rs) · [进程管理](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/unified_exec/process_manager.rs#L580-L700)
- **单次执行版的终止期限**。同一提交也实现了注册名为 `exec_command` 的单次执行版，复用统一进程管理器。它关闭 PTY，用 `timeout_ms` 代替 `yield_time_ms`，超时或取消会终止进程，结果无法用会话 ID 恢复。该提交的默认执行期限为 10 秒。 [工具注册和 schema](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/tools/handlers/unified_exec/exec_command.rs) · [执行期限配置](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/tools/handlers/unified_exec/preparation.rs#L245-L256) · [默认值](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/exec.rs#L65)
- **输出与权限**。进程管理器向客户端发出流式输出事件，同时为工具结果收集输出，工具参数 `max_output_tokens` 控制本次回传给模型的输出预算。命令的沙箱与审批策略另行配置。比如 Auto 预设允许在工作区内读写、执行命令，默认关闭命令网络访问，可按策略批准超出沙箱的操作。 [进程管理](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/unified_exec/process_manager.rs) · [工具参数](https://github.com/openai/codex/blob/39c29c3bb620f91e84a3bb266bb496dfb697c101/codex-rs/core/src/tools/handlers/shell_spec.rs) · [Codex 权限文档](https://learn.chatgpt.com/docs/agent-approvals-security)

## Claude API 的 Bash 工具

- **客户端持有 Bash 进程**。`bash_20250124` 由模型生成 `command` 或 `restart`。应用保留一个常驻 Bash 进程，按顺序执行同一响应中的多个命令，再用对应的 `tool_use_id` 回传结果。工作目录和环境变量随进程保留，创建的文件留在执行环境中。收到 `restart: true` 时结束旧进程并重建 Bash。 [调用流程与参数](https://platform.claude.com/docs/en/agents-and-tools/tool-use/bash-tool#how-it-works)
- **执行期限与安全由客户端实现**。官方参考实现通过标准输入发送命令，并用每次调用独有的行标记读取结束。官方建议设执行期限，超时后终止相关进程并重建 Bash，按错误回传结果。它还建议用容器或虚拟机隔离执行环境，使用最小权限与资源限制。 [参考实现](https://platform.claude.com/docs/en/agents-and-tools/tool-use/bash-tool#implement-the-bash-tool) · [超时和安全](https://platform.claude.com/docs/en/agents-and-tools/tool-use/bash-tool#use-command-timeouts)
- **输出作为工具结果回传**。客户端合并 stdout/stderr，在下一次请求中交回 `tool_result`。API 不逐段交付输出，也不替客户端截断过大的结果。协议未提供交互式进程输入接口。 [限制](https://platform.claude.com/docs/en/agents-and-tools/tool-use/bash-tool#limitations)

## Claude Code 的 Bash 工具

- **每次调用使用独立进程**。主会话记住落在项目或附加工作目录内的 `cd`，越界后回到项目目录，子代理不继承上一条命令的目录变更。单次命令里的 `export` 随进程结束。需要跨调用注入环境变量时，可使用 `CLAUDE_ENV_FILE`，也可以通过会话启动钩子设置。 [进程状态文档](https://code.claude.com/docs/en/tools-reference#what-persists-between-commands)
- **前台期限与后台期限分开**。前台默认 2 分钟，单次请求上限默认 10 分钟。前台超时通常会转为后台任务，禁用后台任务、bare mode 或命令以 `sleep` 开头时有例外。也可以主动以 `run_in_background` 启动。无人值守会话有单独的后台期限，默认一般为 30 分钟，普通本地交互会话的后台任务无此期限。 [前台超时](https://code.claude.com/docs/en/tools-reference#timeout-and-output-limits) · [后台任务](https://code.claude.com/docs/en/tools-reference#background-commands)
- **输出落盘并限制模型可见部分**。运行时输出流入工作文件，超过 5 GB 停止命令。有效结果默认内联约 30,000 字符，超过后返回文件路径与预览，保存文件上限为 64 MiB。失败结果默认给约 10,000 字符的首尾摘要，没有结果文件路径。 [输出限制](https://code.claude.com/docs/en/tools-reference#output-limits)
- **审批与沙箱独立**。手动模式下 Bash 一般走权限规则，部分内置只读命令可直接执行。可选沙箱默认关闭。启用后它约束命令及子进程的文件系统和网络访问，默认允许工作目录、附加目录和专用临时目录中的写入，并允许读取大部分宿主文件。该沙箱支持 macOS、Linux 和 WSL2。原生 Windows 上的命令不使用该沙箱。 [工具权限](https://code.claude.com/docs/en/tools-reference) · [沙箱默认边界](https://code.claude.com/docs/en/sandboxing#what-the-sandbox-restricts)

## Tau 与 Pi

### Tau

VirtualMate 之前参考的本地 Tau 源码每次调用启动新的 shell，工作目录由工具构造时指定。模型参数为 `command`、`description` 和可选的秒级 `timeout`，执行时关闭 stdin、合并 stdout 和 stderr。超时由本次调用指定，工具没有设置默认超时。工具名为 `bash`，但这份源码中 POSIX 默认走 Python 的系统 shell，只有配置命令前缀时显式使用 Bash。Windows 分支使用系统默认 shell。[VirtualMate 既有 Tau 接入调研](tau-tools-and-agent-loop.md)

执行器在进程完成、取消和超时之间等待。POSIX 下以新会话启动，取消和超时终止进程组，Windows 分支只终止直接子进程。输出先由 `communicate()` 完整收集，再保留末尾至多 2,000 行或 50 KiB，截断时把完整输出写到临时文件，并返回退出码、耗时、截断和终态信息。这份本地参考无可核对的 Git 版本，定位为 `src/tau_coding/tools.py:588–734,771–813,1174–1198`。[VirtualMate 既有 Tau 取消调研](tau-cancellation.md)

### Pi

Pi 也为每次调用启动 shell。工具接收 `command` 和可选的秒级 `timeout`，运行时通过 `BashOperations.exec` 注入具体执行后端。默认后端为本机子进程，扩展可以传入其它实现。取消和超时进入同一进程清理路径，Unix 按进程组处理，Windows 尝试 `taskkill /T`。源码还专门处理了 shell 已退出，但后台子进程仍持有输出管道而导致调用迟迟无法收尾的情况。[Pi Bash 实现](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/bash.ts#L64-L190) · [Pi 进程回收](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/utils/shell.ts#L199-L246)

Pi 并发接收两路输出，以增量 UTF-8 解码维护滚动尾部，节流发布预览。返回给模型的尾部默认最多 2,000 行或 50 KiB，截断时保存完整输出到临时文件。滚动尾部与临时文件的写入队列是两个资源边界，源码中的滚动上限只能说明它限制了展示缓存。[Pi Bash 预览实现](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/bash.ts#L286-L360) · [Pi 输出累积器](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/output-accumulator.ts) · [Pi 截断默认值](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/tools/truncate.ts#L1-L12)

## OpenHands SDK

OpenHands 的模型侧 `terminal` 工具保留 shell 的工作目录、环境变量和虚拟环境。Unix 终端优先使用 tmux，也可用基于伪终端的子进程实现。软超时会返回部分输出并标明命令仍在运行，后续调用可以继续与进程交互或中断，也可以重置终端。工具结果会截断，配置了保存目录时可以保存较长输出供后续读取。[OpenHands Terminal Tool](https://github.com/OpenHands/software-agent-sdk/tree/main/openhands-tools/openhands/tools/terminal) · [工具定义与结果转换](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-tools/openhands/tools/terminal/definition.py)

`DockerWorkspace` 管理的是工作区运行环境。它启动装有 agent server 的容器，以 HTTP 接口对接工作区，容器内默认目录为 `/workspace`。该实现为服务配置宿主回环端口，也支持显式挂载与环境变量转发。从源码可看出，工作区容器和容器里的终端有各自的生命周期。这个例子可以用来区分 Linux 工作区部署与命令生命周期，同时它的网络和挂载配置需按 VirtualMate 的已确认约束另行设计。[DockerWorkspace 源码](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-workspace/openhands/workspace/docker/workspace.py)

## 与 VirtualMate 的关系

- **命令调用、终端会话和隔离环境有不同的生命周期。** Tau 和 Pi 的工具接口可用于一次命令对应一个最终结果的方案。Claude Code 说明可以在独立命令进程之间只保存工作目录。Codex、OpenHands 与 Anthropic API 的交互能力则涉及继续读写的句柄或持续存在的 shell。VirtualMate 已有工具进度和成对结果，且 ADR 0007 将工具返回后仍有后台工作的情形留给后续设计。[VirtualMate ADR 0007](../adr/0007-bounded-tool-loop.md)
- **超时的用法取决于是否还有后续交互。** 结束等待且保留进程，需要客户端保存进程标识、定义继续读取和停止的入口。一次命令对应一个最终结果时，超时、停止和成功退出可各有一个结果，并在结束前完成资源清理。
- **输出上限需要在收集和返回两处考虑。** Tau 的截尾保护模型上下文，Pi 的滚动尾部还限制预览累计。若产品允许保存完整日志，额外定义磁盘上限和何时清理。若不保存全量日志，可以持续读取并丢弃超过预览预算的内容。
- **授权和隔离需要各自的证据。** 授权决定谁能发起命令，隔离决定命令能看到哪些文件和网络。用工作目录启动、本机进程组清理、按命令字符串做授权，都不能单独证明宿主文件访问限于工作区。VirtualMate 的已确认边界及候选方案在前一份调研中记录。[VirtualMate Bash 工具调研](bash-tool.md)

本次为公开文档与源码对照，未运行这些 harness 或修改应用代码。Codex 链接使用固定提交，Pi 与 OpenHands 链接使用调研时读取的主分支。
