"""提供防 SSRF 的公开网页抓取：DNS 全 IP 校验、IP 钉扎直连、逐跳重定向校检与超时/体积上限。"""

import asyncio
import base64
import gzip
import http.client
import ipaddress
import json
import math
import os
import socket
import ssl
import threading
import urllib.request
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Literal
from urllib.parse import unquote, urljoin, urlsplit

from ..permission.path_guard import check_url_ssrf_precheck
from ..tool import INTERRUPTED, StopSignal, ToolError, TransientToolError

MAX_REDIRECT_HOPS = 5
FETCH_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_ACCEPT_HEADER = (
    "text/markdown, text/html;q=0.9, text/plain;q=0.8, application/json;q=0.7"
)
_USER_AGENT = "VirtualMate/1.0 (+https://github.com/siyuruolii/VirtualMate)"
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_FAKE_IP_NETWORK = ipaddress.IPv4Network("198.18.0.0/15")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class ResolvedAddress:
    """保存已通过公网可达性校验的套接字地址信息，用于直接绑定连接。"""

    family: int
    socktype: int
    proto: int
    ip: str
    sockaddr: tuple[str, int] | tuple[str, int, int, int]


@dataclass(frozen=True)
class SafeFetchResponse:
    """封装完成 SSRF 校验与解码后的安全网页抓取结果。"""

    url: str
    status_code: int
    content_type: str
    text: str


class _AbortHandle:
    """在后台线程执行阻塞网络 I/O 时响应 StopSignal 立即关闭活动套接字。"""

    def __init__(self) -> None:
        """初始化空套接字句柄与取消状态标记。"""
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._aborted = False

    @property
    def aborted(self) -> bool:
        """返回是否已触发取消中断。"""
        with self._lock:
            return self._aborted

    def set_socket(self, sock: socket.socket) -> None:
        """登记当前活动套接字；若已中止则立刻关闭以避免继续收发。"""
        with self._lock:
            if self._aborted:
                sock.close()
                raise ToolError(INTERRUPTED)
            self._socket = sock

    def clear_socket(self, sock: socket.socket) -> None:
        """清理已结束或替换的套接字引用。"""
        with self._lock:
            if self._socket is sock:
                self._socket = None

    def abort(self) -> None:
        """标记中止并立即关闭当前活动套接字以解除阻塞等待。"""
        with self._lock:
            self._aborted = True
            sock = self._socket
            self._socket = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def _create_socket(family: int, socktype: int, proto: int) -> socket.socket:
    """创建用于直连已校验公网 IP 的底层 TCP 套接字。"""
    return socket.socket(family, socktype, proto)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """直接连接到已校验 IP 的 HTTP 连接，保留原始 Host 头并避免二次 DNS 查询。"""

    def __init__(
        self,
        host: str,
        port: int,
        pinned: ResolvedAddress,
        abort_handle: _AbortHandle,
        timeout: float,
    ) -> None:
        """绑定目标主机名、端口、已校验地址与超时控制。"""
        super().__init__(host=host, port=port, timeout=timeout)
        self._pinned = pinned
        self._abort_handle = abort_handle

    def connect(self) -> None:
        """直接向已校验的 sockaddr 建立 TCP 连接，不经由域名二次解析。"""
        sock = _create_socket(
            self._pinned.family, self._pinned.socktype, self._pinned.proto
        )
        sock.settimeout(self.timeout)
        self._abort_handle.set_socket(sock)
        try:
            sock.connect(self._pinned.sockaddr)
        except BaseException:
            self._abort_handle.clear_socket(sock)
            sock.close()
            raise
        self.sock = sock


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """直接连接到已校验 IP 的 HTTPS 连接，保留 SNI 主机名与证书校验。"""

    def __init__(
        self,
        host: str,
        port: int,
        pinned: ResolvedAddress,
        ssl_context: ssl.SSLContext,
        abort_handle: _AbortHandle,
        timeout: float,
    ) -> None:
        """绑定目标主机名、已校验地址、TLS 上下文与中止句柄。"""
        super().__init__(host=host, port=port, timeout=timeout, context=ssl_context)
        self._pinned = pinned
        self._sni_host = host
        self._ssl_context = ssl_context
        self._abort_handle = abort_handle

    def connect(self) -> None:
        """直连已校验 IP 并按原始主机名完成 TLS SNI 与证书校验。"""
        raw_sock = _create_socket(
            self._pinned.family, self._pinned.socktype, self._pinned.proto
        )
        raw_sock.settimeout(self.timeout)
        self._abort_handle.set_socket(raw_sock)
        try:
            raw_sock.connect(self._pinned.sockaddr)
            tls_sock = self._ssl_context.wrap_socket(
                raw_sock, server_hostname=self._sni_host
            )
            self._abort_handle.set_socket(tls_sock)
        except BaseException:
            self._abort_handle.clear_socket(raw_sock)
            raw_sock.close()
            raise
        self.sock = tls_sock


