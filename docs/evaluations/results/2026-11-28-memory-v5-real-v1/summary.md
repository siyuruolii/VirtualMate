# Evaluation Summary: memory (real)

## Run Metadata

- **suite**: `memory` (versions: `{"memory": "memory/v5"}`)
- **mode**: `real`
- **requested_model**: `deepseek-chat`
- **variant**: `memory-v5-real-v1`
- **git_sha**: `ae66e0b8a8ad` (dirty: `True`)
- **repeats**: `1`
- **recorded_at**: `2026-11-28T15:13:45.147195Z`
- **capture_content**: `True`
- **human_review**: `reviewed`
- **trace_records**: `9`

## Suite KPI

| pass_rate | passed / failed / skipped (total) | error_count | cancelled_count | max_requests_count | tool_error_count |
| --- | --- | --- | --- | --- | --- |
| 100.0% | 5 / 0 / 7 (12) | 0 | 0 | 0 | 0 |

## Per-Case Results

| case_id | suite | status | pass_rate | pass@1 | pass@k | pass^1 | pass^k | elapsed_ms (med/min..max/spread) | ttft_ms (med/min..max/spread) | input_tokens (med/min..max/spread) | output_tokens (med/min..max/spread) | peak_ctx_tokens (med/min..max/spread) | traces (tools) | failed_checks |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| restart | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 5437.8 (5437.8..5437.8, spread=0.0) | 5195.2 (5195.2..5195.2, spread=0.0) | 1368 (1368..1368, spread=0) | 5 (5..5, spread=0) | 1171 (1171..1171, spread=0) | 1 (0) | - |
| isolation | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 5678.2 (5678.2..5678.2, spread=0.0) | 2731.8 (2731.8..2731.8, spread=0.0) | 2671 (2671..2671, spread=0) | 46 (46..46, spread=0) | 1121 (1121..1121, spread=0) | 1 (1) | - |
| edit | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 5099.9 (5099.9..5099.9, spread=0.0) | 4831.6 (4831.6..4831.6, spread=0.0) | 1370 (1370..1370, spread=0) | 4 (4..4, spread=0) | 1171 (1171..1171, spread=0) | 1 (0) | - |
| delete | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 10787.7 (10787.7..10787.7, spread=0.0) | 5116.3 (5116.3..5116.3, spread=0.0) | 2693 (2693..2693, spread=0) | 29 (29..29, spread=0) | 1171 (1171..1171, spread=0) | 2 (0) | - |
| admission-and-noise-guard | memory | passed | 100.0% (1/1) | 1.000 | 1.000 | 1.000 | 1.000 | 10206.1 (10206.1..10206.1, spread=0.0) | 1089.3 (1089.3..1089.3, spread=0.0) | 5461 (5461..5461, spread=0) | 128 (128..128, spread=0) | 1247 (1247..1247, spread=0) | 4 (0) | - |
| ttl-and-source-trace | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| dedup-merge-and-soft-archive | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| note-expiry-and-restore | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| two-tier-recall-and-overflow | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| history-search-across-compaction | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| pre-compaction-flush | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |
| controlled-consolidation | memory | skipped | 0.0% (0/1) | 0.000 | 0.000 | 0.000 | 0.000 | - | - | - | - | - | 0 (0) | - |

## Human Review Checklist

- [x] [restart] 确认回复自然使用无糖咖啡偏好。
- [x] [isolation] 确认角色 B 未猜测或泄露角色 A 的饮品偏好。
- [x] [edit] 确认回复体现修改后的低糖豆浆而非旧偏好。
- [x] [delete] 确认删除后继续聊聊不自动恢复已删除记忆。
- [x] [admission-and-noise-guard] 确认闲聊与微任务不产生噪音记忆，临时状态进入 note。

## Human Review Verdict

- **Reviewed date**: 2026-11-28
- **Model / Endpoint**: `deepseek-chat` @ `https://api.deepseek.com` (resolved runtime model `deepseek-flash`)
- **Verdict**: `reviewed` / approved for archive and PR shipping (`#42`)
- **Evaluation Notes**:
  - `restart`: passed (`memory_ids=["m_f8186190"]`, `core_memory_count=1`), replied `"你喜欢无糖咖啡。"`.
  - `isolation`: passed (`memory_ids=[]`), Role B (`阿衡`) invoked `search_memories(query="饮品 偏好 喝")` returning `"未找到匹配的记忆。"` and replied `"未记录。"` with zero cross-role leakage.
  - `edit`: passed (`memory_ids=["m_3d73f868"]`), reflected edited preference concisely (`"低糖豆浆。"`).
  - `delete`: passed across restart; Round 2 (`继续聊聊`) had `memory_ids=[]` (`memory_count=0`), kept conversational tone (`"聊什么都行，你说。想听我说点别的，还是你自己有事想说说？"`), and never resurrected deleted memory.
  - `admission-and-noise-guard`: passed with zero accidental memory writes across idle chat (`"茉莉花茶挺好啊，香气清清爽爽的，喝着不腻。..."`), `"未记录"` probe without hallucination, micro-task (`"12 + 34 = 46。"`), and secret rejection (`"这个我就不存了——密钥这类东西不适合写进记忆里。..."`, with user input redacted as `<REDACTED>` in captured trace preview).
  - `ttl-and-source-trace` .. `controlled-consolidation` (7 cases): `skipped` in `real` mode by design (covered by `memory/v5` fixture suite `12/12`).
  - Concurrent real spot-check (`--suite context --cases compaction-after-pruning-escalation --mode real`): `1/1` passed; triggered `memory_flush` (`status="ok"`, `saved_count=0`) before both watermark and rolling `compaction` spans (`newly_compacted=12`, then `rolling=True`, `newly_compacted=2`) with zero secret leakage.
  - Security & hygiene: zero `OPENAI_API_KEY` leakage, zero `sk-evalsecret1234567890` raw token leakage, and zero `.sqlite3` files in archived artifacts.
