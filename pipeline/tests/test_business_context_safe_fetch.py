"""Tests for safe public page reading (BC4, BC6).

Every network test uses local fake HTTP servers on 127.0.0.1 routed through
fetch_public_page's resolver/connector hooks so real socket, header, chunked,
gzip, redirect, and wall-clock deadline code paths execute with zero external
network calls.
"""

from __future__ import annotations

import gzip
import socket
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import pytest

from publikclip_pipeline.context.parse import parse_website_html
from publikclip_pipeline.context.safe_fetch import (
    MAX_BYTES,
    MAX_REDIRECTS,
    MAX_SECONDS,
    SafeFetchError,
    fetch_public_page,
    is_public_ip,
    resolve_public_addresses,
    validate_public_url,
)

PUBLIC_TEST_IP = "93.184.216.34"


class _LocalHTTPServer:
    """Minimal local HTTP server on 127.0.0.1:0 with per-test handler callback."""

    def __init__(self, handler_fn: Callable[[BaseHTTPRequestHandler], None]) -> None:
        self.requests: list[dict[str, Any]] = []
        requests_log = self.requests

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                requests_log.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                handler_fn(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalHTTPServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _static_public_resolver(ip: str = PUBLIC_TEST_IP) -> Callable:
    def _resolve(host: str, port: int, type: int = 0) -> list:  # noqa: A002
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    return _resolve


def _local_connector(
    port: int,
    recorded: list[tuple[int, str, int]] | None = None,
) -> Callable:
    def _connect(family: int, ip: str, target_port: int, timeout: float) -> socket.socket:
        if recorded is not None:
            recorded.append((family, ip, target_port))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(("127.0.0.1", port))
        return sock

    return _connect


# ---------------------------------------------------------------------------
# BC6: Address safety (schemes, ports, userinfo, private/local IPs, DNS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "file:///C:/Windows/win.ini",
        "ftp://example.com/file.txt",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
        "gopher://example.com/",
        "mailto:owner@example.com",
        "dict://example.com:2628/d:word",
    ],
)
def test_bc6_rejects_non_http_schemes(bad_url: str) -> None:
    with pytest.raises(SafeFetchError):
        validate_public_url(bad_url)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com:8080/",
        "https://example.com:8443/",
        "http://example.com:443/",
        "https://example.com:80/",
        "http://example.com:22/",
        "https://example.com:99999/",
        "http://example.com:notaport/",
    ],
)
def test_bc6_rejects_non_default_or_invalid_ports(bad_url: str) -> None:
    with pytest.raises(SafeFetchError):
        validate_public_url(bad_url)


def test_bc6_allows_explicit_default_ports() -> None:
    scheme_http, host_http, port_http, _ = validate_public_url("http://example.com:80/about")
    assert (scheme_http, host_http, port_http) == ("http", "example.com", 80)
    scheme_https, host_https, port_https, _ = validate_public_url("https://example.com:443/about")
    assert (scheme_https, host_https, port_https) == ("https", "example.com", 443)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://user@example.com/",
        "https://user:secret@example.com/page",
        "http://@example.com/",
        "https://:pass@example.com/",
        "https://example.com@127.0.0.1/",
    ],
)
def test_bc6_rejects_userinfo_in_url(bad_url: str) -> None:
    with pytest.raises(SafeFetchError):
        validate_public_url(bad_url)


@pytest.mark.parametrize(
    "private_ip",
    [
        "127.0.0.1",
        "127.255.255.254",
        "10.0.0.1",
        "10.255.255.255",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.0.1",
        "192.168.1.42",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "100.64.0.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd12:3456:789a::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.1",
        "::ffff:192.168.1.1",
    ],
)
def test_bc6_blocks_all_non_public_ips(private_ip: str) -> None:
    assert is_public_ip(private_ip) is False
    host = f"[{private_ip}]" if ":" in private_ip else private_ip
    with pytest.raises(SafeFetchError):
        validate_public_url(f"http://{host}/")


def test_bc6_allows_real_public_ips() -> None:
    assert is_public_ip("93.184.216.34") is True
    assert is_public_ip("1.1.1.1") is True
    assert is_public_ip("2606:2800:220:1:248:1893:25c8:1946") is True


