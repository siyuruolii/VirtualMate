"""提供统一评估子系统的 CLI 入口（prepare、run、grade/regrade、verify-specs、compare、render、promote）。"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .compare import compare_reports
from .grader import grade_directory
from .graders import JudgeConfig
from .prepare import load_tasks_from_path, prepare_suite
from .render import promote_directory, render_directory
from .runner import run_evaluation
from .suites import SUITE_NAMES
from .task_executor import verify_task_specs

_CLI_SUITE_CHOICES: tuple[str, ...] = (*SUITE_NAMES, "capability", "longmemeval")


def _parse_case_ids(raw: str | None) -> list[str] | None:
    """解析逗号分隔的 case_id 过滤列表，未提供时返回 None。"""
    if not raw:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or None


def _build_judge_config_if_needed(
    *,
    judge_mode: str,
    judge_model: str | None,
    judge_base_url: str | None,
) -> JudgeConfig | None:
    """仅在显式开启裁判或指定裁判模型/基址时构造并校验 JudgeConfig。"""
    if judge_mode == "off":
        return None
    if judge_mode == "on" or judge_model is not None or judge_base_url is not None:
        return JudgeConfig.from_env(
            judge_model=judge_model,
            judge_base_url=judge_base_url,
        )
    return None


def _build_parser() -> argparse.ArgumentParser:
    """构建支持 prepare、run、grade、verify-specs、compare、render 与 promote 的参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m virtualmate.evaluation",
        description="VirtualMate unified evaluation harness.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser(
        "prepare",
        help="Stage-1: prepare isolated zero-WAL SQLite snapshots and manifest.",
    )
    prepare_parser.add_argument(
        "--suite",
        choices=_CLI_SUITE_CHOICES,
        default="all",
        help="Evaluation suite to prepare (default: all).",
    )
    prepare_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Prepared snapshot output directory (must be empty unless --resume).",
    )
    prepare_parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="Number of repeated snapshots per case (default: 1).",
    )
    prepare_parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume an interrupted prepare stage in an existing directory.",
    )
    prepare_parser.add_argument(
        "--cases",
        type=str,
        default=None,
        help="Comma-separated subset of case IDs to prepare.",
    )
    prepare_parser.add_argument(
        "--tasks-file",
        type=Path,
        default=None,
        help="Path to TOML/JSON TaskSpec file or directory.",
    )
    prepare_parser.add_argument(
        "--subset",
        type=str,
        default=None,
        help="Optional benchmark subset selector (e.g. dev).",
    )
    prepare_parser.add_argument(
        "--ingest-strategy",
        type=str,
        default=None,
        help="Optional benchmark memory ingest strategy.",
    )
    prepare_parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=None,
        help="Optional local benchmark dataset directory.",
    )

    run_parser = subparsers.add_parser(
        "run", help="Run an evaluation suite against fixture or real model."
    )
    run_parser.add_argument(
        "--suite",
        choices=_CLI_SUITE_CHOICES,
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
    run_parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of concurrent worker threads (default: 1).",
    )
    run_parser.add_argument(
        "--from-prepared",
        type=Path,
        default=None,
        help="Clone initial trial state from a Stage-1 prepared directory or manifest.json.",
    )
    run_parser.add_argument(
        "--judge",
        choices=("auto", "on", "off"),
        default="auto",
        help="LLM rubric judge mode (default: auto).",
    )
    run_parser.add_argument(
        "--judge-model",
        type=str,
        default=None,
        help="Override LLM judge model name.",
    )
    run_parser.add_argument(
        "--judge-base-url",
        type=str,
        default=None,
        help="Override LLM judge base URL (requires EVAL_JUDGE_API_KEY).",
    )
    run_parser.add_argument(
        "--no-grade",
        action="store_true",
        help="Execute trials and capture outcomes without grading.",
    )
    run_parser.add_argument(
        "--tasks-file",
        type=Path,
        default=None,
        help="Path to TOML/JSON TaskSpec file or directory.",
    )
    run_parser.add_argument(
        "--subset",
        type=str,
        default=None,
        help="Optional benchmark subset selector (e.g. dev).",
    )
    run_parser.add_argument(
        "--ingest-strategy",
        type=str,
        default=None,
        help="Optional benchmark memory ingest strategy.",
    )
    run_parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=None,
        help="Optional local benchmark dataset directory.",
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

    grade_parser = subparsers.add_parser(
        "grade",
        aliases=["regrade"],
        help="Stage-3: offline grade/regrade from eval_outcomes.jsonl and eval_traces.jsonl.",
    )
    grade_parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Evaluation run output directory containing eval_outcomes.jsonl.",
    )
    grade_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output directory for regraded artifacts (defaults to --input).",
    )
    grade_parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of concurrent grading worker threads (default: 1).",
    )
    grade_parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume interrupted offline grading checkpoints.",
    )
    grade_parser.add_argument(
        "--judge",
        choices=("auto", "on", "off"),
        default="auto",
        help="LLM rubric judge mode (default: auto).",
    )
    grade_parser.add_argument(
        "--judge-model",
        type=str,
        default=None,
        help="Override LLM judge model name.",
    )
    grade_parser.add_argument(
        "--judge-base-url",
        type=str,
        default=None,
        help="Override LLM judge base URL (requires EVAL_JUDGE_API_KEY).",
    )
    grade_parser.add_argument(
        "--tasks-file",
        type=Path,
        default=None,
        help="Optional TaskSpec TOML/JSON file or directory override.",
    )

    verify_parser = subparsers.add_parser(
        "verify-specs",
        help="Validate TaskSpec TOML files and verify deterministic reference fixtures.",
    )
    verify_parser.add_argument(
        "--tasks-file",
        type=Path,
        default=None,
        help="Path to TaskSpec TOML/JSON file or directory.",
    )
    verify_parser.add_argument(
        "--cases",
        type=str,
        default=None,
        help="Comma-separated subset of task IDs to verify.",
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


def _handle_prepare(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行 prepare 子命令，预构建 Stage-1 快照并输出 manifest 摘要。"""
    case_ids = _parse_case_ids(args.cases)
    try:
        manifest = prepare_suite(
            suite=args.suite,
            output=args.output,
            repeats=args.repeat,
            resume=args.resume,
            case_ids=case_ids,
            tasks_file=args.tasks_file,
            subset=args.subset,
            ingest_strategy=args.ingest_strategy,
            dataset_dir=args.dataset_dir,
        )
    except (ValueError, FileNotFoundError, KeyError) as exc:
        parser.error(str(exc))
    print(
        f"Prepared {len(manifest.snapshots)} snapshot(s) for suite={manifest.suite} in {args.output}",
        flush=True,
    )
    return 0


def _handle_run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行 run 子命令并在完成后自动渲染 summary.md 与 report.html。"""
    case_ids = _parse_case_ids(args.cases)
    extra_kwargs: dict[str, Any] = {}
    try:
        judge_cfg = _build_judge_config_if_needed(
            judge_mode=args.judge,
            judge_model=args.judge_model,
            judge_base_url=args.judge_base_url,
        )
        if args.workers != 1:
            extra_kwargs["workers"] = args.workers
        if args.from_prepared is not None:
            extra_kwargs["from_prepared"] = args.from_prepared
        if args.judge != "auto":
            extra_kwargs["judge_mode"] = args.judge
        if judge_cfg is not None:
            extra_kwargs["judge_config"] = judge_cfg
        if args.no_grade:
            extra_kwargs["no_grade"] = True
        if args.tasks_file is not None:
            extra_kwargs["tasks_file"] = args.tasks_file
        if args.subset is not None:
            extra_kwargs["subset"] = args.subset
        if args.ingest_strategy is not None:
            extra_kwargs["ingest_strategy"] = args.ingest_strategy
        if args.dataset_dir is not None:
            extra_kwargs["dataset_dir"] = args.dataset_dir

        report = run_evaluation(
            suite=args.suite,
            mode=args.mode,
            output=args.output,
            repeats=args.repeat,
            resume=args.resume,
            variant=args.variant,
            case_ids=case_ids,
            capture_content=args.capture_content,
            **extra_kwargs,
        )
        summary_path, html_path = render_directory(args.output)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        parser.error(str(exc))
    print(
        f"Summary: {report.passed_cases}/{report.total_cases} passed, "
        f"{report.failed_cases} failed, {report.skipped_cases} skipped",
        flush=True,
    )
    print(f"Rendered: {summary_path.name}, {html_path.name}", flush=True)
    return 0 if report.failed_cases == 0 else 1


def _handle_grade(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """执行离线 grade/regrade 子命令并自动重新渲染报告。"""
    target_out = args.output if args.output is not None else args.input
    try:
        judge_cfg = _build_judge_config_if_needed(
            judge_mode=args.judge,
            judge_model=args.judge_model,
            judge_base_url=args.judge_base_url,
        )
        report = grade_directory(
            args.input,
            target_out,
            judge_config=judge_cfg,
            judge_mode=args.judge,
            workers=args.workers,
            resume=args.resume,
            tasks_file=args.tasks_file,
        )
        summary_path, html_path = render_directory(target_out)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        parser.error(str(exc))
    print(
        f"Graded: {report.passed_cases}/{report.total_cases} passed, "
        f"{report.failed_cases} failed, ungraded={report.ungraded_cases}",
        flush=True,
    )
    print(f"Rendered: {summary_path.name}, {html_path.name}", flush=True)
    return 0 if report.failed_cases == 0 else 1


def _handle_verify_specs(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> int:
    """执行 verify-specs 子命令，校验 TaskSpec 合法性与正反参考夹具。"""
    case_ids = _parse_case_ids(args.cases)
    tasks_path = args.tasks_file
    if tasks_path is None:
        default_dir = Path(__file__).resolve().parent / "suites" / "capability"
        if default_dir.is_dir() and any(default_dir.glob("*.toml")):
            tasks_path = default_dir
        else:
            parser.error("No capability TaskSpec files found; specify --tasks-file.")
    try:
        tasks = load_tasks_from_path(tasks_path, case_ids=case_ids)
        report = verify_task_specs(tasks)
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))

    for res in report.results:
        status = "OK" if res.valid else "FAIL"
        detail = f" ({'; '.join(res.errors)})" if res.errors else ""
        print(f"[{status}] {res.suite}/{res.task_id}{detail}", flush=True)
    print(
        f"Verified {report.passed_tasks}/{report.total_tasks} task spec(s) "
        f"({report.failed_tasks} failed).",
        flush=True,
    )
    return 0 if report.failed_tasks == 0 else 1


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
    if args.command == "prepare":
        return _handle_prepare(parser, args)
    if args.command == "run":
        return _handle_run(parser, args)
    if args.command in ("grade", "regrade"):
        return _handle_grade(parser, args)
    if args.command == "verify-specs":
        return _handle_verify_specs(parser, args)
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
