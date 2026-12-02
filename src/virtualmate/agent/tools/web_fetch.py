"""提供带 SSRF 硬封禁、Markdown 协商与 HTML 清洗转换的公开网页抓取工具。"""

import re
from collections.abc import Callable
from html.parser import HTMLParser

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    StopSignal,
    Tool,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
    is_run_tainted,
)
from ._ssrf import DEFAULT_ACCEPT_HEADER, fetch_url_safe

WEB_FETCH_TOOL = "web_fetch"
_SKIP_CONTAINER_TAGS = frozenset({"script", "style", "iframe", "noscript", "svg"})
_BLOCK_BREAK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "main",
        "nav",
        "aside",
        "blockquote",
        "tr",
        "table",
        "ul",
        "ol",
    }
)
_HEADING_LEVELS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_UNSAFE_LINK_SCHEME_RE = re.compile(r"^\s*(?:javascript|vbscript|data):", re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"[ \t\f\v]+")
_MULTI_BLANK_LINES_RE = re.compile(r"\n{3,}")


class _WebFetchInput(BaseModel):
    """校验 web_fetch 输入参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    url: str = Field(min_length=1, description="要抓取的公开 http/https 网页 URL。")
    max_chars: int = Field(
        default=20000,
        ge=1000,
        le=40000,
        description="返回正文最大字符数（1000–40000），默认 20000。",
    )


class _HtmlToMarkdownParser(HTMLParser):
    """使用标准库 HTMLParser 剔除危险标签并将主体转换为干净 Markdown。"""

    def __init__(self) -> None:
        """初始化片段缓冲区、跳过标签栈、链接与预格式化状态。"""
        super().__init__(convert_charrefs=True)
        self._pieces: list[str] = []
        self._skip_stack: list[str] = []
        self._in_pre = False
        self._link_href: str | None = None
        self._link_text: list[str] | None = None

    def _append(self, text: str) -> None:
        """向当前活动输出（链接缓存或主文档流）追加文本片段。"""
        if self._link_text is not None:
            self._link_text.append(text)
        else:
            self._pieces.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """处理开始标签：进入忽略区、换行块、标题、列表项、代码块或超链接。"""
        lower = tag.lower()
        if lower in _SKIP_CONTAINER_TAGS:
            self._skip_stack.append(lower)
            return
        if self._skip_stack:
            return
        if lower in _HEADING_LEVELS:
            level = _HEADING_LEVELS[lower]
            self._append(f"\n\n{'#' * level} ")
            return
        if lower == "pre":
            self._in_pre = True
            self._append("\n\n```\n")
            return
        if lower == "code" and not self._in_pre:
            self._append("`")
            return
        if lower == "br":
            self._append("\n")
            return
        if lower == "hr":
            self._append("\n\n---\n\n")
            return
        if lower == "li":
            self._append("\n- ")
            return
        if lower in _BLOCK_BREAK_TAGS:
            self._append("\n\n")
            return
        if lower == "a":
            attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
            href = attr_map.get("href", "")
            self._link_href = (
                href if href and not _UNSAFE_LINK_SCHEME_RE.match(href) else ""
            )
            self._link_text = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """处理自闭合标签，确保 <svg/> 或 <br/> 不破坏跳过栈。"""
        lower = tag.lower()
        if lower in _SKIP_CONTAINER_TAGS:
            return
        if not self._skip_stack and lower in ("br", "hr"):
            self.handle_starttag(lower, attrs)

    def handle_endtag(self, tag: str) -> None:
        """处理结束标签：退出忽略区、闭合超链接或还原块级换行。"""
        lower = tag.lower()
        if self._skip_stack:
            if lower in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == lower:
                        break
            return
        if lower == "a" and self._link_text is not None:
            label = _MULTI_SPACE_RE.sub(" ", "".join(self._link_text)).strip()
            href = self._link_href or ""
            self._link_text = None
            self._link_href = None
            if label and href:
                self._append(f"[{label}]({href})")
            elif label:
                self._append(label)
            elif href:
                self._append(href)
            return
        if lower in _HEADING_LEVELS:
            self._append("\n\n")
            return
        if lower == "pre":
            if self._in_pre:
                self._in_pre = False
                self._append("\n```\n\n")
            return
        if lower == "code" and not self._in_pre:
            self._append("`")
            return
        if lower in _BLOCK_BREAK_TAGS:
            self._append("\n\n")

    def handle_data(self, data: str) -> None:
        """收集非跳过区域文本并折叠 HTML 源文件中的多余横向空白。"""
        if self._skip_stack:
            return
        if self._in_pre:
            self._append(data)
            return
        collapsed = _MULTI_SPACE_RE.sub(
            " ", data.replace("\r\n", "\n").replace("\r", "\n")
        )
        collapsed = collapsed.replace("\n ", "\n").replace(" \n", "\n")
        self._append(collapsed)

    def render(self) -> str:
        """闭合未收尾链接并规范化连续空行后返回最终 Markdown 文本。"""
        if self._link_text is not None:
            leftover = "".join(self._link_text).strip()
            self._link_text = None
            self._link_href = None
            if leftover:
                self._pieces.append(leftover)
        raw = "".join(self._pieces)
        cleaned_lines = [line.rstrip() for line in raw.splitlines()]
        normalized = "\n".join(cleaned_lines)
        return _MULTI_BLANK_LINES_RE.sub("\n\n", normalized).strip()


def html_to_markdown(html: str) -> str:
    """剔除 script/style/iframe/noscript/svg 后将 HTML 转换为干净 Markdown。"""
    parser = _HtmlToMarkdownParser()
    parser.feed(html)
    parser.close()
    return parser.render()


def _truncate_chars(text: str, max_chars: int) -> tuple[str, bool]:
    """按 max_chars 截断网页正文，使含截断提示在内的总长度严格不超过上限。"""
    if len(text) <= max_chars:
        return text, False
    suffix = f"\n\n[内容已截断，原文共 {len(text)} 字符]"
    keep = max(0, max_chars - len(suffix))
    return f"{text[:keep]}{suffix}"[:max_chars], True


def web_fetch_tool(
    *,
    block_cross_url_redirects: bool | Callable[[], bool] = False,
) -> Tool:
    """创建防 SSRF 的公开网页抓取工具（支持可选污点重定向拦截回调）。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """抓取并转换公开网页为受长度限制的 Markdown/文本内容。"""
        request = _WebFetchInput.model_validate(arguments)
        block_redirects = (
            block_cross_url_redirects()
            if callable(block_cross_url_redirects)
            else block_cross_url_redirects
        ) or is_run_tainted()
        response = await fetch_url_safe(
            request.url,
            accept=DEFAULT_ACCEPT_HEADER,
            block_cross_url_redirects=block_redirects,
            stop=signal,
        )
        if response.content_type == "text/html":
            rendered = html_to_markdown(response.text)
        else:
            rendered = response.text.strip()
        output, truncated = _truncate_chars(rendered, request.max_chars)
        return ToolResult.from_text(
            output,
            metadata={
                "url": response.url,
                "status_code": response.status_code,
                "content_type": response.content_type,
                "truncated": truncated,
                "chars": len(output),
            },
        )

    return Tool(
        ToolDefinition(
            WEB_FETCH_TOOL,
            "抓取公开 http/https 网页并返回清洗后的 Markdown 或纯文本（仅公开公网地址，单次上限 40000 字符）。",
            build_tool_parameters(_WebFetchInput),
        ),
        execute,
        ToolMetadata(
            domain="web",
            risk_level="L2",
            source="builtin",
            requires_approval_always=False,
            content_trust="external",
            mutates_workspace=False,
            idempotency="read_only",
        ),
        input_model=_WebFetchInput,
    )