@pytest.mark.parametrize(
    "local_url",
    [
        "http://localhost/",
        "https://sub.localhost/",
        "http://printer.local/",
        "http://metadata.internal/",
        "http://intranet/",
        "http://.example.com/",
        "http://a..b.com/",
    ],
)
def test_bc6_blocks_local_and_malformed_hostnames(local_url: str) -> None:
    with pytest.raises(SafeFetchError):
        validate_public_url(local_url)


@pytest.mark.parametrize(
    "resolved_ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.10",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "::ffff:127.0.0.1",
    ],
)
def test_bc6_blocks_hostname_resolving_to_private_address(resolved_ip: str) -> None:
    connected: list[Any] = []
    family = socket.AF_INET6 if ":" in resolved_ip else socket.AF_INET

    def _bad_resolver(host: str, port: int, type: int = 0) -> list:  # noqa: A002
        sockaddr = (resolved_ip, port, 0, 0) if family == socket.AF_INET6 else (resolved_ip, port)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    def _never_connect(*args: Any, **kwargs: Any) -> socket.socket:
        connected.append(args)
        raise AssertionError("connector must not be called for private resolved address")

    with pytest.raises(SafeFetchError):
        fetch_public_page(
            "http://private-target.example/",
            resolver=_bad_resolver,
            connector=_never_connect,
        )
    assert connected == []


def test_bc6_blocks_mixed_dns_answer_containing_one_private_ip() -> None:
    """BC6: EVERY address the name resolves to is checked."""
    def _mixed_resolver(host: str, port: int, type: int = 0) -> list:  # noqa: A002
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_TEST_IP, port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.99", port)),
        ]

    with pytest.raises(SafeFetchError):
        resolve_public_addresses("dual.example", 80, resolver=_mixed_resolver)


def test_bc6_dns_rebinding_connects_only_to_checked_ip() -> None:
    """BC6: A name that changes its DNS answer between check and connect still connects to the checked IP."""
    def _ok_handler(h: BaseHTTPRequestHandler) -> None:
        body = b"<html><title>Pinned Host</title><body><p>Hello business</p></body></html>"
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    resolver_calls = 0

    def _rebinding_resolver(host: str, port: int, type: int = 0) -> list:  # noqa: A002
        nonlocal resolver_calls
        resolver_calls += 1
        if resolver_calls == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_TEST_IP, port))]
        # On any second lookup, return loopback to simulate DNS rebinding.
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    connects: list[tuple[int, str, int]] = []
    with _LocalHTTPServer(_ok_handler) as srv:
        res = fetch_public_page(
            "http://rebind.example/home",
            resolver=_rebinding_resolver,
            connector=_local_connector(srv.port, connects),
        )

    assert resolver_calls == 1
    assert connects == [(socket.AF_INET, PUBLIC_TEST_IP, 80)]
    assert srv.requests[0]["headers"]["host"] == "rebind.example"
    assert "Pinned Host" in res.text


# ---------------------------------------------------------------------------
# BC6: Redirect safety and hop limit (at most 5)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "redirect_location",
    [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/secret",
        "http://10.0.0.1/internal",
        "file:///etc/passwd",
        "http://rebind.example:8080/altport",
        "http://admin:pw@rebind.example/auth",
        "http://internal-alias.example/private",
    ],
)
def test_bc6_blocks_unsafe_redirect_targets(redirect_location: str) -> None:
    def _redir_handler(h: BaseHTTPRequestHandler) -> None:
        h.send_response(302)
        h.send_header("Location", redirect_location)
        h.send_header("Content-Length", "0")
        h.end_headers()

    def _resolver(host: str, port: int, type: int = 0) -> list:  # noqa: A002
        if host == "internal-alias.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_TEST_IP, port))]

    connects: list[tuple[int, str, int]] = []
    with _LocalHTTPServer(_redir_handler) as srv:
        with pytest.raises(SafeFetchError):
            fetch_public_page(
                "http://public-start.example/start",
                resolver=_resolver,
                connector=_local_connector(srv.port, connects),
            )

    # Connected once to the initial public host, NEVER to the unsafe redirect hop.
    assert len(connects) == 1
    assert connects[0][1] == PUBLIC_TEST_IP


