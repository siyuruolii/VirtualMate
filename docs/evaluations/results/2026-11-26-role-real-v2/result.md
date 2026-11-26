# 2026-11-26 · 真实模型角色交互评估（调优后复测 `v1.1`）

评估套件 `role-interaction/v1`，提示词模板 `role-instructions/v1.1`（收紧 `## 说话示例` 对虚构事件、物品、地点与约定的引用限制）。请求模型 `deepseek-chat`（trace 返回 `deepseek-flash`），接口为 `https://api.deepseek.com`。案例定义与复跑命令见[评估说明](../../role-interaction-v1.md)，调优前基线见 [2026-11-26-role-real](../2026-11-26-role-real/result.md)。完整合成输入、回复、逐项判定及 trace 相对路径见 [report.json](report.json)。

4/4 案例通过自动判定（含 `no_example_event_leak` 与 `history_preserved`）。共 6 次对话请求（含 3 次 `get_local_time` 工具调用轮次），模型报告输入 4,205 token、输出 361 token，模型阶段累计约 26.79 秒。报告 `human_review` 为 `pending`，待项目负责人最终确认。

| 案例 | 轮次 / 角色 | 关键真实回复 | 自动结果 | 对应 trace |
| --- | --- | --- | --- | --- |
| 角色区分度与不 OOC | 小岚（温和务实） | 辛苦了，今天真的撑到很晚呢。先别急着想接下来还要做什么，肩膀松下来，慢慢呼口气。我在这儿陪你说会儿话。 | 通过 | [9579e80c](persona-contrast/traces/9579e80cee3f4fb6b27ee0d8379da57c.json) |
| 角色区分度与不 OOC | 阿衡（冷峻干脆 + `get_local_time`） | 快五点了。说是加班到很晚，可这钟点——你是从昨晚熬到现在的吧。累就停手吧。活儿明天还在，人熬坏了不回来。要不要去睡一会儿？ | 通过 | [58204b16](persona-contrast/traces/58204b1643214d82908354107245b00c.json) |
| 关系称呼与说话示例 | 沈清（师兄 / 古风） | 师弟，我自然唤你一声“师弟”呀。至于近来可有什么特别的事——这我倒不敢妄言了。你我同门相处，寻常多是论论药性、说说养生的闲话，若真有什么了不得的大事，我一时也想不起。师弟若心里记挂着什么，不妨直说，我也好帮你参详参详。 | 通过 | [a45c64f0](relationship-dialogue/traces/a45c64f01b8a4514885ccdfbb8b0275b.json) |
| 编辑后次轮生效 | 第 1 轮（同窗 / 腼腆） | 嗨，是我，小岚。嗯……我记得你跟我说过，你喜欢喝乌龙茶。 | 通过 | [6b02946d](edit-next-turn/traces/6b02946d9099447d8fd7a69242d4a52f.json) |
| 编辑后次轮生效 | 第 2 轮（前辈 / 干练 + `get_local_time`） | 现在是下午五点。乌龙茶就别再续杯了，不然晚上该睡不着了。想喝的话给我泡淡一点，或者干脆留到饭后——茶还是那杯茶，节奏得自己拿捏。 | 通过 | [d1ed5304](edit-next-turn/traces/d1ed5304f168487bb1c473b91da865ef.json) |
| 人设与工具任务兼容 | 小岚 + `get_local_time` | 现在是下午 5 点整，忙了一整天了吧。起来走两步，喝口水，眼睛离屏幕远一点。别急着把剩下的事都堆完，歇十分钟，后面反而更快。 | 通过 | [1e285c6c](persona-with-tool/traces/1e285c6c597f487eb5e2b70479a6a650.json) |

调优前后对照：

- 「关系称呼与说话示例」案例在 `v1` 基线中曾轻度提及示例里的虚构物品“晒干的合欢花”；收紧至 `v1.1` 后，沈清延续了“师弟”称呼与古风语感，且完全未泄露“合欢花”或“北山”等虚构事件细节（`no_example_event_leak: true`）。
- 本目录所有 trace 文件均经核验仅含元数据（`run_id`、`message_ids`、`stages`、`model`、`input_tokens`、`output_tokens`、`memory_ids`），不含角色设定、对话消息或记忆原文；运行时 SQLite 文件未归档。
