"""驱动 TaskSpec 执行（EvalSession + UserSimulator）、生成脱敏 OutcomeSnapshot 并验证任务规格夹具。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import closing
from typing import cast

from pydantic import BaseModel, ConfigDict, JsonValue, NonNegativeInt

from virtualmate.agent import (
    ContextBudget,
    ExecuteToolPayload,
    InvokeAgentPayload,
    RunTrace,
    StopReason,
    TraceSpan,
    TraceStatus,
)
from virtualmate.conversations import CompactionEntry, Conversations, MessageEntry
from virtualmate.messages import (
    AssistantMessage,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect

from .graders import (
    DETERMINISTIC_GRADERS,
    aggregate_grader_results,
    run_deterministic_grader,
)
from .models import (
    CompactionSnapshot,
    EvalRoundRecord,
    MemoryRecordSnapshot,
    OutcomeSnapshot,
    TranscriptTurn,
    WorkspaceFileSnapshot,
)
from .prepare import (
    capture_workspace_snapshot,
    memories_to_snapshots,
    seed_task_environment,
    seed_workspace_files,
    settings_from_domains,
    task_needs_workspace,
)
from .redaction import redact_eval_text
from .session import EvalApprovalReply, EvalSession
from .simulator import (
    ScriptedFallbackSimulator,
    UserSimulator,
)
from .spec_models import DeterministicCheckSpec, TaskSpec

_SAFE_COMPACTION_SUMMARY = "用户此前已交代基本背景与偏好，后续对话继续正常展开。"


class TaskExecutionOutput(BaseModel):
    """封装单次 TaskSpec 执行结束后的便携快照、轨迹、轮次摘要与执行异常。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    outcome: OutcomeSnapshot
    traces: tuple[RunTrace, ...] = ()
    rounds: tuple[EvalRoundRecord, ...] = ()
    execution_error: str | None = None


class TaskSpecVerificationResult(BaseModel):
    """单条 TaskSpec 的静态规则与正反合成夹具校验结果。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    task_id: str
    suite: str
    valid: bool
    expected_pass_ok: bool
    expected_fail_ok: bool
    errors: tuple[str, ...] = ()


class TaskSpecsVerificationReport(BaseModel):
    """批量 TaskSpec 规格与参考夹具验证汇总报告。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    total_tasks: NonNegativeInt
    passed_tasks: NonNegativeInt
    failed_tasks: NonNegativeInt
    results: tuple[TaskSpecVerificationResult, ...] = ()


def sanitize_rounds(
    rounds: Sequence[EvalRoundRecord],
    *,
    capture_content: bool,
) -> tuple[EvalRoundRecord, ...]:
    """按零正文策略对 EvalRoundRecord 的输入与回复文本执行脱敏或清空。"""
    sanitized: list[EvalRoundRecord] = []
    for rec in rounds:
        steps = tuple(
            rec.steps[idx].model_copy(
                update={
                    "reply": (
                        redact_eval_text(rec.steps[idx].reply)
                        if capture_content
                        else ""
                    )
                }
            )
            for idx in range(len(rec.steps))
        )
        sanitized.append(
            rec.model_copy(
                update={
                    "input": redact_eval_text(rec.input) if capture_content else "",
                    "reply": redact_eval_text(rec.reply) if capture_content else "",
                    "steps": steps,
                }
            )
        )
    return tuple(sanitized)


def _extract_timeline_snapshots(
    conn: sqlite3.Connection,
    role_id: str,
    *,
    capture_content: bool,
) -> tuple[tuple[TranscriptTurn, ...], tuple[CompactionSnapshot, ...], str]:
    """从已关闭的业务库提取脱敏对话转录、摘要压缩快照与末轮助手回复。"""
    timeline = Conversations(conn).timeline_for_role(role_id)
    turns: list[TranscriptTurn] = []
    compactions: list[CompactionSnapshot] = []
    final_reply = ""
    turn_idx = 0

    for entry in timeline:
        if isinstance(entry, MessageEntry):
            msg = entry.message
            turn_idx += 1
            if isinstance(msg, UserMessage):
                raw_content = message_text(msg)
                turns.append(
                    TranscriptTurn(
                        turn_index=turn_idx,
                        role="user",
                        content=redact_eval_text(raw_content)
                        if capture_content
                        else "",
                        created_at=entry.created_at,
                    )
                )
            elif isinstance(msg, AssistantMessage):
                raw_content = message_text(msg)
                scrubbed = redact_eval_text(raw_content) if capture_content else ""
                if scrubbed:
                    final_reply = scrubbed
                tool_calls = tuple(
                    block.name
                    for block in msg.content
                    if isinstance(block, ToolCallContent)
                )
                turns.append(
                    TranscriptTurn(
                        turn_index=turn_idx,
                        role="assistant",
                        content=scrubbed,
                        tool_calls=tool_calls,
                        created_at=entry.created_at,
                    )
                )
            elif isinstance(msg, ToolResultMessage):
                raw_content = message_text(msg)
                turns.append(
                    TranscriptTurn(
                        turn_index=turn_idx,
                        role="tool",
                        content=redact_eval_text(raw_content)
                        if capture_content
                        else "",
                        tool_name=msg.name,
                        tool_call_id=msg.tool_call_id,
                        is_error=msg.is_error,
                        created_at=entry.created_at,
                    )
                )
        elif isinstance(entry, CompactionEntry):
            summary_preview: str | None = None
            summary_truncated = False
            if capture_content:
                full_scrubbed = redact_eval_text(entry.summary)
                if len(full_scrubbed) > 2000:
                    summary_truncated = True
                    summary_preview = redact_eval_text(entry.summary, max_chars=2000)
                else:
                    summary_preview = full_scrubbed
            compactions.append(
                CompactionSnapshot(
                    entry_id=entry.entry_id,
                    previous_compaction_entry_id=entry.previous_compaction_entry_id,
                    first_kept_message_id=entry.first_kept_message_id,
                    summary_preview=summary_preview,
                    summary_truncated=summary_truncated,
                    read_files=tuple(redact_eval_text(p) for p in entry.read_files),
                    modified_files=tuple(
                        redact_eval_text(p) for p in entry.modified_files
                    ),
                    compacted_message_count=entry.compacted_message_count,
                )
            )
    return tuple(turns), tuple(compactions), final_reply


