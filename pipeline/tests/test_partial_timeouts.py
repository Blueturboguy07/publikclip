"""WAIT-1. A library can leave just one half of a timeout unset."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

# Keep the process-wide socket default and requests adapter out of other tests.
CLIENT = """
import sys
import httpx
import requests
from urllib3.util import Timeout
from publikclip_pipeline import compat, config

assert config.HTTP_TIMEOUT == 60
config.HTTP_TIMEOUT = float(sys.argv[4])
compat.limit_waits()
connect, read = (None, 120) if sys.argv[2] == "connect" else (120, None)
if sys.argv[3] == "httpx":
    client = httpx.Client(trust_env=False)
    timeout = httpx.Timeout(None, connect=connect, read=read)
else:
    client = requests.Session()
    client.trust_env = False
    timeout = (connect, read) if sys.argv[3] == "tuple" else Timeout(connect=connect, read=read)
try:
    client.get(sys.argv[1], timeout=timeout)
except (requests.Timeout, requests.ConnectionError, httpx.TimeoutException, httpx.NetworkError):
    sys.exit(0)
sys.exit("a silent server returned a response")
"""


@pytest.mark.parametrize("missing", ["connect", "read"])
@pytest.mark.parametrize("form", ["tuple", "object", "httpx"])
def test_wait_1_partial_timeout_on_silent_server(missing, form):
    limit = 60 if os.environ.get("PUBLIKCLIP_SLOW_TESTS") else 1
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(30)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/model"
        with subprocess.Popen(
            [sys.executable, "-c", CLIENT, url, missing, form, str(limit)],
            cwd=Path(__file__).resolve().parents[1]
        ) as client:
            try:
                conn, _ = server.accept()
                with conn:
                    conn.settimeout(10)
                    assert conn.recv(4096).startswith(b"GET ")
                    # Start the watchdog after imports and connection setup.
                    assert client.wait(timeout=limit + 5) == 0
            except subprocess.TimeoutExpired:
                pytest.fail(f"timeout missing for {missing}: still waiting after {limit + 5}s")
            finally:
                if client.poll() is None:
                    client.kill()
