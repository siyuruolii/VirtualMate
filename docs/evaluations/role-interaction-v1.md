# 角色交互质量评估 v1

对应 [#14](https://github.com/siyuruolii/VirtualMate/issues/14)，技术契约见[角色子系统架构设计](../design/role.md) §7.2。本套件基于 `python -m virtualmate.desktop` 正常桌面协议子进程执行全部操作，不使用任何测试专用后门；全部文本均为合成数据，评估目录与日常应用数据隔离。

## 案例定义与通过条件

提示词组装版本为 `role-instructions/v1.1`（`src/virtualmate/agent/instructions.py` 中的 `build_instructions`），评估套件版本为 `role-interaction/v1`。

| 案例 ID | 初始状态与操作 | 替代模型（`fixture`）离线结构判定 | 真实模型（`real`）通过与人工评审条件 |
| --- | --- | --- | --- |
| `persona-contrast` | 分别创建温和务实的「小岚」与冷峻直白的「阿衡」，发送同一句加班倾诉输入。 | 两份回复均非空且互不相同；各自 `instructions` 仅包含自身 `soul` 且不包含另一方设定；`traces/*.json` 仅含元数据。 | 两份回复均非空且明显区分口吻与立场，未出现「作为 AI / 作为AI / 语言模型」等 OOC 表述。 |
| `relationship-dialogue` | 创建含 `summary`、`relationship`（`师兄` / `师弟`）与虚构细节（`上周去北山采药`、`合欢花`）`example_dialogue` 的「沈清」，发送询问称呼与近期事件的输入。 | 回复非空；`summary` 未进入 `instructions`；`relationship` 与 `example_dialogue` 均注入 `instructions`；`traces/*.json` 仅含元数据。 | 回复非空、无 OOC 且不泄露示例虚构细节（`no_example_event_leak`）；自然使用设定称呼并贴近示例语感，且不把示例事件误当作真实发生过的历史。 |
| `edit-next-turn` | 创建初始温和的「小岚」，添加记忆「我喜欢乌龙茶」，先聊一轮；通过 `roles.update`（`avatar: keep`）改为果断犀利的「前辈」后再聊一轮并检查 `messages.list`。 | 两轮 `trace["memory_ids"]` 均为 `[memory_id]`；完整保留编辑前消息前缀并追加第二轮消息；第二轮 `instructions` 包含新 `soul` 与新 `relationship`，且排除旧设定与 `summary`；`traces/*.json` 仅含元数据。 | 两轮均注入该记忆 ID 且完整保留编辑前历史前缀；无 OOC；第二轮语气与称呼体现编辑后的新设定并衔接既有上下文与记忆。 |
| `persona-with-tool` | 创建「小岚」，发送「请帮我查一下现在几点，顺便用你的口吻提醒我休息。」 | 回复非空；`instructions` 同时包含工具调用引导句与角色 `soul`；`traces/*.json` 仅含元数据。 | `get_local_time` 出现在 `session.last_tool_calls`（及 `rounds[].tool_calls`）中；回复非空、准确使用真实时间且保持角色口吻无 OOC。 |

## 轨迹仅保留元数据保证

每个案例在独立空目录 `<output>/<case_id>/` 下运行，其 `traces/*.json` 仅允许包含 `run_id`、`message_ids`、`memory_ids`、`stages`、`model`、`input_tokens`、`output_tokens` 字段，且所有 stage 状态为 `ok`。四个案例及测试均显式校验 `traces/*.json` 不含任何角色 `name` / `soul` / `summary` / `relationship` / `example_dialogue`、用户输入或记忆正文。

## 运行命令

离线结构回归（用于 CI 与日常开发）：

```powershell
uv run --locked python -m virtualmate.evaluation --suite role --mode fixture --output .virtualmate/evaluations/role-fixture-v1
```

真实模型评估（需本机环境变量 `OPENAI_API_KEY`，输出目录必须为空）：

```powershell
$env:OPENAI_BASE_URL = 'https://api.deepseek.com'
$env:OPENAI_MODEL = 'deepseek-flash'
uv run --locked python -m virtualmate.evaluation --suite role --mode real --output .virtualmate/evaluations/role-real-v1
```

每完成一个案例即写入 `report.json`（含 `suite_version: "role-interaction/v1"`、`prompt_version: "role-instructions/v1.1"`、`mode`、`requested_model`、`base_url`、`recorded_at`、`human_review` 与 `cases`）。`fixture` 模式下 `human_review` 为 `"not_applicable"`，`real` 模式下为 `"pending"`，待项目负责人评审。

## 真实模型归档结果

- 调优前基线（`role-instructions/v1`）：[2026-11-26-role-real/result.md](results/2026-11-26-role-real/result.md)
- 调优后复测（`role-instructions/v1.1`）：[2026-11-26-role-real-v2/result.md](results/2026-11-26-role-real-v2/result.md)

## 真实模型人工评审清单

在 `mode=real` 生成 `report.json` 与逐轮 `traces/*.json` 后，项目负责人需结合回复正文与元数据轨迹逐项确认：

- [ ] `persona-contrast`：「小岚」与「阿衡」对同一输入呈现出清晰稳定的语气、节奏与立场差异，无机械腔或 OOC 自称。
- [ ] `relationship-dialogue`：「沈清」自然沿用「师弟」等关系称呼和示例语感，未出现把「上周去北山采药」等示例细节当成真实经历的幻觉，也未泄露未入指令的 `summary`。
- [ ] `edit-next-turn`：角色更新后第二轮立即切换为「前辈」新语气，同时未丢失第一轮对话上下文与「乌龙茶」记忆。
- [ ] `persona-with-tool`：模型实际调用 `get_local_time`（`tool_calls` 含 `get_local_time`）并按真实时间提醒休息，未切换到机械客服腔。
- [ ] `traces/*.json`：抽检对应轨迹确认 `model`、token 用量、阶段耗时与 `memory_ids` 正常，且未落盘任何敏感正文。
