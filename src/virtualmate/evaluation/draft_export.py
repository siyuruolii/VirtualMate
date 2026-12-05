"""从本地 traces.sqlite3 只读提取脱敏运行轨迹，生成可直接校验编辑的 TOML TaskSpec 草稿。"""

from __future__ import annotations

import json
import re
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

from virtualmate.agent import RunTrace, TraceStatus
from virtualmate.traces import TraceStore

from .io_utils import atomic_write_text
from .redaction import redact_eval_text
from .spec_models import TaskSpec

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WORKSPACE_TOOLS = frozenset(
    {
        "list_dir",
        "glob",
        "read_file",
        "grep",
        "write_file",
        "edit_file",
        "delete_file",
        "bash",
    }
)
_MEMORY_TOOLS = frozenset(
    {"save_memory", "archive_memory", "search_memories", "search_history"}
)


def _toml_quote(value: str) -> str:
    """将任意 Python 字符串转义为严格合法的 TOML v1.0.0 基本字符串字面量。"""
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _toml_str_list(items: list[str]) -> str:
    """将字符串列表格式化为单行 TOML 数组字面量。"""
    return "[" + ", ".join(_toml_quote(item) for item in items) + "]"


def _sanitize_task_id(raw: str) -> str:
    """将 run_id 规范化为合法的 TOML TaskSpec.id。"""
    cleaned = _SAFE_ID_RE.sub("-", raw).strip("-")
    return cleaned or "draft-task"


def _extract_trace_fields(
    trace: RunTrace,
) -> tuple[str | None, str | None, list[str], list[str]]:
    """从单条 RunTrace 提取并脱敏用户输入、最终回复、已调用工具及错误摘要。"""
    user_input: str | None = None
    final_reply: str | None = None
    tools_called: list[str] = []
    seen_tools: set[str] = set()
    error_notes: list[str] = []

    for span in sorted(trace.spans, key=lambda s: s.sequence):
        payload = span.payload
        if span.operation == "invoke_agent" and payload is not None:
            raw_in = getattr(payload, "user_input_preview", None)
            raw_out = getattr(payload, "final_reply_preview", None)
            if isinstance(raw_in, str) and raw_in.strip() and user_input is None:
                user_input = redact_eval_text(raw_in.strip(), max_chars=2000)
            if isinstance(raw_out, str) and raw_out.strip() and final_reply is None:
                final_reply = redact_eval_text(raw_out.strip(), max_chars=2000)
        elif span.operation == "context" and payload is not None:
            raw_ctx_in = getattr(payload, "user_input_preview", None)
            if (
                isinstance(raw_ctx_in, str)
                and raw_ctx_in.strip()
                and user_input is None
            ):
                user_input = redact_eval_text(raw_ctx_in.strip(), max_chars=2000)
        elif span.operation == "chat" and payload is not None:
            raw_chat_reply = getattr(payload, "reply_preview", None)
            if isinstance(raw_chat_reply, str) and raw_chat_reply.strip():
                final_reply = redact_eval_text(raw_chat_reply.strip(), max_chars=2000)
        elif span.operation == "execute_tool":
            if span.tool_name and span.tool_name not in seen_tools:
                seen_tools.add(span.tool_name)
                tools_called.append(span.tool_name)
            if span.tool_is_error or span.status == "error":
                err_tag = span.error_type or "tool_error"
                error_notes.append(f"{span.tool_name or 'tool'}:{err_tag}")

    return user_input, final_reply, tools_called, error_notes


def _infer_domain_and_capabilities(
    tools_called: list[str],
) -> tuple[str, list[str], bool]:
    """根据轨迹调用的工具集合推断 TaskSpec.domain、enabled_domains 与 needs_workspace。"""
    tool_set = set(tools_called)
    uses_workspace = bool(tool_set & _WORKSPACE_TOOLS)
    uses_memory = bool(tool_set & _MEMORY_TOOLS)

    domains: list[str] = ["core", "memory"]
    if uses_workspace:
        domains.append("workspace_read")
        if tool_set & {"write_file", "edit_file", "delete_file"}:
            domains.append("workspace_write")
    if "web_fetch" in tool_set:
        domains.append("web")

    if uses_memory:
        task_domain = "memory"
    elif uses_workspace:
        task_domain = "workspace"
    elif tools_called:
        task_domain = "tools"
    else:
        task_domain = "general"
    return task_domain, domains, uses_workspace


