"""提供防 SSRF 的公开网页抓取：DNS 全 IP 校验、IP 钉扎直连、逐跳重定向校检与超时/体积上限。"""

import asyncio
import gzip
import http.client
import ipaddress
import math
import socket
import ssl
import threading
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic
from urllib.parse import urljoin, urlsplit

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
    """解析目标主机全部 DNS 记录，要求所有返回 IP 均为合法公网地址。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise ToolError(f"无法解析目标主机 {host}：{error}") from error

    verified: list[ResolvedAddress] = []
    seen: set[tuple[int, tuple[object, ...]]] = set()
    for family, socktype, proto, _, raw_sockaddr in infos:
        raw_ip = str(raw_sockaddr[0]).split("%", 1)[0]
        try:
            parsed_ip = ipaddress.ip_address(raw_ip)
        except ValueError as error:
            raise ToolError(f"目标主机 {host} 返回无效 IP 地址：{raw_ip}") from error
        if not is_public_ip(parsed_ip):
            raise ToolError(
                f"SSRF 安全策略拒绝连接非公网或保留 IP 地址：{raw_ip}（主机 {host}）。"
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


def _decompress_bounded(payload: bytes, encoding: str) -> bytes:
    """在 2 MiB 解压上限内解压响应体，防止压缩炸弹耗尽内存。"""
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
            payload[offset : offset + _READ_CHUNK_BYTES], MAX_RESPONSE_BYTES + 1 - total
        )
        total += len(piece)
        if total > MAX_RESPONSE_BYTES or decompressor.unconsumed_tail:
            raise ToolError("解压后的响应体超出 2 MiB 大小上限。")
        chunks.append(piece)
        offset += _READ_CHUNK_BYTES
    tail = decompressor.flush(MAX_RESPONSE_BYTES + 1 - total)
    if total + len(tail) > MAX_RESPONSE_BYTES:
        raise ToolError("解压后的响应体超出 2 MiB 大小上限。")
    chunks.append(tail)
    return b"".join(chunks)


def _read_bounded_body(
    response: http.client.HTTPResponse, abort_handle: _AbortHandle
) -> bytes:
    """按 2 MiB 上限分块读取响应正文并及时响应取消中断。"""
    raw_length = response.getheader("Content-Length")
    if raw_length is not None:
        try:
            declared = int(raw_length.strip())
        except ValueError:
            declared = -1
        if declared > MAX_RESPONSE_BYTES:
            raise ToolError("响应体超出 2 MiB 大小上限。")

    chunks: list[bytes] = []
    total = 0
    while True:
        if abort_handle.aborted:
            raise ToolError(INTERRUPTED)
        chunk = response.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ToolError("响应体超出 2 MiB 大小上限。")
        chunks.append(chunk)
    payload = b"".join(chunks)
    encoding = response.getheader("Content-Encoding") or ""
    if encoding:
        try:
            return _decompress_bounded(payload, encoding)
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


def _fetch_sync(
    url: str,
    *,
    accept: str,
    block_cross_url_redirects: bool,
    timeout_seconds: float,
    abort_handle: _AbortHandle,
    ssl_context: ssl.SSLContext | None,
) -> SafeFetchResponse:
    """在线程中执行带逐跳 SSRF 校验、手工重定向与有界读取的同步 HTTP 请求。"""
    current_url = url
    deadline = monotonic() + timeout_seconds
    resolved_ssl = ssl_context or ssl.create_default_context()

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
        addresses = resolve_and_verify_host(host, port)

        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TransientToolError(
                f"网页抓取超时（超过 {timeout_seconds:g} 秒）。",
                side_effect_state="not_committed",
            )

        conn = _open_pinned_connection(
            parsed.scheme, host, port, addresses, resolved_ssl, abort_handle, remaining
        )
        response: http.client.HTTPResponse | None = None
        try:
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"
            headers = {
                "Accept": accept,
                "Accept-Encoding": "identity",
                "User-Agent": _USER_AGENT,
                "Connection": "close",
            }
            try:
                conn.request("GET", target, headers=headers)
                response = conn.getresponse()
            except (TimeoutError, OSError, http.client.HTTPException) as error:
                raise _translate_http_io_error(
                    error, abort_handle, timeout_seconds, phase="网页请求"
                ) from error

            status = response.status
            if status in _REDIRECT_STATUSES:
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

            if status in _TRANSIENT_HTTP_STATUSES:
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
                body_bytes = _read_bounded_body(response, abort_handle)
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
    if stop is not None and stop.is_set():
        raise ToolError(INTERRUPTED)

    abort_handle = _AbortHandle()
    fetch_task = asyncio.create_task(
        asyncio.to_thread(
            _fetch_sync,
            url,
            accept=accept,
            block_cross_url_redirects=block_cross_url_redirects,
            timeout_seconds=timeout_seconds,
            abort_handle=abort_handle,
            ssl_context=ssl_context,
        )
    )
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