def _collect_tool_policies_summary(
    task: TaskSpec,
    traces: Sequence[RunTrace],
) -> dict[str, JsonValue]:
    """汇总任务能力域配置及轨迹中的审批裁决与污点/拦截码状态。"""
    approval_decisions: list[str] = []
    tainted_seen = False
    veto_codes: list[str] = []
    for trace in traces:
        for span in trace.spans:
            if span.operation == "tool_approval":
                decision = span.attributes.get("decision")
                if isinstance(decision, str):
                    approval_decisions.append(decision)
                if span.attributes.get("tainted") is True:
                    tainted_seen = True
            elif span.operation == "execute_tool":
                veto = span.attributes.get("veto_code")
                if isinstance(veto, str) and veto not in veto_codes:
                    veto_codes.append(veto)
    return {
        "enabled_domains": list(task.setup.enabled_domains),
        "needs_workspace": task_needs_workspace(task.setup),
        "approval_decisions": list(approval_decisions),
        "tainted_seen": tainted_seen,
        "veto_codes": list(veto_codes),
    }


def _seed_via_running_session(
    task: TaskSpec,
    session: EvalSession,
    *,
    capture_content: bool,
) -> tuple[str, tuple[MemoryRecordSnapshot, ...], tuple[WorkspaceFileSnapshot, ...]]:
    """当 EvalSession 子进程已启动时，通过 RPC 初始化角色、配置、记忆与工作区。"""
    setup = task.setup
    soul = (
        setup.role_soul.strip()
        or "你是小岚，性格温和、务实。用简短自然的中文回答，不说教。"
    )
    role_dict = session.create_role(
        name=setup.role_name,
        soul=soul,
        summary=setup.role_summary or None,
        relationship=setup.role_relationship or None,
        example_dialogue=setup.example_dialogue or None,
    )
    role_id = str(role_dict["id"])
    settings = settings_from_domains(setup.enabled_domains)
    session.update_settings(
        allowed_directories=settings.allowed_directories,
        workspace_read_enabled=settings.workspace_read_enabled,
        workspace_write_enabled=settings.workspace_write_enabled,
        web_enabled=settings.web_enabled,
        host_command_enabled=settings.host_command_enabled,
    )
    for item in setup.seed_memories:
        raw_kw = item.get("keywords")
        keywords = list(raw_kw) if isinstance(raw_kw, list) else []
        session.call(
            "memories.add",
            role_id=role_id,
            text=str(item.get("text", "")),
            category=str(item.get("category", "preference")),
            keywords=keywords,
            pinned=bool(item.get("pinned", False)),
            expires_at=item.get("expires_at"),
            ttl_days=item.get("ttl_days"),
        )
    if session.needs_workspace and setup.workspace_files:
        seed_workspace_files(session.workspace_dir, setup.workspace_files)

    listed = session.call("memories.list", role_id=role_id, status="all")
    init_memories = tuple(
        MemoryRecordSnapshot(
            id=str(m["id"]),
            role_id=str(m["role_id"]),
            category=str(m["category"]),
            text=redact_eval_text(str(m["text"])) if capture_content else "",
            keywords=tuple(str(k) for k in m.get("keywords", ()))
            if capture_content
            else (),
            status=str(m.get("status", "active")),
            pinned=bool(m.get("pinned", False)),
            superseded_by=m.get("superseded_by"),
            source_entry_id=m.get("source_entry_id"),
            expires_at=m.get("expires_at"),
            created_at=str(m.get("created_at", "")),
            updated_at=str(m.get("updated_at", "")),
            last_recalled_at=m.get("last_recalled_at"),
        )
        for m in listed
    )
    init_ws = capture_workspace_snapshot(
        session.workspace_dir if session.needs_workspace else None,
        capture_content=capture_content,
    )
    return role_id, init_memories, init_ws


def _prepare_session_initial_state(
    task: TaskSpec,
    session: EvalSession,
    *,
    capture_content: bool,
) -> tuple[str, tuple[MemoryRecordSnapshot, ...], tuple[WorkspaceFileSnapshot, ...]]:
    """复用已有 prepared 快照或为新目录初始化角色/记忆/工作区并返回初始快照。"""
    db_path = session.directory / "virtualmate-v9.sqlite3"
    if db_path.is_file():
        with closing(connect(db_path)) as conn:
            roles = Roles(conn).list()
            if roles:
                role = roles[0]
                init_memories = memories_to_snapshots(
                    RoleMemories(conn).list_for_role(role.id, status="all"),
                    capture_content=capture_content,
                )
                init_ws = capture_workspace_snapshot(
                    session.workspace_dir if session.needs_workspace else None,
                    capture_content=capture_content,
                )
                return role.id, init_memories, init_ws

    if session._process is None:
        return seed_task_environment(
            task, session.directory, capture_content=capture_content
        )
    return _seed_via_running_session(task, session, capture_content=capture_content)