def _is_fake_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断 IP 是否属于 RFC 2544 基准网段 198.18.0.0/15（常见 TUN Fake-IP 段）。"""
    return isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NETWORK


def _allow_fake_ip() -> bool:
    """读取 VIRTUALMATE_WEB_ALLOW_FAKE_IP 配置（默认开启，0/false/off 禁用）。"""
    raw = os.environ.get("VIRTUALMATE_WEB_ALLOW_FAKE_IP", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _is_literal_ip(host: str) -> bool:
    """判断主机名是否为字面量 IPv4/IPv6 地址。"""
    candidate = host.strip("[]")
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


def _matches_no_proxy(host: str) -> bool:
    """判断目标主机是否命中 NO_PROXY / no_proxy 环境变量直连白名单。"""
    raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not raw_no_proxy.strip():
        return False
    host_clean = host.strip("[]").lower().rstrip(".")
    try:
        host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = (
            ipaddress.ip_address(host_clean)
        )
    except ValueError:
        host_ip = None

    for raw_entry in raw_no_proxy.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if "/" in entry and host_ip is not None:
            try:
                if host_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                pass
            continue
        if entry.startswith("[") and "]" in entry:
            entry_host = entry[1 : entry.index("]")]
        elif entry.count(":") == 1:
            entry_host = entry.split(":", 1)[0]
        else:
            entry_host = entry
        if host_ip is not None:
            try:
                if host_ip == ipaddress.ip_address(entry_host):
                    return True
            except ValueError:
                continue
        else:
            pattern = entry_host.lstrip(".").rstrip(".")
            if pattern and (
                host_clean == pattern or host_clean.endswith(f".{pattern}")
            ):
                return True
    return False


def _validate_proxy_url(raw_proxy: str) -> str:
    """校验并规范化 HTTP/HTTPS 代理地址，非法协议或缺失主机名抛出 ToolError。"""
    candidate = raw_proxy.strip()
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    try:
        parsed = urlsplit(candidate)
        _ = parsed.port
    except ValueError as error:
        raise ToolError("代理配置地址格式无效。") from error
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ToolError("代理配置无效，仅支持 http 或 https 代理协议。")
    return candidate


def _resolve_proxy_url(scheme: str, host: str) -> str | None:
    """按 VIRTUALMATE_WEB_PROXY -> 环境变量代理 -> 系统代理顺序解析代理地址。"""
    raw_override = os.environ.get("VIRTUALMATE_WEB_PROXY", "").strip()
    lower_override = raw_override.lower()
    if lower_override in ("off", "none", "direct"):
        return None
    if lower_override not in ("", "auto"):
        if _matches_no_proxy(host):
            return None
        return _validate_proxy_url(raw_override)

    if _matches_no_proxy(host):
        return None

    env_keys = (
        ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        if scheme == "https"
        else ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )
    for key in env_keys:
        val = os.environ.get(key, "").strip()
        if val:
            return _validate_proxy_url(val)

    if urllib.request.proxy_bypass(host):
        return None
    sys_proxies = urllib.request.getproxies()
    sys_candidate = (
        sys_proxies.get(scheme)
        or sys_proxies.get("all")
        or (sys_proxies.get("http") if scheme == "https" else None)
    )
    if sys_candidate and sys_candidate.strip():
        return _validate_proxy_url(sys_candidate)
    return None


def _classify_verified_ip(
    host: str,
    raw_ip: str,
    *,
    allow_fake: bool,
    saw_public: bool,
    saw_fake: bool,
) -> tuple[bool, bool]:
    """校验单个解析 IP 属于纯公网地址或允许域名下的纯 Fake-IP，拒绝保留与混杂地址。"""
    try:
        parsed_ip = ipaddress.ip_address(raw_ip)
    except ValueError as error:
        raise ToolError(f"目标主机 {host} 返回无效 IP 地址：{raw_ip}") from error
    if is_public_ip(parsed_ip):
        saw_public = True
    elif allow_fake and _is_fake_ip(parsed_ip):
        saw_fake = True
    else:
        raise ToolError(
            f"SSRF 安全策略拒绝连接非公网或保留 IP 地址：{raw_ip}（主机 {host}）。"
        )
    if saw_public and saw_fake:
        raise ToolError(
            f"SSRF 安全策略拒绝混杂公网与保留地址的解析结果：{raw_ip}（主机 {host}）。"
        )
    return saw_public, saw_fake


def _verify_domain_before_proxy(host: str, port: int) -> None:
    """启用代理时对域名执行本机 DNS SSRF 核验，仅放行全公网 IP 或在允许时的全 Fake-IP (198.18.0.0/15)。"""
    if _is_literal_ip(host):
        return
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return
    allow_fake = _allow_fake_ip()
    saw_public = False
    saw_fake = False
    for _family, _socktype, _proto, _, raw_sockaddr in infos:
        raw_ip = str(raw_sockaddr[0]).split("%", 1)[0]
        saw_public, saw_fake = _classify_verified_ip(
            host,
            raw_ip,
            allow_fake=allow_fake,
            saw_public=saw_public,
            saw_fake=saw_fake,
        )


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """校验 IP 地址（含 IPv4 映射 IPv6 与 CGNAT 100.64.0.0/10）是否为公网可达地址。"""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and not is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and (
            not is_public_ip(ip.teredo[0]) or not is_public_ip(ip.teredo[1])
        ):
            return False
    elif ip in _CGNAT_NETWORK:
        return False
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def resolve_and_verify_host(host: str, port: int) -> tuple[ResolvedAddress, ...]:
    """解析目标主机全部 DNS 记录，要求全为合法公网 IP 或在允许时的域名全 Fake-IP (198.18.0.0/15)。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise ToolError(f"无法解析目标主机 {host}：{error}") from error

    allow_fake_for_domain = (not _is_literal_ip(host)) and _allow_fake_ip()
    verified: list[ResolvedAddress] = []
    seen: set[tuple[int, tuple[object, ...]]] = set()
    saw_public = False
    saw_fake = False
    for family, socktype, proto, _, raw_sockaddr in infos:
        raw_ip = str(raw_sockaddr[0]).split("%", 1)[0]
        saw_public, saw_fake = _classify_verified_ip(
            host,
            raw_ip,
            allow_fake=allow_fake_for_domain,
            saw_public=saw_public,
            saw_fake=saw_fake,
        )
        normalized_sockaddr: tuple[str, int] | tuple[str, int, int, int]
        if len(raw_sockaddr) >= 4:
            normalized_sockaddr = (
                str(raw_sockaddr[0]),
                int(raw_sockaddr[1]),
                int(raw_sockaddr[2]),
                int(raw_sockaddr[3]),
            )
        else:
            normalized_sockaddr = (str(raw_sockaddr[0]), int(raw_sockaddr[1]))
        key = (int(family), normalized_sockaddr)
        if key not in seen:
            seen.add(key)
            verified.append(
                ResolvedAddress(
                    family=int(family),
                    socktype=int(socktype) or socket.SOCK_STREAM,
                    proto=int(proto),
                    ip=raw_ip,
                    sockaddr=normalized_sockaddr,
                )
            )

    if not verified:
        raise ToolError(f"目标主机 {host} 未解析到可用的公网 IP 地址。")
    return tuple(verified)