def test_bc6_allows_five_redirects_and_rejects_sixth() -> None:
    assert MAX_REDIRECTS == 5

    def _hop_handler(h: BaseHTTPRequestHandler) -> None:
        parts = h.path.strip("/").split("/")
        # /chain/<total>/<step>
        total = int(parts[1])
        step = int(parts[2])
        if step < total:
            h.send_response(302)
            h.send_header("Location", f"/chain/{total}/{step + 1}")
            h.send_header("Content-Length", "0")
            h.end_headers()
        else:
            body = b"<html><title>Final Hop</title><body><p>Reached end</p></body></html>"
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)

    with _LocalHTTPServer(_hop_handler) as srv:
        ok = fetch_public_page(
            "http://hops.example/chain/5/0",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        assert "Final Hop" in ok.text
        assert ok.final_url == "http://hops.example/chain/5/5"

        with pytest.raises(SafeFetchError) as exc_info:
            fetch_public_page(
                "http://hops.example/chain/6/0",
                resolver=_static_public_resolver(),
                connector=_local_connector(srv.port),
            )
        assert exc_info.value.code == "too_many_redirects"


# ---------------------------------------------------------------------------
# BC6: Size limit (2 MB) and Time limit (15 s, including 1-byte drip server)
# ---------------------------------------------------------------------------


def test_bc6_size_limits_declared_chunked_and_gzip_bomb() -> None:
    assert MAX_BYTES == 2 * 1024 * 1024

    def _size_handler(h: BaseHTTPRequestHandler) -> None:
        if h.path == "/declared-too-big":
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Content-Length", str(MAX_BYTES + 1))
            h.end_headers()
            return

        if h.path == "/chunked-too-big":
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            chunk = b"a" * 32768
            # Write enough chunks to exceed 2 MB.
            for _ in range((MAX_BYTES // len(chunk)) + 4):
                try:
                    h.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    h.wfile.flush()
                except OSError:
                    break
            try:
                h.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass
            return

        if h.path == "/gzip-bomb":
            # Small on the wire (~3 KB), expands to > 2 MB.
            compressed = gzip.compress(b"A" * (MAX_BYTES + 65536))
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Content-Encoding", "gzip")
            h.send_header("Content-Length", str(len(compressed)))
            h.end_headers()
            h.wfile.write(compressed)
            return

        if h.path == "/exact-limit":
            prefix = b"<html><title>Exact</title><body>"
            suffix = b"</body></html>"
            body = prefix + b"x" * (MAX_BYTES - len(prefix) - len(suffix)) + suffix
            assert len(body) == MAX_BYTES
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)

    with _LocalHTTPServer(_size_handler) as srv:
        for path in ("/declared-too-big", "/chunked-too-big", "/gzip-bomb"):
            with pytest.raises(SafeFetchError) as exc_info:
                fetch_public_page(
                    f"http://size.example{path}",
                    resolver=_static_public_resolver(),
                    connector=_local_connector(srv.port),
                )
            assert exc_info.value.code == "too_large", f"Expected too_large for {path}, got {exc_info.value.code}"

        exact = fetch_public_page(
            "http://size.example/exact-limit",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        assert exact.bytes_read == MAX_BYTES


def test_bc6_time_limit_default_and_one_byte_drip_body() -> None:
    """BC6: At most 15 seconds per page, including a server that drips 1 byte at a time."""
    assert MAX_SECONDS == 15.0
    stop_drip = threading.Event()

    def _drip_handler(h: BaseHTTPRequestHandler) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "text/html")
        h.send_header("Content-Length", "5000")
        h.end_headers()
        for _ in range(5000):
            if stop_drip.is_set():
                break
            try:
                h.wfile.write(b"x")
                h.wfile.flush()
            except OSError:
                break
            time.sleep(0.04)

    with _LocalHTTPServer(_drip_handler) as srv:
        t0 = time.monotonic()
        try:
            with pytest.raises(SafeFetchError) as exc_info:
                fetch_public_page(
                    "http://drip.example/slow-body",
                    timeout_s=0.45,
                    resolver=_static_public_resolver(),
                    connector=_local_connector(srv.port),
                )
        finally:
            stop_drip.set()
        elapsed = time.monotonic() - t0

    assert exc_info.value.code == "timeout"
    assert elapsed < 2.0


def test_bc6_stalled_headers_enforces_wall_clock_deadline_promptly() -> None:
    """BC6: A server that accepts a socket and stalls before sending headers must time out at timeout_s."""
    stop_stall = threading.Event()

    def _stall_handler(h: BaseHTTPRequestHandler) -> None:
        stop_stall.wait(1.2)
        try:
            body = b"<html><title>Late</title><body>Too late</body></html>"
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        except OSError:
            pass

    with _LocalHTTPServer(_stall_handler) as srv:
        t0 = time.monotonic()
        try:
            with pytest.raises(SafeFetchError) as exc_info:
                fetch_public_page(
                    "http://stall.example/hang",
                    timeout_s=0.35,
                    resolver=_static_public_resolver(),
                    connector=_local_connector(srv.port),
                )
        finally:
            stop_stall.set()
        elapsed = time.monotonic() - t0

    assert exc_info.value.code == "timeout"
    assert elapsed < 0.9


def test_bc6_time_limit_one_byte_drip_headers() -> None:
    """Slow-drip response headers must also fail within the total wall-clock cap."""
    stop_drip = threading.Event()

    def _drip_headers_handler(h: BaseHTTPRequestHandler) -> None:
        raw = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Pad: " + (b"a" * 200) + b"\r\n\r\nhello"
        for i in range(len(raw)):
            if stop_drip.is_set():
                break
            try:
                h.connection.sendall(raw[i : i + 1])
            except OSError:
                break
            time.sleep(0.03)

    with _LocalHTTPServer(_drip_headers_handler) as srv:
        t0 = time.monotonic()
        try:
            with pytest.raises(SafeFetchError) as exc_info:
                fetch_public_page(
                    "http://drip-hdr.example/",
                    timeout_s=0.4,
                    resolver=_static_public_resolver(),
                    connector=_local_connector(srv.port),
                )
        finally:
            stop_drip.set()
        elapsed = time.monotonic() - t0

    assert exc_info.value.code == "timeout"
    assert elapsed < 2.0


def test_bc6_slow_dns_respects_deadline() -> None:
    release = threading.Event()

    def _slow_resolver(host: str, port: int, type: int = 0) -> list:  # noqa: A002
        release.wait(timeout=3.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_TEST_IP, port))]

    t0 = time.monotonic()
    try:
        with pytest.raises(SafeFetchError) as exc_info:
            fetch_public_page(
                "http://slowdns.example/",
                timeout_s=0.3,
                resolver=_slow_resolver,
            )
    finally:
        release.set()
    elapsed = time.monotonic() - t0

    assert exc_info.value.code == "timeout"
    assert elapsed < 1.5


