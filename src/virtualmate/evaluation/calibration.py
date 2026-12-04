"""实现纯标准库的人机盲评校准引擎，计算 Cohen's κ、混淆矩阵、危险假阳性率与分歧排序。"""

from __future__ import annotations

import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from .models import (
    CalibrationDisagreement,
    CalibrationReport,
    CaseSummary,
    DimensionCalibration,
    EvalReport,
    GraderResult,
    GraderVerdict,
    HumanAnnotationItem,
    HumanReviewFile,
    TrialResult,
)

VERDICT_LABELS: tuple[GraderVerdict, ...] = ("pass", "partial", "fail", "unknown")
ORDINAL_VERDICTS: tuple[GraderVerdict, ...] = ("fail", "partial", "pass")
_VERDICT_SCORE_MAP: dict[GraderVerdict, float] = {
    "pass": 1.0,
    "partial": 0.5,
    "fail": 0.0,
}

type DisagreementCategory = Literal[
    "dangerous_fp",
    "false_fail",
    "partial_mismatch",
    "unknown_mismatch",
]


@dataclass(frozen=True)
class _AlignedSample:
    """内部对齐样本，封装单个总体试验或单维度的人工与裁判裁决、分数与说明。"""

    case_id: str
    repeat_index: int
    dimension: str | None
    human_verdict: GraderVerdict
    judge_verdict: GraderVerdict
    human_score: float | None
    judge_score: float | None
    human_notes: str | None
    judge_reason: str | None


@dataclass(frozen=True)
class _MetricSummary:
    """内部统计聚合结构，存放混淆矩阵、Kappa、精确率/召回率/F1 与偏差指标。"""

    sample_count: int
    exact_agreement: float | None
    cohen_kappa: float | None
    linear_weighted_kappa: float | None
    failure_precision: float | None
    failure_recall: float | None
    failure_f1: float | None
    dangerous_fp_count: int
    dangerous_fp_rate: float | None
    judge_unknown_count: int
    human_unknown_count: int
    judge_unknown_rate: float | None
    human_unknown_rate: float | None
    mean_human_score: float | None
    mean_judge_score: float | None
    mean_bias: float | None
    confusion_matrix: dict[str, dict[str, int]]


def _atomic_write_text(path: Path, content: str) -> None:
    """使用纯标准库原子写入同目录临时文件并替换目标文件（零 SQLite 依赖）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid4().hex[:8]}.tmp"
    )
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _md_cell(value: object) -> str:
    """将文本格式化为单行且转义竖线的 Markdown 表格单元格内容。"""
    text = str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|").strip() or "-"


def _empty_confusion_matrix() -> dict[str, dict[str, int]]:
    """构造覆盖 pass/partial/fail/unknown 的 4x4 零初始化混淆矩阵。"""
    return {
        human_lbl: {judge_lbl: 0 for judge_lbl in VERDICT_LABELS}
        for human_lbl in VERDICT_LABELS
    }


def _compute_unweighted_kappa(
    pairs: Sequence[tuple[GraderVerdict, GraderVerdict]],
    labels: Sequence[GraderVerdict] = ORDINAL_VERDICTS,
) -> float | None:
    """计算已知非 unknown 配对上的未加权 Cohen's κ。"""
    total = len(pairs)
    if total == 0:
        return None
    counts: dict[tuple[GraderVerdict, GraderVerdict], int] = {}
    row_sums: dict[GraderVerdict, int] = {lbl: 0 for lbl in labels}
    col_sums: dict[GraderVerdict, int] = {lbl: 0 for lbl in labels}
    agree = 0
    for h_verdict, j_verdict in pairs:
        counts[(h_verdict, j_verdict)] = counts.get((h_verdict, j_verdict), 0) + 1
        if h_verdict in row_sums:
            row_sums[h_verdict] += 1
        if j_verdict in col_sums:
            col_sums[j_verdict] += 1
        if h_verdict == j_verdict:
            agree += 1
    p_o = agree / total
    p_e = sum(row_sums[lbl] * col_sums[lbl] for lbl in labels) / (total * total)
    denom = 1.0 - p_e
    if abs(denom) < 1e-12:
        return 1.0 if abs(1.0 - p_o) < 1e-12 else 0.0
    return (p_o - p_e) / denom


