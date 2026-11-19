# VirtualMate Bash 工具调研

2026-11-19。范围为用户授权的本地开发命令。以下提供候选方案、来源和验收条件，供设计讨论。

## 当前设计讨论

首版采用 Pi 的一次调用启动一个命令进程的方式，由宿主操作系统的 shell 执行，Windows 使用 PowerShell，暂缓引入 Docker 或其他沙箱。工具声明向模型说明当前 shell 的命令语法。对照依据见 [Pi 与其他工具实现](bash-tool-harnesses.md#pi)。

- 模型参数为 `cwd`、`command` 和 `timeout`。启动命令前，由工具执行链路的权限层负责许可判定和工作目录检查。Bash 执行器只运行经检查的命令。用户授权的获取方式与授权范围留给权限层另行设计，不是本轮命令工具的设计事项。
- 命令以非交互方式运行，关闭标准输入，不分配交互终端。工具读取进程输出，超过返回上限时保留尾部并标记截断。
- 超时、用户停止及退出清理按整个命令进程树处理。已有文件写入在停止时保留。

工作区只限定命令的启动目录 `cwd`。通过执行前检查的命令继承当前账号的文件和网络权限，可以访问工作区外的文件或联网。此决定替代此前的工作区隔离、离线执行和 Linux 工具链要求。

## Windows 上的执行环境

| 方案 | 适用场景与代价 |
| --- | --- |
| Git Bash | Git for Windows 随附部分 MSYS2 工具，官方入口为 `<Git>\bin\bash.exe`。原生 Windows 程序与 MSYS2 程序混用时，参数中类似路径的字符串可能被自动转换。若首版面向 Windows 工作区上的 Git 操作和本地测试，可先验证这条路径，明确安装位置、工作目录和缺失时的反馈。 [Git for Windows 入口说明](https://gitforwindows.org/git-wrapper.html)、[MSYS2 路径规则](https://www.msys2.org/docs/filesystem-paths/) |
| WSL | 适合依赖 Linux 工具链或 Linux 文件语义的命令。调用方需确定目标分发版、工作目录所在文件系统和进程清理方式。WSL 支持访问挂载的 Windows 文件并调用 Windows 程序，默认互操作配置允许这些行为。 [Microsoft WSL 互操作](https://learn.microsoft.com/en-us/windows/wsl/filesystems)、[WSL 配置](https://learn.microsoft.com/en-us/windows/wsl/wsl-config)、[WSL 版本差异](https://learn.microsoft.com/en-us/windows/wsl/compare-versions) |
| 隔离执行环境 | 若产品承诺限制命令可读写的位置或网络访问，可评估具备相应强制限制的执行环境。Windows Sandbox 有独立内核，宿主软件需在其中重新准备，可配置目录映射和网络，默认启用网络。工具链供应、文件同步和交互接入需要单独验证。 [Windows Sandbox 概览](https://learn.microsoft.com/en-us/windows/security/threat-protection/windows-sandbox/windows-sandbox-overview)、[Windows Sandbox 配置](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-configure-using-wsb-file) |

如果需要 Windows 原生工具链，可以继续评估 Windows Sandbox，Windows 11 24H2 起提供命令行控制，Windows Home 不支持此功能。如果 Linux 工具链足够，可评估由 Docker Desktop 运行 Linux 容器，并只映射工作区。两条路线都要验证命令输出采集、工作区外文件不可见，以及环境关闭后无遗留进程。 [Windows Sandbox 命令行](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-cli)、[Windows Sandbox 概览](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/)、[Docker 目录映射](https://docs.docker.com/engine/storage/bind-mounts/)

Git Bash 候选可由后端选定明确的可执行文件路径，以参数数组将脚本交给非交互 Bash，工作目录由执行器设置。Windows 上同名 `bash.exe` 也可能是旧版 WSL 入口。非交互 Bash 会读取 `BASH_ENV` 指定的文件，所以仍需明确环境变量及用户启动配置的继承规则。 [Python subprocess](https://docs.python.org/3.13/library/subprocess.html#popen-constructor)、[Microsoft WSL 故障排查](https://learn.microsoft.com/en-us/windows/wsl/troubleshooting)、[GNU Bash 启动文件](https://www.gnu.org/software/bash/manual/html_node/Bash-Startup-Files.html)

## 此前调研的 Docker 候选方案

可评估首版依赖本机 Docker Desktop，使用预先准备的 Linux 镜像。Docker Desktop 支持映射宿主目录。建议仅将规范化后的工作区映射为可读写目录，不向命令提供 Docker 控制接口或应用凭据。命令容器可以使用 `none` 网络，仅保留容器内部的回环接口。镜像准备与命令执行应独立，缺少镜像时返回明确状态。 [Docker 目录映射](https://docs.docker.com/engine/storage/bind-mounts/) · [Docker none 网络](https://docs.docker.com/engine/network/drivers/none/) · [Docker 运行参数](https://docs.docker.com/reference/cli/docker/container/run/)

建议每次工具调用启动一个临时容器，跨调用只保留工作区写入。停止与超时以对应容器及其中的进程已退出为验收条件。Docker 的自动移除发生在容器退出之后，因此需要明确调用方被强制结束后如何识别和回收遗留容器。候选方案仍需在 Windows 实测目录映射与工作区边界，并检查运行时缺失的产品行为。 [Docker 自动移除](https://docs.docker.com/reference/cli/docker/container/run/#clean-up---rm)

## 进程取消和输出

- Python 的 `Popen.communicate(timeout=...)` 到时抛出异常，子进程仍需清理。Windows 上 `Popen.kill()` 调用的是目标进程的终止操作。需要清理整个调用时，可评估每次调用使用一个 Windows Job Object，让 Bash 在开始执行前进入 Job，并统一处理超时、用户停止和应用退出。Job 默认接纳通过 `CreateProcess` 创建的子进程，`TerminateJobObject` 可结束 Job 成员，设置 `KILL_ON_JOB_CLOSE` 后关闭最后一个句柄也可完成清理。应验证 Git Bash 入口启动的后代都在 Job 内，以及宿主已处于 Job 时能否正确创建或加入。 [Python 子进程方法](https://docs.python.org/3.13/library/subprocess.html#subprocess.Popen.communicate)、[Microsoft Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)、[Windows 进程创建标志](https://learn.microsoft.com/en-us/windows/win32/procthread/process-creation-flags)
- Python 文档说明，使用管道时只等待进程退出可能堵塞，`communicate()` 会将数据缓存在内存中。候选做法是并发读取两路字节流、限制工具返回及进度累计的总量，按流标记截断。达到上限后可继续读取并丢弃超额内容，保留原退出码。若需要限制命令产生的输出总量，也可把超额定义为终止原因。应明确超时或取消时保留多少已收到的输出，以及清理失败如何呈现。 [Python 子进程管道与缓冲](https://docs.python.org/3.13/library/subprocess.html#subprocess.Popen.communicate)

## 授权与运行记录

- 工作目录只决定命令从哪里启动。若采用有宿主访问权限的执行方式，授权界面应呈现该能力、待执行命令及目录，明确用户批准的范围。Bash 的展开、管道与重定向会影响实际行为，仅凭命令首词无法声明命令只读或受工作区限制。审批控制谁可以发起调用，文件系统和网络约束由执行环境强制实施。 [GNU Bash Shell Expansions](https://www.gnu.org/software/bash/manual/html_node/Shell-Expansions.html)、[GNU Bash Redirections](https://www.gnu.org/software/bash/manual/html_node/Redirections.html)、[OpenAI 的隔离和审批实践](https://openai.com/index/running-codex-safely/)
- 可讨论在 trace 记录调用 ID、执行环境、授权结果、耗时、退出状态和两路输出字节数及截断标志。脚本正文和输出预览是否留存需要明确，因为命令参数、环境变量和输出可能包含凭据或文件正文。批准、拒绝、启动失败、超时、停止和正常退出应能按调用 ID 关联。 [OpenAI 的运行记录实践](https://openai.com/index/running-codex-safely/)、[OWASP 日志敏感数据处理](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html)

## VirtualMate 当前接入点

- 桌面后端在 `serve()` 组装工具。配置 `VIRTUALMATE_PROJECT_ROOT` 后才注册 `read`、`write`、`edit`，三者共享 `.virtualmate/workspace`。工具执行器同时检查本轮注册和按工具名判断的内置许可。若新增 Bash，建议给它独立的启用条件，由桌面装配层注入，并在执行前核对许可。当前 ADR 0007 将命令执行排除在首版之外，变更范围需要先确认。[桌面入口](../../src/virtualmate/desktop/__main__.py) · [工具装配](../../src/virtualmate/agent/tools/__init__.py) · [权限入口](../../src/virtualmate/agent/permission/__init__.py) · [ADR 0007](../adr/0007-bounded-tool-loop.md)
- `Tool.execute()` 已收到停止信号，可通过回调发布最新文本快照，并返回最终文本。Loop 串行执行同轮工具，停止后补齐本轮结果。桌面退出时先关闭后端 stdin，Python 发出停止信号并等待运行收尾，Electron 在 8 秒后兜底终止后端。验收需覆盖用户停止、超时、正常退出及后端被终止，并独立验证后代进程回收。非零退出码继续把有限输出交给模型诊断。区分启动失败、非零退出、超时和用户停止，避免自动重跑已可能产生副作用的命令。[工具接口](../../src/virtualmate/agent/tool.py) · [单次调用执行器](../../src/virtualmate/agent/tool_execution.py) · [Loop](../../src/virtualmate/agent/loop.py) · [桌面关闭实现](../../src/desktop/backend.cjs)
- 现有工具调用参数和最终结果与对话一起保存，并可随历史送往模型供应商。预览虽不写入最终消息，仍会到达桌面界面。Bash 的命令文本及输出可能携带敏感信息，输出预算和处理规则应在预览、落库和回送前确定。trace 按现有原则只保留元数据。后端从环境变量读取 `OPENAI_API_KEY`，启动子进程应构造最小环境；此措施只控制环境继承。[Provider 消息转换](../../src/virtualmate/adapters/openai_chat.py) · [对话持久化](../../src/virtualmate/application/chat.py) · [评估指南](../evaluation.md)
- 文件工具内的写锁只协调经过 `write`、`edit` 的写入。若 Bash 可直接写共享工作区，两个角色的运行仍可能同时改同一目标。若产品要求同一工作区内的工具写入有序，需明确 Bash 与文件工具共用的协调粒度，或隔离各自的执行目录。跨角色运行由应用层按角色记录，各角色的运行可以重叠。[会话运行管理](../../src/virtualmate/application/chat.py) · [文件工具边界](../adr/0007-bounded-tool-loop.md)

## 本地核对

- 2026-11-19，在当前 Windows 开发机上，直接解析 `bash.exe` 得到 `C:\Windows\System32\bash.exe`。显式启动 `C:\Program Files\Git\bin\bash.exe` 确认为 GNU Bash 5.2.37。使用项目虚拟环境的 Python 通过 `asyncio.create_subprocess_exec`，显式传递 Bash 路径、当前目录与最小环境，并关闭 stdin。一次合成命令返回 Git Bash 路径格式的工作目录，分别捕获 stdout、stderr，退出码为 7。该验证覆盖基础启动与捕获。进程树、工作区隔离和桌面端到端尚待专门测试。
- 当前本地 Tau 参考源码的 `tau_coding/tools.py` 中，`_communicate_with_cancellation()` 先全量收集输出，`_kill_process_tree()` 在 POSIX 用进程组，在 Windows 分支只调用 `process.kill()`。可复用完成与停止竞态的设计思路。Windows 后代回收和流式内存上限需分别设计与验收。[已有 Tau 取消调研](tau-cancellation.md)

## 待定方案的验收

| 验证入口 | 通过条件 |
| --- | --- |
| 替代模型经桌面发出工具调用 | 执行前检查拒绝时不启动命令。检查通过后，命令只启动一次。覆盖带空格和中文的路径、系统 shell 不可用、标准输出和错误输出。有界结果与原调用配对并回送下一轮。非零退出仍保留有限的诊断输出。 |
| 本机进程生命周期用例 | 启动前停止、启动与停止竞态、运行中停止、超时、正常退出时留下后代、后端退出均有结论。在 Windows 上确认普通后代进程完成回收，并检查回收失败能被报告。 |
| 输出与凭据用例 | 大量 stdout 和 stderr、超长单行、非 UTF-8 输出和多字节字符跨块均能处理。每路读取持续进行，预览与最终结果大小受限，环境变量用虚构凭据检查继承规则，trace 保持元数据。 |
| 启动目录用例 | 用临时目录和合成文件验证工作区内的 `cwd` 可以启动，直接指定工作区外或经符号链接、目录联接指向工作区外的 `cwd` 在启动前被拒绝。停止前的工作区写入仍然可见。 |
| 真实模型小任务 | 用合成工作区执行一次短任务，检查是否选择 Bash、能否理解非零退出码，并确认结果进入后续回复。 |

## 宿主命令实现验证

按[最终取舍](../adr/0008-host-command-tool.md)接入 Windows PowerShell，并在 Windows 上用替代模型验证启动目录校验、目录联接拒绝、非交互输入、非零退出码、大量无效 UTF-8 下的有界尾部，以及命令正常退出、超时和停止时的后代清理。Electron 用例覆盖工具声明、实际命令输出、结果成对保存与回送。真实模型工具选择及 Linux、macOS 上的运行还需单独验收。[Harness 回归](../../tests/test_agent_tools.py) · [Electron 回归](../../src/desktop/tests/streaming.test.mjs) · [Windows 启动竞态记录](../failure-log.md)
