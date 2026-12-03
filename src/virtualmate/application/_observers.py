"""统一封装主轨迹观察者与额外订阅者的隔离扇出及时间戳/警告辅助函数。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from virtualmate.agent import (
    AgentEvent,
    CompactionRecorded,
    ContextBudget,
    ContextPrepared,
    ErrorType,
    MemoryConsolidationRecorded,
    MemoryFlushRecorded,
    PersistenceRecorded,
    RunObserver,
    RunStatus,
    RunTrace,
    StopReason,
    SubagentRecorded,
    TraceObserver,
)

_UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _utc_now_iso() -> str:
    """返回当前 UTC 时间的固定宽度 ISO-8601 字符串。"""
    return datetime.now(UTC).strftime(_UTC_TIMESTAMP_FORMAT)


def _advance_utc_iso(started_at: str, elapsed_ms: float) -> str:
    """按起点时间与非负耗时推算结束时间戳，保证结束时间不早于起点。"""
    start_dt = datetime.strptime(started_at, _UTC_TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    return (start_dt + timedelta(milliseconds=max(0.0, elapsed_ms))).strftime(
        _UTC_TIMESTAMP_FORMAT
    )


def _merge_warnings(*warnings: str | None) -> str | None:
    """按顺序合并多个非空非致命警告，去重保序并在全为空时返回 None。"""
    parts: list[str] = []
    for warning in warnings:
        if warning and warning not in parts:
            parts.append(warning)
    return "".join(parts) if parts else None


class _RunObserverHub:
    """将运行期各类边界事实与 AgentEvent 先交付主轨迹观察者，再隔离转发给额外订阅者。"""

    def __init__(self, primary: TraceObserver, extras: tuple[RunObserver, ...]) -> None:
        """绑定主轨迹观察者与隔离的额外运行订阅者元组。"""
        self.primary = primary
        self.extras = extras

    def _notify_extras(self, dispatch: Callable[[RunObserver], None]) -> None:
        """依次调用额外订阅者并隔离其内部异常，防止干扰主链路或落盘。"""
        for observer in self.extras:
            try:
                dispatch(observer)
            except Exception:
                pass

    def on_context(self, fact: ContextPrepared) -> None:
        """转发上下文组装边界事实。"""
        self.primary.on_context(fact)
        self._notify_extras(lambda obs: obs.on_context(fact))

    def on_compaction(self, fact: CompactionRecorded) -> None:
        """转发摘要压缩边界事实。"""
        self.primary.on_compaction(fact)
        self._notify_extras(lambda obs: obs.on_compaction(fact))

    def on_event(self, event: AgentEvent) -> None:
        """转发标准 AgentEvent。"""
        self.primary.on_event(event)
        self._notify_extras(lambda obs: obs.on_event(event))

    def on_persistence(self, fact: PersistenceRecorded) -> None:
        """转发持久化边界事实。"""
        self.primary.on_persistence(fact)
        self._notify_extras(lambda obs: obs.on_persistence(fact))

    def on_memory_flush(self, fact: MemoryFlushRecorded) -> None:
        """转发记忆冲刷边界事实。"""
        self.primary.on_memory_flush(fact)
        self._notify_extras(lambda obs: obs.on_memory_flush(fact))

    def on_memory_consolidation(self, fact: MemoryConsolidationRecorded) -> None:
        """转发记忆整理边界事实。"""
        self.primary.on_memory_consolidation(fact)
        self._notify_extras(lambda obs: obs.on_memory_consolidation(fact))

    def on_subagent(self, fact: SubagentRecorded) -> None:
        """转发只读子代理嵌套执行边界事实。"""
        self.primary.on_subagent(fact)
        self._notify_extras(lambda obs: obs.on_subagent(fact))

    def rebase_context_budget(
        self, budget: ContextBudget, base_token_units: int = 0
    ) -> None:
        """同步重置主轨迹观察者的上下文预算基线。"""
        self.primary.rebase_context_budget(budget, base_token_units)

    def finalize(
        self,
        status: RunStatus,
        *,
        stop_reason: StopReason | None = None,
        error_type: ErrorType | None = None,
    ) -> RunTrace:
        """闭合主轨迹观察者并返回完整 RunTrace。"""
        return self.primary.finalize(
            status, stop_reason=stop_reason, error_type=error_type
        )
