"""提供纯 Python 中英文 FTS5 索引分词与防注入查询构建工具。"""

import unicodedata
from typing import Literal

_EN_STOPWORDS = frozenset(
    {
        "a",
        "am",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "she",
        "so",
        "that",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

_ZH_STOPWORDS = frozenset(
    "的了呢吗吧啊呀哦嗯哈呵嘛呗啦哇哪谁啥么这那我你他她它"
    "们是在有和与跟也都很太挺只还又才刚要会能可以想把被让给"
    "向从到对为着过好不没点些怎样什"
)

_HIGH_SIGNAL_SINGLE_CJK = frozenset(
    "喝吃住买养猫狗鱼花茶酒药车房钱病书睡爱怕疼冷热辣甜咸酸苦"
)

_MAX_RECALL_TERMS = 24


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


def _is_ascii_alnum(char: str) -> bool:
    """判断单个字符是否为 ASCII 字母或数字。"""
    return char.isascii() and char.isalnum()


def _escape_fts_term(term: str) -> str:
    """将安全词元或短语转义并包裹在双引号内，隔离 FTS5 操作符语法。"""
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


def _split_segments(raw: str) -> list[tuple[Literal["cjk", "ascii"], str]]:
    """对输入执行 NFKC 归一化，并经白名单切分为连续 CJK 片段与 ASCII 词元。"""
    normalized = unicodedata.normalize("NFKC", raw)
    segments: list[tuple[Literal["cjk", "ascii"], str]] = []
    kind: Literal["cjk", "ascii"] | None = None
    buffer: list[str] = []

    def flush() -> None:
        """将当前缓冲区中的同类型字符提交到片段列表。"""
        nonlocal kind
        if kind is not None and buffer:
            segments.append((kind, "".join(buffer)))
            buffer.clear()
            kind = None

    for char in normalized:
        if _is_cjk_char(char):
            if kind != "cjk":
                flush()
                kind = "cjk"
            buffer.append(char)
        elif _is_ascii_alnum(char):
            if kind != "ascii":
                flush()
                kind = "ascii"
            buffer.append(char)
        else:
            flush()
    flush()
    return segments


def _dedupe_append(target: list[str], seen: set[str], value: str) -> None:
    """按顺序追加尚未出现过的 FTS 查询词项。"""
    if value not in seen:
        seen.add(value)
        target.append(value)


def _strip_zh_stopwords(token: str) -> list[str]:
    """按中文常用虚词切分连续 CJK 片段，返回非停用词子串列表。"""
    sub_runs: list[str] = []
    buf: list[str] = []
    for char in token:
        if char in _ZH_STOPWORDS:
            if buf:
                sub_runs.append("".join(buf))
                buf.clear()
        else:
            buf.append(char)
    if buf:
        sub_runs.append("".join(buf))
    return sub_runs


def _build_search_query(
    segments: list[tuple[Literal["cjk", "ascii"], str]],
) -> tuple[str | None, str | None]:
    """构建精准检索模式下的精确 strict AND 查询与去停用词降级前缀 OR 查询。"""
    strict_clauses: list[str] = []
    relaxed_filtered: list[str] = []
    relaxed_all: list[str] = []
    seen_strict: set[str] = set()
    seen_filtered: set[str] = set()
    seen_all: set[str] = set()

    for seg_kind, token in segments:
        if seg_kind == "ascii":
            strict_clause = _escape_fts_term(token)
            _dedupe_append(strict_clauses, seen_strict, strict_clause)
            relaxed_term = f"{strict_clause}*" if len(token) >= 4 else strict_clause
            _dedupe_append(relaxed_all, seen_all, relaxed_term)
            if len(token) >= 2 and token.lower() not in _EN_STOPWORDS:
                _dedupe_append(relaxed_filtered, seen_filtered, relaxed_term)
            continue

        length = len(token)
        if length == 1:
            clause = _escape_fts_term(token)
            _dedupe_append(strict_clauses, seen_strict, clause)
            _dedupe_append(relaxed_all, seen_all, clause)
            if token not in _ZH_STOPWORDS:
                _dedupe_append(relaxed_filtered, seen_filtered, clause)
        elif length <= 4:
            clause = _escape_fts_term(" ".join(token))
            _dedupe_append(strict_clauses, seen_strict, clause)
            _dedupe_append(relaxed_all, seen_all, clause)
            for sub in _strip_zh_stopwords(token):
                sub_clause = (
                    _escape_fts_term(sub)
                    if len(sub) == 1
                    else _escape_fts_term(" ".join(sub))
                )
                _dedupe_append(relaxed_filtered, seen_filtered, sub_clause)
        else:
            bigrams: list[str] = []
            seen_bi: set[str] = set()
            for index in range(length - 1):
                phrase = _escape_fts_term(f"{token[index]} {token[index + 1]}")
                _dedupe_append(bigrams, seen_bi, phrase)
                _dedupe_append(relaxed_all, seen_all, phrase)
            joined = " OR ".join(bigrams)
            strict_clause = joined if len(segments) == 1 else f"({joined})"
            _dedupe_append(strict_clauses, seen_strict, strict_clause)
            for sub in _strip_zh_stopwords(token):
                if len(sub) == 1:
                    _dedupe_append(
                        relaxed_filtered, seen_filtered, _escape_fts_term(sub)
                    )
                else:
                    for index in range(len(sub) - 1):
                        phrase = _escape_fts_term(f"{sub[index]} {sub[index + 1]}")
                        _dedupe_append(relaxed_filtered, seen_filtered, phrase)

    if not strict_clauses:
        return None, None
    strict_expr = (
        strict_clauses[0] if len(strict_clauses) == 1 else " AND ".join(strict_clauses)
    )
    relaxed_terms = relaxed_filtered if relaxed_filtered else relaxed_all
    if not relaxed_terms:
        return strict_expr, None
    if len(relaxed_terms) == 1 and relaxed_terms[0] == strict_expr:
        return strict_expr, None
    return strict_expr, " OR ".join(relaxed_terms)


def _build_recall_query(
    segments: list[tuple[Literal["cjk", "ascii"], str]],
) -> tuple[str | None, str | None]:
    """构建自然语言召回模式下的去虚词 OR 查询，最多保留 24 个高信号词项。"""
    terms: list[str] = []
    seen: set[str] = set()

    for seg_kind, token in segments:
        if len(terms) >= _MAX_RECALL_TERMS:
            break
        if seg_kind == "ascii":
            if len(token) < 2 or token.lower() in _EN_STOPWORDS:
                continue
            quoted = _escape_fts_term(token)
            term = f"{quoted}*" if len(token) >= 4 else quoted
            _dedupe_append(terms, seen, term)
            continue

        sub_runs = _strip_zh_stopwords(token)

        for sub in sub_runs:
            if len(terms) >= _MAX_RECALL_TERMS:
                break
            if len(sub) == 1:
                _dedupe_append(terms, seen, _escape_fts_term(sub))
            else:
                for index in range(len(sub) - 1):
                    if len(terms) >= _MAX_RECALL_TERMS:
                        break
                    _dedupe_append(
                        terms,
                        seen,
                        _escape_fts_term(f"{sub[index]} {sub[index + 1]}"),
                    )
                for char in sub:
                    if len(terms) >= _MAX_RECALL_TERMS:
                        break
                    if char in _HIGH_SIGNAL_SINGLE_CJK:
                        _dedupe_append(terms, seen, _escape_fts_term(char))

    if not terms:
        return None, None
    return " OR ".join(terms[:_MAX_RECALL_TERMS]), None


def tokenize_for_fts(text: str) -> str:
    """对输入执行 NFKC 归一化，为每个 CJK 字符前后插空并保留连续 ASCII 词串。"""
    normalized = unicodedata.normalize("NFKC", text)
    parts: list[str] = []
    for char in normalized:
        if _is_cjk_char(char):
            parts.append(f" {char} ")
        else:
            parts.append(char)
    return " ".join("".join(parts).split())


def build_fts_query(
    raw: str, *, mode: Literal["search", "recall"]
) -> tuple[str | None, str | None]:
    """将用户输入或模型检索词安全转换为 FTS5 MATCH 表达式对 (strict, relaxed)。"""
    segments = _split_segments(raw)
    if not segments:
        return None, None
    if mode == "search":
        return _build_search_query(segments)
    if mode == "recall":
        return _build_recall_query(segments)
    raise ValueError(f"不支持的 FTS 查询模式：{mode!r}。")