def _is_allowed_content_type(media_type: str) -> bool:
    """检查响应 MIME 类型是否属于允许抓取的纯文本或结构化文本格式。"""
    return media_type.startswith("text/") or media_type in (
        "application/json",
        "application/xml",
    )


def _size_limit_message(max_response_bytes: int, *, decompressed: bool) -> str:
    """生成反映当前响应体积上限的中文错误提示。"""
    prefix = "解压后的响应体" if decompressed else "响应体"
    if max_response_bytes == MAX_RESPONSE_BYTES:
        return f"{prefix}超出 2 MiB 大小上限。"
    return f"{prefix}超出 {max_response_bytes} 字节大小上限。"


def _decompress_bounded(
    payload: bytes,
    encoding: str,
    *,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> bytes:
    """在指定解压上限内解压响应体，防止压缩炸弹耗尽内存。"""
    normalized = encoding.strip().lower()
    if not normalized or normalized == "identity":
        return payload
    if normalized == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif normalized == "deflate":
        decompressor = zlib.decompressobj(zlib.MAX_WBITS)
    else:
        raise ToolError(f"不支持的响应编码方式：{normalized}")
    chunks: list[bytes] = []
    total = 0
    offset = 0
    while offset < len(payload):
        piece = decompressor.decompress(
            payload[offset : offset + _READ_CHUNK_BYTES],
            max_response_bytes + 1 - total,
        )
        total += len(piece)
        if total > max_response_bytes or decompressor.unconsumed_tail:
            raise ToolError(_size_limit_message(max_response_bytes, decompressed=True))
        chunks.append(piece)
        offset += _READ_CHUNK_BYTES
    tail = decompressor.flush(max_response_bytes + 1 - total)
    if total + len(tail) > max_response_bytes:
        raise ToolError(_size_limit_message(max_response_bytes, decompressed=True))
    chunks.append(tail)
    return b"".join(chunks)


def _read_bounded_body(
    response: http.client.HTTPResponse,
    abort_handle: _AbortHandle,
    *,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> bytes:
    """按字节上限分块读取响应正文并及时响应取消中断。"""
    raw_length = response.getheader("Content-Length")
    if raw_length is not None:
        try:
            declared = int(raw_length.strip())
        except ValueError:
            declared = -1
        if declared > max_response_bytes:
            raise ToolError(_size_limit_message(max_response_bytes, decompressed=False))

    chunks: list[bytes] = []
    total = 0
    while True:
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED)
        chunk = response.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_response_bytes:
            raise ToolError(_size_limit_message(max_response_bytes, decompressed=False))
        chunks.append(chunk)
    payload = b"".join(chunks)
    encoding = response.getheader("Content-Encoding") or ""
    if encoding:
        try:
            return _decompress_bounded(
                payload, encoding, max_response_bytes=max_response_bytes
            )
        except (zlib.error, gzip.BadGzipFile) as error:
            raise ToolError("响应压缩内容解码失败。") from error
    return payload


def _parse_retry_after(raw: str | None) -> float | None:
    """解析 HTTP Retry-After 响应头（秒数或 HTTP-date），无效时返回 None。"""
    if raw is None:
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    try:
        seconds = float(trimmed)
    except ValueError:
        seconds = math.nan
    if math.isfinite(seconds):
        return max(0.0, seconds)
    try:
        parsed = parsedate_to_datetime(trimmed)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    delta = (parsed - datetime.now(UTC)).total_seconds()
    if not math.isfinite(delta):
        return None
    return max(0.0, delta)


def _translate_http_io_error(
    error: BaseException,
    abort_handle: _AbortHandle,
    timeout_seconds: float,
    *,
    phase: str,
) -> ToolError:
    """将 HTTP 请求或正文读取阶段的底层网络异常归类为可重试瞬时错误或不可重试错误。"""
    if abort_handle.aborted:
        return ToolError(INTERRUPTED)
    if isinstance(error, TimeoutError):
        return TransientToolError(
            f"网页抓取超时（超过 {timeout_seconds:g} 秒）。",
            side_effect_state="not_committed",
        )
    if isinstance(error, ssl.SSLError):
        return ToolError(f"TLS 证书或握手校验失败：{error}")
    if isinstance(
        error,
        (
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
            ConnectionResetError,
            BrokenPipeError,
        ),
    ):
        return TransientToolError(
            f"{phase}中断：{error}",
            side_effect_state="not_committed",
        )
    if isinstance(error, OSError):
        return TransientToolError(
            f"{phase}失败：{error}",
            side_effect_state="not_committed",
        )
    return ToolError(f"HTTP 协议解析失败：{error}")


def _connect_proxy_socket(
    proxy_host: str,
    proxy_port: int,
    proxy_label: str,
    timeout: float | None,
    abort_handle: _AbortHandle,
) -> socket.socket:
    """解析代理主机并建立可被 StopSignal 即时中断的底层 TCP 套接字连接。"""
    try:
        infos = socket.getaddrinfo(proxy_host, proxy_port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise TransientToolError(
            f"无法解析代理服务器 {proxy_label}：{error}",
            side_effect_state="not_committed",
        ) from error
    last_error: OSError | None = None
    for family, socktype, proto, _, raw_sockaddr in infos:
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED)
        sock = _create_socket(
            int(family), int(socktype) or socket.SOCK_STREAM, int(proto)
        )
        sock.settimeout(timeout)
        abort_handle.set_socket(sock)
        try:
            sock.connect(raw_sockaddr)
            return sock
        except OSError as error:
            abort_handle.clear_socket(sock)
            sock.close()
            last_error = error
    if abort_handle.aborted:
        raise ToolError(INTERRUPTED)
    raise TransientToolError(
        f"无法连接到代理服务器 {proxy_label}：{last_error}",
        side_effect_state="not_committed",
    ) from last_error


class _ProxyHTTPConnection(http.client.HTTPConnection):
    """经由 HTTP/HTTPS 代理转发明文 HTTP 请求的连接，支持 StopSignal 即时中止。"""

    def __init__(
        self,
        proxy_host: str,
        proxy_port: int,
        proxy_scheme: str,
        ssl_context: ssl.SSLContext,
        abort_handle: _AbortHandle,
        timeout: float,
    ) -> None:
        """初始化 HTTP 代理转发连接参数。"""
        super().__init__(host=proxy_host, port=proxy_port, timeout=timeout)
        self._proxy_scheme = proxy_scheme
        self._proxy_label = f"{proxy_host}:{proxy_port}"
        self._ssl_context = ssl_context
        self._abort_handle = abort_handle

    def connect(self) -> None:
        """建立到代理服务器的 TCP（及可选 HTTPS）连接并绑定中止句柄。"""
        sock = _connect_proxy_socket(
            self.host,
            self.port,
            self._proxy_label,
            self.timeout,
            self._abort_handle,
        )
        if self._proxy_scheme == "https":
            try:
                tls_sock = self._ssl_context.wrap_socket(
                    sock, server_hostname=self.host
                )
                self._abort_handle.set_socket(tls_sock)
                sock = tls_sock
            except BaseException:
                self._abort_handle.clear_socket(sock)
                sock.close()
                raise
        self.sock = sock


class _ProxyTunnelHTTPSConnection(http.client.HTTPSConnection):
    """经由 HTTP/HTTPS 代理建立 CONNECT 隧道并执行端到端 TLS 校验证书的 HTTPS 连接。"""

    def __init__(
        self,
        proxy_host: str,
        proxy_port: int,
        proxy_scheme: str,
        *,
        target_host: str,
        target_port: int,
        tunnel_headers: dict[str, str],
        ssl_context: ssl.SSLContext,
        abort_handle: _AbortHandle,
        timeout: float,
    ) -> None:
        """初始化代理隧道、目标主机 SNI 与中止句柄。"""
        super().__init__(
            host=proxy_host,
            port=proxy_port,
            timeout=timeout,
            context=ssl_context,
        )
        self._proxy_scheme = proxy_scheme
        self._proxy_label = f"{proxy_host}:{proxy_port}"
        self._target_host = target_host
        self._target_port = target_port
        self._tunnel_headers_map = dict(tunnel_headers)
        self._ssl_context = ssl_context
        self._abort_handle = abort_handle
        self.set_tunnel(target_host, target_port, headers=tunnel_headers or None)

    def connect(self) -> None:
        """连接代理、发送 CONNECT 隧道握手并按目标主机名完成端到端 TLS 校验。"""
        raw_sock = _connect_proxy_socket(
            self.host,
            self.port,
            self._proxy_label,
            self.timeout,
            self._abort_handle,
        )
        active_sock: socket.socket = raw_sock
        try:
            if self._proxy_scheme == "https":
                active_sock = self._ssl_context.wrap_socket(
                    raw_sock, server_hostname=self.host
                )
                self._abort_handle.set_socket(active_sock)
            _negotiate_connect_tunnel(
                active_sock,
                target_host=self._target_host,
                target_port=self._target_port,
                tunnel_headers=self._tunnel_headers_map,
                proxy_label=self._proxy_label,
            )
            tls_sock = self._ssl_context.wrap_socket(
                active_sock, server_hostname=self._target_host
            )
            self._abort_handle.set_socket(tls_sock)
            self.sock = tls_sock
        except BaseException:
            self._abort_handle.clear_socket(active_sock)
            try:
                active_sock.close()
            except OSError:
                pass
            self.sock = None
            raise


def _negotiate_connect_tunnel(
    sock: socket.socket,
    *,
    target_host: str,
    target_port: int,
    tunnel_headers: Mapping[str, str],
    proxy_label: str,
) -> None:
    """向代理发送 CONNECT 隧道握手并校验响应状态码，不泄露任何代理凭据。"""
    host_header = f"[{target_host}]" if ":" in target_host else target_host
    authority = f"{host_header}:{target_port}"
    lines = [
        f"CONNECT {authority} HTTP/1.1",
        f"Host: {authority}",
    ]
    for key, value in tunnel_headers.items():
        lines.append(f"{key}: {value}")
    lines.extend(("", ""))
    sock.sendall("\r\n".join(lines).encode("ascii"))
    response = http.client.HTTPResponse(sock, method="CONNECT")
    try:
        response.begin()
        status = response.status
    finally:
        response.close()
    if status == 200:
        return
    if 400 <= status < 500 and status != 429:
        raise ToolError(f"代理服务器 {proxy_label} 拒绝隧道连接（HTTP {status}）。")
    raise TransientToolError(
        f"代理服务器 {proxy_label} 隧道握手遇瞬时状态码 {status}。",
        side_effect_state="not_committed",
    )


def _build_proxy_auth_header(proxy_parsed: object) -> str | None:
    """从已解析代理 URL 构造可选 Basic Proxy-Authorization 请求头值。"""
    username = getattr(proxy_parsed, "username", None)
    password = getattr(proxy_parsed, "password", None)
    if username is None and password is None:
        return None
    raw_user = unquote(username or "")
    raw_pass = unquote(password or "")
    token = base64.b64encode(f"{raw_user}:{raw_pass}".encode()).decode("ascii")
    return f"Basic {token}"


def _open_proxy_connection(
    target_scheme: str,
    target_host: str,
    target_port: int,
    proxy_url: str,
    ssl_context: ssl.SSLContext,
    abort_handle: _AbortHandle,
    timeout: float,
) -> tuple[http.client.HTTPConnection, str | None]:
    """通过 HTTP/HTTPS 代理建立到目标站点的连接，返回 (连接对象, Proxy-Authorization 头值)。"""
    proxy_parsed = urlsplit(proxy_url)
    proxy_scheme = proxy_parsed.scheme.lower()
    proxy_host = proxy_parsed.hostname
    if not proxy_host:
        raise ToolError("代理配置缺少合法主机名。")
    proxy_port = proxy_parsed.port or (443 if proxy_scheme == "https" else 80)
    proxy_label = f"{proxy_host}:{proxy_port}"
    proxy_auth = _build_proxy_auth_header(proxy_parsed)

    conn: http.client.HTTPConnection
    if target_scheme == "https":
        tunnel_headers = {"Proxy-Authorization": proxy_auth} if proxy_auth else {}
        conn = _ProxyTunnelHTTPSConnection(
            proxy_host,
            proxy_port,
            proxy_scheme,
            target_host=target_host,
            target_port=target_port,
            tunnel_headers=tunnel_headers,
            ssl_context=ssl_context,
            abort_handle=abort_handle,
            timeout=timeout,
        )
    else:
        conn = _ProxyHTTPConnection(
            proxy_host,
            proxy_port,
            proxy_scheme,
            ssl_context,
            abort_handle,
            timeout,
        )
    try:
        conn.connect()
        return conn, (proxy_auth if target_scheme != "https" else None)
    except ToolError:
        conn.close()
        raise
    except ssl.SSLError as error:
        conn.close()
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED) from error
        raise ToolError(f"TLS 证书或握手校验失败：{error}") from error
    except OSError as error:
        conn.close()
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED) from error
        raise TransientToolError(
            f"无法通过代理 {proxy_label} 连接到目标服务器 {target_host}。",
            side_effect_state="not_committed",
        ) from error


