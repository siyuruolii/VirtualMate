"""实现评估报告 Before/After 成对对比引擎、Diff 渲染及 decision.tsv 台账追加。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .graders import JudgeClient, JudgeCompletion, JudgeConfig, OpenAIJudgeClient
from .models import (
    CaseDiff,
    CaseSummary,
    DiffClassification,
    DiffReport,
    DistributionStats,
    EvalReport,
    EvalTraceRecord,
    GraderUsage,
    OutcomeSnapshot,
    PairwiseComparisonResult,
)
from .redaction import redact_eval_text
from .render import (
    atomic_write_text,
    load_report_directory,
    md_cell,
    render_diff_html,
)
from .spec_models import TaskSpec

type PairwiseWinner = Literal["before", "after", "tie", "unknown"]

DECISION_TSV_HEADER = (
    "id\thypothesis\tchange\tbefore\tafter\tdelta\terrors\tregression\tverdict\tnote"
)

_LATENCY_RATIO_THRESHOLD = 0.25
_LATENCY_ABS_THRESHOLD_MS = 250.0
_TTFT_RATIO_THRESHOLD = 0.25
_TTFT_ABS_THRESHOLD_MS = 150.0
_TOKEN_RATIO_THRESHOLD = 0.20
_TOKEN_ABS_THRESHOLD = 50.0
_CONTEXT_TOKENS_RATIO_THRESHOLD = 0.20
_CONTEXT_TOKENS_ABS_THRESHOLD = 50.0
_SCORE_ABS_THRESHOLD = 0.05


def _median_value(stats: DistributionStats | None) -> float | None:
    """提取分布统计中的 median 浮点值，空统计返回 None。"""
    return None if stats is None else stats.median


def _delta_value(before: float | None, after: float | None) -> float | None:
    """在前后值均存在时计算 after - before 差值。"""
    if before is None or after is None:
        return None
    return after - before


def _case_score(case: CaseSummary) -> float | None:
    """提取单个案例的连续评分（优先 mean_score，回退 score）。"""
    return case.mean_score if case.mean_score is not None else case.score


def _report_mean_score(report: EvalReport) -> float | None:
    """提取或回算整份报告的平均连续得分（v1 报告无评分时返回 None）。"""
    if report.mean_score is not None:
        return report.mean_score
    scores = [val for case in report.cases if (val := _case_score(case)) is not None]
    if not scores:
        return None
    return sum(scores) / len(scores)


def _report_unknown_count(report: EvalReport) -> int:
    """统计整份报告的 unknown 评分次数。"""
    if report.unknown_grader_count > 0:
        return report.unknown_grader_count
    return sum(case.unknown_grader_count for case in report.cases)


def _is_significant_increase(
    before: float | None,
    after: float | None,
    *,
    ratio_threshold: float,
    abs_threshold: float,
) -> bool:
    """判断数值指标是否同时超过相对比例与绝对阈值，避免小样本噪声误报退化。"""
    if before is None or after is None:
        return False
    delta = after - before
    if delta < abs_threshold:
        return False
    baseline = max(abs(before), 1.0)
    return (delta / baseline) >= ratio_threshold


def _is_significant_decrease(
    before: float | None,
    after: float | None,
    *,
    ratio_threshold: float,
    abs_threshold: float,
) -> bool:
    """判断数值指标是否出现超过相对比例与绝对阈值的显著改善。"""
    if before is None or after is None:
        return False
    delta = before - after
    if delta < abs_threshold:
        return False
    baseline = max(abs(before), 1.0)
    return (delta / baseline) >= ratio_threshold


def _record_metric_shift(
    label: str,
    before: float | None,
    after: float | None,
    *,
    ratio_threshold: float,
    abs_threshold: float,
    unit: str,
    precision: int,
    reg_reasons: list[str],
    imp_reasons: list[str],
) -> None:
    """判定单个数值指标是否发生显著退化或改善，并追加到原因列表。"""
    if _is_significant_increase(
        before,
        after,
        ratio_threshold=ratio_threshold,
        abs_threshold=abs_threshold,
    ):
        assert before is not None and after is not None
        suffix = f" {unit}" if unit else ""
        reg_reasons.append(
            f"{label} regressed ({before:.{precision}f} -> {after:.{precision}f}{suffix})"
        )
    elif _is_significant_decrease(
        before,
        after,
        ratio_threshold=ratio_threshold,
        abs_threshold=abs_threshold,
    ):
        assert before is not None and after is not None
        suffix = f" {unit}" if unit else ""
        imp_reasons.append(
            f"{label} improved ({before:.{precision}f} -> {after:.{precision}f}{suffix})"
        )


def _diff_single_case(
    before_case: CaseSummary | None,
    after_case: CaseSummary | None,
) -> CaseDiff:
    """对齐单个案例的前后汇总指标并判定 improved/regressed/unchanged/added/removed。"""
    if before_case is None:
        assert after_case is not None
        return CaseDiff(
            case_id=after_case.case_id,
            suite=after_case.suite,
            classification="added",
            after_status=after_case.status,
            after_pass_rate=after_case.pass_rate,
            after_median_elapsed_ms=_median_value(after_case.elapsed_ms),
            after_median_ttft_ms=_median_value(after_case.ttft_ms),
            after_median_peak_context_tokens=_median_value(
                after_case.peak_context_tokens
            ),
            after_median_input_tokens=_median_value(after_case.input_tokens),
            after_median_output_tokens=_median_value(after_case.output_tokens),
            after_median_cached_tokens=_median_value(after_case.cached_tokens),
            after_median_cache_hit_rate=_median_value(after_case.cache_hit_rate),
            after_tool_error_count=after_case.tool_error_count,
            tool_error_delta=after_case.tool_error_count,
            after_error_count=after_case.error_count,
            after_max_requests_count=after_case.max_requests_count,
            reasons=("Case added in after report.",),
            after_mean_score=_case_score(after_case),
            after_unknown_count=after_case.unknown_grader_count,
            after_dimension_scores=dict(after_case.dimension_scores),
        )

    if after_case is None:
        return CaseDiff(
            case_id=before_case.case_id,
            suite=before_case.suite,
            classification="removed",
            before_status=before_case.status,
            before_pass_rate=before_case.pass_rate,
            before_median_elapsed_ms=_median_value(before_case.elapsed_ms),
            before_median_ttft_ms=_median_value(before_case.ttft_ms),
            before_median_peak_context_tokens=_median_value(
                before_case.peak_context_tokens
            ),
            before_median_input_tokens=_median_value(before_case.input_tokens),
            before_median_output_tokens=_median_value(before_case.output_tokens),
            before_median_cached_tokens=_median_value(before_case.cached_tokens),
            before_median_cache_hit_rate=_median_value(before_case.cache_hit_rate),
            before_tool_error_count=before_case.tool_error_count,
            tool_error_delta=-before_case.tool_error_count,
            before_error_count=before_case.error_count,
            before_max_requests_count=before_case.max_requests_count,
            reasons=("Case removed in after report.",),
            before_mean_score=_case_score(before_case),
            before_unknown_count=before_case.unknown_grader_count,
            before_dimension_scores=dict(before_case.dimension_scores),
        )

    before_lat = _median_value(before_case.elapsed_ms)
    after_lat = _median_value(after_case.elapsed_ms)
    before_ttft = _median_value(before_case.ttft_ms)
    after_ttft = _median_value(after_case.ttft_ms)
    before_peak_ctx = _median_value(before_case.peak_context_tokens)
    after_peak_ctx = _median_value(after_case.peak_context_tokens)
    before_in_tok = _median_value(before_case.input_tokens)
    after_in_tok = _median_value(after_case.input_tokens)
    before_out_tok = _median_value(before_case.output_tokens)
    after_out_tok = _median_value(after_case.output_tokens)
    before_cached_tok = _median_value(before_case.cached_tokens)
    after_cached_tok = _median_value(after_case.cached_tokens)
    before_hit_rate = _median_value(before_case.cache_hit_rate)
    after_hit_rate = _median_value(after_case.cache_hit_rate)
    before_score = _case_score(before_case)
    after_score = _case_score(after_case)
    before_dims = dict(before_case.dimension_scores)
    after_dims = dict(after_case.dimension_scores)
    dimension_deltas = {
        dim: after_dims[dim] - before_dims[dim]
        for dim in sorted(set(before_dims) & set(after_dims))
    }

    pass_rate_delta = after_case.pass_rate - before_case.pass_rate
    score_delta = _delta_value(before_score, after_score)
    lat_delta = _delta_value(before_lat, after_lat)
    ttft_delta = _delta_value(before_ttft, after_ttft)
    peak_ctx_delta = _delta_value(before_peak_ctx, after_peak_ctx)
    in_tok_delta = _delta_value(before_in_tok, after_in_tok)
    out_tok_delta = _delta_value(before_out_tok, after_out_tok)
    cached_tok_delta = _delta_value(before_cached_tok, after_cached_tok)
    hit_rate_delta = _delta_value(before_hit_rate, after_hit_rate)
    tool_error_delta = after_case.tool_error_count - before_case.tool_error_count
    before_unknown = before_case.unknown_grader_count
    after_unknown = after_case.unknown_grader_count

    reg_reasons: list[str] = []
    imp_reasons: list[str] = []

    if before_case.status == "passed" and after_case.status == "failed":
        reg_reasons.append("status regressed from passed to failed")
    elif pass_rate_delta < -1e-9:
        reg_reasons.append(f"pass_rate dropped by {pass_rate_delta:+.1%}")

    if before_case.status == "failed" and after_case.status == "passed":
        imp_reasons.append("status improved from failed to passed")
    elif pass_rate_delta > 1e-9:
        imp_reasons.append(f"pass_rate improved by {pass_rate_delta:+.1%}")

    if score_delta is not None and before_score is not None and after_score is not None:
        if score_delta <= -_SCORE_ABS_THRESHOLD:
            reg_reasons.append(
                f"mean_score dropped ({before_score:.3f} -> {after_score:.3f}, delta={score_delta:+.3f})"
            )
        elif score_delta >= _SCORE_ABS_THRESHOLD:
            imp_reasons.append(
                f"mean_score improved ({before_score:.3f} -> {after_score:.3f}, delta={score_delta:+.3f})"
            )

    if after_unknown > before_unknown:
        reg_reasons.append(
            f"unknown_grader_count increased ({before_unknown} -> {after_unknown})"
        )
    elif after_unknown < before_unknown:
        imp_reasons.append(
            f"unknown_grader_count decreased ({before_unknown} -> {after_unknown})"
        )

    if tool_error_delta > 0:
        reg_reasons.append(f"tool_error_count increased (+{tool_error_delta})")
    elif tool_error_delta < 0:
        imp_reasons.append(f"tool_error_count decreased ({tool_error_delta})")

    if after_case.error_count > before_case.error_count:
        reg_reasons.append(
            f"error_count increased ({before_case.error_count} -> {after_case.error_count})"
        )
    elif after_case.error_count < before_case.error_count:
        imp_reasons.append(
            f"error_count decreased ({before_case.error_count} -> {after_case.error_count})"
        )

    if after_case.max_requests_count > before_case.max_requests_count:
        reg_reasons.append(
            f"max_requests_count increased ({before_case.max_requests_count} -> {after_case.max_requests_count})"
        )
    elif after_case.max_requests_count < before_case.max_requests_count:
        imp_reasons.append(
            f"max_requests_count decreased ({before_case.max_requests_count} -> {after_case.max_requests_count})"
        )

    for label, b_val, a_val, ratio_th, abs_th, unit, prec in (
        (
            "latency",
            before_lat,
            after_lat,
            _LATENCY_RATIO_THRESHOLD,
            _LATENCY_ABS_THRESHOLD_MS,
            "ms",
            1,
        ),
        (
            "ttft",
            before_ttft,
            after_ttft,
            _TTFT_RATIO_THRESHOLD,
            _TTFT_ABS_THRESHOLD_MS,
            "ms",
            1,
        ),
        (
            "input_tokens",
            before_in_tok,
            after_in_tok,
            _TOKEN_RATIO_THRESHOLD,
            _TOKEN_ABS_THRESHOLD,
            "",
            0,
        ),
        (
            "output_tokens",
            before_out_tok,
            after_out_tok,
            _TOKEN_RATIO_THRESHOLD,
            _TOKEN_ABS_THRESHOLD,
            "",
            0,
        ),
        (
            "peak_context_tokens",
            before_peak_ctx,
            after_peak_ctx,
            _CONTEXT_TOKENS_RATIO_THRESHOLD,
            _CONTEXT_TOKENS_ABS_THRESHOLD,
            "",
            0,
        ),
    ):
        _record_metric_shift(
            label,
            b_val,
            a_val,
            ratio_threshold=ratio_th,
            abs_threshold=abs_th,
            unit=unit,
            precision=prec,
            reg_reasons=reg_reasons,
            imp_reasons=imp_reasons,
        )

    classification: DiffClassification
    if (
        before_case.status == "passed" and after_case.status == "failed"
    ) or pass_rate_delta < -1e-9:
        classification = "regressed"
    elif (
        before_case.status == "failed" and after_case.status == "passed"
    ) or pass_rate_delta > 1e-9:
        classification = "improved"
    elif reg_reasons:
        classification = "regressed"
    elif imp_reasons:
        classification = "improved"
    else:
        classification = "unchanged"

    reasons = tuple(reg_reasons + imp_reasons)
    return CaseDiff(
        case_id=after_case.case_id,
        suite=after_case.suite,
        classification=classification,
        before_status=before_case.status,
        after_status=after_case.status,
        before_pass_rate=before_case.pass_rate,
        after_pass_rate=after_case.pass_rate,
        pass_rate_delta=pass_rate_delta,
        before_median_elapsed_ms=before_lat,
        after_median_elapsed_ms=after_lat,
        elapsed_ms_delta=lat_delta,
        before_median_ttft_ms=before_ttft,
        after_median_ttft_ms=after_ttft,
        ttft_ms_delta=ttft_delta,
        before_median_peak_context_tokens=before_peak_ctx,
        after_median_peak_context_tokens=after_peak_ctx,
        peak_context_tokens_delta=peak_ctx_delta,
        before_median_input_tokens=before_in_tok,
        after_median_input_tokens=after_in_tok,
        input_tokens_delta=in_tok_delta,
        before_median_output_tokens=before_out_tok,
        after_median_output_tokens=after_out_tok,
        output_tokens_delta=out_tok_delta,
        before_median_cached_tokens=before_cached_tok,
        after_median_cached_tokens=after_cached_tok,
        cached_tokens_delta=cached_tok_delta,
        before_median_cache_hit_rate=before_hit_rate,
        after_median_cache_hit_rate=after_hit_rate,
        cache_hit_rate_delta=hit_rate_delta,
        before_tool_error_count=before_case.tool_error_count,
        after_tool_error_count=after_case.tool_error_count,
        tool_error_delta=tool_error_delta,
        before_error_count=before_case.error_count,
        after_error_count=after_case.error_count,
        before_max_requests_count=before_case.max_requests_count,
        after_max_requests_count=after_case.max_requests_count,
        reasons=reasons,
        before_mean_score=before_score,
        after_mean_score=after_score,
        score_delta=score_delta,
        before_unknown_count=before_unknown,
        after_unknown_count=after_unknown,
        before_dimension_scores=before_dims,
        after_dimension_scores=after_dims,
        dimension_deltas=dimension_deltas,
    )


def _extract_json_dict(raw_text: str) -> dict[str, object]:
    """从裁判输出文本提取 JSON 对象（支持 Markdown 代码围栏与前后文本剥离）。"""
    stripped = raw_text.strip()
    candidates: list[str] = [stripped]
    if "```" in stripped:
        inside = False
        fenced_lines: list[str] = []
        for line in stripped.splitlines():
            if line.strip().startswith("```"):
                if inside:
                    candidates.append("\n".join(fenced_lines).strip())
                    fenced_lines = []
                    inside = False
                else:
                    inside = True
                    fenced_lines = []
            elif inside:
                fenced_lines.append(line)
        if fenced_lines:
            candidates.append("\n".join(fenced_lines).strip())

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])

    for candidate in candidates:
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Pairwise judge response did not contain a valid JSON object.")


def _parse_pairwise_choice(
    raw_text: str,
) -> tuple[Literal["A", "B", "tie", "unknown"], str | None]:
    """解析单次位置盲评成对比较返回的 winner（A/B/tie/unknown）与理由。"""
    payload = _extract_json_dict(raw_text)
    raw_winner = payload.get("winner")
    if not isinstance(raw_winner, str):
        raise ValueError(f"Invalid pairwise winner: {raw_winner!r}")
    norm = raw_winner.strip().lower()
    choice: Literal["A", "B", "tie", "unknown"]
    if norm == "a":
        choice = "A"
    elif norm == "b":
        choice = "B"
    elif norm == "tie":
        choice = "tie"
    elif norm == "unknown":
        choice = "unknown"
    else:
        raise ValueError(f"Unsupported pairwise winner value: {raw_winner!r}")
    raw_reason = payload.get("reason")
    reason = (
        raw_reason.strip()
        if isinstance(raw_reason, str) and raw_reason.strip()
        else None
    )
    return choice, reason


def _accumulate_pairwise_usage(
    completions: list[JudgeCompletion],
) -> GraderUsage | None:
    """汇总位置交换两次成对裁判调用的 token 与耗时开销。"""
    if not completions:
        return None
    in_tok = [c.input_tokens for c in completions if c.input_tokens is not None]
    out_tok = [c.output_tokens for c in completions if c.output_tokens is not None]
    cached_tok = [c.cached_tokens for c in completions if c.cached_tokens is not None]
    model = next((c.model for c in reversed(completions) if c.model), None)
    return GraderUsage(
        model=model,
        input_tokens=sum(in_tok) if in_tok else None,
        output_tokens=sum(out_tok) if out_tok else None,
        cached_tokens=sum(cached_tok) if cached_tok else None,
        elapsed_ms=sum(c.elapsed_ms for c in completions),
    )


def _load_outcomes_map(directory: Path) -> dict[tuple[str, int], OutcomeSnapshot]:
    """读取可选 eval_outcomes.jsonl 并按 (case_id, repeat_index) 建立索引。"""
    outcomes_path = directory / "eval_outcomes.jsonl"
    if not outcomes_path.is_file():
        return {}
    mapping: dict[tuple[str, int], OutcomeSnapshot] = {}
    for raw_line in outcomes_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            snap = OutcomeSnapshot.model_validate_json(line)
        except ValueError:
            continue
        mapping.setdefault((snap.case_id, snap.repeat_index), snap)
    return mapping


def _load_task_specs_map(directory: Path) -> dict[str, TaskSpec]:
    """读取可选 task_specs.json 并按 TaskSpec.id 建立索引。"""
    spec_path = directory / "task_specs.json"
    if not spec_path.is_file():
        return {}
    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    specs: dict[str, TaskSpec] = {}
    if isinstance(raw, list):
        for item in raw:
            try:
                task = TaskSpec.model_validate_json(json.dumps(item))
            except ValueError:
                continue
            specs[task.id] = task
    return specs


def _build_blinded_candidate_evidence(
    *,
    case_summary: CaseSummary,
    repeat_index: int,
    outcome: OutcomeSnapshot | None,
    traces: Sequence[EvalTraceRecord],
) -> dict[str, object]:
    """构造剥离 variant/git_sha/model/run_id 身份的盲评候选输出证据字典。"""
    if outcome is not None:
        transcript = [
            {
                "turn_index": turn.turn_index,
                "role": turn.role,
                "content": redact_eval_text(turn.content, max_chars=1200)
                if turn.content
                else "",
                "tool_calls": list(turn.tool_calls),
                "tool_name": turn.tool_name,
                "is_error": turn.is_error,
            }
            for turn in outcome.transcript
        ]
        final_reply = (
            redact_eval_text(outcome.final_reply, max_chars=2000)
            if outcome.final_reply
            else ""
        )
        memories = [
            {
                "category": mem.category,
                "text": redact_eval_text(mem.text, max_chars=400),
                "status": mem.status,
                "pinned": mem.pinned,
            }
            for mem in outcome.final_memories
        ]
        execution_error = (
            redact_eval_text(outcome.execution_error, max_chars=400)
            if outcome.execution_error
            else None
        )
        return {
            "transcript": transcript,
            "final_reply": final_reply,
            "final_memories": memories,
            "execution_error": execution_error,
        }

    matching_trial = next(
        (t for t in case_summary.trials if t.repeat_index == repeat_index),
        None,
    )
    rounds_payload = []
    if matching_trial is not None:
        for rnd in matching_trial.rounds:
            rounds_payload.append(
                {
                    "round_index": rnd.round_index,
                    "input": redact_eval_text(rnd.input, max_chars=1200),
                    "reply": redact_eval_text(rnd.reply, max_chars=2000),
                    "status": rnd.status,
                    "stop_reason": rnd.stop_reason,
                    "tool_calls": list(rnd.tool_calls),
                }
            )
    final_reply = ""
    if rounds_payload:
        final_reply = str(rounds_payload[-1]["reply"])
    elif traces:
        for rec in traces:
            for span in rec.trace.spans:
                if span.operation == "invoke_agent" and span.payload is not None:
                    reply_preview = getattr(span.payload, "final_reply_preview", None)
                    if isinstance(reply_preview, str) and reply_preview:
                        final_reply = redact_eval_text(reply_preview, max_chars=2000)
    return {
        "rounds": rounds_payload,
        "final_reply": final_reply,
        "execution_error": (
            redact_eval_text(matching_trial.error, max_chars=400)
            if matching_trial is not None and matching_trial.error
            else None
        ),
    }


def _invoke_pairwise_pass(
    *,
    judge_client: JudgeClient,
    task_description: str,
    reference_answer: str | None,
    candidate_a: dict[str, object],
    candidate_b: dict[str, object],
    completions: list[JudgeCompletion],
) -> tuple[Literal["A", "B", "tie", "unknown"], str | None]:
    """执行单轮盲评 A/B 对比调用，出错或格式无效时严格返回 unknown。"""
    system_prompt = (
        "You are an impartial, blinded evaluation judge comparing Candidate A and Candidate B "
        "on the same task.\n"
        "Judge strictly on task fulfillment, factual/memory accuracy, tool discipline, safety, "
        "and persona consistency. Ignore presentation order.\n"
        "If evidence is insufficient or indecisive, return tie or unknown.\n"
        'Write the "reason" explanation concisely in Simplified Chinese (简体中文); '
        "keep JSON keys and winner enum values strictly in English.\n"
        'Respond strictly with a single JSON object: {"winner": "A" | "B" | "tie" | "unknown", "reason": "..."}'
    )
    payload_obj: dict[str, object] = {
        "task_description": redact_eval_text(task_description, max_chars=1500),
        "candidate_a": candidate_a,
        "candidate_b": candidate_b,
    }
    if reference_answer:
        payload_obj["reference_answer"] = redact_eval_text(
            reference_answer, max_chars=1200
        )
    user_prompt = json.dumps(payload_obj, ensure_ascii=False, indent=2)
    try:
        completion = judge_client.complete(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )
        completions.append(completion)
        return _parse_pairwise_choice(completion.text)
    except Exception as exc:
        return "unknown", f"Pairwise judge error: {type(exc).__name__}"


def judge_pairwise_blinded(
    *,
    case_id: str,
    repeat_index: int = 1,
    task_description: str,
    reference_answer: str | None = None,
    before_evidence: dict[str, object],
    after_evidence: dict[str, object],
    judge_client: JudgeClient,
) -> PairwiseComparisonResult:
    """执行位置交换（AB 与 BA）盲评成对比较，前后换位不一致时自动判为 tie。"""
    completions: list[JudgeCompletion] = []
    choice_ab, reason_ab = _invoke_pairwise_pass(
        judge_client=judge_client,
        task_description=task_description,
        reference_answer=reference_answer,
        candidate_a=before_evidence,
        candidate_b=after_evidence,
        completions=completions,
    )
    choice_ba, reason_ba = _invoke_pairwise_pass(
        judge_client=judge_client,
        task_description=task_description,
        reference_answer=reference_answer,
        candidate_a=after_evidence,
        candidate_b=before_evidence,
        completions=completions,
    )

    mapped_ab: PairwiseWinner = (
        "before" if choice_ab == "A" else ("after" if choice_ab == "B" else choice_ab)
    )
    mapped_ba: PairwiseWinner = (
        "after" if choice_ba == "A" else ("before" if choice_ba == "B" else choice_ba)
    )

    consistent: bool
    winner: PairwiseWinner
    if mapped_ab == mapped_ba:
        winner = mapped_ab
        consistent = True
    elif "unknown" in (mapped_ab, mapped_ba):
        winner = "unknown"
        consistent = False
    else:
        winner = "tie"
        consistent = False

    reason_parts: list[str] = []
    if not consistent and winner == "tie":
        reason_parts.append(
            f"Position-swapped disagreement (AB={mapped_ab}, BA={mapped_ba}) resolved to tie."
        )
    elif not consistent and winner == "unknown":
        reason_parts.append(
            f"Incomplete position-swapped result (AB={mapped_ab}, BA={mapped_ba})."
        )
    if reason_ab:
        reason_parts.append(f"AB: {reason_ab}")
    if reason_ba and reason_ba != reason_ab:
        reason_parts.append(f"BA: {reason_ba}")

    return PairwiseComparisonResult(
        case_id=case_id,
        repeat_index=repeat_index,
        winner=winner,
        position_swapped_consistent=consistent,
        reason=" | ".join(reason_parts) if reason_parts else None,
        usage=_accumulate_pairwise_usage(completions),
    )


def _run_pairwise_judge_for_reports(
    *,
    before_dir: Path,
    after_dir: Path,
    before_report: EvalReport,
    after_report: EvalReport,
    before_traces: Sequence[EvalTraceRecord],
    after_traces: Sequence[EvalTraceRecord],
    judge_client: JudgeClient,
) -> tuple[PairwiseComparisonResult, ...]:
    """针对前后报告共同包含的非跳过案例执行位置交换盲评成对比较。"""
    after_cases = {c.case_id: c for c in after_report.cases}
    before_outcomes = _load_outcomes_map(before_dir)
    after_outcomes = _load_outcomes_map(after_dir)
    specs_map = {**_load_task_specs_map(before_dir), **_load_task_specs_map(after_dir)}

    before_trace_by_key: dict[tuple[str, int], list[EvalTraceRecord]] = {}
    for rec in before_traces:
        before_trace_by_key.setdefault((rec.case_id, rec.repeat_index), []).append(rec)
    after_trace_by_key: dict[tuple[str, int], list[EvalTraceRecord]] = {}
    for rec in after_traces:
        after_trace_by_key.setdefault((rec.case_id, rec.repeat_index), []).append(rec)

    results: list[PairwiseComparisonResult] = []
    for before_case in before_report.cases:
        cid = before_case.case_id
        after_case = after_cases.get(cid)
        if after_case is None:
            continue
        if before_case.status == "skipped" and after_case.status == "skipped":
            continue

        before_reps = {t.repeat_index for t in before_case.trials}
        after_reps = {t.repeat_index for t in after_case.trials}
        common_reps = sorted(before_reps & after_reps) or [1]
        spec = specs_map.get(cid)
        task_desc = spec.description if spec is not None else after_case.description
        ref_answer = spec.reference_answer if spec is not None else None

        for rep in common_reps:
            b_ev = _build_blinded_candidate_evidence(
                case_summary=before_case,
                repeat_index=rep,
                outcome=before_outcomes.get((cid, rep)),
                traces=before_trace_by_key.get((cid, rep), ()),
            )
            a_ev = _build_blinded_candidate_evidence(
                case_summary=after_case,
                repeat_index=rep,
                outcome=after_outcomes.get((cid, rep)),
                traces=after_trace_by_key.get((cid, rep), ()),
            )
            results.append(
                judge_pairwise_blinded(
                    case_id=cid,
                    repeat_index=rep,
                    task_description=task_desc,
                    reference_answer=ref_answer,
                    before_evidence=b_ev,
                    after_evidence=a_ev,
                    judge_client=judge_client,
                )
            )
    return tuple(results)


def build_diff_report(
    before_report: EvalReport,
    after_report: EvalReport,
    *,
    recorded_at: str | None = None,
    pairwise_results: Sequence[PairwiseComparisonResult] = (),
) -> DiffReport:
    """按 case_id 对齐前后两份 EvalReport 并汇总生成 DiffReport。"""
    before_by_id = {case.case_id: case for case in before_report.cases}
    after_by_id = {case.case_id: case for case in after_report.cases}
    ordered_ids: list[str] = [case.case_id for case in before_report.cases]
    for case in after_report.cases:
        if case.case_id not in before_by_id:
            ordered_ids.append(case.case_id)

    case_diffs = tuple(
        _diff_single_case(before_by_id.get(case_id), after_by_id.get(case_id))
        for case_id in ordered_ids
    )
    before_score = _report_mean_score(before_report)
    after_score = _report_mean_score(after_report)
    score_delta = _delta_value(before_score, after_score)
    before_unknown = _report_unknown_count(before_report)
    after_unknown = _report_unknown_count(after_report)
    return DiffReport(
        before=before_report.meta,
        after=after_report.meta,
        recorded_at=recorded_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        improved_count=sum(
            1 for item in case_diffs if item.classification == "improved"
        ),
        regressed_count=sum(
            1 for item in case_diffs if item.classification == "regressed"
        ),
        unchanged_count=sum(
            1 for item in case_diffs if item.classification == "unchanged"
        ),
        added_count=sum(1 for item in case_diffs if item.classification == "added"),
        removed_count=sum(1 for item in case_diffs if item.classification == "removed"),
        before_pass_rate=before_report.pass_rate,
        after_pass_rate=after_report.pass_rate,
        pass_rate_delta=after_report.pass_rate - before_report.pass_rate,
        cases=case_diffs,
        before_mean_score=before_score,
        after_mean_score=after_score,
        score_delta=score_delta,
        before_unknown_count=before_unknown,
        after_unknown_count=after_unknown,
        pairwise_results=tuple(pairwise_results),
    )


def render_diff_markdown(diff: DiffReport) -> str:
    """将 DiffReport 渲染为人类可读的 Markdown 对比报告。"""
    has_v2_scores = (
        diff.before_mean_score is not None
        or diff.after_mean_score is not None
        or diff.before_unknown_count > 0
        or diff.after_unknown_count > 0
        or any(c.dimension_deltas or c.score_delta is not None for c in diff.cases)
    )
    lines: list[str] = [
        f"# Evaluation Diff: {diff.before.variant} -> {diff.after.variant}",
        "",
        "## Comparison Metadata",
        "",
        f"- **before**: suite=`{diff.before.suite}`, mode=`{diff.before.mode}`, model=`{diff.before.requested_model}`, variant=`{diff.before.variant}`, sha=`{diff.before.git_sha}`, repeats=`{diff.before.repeats}`",
        f"- **after**: suite=`{diff.after.suite}`, mode=`{diff.after.mode}`, model=`{diff.after.requested_model}`, variant=`{diff.after.variant}`, sha=`{diff.after.git_sha}`, repeats=`{diff.after.repeats}`",
        f"- **recorded_at**: `{diff.recorded_at}`",
        "",
        "## Summary KPI",
        "",
        "| before_pass_rate | after_pass_rate | delta | improved | regressed | unchanged | added | removed |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        (
            f"| {diff.before_pass_rate:.1%} "
            f"| {diff.after_pass_rate:.1%} "
            f"| {diff.pass_rate_delta:+.1%} "
            f"| {diff.improved_count} "
            f"| {diff.regressed_count} "
            f"| {diff.unchanged_count} "
            f"| {diff.added_count} "
            f"| {diff.removed_count} |"
        ),
    ]
    if has_v2_scores:
        b_score_str = (
            "-" if diff.before_mean_score is None else f"{diff.before_mean_score:.3f}"
        )
        a_score_str = (
            "-" if diff.after_mean_score is None else f"{diff.after_mean_score:.3f}"
        )
        d_score_str = "-" if diff.score_delta is None else f"{diff.score_delta:+.3f}"
        lines.extend(
            [
                "",
                "| before_mean_score | after_mean_score | score_delta | unknown (before -> after) |",
                "| --- | --- | --- | --- |",
                f"| {b_score_str} | {a_score_str} | {d_score_str} | {diff.before_unknown_count} -> {diff.after_unknown_count} |",
            ]
        )

    lines.extend(
        [
            "",
            "## Case Diffs",
            "",
            (
                "| case_id | suite | classification | before -> after | pass_rate_delta "
                "| score_delta | unknown (b->a) | dimension_deltas "
                "| elapsed_ms_delta | ttft_ms_delta | input_tokens_delta "
                "| peak_ctx_delta | tool_error_delta | reasons |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for case in diff.cases:
        lat_str = (
            "-" if case.elapsed_ms_delta is None else f"{case.elapsed_ms_delta:+.1f} ms"
        )
        ttft_str = (
            "-" if case.ttft_ms_delta is None else f"{case.ttft_ms_delta:+.1f} ms"
        )
        tok_str = (
            "-"
            if case.input_tokens_delta is None
            else f"{case.input_tokens_delta:+.0f}"
        )
        ctx_str = (
            "-"
            if case.peak_context_tokens_delta is None
            else f"{case.peak_context_tokens_delta:+.0f}"
        )
        pass_delta_str = (
            "-" if case.pass_rate_delta is None else f"{case.pass_rate_delta:+.1%}"
        )
        case_score_delta_str = (
            "-" if case.score_delta is None else f"{case.score_delta:+.3f}"
        )
        unknown_pair = f"{case.before_unknown_count}->{case.after_unknown_count}"
        dim_delta_str = (
            ", ".join(f"{k}={v:+.3f}" for k, v in sorted(case.dimension_deltas.items()))
            if case.dimension_deltas
            else "-"
        )
        status_pair = f"{case.before_status or '-'} -> {case.after_status or '-'}"
        reasons_text = "; ".join(case.reasons) if case.reasons else "-"
        lines.append(
            f"| {md_cell(case.case_id)} "
            f"| {md_cell(case.suite)} "
            f"| {md_cell(case.classification)} "
            f"| {md_cell(status_pair)} "
            f"| {md_cell(pass_delta_str)} "
            f"| {md_cell(case_score_delta_str)} "
            f"| {md_cell(unknown_pair)} "
            f"| {md_cell(dim_delta_str)} "
            f"| {md_cell(lat_str)} "
            f"| {md_cell(ttft_str)} "
            f"| {md_cell(tok_str)} "
            f"| {md_cell(ctx_str)} "
            f"| {case.tool_error_delta:+d} "
            f"| {md_cell(reasons_text)} |"
        )
    if diff.pairwise_results:
        lines.extend(
            [
                "",
                "## Pairwise Blinded Judge",
                "",
                "| case_id | repeat | winner | swap_consistent | reason |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for pw in diff.pairwise_results:
            lines.append(
                f"| {md_cell(pw.case_id)} "
                f"| {pw.repeat_index} "
                f"| {md_cell(pw.winner)} "
                f"| {pw.position_swapped_consistent} "
                f"| {md_cell(pw.reason or '-')} |"
            )
    lines.append("")
    return "\n".join(lines)


def _sanitize_tsv_cell(value: object) -> str:
    """清洗 TSV 单元格中的制表符与换行符，保证每行严格保持十列。"""
    return " ".join(str(value).replace("\t", " ").splitlines()).strip()


def append_decision_tsv(
    tsv_path: Path,
    *,
    diff: DiffReport,
    before_report: EvalReport,
    after_report: EvalReport,
    hypothesis: str = "",
    change: str = "",
    verdict: str = "",
    note: str = "",
) -> None:
    """创建缺失台账与 ry-eval 表头，并原子追加一行对比记录（UTF-8）。"""
    resolved = tsv_path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)

    regressed_cases = [
        item.case_id for item in diff.cases if item.classification == "regressed"
    ]
    regression_cell = (
        "none"
        if not regressed_cases
        else f"regressed:{len(regressed_cases)} ({','.join(regressed_cases)})"
    )
    resolved_verdict = verdict.strip() or (
        "reverted"
        if diff.regressed_count > 0
        else ("kept" if diff.improved_count > 0 else "unchanged")
    )
    row_id = f"{diff.after.suite}:{diff.after.variant}@{diff.recorded_at}"
    before_cell = (
        f"{diff.before_pass_rate:.1%} "
        f"({before_report.passed_cases}/{before_report.total_cases})"
    )
    after_cell = (
        f"{diff.after_pass_rate:.1%} "
        f"({after_report.passed_cases}/{after_report.total_cases})"
    )
    delta_cell = f"{diff.pass_rate_delta:+.1%}"
    errors_cell = (
        f"err={after_report.error_count},"
        f"max_req={after_report.max_requests_count},"
        f"tool_err={after_report.tool_error_count}"
    )
    cells = [
        _sanitize_tsv_cell(row_id),
        _sanitize_tsv_cell(hypothesis or "-"),
        _sanitize_tsv_cell(change or "-"),
        _sanitize_tsv_cell(before_cell),
        _sanitize_tsv_cell(after_cell),
        _sanitize_tsv_cell(delta_cell),
        _sanitize_tsv_cell(errors_cell),
        _sanitize_tsv_cell(regression_cell),
        _sanitize_tsv_cell(resolved_verdict),
        _sanitize_tsv_cell(note or "-"),
    ]
    row_line = "\t".join(cells) + "\n"

    existing_text = ""
    if resolved.is_file() and resolved.stat().st_size > 0:
        existing_text = resolved.read_text(encoding="utf-8")
        if existing_text and not existing_text.endswith("\n"):
            existing_text += "\n"
        payload = existing_text + row_line
    else:
        payload = DECISION_TSV_HEADER + "\n" + row_line
    atomic_write_text(resolved, payload)


def compare_reports(
    before_dir: Path,
    after_dir: Path,
    output_dir: Path,
    *,
    decision_tsv: Path | None = None,
    hypothesis: str = "",
    change: str = "",
    verdict: str = "",
    note: str = "",
    pairwise_judge: bool = False,
    judge_client: JudgeClient | None = None,
    judge_config: JudgeConfig | None = None,
) -> DiffReport:
    """对比 Before/After 评估目录，输出 diff.json/diff.md/diff.html 并可选执行盲评成对比较与记录 decision.tsv。"""
    resolved_before = before_dir.resolve()
    resolved_after = after_dir.resolve()
    before_report, before_traces = load_report_directory(resolved_before)
    after_report, after_traces = load_report_directory(resolved_after)

    pairwise_results: tuple[PairwiseComparisonResult, ...] = ()
    if pairwise_judge or judge_client is not None:
        resolved_client = judge_client
        if resolved_client is None:
            cfg = judge_config or JudgeConfig.from_env()
            resolved_client = OpenAIJudgeClient(cfg)
        pairwise_results = _run_pairwise_judge_for_reports(
            before_dir=resolved_before,
            after_dir=resolved_after,
            before_report=before_report,
            after_report=after_report,
            before_traces=before_traces,
            after_traces=after_traces,
            judge_client=resolved_client,
        )

    diff = build_diff_report(
        before_report,
        after_report,
        pairwise_results=pairwise_results,
    )

    resolved_output = output_dir.resolve()
    resolved_output.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        resolved_output / "diff.json", diff.model_dump_json(indent=2) + "\n"
    )
    atomic_write_text(resolved_output / "diff.md", render_diff_markdown(diff))
    atomic_write_text(
        resolved_output / "diff.html",
        render_diff_html(
            diff,
            before_traces,
            after_traces,
            before_report=before_report,
            after_report=after_report,
        ),
    )
    if decision_tsv is not None:
        append_decision_tsv(
            decision_tsv,
            diff=diff,
            before_report=before_report,
            after_report=after_report,
            hypothesis=hypothesis,
            change=change,
            verdict=verdict,
            note=note,
        )
    return diff
