"""Safe public HTTP/HTTPS page reader (BC6).

Enforces every BC6 guarantee with strict wall-clock bounds:
- Only http and https schemes, default ports only (80 for http, 443 for https).
- No username or password in the URL.
- Public hosts only: every IP address returned by DNS (IPv4 and IPv6,
  including IPv4-mapped IPv6) is checked against loopback, private, link-local,
  unspecified, multicast, reserved, and non-global ranges.
- Connections go directly to the verified IP address (DNS pinning), with TLS
  SNI and certificate hostname verification against the original hostname.
- Every redirect hop (at most 5) goes through the exact same checks.
- One shared monotonic wall-clock deadline (at most 15 seconds total across
  DNS lookup, TCP connect, TLS handshake, request send, response headers,
  response body, and all redirects), so slow-drip headers or bodies can never
  keep a read alive past the cap.
- Hard cap of 2 MB (both wire bytes and decompressed bytes).
- Never sends cookies or credentials, and never executes page content.
"""

from __future__ import annotations

import codecs
import ipaddress
import re
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 2 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_SECONDS = 15.0
MAX_REDIRECTS = 5
_CHUNK_SIZE = 16 * 1024
_USER_AGENT = "publikclip/0.3 (+https://publikhq.com)"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_BLOCKED_V4_NETS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),   # RFC 6598 shared/CGNAT
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)

_BLOCKED_V6_NETS = (
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("100::/64"),
    ipaddress.IPv6Network("2001::/32"),       # Teredo
    ipaddress.IPv6Network("2001:db8::/32"),   # Documentation
    ipaddress.IPv6Network("2002::/16"),       # 6to4
    ipaddress.IPv6Network("fc00::/7"),        # ULA private
    ipaddress.IPv6Network("fe80::/10"),       # Link-local
    ipaddress.IPv6Network("ff00::/8"),        # Multicast
)

_FORBIDDEN_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".localdomain",
)