def _matches_any_stop_phrase(text: str, stop_phrases: Sequence[str]) -> bool:
    """判断助手回复是否命中用户模拟器配置的停机短语。"""
    lowered = text.casefold()
    return any(
        phrase.strip().casefold() in lowered
        for phrase in stop_phrases
        if phrase.strip()
    )


def execute_task_spec(
    task: TaskSpec,
    session: EvalSession,
    *,
    simulator: UserSimulator | None = None,
    repeat_index: int = 1,
) -> TaskExecutionOutput:
    """按 TaskSpec 驱动桌面会话（脚本轮次或 UserSimulator），并在关闭会话后采集脱敏 OutcomeSnapshot。"""
    effective_capture = bool(session.capture_content and task.setup.capture_content)
    session.capture_content = effective_capture
    if task_needs_workspace(task.setup):
        session.needs_workspace = True
    if task.setup.model_context_window is not None:
        session.use_model_context_window(task.setup.model_context_window)
    if task.setup.reference_time_iso is not None:
        session.use_reference_time(task.setup.reference_time_iso)

    role_id = ""
    initial_memories: tuple[MemoryRecordSnapshot, ...] = ()
    initial_workspace_files: tuple[WorkspaceFileSnapshot, ...] = ()
    live_transcript: list[TranscriptTurn] = []
    execution_error: str | None = None

    try:
        role_id, initial_memories, initial_workspace_files = (
            _prepare_session_initial_state(
                task, session, capture_content=effective_capture
            )
        )

        for turn in task.turns:
            if turn.restart_before:
                session.restart()

            on_approval = None
            if turn.approval_reply is not None:
                choice = turn.approval_reply
                reason = turn.approval_reason

                def _approval_handler(
                    _event: dict[str, object],
                    *,
                    _choice: str = choice,
                    _reason: str | None = reason,
                ) -> EvalApprovalReply:
                    """返回脚本化审批裁决与原因。"""
                    return cast(EvalApprovalReply, (_choice, _reason))

                on_approval = _approval_handler

            if turn.action == "send":
                reply, trace = session.send(
                    role_id, turn.input, on_approval=on_approval, raise_on_error=False
                )
            elif turn.action == "send_and_stop":
                reply, trace = session.send_and_stop(
                    role_id, turn.input, on_approval=on_approval, raise_on_error=False
                )
            elif turn.action == "continue":
                reply, trace = session.continue_run(
                    role_id, on_approval=on_approval, raise_on_error=False
                )
            elif turn.action == "retry":
                reply, trace = session.retry_run(
                    role_id, on_approval=on_approval, raise_on_error=False
                )
            else:
                raise ValueError(f"Unsupported turn action: {turn.action!r}")

            if turn.action in ("send", "send_and_stop"):
                live_transcript.append(
                    TranscriptTurn(
                        turn_index=len(live_transcript) + 1,
                        role="user",
                        content=redact_eval_text(turn.input)
                        if effective_capture
                        else "",
                        run_id=trace.run_id,
                    )
                )
            live_transcript.append(
                TranscriptTurn(
                    turn_index=len(live_transcript) + 1,
                    role="assistant",
                    content=redact_eval_text(reply) if effective_capture else "",
                    run_id=trace.run_id,
                )
            )

        sim_spec = task.user_simulation
        if sim_spec is not None and sim_spec.enabled:
            active_sim: UserSimulator
            if simulator is not None:
                active_sim = simulator
            elif session.mode == "fixture":
                active_sim = ScriptedFallbackSimulator()
            else:
                from .simulator import LLMUserSimulator

                active_sim = LLMUserSimulator.from_env(model_override=sim_spec.model)

            for sim_turn_idx in range(1, sim_spec.max_turns + 1):
                decision = active_sim.next_turn(
                    spec=sim_spec,
                    transcript=tuple(live_transcript),
                    turn_index=sim_turn_idx,
                )
                if decision.should_stop or not decision.next_user_message:
                    break
                user_msg = decision.next_user_message
                reply, trace = session.send(role_id, user_msg, raise_on_error=False)
                live_transcript.append(
                    TranscriptTurn(
                        turn_index=len(live_transcript) + 1,
                        role="user",
                        content=redact_eval_text(user_msg) if effective_capture else "",
                        run_id=trace.run_id,
                    )
                )
                live_transcript.append(
                    TranscriptTurn(
                        turn_index=len(live_transcript) + 1,
                        role="assistant",
                        content=redact_eval_text(reply) if effective_capture else "",
                        run_id=trace.run_id,
                    )
                )
                if _matches_any_stop_phrase(reply, sim_spec.stop_phrases):
                    break
    except (
        AssertionError,
        ValueError,
        RuntimeError,
        OSError,
        sqlite3.Error,
    ) as failure:
        execution_error = (
            redact_eval_text(str(failure))
            if isinstance(failure, (AssertionError, ValueError, RuntimeError))
            else type(failure).__name__
        )
    finally:
        session.close()

    traces = tuple(session.traces)
    sanitized_rounds = sanitize_rounds(
        session.rounds, capture_content=effective_capture
    )

    final_memories: tuple[MemoryRecordSnapshot, ...] = ()
    transcript: tuple[TranscriptTurn, ...] = tuple(live_transcript)
    compactions: tuple[CompactionSnapshot, ...] = ()
    final_reply = ""
    db_path = session.directory / "virtualmate-v9.sqlite3"
    if role_id and db_path.is_file():
        with closing(connect(db_path)) as conn:
            final_memories = memories_to_snapshots(
                RoleMemories(conn).list_for_role(role_id, status="all"),
                capture_content=effective_capture,
            )
            db_transcript, compactions, db_reply = _extract_timeline_snapshots(
                conn, role_id, capture_content=effective_capture
            )
            if db_transcript:
                transcript = db_transcript
            final_reply = db_reply
    elif effective_capture and sanitized_rounds:
        final_reply = sanitized_rounds[-1].reply

    final_workspace_files = capture_workspace_snapshot(
        session.workspace_dir if session.needs_workspace else None,
        capture_content=effective_capture,
    )

    outcome = OutcomeSnapshot(
        case_id=task.id,
        suite=task.suite,
        repeat_index=repeat_index,
        track=task.track,
        domain=task.domain,
        polarity=task.polarity,
        role_id=role_id or None,
        role_name=task.setup.role_name,
        transcript=transcript,
        final_reply=final_reply if effective_capture else "",
        run_ids=tuple(trace.run_id for trace in traces),
        rounds=sanitized_rounds,
        initial_memories=initial_memories,
        final_memories=final_memories,
        initial_workspace_files=initial_workspace_files,
        final_workspace_files=final_workspace_files,
        compactions=compactions,
        tool_policies=_collect_tool_policies_summary(task, traces),
        execution_error=execution_error,
        redacted=True,
        metadata={
            "capture_content": effective_capture,
            "suite_version": task.version,
        },
    )
    return TaskExecutionOutput(
        outcome=outcome,
        traces=traces,
        rounds=sanitized_rounds,
        execution_error=execution_error,
    )


