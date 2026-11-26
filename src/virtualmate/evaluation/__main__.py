"""提供统一评估子系统的 CLI 入口（run、compare、render、promote 子命令）。"""

from __future__ import annotations

import argparse
from pathlib import Path

from .compare import compare_reports
from .render import promote_directory, render_directory
from .runner import run_evaluation
from .suites import SUITE_NAMES


def _build_parser() -> argparse.ArgumentParser:
    """构建支持 run、compare、render 与 promote 子命令的参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m virtualmate.evaluation",
        description="VirtualMate unified evaluation harness.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser(
        "run", help="Run an evaluation suite against fixture or real model."
    )
    run_parser.add_argument(
        "--suite",
        choices=SUITE_NAMES,
        default="all",
        help="Evaluation suite to run (default: all).",
    )
    run_parser.add_argument(
        "--mode",
        choices=("fixture", "real"),
        required=True,
        help="Model execution mode.",
    )
    run_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Evidence output directory (must be empty unless --resume).",
    )
    run_parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="Number of repeated trials per case (default: 1).",
    )
    run_parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume an interrupted evaluation run in an existing output directory.",
    )
    run_parser.add_argument(
        "--variant",
        type=str,
        default=None,
        help="Optional variant label (defaults to git_sha[-dirty]).",
    )
    run_parser.add_argument(
        "--cases",
        type=str,
        default=None,
        help="Comma-separated subset of case IDs to execute.",
    )
    capture_group = run_parser.add_mutually_exclusive_group()
    capture_group.add_argument(
        "--capture-content",
        dest="capture_content",
        action="store_true",
        default=True,
        help="Enable redacted trace payload capture (default).",
    )
    capture_group.add_argument(
        "--metadata-only",
        dest="capture_content",
        action="store_false",
        help="Disable trace payload capture and enforce metadata-only storage.",
    )

    render_parser = subparsers.add_parser(
        "render", help="Render summary.md and report.html from an evaluation directory."
    )
    render_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Evaluation output directory containing report.json and eval_traces.jsonl.",
    )

    compare_parser = subparsers.add_parser(
        "compare", help="Compare before/after evaluation directories and emit diffs."
    )
    compare_parser.add_argument(
        "--before",
        type=Path,
        required=True,
        help="Baseline evaluation output directory.",
    )
    compare_parser.add_argument(
        "--after",
        type=Path,
        required=True,
        help="Candidate evaluation output directory.",
    )
    compare_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output directory for diff.json, diff.md, and diff.html.",
    )
    compare_parser.add_argument(
        "--decision-tsv",
        type=Path,
        default=None,
        help="Optional ry-eval decision.tsv ledger path to append.",
    )
    compare_parser.add_argument(
        "--hypothesis",
        type=str,
        default="",
        help="Optional experiment hypothesis for decision.tsv.",
    )
    compare_parser.add_argument(
        "--change",
        type=str,
        default="",
        help="Optional change summary for decision.tsv.",
    )
    compare_parser.add_argument(
        "--verdict",
        type=str,
        default="",
        help="Optional verdict override for decision.tsv (e.g. kept, reverted).",
    )
    compare_parser.add_argument(
        "--note",
        type=str,
        default="",
        help="Optional note for decision.tsv.",
    )

    promote_parser = subparsers.add_parser(
        "promote",
        help="Archive portable report artifacts to a clean destination without .sqlite3 files.",
    )
    promote_parser.add_argument(
        "--from",
        dest="source",
        type=Path,
        required=True,
        help="Source evaluation output directory.",
    )
    promote_parser.add_argument(
        "--to",
        dest="destination",
        type=Path,
        required=True,
        help="Empty or new archive destination directory.",
    )
    return parser


def _handle_run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行 run 子命令并在完成后自动渲染 summary.md 与 report.html。"""
    case_ids = (
        [item.strip() for item in args.cases.split(",") if item.strip()]
        if args.cases
        else None
    )
    try:
        report = run_evaluation(
            suite=args.suite,
            mode=args.mode,
            output=args.output,
            repeats=args.repeat,
            resume=args.resume,
            variant=args.variant,
            case_ids=case_ids,
            capture_content=args.capture_content,
        )
        summary_path, html_path = render_directory(args.output)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))
    print(
        f"Summary: {report.passed_cases}/{report.total_cases} passed, "
        f"{report.failed_cases} failed, {report.skipped_cases} skipped",
        flush=True,
    )
    print(f"Rendered: {summary_path.name}, {html_path.name}", flush=True)
    return 0 if report.failed_cases == 0 else 1


def _handle_render(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行 render 子命令，重新生成 summary.md 与 report.html。"""
    try:
        summary_path, html_path = render_directory(args.input)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))
    print(f"Rendered: {summary_path}, {html_path}", flush=True)
    return 0


def _handle_compare(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行 compare 子命令，输出成对对比报告并可选追加 decision.tsv。"""
    try:
        diff = compare_reports(
            args.before,
            args.after,
            args.output,
            decision_tsv=args.decision_tsv,
            hypothesis=args.hypothesis,
            change=args.change,
            verdict=args.verdict,
            note=args.note,
        )
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))
    print(
        f"Diff: improved={diff.improved_count}, regressed={diff.regressed_count}, "
        f"unchanged={diff.unchanged_count}, added={diff.added_count}, removed={diff.removed_count}",
        flush=True,
    )
    return 0


def _handle_promote(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行 promote 子命令，复制便携评估文件并确保零 SQLite 归档。"""
    try:
        copied = promote_directory(args.source, args.destination)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        parser.error(str(exc))
    names = ", ".join(path.name for path in copied)
    print(f"Promoted {len(copied)} files ({names}) to {args.destination}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    """解析命令行参数、分派子命令并返回 cp1252 安全的汇总退出码。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        return _handle_run(parser, args)
    if args.command == "render":
        return _handle_render(parser, args)
    if args.command == "compare":
        return _handle_compare(parser, args)
    if args.command == "promote":
        return _handle_promote(parser, args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
