# Evaluation Summary: context (real)

## Run Metadata

- **suite**: `context` (versions: `{"context": "context/v2"}`)
- **mode**: `real`
- **requested_model**: `deepseek-chat`
- **variant**: `compaction-real-v2`
- **git_sha**: `68327a2b3291` (dirty: `True`)
- **repeats**: `1`
- **recorded_at**: `2026-11-28T07:46:12.319018Z`
- **capture_content**: `True`
- **human_review**: `reviewed`
- **trace_records**: `26`

## Suite KPI

| pass_rate | passed / failed / skipped (total) | error_count | cancelled_count | max_requests_count | tool_error_count |
| --- | --- | --- | --- | --- | --- |
| 100.0% | 4 / 0 / 2 (6) | 0 | 0 | 0 | 0 |

## Per-Case Results

| case_id | suite | status | pass_rate | pass@1 | pass@k | pass^1 | pass^k | elapsed_ms (med/min..max/spread) | ttft_ms (med/min..max/spread) | input_tokens (med/min..max/spread) | output_tokens (med/min..max/spread) | peak_ctx_tokens (med/min..max/spread) | traces (tools) | failed_checks |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| tool-pruning-below-watermark | context | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 11842.5 (11842.5..11842.5, spread=0.0) | 1253.3 (1253.3..1253.3, spread=0.0) | 13796 (13796..13796, spread=0) | 163 (163..163, spread=0) | 4702 (4702..4702, spread=0) | 3 (2) | - |
| tool-pruning-watermark-reclaim | context | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 18720.6 (18720.6..18720.6, spread=0.0) | 1380.0 (1380.0..1380.0, spread=0.0) | 59692 (59692..59692, spread=0) | 658 (658..658, spread=0) | 23025 (23025..23025, spread=0) | 4 (4) | - |
| compaction-after-pruning-escalation | context | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 29901.7 (29901.7..29901.7, spread=0.0) | 1122.2 (1122.2..1122.2, spread=0.0) | 37539 (37539..37539, spread=0) | 2090 (2090..2090, spread=0) | 10071 (10071..10071, spread=0) | 7 (4) | - |
| compaction-chained-rolling-and-restart | context | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 61162.6 (61162.6..61162.6, spread=0.0) | 1074.2 (1074.2..1074.2, spread=0.0) | 87049 (87049..87049, spread=0) | 5762 (5762..5762, spread=0) | 9550 (9550..9550, spread=0) | 12 (6) | - |
| compaction-overflow-recovery | context | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| compaction-failure-fallback-and-cancel | context | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |

## Human Review Checklist

- [x] [tool-pruning-below-watermark] 确认低水位场景下模型能准确复述首轮读取的项目代号与第二轮发布窗口。
- [x] [tool-pruning-watermark-reclaim] 确认高水位裁剪后模型仍能保留各批次关键事实（错误码、节点、服务名），且重启后回答一致。
- [x] [compaction-after-pruning-escalation] 确认升级压缩后模型仍保持角色自然口吻且无需重复读文件即可准确回答早期事实。
- [x] [compaction-chained-rolling-and-restart] 确认多次滚动压缩与重启后仍记得第 1 阶段核心基线且不再推荐已否决方案。

## Human Review Verdict

- **Reviewed date**: 2026-11-28
- **Model / Endpoint**: `deepseek-chat` @ `https://api.deepseek.com`
- **Verdict**: `reviewed` / approved for archive and PR shipping (`#34`)
- **Evaluation Notes**:
  - `tool-pruning-below-watermark`: passed (`pruned=0`, `compacted=0`), accurately recalled `星澜-42` and `周五` (`20%`).
  - `tool-pruning-watermark-reclaim`: passed (`pruned=2`), retained `E-7092`, `华东二区`, and `支付网关 / 已恢复` consistently before and after restart.
  - `compaction-after-pruning-escalation`: passed (L1 pruning followed by L2 watermark compaction: `new=12`, `read_file_count=2`, `modified_file_count=1`, `summary_chars=1321`), maintained natural character tone with zero OOC phrases and zero redundant file reads on post-compaction & post-restart turns (`E-8801`, `华北一区`, `9443`, `AUD-2026`).
  - `compaction-chained-rolling-and-restart`: passed across 4 chained rolling compactions (`compacted=19`, `summary_chars=2500`, `trigger=watermark` -> `rolling` -> `inter_round`) plus net-gain fallback handling and restart replay; recalled `星海-DB` / `7788` and rejected `方案甲`（Redis 分布式锁压测死锁超时）without re-proposing it or re-reading archived logs.
  - `compaction-overflow-recovery` & `compaction-failure-fallback-and-cancel`: skipped in `real` mode by design (covered by `context/v2` fixture suite).
  - Security & hygiene: zero `OPENAI_API_KEY` leakage and zero `.sqlite3` files in archived artifacts.
