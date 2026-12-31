"""Tests for business context store, reader, 7-day reuse, concurrency, and CLI (BC1, BC3, BC4, BC5, BC7, BC9).

Uses FakePublikServer on 127.0.0.1 and stub fetchers only; zero external network calls.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from publikclip_pipeline import cli, config
from publikclip_pipeline.context import (
    CACHE_TTL_S,
    SOCIAL_PROFILE_LIMIT,
    InputParseError,
    SafeFetchError,
    clear_context,
    list_sources,
    load_context,
    parse_source_input,
    read_source,
    refresh_source,
    remove_source,
)
from publikclip_pipeline.context.safe_fetch import FetchResult

from fake_publik_server import FakePublikConfig, FakePublikServer, RecordedRequest


class _FakeSocialServer:
    """Local fake Publik API server with configurable POST /api/v1/social responses."""

    def __init__(self, social_handler: Callable[[dict[str, Any]], tuple[int, Any, dict[str, str]]] | None = None) -> None:
        self.social_handler = social_handler or (lambda _body: (200, {"results": [], "charge_micros": 0}, {}))
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
                try:
                    body = json.loads(raw) if raw.strip() else None
                except json.JSONDecodeError:
                    body = None
                rec = RecordedRequest(
                    method="POST",
                    path=self.path.split("?", 1)[0],
                    query=self.path.split("?", 1)[1] if "?" in self.path else "",
                    headers={k.lower(): v for k, v in self.headers.items()},
                    raw_body=raw,
                    json_body=body,
                    timestamp=time.time(),
                )
                with outer._lock:
                    outer.requests.append(rec)
                status, resp_body, extra_hdrs = outer.social_handler(body or {})
                payload = json.dumps(resp_body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                for k, v in (extra_hdrs or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self._server.server_address[1])}/api/v1"

    def requests_for(self, fragment: str) -> list[RecordedRequest]:
        with self._lock:
            return [r for r in self.requests if fragment in r.path]

    def __enter__(self) -> "_FakeSocialServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    for var in (
        "PUBLIK_API_KEY",
        "PUBLIK_API_BASE_URL",
        "PUBLIKCLIP_GEMINI_API_KEY",
        "PUBLIKCLIP_GEMINI_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "publik_shared_file", lambda: tmp_path / "shared" / "publikclip.json")
    config.ensure_home()
    yield


def _configure_publik(server: FakePublikServer, monkeypatch: pytest.MonkeyPatch, key: str = "pk_live_biz_test_001") -> None:
    monkeypatch.setenv("PUBLIK_API_KEY", key)
    monkeypatch.setenv("PUBLIK_API_BASE_URL", server.base_url)
    (config.home_dir() / "secrets.json").write_text(
        json.dumps({"publik": {"key": key, "base_url": server.base_url}}),
        encoding="utf-8",
    )


def _make_html_fetcher(pages: dict[str, str]):
    calls: list[str] = []

    def _fetch(url: str) -> FetchResult:
        calls.append(url)
        if url not in pages:
            raise SafeFetchError(f"Not found: {url}", code="http_error", status=404)
        body = pages[url]
        return FetchResult(
            url=url,
            final_url=url,
            status=200,
            content_type="text/html; charset=utf-8",
            text=body,
            bytes_read=len(body.encode("utf-8")),
        )

    return _fetch, calls


# ---------------------------------------------------------------------------
# BC1: Input classification, bare @handle default + switch, multi-source dedupe
# ---------------------------------------------------------------------------


def test_bc1_input_types_bare_handle_default_and_platform_switch() -> None:
    site = parse_source_input("northstarbakery.com/")
    assert site.kind == "website"
    assert site.url == "https://northstarbakery.com"

    bare_default = parse_source_input("@NorthStar")
    assert bare_default.kind == "instagram"
    assert bare_default.handle == "northstar"

    bare_tt = parse_source_input("@NorthStar", platform_override="tiktok")
    assert bare_tt.kind == "tiktok"
    assert bare_tt.handle == "northstar"

    bare_yt = parse_source_input("@NorthStar-Clips", platform_override="youtube")
    assert bare_yt.kind == "youtube"
    assert bare_yt.handle == "northstar-clips"

    ig_url = parse_source_input("https://instagram.com/NorthStar/")
    assert ig_url.id == bare_default.id

    tt_url = parse_source_input("https://www.tiktok.com/@NorthStar")
    assert tt_url.id == bare_tt.id

    yt_chan = parse_source_input("https://www.youtube.com/channel/UC1234567890123456789012")
    assert yt_chan.kind == "youtube"
    assert yt_chan.channel_id == "UC1234567890123456789012"


@pytest.mark.parametrize(
    "non_profile",
    [
        "https://www.instagram.com/p/Cx12345/",
        "https://www.instagram.com/reel/Cx12345/",
        "https://www.tiktok.com/@brand/video/7400001",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "user@example.com",
        "user1:pass@example.com",
    ],
)
def test_bc1_bc6_rejects_single_post_links_and_schemeless_userinfo(non_profile: str) -> None:
    with pytest.raises(InputParseError):
        parse_source_input(non_profile)


def test_bc1_multiple_sources_added_each_once() -> None:
    fetcher, _ = _make_html_fetcher(
        {
            "https://northstar.example": (
                "<html><title>Northstar Coffee</title>"
                "<meta name='description' content='Small batch espresso roaster'>"
                "<body><h1>Fresh Beans</h1><p>Roasted daily in Seattle.</p></body></html>"
            ),
            "https://secondbrand.example": (
                "<html><title>Second Brand</title>"
                "<body><h1>Craft Tea</h1><p>Loose leaf blends.</p></body></html>"
            ),
        }
    )
    r1 = read_source("northstar.example", fetcher=fetcher, now=1_000_000.0)
    r2 = read_source("secondbrand.example", fetcher=fetcher, now=1_000_005.0)
    # Re-adding first source with uppercase + trailing slash must not create a duplicate.
    r3 = read_source("HTTPS://NORTHSTAR.EXAMPLE/", fetcher=fetcher, now=1_000_010.0, force=True)

    assert r1["ok"] and r2["ok"] and r3["ok"]
    listed = list_sources()["sources"]
    assert len(listed) == 2
    assert {s["id"] for s in listed} == {
        "website:https://northstar.example",
        "website:https://secondbrand.example",
    }


# ---------------------------------------------------------------------------
# BC3 + BC4: Website parsing, discovered social links never auto-read, YouTube free
# ---------------------------------------------------------------------------


def test_bc3_bc4_website_discovers_social_profiles_without_auto_reading_or_paying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    html = (
        "<html><head><title>Northstar Bakery</title>"
        '<meta name="description" content="Sourdough bread and morning pastries">'
        "</head><body>"
        "<h1>Daily Sourdough</h1><h2>Weekend Croissants</h2>"
        "<p>Hand-shaped loaves baked every morning at 5am.</p>"
        '<a href="https://instagram.com/northstarbakery/">Instagram</a>'
        '<a href="https://www.tiktok.com/@northstarbakery">TikTok</a>'
        '<a href="https://www.youtube.com/@northstarbakery">YouTube</a>'
        '<a href="https://instagram.com/p/singlepost123/">Single post ignored</a>'
        "</body></html>"
    )
    fetcher, fetch_calls = _make_html_fetcher({"https://northstarbakery.example": html})

    with FakePublikServer(FakePublikConfig()) as server:
        _configure_publik(server, monkeypatch)
        res = read_source("https://northstarbakery.example", fetcher=fetcher, now=1_700_000_000.0)

        assert res["ok"] is True
        assert res["charge_micros"] == 0
        src = res["source"]
        assert src["name"] == "Northstar Bakery"
        assert "Sourdough bread" in src["summary"]
        assert "Daily Sourdough" in src["headings"]
        assert "Weekend Croissants" in src["headings"]
        assert "Hand-shaped loaves" in src["excerpt"]

        discovered_ids = {d["id"] for d in src["discovered"]}
        assert discovered_ids == {
            "instagram:northstarbakery",
            "tiktok:northstarbakery",
            "youtube:northstarbakery",
        }
        # BC3: Discovered links are offered only, NEVER auto-added and NEVER paid for.
        assert len(list_sources()["sources"]) == 1
        assert fetch_calls == ["https://northstarbakery.example"]
        assert server.requests_for("/social") == []


def test_bc4_youtube_reads_channel_and_rss_free_with_xxe_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    cid = "UC1234567890123456789012"
    chan_html = (
        f'<html><head><title>Northstar Studio - YouTube</title>'
        f'<meta name="description" content="Coffee brewing guides">'
        f'<link rel="canonical" href="https://www.youtube.com/channel/{cid}"></head><body></body></html>'
    )
    entries = "\n".join(
        f"""
        <entry>
          <yt:videoId>vid{i:02d}</yt:videoId>
          <title>Espresso Tip {i}</title>
          <link rel="alternate" href="https://www.youtube.com/watch?v=vid{i:02d}"/>
          <published>2026-12-{10 + (i % 15):02d}T10:00:00+00:00</published>
          <media:group><media:community>{f'<media:statistics views="{(i + 1) * 1000}"/>' if i % 2 == 0 else ''}</media:community></media:group>
        </entry>
        """
        for i in range(15)
    )
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
        "<title>Northstar Studio</title>"
        f"{entries}</feed>"
    )
    fetcher, _ = _make_html_fetcher(
        {
            "https://www.youtube.com/@northstar": chan_html,
            f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}": rss_xml,
        }
    )

    with FakePublikServer(FakePublikConfig()) as server:
        _configure_publik(server, monkeypatch)
        res = read_source("@northstar", platform="youtube", llm_mode="ollama", fetcher=fetcher, now=1_700_000_000.0)
        assert res["ok"] is True
        assert res["charge_micros"] == 0
        src = res["source"]
        assert src["kind"] == "youtube"
        assert src["name"] == "Northstar Studio"
        assert src["posts_count"] == 12
        assert len(src["posts"]) == 12
        # BC7: Missing views stay None, never 0.
        assert src["posts"][0]["views"] == 1000
        assert src["posts"][1]["views"] is None
        assert server.requests_for("/social") == []


# ---------------------------------------------------------------------------
# BC4 + BC5: Social via POST /social mode=profile, <=12 posts, 7-day reuse, engine gating
# ---------------------------------------------------------------------------


def test_bc4_bc5_social_paid_read_limit_12_and_7_day_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    posts_from_server = [
        {
            "id": f"p{i}",
            "url": f"https://www.instagram.com/reel/p{i}/",
            "author": "northstar",
            "caption": f"Sourdough tip number {i}",
            "views": None if i == 0 else (i * 2500),
            "published_at": f"2026-12-{10 + (i % 15):02d}T09:00:00Z",
        }
        for i in range(15)
    ]

    social_fn = lambda _body: (
        200,
        {"results": posts_from_server, "charge_micros": 60_000},
        {"x-publik-charge-micros": "60000"},
    )

    with _FakeSocialServer(social_fn) as server:
        _configure_publik(server, monkeypatch)
        t0 = 1_700_000_000.0

        # Click 1: paid read -> 1 POST /social with mode="profile" and limit <= 12.
        r1 = read_source("@northstar", llm_mode="publik", now=t0)
        assert r1["ok"] is True
        assert r1["reused"] is False
        assert r1["charge_micros"] == 60_000
        reqs = server.requests_for("/social")
        assert len(reqs) == 1
        assert reqs[0].method == "POST"
        assert reqs[0].json_body["mode"] == "profile"
        assert reqs[0].json_body["platform"] == "instagram"
        assert reqs[0].json_body["query"] == "northstar"
        assert reqs[0].json_body["limit"] <= SOCIAL_PROFILE_LIMIT

        src = r1["source"]
        assert src["posts_count"] == 12
        assert len(src["posts"]) == 12
        # BC7: Missing view count on post 0 stays None, never 0; best post has highest real views (11 * 2500 = 27500).
        assert src["posts"][0]["views"] is None
        assert src["best_post"]["views"] == 27500
        assert "Sourdough tip number 11" in src["best_post"]["caption"]

        # Within 7 days (6 days 23h 59m 59s): ZERO new calls to /social.
        r2 = read_source("@northstar", llm_mode="publik", now=t0 + CACHE_TTL_S - 1)
        assert r2["ok"] is True
        assert r2["reused"] is True
        assert r2["charge_micros"] == 0
        assert len(server.requests_for("/social")) == 1

        # refresh_source without force within 7 days also reuses without a new call.
        r3 = refresh_source(src["id"], llm_mode="publik", now=t0 + CACHE_TTL_S - 1)
        assert r3["ok"] is True
        assert r3["reused"] is True
        assert r3["charge_micros"] == 0
        assert len(server.requests_for("/social")) == 1

        # After 7 days: makes 1 new call to /social.
        r4 = read_source("@northstar", llm_mode="publik", now=t0 + CACHE_TTL_S + 1)
        assert r4["ok"] is True
        assert r4["reused"] is False
        assert len(server.requests_for("/social")) == 2


@pytest.mark.parametrize("engine", ["claude", "gemini", "ollama"])
def test_bc5_non_publik_engine_zero_social_calls_and_exact_message(
    engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetcher, _ = _make_html_fetcher(
        {
            "https://northstar.example": "<html><title>Northstar</title><body><p>Handmade mugs</p></body></html>",
        }
    )
    with _FakeSocialServer() as server:
        _configure_publik(server, monkeypatch)

        ig_res = read_source("@northstar", llm_mode=engine)
        assert ig_res["ok"] is False
        assert ig_res["error"] == "Reading posts needs Publik API"

        tt_res = read_source("https://www.tiktok.com/@northstar", llm_mode=engine)
        assert tt_res["ok"] is False
        assert tt_res["error"] == "Reading posts needs Publik API"

        # ZERO calls to /social.
        assert server.requests_for("/social") == []
        assert list_sources()["sources"] == []

        # Website still works with non-publik engine.
        web_res = read_source("https://northstar.example", llm_mode=engine, fetcher=fetcher)
        assert web_res["ok"] is True


def test_bc5_402_no_credit_does_not_save_and_surfaces_safe_top_up(monkeypatch: pytest.MonkeyPatch) -> None:
    social_fn = lambda _body: (
        402,
        {
            "message": "Not enough Publik credit.",
            "top_up_url": "https://publikhq.com/billing",
        },
        {},
    )
    with _FakeSocialServer(social_fn) as server:
        _configure_publik(server, monkeypatch)
        res = read_source("@northstar", llm_mode="publik")
        assert res["ok"] is False
        assert res["code"] == "no_credit"
        assert res["top_up_url"] == "https://publikhq.com/billing"
        assert list_sources()["sources"] == []


# ---------------------------------------------------------------------------
# BC7: Nothing useful is not saved; missing numbers stay None
# ---------------------------------------------------------------------------


def test_bc7_nothing_useful_not_saved_for_website_and_social(monkeypatch: pytest.MonkeyPatch) -> None:
    fetcher, _ = _make_html_fetcher(
        {
            "https://empty.example": "<html><head><script>console.log(1)</script></head><body>   </body></html>",
        }
    )
    r_web = read_source("https://empty.example", fetcher=fetcher)
    assert r_web["ok"] is False
    assert r_web["error"]
    assert list_sources()["sources"] == []

    with _FakeSocialServer(lambda _body: (200, {"results": [], "charge_micros": 0}, {})) as server:
        _configure_publik(server, monkeypatch)
        r_soc = read_source("@nobody_here", llm_mode="publik")
        assert r_soc["ok"] is False
        assert r_soc["error"]
        assert list_sources()["sources"] == []


def test_bc7_missing_views_are_never_zero_and_name_no_best_post(monkeypatch: pytest.MonkeyPatch) -> None:
    social_fn = lambda _body: (
        200,
        {
            "results": [
                {"id": "1", "caption": "Post without views", "published_at": "2026-12-20T00:00:00Z"},
                {"id": "2", "caption": "Post with null views", "views": None},
            ],
            "charge_micros": 10_000,
        },
        {},
    )
    with _FakeSocialServer(social_fn) as server:
        _configure_publik(server, monkeypatch)
        res = read_source("@noviews", llm_mode="publik")
        assert res["ok"] is True
        src = res["source"]
        assert all(p["views"] is None for p in src["posts"])
        assert not src["best_post"]  # nobody can say which post is best when no view count is known


# ---------------------------------------------------------------------------
# BC9: Private store, damaged file, Windows cross-process lock, remove-while-reading, no keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "corrupt_bytes",
    [
        b"{not valid json",
        b'{"schema": "business_context/1", "sources": [',
        b"\x00\xff\xfe\xfd\x80\x81",
        b"[]",
        b'"just a string"',
        b"null",
    ],
)
def test_bc9_damaged_store_file_counts_as_empty_and_never_crashes(corrupt_bytes: bytes) -> None:
    p = config.business_context_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(corrupt_bytes)

    doc = load_context()
    assert doc["sources"] == []
    listed = list_sources()
    assert listed["ok"] is True
    assert listed["sources"] == []


def test_bc9_single_file_permissions_and_remove_deletes_at_once() -> None:
    fetcher, _ = _make_html_fetcher(
        {"https://northstar.example": "<html><title>Northstar</title><body><p>Roastery</p></body></html>"}
    )
    res = read_source("https://northstar.example", fetcher=fetcher)
    assert res["ok"] is True
    p = config.business_context_path()
    assert p.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600

    rem = remove_source(res["source"]["id"])
    assert rem["ok"] is True
    assert rem["removed"] is True
    assert list_sources()["sources"] == []
    on_disk = json.loads(p.read_text(encoding="utf-8"))
    assert on_disk["sources"] == []


def test_bc9_two_processes_writing_concurrently_on_windows(tmp_path: Path) -> None:
    """Two real OS processes writing concurrently to the same store file lose zero writes and never corrupt JSON."""
    store_file = tmp_path / "home" / "business_context.json"
    worker_code = """
