"""提供 RunTrace 与 UTF-8 JSONL 文件之间的流式导出和导入辅助。"""

from collections.abc import Iterable, Iterator
from pathlib import Path

from virtualmate.agent import RunTrace, TraceStatus

from .repository import TraceStore


def _iter_filtered_runs(
    runs: Iterable[RunTrace],
    *,
    status: TraceStatus | None,
    role_id: str | None,
    limit: int | None,
) -> Iterator[RunTrace]:
    """对内存中的 RunTrace 序列按状态、角色与上限进行流式过滤。"""
    if limit is not None and limit < 0:
        raise ValueError("limit 不能为负数。")
    if limit == 0:
        return
    count = 0
    for trace in runs:
        if status is not None and trace.status != status:
            continue
        if role_id is not None and trace.role_id != role_id:
            continue
        yield trace
        count += 1
        if limit is not None and count >= limit:
            break


def export_runs_jsonl(
    source: TraceStore | Iterable[RunTrace],
    output_path: Path,
    *,
    status: TraceStatus | None = None,
    role_id: str | None = None,
    limit: int | None = None,
) -> int:
    """将运行轨迹流式导出为 UTF-8 编码的 JSONL 文件，返回导出的条数。"""
    if isinstance(source, TraceStore):
        runs: Iterable[RunTrace] = source.iter_runs(
            status=status, role_id=role_id, limit=limit
        )
    else:
        runs = _iter_filtered_runs(source, status=status, role_id=role_id, limit=limit)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with output_path.open("w", encoding="utf-8", newline="\n") as handle:
        for trace in runs:
            handle.write(trace.model_dump_json() + "\n")
            count += 1
    return count


def iter_runs_jsonl(input_path: Path) -> Iterator[RunTrace]:
    """按行流式读取 UTF-8 JSONL 文件并严格校验还原为 RunTrace。"""
    with input_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            yield RunTrace.model_validate_json(stripped)


def import_runs_jsonl(store: TraceStore, input_path: Path) -> int:
    """将 UTF-8 JSONL 文件中的运行轨迹流式导入 TraceStore，返回导入的条数。"""
    count = 0
    for trace in iter_runs_jsonl(input_path):
        store.record(trace)
        count += 1
    return count