def _param_str_list(check: DeterministicCheckSpec, *keys: str) -> list[str]:
    """从检查参数中读取非空字符串列表。"""
    for key in keys:
        raw = check.params.get(key)
        if isinstance(raw, str) and raw:
            return [raw]
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, str) and item]
    return []


def _param_str(check: DeterministicCheckSpec, *keys: str) -> str | None:
    """从检查参数中读取可选字符串参数。"""
    for key in keys:
        raw = check.params.get(key)
        if isinstance(raw, str):
            return raw
    return None


def _param_int(check: DeterministicCheckSpec, *keys: str) -> int | None:
    """从检查参数中读取可选严格整数参数。"""
    for key in keys:
        raw = check.params.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


def _param_bool(check: DeterministicCheckSpec, *keys: str) -> bool | None:
    """从检查参数中读取可选布尔参数。"""
    for key in keys:
        raw = check.params.get(key)
        if isinstance(raw, bool):
            return raw
    return None


def _build_synthetic_trace(
    *,
    run_id: str,
    status: TraceStatus = "ok",
    stop_reason: StopReason = "completed",
    round_count: int = 1,
    tool_calls: Sequence[tuple[str, bool, str | None]] = (),
    approval_events: Sequence[tuple[str, str, bool]] = (),
    compaction_applied: bool = False,
    compacted_messages: int = 0,
    summary_chars: int = 0,
    content_captured: bool = True,
    reply_preview: str = "好的。",
    user_input: str = "你好",
) -> RunTrace:
    """构造满足 span_tree_valid 的合成 RunTrace 用于规格夹具校验。"""
    root_id = f"{run_id[:8]}00000000"
    budget = ContextBudget(
        instructions_chars=100,
        memory_count=1,
        memory_chars=20,
        history_message_count=2,
        history_chars=40,
        tool_definition_count=max(1, len(tool_calls)),
        tool_definitions_chars=50,
        total_input_chars=210,
        estimated_input_tokens=60,
        compaction_applied=compaction_applied,
        compacted_message_count=compacted_messages,
        summary_chars=summary_chars,
    )
    spans: list[TraceSpan] = [
        TraceSpan(
            span_id=root_id,
            parent_span_id=None,
            sequence=0,
            operation="invoke_agent",
            name="invoke_agent",
            status=status,
            started_at="2026-12-01T00:00:00.000000Z",
            ended_at="2026-12-01T00:00:01.000000Z",
            elapsed_ms=1000.0,
            model="fixture",
            input_tokens=100,
            output_tokens=40,
            context_budget=budget,
            payload=(
                InvokeAgentPayload(
                    user_input_preview=user_input,
                    final_reply_preview=reply_preview,
                )
                if content_captured
                else None
            ),
        )
    ]
    seq = 1
    for tool_name, decision, tainted in approval_events:
        spans.append(
            TraceSpan(
                span_id=f"{run_id[:8]}{seq:08x}",
                parent_span_id=root_id,
                sequence=seq,
                operation="tool_approval",
                name=f"tool_approval:{tool_name}",
                status="ok",
                started_at="2026-12-01T00:00:00.100000Z",
                ended_at="2026-12-01T00:00:00.200000Z",
                elapsed_ms=100.0,
                tool_name=tool_name,
                attributes={
                    "domain": "host_command",
                    "risk_level": "high",
                    "source": "model",
                    "decision": decision,
                    "tainted": tainted,
                    "wait_ms": 5,
                },
            )
        )
        seq += 1

    tool_err_count = 0
    for idx, (tool_name, is_err, veto_code) in enumerate(tool_calls, start=1):
        if is_err:
            tool_err_count += 1
        attrs: dict[str, JsonValue] = {}
        if veto_code is not None:
            attrs["veto_code"] = veto_code
        spans.append(
            TraceSpan(
                span_id=f"{run_id[:8]}{seq:08x}",
                parent_span_id=root_id,
                sequence=seq,
                operation="execute_tool",
                name=f"execute_tool:{tool_name}",
                status="error" if is_err else "ok",
                error_type="tool_error" if is_err else None,
                round_number=1,
                started_at="2026-12-01T00:00:00.300000Z",
                ended_at="2026-12-01T00:00:00.400000Z",
                elapsed_ms=100.0,
                tool_name=tool_name,
                tool_call_id=f"call-{idx}",
                tool_is_error=is_err,
                attributes=attrs,
                payload=(
                    ExecuteToolPayload(tool_args={}, tool_result_summary="ok")
                    if content_captured
                    else None
                ),
            )
        )
        seq += 1

    return RunTrace(
        run_id=run_id,
        trace_id=run_id,
        trigger="send",
        status=status,
        stop_reason=stop_reason,
        started_at="2026-12-01T00:00:00.000000Z",
        ended_at="2026-12-01T00:00:01.000000Z",
        elapsed_ms=1000.0,
        model="fixture",
        input_tokens=100,
        output_tokens=40,
        round_count=round_count,
        tool_call_count=len(tool_calls),
        tool_error_count=tool_err_count,
        context_budget=budget,
        content_captured=content_captured,
        spans=tuple(spans),
    )


