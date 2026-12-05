"""提供对 UTF-8 文件执行整批精确文本替换（含 replace_all、BOM/CRLF 兼容与有界 diff）的工具。"""

import asyncio
import difflib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)
from ._file_io import (
    PathInput,
    file_lock,
    read_text,
    replace_text,
    resolve_existing_file,
    truncate_utf8_by_bytes,
)

MAX_DIFF_LINES = 120
MAX_DIFF_BYTES = 4 * 1024
EDIT_FILE_TOOL = "edit_file"


class _Replacement(BaseModel):
    """描述一次非空原文的精确替换，可选全局替换全部非重叠匹配。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    oldText: str = Field(
        min_length=1,
        description="要被替换的精确原文片段（非空，不含 read_file 行号前缀）。",
    )
    newText: str = Field(
        description="替换后的新文本（可为空字符串以删除该片段）。",
    )
    replace_all: bool = Field(
        default=False,
        description="是否替换全文全部匹配项，默认 false 仅允许唯一匹配。",
    )


class _EditInput(PathInput):
    """要求至少有一段替换，并拒绝未知参数。"""

    path: str = Field(
        min_length=1,
        description="文件路径（支持工作区相对路径、绝对路径或 ~ 路径）。",
    )
    edits: list[_Replacement] = Field(
        min_length=1,
        description="至少一条精确替换项列表，各替换区间不可重叠。",
    )


def _is_pure_crlf(content: str) -> bool:
    """判断文本是否全部使用 CRLF（\\r\\n）作为行尾且不含孤立的 \\n 或 \\r。"""
    if "\r\n" not in content:
        return False
    stripped = content.replace("\r\n", "")
    return "\n" not in stripped and "\r" not in stripped


def _find_all_occurrences(content: str, needle: str) -> list[int]:
    """按非重叠顺序查找子串在原文中的全部起始偏移。"""
    positions: list[int] = []
    step = len(needle)
    pos = content.find(needle)
    while pos >= 0:
        positions.append(pos)
        pos = content.find(needle, pos + step)
    return positions


def _build_bounded_diff(path: str, before: str, after: str) -> str:
    """生成修改前后的有界 unified diff（上限 120 行 / 4 KiB）。"""
    diff_lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=False),
            after.splitlines(keepends=False),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        return ""

    capped: list[str] = []
    used_bytes = 0
    truncated = False
    for line in diff_lines:
        if len(capped) >= MAX_DIFF_LINES:
            truncated = True
            break
        sep_bytes = 1 if capped else 0
        line_bytes = len(line.encode("utf-8")) + sep_bytes
        if used_bytes + line_bytes > MAX_DIFF_BYTES:
            if not capped:
                capped.append(truncate_utf8_by_bytes(line, MAX_DIFF_BYTES))
            truncated = True
            break
        capped.append(line)
        used_bytes += line_bytes

    body = "\n".join(capped)
    if truncated:
        body = f"{body}\n[diff 已截断]"
    return body


def _edit(root: Path | None, request: _EditInput) -> ToolResult:
    """在一份原文上校验所有替换区间（支持 BOM/CRLF 与 replace_all），再原子提交。"""
    file_path = resolve_existing_file(root, request.path)
    raw_text = read_text(file_path, rel_path=request.path)
    has_bom = raw_text.startswith("\ufeff")
    content = raw_text[1:] if has_bom else raw_text
    pure_crlf = _is_pure_crlf(content)

    spans: list[tuple[int, int, str]] = []
    for index, edit in enumerate(request.edits, start=1):
        matched_old = edit.oldText
        matched_new = edit.newText
        positions = _find_all_occurrences(content, matched_old)
        if (
            not positions
            and pure_crlf
            and "\n" in edit.oldText
            and "\r\n" not in edit.oldText
        ):
            crlf_old = edit.oldText.replace("\n", "\r\n")
            crlf_positions = _find_all_occurrences(content, crlf_old)
            if crlf_positions:
                matched_old = crlf_old
                positions = crlf_positions
        if pure_crlf and "\n" in matched_new:
            matched_new = matched_new.replace("\r\n", "\n").replace("\n", "\r\n")

        if not positions:
            raise ToolError(
                f"第 {index} 段原文未找到；请确保缩进、换行完全一致，且不要包含 read_file 输出的行号前缀（N→）；文件未修改。"
            )
        if len(positions) > 1 and not edit.replace_all:
            raise ToolError(
                f"第 {index} 段原文在文件中匹配了 {len(positions)} 次；请补充更多上下文使其唯一，或设置 replace_all=true；文件未修改。"
            )
        span_len = len(matched_old)
        for start in positions:
            spans.append((start, start + span_len, matched_new))

    cursor = 0
    pieces: list[str] = []
    for start, end, replacement in sorted(spans, key=lambda item: (item[0], item[1])):
        if start < cursor:
            raise ToolError("替换区间重叠；文件未修改。")
        pieces.extend((content[cursor:start], replacement))
        cursor = end
    pieces.append(content[cursor:])
    updated_content = "".join(pieces)

    final_text = ("\ufeff" + updated_content) if has_bom else updated_content
    replace_text(root, request.path, final_text, create_parents=False)

    total_replacements = len(spans)
    diff_body = _build_bounded_diff(request.path, content, updated_content)
    summary = f"已修改 {request.path}（{total_replacements} 处替换）。"
    text = f"{summary}\n{diff_body}" if diff_body else summary
    return ToolResult.from_text(
        text,
        metadata={"path": request.path, "replacements": total_replacements},
    )


def edit_file_tool(root: Path | None) -> Tool:
    """为调用方指定的可选工作区根目录创建 edit_file 工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """可取消地等锁，持锁读取原文、校验并提交整批替换。"""
        request = _EditInput.model_validate(arguments)
        async with file_lock(root, request.path, signal):
            return await asyncio.to_thread(_edit, root, request)

    return Tool(
        ToolDefinition(
            EDIT_FILE_TOOL,
            "对已有 UTF-8 文件执行精确文本替换（支持工作区外路径、replace_all、BOM 与 CRLF），全部校验通过后一次性原子提交并输出 diff。",
            build_tool_parameters(_EditInput),
        ),
        execute,
        ToolMetadata(
            domain="workspace_write",
            risk_level="L2",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=True,
            idempotency="idempotent_write",
        ),
        workspace=root,
        input_model=_EditInput,
    )