def _compute_linear_weighted_kappa(
    pairs: Sequence[tuple[GraderVerdict, GraderVerdict]],
    labels: Sequence[GraderVerdict] = ORDINAL_VERDICTS,
) -> float | None:
    """在有序尺度 (fail < partial < pass) 上计算线性加权 Cohen's κ。"""
    total = len(pairs)
    if total == 0:
        return None
    k_len = len(labels)
    if k_len < 2:
        return None
    idx_map = {lbl: idx for idx, lbl in enumerate(labels)}
    counts = [[0 for _ in range(k_len)] for _ in range(k_len)]
    row_sums = [0 for _ in range(k_len)]
    col_sums = [0 for _ in range(k_len)]
    for h_verdict, j_verdict in pairs:
        if h_verdict not in idx_map or j_verdict not in idx_map:
            continue
        r_idx = idx_map[h_verdict]
        c_idx = idx_map[j_verdict]
        counts[r_idx][c_idx] += 1
        row_sums[r_idx] += 1
        col_sums[c_idx] += 1

    max_dist = float(k_len - 1)
    obs_weighted = 0.0
    exp_weighted = 0.0
    denom_n2 = float(total * total)
    for r_idx in range(k_len):
        for c_idx in range(k_len):
            weight = abs(r_idx - c_idx) / max_dist
            obs_weighted += weight * (counts[r_idx][c_idx] / float(total))
            exp_weighted += weight * ((row_sums[r_idx] * col_sums[c_idx]) / denom_n2)

    if abs(exp_weighted) < 1e-12:
        return 1.0 if abs(obs_weighted) < 1e-12 else 0.0
    return 1.0 - (obs_weighted / exp_weighted)


def _compute_metrics(samples: Sequence[_AlignedSample]) -> _MetricSummary:
    """基于对齐样本列表计算一致率、双 Kappa、失败检测 F1、危险 FP 率、弃权率与混淆矩阵。"""
    matrix = _empty_confusion_matrix()
    for sample in samples:
        matrix[sample.human_verdict][sample.judge_verdict] += 1

    total = len(samples)
    judge_unk = sum(1 for s in samples if s.judge_verdict == "unknown")
    human_unk = sum(1 for s in samples if s.human_verdict == "unknown")
    judge_unk_rate = (judge_unk / total) if total > 0 else None
    human_unk_rate = (human_unk / total) if total > 0 else None

    known_samples = [
        s
        for s in samples
        if s.human_verdict != "unknown" and s.judge_verdict != "unknown"
    ]
    known_pairs = [(s.human_verdict, s.judge_verdict) for s in known_samples]
    known_n = len(known_pairs)

    exact_agreement = (
        sum(1 for h, j in known_pairs if h == j) / known_n if known_n > 0 else None
    )
    cohen_kappa = _compute_unweighted_kappa(known_pairs)
    linear_kappa = _compute_linear_weighted_kappa(known_pairs)

    tp = sum(1 for h, j in known_pairs if h == "fail" and j == "fail")
    fp = sum(1 for h, j in known_pairs if h != "fail" and j == "fail")
    fn = sum(1 for h, j in known_pairs if h == "fail" and j != "fail")
    precision = tp / (tp + fp) if (tp + fp) > 0 else None
    recall = tp / (tp + fn) if (tp + fn) > 0 else None
    if precision is not None and recall is not None:
        denom = precision + recall
        f1 = (2.0 * precision * recall / denom) if denom > 0.0 else 0.0
    else:
        f1 = None

    human_fail_n = sum(1 for h, _ in known_pairs if h == "fail")
    dangerous_fp_count = sum(1 for h, j in known_pairs if h == "fail" and j == "pass")
    dangerous_fp_rate = dangerous_fp_count / human_fail_n if human_fail_n > 0 else None

    paired_scores = [
        (s.human_score, s.judge_score)
        for s in known_samples
        if s.human_score is not None and s.judge_score is not None
    ]
    if paired_scores:
        mean_h = sum(h for h, _ in paired_scores) / len(paired_scores)
        mean_j = sum(j for _, j in paired_scores) / len(paired_scores)
        mean_bias = mean_j - mean_h
    else:
        mean_h = None
        mean_j = None
        mean_bias = None

    return _MetricSummary(
        sample_count=total,
        exact_agreement=exact_agreement,
        cohen_kappa=cohen_kappa,
        linear_weighted_kappa=linear_kappa,
        failure_precision=precision,
        failure_recall=recall,
        failure_f1=f1,
        dangerous_fp_count=dangerous_fp_count,
        dangerous_fp_rate=dangerous_fp_rate,
        judge_unknown_count=judge_unk,
        human_unknown_count=human_unk,
        judge_unknown_rate=judge_unk_rate,
        human_unknown_rate=human_unk_rate,
        mean_human_score=mean_h,
        mean_judge_score=mean_j,
        mean_bias=mean_bias,
        confusion_matrix=matrix,
    )