def _open_pinned_connection(
    scheme: str,
    host: str,
    port: int,
    addresses: tuple[ResolvedAddress, ...],
    ssl_context: ssl.SSLContext,
    abort_handle: _AbortHandle,
    timeout: float,
) -> http.client.HTTPConnection:
    """依次尝试已校验公网 IP 建立连接，失败时抛出 ToolError 或 TransientToolError。"""
    last_error: OSError | None = None
    for addr in addresses:
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED)
        conn: http.client.HTTPConnection
        if scheme == "https":
            conn = _PinnedHTTPSConnection(
                host, port, addr, ssl_context, abort_handle, timeout
            )
        else:
            conn = _PinnedHTTPConnection(host, port, addr, abort_handle, timeout)
        try:
            conn.connect()
            return conn
        except ssl.SSLError as error:
            conn.close()
            if abort_handle.aborted:
                raise ToolError(INTERRUPTED) from error
            raise ToolError(f"TLS 证书或握手校验失败：{error}") from error
        except OSError as error:
            conn.close()
            last_error = error
    if abort_handle.aborted:
        raise ToolError(INTERRUPTED)
    raise TransientToolError(
        f"无法连接到目标服务器 {host}：{last_error}",
        side_effect_state="not_committed",
    ) from last_error


def _merge_request_headers(
    accept: str, extra_headers: Mapping[str, str] | None
) -> dict[str, str]:
    """合并默认安全请求头与调用方自定义请求头（按大小写不敏感覆盖）。"""
    merged: dict[str, str] = {
        "Accept": accept,
        "Accept-Encoding": "identity",
        "User-Agent": _USER_AGENT,
        "Connection": "close",
    }
    if not extra_headers:
        return merged
    lowered_keys = {key.lower(): key for key in merged}
    for key, value in extra_headers.items():
        existing = lowered_keys.get(key.lower())
        if existing is not None and existing != key:
            merged.pop(existing, None)
        merged[key] = value
        lowered_keys[key.lower()] = key
    return merged