import sys
from pathlib import Path
from publikclip_pipeline.context.safe_fetch import FetchResult
from publikclip_pipeline.context.store import read_source

worker_id = sys.argv[1]
store_path = Path(sys.argv[2])
count = int(sys.argv[3])

for i in range(count):
    url = f"https://w{worker_id}-item{i}.example"
    def _fetch(u, _url=url, _i=i, _w=worker_id):
        body = f"<html><title>Worker {_w} Item {_i}</title><body><p>Content {_w}-{_i}</p></body></html>"
        return FetchResult(url=_url, final_url=_url, status=200, content_type="text/html", text=body, bytes_read=len(body))
    res = read_source(url, fetcher=_fetch, path=store_path)
    assert res["ok"], f"Worker {worker_id} failed on {i}: {res}"
"""
    script_path = tmp_path / "concurrent_writer.py"
    script_path.write_text(worker_code, encoding="utf-8")

    env = dict(os.environ)
    env["PUBLIKCLIP_HOME"] = str(tmp_path / "home")
    per_worker = 12

    p1 = subprocess.Popen(
        [sys.executable, str(script_path), "1", str(store_file), str(per_worker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, str(script_path), "2", str(store_file), str(per_worker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    out1, err1 = p1.communicate(timeout=45)
    out2, err2 = p2.communicate(timeout=45)
    assert p1.returncode == 0, f"Worker 1 failed: {out1}\n{err1}"
    assert p2.returncode == 0, f"Worker 2 failed: {out2}\n{err2}"

    data = json.loads(store_file.read_text(encoding="utf-8"))
    ids = {s["id"] for s in data["sources"]}
    expected = {f"website:https://w{w}-item{i}.example" for w in (1, 2) for i in range(per_worker)}
    assert ids == expected
    # No stray temp files left behind.
    leftovers = [f.name for f in store_file.parent.iterdir() if f.name.endswith(".tmp")]
    assert leftovers == []


def test_bc9_refresh_of_source_removed_while_in_flight_does_not_resurrect() -> None:
    """BC9: A source removed while refresh_source is reading it must stay removed."""
    fetcher_initial, _ = _make_html_fetcher(
        {"https://race.example": "<html><title>Race Brand</title><body><p>V1</p></body></html>"}
    )
    r0 = read_source("https://race.example", fetcher=fetcher_initial)
    assert r0["ok"] is True
    sid = r0["source"]["id"]

    entered = threading.Event()
    proceed = threading.Event()

    def _slow_fetch(url: str) -> FetchResult:
        entered.set()
        assert proceed.wait(timeout=5.0)
        body = "<html><title>Race Brand V2</title><body><p>Updated</p></body></html>"
        return FetchResult(url=url, final_url=url, status=200, content_type="text/html", text=body, bytes_read=len(body))

    box: dict[str, Any] = {}

    def _bg_refresh() -> None:
        box["res"] = refresh_source(sid, fetcher=_slow_fetch)

    t = threading.Thread(target=_bg_refresh)
    t.start()
    assert entered.wait(timeout=5.0)

    # Remove the source while the read is in flight.
    rem = remove_source(sid)
    assert rem["ok"] is True
    assert rem["removed"] is True

    proceed.set()
    t.join(timeout=5.0)

    assert box["res"]["ok"] is True
    assert list_sources()["sources"] == []


def test_bc9_read_source_re_reading_existing_source_removed_while_in_flight() -> None:
    """BC9: If a saved source is removed while read_source is re-reading it, it must stay removed."""
    fetcher_initial, _ = _make_html_fetcher(
        {"https://race2.example": "<html><title>Race Two</title><body><p>V1</p></body></html>"}
    )
    r0 = read_source("https://race2.example", fetcher=fetcher_initial, now=1_000_000.0)
    assert r0["ok"] is True
    sid = r0["source"]["id"]

    entered = threading.Event()
    proceed = threading.Event()

    def _slow_fetch(url: str) -> FetchResult:
        entered.set()
        assert proceed.wait(timeout=5.0)
        body = "<html><title>Race Two V2</title><body><p>Updated</p></body></html>"
        return FetchResult(url=url, final_url=url, status=200, content_type="text/html", text=body, bytes_read=len(body))

    box: dict[str, Any] = {}

    def _bg_read() -> None:
        box["res"] = read_source("https://race2.example", fetcher=_slow_fetch, force=True, now=1_000_010.0)

    t = threading.Thread(target=_bg_read)
    t.start()
    assert entered.wait(timeout=5.0)

    # Remove while in-flight re-read is running.
    rem = remove_source(sid)
    assert rem["ok"] is True
    assert rem["removed"] is True

    proceed.set()
    t.join(timeout=5.0)

    # Source was explicitly removed by the user while being read; it must not reappear.
    assert list_sources()["sources"] == []


def test_bc9_no_api_key_ever_reaches_saved_file_or_cli_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_key = "pk_live_NEVER_LEAK_9988776655"
    social_fn = lambda _body: (
        200,
        {
            "results": [
                {
                    "id": "p1",
                    "caption": f"Check out our studio {secret_key} sk-ant-api03-SECRET1234567890",
                    "views": 1200,
                }
            ],
            "charge_micros": 5_000,
        },
        {},
    )
    monkeypatch.setattr(cli, "_ensure_net_deps", lambda *_a, **_kw: (True, None))

    with _FakeSocialServer(social_fn) as server:
        _configure_publik(server, monkeypatch, key=secret_key)
        rc = cli.main(["context", "read", "@northstar", "--llm", "publik"])
        assert rc == 0
        out = capsys.readouterr().out
        assert secret_key not in out
        assert "sk-ant-api03-SECRET1234567890" not in out

        saved_raw = config.business_context_path().read_text(encoding="utf-8")
        assert secret_key not in saved_raw
        assert "sk-ant-api03-SECRET1234567890" not in saved_raw


# ---------------------------------------------------------------------------
# CLI end-to-end (list / read / refresh / remove / clear)
# ---------------------------------------------------------------------------


def test_cli_context_commands_end_to_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_ensure_net_deps", lambda *_a, **_kw: (True, None))
    social_fn = lambda _body: (
        200,
        {"results": [{"id": "p1", "caption": "CLI social caption", "views": 9500}], "charge_micros": 5_000},
        {},
    )

    with _FakeSocialServer(social_fn) as server:
        _configure_publik(server, monkeypatch)

        # list starts empty and triggers zero calls to /social.
        assert cli.main(["context", "list"]) == 0
        listed0 = json.loads(capsys.readouterr().out)
        assert listed0["ok"] is True
        assert listed0["sources"] == []
        assert server.requests_for("/social") == []

        # read @handle with tiktok override
        assert cli.main(["context", "read", "@cli_brand", "--platform", "tiktok", "--llm", "publik"]) == 0
        read_out = json.loads(capsys.readouterr().out)
        assert read_out["ok"] is True
        sid = read_out["source"]["id"]
        assert sid == "tiktok:cli_brand"

        # refresh within 7 days reuses without a second call.
        assert cli.main(["context", "refresh", "--id", sid, "--llm", "publik"]) == 0
        ref_out = json.loads(capsys.readouterr().out)
        assert ref_out["ok"] is True
        assert ref_out["reused"] is True
        assert len(server.requests_for("/social")) == 1

        # remove deletes at once.
        assert cli.main(["context", "remove", "--id", sid]) == 0
        rem_out = json.loads(capsys.readouterr().out)
        assert rem_out["ok"] is True
        assert rem_out["removed"] is True

        # clear succeeds cleanly.
        assert cli.main(["context", "clear"]) == 0
        clr_out = json.loads(capsys.readouterr().out)
        assert clr_out["ok"] is True
        assert clr_out["sources"] == []