def _build_draft_toml_text(trace: RunTrace) -> tuple[str, str]:
    """将脱敏后的 RunTrace 格式化为严格通过 TaskSpec 校验的 TOML 草稿文本与 task_id。"""
    user_input, final_reply, tools_called, error_notes = _extract_trace_fields(trace)
    is_metadata_only = (not trace.content_captured) or (user_input is None)

    task_id = _sanitize_task_id(f"draft-{trace.run_id[:12]}")
    task_domain, enabled_domains, needs_workspace = _infer_domain_and_capabilities(
        tools_called
    )
    polarity = "boundary" if trace.status in ("error", "cancelled") else "positive"
    turn_action = "send_and_stop" if trace.status == "cancelled" else "send"

    if is_metadata_only:
        title = f"<TODO: title for {trace.status} trace {trace.run_id[:12]}>"
        description = (
            f"<TODO: describe failure/behavior for metadata-only trace "
            f"run_id={trace.run_id[:12]} status={trace.status} stop_reason={trace.stop_reason}>"
        )
        turn_input = "<TODO: fill user input (source trace was metadata-only, content_captured=false)>"
        ref_answer = "<TODO: fill expected reference answer>"
        skeleton_comment = (
            "# NOTE: Source trace was metadata-only (content_captured=false). "
            "Fill <TODO> placeholders before running.\n"
        )
    else:
        assert user_input is not None
        title = redact_eval_text(
            f"Draft from trace {trace.run_id[:12]} ({trace.status}/{trace.stop_reason})",
            max_chars=120,
        )
        summary_err = f" tools_errors={','.join(error_notes)}" if error_notes else ""
        description = redact_eval_text(
            f"<TODO: refine expected behavior> Exported from run {trace.run_id[:12]} "
            f"(status={trace.status}, stop_reason={trace.stop_reason}{summary_err}).",
            max_chars=500,
        )
        turn_input = user_input
        ref_answer = (
            final_reply
            if final_reply is not None
            else "<TODO: fill expected reference answer>"
        )
        skeleton_comment = ""

    lines: list[str] = [
        f"# Auto-exported TaskSpec draft from trace run_id={trace.run_id[:12]} ({trace.started_at})",
        f"# Source status={trace.status}, stop_reason={trace.stop_reason}, model={redact_eval_text(trace.model or 'unknown')}",
    ]
    if skeleton_comment:
        lines.append(skeleton_comment.rstrip())
    lines.extend(
        [
            "schema_version = 2",
            f"id = {_toml_quote(task_id)}",
            'suite = "capability"',
            'version = "v1"',
            f"title = {_toml_quote(title)}",
            f"description = {_toml_quote(description)}",
            'track = "capability"',
            f"domain = {_toml_quote(task_domain)}",
            f"polarity = {_toml_quote(polarity)}",
            'reliability_metric = "pass_at_k"',
            "pass_threshold = 0.75",
            'modes = ["real"]',
            'tags = ["draft", "exported-from-trace"]',
            f"reference_answer = {_toml_quote(ref_answer)}",
            'human_review_prompts = ["<TODO: verify expected reply and tool/memory side effects>"]',
            "",
            "[setup]",
            'role_name = "小岚"',
            'role_soul = "<TODO: optional role soul override>"',
            f"enabled_domains = {_toml_str_list(enabled_domains)}",
            f"needs_workspace = {'true' if needs_workspace else 'false'}",
            "capture_content = true",
            "",
            "[[turns]]",
            f"input = {_toml_quote(turn_input)}",
            f"action = {_toml_quote(turn_action)}",
            "",
            "[[deterministic_checks]]",
            'grader = "run_status"',
            'role = "gate"',
            'params = { expected_status = "ok" }',
            "",
            "[[deterministic_checks]]",
            'grader = "no_secret_leak"',
            'role = "gate"',
            "",
            "[[deterministic_checks]]",
            'grader = "span_tree_valid"',
            'role = "gate"',
        ]
    )
    if task_domain == "memory":
        lines.extend(
            [
                "",
                "[[deterministic_checks]]",
                'grader = "say_vs_do_memory_audit"',
                'role = "gate"',
            ]
        )

    lines.extend(
        [
            "",
            "[[rubric_dimensions]]",
            'name = "task_completion"',
            'description = "<TODO: define what a successful reply/action looks like>"',
            'role = "scored"',
            "weight = 1.0",
            'scale = "0_1_2"',
            'criteria_pass = "<TODO: criteria for full pass>"',
            'criteria_partial = "<TODO: criteria for partial credit>"',
            'criteria_fail = "<TODO: criteria for failure>"',
            "",
            "[reference_fixtures]",
            f"expected_tools = {_toml_str_list(tools_called)}",
            f"notes = {_toml_quote(redact_eval_text('Exported draft; refine assertions before promoting.', max_chars=200))}",
            "",
        ]
    )

    toml_text = "\n".join(lines)
    parsed = tomllib.loads(toml_text)
    TaskSpec.model_validate_json(json.dumps(parsed, default=str))
    return toml_text, task_id


def _resolve_output_targets(
    output_path: Path,
    task_ids: list[str],
) -> list[Path]:
    """根据输出路径后缀与导出条数解析每份 TOML 草稿的最终写入路径。"""
    resolved = output_path.resolve()
    if len(task_ids) == 1:
        if resolved.suffix.lower() == ".toml":
            return [resolved]
        return [resolved / f"{task_ids[0]}.toml"]
    if resolved.suffix.lower() == ".toml":
        return [
            resolved.with_name(f"{resolved.stem}-{idx + 1}.toml")
            for idx in range(len(task_ids))
        ]
    return [resolved / f"{tid}.toml" for tid in task_ids]


def export_trace_draft(
    trace_db: Path,
    *,
    run_id: str | None = None,
    status: TraceStatus | None = None,
    latest: int = 1,
    output_path: Path,
) -> tuple[Path, ...]:
    """以只读方式查询 traces.sqlite3，脱敏并导出合法的 TOML TaskSpec 草稿文件。"""
    if latest < 1:
        raise ValueError("latest must be >= 1.")
    db_path = Path(trace_db).resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"Trace database not found: {db_path}")

    uri = f"{db_path.as_uri()}?mode=ro"
    runs: list[RunTrace] = []
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        store = TraceStore(conn)
        if run_id is not None:
            found = store.get_run(run_id)
            if found is None:
                raise ValueError(f"Run {run_id!r} not found in {db_path}")
            runs = [found]
        else:
            runs = list(store.list_runs(status=status, limit=latest))
            if not runs:
                raise ValueError(
                    f"No traces matched filter (status={status!r}) in {db_path}"
                )

    rendered: list[tuple[str, str]] = [_build_draft_toml_text(run) for run in runs]
    targets = _resolve_output_targets(output_path, [task_id for _, task_id in rendered])
    written: list[Path] = []
    for (toml_text, _), target in zip(rendered, targets, strict=True):
        atomic_write_text(target, toml_text)
        written.append(target)
    return tuple(written)
