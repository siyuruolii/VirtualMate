"""提供零外部依赖的延迟工具检索目录、CJK 分词打分、精确加载解析与可见性作用域。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..tool import Tool

TOOL_SEARCH_TOOL_NAME = "tool_search"
_SELECT_PREFIX = "select:"
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")

_TOOL_CATALOG_VAR: ContextVar[tuple[Tool, ...] | None] = ContextVar(
    "virtualmate_tool_catalog", default=None
)
_VISIBLE_TOOL_NAMES_VAR: ContextVar[frozenset[str] | None] = ContextVar(
    "virtualmate_visible_tool_names", default=None
)


@dataclass(frozen=True)
class ToolMatch:
    """封装延迟工具检索命中条目及其相关性得分。"""

    tool: Tool
    score: int


def current_tool_catalog() -> tuple[Tool, ...] | None:
    """返回当前 tool_search 执行作用域内绑定的已授权工具目录。"""
    return _TOOL_CATALOG_VAR.get()


def current_visible_tool_names() -> frozenset[str] | None:
    """返回当前 tool_search 执行作用域内模型已可见的工具名集合。"""
    return _VISIBLE_TOOL_NAMES_VAR.get()


@contextmanager
def tool_search_visibility_scope(
    catalog: Sequence[Tool],
    visible_names: AbstractSet[str] = frozenset(),
) -> Iterator[None]:
    """绑定单次 tool_search 调用可见的已授权目录与已加载工具名集合，退出时恢复原值。"""
    catalog_token = _TOOL_CATALOG_VAR.set(tuple(catalog))
    visible_token = _VISIBLE_TOOL_NAMES_VAR.set(frozenset(visible_names))
    try:
        yield
    finally:
        _VISIBLE_TOOL_NAMES_VAR.reset(visible_token)
        _TOOL_CATALOG_VAR.reset(catalog_token)


def _is_cjk_char(char: str) -> bool:
    """判断单个字符是否属于中日韩统一表意文字或假名/谚文音节区段。"""
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def _extract_cjk_runs(text: str) -> tuple[str, ...]:
    """从已归一化文本中提取连续 CJK 字符片段。"""
    runs: list[str] = []
    buffer: list[str] = []
    for char in text:
        if _is_cjk_char(char):
            buffer.append(char)
        elif buffer:
            runs.append("".join(buffer))
            buffer.clear()
    if buffer:
        runs.append("".join(buffer))
    return tuple(runs)


def _append_unique(target: list[str], seen: set[str], value: str) -> None:
    """按首次出现顺序追加尚未记录的词元。"""
    if value and value not in seen:
        seen.add(value)
        target.append(value)


def normalize_search_tokens(
    text: str,
    *,
    include_multi_cjk_unigrams: bool = False,
) -> tuple[str, ...]:
    """对查询或工具文本执行 NFKC 小写归一化，切分英文关键词、CJK 双字 bigram 与单字 unigram。"""
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens: list[str] = []
    seen: set[str] = set()

    for match in _ASCII_TOKEN_RE.finditer(normalized):
        _append_unique(tokens, seen, match.group(0))

    for run in _extract_cjk_runs(normalized):
        if len(run) == 1:
            _append_unique(tokens, seen, run)
            continue
        for idx in range(len(run) - 1):
            _append_unique(tokens, seen, run[idx : idx + 2])
        if include_multi_cjk_unigrams:
            for char in run:
                _append_unique(tokens, seen, char)

    return tuple(tokens)


def is_select_query(query: str) -> bool:
    """判断查询字符串是否使用 select:A,B,C 精确加载语法。"""
    return query.strip().lower().startswith(_SELECT_PREFIX)


def select_tools_from_catalog(
    query: str,
    catalog: Sequence[Tool],
    visible_names: AbstractSet[str] = frozenset(),
) -> tuple[tuple[Tool, ...], tuple[str, ...], tuple[str, ...]]:
    """解析 select:A,B,C 精确加载语法，返回 (待解锁工具, 已加载工具名, 缺失工具名)。"""
    stripped = query.strip()
    if not stripped.lower().startswith(_SELECT_PREFIX):
        return (), (), ()

    raw_items = stripped[len(_SELECT_PREFIX) :].split(",")
    requested_names: list[str] = []
    seen_requested: set[str] = set()
    for raw_item in raw_items:
        _append_unique(requested_names, seen_requested, raw_item.strip())

    catalog_by_name: dict[str, Tool] = {}
    for tool in catalog:
        name = tool.definition.name
        if name == TOOL_SEARCH_TOOL_NAME or name in catalog_by_name:
            continue
        catalog_by_name[name] = tool

    matched_tools: list[Tool] = []
    already_loaded: list[str] = []
    missing: list[str] = []

    for name in requested_names:
        matched_tool = catalog_by_name.get(name)
        if matched_tool is not None:
            if name in visible_names:
                already_loaded.append(name)
            else:
                matched_tools.append(matched_tool)
        elif name == TOOL_SEARCH_TOOL_NAME and name in visible_names:
            already_loaded.append(name)
        else:
            missing.append(name)

    return tuple(matched_tools), tuple(already_loaded), tuple(missing)


def _score_tool(
    tool: Tool,
    tokens: Sequence[str],
    raw_query_lower: str,
) -> int:
    """按工具名分段精确/部分匹配、全名子串、search_hint 与 description 计算加权相关性得分。"""
    if not tokens:
        return 0

    lower_name = unicodedata.normalize("NFKC", tool.definition.name).lower()
    name_parts = tuple(part for part in lower_name.split("_") if part)
    is_external = tool.metadata.source == "external"
    exact_weight = 12 if is_external else 10
    partial_weight = 6 if is_external else 5

    hints_lower = tuple(
        unicodedata.normalize("NFKC", hint).lower()
        for hint in tool.metadata.search_hint
        if hint
    )
    desc_lower = unicodedata.normalize("NFKC", tool.definition.description).lower()

    score = 0
    for token in tokens:
        if any(token == part for part in name_parts):
            score += exact_weight
        elif any(
            token in part or (len(part) >= 2 and part in token) for part in name_parts
        ):
            score += partial_weight
        elif token in lower_name:
            score += 3

        if any(token in hint for hint in hints_lower):
            score += 4
        if token in desc_lower:
            score += 2

    if (
        raw_query_lower
        and raw_query_lower not in tokens
        and raw_query_lower in lower_name
    ):
        score += 3

    return score


def search_tool_catalog(
    query: str,
    catalog: Sequence[Tool],
    *,
    top_k: int = 5,
    exclude_names: AbstractSet[str] = frozenset(),
) -> tuple[ToolMatch, ...]:
    """在允许检索的目录中执行关键词与 CJK 分词加权打分，按 (-score, name) 返回 Top-K 结果。"""
    if top_k <= 0 or not query.strip():
        return ()

    candidates: list[Tool] = []
    seen_names: set[str] = set()
    for tool in catalog:
        name = tool.definition.name
        if name == TOOL_SEARCH_TOOL_NAME or name in exclude_names or name in seen_names:
            continue
        seen_names.add(name)
        candidates.append(tool)

    if not candidates:
        return ()

    raw_query_lower = unicodedata.normalize("NFKC", query).strip().lower()
    primary_tokens = normalize_search_tokens(query, include_multi_cjk_unigrams=False)
    matches = [
        ToolMatch(tool=tool, score=score)
        for tool in candidates
        if (score := _score_tool(tool, primary_tokens, raw_query_lower)) > 0
    ]

    if not matches and any(len(run) >= 2 for run in _extract_cjk_runs(raw_query_lower)):
        fallback_tokens = normalize_search_tokens(
            query, include_multi_cjk_unigrams=True
        )
        matches = [
            ToolMatch(tool=tool, score=score)
            for tool in candidates
            if (score := _score_tool(tool, fallback_tokens, raw_query_lower)) > 0
        ]

    matches.sort(key=lambda item: (-item.score, item.tool.definition.name))
    return tuple(matches[:top_k])