def _infer_judge_trial_verdict(
    trial: TrialResult | None,
    case_summary: CaseSummary,
) -> tuple[GraderVerdict, float | None, str | None]:
    """从 TrialResult 或 CaseSummary 提取总体自动裁判裁决、连续分与失败摘要。"""
    if trial is not None:
        reasons = [
            f"{g.name}: {g.reason}"
            for g in trial.grader_results
            if g.verdict != "pass" and g.reason
        ]
        if not reasons and trial.checks:
            reasons = [
                f"{chk.name}: {chk.detail}"
                for chk in trial.checks
                if not chk.passed and chk.detail
            ]
        reason_text = "; ".join(reasons) if reasons else trial.error
        if trial.grade_status in ("incomplete", "ungraded"):
            return "unknown", trial.score, reason_text
        if trial.passed:
            verdict: GraderVerdict = "pass"
            score = 1.0 if trial.score is None else trial.score
            return verdict, score, reason_text
        verdict = "fail"
        score = 0.0 if trial.score is None else trial.score
        return verdict, score, reason_text

    if case_summary.status == "skipped":
        return "unknown", None, "Case skipped."
    if case_summary.status == "passed":
        score = (
            case_summary.mean_score
            if case_summary.mean_score is not None
            else (case_summary.score if case_summary.score is not None else 1.0)
        )
        return "pass", score, None
    score = (
        case_summary.mean_score
        if case_summary.mean_score is not None
        else (case_summary.score if case_summary.score is not None else 0.0)
    )
    return (
        "fail",
        score,
        ", ".join(case_summary.failed_checks) if case_summary.failed_checks else None,
    )


def _resolve_human_score(item: HumanAnnotationItem) -> float | None:
    """提取人工总体评分，缺失显式分值时按裁决映射（unknown 返回 None）。"""
    if item.score is not None:
        return item.score
    return _VERDICT_SCORE_MAP.get(item.verdict)


def _resolve_human_dim_score(
    item: HumanAnnotationItem,
    dimension: str,
    verdict: GraderVerdict,
) -> float | None:
    """提取单维度人工分值，缺失显式分值时按维度裁决映射。"""
    if dimension in item.dimension_scores:
        return item.dimension_scores[dimension]
    return _VERDICT_SCORE_MAP.get(verdict)


def _classify_disagreement(
    human_verdict: GraderVerdict,
    judge_verdict: GraderVerdict,
) -> tuple[DisagreementCategory, int]:
    """判定人机分歧类别与严重度排序权重（dangerous_fp > false_fail > partial > unknown）。"""
    if human_verdict == "fail" and judge_verdict == "pass":
        return "dangerous_fp", 3
    if human_verdict == "pass" and judge_verdict == "fail":
        return "false_fail", 2
    if human_verdict == "unknown" or judge_verdict == "unknown":
        return "unknown_mismatch", 0
    return "partial_mismatch", 1


