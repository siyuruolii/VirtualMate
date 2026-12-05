"""提供在文本文件中按字面或正则安全检索匹配行的内置工具。"""

import asyncio
import re
import stat
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    INTERRUPTED,
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)
from ._dir_walk import iter_bfs_files
from ._file_io import (
    MAX_FILE_BYTES,
    match_workspace_glob,
    resolve_workspace_entry,
)

GREP_TOOL = "grep"
MAX_LINE_CHARS = 500
MAX_OUTPUT_BYTES = 50 * 1024
MAX_REGEX_CHARS = 256
_MAX_QUANTIFIERS = 8


class _GrepInput(BaseModel):
    """校验 grep 输入参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(min_length=1, description="要检索的子串或正则表达式。")
    path: str = Field(
        default=".",
        description="起始搜索的目录或文件路径（支持工作区相对路径、绝对路径或 ~），默认为 '.'。",
    )
    glob: str | None = Field(
        default=None,
        description="可选的文件名或相对路径 glob 过滤模式（如 '*.py'）。",
    )
    is_regex: bool = Field(
        default=False,
        description="是否将 query 视为正则表达式，默认 false。",
    )
    include_ignored: bool = Field(
        default=False,
        description="是否包含默认忽略的噪声目录（如 .git、node_modules、.venv、dist、build），默认 false。",
    )
    max_matches: int = Field(
        default=50,
        ge=1,
        le=200,
        description="最多返回的匹配行数量（1–200），默认 50。",
    )


def _has_nested_quantifier(pattern: str) -> bool:
    """检测可能引发灾难性回溯的嵌套量词分组，如 (a+)+ 或 (a|b*)+。"""
    group_has_quantifier: list[bool] = []
    in_char_class = False
    index = 0
    length = len(pattern)
    quantifier_count = 0

    while index < length:
        char = pattern[index]
        if char == "\\":
            index += 2
            continue
        if in_char_class:
            if char == "]":
                in_char_class = False
            index += 1
            continue
        if char == "[":
            in_char_class = True
            index += 1
            continue
        if char == "(":
            group_has_quantifier.append(False)
            index += 1
            continue
        if char == ")":
            inner_quantified = (
                group_has_quantifier.pop() if group_has_quantifier else False
            )
            next_index = index + 1
            if next_index < length and pattern[next_index] in "*+{":
                if inner_quantified:
                    return True
                if group_has_quantifier:
                    group_has_quantifier[-1] = True
            elif inner_quantified and group_has_quantifier:
                group_has_quantifier[-1] = True
            index += 1
            continue
        if char in "*+{" and not (
            char == "{" and not re.match(r"\{\d+(?:,\d*)?\}", pattern[index:])
        ):
            quantifier_count += 1
            if quantifier_count > _MAX_QUANTIFIERS:
                return True
            if group_has_quantifier:
                group_has_quantifier[-1] = True
        index += 1
    return False


def _compile_regex(query: str) -> re.Pattern[str]:
    """校验正则长度、复杂度与语法后编译匹配器。"""
    if len(query) > MAX_REGEX_CHARS:
        raise ToolError(f"正则表达式过长（上限 {MAX_REGEX_CHARS} 字符）。")
    if _has_nested_quantifier(query):
        raise ToolError("正则表达式包含高复杂度嵌套量词，请简化表达式或关闭 is_regex。")
    try:
        return re.compile(query)
    except re.error as error:
        raise ToolError(f"正则表达式语法无效：{error}") from error


def _read_utf8_lines(path: Path) -> list[str] | None:
    """读取小于 MAX_FILE_BYTES 的 UTF-8 文本行；二进制、超限或不可读文件返回 None。"""
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_FILE_BYTES)
    except OSError:
        return None
    if len(raw) >= MAX_FILE_BYTES or b"\0" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.splitlines()


def _iter_target_files(
    start_label: str,
    start_path: Path,
    workspace_root: Path | None,
    glob_pattern: str | None,
    *,
    include_ignored: bool,
    stop: StopSignal | None,
) -> Iterator[tuple[str, Path]]:
    """按广度优先流式产出满足大小与路径过滤条件的常规非敏感文件。"""
    try:
        entry = start_path.stat()
    except OSError as error:
        raise ToolError("目标路径不存在。") from error

    start_rel_for_match = "" if start_label == "/" else start_label
    if stat.S_ISREG(entry.st_mode):
        if entry.st_size < MAX_FILE_BYTES and (
            glob_pattern is None
            or match_workspace_glob(start_label, start_rel_for_match, glob_pattern)
        ):
            yield start_label, start_path
        return

    if not stat.S_ISDIR(entry.st_mode):
        raise ToolError("grep 的 path 必须是目录或常规文件。")

    for display_path, file_path, file_stat in iter_bfs_files(
        start_label,
        start_path,
        workspace_root,
        include_ignored=include_ignored,
        stop=stop,
    ):
        if file_stat.st_size >= MAX_FILE_BYTES:
            continue
        if glob_pattern is not None and not match_workspace_glob(
            display_path, start_rel_for_match, glob_pattern
        ):
            continue
        yield display_path, file_path


def _format_match_line(display_path: str, lineno: int, raw_line: str) -> str:
    """格式化单条匹配行并按 500 字符上限截断行正文。"""
    text = raw_line.rstrip("\r\n")
    if len(text) > MAX_LINE_CHARS:
        text = f"{text[:MAX_LINE_CHARS]}..."
    return f"{display_path}:{lineno}: {text}"


def _grep_files(
    root: Path | None, request: _GrepInput, stop: StopSignal | None
) -> ToolResult:
    """在合格文本文件中执行子串或正则搜索，遵守条数与 50 KiB 输出上限。"""
    compiled = _compile_regex(request.query) if request.is_regex else None
    start_label, start_path = resolve_workspace_entry(
        root, request.path, allow_dot=True
    )
    files = _iter_target_files(
        start_label,
        start_path,
        root,
        request.glob,
        include_ignored=request.include_ignored,
        stop=stop,
    )

    matches: list[str] = []
    total_bytes = 0
    truncated = False
    notice_reserve = 96

    for display_path, file_path in files:
        if stop is not None and stop.is_set():
            raise ToolError(INTERRUPTED)
        lines = _read_utf8_lines(file_path)
        if lines is None:
            continue
        for lineno, line in enumerate(lines, start=1):
            if stop is not None and lineno % 256 == 0 and stop.is_set():
                raise ToolError(INTERRUPTED)
            matched = (
                compiled.search(line) is not None
                if compiled is not None
                else request.query in line
            )
            if not matched:
                continue
            if len(matches) >= request.max_matches:
                truncated = True
                break
            formatted = _format_match_line(display_path, lineno, line)
            line_bytes = len(formatted.encode("utf-8")) + (1 if matches else 0)
            if total_bytes + line_bytes > MAX_OUTPUT_BYTES - notice_reserve:
                truncated = True
                break
            matches.append(formatted)
            total_bytes += line_bytes
        if truncated:
            break

    if not matches:
        return ToolResult.from_text(
            "未找到匹配内容。",
            metadata={
                "path": start_label,
                "query": request.query,
                "matches": 0,
                "truncated": False,
            },
        )

    output_lines = list(matches)
    if truncated:
        output_lines.append(
            f"[结果已截断，共返回 {len(matches)} 条匹配；请缩小 path、glob 或调整 query]"
        )
    return ToolResult.from_text(
        "\n".join(output_lines),
        metadata={
            "path": start_label,
            "query": request.query,
            "matches": len(matches),
            "truncated": truncated,
        },
    )


def grep_tool(root: Path | None) -> Tool:
    """为指定可选工作区根目录创建 grep 工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """检索 UTF-8 文件内容并响应取消信号。"""
        request = _GrepInput.model_validate(arguments)
        return await asyncio.to_thread(_grep_files, root, request, signal)

    return Tool(
        ToolDefinition(
            GREP_TOOL,
            "在文本文件中按字面或正则检索匹配行（默认忽略 .git/node_modules 等噪声目录，跳过二进制与敏感路径，单行 500 字、总输出 50 KiB）；搜内容优先于 bash。",
            build_tool_parameters(_GrepInput),
        ),
        execute,
        ToolMetadata(
            domain="workspace_read",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="workspace",
            mutates_workspace=False,
            idempotency="read_only",
        ),
        workspace=root,
        input_model=_GrepInput,
    )