def _request_sync(
    url: str,
    *,
    method: Literal["GET", "POST"] = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    accept: str = DEFAULT_ACCEPT_HEADER,
    block_cross_url_redirects: bool = False,
    allow_redirects: bool = True,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    retry_all_5xx: bool = False,
    timeout_seconds: float,
    abort_handle: _AbortHandle,
    ssl_context: ssl.SSLContext | None,
) -> SafeFetchResponse:
    """在线程中执行带逐跳 SSRF 校验、可选重定向控制与有界读取的同步 HTTP 请求。"""
    current_url = url
    deadline = monotonic() + timeout_seconds
    resolved_ssl = ssl_context or ssl.create_default_context()
    req_headers = _merge_request_headers(accept, headers)

    for hop in range(MAX_REDIRECT_HOPS + 1):
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED)
        normalized_url, precheck_error = check_url_ssrf_precheck(current_url)
        if precheck_error is not None or normalized_url is None:
            raise ToolError(precheck_error or "URL 未通过 SSRF 安全检查。")

        parsed = urlsplit(normalized_url)
        host = parsed.hostname
        if not host:
            raise ToolError("URL 缺少合法主机名。")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        proxy_url = _resolve_proxy_url(parsed.scheme, host)
        if proxy_url is not None:
            _verify_domain_before_proxy(host, port)

        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TransientToolError(
                f"网页抓取超时（超过 {timeout_seconds:g} 秒）。",
                side_effect_state="not_committed",
            )

        proxy_auth_for_hop: str | None = None
        if proxy_url is not None:
            conn, proxy_auth_for_hop = _open_proxy_connection(
                parsed.scheme,
                host,
                port,
                proxy_url,
                resolved_ssl,
                abort_handle,
                remaining,
            )
        else:
            addresses = resolve_and_verify_host(host, port)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TransientToolError(
                    f"网页抓取超时（超过 {timeout_seconds:g} 秒）。",
                    side_effect_state="not_committed",
                )
            conn = _open_pinned_connection(
                parsed.scheme,
                host,
                port,
                addresses,
                resolved_ssl,
                abort_handle,
                remaining,
            )
        response: http.client.HTTPResponse | None = None
        try:
            hop_headers = dict(req_headers)
            if proxy_url is not None and parsed.scheme == "http":
                target = normalized_url
                if proxy_auth_for_hop is not None:
                    hop_headers["Proxy-Authorization"] = proxy_auth_for_hop
            else:
                target = parsed.path or "/"
                if parsed.query:
                    target = f"{target}?{parsed.query}"
            try:
                conn.request(method, target, body=body, headers=hop_headers)
                response = conn.getresponse()
            except (TimeoutError, OSError, http.client.HTTPException) as error:
                raise _translate_http_io_error(
                    error, abort_handle, timeout_seconds, phase="网页请求"
                ) from error

            status = response.status
            if status in _REDIRECT_STATUSES:
                if not allow_redirects:
                    raise ToolError(f"请求遇到未预期的重定向状态码 HTTP {status}。")
                location = response.getheader("Location")
                if not location:
                    raise ToolError(f"HTTP {status} 重定向响应缺少 Location 头。")
                candidate_next = urljoin(normalized_url, location.strip())
                next_norm, next_error = check_url_ssrf_precheck(candidate_next)
                if next_error is not None or next_norm is None:
                    raise ToolError(
                        next_error or "重定向目标 URL 未通过 SSRF 安全检查。"
                    )
                if block_cross_url_redirects and next_norm != normalized_url:
                    raise ToolError(
                        f"当前运行处于污点状态，已拒绝跨 URL 自动重定向：{next_norm}"
                    )
                if hop >= MAX_REDIRECT_HOPS:
                    raise ToolError(f"网页重定向次数超过 {MAX_REDIRECT_HOPS} 次上限。")
                current_url = next_norm
                continue

            if status in _TRANSIENT_HTTP_STATUSES or (
                retry_all_5xx and 500 <= status <= 599
            ):
                retry_after = _parse_retry_after(response.getheader("Retry-After"))
                raise TransientToolError(
                    f"网页请求遇到瞬时状态码 {status}。",
                    side_effect_state="not_committed",
                    retry_after=retry_after,
                )

            if status >= 400:
                raise ToolError(f"网页请求失败，HTTP 状态码 {status}。")

            raw_ct = response.getheader("Content-Type")
            media_type = (
                response.headers.get_content_type().lower()
                if raw_ct is not None
                else "text/plain"
            )
            if not _is_allowed_content_type(media_type):
                raise ToolError(
                    f"不支持的响应内容类型：{media_type}，仅允许 text/*、application/json 或 application/xml。"
                )

            try:
                body_bytes = _read_bounded_body(
                    response, abort_handle, max_response_bytes=max_response_bytes
                )
            except ToolError:
                raise
            except (TimeoutError, OSError, http.client.HTTPException) as error:
                raise _translate_http_io_error(
                    error, abort_handle, timeout_seconds, phase="网页正文读取"
                ) from error
            charset = response.headers.get_content_charset() or "utf-8"
            try:
                text = body_bytes.decode(charset, errors="replace")
            except LookupError:
                text = body_bytes.decode("utf-8", errors="replace")
            return SafeFetchResponse(
                url=normalized_url,
                status_code=status,
                content_type=media_type,
                text=text,
            )
        finally:
            if response is not None:
                response.close()
            if conn.sock is not None:
                abort_handle.clear_socket(conn.sock)
            conn.close()

    raise ToolError(f"网页重定向次数超过 {MAX_REDIRECT_HOPS} 次上限。")


