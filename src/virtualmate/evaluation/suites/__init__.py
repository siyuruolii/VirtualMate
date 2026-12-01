"""注册评估套件版本与案例列表，提供按套件名称和案例 ID 筛选的公开入口。"""

from __future__ import annotations

from collections.abc import Sequence

from ..session import EvalCase
from . import context, memory, role, tool_loop, tools

SUITE_NAMES: tuple[str, ...] = (
    "memory",
    "role",
    "tool-loop",
    "context",
    "tools",
    "all",
)

SUITE_VERSIONS: dict[str, str] = {
    memory.SUITE_NAME: memory.SUITE_VERSION,
    role.SUITE_NAME: role.SUITE_VERSION,
    tool_loop.SUITE_NAME: tool_loop.SUITE_VERSION,
    context.SUITE_NAME: context.SUITE_VERSION,
    tools.SUITE_NAME: tools.SUITE_VERSION,
}

_SUITE_MAP: dict[str, tuple[EvalCase, ...]] = {
    memory.SUITE_NAME: memory.CASES,
    role.SUITE_NAME: role.CASES,
    tool_loop.SUITE_NAME: tool_loop.CASES,
    context.SUITE_NAME: context.CASES,
    tools.SUITE_NAME: tools.CASES,
}


def get_cases(
    suite: str, case_ids: Sequence[str] | None = None
) -> tuple[EvalCase, ...]:
    """按套件名和可选 case_id 子集解析待执行的 EvalCase 元组。"""
    if suite == "all":
        selected = (
            *memory.CASES,
            *role.CASES,
            *tool_loop.CASES,
            *context.CASES,
            *tools.CASES,
        )
    elif suite in _SUITE_MAP:
        selected = _SUITE_MAP[suite]
    else:
        raise ValueError(f"Unknown suite {suite!r}; expected one of {SUITE_NAMES!r}.")

    if case_ids is None:
        return selected

    requested = list(case_ids)
    by_id = {case.id: case for case in selected}
    unknown = [case_id for case_id in requested if case_id not in by_id]
    if unknown:
        raise ValueError(
            f"Unknown case ID(s) for suite {suite!r}: {', '.join(unknown)}"
        )
    seen: set[str] = set()
    ordered: list[EvalCase] = []
    for case_id in requested:
        if case_id not in seen:
            seen.add(case_id)
            ordered.append(by_id[case_id])
    return tuple(ordered)
