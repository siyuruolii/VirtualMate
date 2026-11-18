# 持续角色聊天与手动记忆 v3

对应 [#7](https://github.com/siyuruolii/VirtualMate/issues/7)。[v1](manual-memory-v1.md)、[v2](manual-memory-v2.md) 和 [v2 真实模型结果](results/2026-11-18-memory-real/result.md) 对应原先可新建对话的版本。

| 回归 | v3 判定 |
| --- | --- |
| 重启 | 手动记忆仍可查看、回复使用该记忆，trace 记录其 ID。 |
| 隔离 | 其他角色的记忆列表为空，回复的 trace 未注入原角色的记忆。 |
| 编辑 | 跨角色修改和空文本被拒绝，正常编辑保留 ID 并在重启后注入新值。 |
| 删除 | 跨角色删除被拒绝。删除后重启，旧聊天完整保留，后续运行的 `memory_ids` 为空，聊天不会恢复该记忆。历史中已有的事实仍可能影响回复。 |
| 聊天不写入记忆 | 下一轮可使用聊天中的偏好，记忆列表与 `memory_ids` 仍为空。 |

离线验证使用 `uv run --locked python scripts/verify.py`。Python 协议测试检查严格请求校验、用户输入先保存、失败 trace、原文与标识往返、助手元数据和顺序。Harness 公开入口检查 soul、记忆和带工具调用及结果的统一消息。Electron 通过正常窗口验证创建角色、连续发送、切换角色、重启恢复、失败后显示已保存的输入及记忆管理。模型由确定性替代实现提供。真实模型尚未按 v3 重跑。

可单独使用 `uv run --locked python -m virtualmate.evaluation --mode fixture --output <新的证据目录>` 生成五例的报告和轨迹。使用真实模型时改用 `--mode real` 并使用另一个空目录。
