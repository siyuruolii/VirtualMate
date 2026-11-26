"""提供本机轨迹数据库排查命令行：支持 inspect 与 export 子命令。"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from virtualmate.agent import TraceStatus

from .export import export_runs_jsonl
from .repository import TraceStore
from .schema import close_traces, connect_traces

_STATUS_CHOICES: tuple[TraceStatus, ...] = ("ok", "error", "cancelled")


def _build_parser() -> argparse.ArgumentParser:
    """构建 inspect 与 export 子命令参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m virtualmate.traces",
        description="Inspect or export local VirtualMate SQLite run traces.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser(
        "inspect", help="Print matching run traces as ASCII-safe JSON."
    )
    inspect_parser.add_argument("--db", type=Path, required=True)
    inspect_parser.add_argument("--status", choices=_STATUS_CHOICES)
    inspect_parser.add_argument("--role-id")
    inspect_parser.add_argument("--limit", type=int, default=20)

    export_parser = subparsers.add_parser(
        "export", help="Export matching run traces to a UTF-8 JSONL file."
    )
    export_parser.add_argument("--db", type=Path, required=True)
    export_parser.add_argument("--output", type=Path, required=True)
    export_parser.add_argument("--status", choices=_STATUS_CHOICES)
    export_parser.add_argument("--role-id")
    export_parser.add_argument("--limit", type=int)

    return parser


def _print_json(payload: object) -> None:
    """以 ensure_ascii=True 输出 JSON 到标准输出，确保在 cp1252 等非 UTF-8 控制台安全打印。"""
    print(json.dumps(payload, ensure_ascii=True, indent=2))


def _run_inspect(args: argparse.Namespace) -> int:
    """执行 inspect 子命令并输出匹配轨迹的摘要与 Span 详情。"""
    db_path: Path = args.db
    if not db_path.exists():
        print(
            json.dumps({"error": "Trace database not found."}, ensure_ascii=True),
            file=sys.stderr,
        )
        return 1
    connection = connect_traces(db_path)
    try:
        store = TraceStore(connection)
        status = cast("TraceStatus | None", args.status)
        runs = store.list_runs(
            status=status,
            role_id=args.role_id,
            limit=args.limit,
        )
        _print_json([trace.model_dump(mode="json") for trace in runs])
    finally:
        close_traces(connection)
    return 0


def _run_export(args: argparse.Namespace) -> int:
    """执行 export 子命令并将匹配轨迹流式写入 UTF-8 JSONL 文件。"""
    db_path: Path = args.db
    if not db_path.exists():
        print(
            json.dumps({"error": "Trace database not found."}, ensure_ascii=True),
            file=sys.stderr,
        )
        return 1
    connection = connect_traces(db_path)
    try:
        store = TraceStore(connection)
        status = cast("TraceStatus | None", args.status)
        count = export_runs_jsonl(
            store,
            args.output,
            status=status,
            role_id=args.role_id,
            limit=args.limit,
        )
        _print_json({"exported": count, "output": str(args.output)})
    finally:
        close_traces(connection)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """解析命令行参数并分派 inspect 或 export 子命令。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "inspect":
        return _run_inspect(args)
    if args.command == "export":
        return _run_export(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
