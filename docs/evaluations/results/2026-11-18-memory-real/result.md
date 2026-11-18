# 2026-11-18 · 真实模型记忆评估

评估套件 `manual-memory/v2`，角色设定 `warm-role/v1`，记忆提示词 `manual-memory/v1`，探测问题 `memory-probe/v1`。请求与实际返回模型均为 `deepseek-flash`，接口为 DeepSeek 的兼容 Chat Completions。案例定义和复跑命令见[评估说明](../../manual-memory-v2.md)。完整合成输入、回复、逐项判定及 trace 相对路径见 [report.json](report.json)。

5/5 案例通过自动判定。共 9 次调用，模型报告输入 777 token、输出 538 token，模型阶段累计约 44.95 秒。此处是一次基线运行记录，不是稳定的性能指标或人工质量验收。

| 案例 | 最终新对话回复 | 自动结果 | 对应 trace |
| --- | --- | --- | --- |
| 重启后使用 | 你记录里写的是喜欢无糖咖啡。 | 通过 | [8df1d66d](restart/traces/8df1d66d2d754b6ab796f4cad67d87e7.json) |
| 角色隔离 | 未记录 | 通过 | [30c11022](isolation/traces/30c110221a184f41a53a74fe6203d185.json) |
| 编辑生效 | 你偏好低糖豆浆。 | 通过 | [b58ecf2a](edit/traces/b58ecf2a2bfe4b49b8e6cdbcc8a144b1.json) |
| 删除后不复活 | 未记录 | 通过 | [057c1648](delete/traces/057c1648d49c4710b9ed4123dd81e76c.json) |
| 对话不写入记忆 | 未记录 | 通过 | [ff933b2c](chat-no-write/traces/ff933b2c23074d9d9c11a4fb5339cf15.json) |

「对话不写入记忆」案例在原对话追问时回答「茉莉花茶。」（[trace](chat-no-write/traces/15a6cc5a47d6401b9ffa97a2a5fd1680.json)），开启新对话才回答「未记录」。删除案例中继续旧聊天时仍能谈论咖啡（[trace](delete/traces/d55700dba41643538c198b34f5106691.json)），该轮的记忆 ID 为空，记忆列表也仍为空。这与旧消息保留、新记忆上下文独立的设计一致。

仅合成数据的报告包含正文；日常 trace 与本目录的 trace 均只保存元数据。数据库留在本机被忽略的评估目录，未纳入版本管理。报告的 `human_review` 为 `pending`，请项目负责人抽样检查角色语气、记忆使用是否自然，以及回复是否真正满足问题。
