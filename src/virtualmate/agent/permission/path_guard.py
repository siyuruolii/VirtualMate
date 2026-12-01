"""提供纯同步工作区相对路径、敏感路径、恢复区屏蔽、cwd 解析与 URL SSRF 预检。"""

import ipaddress
import ntpath
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

TRASH_DIR_NAME = ".virtualmate_trash"

_SENSITIVE_FILENAMES: frozenset[str] = frozenset(
    {".npmrc", ".pypirc", ".netrc", "credentials.json"}
)
_SENSITIVE_EXTENSIONS: tuple[str, ...] = (".pem", ".key", ".p12", ".pfx", ".jks")
_SENSITIVE_KEY_PREFIXES: tuple[str, ...] = ("id_rsa", "id_ed25519", "id_ecdsa")
_SENSITIVE_DIR_SEGMENTS: frozenset[str] = frozenset({".ssh", ".aws", ".gnupg"})
_FORBIDDEN_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
)
_URL_CANDIDATE_RE = re.compile(
    r"https?://[^\s<>\"'`\u3000-\u303f\uff00-\uffef]+", re.IGNORECASE
)
_TRAILING_PUNCTUATION = ".,;:!?'\"`>，。；：！？、”’」』】》）"


def _is_sensitive_parts(parts: tuple[str, ...]) -> str | None:
    """检查路径段是否命中恢复区、敏感凭据目录或凭据文件拒绝清单。"""
    lower_parts = tuple(part.lower() for part in parts)
    if TRASH_DIR_NAME in lower_parts:
        return "禁止在工具中直接访问或操作工作区恢复区 .virtualmate_trash/。"
    for segment in lower_parts:
        if segment in _SENSITIVE_DIR_SEGMENTS:
            return f"路径命中敏感凭据目录拒绝清单：{segment}"
    for index in range(len(lower_parts) - 1):
        if lower_parts[index] == ".git" and lower_parts[index + 1] == "config":
            return "路径命中敏感配置拒绝清单：.git/config"
    filename = lower_parts[-1]
    if (
        filename == ".env"
        or filename.startswith(".env.")
        or filename in _SENSITIVE_FILENAMES
        or filename.endswith(_SENSITIVE_EXTENSIONS)
        or filename.startswith(_SENSITIVE_KEY_PREFIXES)
        or (filename.startswith("service-account") and filename.endswith(".json"))
    ):
        return f"路径命中敏感凭据文件拒绝清单：{parts[-1]}"
    return None


def check_workspace_path(
    raw: str, *, allow_dot: bool = False
) -> tuple[str | None, str | None]:
    """校验工作区相对路径安全性与敏感路径清单，返回 (规范化相对路径, 错误原因)。"""
    if not raw or "\0" in raw:
        return None, "请提供工作区内的有效相对路径。"
    if raw.startswith(("/", "\\")) or ntpath.splitdrive(raw)[0]:
        return None, "禁止使用绝对路径或驱动器路径，请提供工作区相对路径。"
    unified = raw.replace("\\", "/")
    if allow_dot and unified in (".", "./"):
        return ".", None
    parts = tuple(unified.split("/"))
    for part in parts:
        if (
            not part
            or part in (".", "..")
            or ":" in part
            or ntpath.isreserved(part)
            or part.endswith((".", " "))
        ):
            return None, "路径包含非法段、跳转、备用数据流或系统保留名称。"
    sensitive_reason = _is_sensitive_parts(parts)
    if sensitive_reason is not None:
        return None, sensitive_reason
    return "/".join(parts), None


def is_sensitive_path(raw: str, *, allow_dot: bool = False) -> bool:
    """判断给定相对路径是否非法或命中敏感路径/恢复区拦截规则。"""
    _, error = check_workspace_path(raw, allow_dot=allow_dot)
    return error is not None


def resolve_workspace_cwd(workspace_root: Path, raw_cwd: str) -> Path | None:
    """使用 strict=True 解析并验证 bash 工作目录位于工作区根目录内且为真实目录。"""
    if not raw_cwd.strip() or "\0" in raw_cwd:
        return None
    try:
        root = workspace_root.resolve(strict=True)
        cwd = (root / Path(raw_cwd)).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return None
    if not cwd.is_relative_to(root) or not cwd.is_dir():
        return None
    return cwd


def normalize_url(raw_url: str) -> str | None:
    """将 http/https URL 规范化（小写主机、去默认端口、保留精确查询串、剥离片段）。"""
    candidate = raw_url.strip()
    if not candidate or "\0" in candidate:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    raw_host = parsed.hostname
    if not raw_host:
        return None
    host = raw_host.lower().rstrip(".")
    if not host:
        return None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断 IP 地址（含 IPv4 映射 IPv6）是否属于非公网、回环、内网或保留地址。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_forbidden_ip(ip.ipv4_mapped):
            return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def check_url_ssrf_precheck(raw_url: str) -> tuple[str | None, str | None]:
    """执行 web_fetch 纯同步 URL SSRF 预检，返回 (规范化 URL, 拦截原因)。"""
    candidate = raw_url.strip()
    if not candidate or "\0" in candidate:
        return None, "URL 不能为空且不能包含 NUL 字节。"
    if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return None, "URL 不能包含空白或控制字符。"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None, "URL 格式无效。"
    if parsed.scheme.lower() not in ("http", "https"):
        return None, "仅允许 http 或 https 协议的公开网页 URL。"
    if parsed.username is not None or parsed.password is not None:
        return None, "SSRF 安全策略禁止在 URL 中包含 user:pass@ 凭据。"
    normalized = normalize_url(candidate)
    if normalized is None:
        return None, "URL 缺少合法主机名或端口号无效。"
    host = urlsplit(normalized).hostname
    if not host:
        return None, "URL 缺少合法主机名。"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_forbidden_ip(ip):
            return None, f"SSRF 安全策略拒绝访问非公网或保留 IP 地址：{host}"
        return normalized, None
    if host == "localhost" or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        return None, f"SSRF 安全策略拒绝访问本地或内网保留主机名：{host}"
    return normalized, None


def _strip_trailing_url_punctuation(token: str) -> str:
    """剥离自然语言文本中紧跟在 URL 末尾的标点与不成对右括号。"""
    trimmed = token.rstrip(_TRAILING_PUNCTUATION)
    while trimmed.endswith(")") and trimmed.count(")") > trimmed.count("("):
        trimmed = trimmed[:-1].rstrip(_TRAILING_PUNCTUATION)
    while trimmed.endswith("]") and trimmed.count("]") > trimmed.count("["):
        trimmed = trimmed[:-1].rstrip(_TRAILING_PUNCTUATION)
    return trimmed


def extract_user_urls(text: str) -> frozenset[str]:
    """从当前 UserMessage 原文提取并规范化所有 http/https URL（精确保留查询串）。"""
    urls: set[str] = set()
    for match in _URL_CANDIDATE_RE.finditer(text):
        cleaned = _strip_trailing_url_punctuation(match.group(0))
        normalized = normalize_url(cleaned)
        if normalized is not None:
            urls.add(normalized)
    return frozenset(urls)
