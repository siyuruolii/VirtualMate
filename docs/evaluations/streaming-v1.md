# 可中断的桌面流式运行 v1

对应 [#8](https://github.com/siyuruolii/VirtualMate/issues/8)。公开 Harness 入口从 `run_turn` 返回异步事件流。模型接口切换为 `Model.stream`；OpenAI 兼容适配器把响应转换为模型事件，Harness 负责消息 ID、内容拼接与终态。旧同步 `Model.reply` 入口已移除。

发送、继续和重试请求返回新 run_id。Electron 通过独立的通知通道接收该角色的事件，停止请求携带 run_id。应用层持有每个角色的运行任务。停止取消当前模型读取，等待模型流清理后保存已接收内容。助手记录写入成功后才发出消息已保存通知，运行终态随后发出。通知失败不打断模型或保存。已接受模型完成事件后，清理期间收到的停止请求保留原结束原因。写入失败仅报告错误。关闭应用时通过 EOF 通知后端取消并等待运行收尾，桌面进程保留 8 秒退出上限。突然退出时，尚未提交的片段可能丢失。

继续与重试使用当前已保存历史。送给模型的中断消息副本附有中断说明，SQLite 中的原文、消息 ID 和结束原因保持原样。运行中可恢复的操作按最近一次终态确定。重启后根据最后一条已保存消息恢复操作入口。

## 本地验收

| 公开入口 | 可复跑场景 |
| --- | --- |
| Python Harness | 受控异步模型阻塞在下一次读取，收到停止信号后返回一个迟到片段。测试验证读取被打断，迟到片段被丢弃，先前内容以同一消息 ID 和中断原因结束，trace 区分取消和错误。另验证模型错误保留此前文本，以及清理期间的停止不改写已接受的完成原因。 |
| Electron | 替代模型通过本机连接逐步发送两段内容并暂停。界面在模型结束前展示文本，角色切换保留两条活动运行。暂停取消清理时可观察「正在停止」，同角色重复发送、继续与重试均被拒绝。 |
| Electron | 停止后基于中断内容继续，下一轮无内容失败后可重试。检查新旧消息 ID、记忆和角色隔离、完成回复元数据，以及原用户消息没有重复写入。 |
| Electron | 临时库持有写锁让助手记录写入失败，界面明确提示。释放写锁后重试，生成部分内容时正常关闭应用，重启查看已保存的中断回复。 |

共同验证命令为 `uv run --locked python scripts/verify.py`。仅运行流式回归时，先执行 `npm run build`，再执行 `node --test --test-concurrency=1 src/desktop/tests/streaming.test.mjs` 和 `uv run --locked python -m unittest discover -s tests -p test_streaming_harness.py`。测试通过模型读取、响应片段和窗口可见状态同步。真实模型与整合评估由后续工单执行。[历史评估](../evaluation.md)保留其各自版本背景。

已用合成 SSE 验证 OpenAI 适配器的分段传输和末包用量，读取方式见 [OpenAI Python SDK 流式接口](https://github.com/openai/openai-python/blob/main/helpers.md#streaming-helpers)。
