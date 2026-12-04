"""运行轨迹与工具输出内容脱敏与长度截断工具，严格执行先脱敏再截断。"""

import json
import re

from pydantic import JsonValue

from virtualmate.messages import TextContent, ToolResult

_MAX_JSON_DEPTH = 6
_MAX_LIST_ITEMS = 20

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|passwd|authorization|cookie|credential|private[_-]?key)"
)
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_BEARER_TOKEN_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]{8,}")
_PREFIXED_SK_KEY_RE = re.compile(r"\bsk-(?:ant|proj)-[A-Za-z0-9_\-]{8,}\b")
_STRIPE_KEY_RE = re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{12,}\b")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{12,}\b")
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})\b"
)
_SLACK_TOKEN_RE = re.compile(r"\bxox[a-zA-Z]-[A-Za-z0-9\-]{8,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}\b")
_HF_TOKEN_RE = re.compile(r"\bhf_[A-Za-z0-9]{12,}\b")
_URL_CREDENTIALS_RE = re.compile(r"(://)([^/\s:@]+):([^/\s@]+)@")
_ENV_SECRET_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:_API_KEY|_SECRET(?:_KEY|_ACCESS_KEY)?|_TOKEN|_PASSWORD|_PASSWD)|OPENAI_API_KEY|API_KEY|AUTH_TOKEN|SECRET_KEY)\s*([=:])\s*(?:\"[^\"]*\"|'[^']*'|\S+)"
)


def scrub_text(text: str) -> str:
    """对文本中的私钥、Bearer 凭据、主流平台密钥、URL 凭据与环境变量密钥执行正则掩码。"""
    scrubbed = _PEM_PRIVATE_KEY_RE.sub("<REDACTED_PRIVATE_KEY>", text)
    scrubbed = _BEARER_TOKEN_RE.sub("Bearer <REDACTED>", scrubbed)
    scrubbed = _PREFIXED_SK_KEY_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _STRIPE_KEY_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _SK_KEY_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _AWS_KEY_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _GITHUB_TOKEN_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _SLACK_TOKEN_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _GOOGLE_API_KEY_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _HF_TOKEN_RE.sub("<REDACTED>", scrubbed)
    scrubbed = _URL_CREDENTIALS_RE.sub(r"\1<REDACTED>:<REDACTED>@", scrubbed)
    return _ENV_SECRET_RE.sub(r"\1\2<REDACTED>", scrubbed)


def redact_text(text: str) -> str:
    """对文本中的凭据、密钥与私有令牌执行脱敏掩码（公开脱敏入口）。"""
    return scrub_text(text)


def scrub_text_blocks(
    blocks: tuple[TextContent, ...],
) -> tuple[tuple[TextContent, ...], bool]:
    """对文本块序列执行逐块凭据掩码，返回脱敏后序列与是否发生替换的标记。"""
    changed = False
    scrubbed_blocks: list[TextContent] = []
    for block in blocks:
        scrubbed_text = scrub_text(block.text)
        if scrubbed_text != block.text:
            changed = True
            scrubbed_blocks.append(block.model_copy(update={"text": scrubbed_text}))
        else:
            scrubbed_blocks.append(block)
    return tuple(scrubbed_blocks), changed


def _scrub_metadata_value(value: JsonValue) -> tuple[JsonValue, bool]:
    """递归对工具结果元数据中的敏感键名与字符串值执行凭据掩码，保留完整结构。"""
    if isinstance(value, str):
        scrubbed = scrub_text(value)
        return scrubbed, scrubbed != value
    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        changed = False
        for key, item in value.items():
            if _SENSITIVE_KEY_RE.search(key):
                if item != "<REDACTED>":
                    changed = True
                result[key] = "<REDACTED>"
            else:
                scrubbed_item, item_changed = _scrub_metadata_value(item)
                result[key] = scrubbed_item
                changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        items: list[JsonValue] = []
        changed = False
        for item in value:
            scrubbed_item, item_changed = _scrub_metadata_value(item)
            items.append(scrubbed_item)
            changed = changed or item_changed
        return items, changed
    return value, False


def scrub_tool_result(
    result: ToolResult, *, record_metadata: bool = True
) -> ToolResult:
    """对工具最终返回文本块与元数据字符串执行凭据掩码，可选写入 secrets_scrubbed 标记。"""
    scrubbed_blocks, content_changed = scrub_text_blocks(result.content)
    scrubbed_meta, meta_changed = _scrub_metadata_value(result.metadata)
    assert isinstance(scrubbed_meta, dict)
    secrets_scrubbed = content_changed or meta_changed
    if record_metadata:
        scrubbed_meta = {**scrubbed_meta, "secrets_scrubbed": secrets_scrubbed}
    return result.model_copy(
        update={"content": scrubbed_blocks, "metadata": scrubbed_meta}
    )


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
