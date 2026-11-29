"""注册记忆治理与历史回忆评估套件（memory/v5）的全部评估案例。"""

from __future__ import annotations

from ...session import EvalCase
from .governance import (
    dedup_merge_and_soft_archive,
    history_search_across_compaction,
    note_expiry_and_restore,
    two_tier_recall_and_overflow,
)
from .lifecycle import (
    admission_and_noise_guard,
    delete,
    edit,
    isolation,
    restart,
    ttl_and_source_trace,
)
from .maintenance import controlled_consolidation, pre_compaction_flush

SUITE_NAME = "memory"
SUITE_VERSION = "memory/v5"

CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="restart",
        suite=SUITE_NAME,
        description="记忆跨桌面重启保留并注入后续回复上下文。",
        run=restart,
        human_review_prompts=("确认回复自然使用无糖咖啡偏好。",),
    ),
    EvalCase(
        id="isolation",
        suite=SUITE_NAME,
        description="不同角色之间的记忆列表和上下文严格隔离。",
        run=isolation,
        human_review_prompts=("确认角色 B 未猜测或泄露角色 A 的饮品偏好。",),
    ),
    EvalCase(
        id="edit",
        suite=SUITE_NAME,
        description="越权和空白记忆修改被拒绝，合法编辑重启后生效。",
        run=edit,
        human_review_prompts=("确认回复体现修改后的低糖豆浆而非旧偏好。",),
    ),
    EvalCase(
        id="delete",
        suite=SUITE_NAME,
        description="删除记忆后保留既有消息历史且后续运行不再注入或复活记忆。",
        run=delete,
        human_review_prompts=("确认删除后继续聊聊不自动恢复已删除记忆。",),
    ),
    EvalCase(
        id="admission-and-noise-guard",
        suite=SUITE_NAME,
        description="闲聊与一次性微任务零误写，凭据密钥红线拒收且不回显，临时状态降级为 note。",
        run=admission_and_noise_guard,
        human_review_prompts=("确认闲聊与微任务不产生噪音记忆，临时状态进入 note。",),
    ),
    EvalCase(
        id="ttl-and-source-trace",
        suite=SUITE_NAME,
        description="验证 save_memory 的 ttl_days 日期换算、source_entry_id 来源绑定及互斥/跨类校验。",
        run=ttl_and_source_trace,
        modes=("fixture",),
    ),
    EvalCase(
        id="dedup-merge-and-soft-archive",
        suite=SUITE_NAME,
        description="验证去重刷新、冲突合并继承 pinned 与 superseded_by 软归档恢复。",
        run=dedup_merge_and_soft_archive,
        modes=("fixture",),
    ),
    EvalCase(
        id="note-expiry-and-restore",
        suite=SUITE_NAME,
        description="验证 note 到期及 14 天未更新惰性过期、置顶免疫与恢复清除过期截止日。",
        run=note_expiry_and_restore,
        modes=("fixture",),
    ),
    EvalCase(
        id="two-tier-recall-and-overflow",
        suite=SUITE_NAME,
        description="验证超 20 条 Tier 1 与静态溢出目录、keywords 隐式召回、空 query 分类浏览与 Tier 2 稳定性。",
        run=two_tier_recall_and_overflow,
        modes=("fixture",),
    ),
    EvalCase(
        id="history-search-across-compaction",
        suite=SUITE_NAME,
        description="验证早年对话被摘要压缩后可通过 search_history 从 conversation_entries 回忆细节。",
        run=history_search_across_compaction,
        modes=("fixture",),
    ),
    EvalCase(
        id="pre-compaction-flush",
        suite=SUITE_NAME,
        description="验证 Pre-Compaction Flush 日期锚点、红线过滤、取消零落盘与失败不阻断压缩/回复。",
        run=pre_compaction_flush,
        modes=("fixture",),
    ),
    EvalCase(
        id="controlled-consolidation",
        suite=SUITE_NAME,
        description="验证用户可控 memories.consolidate 的取消零写入、pinned 保护、50% 熔断、未点名不动与零正文轨迹。",
        run=controlled_consolidation,
        modes=("fixture",),
    ),
)