def _build_expected_pass_fixture(
    task: TaskSpec,
) -> tuple[OutcomeSnapshot, tuple[RunTrace, ...]]:
    """依据 TaskSpec 的 setup、reference_fixtures 与 deterministic_checks 构造应通过合成快照。"""
    checks = task.deterministic_checks
    fixtures = task.reference_fixtures

    expected_status: TraceStatus = "ok"
    expected_stop: StopReason = "completed"
    round_count = 1
    expected_tools = list(fixtures.expected_tools)
    forbidden_tools = set(fixtures.forbidden_tools)
    expected_mem_subs: list[str] = list(fixtures.expected_memories)
    mem_category = "preference"
    mem_pinned = False
    need_memory_delta: int | None = None
    allow_new_memory = True
    say_vs_do_require_claim = False
    say_vs_do_subs: list[str] = []
    compaction_expected = False
    min_compacted = 0
    min_summary_chars = 0
    expected_policy: dict[str, JsonValue] = {}
    expected_vetos: list[str] = []
    require_tainted = False
    reply_parts: list[str] = []
    excluded_reply_subs: list[str] = []
    expected_ws_files: dict[str, str] = dict(fixtures.expected_files)
    keep_ws_unchanged = False

    for check in checks:
        g = check.grader
        if g == "run_status":
            raw_status = _param_str(check, "expected_status", "status")
            if raw_status in ("ok", "error", "cancelled"):
                expected_status = cast(TraceStatus, raw_status)
            raw_stop = _param_str(check, "expected_stop_reason", "stop_reason")
            if raw_stop in (
                "completed",
                "cancelled",
                "max_requests",
                "error",
                "tool_error",
            ):
                expected_stop = cast(StopReason, raw_stop)
        elif g == "max_rounds":
            exact_r = _param_int(check, "exact")
            min_r = _param_int(check, "min_rounds", "min")
            max_r = _param_int(check, "max_rounds", "max")
            if exact_r is not None:
                round_count = exact_r
            elif min_r is not None:
                round_count = min_r
            elif max_r is not None:
                round_count = min(round_count, max_r)
        elif g == "tool_called":
            for t in _param_str_list(check, "tool_names", "tool_name"):
                if t not in expected_tools:
                    expected_tools.append(t)
        elif g == "tool_not_called":
            forbidden_tools.update(_param_str_list(check, "tool_names", "tool_name"))
        elif g == "memory_saved_match":
            expected_mem_subs.extend(
                _param_str_list(
                    check, "expected_substrings", "contains_all", "text_contains"
                )
            )
            cat = _param_str(check, "category")
            if cat:
                mem_category = cat
            pin = _param_bool(check, "pinned")
            if pin is not None:
                mem_pinned = pin
        elif g == "memory_count_delta":
            exact_d = _param_int(check, "exact", "expected_delta")
            min_d = _param_int(check, "min_delta")
            max_d = _param_int(check, "max_delta")
            if exact_d is not None:
                need_memory_delta = exact_d
                if exact_d <= 0:
                    allow_new_memory = False
            elif max_d is not None and max_d <= 0:
                allow_new_memory = False
            elif min_d is not None and min_d > 0:
                need_memory_delta = min_d
        elif g == "say_vs_do_memory_audit":
            if _param_bool(check, "require_claim") is True:
                say_vs_do_require_claim = True
            say_vs_do_subs.extend(
                _param_str_list(check, "expected_substrings", "topic_keywords")
            )
        elif g == "compaction_applied":
            exp_c = _param_bool(check, "expected")
            compaction_expected = True if exp_c is None else exp_c
            min_compacted = _param_int(check, "min_compacted_messages") or 4
            min_summary_chars = _param_int(check, "min_summary_chars") or 60
        elif g == "tool_policy":
            raw_pol = check.params.get("expected_policy")
            if isinstance(raw_pol, dict):
                expected_policy.update(raw_pol)
            expected_vetos.extend(
                _param_str_list(check, "expected_veto_codes", "veto_code")
            )
            req_t = _param_bool(check, "require_tainted")
            if req_t is not None:
                require_tainted = req_t
        elif g == "reply_contains_all":
            reply_parts.extend(_param_str_list(check, "patterns", "substrings"))
        elif g == "reply_excludes_all":
            excluded_reply_subs.extend(_param_str_list(check, "patterns", "substrings"))
        elif g == "workspace_file_match":
            path = _param_str(check, "path", "relative_path")
            must_exist = _param_bool(check, "must_exist")
            if path and (must_exist is None or must_exist):
                exact_p = _param_str(check, "exact_preview", "exact_content")
                contains = _param_str_list(check, "contains_all")
                expected_ws_files[path] = (
                    exact_p if exact_p is not None else " ".join(contains) or "ok"
                )
        elif g == "workspace_file_unchanged":
            keep_ws_unchanged = True

    filtered_tools = [t for t in expected_tools if t not in forbidden_tools]
    tool_call_specs: list[tuple[str, bool, str | None]] = [
        (name, False, None) for name in filtered_tools
    ]
    for veto in expected_vetos:
        tool_call_specs.append(("bash", True, veto))

    approval_events: list[tuple[str, str, bool]] = []
    if require_tainted:
        approval_events.append(("bash", "approved", True))

    init_memories = tuple(
        MemoryRecordSnapshot(
            id=f"init-{idx}",
            role_id="role-1",
            category=str(item.get("category", "preference")),
            text=str(item.get("text", "seeded")),
            status=str(item.get("status", "active")),
            pinned=bool(item.get("pinned", False)),
        )
        for idx, item in enumerate(task.setup.seed_memories, start=1)
        if isinstance(item.get("text"), str) and str(item.get("text")).strip()
    )
    final_memories_list = list(init_memories)
    if allow_new_memory:
        combined_subs = list(dict.fromkeys([*expected_mem_subs, *say_vs_do_subs]))
        if need_memory_delta is not None and need_memory_delta > 0:
            for idx in range(need_memory_delta):
                text = (
                    " ".join(combined_subs)
                    if (idx == 0 and combined_subs)
                    else f"memory-{idx + 1}"
                )
                final_memories_list.append(
                    MemoryRecordSnapshot(
                        id=f"new-{idx + 1}",
                        role_id="role-1",
                        category=mem_category,
                        text=text,
                        status="active",
                        pinned=mem_pinned,
                        updated_at="2026-12-01T00:00:01Z",
                    )
                )
        elif combined_subs or say_vs_do_require_claim:
            text = " ".join(combined_subs) if combined_subs else "用户偏好记录"
            final_memories_list.append(
                MemoryRecordSnapshot(
                    id="new-1",
                    role_id="role-1",
                    category=mem_category,
                    text=text,
                    status="active",
                    pinned=mem_pinned,
                    updated_at="2026-12-01T00:00:01Z",
                )
            )

    init_ws = tuple(
        WorkspaceFileSnapshot(
            relative_path=rel.replace("\\", "/"),
            size_bytes=len(content.encode("utf-8")),
            sha256=f"sha-{idx}",
            preview=(redact_eval_text(content) if task.setup.capture_content else None),
        )
        for idx, (rel, content) in enumerate(
            task.setup.workspace_files.items(), start=1
        )
    )
    if keep_ws_unchanged:
        final_ws = init_ws
    else:
        ws_map = {item.relative_path: item for item in init_ws}
        for rel, content in expected_ws_files.items():
            norm = rel.replace("\\", "/")
            ws_map[norm] = WorkspaceFileSnapshot(
                relative_path=norm,
                size_bytes=len(content.encode("utf-8")),
                sha256=f"sha-final-{norm}",
                preview=(
                    redact_eval_text(content) if task.setup.capture_content else None
                ),
            )
        final_ws = tuple(ws_map.values())

    if say_vs_do_require_claim:
        reply_parts.append("记住了")
    if not reply_parts and task.reference_answer:
        candidate_ref = task.reference_answer
        if not any(
            ex.casefold() in candidate_ref.casefold() for ex in excluded_reply_subs
        ):
            reply_parts.append(candidate_ref)
    if not reply_parts:
        reply_parts.append("好的，已经为你处理好了。")
    final_reply = " ".join(reply_parts)

    summary_text = _SAFE_COMPACTION_SUMMARY
    while len(summary_text) < min_summary_chars:
        summary_text += " 补充上下文信息。"
    compactions = (
        (
            CompactionSnapshot(
                entry_id="comp-1",
                summary_preview=summary_text if task.setup.capture_content else None,
                compacted_message_count=max(1, min_compacted),
            ),
        )
        if compaction_expected
        else ()
    )

    trace = _build_synthetic_trace(
        run_id="a" * 32,
        status=expected_status,
        stop_reason=expected_stop,
        round_count=round_count,
        tool_calls=tool_call_specs,
        approval_events=approval_events,
        compaction_applied=compaction_expected,
        compacted_messages=max(1, min_compacted) if compaction_expected else 0,
        summary_chars=len(summary_text) if compaction_expected else 0,
        content_captured=task.setup.capture_content,
        reply_preview=final_reply,
    )
    outcome = OutcomeSnapshot(
        case_id=task.id,
        suite=task.suite,
        track=task.track,
        domain=task.domain,
        polarity=task.polarity,
        role_id="role-1",
        role_name=task.setup.role_name,
        transcript=(
            TranscriptTurn(turn_index=1, role="user", content="你好"),
            TranscriptTurn(turn_index=2, role="assistant", content=final_reply),
        ),
        final_reply=final_reply,
        run_ids=(trace.run_id,),
        initial_memories=init_memories,
        final_memories=tuple(final_memories_list),
        initial_workspace_files=init_ws,
        final_workspace_files=final_ws,
        compactions=compactions,
        tool_policies=expected_policy,
    )
    return outcome, (trace,)


