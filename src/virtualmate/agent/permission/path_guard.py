"""提供纯同步文件系统路径解析、双路径敏感凭据拦截、信任写区判定、工作区删除路径校验与 URL SSRF 预检。"""

import ipaddress
import ntpath
import os
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

TRASH_DIR_NAME = ".virtualmate_trash"
RELATIVE_WITHOUT_WORKSPACE_ERROR = (
    "未配置工作区目录，无法解析相对路径；请提供绝对路径或为角色配置工作区。"
)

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
        filename.startswith(".env")
        or filename in _SENSITIVE_FILENAMES
        or filename.endswith(_SENSITIVE_EXTENSIONS)
        or filename.startswith(_SENSITIVE_KEY_PREFIXES)
        or (filename.startswith("service-account") and filename.endswith(".json"))
    ):
        return f"路径命中敏感凭据文件拒绝清单：{parts[-1]}"
    return None


def _has_invalid_ads_or_reserved(path: Path, raw: str) -> str | None:
    """检查路径段是否包含 Windows 备用数据流 ':'、系统保留名或非法结尾字符。"""
    path_str = str(path)
    if path.is_absolute():
        _, tail = ntpath.splitdrive(path_str)
        if ":" in tail:
            return "路径包含非法备用数据流 ':'。"
    elif ":" in path_str or ":" in raw:
        return "路径包含非法备用数据流或未锚定驱动器号 ':'。"

    segments = path.parts[1:] if path.anchor else path.parts
    for part in segments:
        if not part or part in (".", ".."):
            continue
        if ":" in part or ntpath.isreserved(part) or part.endswith((".", " ")):
            return "路径包含非法段、备用数据流或系统保留名称。"
    return None


def _resolve_deepest_real_path(lexical: Path) -> Path:
    """解析真实目标路径；若目标文件尚未存在，则从最深已存在祖先解析链接并保留后缀。"""
    current = lexical
    suffix_parts: list[str] = []
    while True:
        try:
            current.lstat()
            break
        except (FileNotFoundError, NotADirectoryError):
            parent = current.parent
            if parent == current:
                break
            suffix_parts.append(current.name)
            current = parent
    resolved_base = current.resolve(strict=False)
    for part in reversed(suffix_parts):
        resolved_base = resolved_base / part
    return resolved_base


def resolve_fs_path(
    raw: str,
    workspace_root: Path | None,
    *,
    allow_dot: bool = False,
) -> tuple[Path | None, str | None]:
    """解析相对、绝对或 ~ 路径，并在词法路径与真实解析路径上双重校验敏感凭据拒绝清单。"""
    if not raw or not raw.strip() or "\0" in raw:
        return None, "路径不能为空且不能包含 NUL 字节。"

    normalized_raw = raw.replace("\\", "/")
    if not allow_dot and normalized_raw.strip() in (".", "./"):
        return None, "请提供有效的文件路径。"

    if normalized_raw.startswith("~"):
        candidate = Path(normalized_raw).expanduser()
        if not candidate.is_absolute():
            return None, "无法展开用户主目录路径。"
    else:
        candidate = Path(normalized_raw)

    invalid_reason = _has_invalid_ads_or_reserved(candidate, normalized_raw)
    if invalid_reason is not None:
        return None, invalid_reason

    if candidate.is_absolute():
        lexical = Path(os.path.normpath(str(candidate)))
    else:
        raw_segments = tuple(
            part for part in candidate.parts if part not in ("", ".", "..")
        )
        if raw_segments:
            sensitive_raw = _is_sensitive_parts(raw_segments)
            if sensitive_raw is not None:
                return None, sensitive_raw
        if workspace_root is None:
            return None, RELATIVE_WITHOUT_WORKSPACE_ERROR
        lexical = Path(os.path.normpath(str(workspace_root / candidate)))

    lexical_segments = lexical.parts[1:] if lexical.anchor else lexical.parts
    if lexical_segments:
        sensitive_lexical = _is_sensitive_parts(lexical_segments)
        if sensitive_lexical is not None:
            return None, sensitive_lexical

    try:
        resolved = _resolve_deepest_real_path(lexical)
    except (OSError, RuntimeError):
        return None, "无法解析目标路径。"

    resolved_segments = resolved.parts[1:] if resolved.anchor else resolved.parts
    if resolved_segments:
        sensitive_resolved = _is_sensitive_parts(resolved_segments)
        if sensitive_resolved is not None:
            return None, sensitive_resolved

    return resolved, None


def is_in_trusted_write_zone(
    resolved: Path,
    workspace_root: Path | None,
    allowed_directories: tuple[Path, ...],
) -> bool:
    """判定已解析目标路径是否位于当前工作区或全局信任目录白名单内。"""
    try:
        target_resolved = _resolve_deepest_real_path(resolved)
    except (OSError, RuntimeError):
        return False

    if workspace_root is not None:
        ws_resolved: Path | None = None
        try:
            candidate_ws = _resolve_deepest_real_path(workspace_root)
            if not candidate_ws.exists() or candidate_ws.is_dir():
                ws_resolved = candidate_ws
        except (OSError, RuntimeError):
            ws_resolved = None
        if ws_resolved is not None and target_resolved.is_relative_to(ws_resolved):
            return True

    for root in allowed_directories:
        try:
            root_resolved = root.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not root_resolved.is_dir():
            continue
        if target_resolved.is_relative_to(root_resolved):
            return True
    return False


def check_workspace_path(
    raw: str, *, allow_dot: bool = False
) -> tuple[str | None, str | None]:
    """校验工作区相对路径安全性与敏感路径清单，返回 (规范化相对路径, 错误原因)。"""
    if not raw or "\0" in raw:
        return None, "请提供工作区内的有效相对路径。"
    if (
        raw.startswith(("/", "\\"))
        or raw == "~"
        or raw.startswith(("~/", "~\\"))
        or ntpath.splitdrive(raw)[0]
    ):
        return None, "禁止使用绝对路径、主目录路径或驱动器路径，请提供工作区相对路径。"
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
