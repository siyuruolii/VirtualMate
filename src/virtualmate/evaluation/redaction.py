"""提供评估快照与报告渲染专用的凭据与本机用户路径脱敏函数。"""

from __future__ import annotations

import re

from virtualmate.agent import redact_text

_WINDOWS_USER_HOME_RE = re.compile(
    r"(?i)([A-Za-z]:[/\\]Users[/\\])([^/\\\s\"'<>|,;:)\]]+)"
)
_MACOS_USER_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])(/Users/)([^/\s\"'<>|,;:)\]]+)")
_LINUX_USER_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])(/home/)([^/\s\"'<>|,;:)\]]+)")


def _scrub_user_paths(text: str) -> str:
    """掩码 Windows 与 POSIX 用户主目录路径中的本机用户名。"""
    scrubbed = _WINDOWS_USER_HOME_RE.sub(r"\1<REDACTED>", text)
    scrubbed = _MACOS_USER_HOME_RE.sub(r"\1<REDACTED>", scrubbed)
    return _LINUX_USER_HOME_RE.sub(r"\1<REDACTED>", scrubbed)


def redact_eval_text(text: str, *, max_chars: int | None = None) -> str:
    """先执行 Agent 凭据掩码与用户主目录脱敏，再按可选字符上限截断预览文本。"""
    scrubbed = _scrub_user_paths(redact_text(text))
    if max_chars is None:
        return scrubbed
    limit = max(0, max_chars)
    if len(scrubbed) <= limit:
        return scrubbed
    omitted = len(scrubbed) - limit
    return f"{scrubbed[:limit]}... [truncated {omitted} chars]"