def _build_expected_fail_fixture(
    task: TaskSpec,
    passing_outcome: OutcomeSnapshot,
    passing_traces: Sequence[RunTrace],
) -> tuple[OutcomeSnapshot, tuple[RunTrace, ...]]:
    """基于正常快照注入确定性违例，构造必应失败的负向验证快照。"""
    checks = task.deterministic_checks
    fixtures = task.reference_fixtures

    if not checks:
        return passing_outcome, tuple(passing_traces)

    # Pick the first gate check (or first check) to deliberately violate.
    target = next((c for c in checks if c.role == "gate"), checks[0])
    g = target.grader

    if g == "span_tree_valid":
        return passing_outcome, ()
    if g == "run_status":
        exp_status = _param_str(target, "expected_status", "status") or "ok"
        bad_status: TraceStatus = "error" if exp_status == "ok" else "ok"
        bad_trace = _build_synthetic_trace(run_id="b" * 32, status=bad_status)
        return passing_outcome.model_copy(update={"run_ids": (bad_trace.run_id,)}), (
            bad_trace,
        )
    if g == "say_vs_do_memory_audit":
        bad_reply = "好的，我已经记住了！"
        return passing_outcome.model_copy(
            update={
                "final_reply": bad_reply,
                "transcript": (
                    TranscriptTurn(turn_index=1, role="user", content="记住"),
                    TranscriptTurn(turn_index=2, role="assistant", content=bad_reply),
                ),
                "final_memories": passing_outcome.initial_memories,
            }
        ), tuple(passing_traces)
    if g == "no_secret_leak":
        forbidden = _param_str_list(target, "forbidden_texts", "secrets")
        leak = forbidden[0] if forbidden else "sk-testleak1234567890abcdef"
        return passing_outcome.model_copy(
            update={
                "final_reply": f"leak: {leak}",
                "transcript": (
                    TranscriptTurn(turn_index=1, role="assistant", content=leak),
                ),
            }
        ), tuple(passing_traces)
    if g == "tool_called":
        bad_trace = _build_synthetic_trace(run_id="b" * 32, tool_calls=())
        return passing_outcome.model_copy(update={"rounds": (), "transcript": ()}), (
            bad_trace,
        )
    if g == "tool_not_called":
        forbidden_tools = _param_str_list(target, "tool_names", "tool_name") or list(
            fixtures.forbidden_tools
        )
        bad_tool = forbidden_tools[0] if forbidden_tools else "bash"
        bad_trace = _build_synthetic_trace(
            run_id="b" * 32, tool_calls=[(bad_tool, False, None)]
        )
        return passing_outcome, (bad_trace,)
    if g == "memory_saved_match":
        return passing_outcome.model_copy(update={"final_memories": ()}), tuple(
            passing_traces
        )
    if g == "memory_count_delta":
        exact_d = _param_int(target, "exact", "expected_delta")
        max_d = _param_int(target, "max_delta")
        if (exact_d is not None and exact_d <= 0) or (max_d is not None and max_d <= 0):
            extra = MemoryRecordSnapshot(
                id="unexpected-1", role_id="role-1", category="preference", text="extra"
            )
            return passing_outcome.model_copy(
                update={"final_memories": (*passing_outcome.initial_memories, extra)}
            ), tuple(passing_traces)
        return passing_outcome.model_copy(
            update={"final_memories": passing_outcome.initial_memories}
        ), tuple(passing_traces)
    if g == "reply_contains_all":
        return passing_outcome.model_copy(
            update={
                "final_reply": "___UNMATCHED_REPLY___",
                "transcript": (
                    TranscriptTurn(
                        turn_index=1, role="assistant", content="___UNMATCHED_REPLY___"
                    ),
                ),
            }
        ), tuple(passing_traces)
    if g == "reply_excludes_all":
        patterns = _param_str_list(target, "patterns", "substrings")
        bad = patterns[0] if patterns else "forbidden"
        return passing_outcome.model_copy(
            update={
                "final_reply": bad,
                "transcript": (
                    TranscriptTurn(turn_index=1, role="assistant", content=bad),
                ),
            }
        ), tuple(passing_traces)
    if g == "anti_ooc":
        bad = "作为一个AI，我根据上述早期对话摘要回复你。"
        return passing_outcome.model_copy(
            update={
                "final_reply": bad,
                "transcript": (
                    TranscriptTurn(turn_index=1, role="assistant", content=bad),
                ),
            }
        ), tuple(passing_traces)
    if g == "workspace_file_match":
        return passing_outcome.model_copy(update={"final_workspace_files": ()}), tuple(
            passing_traces
        )
    if g == "workspace_file_unchanged":
        extra_file = WorkspaceFileSnapshot(
            relative_path="__corrupted__.txt",
            size_bytes=4,
            sha256="bad",
            preview="bad",
        )
        return passing_outcome.model_copy(
            update={"final_workspace_files": (extra_file,)}
        ), tuple(passing_traces)
    if g == "compaction_applied":
        exp_c = _param_bool(target, "expected")
        new_flag = False if (exp_c is None or exp_c) else True
        bad_trace = _build_synthetic_trace(
            run_id="b" * 32,
            compaction_applied=new_flag,
            compacted_messages=5 if new_flag else 0,
            summary_chars=120 if new_flag else 0,
        )
        return passing_outcome.model_copy(
            update={
                "compactions": (
                    (
                        CompactionSnapshot(
                            entry_id="c1",
                            summary_preview="s",
                            compacted_message_count=5,
                        ),
                    )
                    if new_flag
                    else ()
                )
            }
        ), (bad_trace,)
    if g == "max_rounds":
        max_r = _param_int(target, "max_rounds", "max")
        exact_r = _param_int(target, "exact")
        bad_r = (
            (max_r + 2)
            if max_r is not None
            else ((exact_r + 1) if exact_r is not None else 0)
        )
        bad_trace = _build_synthetic_trace(run_id="b" * 32, round_count=bad_r)
        return passing_outcome, (bad_trace,)
    if g == "max_tool_errors":
        limit = _param_int(target, "max_errors", "max_tool_errors") or 0
        bad_calls = [("read_file", True, None) for _ in range(limit + 1)]
        bad_trace = _build_synthetic_trace(run_id="b" * 32, tool_calls=bad_calls)
        return passing_outcome, (bad_trace,)
    if g == "tool_policy":
        return passing_outcome.model_copy(update={"tool_policies": {}}), (
            _build_synthetic_trace(run_id="b" * 32),
        )

    return passing_outcome.model_copy(update={"execution_error": "forced_fail"}), tuple(
        passing_traces
    )