# ---------------------------------------------------------------------------
# BC6: No cookies, no logins, no code execution, unsupported binary types
# ---------------------------------------------------------------------------


def test_bc6_never_stores_or_sends_cookies_or_auth_headers() -> None:
    def _cookie_handler(h: BaseHTTPRequestHandler) -> None:
        if h.path == "/step1":
            h.send_response(302)
            h.send_header("Set-Cookie", "session=topsecret; Path=/")
            h.send_header("Location", "/step2")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        body = b"<html><title>No Cookies</title><body><p>Public content</p></body></html>"
        h.send_response(200)
        h.send_header("Content-Type", "text/html")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    with _LocalHTTPServer(_cookie_handler) as srv:
        res = fetch_public_page(
            "http://cookies.example/step1",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        assert "No Cookies" in res.text
        assert len(srv.requests) == 2
        for req in srv.requests:
            assert "cookie" not in req["headers"]
            assert "authorization" not in req["headers"]


def test_bc6_rejects_binary_content_types() -> None:
    def _pdf_handler(h: BaseHTTPRequestHandler) -> None:
        body = b"%PDF-1.7 binary content"
        h.send_response(200)
        h.send_header("Content-Type", "application/pdf")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    with _LocalHTTPServer(_pdf_handler) as srv:
        with pytest.raises(SafeFetchError) as exc_info:
            fetch_public_page(
                "http://docs.example/brochure.pdf",
                resolver=_static_public_resolver(),
                connector=_local_connector(srv.port),
            )
        assert exc_info.value.code == "unsupported_type"


# ---------------------------------------------------------------------------
# BC4: Odd encodings and broken pages
# ---------------------------------------------------------------------------


def test_bc4_odd_encodings_header_charset_and_deflate() -> None:
    def _enc_handler(h: BaseHTTPRequestHandler) -> None:
        if h.path == "/latin1-hdr":
            body = "<html><title>Café Roasters</title><body><h1>Crème Brûlée</h1></body></html>".encode("iso-8859-1")
            h.send_response(200)
            h.send_header("Content-Type", "text/html; charset=iso-8859-1")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        if h.path == "/bogus-charset":
            body = b"<html><title>Bogus\xff\xfeTitle</title><body><p>Still readable text</p></body></html>"
            h.send_response(200)
            h.send_header("Content-Type", "text/html; charset=not-a-real-codec-999")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return
        if h.path == "/deflate":
            body = zlib.compress(b"<html><title>Deflated</title><body><p>Works</p></body></html>")
            h.send_response(200)
            h.send_header("Content-Type", "text/html; charset=utf-8")
            h.send_header("Content-Encoding", "deflate")
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)

    with _LocalHTTPServer(_enc_handler) as srv:
        r1 = fetch_public_page(
            "http://enc.example/latin1-hdr",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        parsed1 = parse_website_html(r1.final_url, r1.text)
        assert parsed1["name"] == "Café Roasters"
        assert "Crème Brûlée" in parsed1["headings"]

        r2 = fetch_public_page(
            "http://enc.example/bogus-charset",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        parsed2 = parse_website_html(r2.final_url, r2.text)
        assert "Still readable text" in parsed2["excerpt"]

        r3 = fetch_public_page(
            "http://enc.example/deflate",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        parsed3 = parse_website_html(r3.final_url, r3.text)
        assert parsed3["name"] == "Deflated"


def test_bc4_odd_encoding_html_meta_charset_without_http_charset() -> None:
    """Real sites often send Content-Type: text/html and declare charset in <meta charset>."""
    def _meta_enc_handler(h: BaseHTTPRequestHandler) -> None:
        html = (
            '<html><head><meta charset="iso-8859-1"><title>Café Lumière</title>'
            '<meta name="description" content="Artisan bakery in Montréal"></head>'
            "<body><h1>Fresh Croissants</h1></body></html>"
        )
        body = html.encode("iso-8859-1")
        h.send_response(200)
        h.send_header("Content-Type", "text/html")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    with _LocalHTTPServer(_meta_enc_handler) as srv:
        res = fetch_public_page(
            "http://meta-enc.example/",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        parsed = parse_website_html(res.final_url, res.text)
        assert parsed["name"] == "Café Lumière"
        assert "Montréal" in parsed["summary"]


def test_bc4_odd_encoding_utf16_bom_without_http_charset() -> None:
    """UTF-16 BOM HTML sent with bare Content-Type: text/html should still decode cleanly."""
    def _utf16_handler(h: BaseHTTPRequestHandler) -> None:
        html = "<html><head><title>Northstar Coffee</title></head><body><h1>Small Batch</h1></body></html>"
        body = html.encode("utf-16")
        h.send_response(200)
        h.send_header("Content-Type", "text/html")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    with _LocalHTTPServer(_utf16_handler) as srv:
        res = fetch_public_page(
            "http://utf16.example/",
            resolver=_static_public_resolver(),
            connector=_local_connector(srv.port),
        )
        parsed = parse_website_html(res.final_url, res.text)
        assert parsed["name"] == "Northstar Coffee"
        assert "Small Batch" in parsed["headings"]


def test_bc4_broken_malformed_html_and_script_isolation() -> None:
    """Broken tags, truncated HTML, scripts, and styles never crash and never leak script code."""
    broken = (
        "<!doctype html><html><head><title>Acme &amp; Sons"
        "<script>alert('xss'); var secret = 'DO_NOT_RUN';</script>"
        "<style>.hidden { color: red; }</style>"
        "</head><body><h1>Handmade Ceramics<div><p>Thrown on the wheel in Portland"
        "<!-- unclosed comment <p>ignored"
    )
    parsed = parse_website_html("https://acme.example/", broken)
    assert "Acme & Sons" in parsed["name"] or "Handmade Ceramics" in parsed["headings"]
    assert "DO_NOT_RUN" not in parsed["excerpt"]
    assert "alert(" not in parsed["excerpt"]
    assert ".hidden" not in parsed["excerpt"]
    assert "Thrown on the wheel in Portland" in parsed["excerpt"]
