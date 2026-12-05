"""封装 web_search 多供应商路由（Exa MCP / Tavily / Brave）、防 SSRF 运输与结果规范化解析。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode, urlsplit

from .._redaction import scrub_text
from ..permission.path_guard import check_url_ssrf_precheck
from ..tool import INTERRUPTED, StopSignal, ToolError, TransientToolError
from ._ssrf import SafeFetchResponse, post_json_safe, request_url_safe

EXA_MCP_ENDPOINT = "https://mcp.exa.ai/mcp"
TAVILY_SEARCH_ENDPOINT = "https://api.tavily.com/search"
BRAVE_SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
SEARCH_TIMEOUT_SECONDS = 15.0
SEARCH_MAX_RESPONSE_BYTES = 1024 * 1024

type SearchProviderName = Literal["exa", "tavily", "brave"]

_VALID_PROVIDER_SETTINGS = frozenset({"auto", "exa", "tavily", "brave"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"[ \t\r\n]+")
_EXA_FIELD_RE = re.compile(
    r"^(Title|Author|Published Date|Date|URL|Link|Text|Snippet|Summary|Content|Highlights)\s*:\s*(.*)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SearchResultItem:
    """表示经过 SSRF 预检、URL 规范化与文本清洗的单条联网搜索结果。"""

    title: str
    url: str
    snippet: str = ""
    published_date: str | None = None


@dataclass(frozen=True)
class SearchProviderResponse:
    """封装单次联网搜索供应商调用的规范化结果列表。"""

    provider: SearchProviderName
    items: tuple[SearchResultItem, ...]


def resolve_search_provider() -> tuple[SearchProviderName, str | None]:
    """按 VIRTUALMATE_WEB_SEARCH_PROVIDER 与环境变量密钥解析目标搜索供应商。"""
    raw_provider = (
        os.environ.get("VIRTUALMATE_WEB_SEARCH_PROVIDER", "auto").strip().lower()
    )
    if not raw_provider:
        raw_provider = "auto"
    if raw_provider not in _VALID_PROVIDER_SETTINGS:
        raise ToolError(
            "VIRTUALMATE_WEB_SEARCH_PROVIDER 配置无效，仅支持 auto、exa、tavily 或 brave。"
        )

    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    brave_key = os.environ.get("BRAVE_API_KEY", "").strip()

    if raw_provider == "auto":
        if tavily_key:
            return ("tavily", tavily_key)
        if brave_key:
            return ("brave", brave_key)
        return ("exa", None)
    if raw_provider == "exa":
        return ("exa", None)
    if raw_provider == "tavily":
        if not tavily_key:
            raise ToolError(
                "已显式指定 tavily 搜索供应商，但未配置 TAVILY_API_KEY；请设置环境变量或改用 auto/exa。"
            )
        return ("tavily", tavily_key)
    if not brave_key:
        raise ToolError(
            "已显式指定 brave 搜索供应商，但未配置 BRAVE_API_KEY；请设置环境变量或改用 auto/exa。"
        )
    return ("brave", brave_key)


def _sanitize_error_message(message: str, api_key: str | None) -> str:
    """彻底抹除错误消息中可能出现的供应商 API Key 及其他敏感凭据。"""
    cleaned = message.replace(api_key, "<REDACTED>") if api_key else message
    return scrub_text(cleaned)


def _clean_text(value: object, *, max_chars: int = 600) -> str:
    """清洗搜索标题或摘要中的控制字符与多余空白并限制长度。"""
    if not isinstance(value, str):
        return ""
    without_ctrl = _CONTROL_CHARS_RE.sub(" ", value)
    collapsed = _MULTI_SPACE_RE.sub(" ", without_ctrl).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return f"{collapsed[: max_chars - 1]}…"


def _normalize_items(
    raw_items: Iterable[tuple[object, object, object, object]],
    *,
    max_results: int,
) -> tuple[SearchResultItem, ...]:
    """逐条执行 SSRF 预检与 URL 规范化，过滤不安全或重复地址后截断至 max_results。"""
    normalized_items: list[SearchResultItem] = []
    seen_urls: set[str] = set()
    for raw_title, raw_url, raw_snippet, raw_date in raw_items:
        if not isinstance(raw_url, str):
            continue
        normalized_url, ssrf_error = check_url_ssrf_precheck(raw_url)
        if ssrf_error is not None or normalized_url is None:
            continue
        if normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)
        title = _clean_text(raw_title, max_chars=240)
        if not title:
            title = urlsplit(normalized_url).hostname or normalized_url
        snippet = _clean_text(raw_snippet, max_chars=600)
        published_date = _clean_text(raw_date, max_chars=64) or None
        normalized_items.append(
            SearchResultItem(
                title=title,
                url=normalized_url,
                snippet=snippet,
                published_date=published_date,
            )
        )
        if len(normalized_items) >= max_results:
            break
    return tuple(normalized_items)


def _extract_dict_rows(
    rows: object,
) -> list[tuple[object, object, object, object]]:
    """从结构化字典列表中提取 (title, url, snippet, published_date) 原始四元组。"""
    if not isinstance(rows, list):
        return []
    extracted: list[tuple[object, object, object, object]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_snippet = (
            row.get("text")
            or row.get("snippet")
            or row.get("content")
            or row.get("description")
            or row.get("summary")
        )
        if not raw_snippet and isinstance(row.get("highlights"), list):
            raw_snippet = " ".join(
                part for part in row["highlights"] if isinstance(part, str)
            )
        extracted.append(
            (
                row.get("title"),
                row.get("url") or row.get("link"),
                raw_snippet,
                row.get("publishedDate")
                or row.get("published_date")
                or row.get("date")
                or row.get("age"),
            )
        )
    return extracted


def _parse_exa_text_block(text: str) -> list[tuple[object, object, object, object]]:
    """解析 Exa MCP 返回的 Title:/URL:/Text: 多条文本格式。"""
    rows: list[tuple[object, object, object, object]] = []
    current_title: str = ""
    current_url: str = ""
    current_date: str = ""
    current_text_lines: list[str] = []
    in_text_body = False

    def flush() -> None:
        """提交当前累计的 Exa 单条文本记录并重置缓冲区。"""
        nonlocal \
            current_title, \
            current_url, \
            current_date, \
            current_text_lines, \
            in_text_body
        if current_url:
            rows.append(
                (
                    current_title,
                    current_url,
                    " ".join(current_text_lines).strip(),
                    current_date or None,
                )
            )
        current_title = ""
        current_url = ""
        current_date = ""
        current_text_lines = []
        in_text_body = False

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped in ("---", "==="):
            flush()
            continue
        match = _EXA_FIELD_RE.match(stripped)
        if match:
            field_name = match.group(1).lower()
            field_value = match.group(2).strip()
            if field_name == "title":
                if current_url or current_title or current_text_lines:
                    flush()
                current_title = field_value
                in_text_body = False
            elif field_name in ("url", "link"):
                if current_url and current_url != field_value:
                    flush()
                current_url = field_value
                in_text_body = False
            elif field_name in ("published date", "date"):
                current_date = field_value
                in_text_body = False
            elif field_name == "author":
                in_text_body = False
            else:
                if field_value:
                    current_text_lines.append(field_value)
                in_text_body = True
            continue
        if in_text_body and stripped:
            current_text_lines.append(stripped)
        elif not stripped and current_url and current_text_lines:
            in_text_body = True

    flush()
    return rows


def _extract_jsonrpc_from_sse(text: str) -> dict[str, object]:
    """从 SSE (text/event-stream) 或纯 JSON 文本中提取 JSON-RPC 响应对象。"""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ToolError("Exa 搜索响应格式无效。")
        return parsed

    events: list[dict[str, object]] = []
    data_lines: list[str] = []

    def commit_event() -> None:
        """闭合当前 SSE 事件块并解析其中的 JSON-RPC 载荷。"""
        nonlocal data_lines
        if not data_lines:
            return
        joined = "\n".join(data_lines).strip()
        data_lines = []
        if not joined or joined == "[DONE]":
            return
        try:
            candidate = json.loads(joined)
        except json.JSONDecodeError:
            return
        if isinstance(candidate, dict):
            events.append(candidate)

    for line in text.splitlines():
        if not line.strip():
            commit_event()
            continue
        if line.startswith("data:"):
            payload_part = line[5:]
            if payload_part.startswith(" "):
                payload_part = payload_part[1:]
            data_lines.append(payload_part)
    commit_event()

    for event in reversed(events):
        if "result" in event or "error" in event:
            return event
    if events:
        return events[-1]
    raise ToolError("Exa 搜索未返回可解析的 JSON-RPC 响应内容。")


def _parse_exa_response(
    response: SafeFetchResponse, *, max_results: int
) -> tuple[SearchResultItem, ...]:
    """解析 Exa MCP 响应（支持 SSE 与 JSON 格式、结构化 JSON 与文本块）。"""
    try:
        payload = _extract_jsonrpc_from_sse(response.text)
    except json.JSONDecodeError as error:
        raise ToolError("Exa 搜索响应 JSON 解析失败。") from error

    if payload.get("error"):
        raise ToolError("Exa 搜索服务返回错误。")

    result = payload.get("result")
    if not isinstance(result, dict):
        raise ToolError("Exa 搜索响应缺少 result 对象。")
    if result.get("isError") is True:
        raise ToolError("Exa 搜索请求失败。")

    raw_rows: list[tuple[object, object, object, object]] = []
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        raw_rows.extend(_extract_dict_rows(structured.get("results")))

    if not raw_rows:
        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                block_text = block.get("text")
                if not isinstance(block_text, str) or not block_text.strip():
                    continue
                parsed_block: object = None
                try:
                    parsed_block = json.loads(block_text)
                except json.JSONDecodeError:
                    parsed_block = None
                if isinstance(parsed_block, dict):
                    raw_rows.extend(
                        _extract_dict_rows(
                            parsed_block.get("results") or parsed_block.get("data")
                        )
                    )
                elif isinstance(parsed_block, list):
                    raw_rows.extend(_extract_dict_rows(parsed_block))
                else:
                    raw_rows.extend(_parse_exa_text_block(block_text))

    return _normalize_items(raw_rows, max_results=max_results)


def _parse_tavily_response(
    response: SafeFetchResponse, *, max_results: int
) -> tuple[SearchResultItem, ...]:
    """解析 Tavily Search API JSON 响应为规范化搜索条目。"""
    try:
        payload = json.loads(response.text)
    except json.JSONDecodeError as error:
        raise ToolError("Tavily 搜索响应 JSON 解析失败。") from error
    if not isinstance(payload, dict):
        raise ToolError("Tavily 搜索响应格式无效。")
    raw_rows = _extract_dict_rows(payload.get("results"))
    return _normalize_items(raw_rows, max_results=max_results)


def _parse_brave_response(
    response: SafeFetchResponse, *, max_results: int
) -> tuple[SearchResultItem, ...]:
    """解析 Brave Search API JSON 响应为规范化搜索条目。"""
    try:
        payload = json.loads(response.text)
    except json.JSONDecodeError as error:
        raise ToolError("Brave 搜索响应 JSON 解析失败。") from error
    if not isinstance(payload, dict):
        raise ToolError("Brave 搜索响应格式无效。")
    web_obj = payload.get("web")
    results = web_obj.get("results") if isinstance(web_obj, dict) else None
    raw_rows = _extract_dict_rows(results)
    return _normalize_items(raw_rows, max_results=max_results)


async def execute_web_search(
    query: str,
    *,
    max_results: int,
    stop: StopSignal | None = None,
) -> SearchProviderResponse:
    """路由并执行防 SSRF 的联网搜索请求，返回经 URL 预检与清洗的规范化搜索结果。"""
    provider, api_key = resolve_search_provider()
    try:
        if provider == "exa":
            response = await post_json_safe(
                EXA_MCP_ENDPOINT,
                payload={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "web_search_exa",
                        "arguments": {
                            "query": query,
                            "numResults": max_results,
                        },
                    },
                },
                accept="application/json, text/event-stream",
                max_response_bytes=SEARCH_MAX_RESPONSE_BYTES,
                timeout_seconds=SEARCH_TIMEOUT_SECONDS,
                stop=stop,
            )
            items = _parse_exa_response(response, max_results=max_results)
            return SearchProviderResponse(provider="exa", items=items)

        if provider == "tavily":
            assert api_key is not None
            response = await post_json_safe(
                TAVILY_SEARCH_ENDPOINT,
                payload={
                    "query": query,
                    "max_results": max_results,
                    "search_depth": "basic",
                },
                headers={"Authorization": f"Bearer {api_key}"},
                accept="application/json",
                max_response_bytes=SEARCH_MAX_RESPONSE_BYTES,
                timeout_seconds=SEARCH_TIMEOUT_SECONDS,
                stop=stop,
            )
            items = _parse_tavily_response(response, max_results=max_results)
            return SearchProviderResponse(provider="tavily", items=items)

        assert api_key is not None
        query_string = urlencode({"q": query, "count": str(max_results)})
        response = await request_url_safe(
            f"{BRAVE_SEARCH_ENDPOINT}?{query_string}",
            method="GET",
            headers={"X-Subscription-Token": api_key},
            accept="application/json",
            allow_redirects=False,
            max_response_bytes=SEARCH_MAX_RESPONSE_BYTES,
            timeout_seconds=SEARCH_TIMEOUT_SECONDS,
            stop=stop,
        )
        items = _parse_brave_response(response, max_results=max_results)
        return SearchProviderResponse(provider="brave", items=items)
    except TransientToolError as error:
        raise TransientToolError(
            _sanitize_error_message(str(error), api_key),
            side_effect_state=error.side_effect_state,
            retry_after=error.retry_after,
        ) from error
    except ToolError as error:
        if str(error) == INTERRUPTED:
            raise
        raise ToolError(_sanitize_error_message(str(error), api_key)) from error
