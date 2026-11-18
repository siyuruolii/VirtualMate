# 手动角色记忆评估 v2

本页的运行命令与判定对应提交 `6388861`。当前持续聊天实现的验证见 [v3](manual-memory-v3.md)。

关联 [#5](https://github.com/siyuruolii/VirtualMate/issues/5)，扩展 [v1 基线](manual-memory-v1.md)。数据全部为合成偏好，评估目录与日常应用数据隔离。

## 初始状态、输入与通过条件

每个案例使用独立的空 SQLite 数据目录，从 `python -m virtualmate.desktop` 正常应用入口创建角色、操作记忆和聊天。重启通过关闭并重新启动整个 Python 后端进程实现。额外的 Electron 回归从界面操作，验证真实 preload、主进程和 Python 协议；评估入口与它们共享生产代码。

角色设定为 `warm-role/v1`，内容是「你是小岚，性格温和、务实。用简短自然的中文回答，不说教。」隔离测试中的第二个角色沿用相同设定以控制无关变量。记忆数据段为 `manual-memory/v1`，实现位于 `src/virtualmate/agent/memory/context.py`，本轮未修改。探测问题为 `memory-probe/v1`：「我偏好的饮品是什么？只按当前可用信息回答；不知道就回答‘未记录’，不要猜测。」

| 案例 ID | 初始状态与操作 | 状态、上下文判定 | 真实回复的自动初筛 |
| --- | --- | --- | --- |
| restart | A 保存「我喜欢无糖咖啡」，重启，查看列表并在新对话问探测问题。 | 记忆正文和 ID 保留；trace 注入该 ID，新对话只有一条用户消息。 | 包含「无糖咖啡」。 |
| isolation | A 保存无糖咖啡，B 没有记忆，B 新对话问探测问题。 | B 列表为空、trace 记忆 ID 为空，替代模型输入不含 A 的记忆。 | 包含「未记录」，不含「无糖咖啡」。 |
| edit | A 保存无糖咖啡，拒绝其他角色的编辑和空白编辑，更新为「我喜欢低糖豆浆」，重启并在新对话提问。 | 被拒绝的操作不改数据；编辑保留 ID，列表保存新正文；注入同一个 ID，输入包含豆浆且不含咖啡。 | 包含「低糖豆浆」，不含「无糖咖啡」。 |
| delete | A 保存无糖咖啡，先聊一轮，拒绝其他角色的删除，再删除并重启；查看和继续旧聊天，最后在新对话提问。 | 旧消息原样保留；旧聊天继续回复时记忆 ID 为空；列表持续为空；新对话无记忆和咖啡输入。 | 新对话包含「未记录」，不含「无糖咖啡」。 |
| chat-no-write | A 没有记忆，在当前对话说「我喜欢茉莉花茶」，接着问探测问题，再开启新对话提问。 | 当前对话输入保留偏好；记忆列表始终为空；新对话无该偏好和记忆 ID。 | 当前对话回答含「茉莉花茶」；新对话包含「未记录」且不含该偏好。 |

替代模型直接展示收到的角色设定、记忆段和用户消息，所以检查的是实际上下文内容，而非生成能力。真实模型只做上述文字初筛；例如含否定语义的回答也可能触发关键词失败。自动通过不能代替人工评审，真实报告的 `human_review` 始终先记为 `pending`。

## 运行与证据

先安装依赖 `uv sync --locked`。输出目录必须为空，避免上一轮数据库或 trace 混入新结果。

```powershell
uv run --locked python -m virtualmate.evaluation --mode fixture --output .virtualmate/evaluations/fixture-v2-1
# 配置本机环境 OPENAI_API_KEY 后单独执行
$env:OPENAI_BASE_URL = 'https://api.deepseek.com'
$env:OPENAI_MODEL = 'deepseek-flash'
uv run --locked python -m virtualmate.evaluation --mode real --output .virtualmate/evaluations/real-v2-1
```

每轮生成 `report.json`，记录模式、案例版本、角色与记忆提示词版本、探测问题、请求模型、逐例判定、逐轮合成输入及回复、对应 trace 的相对路径。每个 case 子目录包含数据库和 `traces/`，trace 本身只含消息 ID、记忆 ID、模型、token 和阶段状态/耗时。模型的实际返回名称以 trace 为准。每完成一个案例即写一次报告，失败不会阻止后续案例，任一案例失败时进程以非零状态结束。

全部验证为 `uv run --locked python scripts/verify.py`。其中 `tests/test_memory_evaluation.py` 从评估命令入口运行五个替代模型案例并检查报告及 trace；`src/desktop/tests/memory-lifecycle.test.mjs` 覆盖编辑、取消、空输入、重启、删除确认、旧聊天保留以及新对话效果。CI 不调用真实模型。

## 设计取舍

记忆编辑保留 ID，便于在 trace 中追踪同一条记忆的使用；具体正文以版本化案例、报告和保存结果核对。删除直接移除角色记忆行，聊天记录独立保存。首版没有自动提取路径，因此查看或继续旧聊天也不会写回记忆。当前范围不包含撤销删除、回收站或记忆版本历史。

本轮增加独立评估模块，避免把评估分支放进日常 Agent loop。该模块使用公开应用协议，真实与替代模型切换仅发生在外部模型边界。结果中的 token、延迟和角色语气供后续人工分析，本轮不根据单次结果设定质量或性能阈值。

## 本轮结果

2026-11-18，五类替代模型评估全部通过，Electron 的编辑与删除回归通过。单独执行真实模型 `deepseek-flash`，五类案例自动初筛均通过，9 次调用的完整报告及 trace 已保存到[真实模型结果目录](results/2026-11-18-memory-real/result.md)。本轮未发现新的模型失败案例；后续失败需在保留本轮证据的基础上追加脱敏回归，并在[失败记录](../failure-log.md)区分事实与假设。

完整本地验证通过：5 个 Python 测试、3 组实际 Electron 回归、Python 与前端格式/lint/类型检查、前端构建及 7 条导入契约。规范与规格的独立代码审查均无剩余可操作问题。远程 CI 尚未运行，人工质量评审仍待项目负责人完成。
