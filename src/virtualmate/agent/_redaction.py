"""运行轨迹内容脱敏与长度截断工具，严格执行先脱敏再截断。"""

import json
import re

from pydantic import JsonValue

_MAX_JSON_DEPTH = 6
_MAX_LIST_ITEMS = 20

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|passwd|authorization|cookie|credential|private[_-]?key)"
)
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_BEARER_TOKEN_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]{8,}")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")
_ENV_SECRET_RE = re.compile(
    r"(?i)\b(OPENAI_API_KEY|API_KEY|AUTH_TOKEN|SECRET_KEY)\s*[=:]\s*\S+"
)


def scrub_text(text: str) -> str:
    """对文本中的私钥、Bearer 凭据、API Key 与环境变量密钥执行正则掩码。"""
    scrubbed = _PEM_PRIVATE_KEY_RE.sub("<REDACTED_PRIVATE_KEY>", text)
    scrubbed = _BEARER_TOKEN_RE.sub("Bearer <REDACTED>", scrubbed)
    scrubbed = _SK_KEY_RE.sub("<REDACTED>", scrubbed)
    return _ENV_SECRET_RE.sub(r"\1=<REDACTED>", scrubbed)


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """按字符上限截断文本并附加截断标记，返回结果文本与是否发生截断。"""
    limit = max(0, max_chars)
    if len(text) <= limit:
        return text, False
    omitted = len(text) - limit
    return f"{text[:limit]}... [truncated {omitted} chars]", True


def scrub_and_truncate_text(
    text: str | None, max_chars: int
) -> tuple[str | None, bool]:
    """对可选文本先脱敏再截断；输入为 None 时直接返回 (None, False)。"""
    if text is None:
        return None, False
    return truncate_text(scrub_text(text), max_chars)


def scrub_json_value(value: JsonValue, *, _depth: int = 0) -> tuple[JsonValue, bool]:
    """递归掩码 JSON 敏感键与字符串值，限制最大嵌套深度和列表长度。"""
    if isinstance(value, str):
        return scrub_text(value), False
    if isinstance(value, dict):
        if _depth >= _MAX_JSON_DEPTH:
            return "<TRUNCATED>", True
        result: dict[str, JsonValue] = {}
        truncated = False
        for key, item in value.items():
            if _SENSITIVE_KEY_RE.search(key):
                result[key] = "<REDACTED>"
            else:
                scrubbed_item, item_truncated = scrub_json_value(
                    item, _depth=_depth + 1
                )
                result[key] = scrubbed_item
                truncated = truncated or item_truncated
        return result, truncated
    if isinstance(value, list):
        if _depth >= _MAX_JSON_DEPTH:
            return "<TRUNCATED>", True
        truncated = len(value) > _MAX_LIST_ITEMS
        items: list[JsonValue] = []
        for item in value[:_MAX_LIST_ITEMS]:
            scrubbed_item, item_truncated = scrub_json_value(item, _depth=_depth + 1)
            items.append(scrubbed_item)
            truncated = truncated or item_truncated
        return items, truncated
    return value, False


def scrub_tool_args(
    args: dict[str, JsonValue], max_chars: int
) -> tuple[dict[str, JsonValue] | str, bool]:
    """先对工具参数执行递归脱敏，再按字符上限决定保留字典或返回截断字符串。"""
    scrubbed, truncated = scrub_json_value(args)
    assert isinstance(scrubbed, dict)
    serialized = json.dumps(scrubbed, ensure_ascii=False)
    limit = max(0, max_chars)
    if len(serialized) <= limit:
        return scrubbed, truncated
    text, _ = truncate_text(serialized, limit)
    return text, True
