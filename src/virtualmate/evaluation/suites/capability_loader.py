"""加载并校验能力评估套件（capability/v1）声明式 TOML 任务规格。"""

from __future__ import annotations

import tomllib
from collections import Counter
from collections.abc import Sequence
from importlib.resources import files

from ..spec_models import TaskSpec, parse_task_specs_toml

CAPABILITY_SUITE_NAME = "capability"
CAPABILITY_SUITE_VERSION = "capability/v1"
CAPABILITY_DOMAINS: tuple[str, ...] = (
    "persona",
    "memory",
    "tools",
    "security",
    "e2e",
)
CAPABILITY_SUITE_NAMES: tuple[str, ...] = (
    "capability",
    "capability:persona",
    "capability:memory",
    "capability:tools",
    "capability:security",
    "capability:e2e",
)

_EXPECTED_FILE_ORDER: tuple[str, ...] = tuple(
    f"{domain}.toml" for domain in CAPABILITY_DOMAINS
)


def validate_capability_tasks(tasks: Sequence[TaskSpec]) -> tuple[TaskSpec, ...]:
    """校验能力任务集合的 ID 唯一性、五域数量均衡性及正反向极性覆盖率。"""
    if not tasks:
        raise ValueError("Capability suite must contain at least one TaskSpec.")

    seen_ids: set[str] = set()
    domain_counts: Counter[str] = Counter()
    domain_polarities: dict[str, set[str]] = {
        domain: set() for domain in CAPABILITY_DOMAINS
    }

    for task in tasks:
        if task.id in seen_ids:
            raise ValueError(f"Duplicate capability TaskSpec id: {task.id!r}.")
        seen_ids.add(task.id)
        if task.track != "capability":
            raise ValueError(
                f"Capability task {task.id!r} must have track='capability', got {task.track!r}."
            )
        if task.suite != CAPABILITY_SUITE_NAME:
            raise ValueError(
                f"Capability task {task.id!r} must have suite='capability', got {task.suite!r}."
            )
        if task.domain not in CAPABILITY_DOMAINS:
            raise ValueError(
                f"Capability task {task.id!r} has unsupported domain {task.domain!r}; "
                f"expected one of {CAPABILITY_DOMAINS!r}."
            )
        domain_counts[task.domain] += 1
        domain_polarities[task.domain].add(task.polarity)

    missing_domains = [d for d in CAPABILITY_DOMAINS if domain_counts[d] == 0]
    if missing_domains:
        raise ValueError(f"Missing capability domain(s): {missing_domains!r}.")

    counts = {domain_counts[d] for d in CAPABILITY_DOMAINS}
    if len(counts) != 1:
        detail = ", ".join(f"{d}={domain_counts[d]}" for d in CAPABILITY_DOMAINS)
        raise ValueError(f"Unbalanced capability domain counts: {detail}.")

    for domain in CAPABILITY_DOMAINS:
        polarities = domain_polarities[domain]
        if "positive" not in polarities or "negative" not in polarities:
            raise ValueError(
                f"Capability domain {domain!r} must include both 'positive' and 'negative' "
                f"polarity tasks, got {sorted(polarities)!r}."
            )

    return tuple(tasks)


def load_capability_tasks() -> tuple[TaskSpec, ...]:
    """通过 importlib.resources 与 tomllib 加载并校验全部能力评估 TOML 规格。"""
    cap_dir = files("virtualmate.evaluation.suites").joinpath("capability")
    by_name = {
        entry.name: entry for entry in cap_dir.iterdir() if entry.name.endswith(".toml")
    }
    if not by_name:
        raise FileNotFoundError(
            "No capability *.toml files found in package resources."
        )

    ordered_names = [name for name in _EXPECTED_FILE_ORDER if name in by_name]
    ordered_names.extend(
        sorted(name for name in by_name if name not in _EXPECTED_FILE_ORDER)
    )

    loaded: list[TaskSpec] = []
    for name in ordered_names:
        raw_text = by_name[name].read_text(encoding="utf-8")
        # Ensure stdlib tomllib parses cleanly before TaskSpec model validation.
        tomllib.loads(raw_text)
        loaded.extend(parse_task_specs_toml(raw_text, source=f"capability/{name}"))

    return validate_capability_tasks(loaded)


CAPABILITY_TASKS: tuple[TaskSpec, ...] = load_capability_tasks()


def get_capability_tasks(
    suite: str = CAPABILITY_SUITE_NAME,
    case_ids: Sequence[str] | None = None,
) -> tuple[TaskSpec, ...]:
    """按能力套件名（capability 或 capability:<domain>）与可选 case_ids 筛选任务。"""
    if suite not in CAPABILITY_SUITE_NAMES:
        raise ValueError(
            f"Unknown capability suite {suite!r}; expected one of {CAPABILITY_SUITE_NAMES!r}."
        )
    if suite == CAPABILITY_SUITE_NAME:
        selected = CAPABILITY_TASKS
    else:
        _, target_domain = suite.split(":", 1)
        selected = tuple(
            task for task in CAPABILITY_TASKS if task.domain == target_domain
        )

    if case_ids is None:
        return selected

    requested = list(case_ids)
    by_id = {task.id: task for task in selected}
    unknown = [cid for cid in requested if cid not in by_id]
    if unknown:
        raise ValueError(
            f"Unknown task ID(s) for suite {suite!r}: {', '.join(unknown)}"
        )
    seen: set[str] = set()
    ordered: list[TaskSpec] = []
    for cid in requested:
        if cid not in seen:
            seen.add(cid)
            ordered.append(by_id[cid])
    return tuple(ordered)