async def _run_with_abort(
    call: Callable[[_AbortHandle], SafeFetchResponse],
    *,
    stop: StopSignal | None,
) -> SafeFetchResponse:
    """在后台线程执行同步网络请求，并在收到 StopSignal 时立即关闭底层活动套接字。"""
    if stop is not None and stop.is_set():
        raise ToolError(INTERRUPTED)

    abort_handle = _AbortHandle()
    fetch_task = asyncio.create_task(asyncio.to_thread(call, abort_handle))
    if stop is None:
        return await fetch_task

    stop_task = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((fetch_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set() and not fetch_task.done():
            abort_handle.abort()
            await asyncio.gather(fetch_task, return_exceptions=True)
            raise ToolError(INTERRUPTED)
        return await fetch_task
    finally:
        for task in (fetch_task, stop_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(fetch_task, stop_task, return_exceptions=True)


async def fetch_url_safe(
    url: str,
    *,
    accept: str = DEFAULT_ACCEPT_HEADER,
    block_cross_url_redirects: bool = False,
    timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    stop: StopSignal | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> SafeFetchResponse:
    """异步执行防 SSRF 安全网页抓取，并在收到 StopSignal 时立刻关闭底层连接。"""
    return await _run_with_abort(
        lambda abort_handle: _request_sync(
            url,
            method="GET",
            accept=accept,
            block_cross_url_redirects=block_cross_url_redirects,
            allow_redirects=True,
            max_response_bytes=MAX_RESPONSE_BYTES,
            retry_all_5xx=False,
            timeout_seconds=timeout_seconds,
            abort_handle=abort_handle,
            ssl_context=ssl_context,
        ),
        stop=stop,
    )


async def request_url_safe(
    url: str,
    *,
    method: Literal["GET", "POST"] = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    accept: str = "application/json",
    allow_redirects: bool = False,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    stop: StopSignal | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> SafeFetchResponse:
    """异步执行防 SSRF 的钉扎 HTTP/HTTPS 请求，支持自定义请求方法/头/体积上限与 429/5xx 瞬时重试分类。"""
    return await _run_with_abort(
        lambda abort_handle: _request_sync(
            url,
            method=method,
            headers=headers,
            body=body,
            accept=accept,
            block_cross_url_redirects=False,
            allow_redirects=allow_redirects,
            max_response_bytes=max_response_bytes,
            retry_all_5xx=True,
            timeout_seconds=timeout_seconds,
            abort_handle=abort_handle,
            ssl_context=ssl_context,
        ),
        stop=stop,
    )


async def post_json_safe(
    url: str,
    *,
    payload: object,
    headers: Mapping[str, str] | None = None,
    accept: str = "application/json",
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    stop: StopSignal | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> SafeFetchResponse:
    """异步执行防 SSRF 的钉扎 JSON POST 请求（禁用自动重定向，支持 StopSignal 与瞬时失败分类）。"""
    encoded_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    merged_headers: dict[str, str] = {"Content-Type": "application/json"}
    if headers:
        merged_headers.update(headers)
    return await request_url_safe(
        url,
        method="POST",
        headers=merged_headers,
        body=encoded_body,
        accept=accept,
        allow_redirects=False,
        max_response_bytes=max_response_bytes,
        timeout_seconds=timeout_seconds,
        stop=stop,
        ssl_context=ssl_context,
    )
