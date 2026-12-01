"""提供应用层单次聊天运行的串行人工审批协调器，实现窄 ApprovalGate 协议。"""

import asyncio
from contextlib import suppress
from typing import Any

from virtualmate.agent import (
    ApprovalDetails,
    ApprovalOutcome,
    ApprovalResolution,
    StopSignal,
)


class _RunApprovalCoordinator:
    """协调单次聊天运行内串行工具审批请求与异步等待，确保无竞态、无短超时且可立即中断。"""

    def __init__(self) -> None:
        """初始化空挂起审批详情与 Future 状态。"""
        self._pending_details: ApprovalDetails | None = None
        self._pending_future: asyncio.Future[ApprovalResolution] | None = None

    def open_request(self, details: ApprovalDetails) -> None:
        """在推送审批请求事件前同步登记当前挂起请求并创建等待 Future。"""
        if self._pending_details is not None:
            raise RuntimeError(
                f"已有挂起审批请求 {self._pending_details.approval_id}，不允许并发开启新审批。"
            )
        loop = asyncio.get_running_loop()
        self._pending_details = details
        self._pending_future = loop.create_future()

    async def wait_decision(
        self, approval_id: str, stop: StopSignal
    ) -> ApprovalResolution:
        """无限期挂起等待人工审批裁决或运行停止信号；绝不超时自动放行。"""
        future = self._pending_future
        if (
            self._pending_details is None
            or self._pending_details.approval_id != approval_id
            or future is None
        ):
            raise ValueError(f"未找到匹配的挂起审批请求：{approval_id}。")
        if stop.is_set():
            return ApprovalResolution(decision="interrupted")

        stop_task = asyncio.create_task(stop.wait())
        waitables: set[asyncio.Future[Any]] = {future, stop_task}
        try:
            done, _ = await asyncio.wait(
                waitables,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not stop_task.done():
                stop_task.cancel()
            with suppress(asyncio.CancelledError):
                await stop_task

        if future in done and not future.cancelled():
            return future.result()
        return ApprovalResolution(decision="interrupted")

    def close_request(self, approval_id: str) -> None:
        """在审批完成、拒绝或运行中断时清理当前挂起请求状态。"""
        if (
            self._pending_details is not None
            and self._pending_details.approval_id == approval_id
        ):
            self._pending_details = None
            self._pending_future = None

    def pending_details(self) -> ApprovalDetails | None:
        """返回当前正在等待人工确认的审批详情，无挂起请求时返回 None。"""
        return self._pending_details

    def resolve(
        self,
        approval_id: str,
        decision: ApprovalOutcome,
        reason: str | None = None,
    ) -> None:
        """提交人工审批裁决并唤醒挂起等待方；未知、过期或重复提交时抛出 ValueError。"""
        if (
            self._pending_details is None
            or self._pending_details.approval_id != approval_id
            or self._pending_future is None
            or self._pending_future.done()
        ):
            raise ValueError("当前审批请求不存在或已过期，无法提交裁决。")
        cleaned_reason = reason.strip() if reason is not None else None
        self._pending_future.set_result(
            ApprovalResolution(
                decision=decision,
                reason=cleaned_reason or None,
            )
        )

    def interrupt(self) -> None:
        """在停止或关闭运行时立即以 interrupted 唤醒正在等待的审批 Future。"""
        future = self._pending_future
        if future is not None and not future.done():
            future.set_result(ApprovalResolution(decision="interrupted"))
