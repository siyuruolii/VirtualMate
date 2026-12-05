"""web_fetch 与 _ssrf 防 SSRF（私网/回环/元数据/IPv4 映射 IPv6/DNS 重绑定/重定向）、Markdown 协商与 HTML 清洗单测。"""

import asyncio
import http.server
import ipaddress
import os
import socket
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from virtualmate.agent.tool import INTERRUPTED, ToolError
from virtualmate.agent.tools import web_fetch_tool
from virtualmate.agent.tools._ssrf import (
    MAX_RESPONSE_BYTES,
    fetch_url_safe,
    is_public_ip,
)
from virtualmate.agent.tools.web_fetch import html_to_markdown
from virtualmate.messages import ToolResult


def _result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content)


def _noop_progress(_content: object) -> None:
    """忽略工具进度回调。"""


class _StopFlag:
    """测试用可触发 StopSignal。"""

    def __init__(self, *, set_immediately: bool = False) -> None:
        self._event = asyncio.Event()
        if set_immediately:
            self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> bool:
        await self._event.wait()
        return True

    def trigger(self) -> None:
        self._event.set()


@contextmanager
def _local_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> Iterator[int]:
    """启动本地测试 HTTP 服务器并返回绑定端口。"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _PinnedLoopbackSocket:
    """记录被连接的目标 sockaddr，并将远端公网测试 IP 重定向到本地测试服务器端口。"""

    connected_targets: list[object] = []

    def __init__(self, real_port: int) -> None:
        self._real_port = real_port
        self._inner = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    def settimeout(self, value: float | None) -> None:
        self._inner.settimeout(value)

    def connect(self, address: object) -> None:
        _PinnedLoopbackSocket.connected_targets.append(address)
        self._inner.connect(("127.0.0.1", self._real_port))

    def sendall(self, data: bytes) -> None:
        self._inner.sendall(data)

    def makefile(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.makefile(*args, **kwargs)

    def shutdown(self, how: int) -> None:
        self._inner.shutdown(how)

    def close(self) -> None:
        self._inner.close()


class WebFetchAndSsrfTest(unittest.IsolatedAsyncioTestCase):
    """验证 web_fetch 与 _ssrf 的安全边界、内容协商与 HTML 转 Markdown。"""

    def test_web_fetch_metadata(self) -> None:
        tool = web_fetch_tool()
        self.assertEqual(tool.definition.name, "web_fetch")
        self.assertEqual(tool.metadata.domain, "web")
        self.assertEqual(tool.metadata.risk_level, "L2")
        self.assertEqual(tool.metadata.content_trust, "external")
        self.assertFalse(tool.metadata.requires_approval_always)
        self.assertFalse(tool.metadata.mutates_workspace)

    async def test_ssrf_blocks_loopback_private_cgnat_metadata_and_ipv4_mapped_ipv6(
        self,
    ) -> None:
        for bad_url in (
            "http://127.0.0.1/admin",
            "http://10.0.0.1/secret",
            "http://172.16.0.5/",
            "http://192.168.1.1/",
            "http://100.64.0.1/cgnat",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://localhost:8080/",
            "https://internal.local/",
            "https://metadata.internal/",
            "https://user:pass@example.com/",
            "file:///etc/passwd",
        ):
            with self.subTest(url=bad_url), self.assertRaises(ToolError):
                await fetch_url_safe(bad_url)

        # Mock DNS returning forbidden IPs or mixed [public, loopback]
        for resolved_ips in (
            ["127.0.0.1"],
            ["10.1.2.3"],
            ["169.254.169.254"],
            ["::ffff:127.0.0.1"],
            ["93.184.216.34", "::ffff:127.0.0.1"],
        ):
            fake_infos = [
                (
                    socket.AF_INET6 if ":" in ip else socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    (ip, 443, 0, 0) if ":" in ip else (ip, 443),
                )
                for ip in resolved_ips
            ]
            with (
                self.subTest(resolved_ips=resolved_ips),
                patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}, clear=False),
                patch("socket.getaddrinfo", return_value=fake_infos),
                self.assertRaises(ToolError),
            ):
                await fetch_url_safe("https://rebind.example.com/")

    async def test_dns_rebinding_pins_verified_ip_and_ignores_subsequent_dns_flip(
        self,
    ) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"# Hello Markdown\n\nSafe content."
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        dns_calls = 0

        def mock_getaddrinfo(
            host: str, port: int, **_kwargs: Any
        ) -> list[tuple[Any, ...]]:
            nonlocal dns_calls
            dns_calls += 1
            ip = "93.184.216.34" if dns_calls == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        _PinnedLoopbackSocket.connected_targets = []
        with _local_http_server(Handler) as port:
            with (
                patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}, clear=False),
                patch("socket.getaddrinfo", side_effect=mock_getaddrinfo),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(port),
                ),
            ):
                result = await web_fetch_tool().execute(
                    {"url": f"http://public.example.com:{port}/doc"},
                    _noop_progress,
                    None,
                )

        self.assertEqual(dns_calls, 1)
        self.assertEqual(
            _PinnedLoopbackSocket.connected_targets, [("93.184.216.34", port)]
        )
        self.assertEqual(_result_text(result), "# Hello Markdown\n\nSafe content.")
        self.assertEqual(result.metadata["content_type"], "text/markdown")

    async def test_redirects_ssrf_hop_limit_and_tainted_cross_url_blocking(
        self,
    ) -> None:
        observed_accept: list[str | None] = []

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                observed_accept.append(self.headers.get("Accept"))
                if self.path == "/hop1":
                    self.send_response(302)
                    self.send_header("Location", "/hop2")
                    self.end_headers()
                elif self.path == "/hop2":
                    body = b"<h1>Final</h1><p>Reached</p>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/to-internal":
                    self.send_response(302)
                    self.send_header(
                        "Location", "http://169.254.169.254/latest/meta-data"
                    )
                    self.end_headers()
                elif self.path.startswith("/loop/"):
                    step = int(self.path.rsplit("/", 1)[-1])
                    self.send_response(302)
                    self.send_header("Location", f"/loop/{step + 1}")
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        def public_dns(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
            ]

        with _local_http_server(RedirectHandler) as port:
            with (
                patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}, clear=False),
                patch("socket.getaddrinfo", side_effect=public_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(port),
                ),
            ):
                # Clean mode follows valid public redirect and sends Accept header
                res = await web_fetch_tool().execute(
                    {"url": f"http://example.com:{port}/hop1"}, _noop_progress, None
                )
                self.assertIn("# Final", _result_text(res))
                self.assertEqual(res.metadata["url"], f"http://example.com:{port}/hop2")
                self.assertEqual(
                    observed_accept[0],
                    "text/markdown, text/html;q=0.9, text/plain;q=0.8, application/json;q=0.7",
                )

                # Redirect to cloud metadata IP is blocked
                with self.assertRaises(ToolError):
                    await web_fetch_tool().execute(
                        {"url": f"http://example.com:{port}/to-internal"},
                        _noop_progress,
                        None,
                    )

                # Exceeding 5 redirect hops is blocked
                with self.assertRaises(ToolError):
                    await web_fetch_tool().execute(
                        {"url": f"http://example.com:{port}/loop/0"},
                        _noop_progress,
                        None,
                    )

                # Tainted mode refuses cross-URL automatic redirect and reports target URL
                with self.assertRaises(ToolError) as tainted_err:
                    await web_fetch_tool(block_cross_url_redirects=True).execute(
                        {"url": f"http://example.com:{port}/hop1"},
                        _noop_progress,
                        None,
                    )
                self.assertIn(
                    f"http://example.com:{port}/hop2", str(tainted_err.exception)
                )

    def test_html_to_markdown_strips_dangerous_tags_and_preserves_headings_links(
        self,
    ) -> None:
        raw_html = (
            "<html><head><title>Ignored</title>"
            "<style>body { color: red; }</style>"
            "<script>alert('xss')</script></head>"
            "<body>"
            "<h1>Main Title</h1>"
            "<noscript>Enable JS</noscript>"
            "<iframe src='https://evil.invalid'>hidden frame</iframe>"
            "<svg><text>svg payload</text></svg>"
            "<p>Read the <a href='https://docs.example.com/guide'>Guide</a> &amp; FAQ.</p>"
            "<h2>Sub Section</h2>"
            "<ul><li>First item</li><li>Second item</li></ul>"
            "</body></html>"
        )
        md = html_to_markdown(raw_html)
        self.assertIn("# Main Title", md)
        self.assertIn("## Sub Section", md)
        self.assertIn("[Guide](https://docs.example.com/guide)", md)
        self.assertIn("& FAQ.", md)
        self.assertIn("- First item", md)
        for stripped in (
            "alert",
            "color: red",
            "hidden frame",
            "Enable JS",
            "svg payload",
        ):
            self.assertNotIn(stripped, md)

    async def test_content_type_body_cap_max_chars_and_stop_signal(self) -> None:
        class EdgeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/binary":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"\x00\x01\x02\x03")
                elif self.path == "/huge":
                    payload = b"A" * (MAX_RESPONSE_BYTES + 10)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path == "/long-text":
                    payload = b"B" * 3000
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        def public_dns(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
            ]

        with _local_http_server(EdgeHandler) as port:
            with (
                patch.dict(os.environ, {"VIRTUALMATE_WEB_PROXY": "off"}, clear=False),
                patch("socket.getaddrinfo", side_effect=public_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(port),
                ),
            ):
                with self.assertRaises(ToolError):
                    await web_fetch_tool().execute(
                        {"url": f"http://example.com:{port}/binary"},
                        _noop_progress,
                        None,
                    )
                with self.assertRaises(ToolError):
                    await web_fetch_tool().execute(
                        {"url": f"http://example.com:{port}/huge"},
                        _noop_progress,
                        None,
                    )
                truncated = await web_fetch_tool().execute(
                    {"url": f"http://example.com:{port}/long-text", "max_chars": 1000},
                    _noop_progress,
                    None,
                )
                self.assertTrue(truncated.metadata["truncated"])
                self.assertLessEqual(len(_result_text(truncated)), 1000)

        stop = _StopFlag(set_immediately=True)
        with self.assertRaises(ToolError) as ctx:
            await web_fetch_tool().execute(
                {"url": "https://example.com"}, _noop_progress, stop
            )
        self.assertEqual(str(ctx.exception), INTERRUPTED)

    async def test_proxy_routing_tunnel_no_proxy_abort_and_ssrf_checks(self) -> None:
        proxy_requests: list[tuple[str, str, str | None]] = []
        proxy_secret = "proxy-pass-secret-999"
        proxy_auth_seen: list[str | None] = []
        reject_tunnel = False

        class ProxyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                proxy_requests.append(
                    ("GET", self.path, self.headers.get("Proxy-Authorization"))
                )
                body = b"# Via Proxy\n\nHello from proxy"
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_CONNECT(self) -> None:
                proxy_auth_seen.append(self.headers.get("Proxy-Authorization"))
                proxy_requests.append(
                    ("CONNECT", self.path, self.headers.get("Proxy-Authorization"))
                )
                if reject_tunnel:
                    self.send_response(407)
                    self.end_headers()
                    return
                self.send_response(200, "Connection Established")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        def public_dns(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
            if _host == "127.0.0.1":
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))
                ]
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
            ]

        with _local_http_server(ProxyHandler) as proxy_port:
            # 1) HTTP target over explicit VIRTUALMATE_WEB_PROXY with credentials
            with (
                patch.dict(
                    os.environ,
                    {
                        "VIRTUALMATE_WEB_PROXY": f"http://alice:{proxy_secret}@127.0.0.1:{proxy_port}",
                    },
                    clear=True,
                ),
                patch("socket.getaddrinfo", side_effect=public_dns),
            ):
                res = await fetch_url_safe("http://public.example.com/hello?a=1")
                self.assertIn("Hello from proxy", res.text)
                self.assertEqual(proxy_requests[-1][0], "GET")
                self.assertEqual(
                    proxy_requests[-1][1], "http://public.example.com/hello?a=1"
                )
                self.assertIsNotNone(proxy_requests[-1][2])
                assert proxy_requests[-1][2] is not None
                self.assertTrue(proxy_requests[-1][2].startswith("Basic "))

            # 2) Auto mode picks HTTPS_PROXY + CONNECT tunnel for https:// target & passes Proxy-Authorization
            def fake_wrap_socket(
                sock: socket.socket, *, server_hostname: str | None = None
            ) -> socket.socket:
                self.assertEqual(server_hostname, "tunnel.example.com")
                return sock

            with (
                patch.dict(
                    os.environ,
                    {
                        "HTTPS_PROXY": f"http://alice:{proxy_secret}@127.0.0.1:{proxy_port}",
                    },
                    clear=True,
                ),
                patch("socket.getaddrinfo", side_effect=public_dns),
            ):
                reject_tunnel = True
                with self.assertRaises(ToolError) as tunnel_err:
                    await fetch_url_safe("https://tunnel.example.com/doc")
                self.assertNotIn(proxy_secret, str(tunnel_err.exception))
                self.assertIn("407", str(tunnel_err.exception))
                reject_tunnel = False

                self.assertEqual(proxy_requests[-1][0], "CONNECT")
                self.assertEqual(proxy_requests[-1][1], "tunnel.example.com:443")
                self.assertIsNotNone(proxy_auth_seen[-1])

                # Verify CONNECT + end-to-end TLS SNI target host + HTTP request over tunnel
                class _TunnelEchoHandler(http.server.BaseHTTPRequestHandler):
                    def do_CONNECT(self) -> None:
                        proxy_requests.append(
                            (
                                "CONNECT",
                                self.path,
                                self.headers.get("Proxy-Authorization"),
                            )
                        )
                        self.send_response(200, "Connection Established")
                        self.end_headers()
                        # Handle the tunneled HTTP request right on the same stream (since wrap_socket is patched to pass-through)
                        req_line = self.rfile.readline().decode(
                            "ascii", errors="replace"
                        )
                        while True:
                            line = self.rfile.readline()
                            if not line or line in (b"\r\n", b"\n"):
                                break
                        payload = f"tunneled:{req_line.strip()}".encode()
                        self.wfile.write(
                            (
                                f"HTTP/1.1 200 OK\r\n"
                                f"Content-Type: text/plain\r\n"
                                f"Content-Length: {len(payload)}\r\n"
                                f"Connection: close\r\n\r\n"
                            ).encode("ascii")
                            + payload
                        )
                        self.wfile.flush()

                    def log_message(self, format: str, *args: object) -> None:
                        return

                with _local_http_server(_TunnelEchoHandler) as tunnel_port:
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "HTTPS_PROXY": f"http://alice:{proxy_secret}@127.0.0.1:{tunnel_port}",
                            },
                            clear=True,
                        ),
                        patch(
                            "ssl.SSLContext.wrap_socket", side_effect=fake_wrap_socket
                        ),
                    ):
                        tunnel_res = await fetch_url_safe(
                            "https://tunnel.example.com/secret-path"
                        )
                        self.assertIn("tunneled:GET /secret-path", tunnel_res.text)

            # 3) NO_PROXY bypasses proxy and falls back to pinned direct path
            _PinnedLoopbackSocket.connected_targets = []
            with (
                patch.dict(
                    os.environ,
                    {
                        "HTTP_PROXY": f"http://127.0.0.1:{proxy_port}",
                        "NO_PROXY": ".example.com",
                    },
                    clear=True,
                ),
                patch("socket.getaddrinfo", side_effect=public_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(proxy_port),
                ),
            ):
                bypass_res = await fetch_url_safe("http://sub.example.com/direct")
                self.assertIn("Hello from proxy", bypass_res.text)
                self.assertEqual(
                    _PinnedLoopbackSocket.connected_targets, [("93.184.216.34", 80)]
                )
                # In direct mode, relative path is sent instead of absolute proxy URI
                self.assertEqual(proxy_requests[-1][1], "/direct")

            # 4) SSRF still hard-blocks literal Fake-IP/private URLs AND local-DNS private IPs under proxy
            with patch.dict(
                os.environ,
                {"VIRTUALMATE_WEB_PROXY": f"http://127.0.0.1:{proxy_port}"},
                clear=True,
            ):
                for blocked in (
                    "http://198.18.0.167/",
                    "http://127.0.0.1/",
                    "http://169.254.169.254/latest/meta-data/",
                ):
                    with self.subTest(blocked=blocked), self.assertRaises(ToolError):
                        await fetch_url_safe(blocked)

                for bad_local_dns in ("127.0.0.1", "10.0.0.5", "169.254.169.254"):
                    with (
                        self.subTest(bad_local_dns=bad_local_dns),
                        patch(
                            "socket.getaddrinfo",
                            return_value=[
                                (
                                    socket.AF_INET,
                                    socket.SOCK_STREAM,
                                    6,
                                    "",
                                    (bad_local_dns, 80),
                                )
                            ],
                        ),
                        self.assertRaises(ToolError),
                    ):
                        await fetch_url_safe("http://evil-rebind.example.com/")

                # Fake-IP or OSError on local DNS is allowed through proxy
                def offline_target_dns(
                    host: str, port: int, **_kwargs: Any
                ) -> list[tuple[Any, ...]]:
                    if host == "127.0.0.1":
                        return [
                            (
                                socket.AF_INET,
                                socket.SOCK_STREAM,
                                6,
                                "",
                                ("127.0.0.1", port),
                            )
                        ]
                    raise OSError("no local dns")

                with patch("socket.getaddrinfo", side_effect=offline_target_dns):
                    res_offline_dns = await fetch_url_safe(
                        "http://remote-only.example/a"
                    )
                    self.assertIn("Hello from proxy", res_offline_dns.text)

                # Proxy with VIRTUALMATE_WEB_ALLOW_FAKE_IP=0 must reject Fake-IP DNS
                fake_only_dns = [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.167", 80))
                ]
                with (
                    patch.dict(
                        os.environ,
                        {
                            "VIRTUALMATE_WEB_PROXY": f"http://127.0.0.1:{proxy_port}",
                            "VIRTUALMATE_WEB_ALLOW_FAKE_IP": "0",
                        },
                        clear=True,
                    ),
                    patch("socket.getaddrinfo", return_value=fake_only_dns),
                    self.assertRaises(ToolError),
                ):
                    await fetch_url_safe("http://fake-disabled.example/")

                # Proxy must also reject mixed public + Fake-IP DNS records
                mixed_fake_dns = [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.167", 80)),
                ]
                with (
                    patch("socket.getaddrinfo", return_value=mixed_fake_dns),
                    self.assertRaises(ToolError),
                ):
                    await fetch_url_safe("http://mixed-fake.example/")

            # 4b) Auto mode falls back to urllib.request.getproxies() & proxy_bypass()
            with (
                patch.dict(os.environ, {}, clear=True),
                patch(
                    "urllib.request.getproxies",
                    return_value={"http": f"http://127.0.0.1:{proxy_port}"},
                ),
                patch("urllib.request.proxy_bypass", return_value=False),
                patch("socket.getaddrinfo", side_effect=public_dns),
            ):
                sys_res = await fetch_url_safe("http://sysproxy.example.com/a")
                self.assertIn("Hello from proxy", sys_res.text)
                self.assertEqual(proxy_requests[-1][1], "http://sysproxy.example.com/a")

        # 5) StopSignal aborts hung proxy socket immediately
        release_hung = threading.Event()

        class HungProxyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                release_hung.wait(timeout=3)

            def log_message(self, format: str, *args: object) -> None:
                return

        with _local_http_server(HungProxyHandler) as hung_port:
            stop_sig = _StopFlag()

            async def trigger_soon() -> None:
                await asyncio.sleep(0.05)
                stop_sig.trigger()

            with patch.dict(
                os.environ,
                {"VIRTUALMATE_WEB_PROXY": f"http://127.0.0.1:{hung_port}"},
                clear=True,
            ):
                with patch("socket.getaddrinfo", side_effect=public_dns):
                    t = asyncio.create_task(trigger_soon())
                    try:
                        with self.assertRaises(ToolError) as abort_ctx:
                            await fetch_url_safe(
                                "http://slow.example.com/", stop=stop_sig
                            )
                        self.assertEqual(str(abort_ctx.exception), INTERRUPTED)
                    finally:
                        release_hung.set()
                        await t

    async def test_tun_fake_ip_198_18_compatibility_and_ssrf_boundaries(self) -> None:
        self.assertFalse(is_public_ip(ipaddress.ip_address("198.18.0.167")))
        self.assertFalse(is_public_ip(ipaddress.ip_address("198.19.255.1")))

        class FakeIpHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"Fake-IP TUN response"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        def fake_ip_dns(_host: str, port: int, **_kwargs: Any) -> list[tuple[Any, ...]]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.167", port))]

        _PinnedLoopbackSocket.connected_targets = []
        with _local_http_server(FakeIpHandler) as port:
            # 1) Pure TUN Fake-IP passes by default when VIRTUALMATE_WEB_PROXY=off
            with (
                patch.dict(
                    os.environ,
                    {"VIRTUALMATE_WEB_PROXY": "off"},
                    clear=True,
                ),
                patch("socket.getaddrinfo", side_effect=fake_ip_dns),
                patch(
                    "virtualmate.agent.tools._ssrf._create_socket",
                    side_effect=lambda *_a, **_kw: _PinnedLoopbackSocket(port),
                ),
            ):
                res = await fetch_url_safe(f"http://tun-target.example:{port}/ok")
                self.assertEqual(res.text, "Fake-IP TUN response")
                self.assertEqual(
                    _PinnedLoopbackSocket.connected_targets, [("198.18.0.167", port)]
                )

            # 2) Disabled via VIRTUALMATE_WEB_ALLOW_FAKE_IP=0 -> blocked
            with (
                patch.dict(
                    os.environ,
                    {
                        "VIRTUALMATE_WEB_PROXY": "off",
                        "VIRTUALMATE_WEB_ALLOW_FAKE_IP": "0",
                    },
                    clear=True,
                ),
                patch("socket.getaddrinfo", side_effect=fake_ip_dns),
                self.assertRaises(ToolError),
            ):
                await fetch_url_safe(f"http://tun-target.example:{port}/ok")

            # 3) Mixed [198.18.0.167, 127.0.0.1] or [198.18.0.167, 93.184.216.34] -> blocked
            for mixed_ips in (
                ["198.18.0.167", "127.0.0.1"],
                ["198.18.0.167", "93.184.216.34"],
            ):
                infos = [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                    for ip in mixed_ips
                ]
                with (
                    self.subTest(mixed_ips=mixed_ips),
                    patch.dict(
                        os.environ,
                        {"VIRTUALMATE_WEB_PROXY": "off"},
                        clear=True,
                    ),
                    patch("socket.getaddrinfo", return_value=infos),
                    self.assertRaises(ToolError),
                ):
                    await fetch_url_safe(f"http://tun-mixed.example:{port}/ok")

            # 4) Literal 198.18.0.167 URL is always blocked
            with (
                patch.dict(
                    os.environ,
                    {"VIRTUALMATE_WEB_PROXY": "off"},
                    clear=True,
                ),
                self.assertRaises(ToolError),
            ):
                await fetch_url_safe("http://198.18.0.167/")
