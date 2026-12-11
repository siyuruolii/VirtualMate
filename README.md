# VirtualMate

VirtualMate 是以角色为核心的本地单用户桌面智能体，基于 Electron 40、React 19、TypeScript、Python 3.13 与 SQLite `v9`（`virtualmate-v9.sqlite3`）构建。每个角色拥有独立的持续聊天窗口、角色卡、托管工作区与长期记忆，由 OpenAI 兼容的多模型运行时、受控本地/网页/子代理工具以及默认零正文落盘的运行轨迹观测提供支撑。

## 核心能力

- **持续角色对话与交互控制**：每个角色拥有独立持续聊天窗口与角色卡（灵魂设定、关系与称呼、说话示例、本地头像与可选自定义工作区）；支持可中断流式回复、运行中轮间转向（`Ctrl+Enter` / `Cmd+Enter`，当前工具完成后跳过同批剩余工具并自动拒绝挂起审批）以及运行或记忆整理期间的内存排队续接（`Enter`，上限 10 条，停止或异常时自动暂停保留并支持行内编辑、模式切换与恢复）。
- **多模型管理与视觉识图**：在「全局设置 → 模型」管理最多 32 条 OpenAI 兼容模型配置（内置 DeepSeek / OpenAI / Gemini / Claude / 通义千问 / 自定义 6 个预设与一键连接测试），并可在聊天底栏 `ModelPicker` 实时切换聊天模型、思考强度与独立识图模型；API 密钥经 Electron `safeStorage` 加密存于本机 `model-secrets.json`，绝不落入 SQLite 或轨迹库。支持聊天框直发最多 4 张图片与 `read_file` 本地读图（直连多模态模型或经独立视觉模型转译，零 Base64 落库）。
- **19 枚内置工具、双模式子代理与安全护栏**：提供 18 枚常驻业务工具（时间、记忆与历史检索、工作区只读/写入、联网搜索与抓取、双模式 `bash`、双模式通用子代理 `spawn`、`task_output` / `task_stop`）及 1 枚条件自动隐藏的元工具 `tool_search`，分属 6 个全局能力域，按「角色工作区 + 全局目录白名单（`allowed_directories`）× 运行期人工审批」治理；内置敏感路径与灾难命令硬拦截、DNS/IP 钉扎防 SSRF、`local_tainted` 污点升级审批及双保险循环熔断。`spawn` 支持 `research` / `scripting` / `general` 三档 Profile，授予命令能力时触发启动前一次性 L3 预审批。
- **显式后台任务与自主事件唤醒**：`bash` 与 `spawn` 均支持显式 `background=true`（每角色共享最多 3 并发、最长 `1800s`，拒绝同步超时自动转后台）；终态在单事务内更新 `task_registry` 并幂等写入 `inbox`，角色空闲时自动触发不产生伪造用户气泡的 `wakeup` 运行并继承安全污点，聊天区通过 `BackgroundTasksBar` 查看状态与手动停止。
- **两层上下文治理与长期角色记忆**：界面始终展示 `conversation_entries` 中的 100% 原始历史；模型窗口达到水位时先执行 L1 历史工具结果裁剪（`50% / 30%` 水位），达到 `75%`（封顶 `160K`）时先执行 `Pre-Compaction Flush` 提取长期记忆，再生成四维滚动摘要（L2 压缩）。每角色独立维护 5 类记忆（含 `pinned`、`note` 过期与软归档恢复）、双级上下文注入（Tier 1 5 分钟热窗冻结以保护前缀缓存 + Tier 2 按需召回）、跨压缩 FTS5 历史回溯（`search_history`）及可取消分批记忆整理。
- **独立运行轨迹与双轨评估体系**：独立 WAL 轨迹库 `traces.sqlite3` 与业务库物理隔离，日常默认 `capture_content=False` 严格零正文落盘；统一评估 CLI `python -m virtualmate.evaluation` 覆盖 5 个回归套件（29 例）、声明式 `capability` 能力套件（30 例）与 `LongMemEval` 外部基准，提供 `prepare` / `run` / `grade` / `compare` / `render` / `calibrate` / `export-draft` / `promote` 全链路及零外链盲评 `report.html`。

## 快速开始

需要 Python 3.13、`uv` 与 Node.js 24：

```powershell
uv sync --locked
npm ci
npm start
```

模型配置支持两种方式（界面配置优先）：