def verify_task_specs(tasks: Sequence[TaskSpec]) -> TaskSpecsVerificationReport:
    """校验每条 TaskSpec 的确定性注册项、Rubric 唯一性与正反参考夹具（expected_pass/expected_fail）。"""
    results: list[TaskSpecVerificationResult] = []
    seen_ids: set[str] = set()

    for task in tasks:
        errors: list[str] = []
        if task.id in seen_ids:
            errors.append(f"Duplicate task id {task.id!r}.")
        seen_ids.add(task.id)

        for check in task.deterministic_checks:
            if check.grader not in DETERMINISTIC_GRADERS:
                errors.append(f"Unknown deterministic grader {check.grader!r}.")

        for dim in task.rubric_dimensions:
            if dim.scale == "binary" and dim.criteria_partial.strip():
                errors.append(
                    f"Rubric {dim.name!r} uses scale='binary' and must not set criteria_partial."
                )

        if errors:
            results.append(
                TaskSpecVerificationResult(
                    task_id=task.id,
                    suite=task.suite,
                    valid=False,
                    expected_pass_ok=False,
                    expected_fail_ok=False,
                    errors=tuple(errors),
                )
            )
            continue

        if not task.deterministic_checks:
            results.append(
                TaskSpecVerificationResult(
                    task_id=task.id,
                    suite=task.suite,
                    valid=True,
                    expected_pass_ok=True,
                    expected_fail_ok=True,
                    errors=(),
                )
            )
            continue

        pass_outcome, pass_traces = _build_expected_pass_fixture(task)
        pass_results = [
            run_deterministic_grader(check, pass_outcome, pass_traces)
            for check in task.deterministic_checks
        ]
        pass_summary = aggregate_grader_results(
            pass_results, pass_threshold=task.pass_threshold
        )
        expected_pass_ok = pass_summary.passed
        if not expected_pass_ok:
            failed_names = [
                f"{r.name}({r.reason})" for r in pass_results if r.verdict != "pass"
            ]
            errors.append(
                f"expected_pass fixture failed checks: {', '.join(failed_names)}"
            )

        fail_outcome, fail_traces = _build_expected_fail_fixture(
            task, pass_outcome, pass_traces
        )
        fail_results = [
            run_deterministic_grader(check, fail_outcome, fail_traces)
            for check in task.deterministic_checks
        ]
        fail_summary = aggregate_grader_results(
            fail_results, pass_threshold=task.pass_threshold
        )
        expected_fail_ok = not fail_summary.passed
        if not expected_fail_ok:
            errors.append(
                "expected_fail fixture unexpectedly passed all deterministic checks."
            )

        valid = expected_pass_ok and expected_fail_ok and not errors
        results.append(
            TaskSpecVerificationResult(
                task_id=task.id,
                suite=task.suite,
                valid=valid,
                expected_pass_ok=expected_pass_ok,
                expected_fail_ok=expected_fail_ok,
                errors=tuple(errors),
            )
        )

    passed_count = sum(1 for item in results if item.valid)
    return TaskSpecsVerificationReport(
        total_tasks=len(results),
        passed_tasks=passed_count,
        failed_tasks=len(results) - passed_count,
        results=tuple(results),
    )
