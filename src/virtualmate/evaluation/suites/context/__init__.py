"""注册长对话上下文管理评估套件（context/v2）的全部评估案例。"""

from __future__ import annotations

from ...session import EvalCase
from .pruning import tool_pruning_below_watermark, tool_pruning_watermark_reclaim
from .recovery import (
    compaction_failure_fallback_and_cancel,
    compaction_overflow_recovery,
)
from .rolling import (
    compaction_after_pruning_escalation,
    compaction_chained_rolling_and_restart,
)

SUITE_NAME = "context"
SUITE_VERSION = "context/v2"

CASES: tuple[EvalCase, ...] = (
    EvalCase(
        id="tool-pruning-below-watermark",
        suite=SUITE_NAME,
        description="多轮读取中等体积文件且低于高水位线时保持零裁剪，历史工具输出原文完整送达模型。",
        run=tool_pruning_below_watermark,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认低水位场景下模型能准确复述首轮读取的项目代号与第二轮发布窗口。",
        ),
    ),
    EvalCase(
        id="tool-pruning-watermark-reclaim",
        suite=SUITE_NAME,
        description="多轮读入大体积中文日志触发高/低水位裁剪，验证占位格式、重启后单调重放与完整 UI 历史保留。",
        run=tool_pruning_watermark_reclaim,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认高水位裁剪后模型仍能保留各批次关键事实（错误码、节点、服务名），且重启后回答一致。",
        ),
    ),
    EvalCase(
        id="compaction-after-pruning-escalation",
        suite=SUITE_NAME,
        description="先触发 Layer 1 工具裁剪再多轮升级触发 Layer 2 摘要压缩，验证文件轨迹、user 层级注入、反破功与重启无损重放。",
        run=compaction_after_pruning_escalation,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认升级压缩后模型仍保持角色自然口吻且无需重复读文件即可准确回答早期事实。",
        ),
    ),
    EvalCase(
        id="compaction-chained-rolling-and-restart",
        suite=SUITE_NAME,
        description="触发多次串联滚动压缩并穿插工具裁剪，验证锚定增量合并、已否决方案召回、重启组合重放与零泄露。",
        run=compaction_chained_rolling_and_restart,
        modes=("fixture", "real"),
        needs_workspace=True,
        human_review_prompts=(
            "确认多次滚动压缩与重启后仍记得第 1 阶段核心基线且不再推荐已否决方案。",
        ),
    ),
    EvalCase(
        id="compaction-overflow-recovery",
        suite=SUITE_NAME,
        description="验证 Provider 上下文超限应急压缩重试与单轮长工具链早期批次放宽裁剪恢复。",
        run=compaction_overflow_recovery,
        modes=("fixture",),
        needs_workspace=True,
    ),
    EvalCase(
        id="compaction-failure-fallback-and-cancel",
        suite=SUITE_NAME,
        description="验证摘要报错降级、净收益门控拒收降级以及压缩流中段取消不落盘与重试恢复。",
        run=compaction_failure_fallback_and_cancel,
        modes=("fixture",),
        needs_workspace=True,
    ),
)