1. **界面配置（推荐）**：启动后在 **「全局设置 → 模型」** 中添加、测试并切换 OpenAI 兼容模型（支持从预设快速填充，密钥由系统凭据加密保存）。
2. **环境变量兜底**：当界面模型列表为空时，自动回退读取环境变量（默认指向 DeepSeek 兼容接口）：

```powershell
$env:OPENAI_API_KEY = '<你的本机凭据>'
$env:OPENAI_BASE_URL = 'https://api.deepseek.com'
$env:OPENAI_MODEL = 'deepseek-flash'
npm start
```

Windows 默认数据目录为 `%APPDATA%/virtualmate-desktop/`（可通过 `VIRTUALMATE_DATA_DIR` 指定其他目录），内含业务库 `virtualmate-v9.sqlite3`、轨迹库 `traces.sqlite3`、加密密钥 `model-secrets.json` 以及托管头像/附件/默认工作区。更多环境变量、工作区优先级与权限说明见 [docs/desktop.md](docs/desktop.md)。

## 项目结构与技术栈

- `src/virtualmate/`：Python 3.13 后端（OpenAI Python SDK v2、Pydantic v2、Pillow、SQLite `v9` + FTS5），按契约隔离 `agent/` 纯运行时、业务包（`roles/`、`settings/`、`conversations/`、`role_memory/`、`tasks/`、`inbox/`）、持久化 `repository.py` 与 `traces/` / `evaluation/`。
- `src/desktop/`：Electron 40 主进程、预加载桥接、`safeStorage` 密钥托管（`secrets.cjs`）及 Playwright Electron 端到端测试。
- `src/renderer/`：React 19 + TypeScript 5.9 + Vite 7 桌面界面（三栏布局：聊天、角色中心、全局设置）。
- `tests/`、`scripts/`、`docs/`：Python 单元/集成测试、统一验证入口 [scripts/verify.py](scripts/verify.py) 与架构/设计/评估文档。

完整包结构、`import-linter` 边界与单轮执行链路见 [docs/architecture.md](docs/architecture.md)。

## 验证与评估

日常迭代与完整回归统一通过 [scripts/verify.py](scripts/verify.py) 执行：

```powershell
# 日常迭代：静态架构护栏、ruff、win32/linux 双平台 mypy、import-linter、前端检查与全部纯内存单测
uv run --locked python scripts/verify.py --fast

# 完整回归：追加全部子进程/评估测试与 Playwright Electron 桌面 E2E
uv run --locked python scripts/verify.py

# 单轮真实模型烟雾测试（需设置 OPENAI_API_KEY）
uv run --locked python -m virtualmate.smoke --model deepseek-flash --base-url https://api.deepseek.com
```

评估管线、套件明细与三层验证分工见 [docs/evaluation.md](docs/evaluation.md) 与 [docs/engineering-workflow.md](docs/engineering-workflow.md)。

## 文档导航

| 类别 | 文档 | 说明 |
| --- | --- | --- |
| 术语与总览 | [GLOSSARY.md](GLOSSARY.md) | 领域术语定义（角色、角色卡、Entry、AgentEvent、Trace 等） |
| 运行指南 | [docs/desktop.md](docs/desktop.md) | 本地启动、工作区优先级、`virtualmate-v9.sqlite3` 数据目录与环境变量 |
| 架构契约 | [docs/architecture.md](docs/architecture.md) | Python 包布局、模型与持久化分离边界、执行链路与 `import-linter` 契约 |
| 观测与评估 | [docs/evaluation.md](docs/evaluation.md) | `smoke.py`、结构化 `RunTrace` 与回归（29 例）/ 能力（30 例）/ LongMemEval 评估体系 |
| 工程协作 | [docs/engineering-workflow.md](docs/engineering-workflow.md) | 设计/改名/数据重置约定、测试同步防竞态规则与三层验证分工 |
| 排错档案 | [docs/failure-log.md](docs/failure-log.md) | 历史失败复盘与已验证修复记录 |
| 架构决策 (ADR) | [docs/adr/0001-local-single-user-desktop.md](docs/adr/0001-local-single-user-desktop.md) | `0001`–`0012` 系统级架构决策记录 |
| 专题设计与决策 | `docs/design/` 与 `docs/decisions-*.md` | 角色卡、工具与 `spawn` 子代理、后台任务与事件唤醒、轮间转向/排队、多模型与发图、长对话压缩、记忆治理、Trace/Eval v2 与[数据模型重设计](docs/data-model-redesign.md) |
| 调研与历史评估 | `docs/research/` 与 `docs/evaluations/` | 本地源码调研笔记及重构前只读历史评估归档 |
