"""The whole internet for one process under test: every name leads to one local server, which
answers over real TLS or behaves badly. No byte leaves this computer.

`Internet` is the server, in the test. `enter(plan)` is called first in the process under test: it
leads each connection there, whichever library opens it (httpx, urllib, requests, nltk's own), and
makes the clock run `speed` times faster for sockets, sleeps, threads and time itself. So every
time limit is the product's own, and a socket with no limit waits for ever, as in real life.

What the server does with a request is its fate:
  "ok"
  ("silent", where)   the line stays open and not one more byte comes
  ("hang up", where)  the server closes the line
  ("slow", n)         n bytes per second
  ("drip", s)         one byte each s seconds
where: "tls" (before the first byte), "headers" (after the question), "middle" (in the file).
"""

from __future__ import annotations

import functools
import re
import socket
import ssl
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

NAMES = [
    "raw.githubusercontent.com", "*.githubusercontent.com", "github.com", "*.github.com", "*.github.io", "nltk.org", "*.nltk.org",
    "huggingface.co", "*.huggingface.co", "*.hf.co", "download.pytorch.org", "*.pytorch.org", "publikhq.com", "*.publikhq.com",
    "zenodo.org", "ffmpeg.martin-riedl.de", "*.googleapis.com",
]


def certificates(folder: Path) -> tuple[Path, Path]:
    """A certificate for NAMES that signs itself (also the root to trust), and its key."""
    folder.mkdir(parents=True, exist_ok=True)
    cert, key, conf = folder / "cert.pem", folder / "key.pem", folder / "conf"
    alt = ",".join("DNS:" + n for n in NAMES)
    conf.write_text(f"[req]\ndistinguished_name=d\nx509_extensions=e\nprompt=no\n[d]\nCN=test internet\n[e]\nsubjectAltName={alt}\nbasicConstraints=critical,CA:TRUE\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-keyout", str(key), "-out", str(cert), "-config", str(conf)],
                   check=True, capture_output=True)
    return cert, key