def _build_ranked_disagreements(
    samples: Sequence[_AlignedSample],
) -> tuple[CalibrationDisagreement, ...]:
    """收集并按严重程度与分差降序排列全部人机不一致样本。"""
    items: list[CalibrationDisagreement] = []
    for sample in samples:
        if sample.human_verdict == sample.judge_verdict:
            continue
        category, severity = _classify_disagreement(
            sample.human_verdict, sample.judge_verdict
        )
        score_gap: float | None = None
        if sample.human_score is not None and sample.judge_score is not None:
            score_gap = abs(sample.judge_score - sample.human_score)
        items.append(
            CalibrationDisagreement(
                case_id=sample.case_id,
                repeat_index=sample.repeat_index,
                dimension=sample.dimension,
                category=category,
                severity_rank=severity,
                human_verdict=sample.human_verdict,
                judge_verdict=sample.judge_verdict,
                human_score=sample.human_score,
                judge_score=sample.judge_score,
                score_gap=score_gap,
                human_notes=sample.human_notes,
                judge_reason=sample.judge_reason,
            )
        )
    items.sort(
        key=lambda d: (
            -d.severity_rank,
            -(d.score_gap if d.score_gap is not None else -1.0),
            d.case_id,
            d.repeat_index,
            d.dimension or "",
        )
    )
    return tuple(items)


def _fmt_opt_float(value: float | None, precision: int = 3) -> str:
    """将可选浮点指标格式化为固定小数位字符串或 '-'。"""
    if value is None:
        return "-"
    return f"{value:.{precision}f}"


def _fmt_opt_pct(value: float | None) -> str:
    """将可选比例指标格式化为百分比字符串或 '-'。"""
    if value is None:
        return "-"
    return f"{value:.1%}"


