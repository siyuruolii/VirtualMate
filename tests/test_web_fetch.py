"""web_fetch 与 _ssrf 防 SSRF（私网/回环/元数据/IPv4 映射 IPv6/DNS 重绑定/重定向）、Markdown 协商与 HTML 清洗单测。"""

import asyncio
import http.server
import socket
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from virtualmate.agent.tool import INTERRUPTED, ToolError
from virtualmate.agent.tools import web_fetch_tool
from virtualmate.agent.tools._ssrf import MAX_RESPONSE_BYTES, fetch_url_safe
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