class Internet:
    """`find(host, path)` gives the bytes of a file, or None (404). The n-th question for a file
    meets `fates[n]`, and after the last one `then`. `by_path(path)` can name another fate for one
    question. Hosts in `ignored` are always gone."""

    ignored = ("pyannote",)  # the usage counts of a library, sent beside the work

    def __init__(self, folder: Path, find: Callable[[str, str], bytes | None], fates=(), then="ok", speed: float = 1):
        self.by_path: Callable[[str], object] = lambda _path: None
        self.find, self.fates, self.then, self.speed = find, list(fates), then, speed
        self.asked: list[dict] = []  # one row for each connection: host, path, fate, sent, silence
        self.lock = threading.Lock()
        self.cert, key = certificates(folder)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(self.cert, key)
        self.server = socket.create_server(("127.0.0.1", 0), backlog=50)
        # A test that ran the product in this process left its limit on every new socket (compat.limit_waits).
        self.server.settimeout(None)  # the pretend server waits as long as its client does
        self.port = self.server.getsockname()[1]
        self.open = True
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self.open = False
        self.server.close()

    def plan(self) -> dict:
        return {"port": self.port, "speed": self.speed}

    def env(self) -> dict:
        trust = str(self.cert)
        return {"SSL_CERT_FILE": trust, "REQUESTS_CA_BUNDLE": trust, "CURL_CA_BUNDLE": trust, "NO_PROXY": "*", "no_proxy": "*"}

    def met(self, kind: str) -> list[dict]:
        with self.lock:
            return [r for r in self.asked if r["fate"][0] == kind]

    def _accept(self) -> None:
        while self.open:
            try:
                line, _ = self.server.accept()
            except OSError:
                return
            line.settimeout(None)  # an accepted socket takes the default too, not the listening one's limit
            threading.Thread(target=self._talk, args=(line,), daemon=True).start()

    def _fate(self):
        with self.lock:
            return self.fates.pop(0) if self.fates else self.then

    def _wait_for_goodbye(self, line, row) -> None:
        """The client's patience: how long it waits, in its own time, until it closes the line."""
        start = time.monotonic()
        row["silent since"] = start
        try:
            while line.recv(65536):
                pass
        except OSError:
            pass
        row["silence"] = (time.monotonic() - start) * self.speed

    def _talk(self, line: socket.socket) -> None:
        try:
            self._answer(line)
        except (OSError, ValueError):
            pass  # the client went away
        finally:
            line.close()

    def _answer(self, line: socket.socket) -> None:
        hello = line.recv(4096, socket.MSG_PEEK)
        found = re.search(rb"([a-z0-9-]+\.)+(com|co|org|ai|io|de)\b", hello)
        row = {"host": found[0].decode() if found else "?", "path": None, "sent": 0, "silence": None, "at": time.monotonic()}
        if any(name in row["host"] for name in self.ignored):
            return
        fate = self._fate()
        row["fate"] = (fate,) if isinstance(fate, str) else fate
        with self.lock:
            self.asked.append(row)
        kind, how = (*row["fate"], None)[:2]
        if how == "tls":
            if kind == "silent":
                self._wait_for_goodbye(line, row)
            else:
                line.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return
        if hello[:1] == b"\x16":
            line = self.tls.wrap_socket(line, server_side=True)
        ask = b""
        while b"\r\n\r\n" not in ask:
            more = line.recv(65536)
            if not more:
                return
            ask += more
        method, row["path"] = ask.split(b" ", 2)[0].decode(), ask.split(b" ", 2)[1].decode()
        if other := self.by_path(row["path"]):
            row["fate"] = (other,) if isinstance(other, str) else other
            kind, how = (*row["fate"], None)[:2]
        if how == "headers":
            if kind == "silent":
                self._wait_for_goodbye(line, row)
            return line.close()
        body = self.find(row["host"], row["path"])
        if body is None:
            row["fate"] = ("no such file",)
            line.sendall(b"HTTP/1.1 404 Not Found\r\nx-error-code: EntryNotFound\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
            return line.close()
        first = int((re.search(rb"(?i)\r\nrange: *bytes=(\d+)-", ask) or [0, 0])[1])
        part = f"content-range: bytes {first}-{len(body) - 1}/{len(body)}\r\n" if first else ""
        head = f"HTTP/1.1 {'206 Partial Content' if first else '200 OK'}\r\ncontent-length: {len(body) - first}\r\n{part}accept-ranges: bytes\r\netag: \"{len(body)}\"\r\nx-repo-commit: {'5' * 40}\r\nconnection: close\r\n\r\n"
        line.sendall(head.encode())
        rest = b"" if method == "HEAD" else body[first:]
        if kind == "drip":
            for i in range(len(rest)):
                line.sendall(rest[i : i + 1])
                row["sent"] += 1
                time.sleep(how / self.speed)
        elif kind == "slow":
            step = max(1, int(how * self.speed / 20))
            for i in range(0, len(rest), step):
                line.sendall(rest[i : i + step])
                row["sent"] += step
                time.sleep(1 / 20)
        else:
            stop = int(len(rest) * 0.4) if how == "middle" else len(rest)
            line.sendall(rest[:stop])
            row["sent"] = stop
            if how == "middle" and kind == "silent":
                self._wait_for_goodbye(line, row)
        try:
            if how != "middle":
                line = line.unwrap() if isinstance(line, ssl.SSLSocket) else line
        except OSError:
            pass
        line.close()


def enter(plan: dict) -> None:
    """In the process under test, before it imports anything that uses the network or the clock."""
    import queue

    port, speed = plan["port"], plan["speed"]
    local = ("127.0.0.1", "localhost", "::1")

    # --- names and lines ---
    real_info, real_connect, real_connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex

    def info(host, service, family=0, type=0, proto=0, flags=0):  # noqa: A002 - socket's own names
        host = host.decode() if isinstance(host, bytes) else host
        if host in (None, "", *local):
            return real_info(host, service, family, type, proto, flags)
        number = service if isinstance(service, int) else int(service) if str(service or "").isdigit() else 443
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("151.101.1.1", number))]

    def there(address):
        return ("127.0.0.1", port) if isinstance(address, tuple) and address[0] not in local else address

    socket.getaddrinfo = info
    socket.socket.connect = lambda self, address: real_connect(self, there(address))
    socket.socket.connect_ex = lambda self, address: real_connect_ex(self, there(address))

    # --- the clock ---
    def shorter(value):
        return value / speed if value else value

    def longer(value):
        return value * speed if value else value

    set_limit, get_limit = socket.socket.settimeout, socket.socket.gettimeout
    set_default, get_default = socket.setdefaulttimeout, socket.getdefaulttimeout
    socket.socket.settimeout = lambda self, value: set_limit(self, shorter(value))
    socket.socket.gettimeout = lambda self: longer(get_limit(self))
    socket.setdefaulttimeout = lambda value: set_default(shorter(value))
    socket.getdefaulttimeout = lambda: longer(get_default())

    def faster(clock):
        zero = clock()
        return lambda: zero + (clock() - zero) * speed

    real_sleep = time.sleep
    time.sleep = lambda s: real_sleep(s / speed)
    for clock in ("time", "monotonic", "perf_counter"):
        setattr(time, clock, faster(getattr(time, clock)))
    threading._time = queue.time = time.monotonic  # noqa: SLF001 - their own names for the clock

    def patient(method):
        @functools.wraps(method)
        def with_limit(self, timeout=None):
            return method(self, shorter(timeout))

        return with_limit

    threading.Condition.wait = patient(threading.Condition.wait)
    threading.Thread.join = patient(threading.Thread.join)
