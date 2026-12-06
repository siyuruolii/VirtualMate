# VirtualMate 工程协作与记录

涉及架构、算法或用户可见行为的设计取舍，由项目负责人和 Agent 共同讨论。需要调研时，Agent 提供一手资料、候选方案、取舍和预期验收方式，项目负责人参与设计决策。Agent 实现并验证已确认的方案，项目负责人评审代码和实际效果。实现暴露新问题时，带着证据回到设计讨论。

重要改进要留下可复核的记录，包含遇到的问题和影响、复现方式、证据、候选方案与选择理由、实施过程、实际结果及待验证项。失败记录追加到 `docs/failure-log.md`，首次遇到需要复盘的失败时创建。区分已确认的原因与待证实的假设，保留失败尝试及其结果。使用替代模型的本地验证和真实模型验收分别记录，结果链接到对应的测试、评估案例或脱敏运行轨迹。

## 字段改名

改名前沿旧字段的读写链路盘点影响范围。检查字段定义与校验、调用方、序列化与协议、数据库结构和既有数据、界面、测试及相关文档。逐处确认旧名表达的概念，并确定受影响边界的兼容或迁移方式。

同步修改同一概念的现行引用，保留表达其他概念的命名和历史记录。改完后复查旧名的剩余引用，通过受影响的正常入口验证读写、序列化和既有数据处理。

## 开发数据重置与证据保留

当前开发阶段，数据模型重构允许清空应用运行数据，包括开发用角色、聊天记录和角色记忆，以新结构重新建库；本轮不要求兼容旧数据库。此许可不延伸为未来正式用户数据的清理政策。

工程实践记录必须保留，包括问题与失败历史、调研和取舍、ADR、规格与工单、评估案例、历次结果和对应的脱敏证据。保留 `docs/failure-log.md`、`docs/adr/`、`docs/evaluations/` 等记录；被 Git 忽略或位于运行目录中的文件也可能是工程证据，不能仅凭目录位置或忽略规则判定可删除。涉及历史验收的数据库、trace 或原始结果应保留或归档，并维持证据链接可追溯。

清理前列明应用数据文件的准确范围，核对解析后的绝对路径，只删除明确选定的运行数据文件。不要递归清空项目、整个用户数据目录或包含工程证据的目录。模型重构后的评估另存新版本，保留旧案例和旧结果所对应的实现背景。

## 验证分层与提速约定

在 Windows 本机，拉起桌面 Python 子进程存在冷启动开销，`tests.test_desktop` 与 `tests.test_*_evaluation` 明显慢于内存测试；为避免多人/多代理协作重复跑全量，验证按三层分工：

1. **日常开发与中间切片交接**：运行受影响模块的定向单测 + `uv run --locked python scripts/verify.py --fast`（覆盖 AST 边界、`ruff`、`mypy`、`lint-imports`、`npm run check:fast` 及全部非桌面子进程 Python 单测），不在中间切片交接时反复重跑 `tests.test_desktop` 与全套评估。
2. **评估测试与 CLI 不双跑**：`tests/test_*_evaluation.py` 已在默认正文捕获与 `--metadata-only` 双模式下执行各套件的 `fixture` 回归；除非需要落盘 `.scratch/eval/` 产物用于 `evaluation compare` 或 `promote`，否则不额外再跑一轮 `python -m virtualmate.evaluation run --suite all --mode fixture`（做对比时也优先使用 `--suite <变更套件>`）。
3. **重型全量回归交由 Ubuntu CI**：全量 Python 单测发现与 Electron 桌面 E2E 由 PR 分支触发的 GitHub Actions `verify`（`ubuntu-latest` 上约 3–4 分钟）与 `windows-protocol` 统一兜底；仅当修改直接涉及桌面启动/IPC/评估管线且需要本地确认时，在最终交接或发 PR 前按需要顺序执行一次对应子进程套件。

## 测试同步与防竞态约定

1. **异步 UI / IPC 测试（Playwright / Electron E2E）**：操作后必须显式等待目标状态收敛（如期望条目数量变化、目标节点出现或旧节点 `detached`），禁止对操作前已可见元素仅调用 `waitFor()` 或使用固定 `waitForTimeout` 休眠（已由 `eslint.config.mjs` 静态拦截）；涉及异步重渲染/卸载的 DOM 断言，必须在 `waitForFunction` 内基于当前活 DOM 轮询，禁止持有旧元素句柄跨重渲染求值（参见 PR #114 头像持久化修复）；轮询列表数量可复用 `src/desktop/tests/ui-helpers.mjs` 的 `waitForCount`。
2. **跨进程与受控假模型测试**：`chat.stop`、压缩取消或 `Pre-Compaction Flush` 取消等经由 stdin + 回环 TCP 的控制流测试，必须等待显式握手屏障（`{"hold_cancel": true}` → `{"hold_cancel_ack": true}`，由 `FixtureModel` 在首包流事件发送后统一响应）或可观测子进程输出再发停止指令，禁止在 socket `flush()` 后立即触发取消信号。