class SafeFetchError(Exception):
    """Raised when a URL fails BC6 safety checks or cannot be read."""

    def __init__(self, message: str, *, code: str = "fetch_failed", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str
    status: int
    content_type: str
    text: str
    bytes_read: int


def _remaining(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise SafeFetchError("Reading this page timed out after 15 seconds.", code="timeout")
    return rem


def is_public_ip(ip_str: str) -> bool:
    """Return True only when ip_str is a globally routable public IPv4 or IPv6 address."""
    raw = ip_str.split("%", 1)[0].strip()
    if not raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if not addr.is_global:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    nets = _BLOCKED_V4_NETS if isinstance(addr, ipaddress.IPv4Address) else _BLOCKED_V6_NETS
    return not any(addr in net for net in nets)


def _host_is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return True
    except ValueError:
        return False


def validate_public_url(url: str) -> tuple[str, str, int, str]:
    """Validate URL syntax and BC6 rules before any DNS call.

    Returns (scheme, ascii_host, port, request_target).
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise SafeFetchError("Enter a website address.", code="invalid_url")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise SafeFetchError("That address contains invalid characters.", code="invalid_url")

    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise SafeFetchError("That address is not a valid web link.", code="invalid_url") from exc

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise SafeFetchError("Only http and https web addresses can be read.", code="unsafe_url")

    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise SafeFetchError("Addresses with a user name or password are not allowed.", code="unsafe_url")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SafeFetchError("That address has no host name.", code="invalid_url")

    default_port = 443 if scheme == "https" else 80
    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise SafeFetchError("That address has an invalid port.", code="unsafe_url") from exc

    if explicit_port is not None and explicit_port != default_port:
        raise SafeFetchError("Only default web ports (80 and 443) are allowed.", code="unsafe_url")
    port = default_port

    if _host_is_ip_literal(host):
        if not is_public_ip(host):
            raise SafeFetchError("Private or local addresses cannot be read.", code="unsafe_host")
        ascii_host = host
    else:
        if host == "localhost" or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
            raise SafeFetchError("Private or local addresses cannot be read.", code="unsafe_host")
        if "." not in host or host.startswith(".") or ".." in host:
            raise SafeFetchError("Enter a public website address.", code="unsafe_host")
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise SafeFetchError("That host name is not valid.", code="invalid_url") from exc
        if not ascii_host or any(ch.isspace() for ch in ascii_host):
            raise SafeFetchError("That host name is not valid.", code="invalid_url")

    path = parts.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    target = f"{path}?{parts.query}" if parts.query else path
    return scheme, ascii_host, port, target


def _resolve_with_deadline(
    host: str,
    port: int,
    *,
    deadline: float,
    resolver: Callable = socket.getaddrinfo,
) -> list:
    """Run DNS lookup with a hard wall-clock deadline so slow DNS cannot hang past 15 s."""
    rem = _remaining(deadline)
    result_box: dict[str, object] = {}

    def _worker() -> None:
        try:
            result_box["infos"] = resolver(host, port, type=socket.SOCK_STREAM)
        except Exception as exc:  # noqa: BLE001
            result_box["err"] = exc

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=rem)
    if t.is_alive():
        raise SafeFetchError("Reading this page timed out after 15 seconds.", code="timeout")
    if "err" in result_box:
        err = result_box["err"]
        if isinstance(err, SafeFetchError):
            raise err
        raise SafeFetchError("Could not find that website.", code="dns_failed") from (
            err if isinstance(err, BaseException) else None
        )
    return list(result_box.get("infos") or [])  # type: ignore[arg-type]


def resolve_public_addresses(
    host: str,
    port: int,
    *,
    deadline: float | None = None,
    resolver: Callable = socket.getaddrinfo,
) -> list[tuple[int, str]]:
    """Resolve host within deadline and verify EVERY returned address is public (BC6)."""
    if _host_is_ip_literal(host):
        if not is_public_ip(host):
            raise SafeFetchError("Private or local addresses cannot be read.", code="unsafe_host")
        addr = ipaddress.ip_address(host.split("%", 1)[0])
        family = socket.AF_INET6 if isinstance(addr, ipaddress.IPv6Address) else socket.AF_INET
        return [(family, str(addr))]

    eff_deadline = deadline if deadline is not None else (time.monotonic() + MAX_SECONDS)
    infos = _resolve_with_deadline(host, port, deadline=eff_deadline, resolver=resolver)
    if not infos:
        raise SafeFetchError("Could not find that website.", code="dns_failed")

    checked: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for family, _socktype, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        if not is_public_ip(ip_str):
            raise SafeFetchError("This address resolves to a private or local network.", code="unsafe_host")
        key = (family, ip_str)
        if key not in seen:
            seen.add(key)
            checked.append(key)

    if not checked:
        raise SafeFetchError("Could not find a public address for that website.", code="unsafe_host")
    return checked


def _connect_pinned_socket(
    family: int,
    ip: str,
    port: int,
    timeout: float,
) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((ip, port))
        return sock
    except Exception:
        sock.close()
        raise


def _recv_once(sock: socket.socket, size: int, deadline: float) -> bytes:
    """Single bounded socket recv that ALWAYS shrinks its timeout to the remaining wall-clock deadline."""
    rem = _remaining(deadline)
    sock.settimeout(rem)
    try:
        data = sock.recv(size)
    except (socket.timeout, TimeoutError) as exc:
        raise SafeFetchError("Reading this page timed out after 15 seconds.", code="timeout") from exc
    if time.monotonic() > deadline:
        raise SafeFetchError("Reading this page timed out after 15 seconds.", code="timeout")
    return data


def _send_all_bounded(sock: socket.socket, data: bytes, deadline: float) -> None:
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        rem = _remaining(deadline)
        sock.settimeout(rem)
        try:
            n = sock.send(view[sent:])
        except (socket.timeout, TimeoutError) as exc:
            raise SafeFetchError("Reading this page timed out after 15 seconds.", code="timeout") from exc
        if n <= 0:
            raise SafeFetchError("Connection closed while sending request.", code="connect_failed")
        sent += n


def _parse_headers(header_bytes: bytes) -> tuple[int, dict[str, str]]:
    text = header_bytes.decode("iso-8859-1", errors="replace")
    lines = text.split("\r\n")
    if not lines or not lines[0].upper().startswith("HTTP/"):
        raise SafeFetchError("Website sent an invalid response.", code="http_error")
    parts = lines[0].split(None, 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise SafeFetchError("Website sent an invalid status line.", code="http_error")
    status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        lk = k.strip().lower()
        # Keep first value for single-valued headers like Location / Content-Length / Content-Type
        if lk in ("location", "content-length", "content-type", "content-encoding"):
            if lk not in headers:
                headers[lk] = v.strip()
        elif lk in headers:
            headers[lk] = f"{headers[lk]}, {v.strip()}"
        else:
            headers[lk] = v.strip()
    return status, headers


class _BoundedDecompressor:
    def __init__(self, encoding: str, max_bytes: int):
        self._max_bytes = max_bytes
        self._raw_total = 0
        self._out_total = 0
        self._chunks: list[bytes] = []
        enc = (encoding or "").strip().lower()
        if enc == "gzip":
            self._dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc == "deflate":
            self._dec = zlib.decompressobj()
        else:
            self._dec = None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._raw_total += len(chunk)
        if self._raw_total > self._max_bytes:
            raise SafeFetchError("This page is larger than the 2 MB limit.", code="too_large")
        if self._dec is None:
            self._out_total += len(chunk)
            if self._out_total > self._max_bytes:
                raise SafeFetchError("This page is larger than the 2 MB limit.", code="too_large")
            self._chunks.append(chunk)
            return
        try:
            piece = self._dec.decompress(chunk, self._max_bytes + 1 - self._out_total)
        except zlib.error as exc:
            raise SafeFetchError("Could not decode this page.", code="decode_failed") from exc
        if self._dec.unconsumed_tail:
            raise SafeFetchError("This page is larger than the 2 MB limit.", code="too_large")
        self._out_total += len(piece)
        if self._out_total > self._max_bytes:
            raise SafeFetchError("This page is larger than the 2 MB limit.", code="too_large")
        if piece:
            self._chunks.append(piece)

    def finish(self) -> bytes:
        if self._dec is not None:
            try:
                tail = self._dec.flush(self._max_bytes + 1 - self._out_total)
            except zlib.error as exc:
                raise SafeFetchError("Could not decode this page.", code="decode_failed") from exc
            self._out_total += len(tail)
            if self._out_total > self._max_bytes:
                raise SafeFetchError("This page is larger than the 2 MB limit.", code="too_large")
            if tail:
                self._chunks.append(tail)
        return b"".join(self._chunks)


def _read_chunked_body(
    sock: socket.socket,
    initial: bytes,
    *,
    sink: _BoundedDecompressor,
    deadline: float,
) -> None:
    buf = bytearray(initial)

    def _fill() -> bool:
        data = _recv_once(sock, _CHUNK_SIZE, deadline)
        if not data:
            return False
        buf.extend(data)
        return True

    while True:
        _remaining(deadline)
        while True:
            idx = buf.find(b"\r\n")
            if idx != -1:
                break
            if len(buf) > 1024:
                raise SafeFetchError("Website sent an invalid chunked response.", code="http_error")
            if not _fill():
                return
        size_line = bytes(buf[:idx]).split(b";", 1)[0].strip()
        del buf[: idx + 2]
        try:
            chunk_len = int(size_line, 16)
        except ValueError as exc:
            raise SafeFetchError("Website sent an invalid chunk size.", code="http_error") from exc
        if chunk_len < 0:
            raise SafeFetchError("Website sent an invalid chunk size.", code="http_error")
        if chunk_len == 0:
            return

        remaining_in_chunk = chunk_len
        while remaining_in_chunk > 0:
            _remaining(deadline)
            if not buf:
                if not _fill():
                    raise SafeFetchError("Website closed the connection early.", code="http_error")
            take = min(remaining_in_chunk, len(buf))
            sink.feed(bytes(buf[:take]))
            del buf[:take]
            remaining_in_chunk -= take

        # Consume trailing CRLF after chunk payload
        while len(buf) < 2:
            if not _fill():
                return
        if buf[:2] == b"\r\n":
            del buf[:2]


def _http_exchange_bounded(
    *,
    scheme: str,
    ascii_host: str,
    port: int,
    target: str,
    family: int,
    pinned_ip: str,
    max_bytes: int,
    deadline: float,
    connector: Callable,
    ssl_context: ssl.SSLContext | None,
) -> tuple[int, dict[str, str], bytes]:
    raw_sock = connector(family, pinned_ip, port, _remaining(deadline))
    sock: socket.socket = raw_sock
    try:
        if scheme == "https":
            ctx = ssl_context or ssl.create_default_context()
            raw_sock.settimeout(_remaining(deadline))
            sock = ctx.wrap_socket(raw_sock, server_hostname=ascii_host)
            _remaining(deadline)

        req_lines = [
            f"GET {target} HTTP/1.1",
            f"Host: {ascii_host}",
            f"User-Agent: {_USER_AGENT}",
            "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Encoding: gzip, deflate",
            "Connection: close",
            "",
            "",
        ]
        _send_all_bounded(sock, "\r\n".join(req_lines).encode("ascii"), deadline)

        # Read headers strictly within deadline and MAX_HEADER_BYTES.
        hdr_buf = bytearray()
        sep_idx = -1
        while True:
            sep_idx = hdr_buf.find(b"\r\n\r\n")
            if sep_idx != -1:
                break
            if len(hdr_buf) > MAX_HEADER_BYTES:
                raise SafeFetchError("Website response headers were too large.", code="http_error")
            chunk = _recv_once(sock, 4096, deadline)
            if not chunk:
                raise SafeFetchError("Website closed the connection before sending headers.", code="http_error")
            hdr_buf.extend(chunk)

        status, headers = _parse_headers(bytes(hdr_buf[:sep_idx]))
        leftover = bytes(hdr_buf[sep_idx + 4 :])

        if status in _REDIRECT_STATUSES and headers.get("location"):
            return status, headers, b""

        content_length = headers.get("content-length")
        declared_len: int | None = None
        if content_length is not None:
            try:
                declared_len = int(content_length.strip())
            except ValueError:
                declared_len = None
            if declared_len is not None and declared_len > max_bytes:
                raise SafeFetchError("This page is larger than the 2 MB limit.", code="too_large")

        sink = _BoundedDecompressor(headers.get("content-encoding", ""), max_bytes)
        te = headers.get("transfer-encoding", "").lower()

        if "chunked" in te:
            _read_chunked_body(sock, leftover, sink=sink, deadline=deadline)
        elif declared_len is not None:
            rem_bytes = max(0, declared_len)
            if leftover:
                take = leftover[:rem_bytes]
                sink.feed(take)
                rem_bytes -= len(take)
            while rem_bytes > 0:
                piece = _recv_once(sock, min(_CHUNK_SIZE, rem_bytes), deadline)
                if not piece:
                    break
                sink.feed(piece)
                rem_bytes -= len(piece)
        else:
            if leftover:
                sink.feed(leftover)
            while True:
                piece = _recv_once(sock, _CHUNK_SIZE, deadline)
                if not piece:
                    break
                sink.feed(piece)

        return status, headers, sink.finish()
    finally:
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass


_META_CHARSET_RE = re.compile(
    rb'<meta\b[^>]*?\bcharset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)',
    re.IGNORECASE,
)
_XML_ENCODING_RE = re.compile(
    rb'<\?xml\b[^>]*?\bencoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']',
    re.IGNORECASE,
)


def _lookup_text_codec(name: str) -> str | None:
    cand = (name or "").strip().strip("\"'").lower()
    if not cand:
        return None
    try:
        info = codecs.lookup(cand)
    except LookupError:
        return None
    if not getattr(info, "_is_text_encoding", True):
        return None
    return info.name


def _sniff_body_charset(raw: bytes) -> str | None:
    head = raw[:4096]
    m = _META_CHARSET_RE.search(head)
    if m is None:
        m = _XML_ENCODING_RE.search(head)
    if m is None:
        return None
    try:
        declared = m.group(1).decode("ascii", errors="ignore")
    except Exception:  # noqa: BLE001
        return None
    codec = _lookup_text_codec(declared)
    if codec is None:
        return None
    # Per WHATWG, an ASCII-sniffed utf-16 meta tag without a BOM decodes as utf-8.
    if codec.startswith("utf-16") or codec.startswith("utf-32"):
        return "utf-8"
    return codec


def _decode_text(raw: bytes, content_type: str) -> str:
    # 1. Byte Order Mark takes precedence (UTF-8, UTF-32, UTF-16 LE/BE).
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return raw.decode("utf-32", errors="replace")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")

    # 2. Explicit HTTP Content-Type charset parameter.
    lower = (content_type or "").lower()
    if "charset=" in lower:
        part = lower.split("charset=", 1)[1].split(";", 1)[0].strip().strip("\"'")
        codec = _lookup_text_codec(part)
        if codec is not None:
            return raw.decode(codec, errors="replace")

    # 3. HTML <meta charset> / <meta http-equiv="Content-Type" ...> / XML encoding declaration.
    sniffed = _sniff_body_charset(raw)
    if sniffed is not None:
        return raw.decode(sniffed, errors="replace")

    # 4. Default UTF-8 fallback.
    return raw.decode("utf-8", errors="replace")


def fetch_public_page(
    url: str,
    *,
    max_bytes: int = MAX_BYTES,
    timeout_s: float = MAX_SECONDS,
    max_redirects: int = MAX_REDIRECTS,
    resolver: Callable = socket.getaddrinfo,
    connector: Callable = _connect_pinned_socket,
    ssl_context: ssl.SSLContext | None = None,
) -> FetchResult:
    """Fetch a public HTTP/HTTPS page strictly enforcing BC6."""
    capped_bytes = min(int(max_bytes), MAX_BYTES)
    capped_timeout = min(float(timeout_s), MAX_SECONDS)
    capped_redirects = min(int(max_redirects), MAX_REDIRECTS)
    deadline = time.monotonic() + capped_timeout

    current_url = url.strip()
    redirects_followed = 0

    while True:
        _remaining(deadline)
        scheme, ascii_host, port, target = validate_public_url(current_url)
        addresses = resolve_public_addresses(ascii_host, port, deadline=deadline, resolver=resolver)

        last_exc: Exception | None = None
        exchange_result: tuple[int, dict[str, str], bytes] | None = None

        for family, pinned_ip in addresses:
            _remaining(deadline)
            try:
                exchange_result = _http_exchange_bounded(
                    scheme=scheme,
                    ascii_host=ascii_host,
                    port=port,
                    target=target,
                    family=family,
                    pinned_ip=pinned_ip,
                    max_bytes=capped_bytes,
                    deadline=deadline,
                    connector=connector,
                    ssl_context=ssl_context,
                )
                break
            except SafeFetchError:
                raise
            except (socket.timeout, TimeoutError) as exc:
                raise SafeFetchError("Reading this page timed out after 15 seconds.", code="timeout") from exc
            except ssl.SSLError as exc:
                last_exc = exc
                continue
            except OSError as exc:
                last_exc = exc
                continue

        if exchange_result is None:
            if isinstance(last_exc, ssl.SSLError):
                raise SafeFetchError("Could not verify this website's security certificate.", code="tls_failed") from last_exc
            raise SafeFetchError("Could not connect to this website.", code="connect_failed") from last_exc

        status, headers, body = exchange_result
        location = headers.get("location")
        if status in _REDIRECT_STATUSES and location:
            if redirects_followed >= capped_redirects:
                raise SafeFetchError("This page redirected too many times.", code="too_many_redirects")
            redirects_followed += 1
            current_url = urljoin(current_url, location.strip())
            continue

        if status < 200 or status >= 300:
            raise SafeFetchError(f"Website returned status {status}.", code="http_error", status=status)

        content_type = headers.get("content-type", "")
        ctype_main = content_type.split(";", 1)[0].strip().lower()
        if ctype_main and not (
            ctype_main.startswith("text/")
            or "html" in ctype_main
            or "xml" in ctype_main
            or "json" in ctype_main
        ):
            raise SafeFetchError("This link is not a readable web page.", code="unsupported_type")

        text = _decode_text(body, content_type)
        return FetchResult(
            url=url,
            final_url=current_url,
            status=status,
            content_type=content_type,
            text=text,
            bytes_read=len(body),
        )