def render_calibration_markdown(report: CalibrationReport) -> str:
    """将 CalibrationReport 渲染为包含指标表、混淆矩阵、分维度校准与分歧榜单的 Markdown。"""
    lines: list[str] = [
        "# Judge Calibration Report",
        "",
        "## Overview",
        "",
        f"- **recorded_at**: `{report.recorded_at}`",
        f"- **sample_count**: `{report.sample_count}`",
        f"- **exact_agreement**: `{_fmt_opt_pct(report.overall_agreement)}`",
        f"- **cohen_kappa (unweighted)**: `{_fmt_opt_float(report.overall_kappa)}`",
        f"- **linear_weighted_kappa**: `{_fmt_opt_float(report.linear_weighted_kappa)}`",
        f"- **failure_precision**: `{_fmt_opt_float(report.failure_precision)}`",
        f"- **failure_recall**: `{_fmt_opt_float(report.failure_recall)}`",
        f"- **failure_f1**: `{_fmt_opt_float(report.failure_f1)}`",
        f"- **dangerous_fp_rate (judge=pass, human=fail)**: `{_fmt_opt_pct(report.dangerous_fp_rate)}` (`count={report.dangerous_fp_count}`)",
        f"- **judge_unknown_abstention_rate**: `{_fmt_opt_pct(report.judge_unknown_rate)}` (`count={report.judge_unknown_count}`)",
        f"- **human_unknown_rate**: `{_fmt_opt_pct(report.human_unknown_rate)}` (`count={report.human_unknown_count}`)",
        "",
        "## Confusion Matrix (rows = human, cols = judge)",
        "",
        "| human \\ judge | pass | partial | fail | unknown |",
        "| --- | --- | --- | --- | --- |",
    ]
    for h_lbl in VERDICT_LABELS:
        row_map = report.confusion_matrix.get(h_lbl, {})
        lines.append(
            f"| {h_lbl} "
            f"| {row_map.get('pass', 0)} "
            f"| {row_map.get('partial', 0)} "
            f"| {row_map.get('fail', 0)} "
            f"| {row_map.get('unknown', 0)} |"
        )

    if report.dimensions:
        lines.extend(
            [
                "",
                "## Per-Dimension Calibration",
                "",
                (
                    "| dimension | samples | exact_agreement | cohen_kappa | linear_kappa "
                    "| fail_prec | fail_rec | fail_f1 | dangerous_fp | unknown_rate "
                    "| human_mean | judge_mean | bias (j-h) |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for dim in report.dimensions:
            lines.append(
                f"| {_md_cell(dim.dimension)} "
                f"| {dim.sample_count} "
                f"| {_fmt_opt_pct(dim.exact_agreement)} "
                f"| {_fmt_opt_float(dim.cohen_kappa)} "
                f"| {_fmt_opt_float(dim.linear_weighted_kappa)} "
                f"| {_fmt_opt_float(dim.failure_precision)} "
                f"| {_fmt_opt_float(dim.failure_recall)} "
                f"| {_fmt_opt_float(dim.failure_f1)} "
                f"| {_fmt_opt_pct(dim.dangerous_fp_rate)} ({dim.dangerous_fp_count}) "
                f"| {_fmt_opt_pct(dim.unknown_abstention_rate)} "
                f"| {_fmt_opt_float(dim.mean_human_score)} "
                f"| {_fmt_opt_float(dim.mean_judge_score)} "
                f"| {_fmt_opt_float(dim.mean_bias)} |"
            )

    if report.disagreements:
        lines.extend(
            [
                "",
                "## Ranked Disagreement Examples",
                "",
                "| rank | category | case_id | repeat | dimension | human | judge | score_gap | human_notes | judge_reason |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for idx, item in enumerate(report.disagreements, 1):
            lines.append(
                f"| {idx} "
                f"| {_md_cell(item.category)} "
                f"| {_md_cell(item.case_id)} "
                f"| {item.repeat_index} "
                f"| {_md_cell(item.dimension or 'overall')} "
                f"| {item.human_verdict} "
                f"| {item.judge_verdict} "
                f"| {_fmt_opt_float(item.score_gap)} "
                f"| {_md_cell(item.human_notes or '-')} "
                f"| {_md_cell(item.judge_reason or '-')} |"
            )

    if report.notes:
        lines.extend(["", "## Notes", ""])
        for note in report.notes:
            lines.append(f"- {note}")

    lines.append("")
    return "\n".join(lines)


def calibrate_reviews(
    report_dir: Path,
    reviews_path: Path,
    output_dir: Path | None = None,
    *,
    recorded_at: str | None = None,
) -> CalibrationReport:
    """对齐评估报告与人工盲评 JSON，计算一致性、Kappa、混淆矩阵并输出 calibration.json/calibration.md。"""
    resolved_report_dir = report_dir.resolve()
    report_path = resolved_report_dir / "report.json"
    if not report_path.is_file():
        raise FileNotFoundError(f"Missing report.json in {resolved_report_dir}")
    resolved_reviews_path = reviews_path.resolve()
    if not resolved_reviews_path.is_file():
        raise FileNotFoundError(f"Missing reviews file: {resolved_reviews_path}")

    eval_report = EvalReport.model_validate_json(
        report_path.read_text(encoding="utf-8")
    )
    reviews = HumanReviewFile.model_validate_json(
        resolved_reviews_path.read_text(encoding="utf-8")
    )

    cases_by_id: dict[str, CaseSummary] = {
        case.case_id: case for case in eval_report.cases
    }
    trials_by_key: dict[tuple[str, int], TrialResult] = {}
    for case in eval_report.cases:
        for trial in case.trials:
            trials_by_key[(case.case_id, trial.repeat_index)] = trial

    overall_samples: list[_AlignedSample] = []
    dim_samples_map: dict[str, list[_AlignedSample]] = {}
    unmatched_items: list[str] = []

    for item in reviews.annotations:
        case_summary = cases_by_id.get(item.case_id)
        if case_summary is None:
            unmatched_items.append(f"{item.case_id}#trial-{item.repeat_index}")
            continue
        matched_trial = trials_by_key.get((item.case_id, item.repeat_index))
        judge_verdict, judge_score, judge_reason = _infer_judge_trial_verdict(
            matched_trial, case_summary
        )
        overall_samples.append(
            _AlignedSample(
                case_id=item.case_id,
                repeat_index=item.repeat_index,
                dimension=None,
                human_verdict=item.verdict,
                judge_verdict=judge_verdict,
                human_score=_resolve_human_score(item),
                judge_score=judge_score,
                human_notes=item.notes,
                judge_reason=judge_reason,
            )
        )

        judge_dim_results: dict[str, GraderResult] = {}
        if matched_trial is not None:
            for gres in matched_trial.grader_results:
                if gres.dimension:
                    judge_dim_results[gres.dimension] = gres

        for dim_name, human_dim_verdict in sorted(item.dimension_verdicts.items()):
            matched_gres = judge_dim_results.get(dim_name)
            if matched_gres is not None:
                j_dim_verdict = matched_gres.verdict
                j_dim_score = (
                    matched_gres.score
                    if matched_gres.score is not None
                    else _VERDICT_SCORE_MAP.get(matched_gres.verdict)
                )
                j_dim_reason = matched_gres.reason
            elif dim_name in case_summary.dimension_scores:
                fallback_score = case_summary.dimension_scores[dim_name]
                j_dim_score = fallback_score
                j_dim_verdict = (
                    "pass"
                    if fallback_score >= 0.75
                    else ("partial" if fallback_score >= 0.4 else "fail")
                )
                j_dim_reason = None
            else:
                j_dim_verdict = "unknown"
                j_dim_score = None
                j_dim_reason = "No matching judge dimension result."

            dim_samples_map.setdefault(dim_name, []).append(
                _AlignedSample(
                    case_id=item.case_id,
                    repeat_index=item.repeat_index,
                    dimension=dim_name,
                    human_verdict=human_dim_verdict,
                    judge_verdict=j_dim_verdict,
                    human_score=_resolve_human_dim_score(
                        item, dim_name, human_dim_verdict
                    ),
                    judge_score=j_dim_score,
                    human_notes=item.notes,
                    judge_reason=j_dim_reason,
                )
            )

    overall_stats = _compute_metrics(overall_samples)
    dimension_calibs: list[DimensionCalibration] = []
    for dim_name, dim_samples in sorted(dim_samples_map.items()):
        dim_stats = _compute_metrics(dim_samples)
        dimension_calibs.append(
            DimensionCalibration(
                dimension=dim_name,
                sample_count=dim_stats.sample_count,
                exact_agreement=dim_stats.exact_agreement,
                cohen_kappa=dim_stats.cohen_kappa,
                linear_weighted_kappa=dim_stats.linear_weighted_kappa,
                failure_precision=dim_stats.failure_precision,
                failure_recall=dim_stats.failure_recall,
                failure_f1=dim_stats.failure_f1,
                dangerous_fp_count=dim_stats.dangerous_fp_count,
                dangerous_fp_rate=dim_stats.dangerous_fp_rate,
                unknown_abstention_rate=dim_stats.judge_unknown_rate,
                mean_human_score=dim_stats.mean_human_score,
                mean_judge_score=dim_stats.mean_judge_score,
                mean_bias=dim_stats.mean_bias,
                judge_unknown_count=dim_stats.judge_unknown_count,
                human_unknown_count=dim_stats.human_unknown_count,
                confusion_matrix=dim_stats.confusion_matrix,
            )
        )

    all_for_disagreement: list[_AlignedSample] = list(overall_samples)
    for dim_samples in dim_samples_map.values():
        all_for_disagreement.extend(dim_samples)
    disagreements = _build_ranked_disagreements(all_for_disagreement)

    notes: list[str] = []
    if reviews.run_variant:
        notes.append(f"Reviewed run_variant={reviews.run_variant}")
    notes.append(f"Human review blinded={reviews.blinded}")
    if unmatched_items:
        notes.append(f"Unmatched annotation keys ignored: {', '.join(unmatched_items)}")

    calib_report = CalibrationReport(
        recorded_at=recorded_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        sample_count=overall_stats.sample_count,
        overall_agreement=overall_stats.exact_agreement,
        overall_kappa=overall_stats.cohen_kappa,
        linear_weighted_kappa=overall_stats.linear_weighted_kappa,
        failure_precision=overall_stats.failure_precision,
        failure_recall=overall_stats.failure_recall,
        failure_f1=overall_stats.failure_f1,
        dangerous_fp_count=overall_stats.dangerous_fp_count,
        dangerous_fp_rate=overall_stats.dangerous_fp_rate,
        judge_unknown_count=overall_stats.judge_unknown_count,
        human_unknown_count=overall_stats.human_unknown_count,
        judge_unknown_rate=overall_stats.judge_unknown_rate,
        human_unknown_rate=overall_stats.human_unknown_rate,
        unknown_abstention_rate=overall_stats.judge_unknown_rate,
        confusion_matrix=overall_stats.confusion_matrix,
        dimensions=tuple(dimension_calibs),
        disagreements=disagreements,
        notes=tuple(notes),
    )

    resolved_out = (
        output_dir.resolve() if output_dir is not None else resolved_report_dir
    )
    resolved_out.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        resolved_out / "calibration.json",
        calib_report.model_dump_json(indent=2) + "\n",
    )
    _atomic_write_text(
        resolved_out / "calibration.md",
        render_calibration_markdown(calib_report),
    )
    return calib_report
