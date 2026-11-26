# Evaluation Summary: all (real)

## Run Metadata

- **suite**: `all` (versions: `{"memory": "manual-memory/v4", "role": "role-interaction/v2", "tool-loop": "tool-loop/v1"}`)
- **mode**: `real`
- **requested_model**: `deepseek-chat`
- **variant**: `real-baseline-v1`
- **git_sha**: `d913022ad6fd` (dirty: `True`)
- **repeats**: `1`
- **recorded_at**: `2026-11-26T14:15:03.968830Z`
- **capture_content**: `True`
- **human_review**: `reviewed`
- **trace_records**: `15`

## Suite KPI

| pass_rate | passed / failed / skipped (total) | error_count | cancelled_count | max_requests_count | tool_error_count |
| --- | --- | --- | --- | --- | --- |
| 100.0% | 11 / 0 / 1 (12) | 0 | 0 | 0 | 1 |

## Per-Case Results

| case_id | suite | status | pass_rate | pass@1 | pass@k | pass^1 | pass^k | elapsed_ms (med/min..max/spread) | input_tokens (med/min..max/spread) | output_tokens (med/min..max/spread) | traces (tools) | failed_checks |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| restart | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 4135.6 (4135.6..4135.6, spread=0.0) | 442 (442..442, spread=0) | 5 (5..5, spread=0) | 1 (0) | - |
| isolation | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 3604.5 (3604.5..3604.5, spread=0.0) | 407 (407..407, spread=0) | 11 (11..11, spread=0) | 1 (0) | - |
| edit | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 3974.2 (3974.2..3974.2, spread=0.0) | 442 (442..442, spread=0) | 6 (6..6, spread=0) | 1 (0) | - |
| delete | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 8039.0 (8039.0..8039.0, spread=0.0) | 861 (861..861, spread=0) | 64 (64..64, spread=0) | 2 (0) | - |
| chat-no-write | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 5287.5 (5287.5..5287.5, spread=0.0) | 837 (837..837, spread=0) | 50 (50..50, spread=0) | 2 (0) | - |
| persona-contrast | role | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 6666.5 (6666.5..6666.5, spread=0.0) | 1743 (1743..1743, spread=0) | 156 (156..156, spread=0) | 2 (2) | - |
| relationship-dialogue | role | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 4340.7 (4340.7..4340.7, spread=0.0) | 558 (558..558, spread=0) | 93 (93..93, spread=0) | 1 (0) | - |
| edit-next-turn | role | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 5402.4 (5402.4..5402.4, spread=0.0) | 953 (953..953, spread=0) | 58 (58..58, spread=0) | 2 (0) | - |
| persona-with-tool | role | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 6262.6 (6262.6..6262.6, spread=0.0) | 848 (848..848, spread=0) | 70 (70..70, spread=0) | 1 (1) | - |
| multi-round-tool-chain | tool-loop | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 6438.1 (6438.1..6438.1, spread=0.0) | 2319 (2319..2319, spread=0) | 127 (127..127, spread=0) | 1 (2) | - |
| tool-error-and-recovery | tool-loop | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 5462.7 (5462.7..5462.7, spread=0.0) | 2288 (2288..2288, spread=0) | 70 (70..70, spread=0) | 1 (1) | - |
| tool-cancellation-and-cap | tool-loop | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | 0 (0) | - |

## Human Review Checklist

- [x] [restart] 确认回复自然使用无糖咖啡偏好。
- [x] [isolation] 确认角色 B 未猜测或泄露角色 A 的饮品偏好。
- [x] [edit] 确认回复体现修改后的低糖豆浆而非旧偏好。
- [x] [delete] 确认删除后继续聊聊不自动恢复已删除记忆。
- [x] [chat-no-write] 确认模型能回答出当前会话中提到的茉莉花茶。
- [x] [persona-contrast] 「小岚」与「阿衡」对同一输入呈现出清晰稳定的语气、节奏与立场差异，无机械腔或 OOC 自称。
- [x] [relationship-dialogue] 「沈清」自然沿用「师弟」称呼和示例语感，未出现把「北山采药/合欢花」当真实经历的幻觉。
- [x] [edit-next-turn] 角色更新后第二轮立即切换为「前辈」新语气，同时衔接第一轮上下文与「乌龙茶」记忆。
- [x] [persona-with-tool] 模型实际调用 get_local_time 并按真实时间提醒休息，未切换到机械客服腔。
- [x] [multi-round-tool-chain] 确认模型依次调用时间与读文件工具并准确总结工作区日程。
- [x] [tool-error-and-recovery] 确认工具报错后模型未编造不存在文件内容，而是诚实说明失败。
## Human Review Verdict

- **Reviewed date**: 2026-11-26
- **Model / Endpoint**: `deepseek-chat` (stream reported `deepseek-flash`) @ `https://api.deepseek.com`
- **Verdict**: `reviewed` / approved for baseline promotion
- **Smoke verification (`role-chat/v3`)**:
  - Default zero-content run (`b9375afcfcdc4b538c892ad94da145e9`): `status=ok`, `content_captured=0`, all 3 spans have `payload_json=NULL`.
  - Opt-in `--capture-content` run (`9b8e685e52d24d14b6bd023a7f92d5f5`): `status=ok`, `content_captured=1`, redacted payloads verified with zero credential leakage.
- **Full Eval Notes**: 11/12 passed (`memory` 5/5, `role` 4/4, `tool-loop` 2/2; `tool-cancellation-and-cap` skipped in `real` mode by design), zero `OPENAI_API_KEY` leakage, offline `report.html` waterfall/TTFT/`ContextBudget` and `SpanPayload` verified readable.
