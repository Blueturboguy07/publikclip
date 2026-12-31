"""PD3 and PD4 tests: episode resolution, caption credit/URL formatting, and posting holds.

Derived strictly from PD3 and PD4 in autoclip/docs/INVARIANTS.md and public signatures.
Uses a local loopback HTTP server for Apple Podcasts API responses and saved metadata
for YouTube lookups; never touches real outside pages.
"""
from __future__ import annotations

import contextlib
import http.server
import json
import socket
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import clip, db, episodes, exactcaption, picture_rules, post as post_mod
from autoclip.types import ClipRecord
from conftest import make_campaign

SEED = 20261227

_REAL_CONNECT = socket.socket.connect
_REAL_CREATE_CONN = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


def _prop(n: int = 30):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


@contextlib.contextmanager
def _local_apple_server(monkeypatch, handler_fn):
    """Run a local loopback HTTP server standing in for https://itunes.apple.com."""

    def _is_loopback(host) -> bool:
        return str(host) in ("127.0.0.1", "localhost", "::1")

    def _guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else ""
        if _is_loopback(host):
            return _REAL_CONNECT(self, address)
        raise OSError(f"non-loopback network blocked: {address!r}")

    def _guarded_create_connection(address, *a, **k):
        host = address[0] if isinstance(address, tuple) and address else ""
        if _is_loopback(host):
            return _REAL_CREATE_CONN(address, *a, **k)
        raise OSError(f"non-loopback network blocked: {address!r}")

    def _guarded_getaddrinfo(host, *a, **k):
        if _is_loopback(host):
            return _REAL_GETADDRINFO(host, *a, **k)
        raise OSError(f"non-loopback DNS blocked: {host!r}")

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "create_connection", _guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urlsplit(self.path)
            qs = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}
            status, body = handler_fn(parsed.path, qs)
            raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(episodes, "_APPLE", f"http://127.0.0.1:{port}")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _yt_entry(vid: str, title: str, channel: str, duration: int | None, handle: str = "@licktherapper") -> dict:
    url = f"https://www.youtube.com/watch?v={vid}"
    return {
        "id": vid,
        "url": url,
        "webpage_url": url,
        "title": title,
        "channel": channel,
        "uploader": channel,
        "channel_url": f"https://www.youtube.com/{handle}",
        "uploader_url": f"https://www.youtube.com/{handle}",
        "uploader_id": handle,
        "duration": duration,
    }


def _apple_ep(show_id: int, show_name: str, track_id: int, title: str, ms: int | None, url: str) -> dict:
    row = {
        "wrapperType": "podcastEpisode",
        "kind": "podcast-episode",
        "collectionId": show_id,
        "collectionName": show_name,
        "artistName": show_name,
        "trackId": track_id,
        "trackName": title,
        "trackViewUrl": url,
        "episodeUrl": url,
    }
    if ms is not None:
        row["trackTimeMillis"] = ms
    return row


def _apple_handler(show_id: int, show_name: str, ep_rows: list[dict]):
    def _handle(path: str, qs: dict):
        if path == "/search":
            return 200, {
                "resultCount": 1,
                "results": [{
                    "wrapperType": "track",
                    "kind": "podcast",
                    "collectionId": show_id,
                    "collectionName": show_name,
                    "artistName": show_name,
                    "collectionViewUrl": f"https://podcasts.apple.com/us/podcast/show/id{show_id}",
                }],
            }
        if path == "/lookup":
            return 200, {
                "resultCount": 1 + len(ep_rows),
                "results": [
                    {
                        "wrapperType": "collection",
                        "kind": "podcast",
                        "collectionId": show_id,
                        "collectionName": show_name,
                        "artistName": show_name,
                        "collectionViewUrl": f"https://podcasts.apple.com/us/podcast/show/id{show_id}",
                    },
                    *ep_rows,
                ],
            }
        return 404, {"error": "not found"}

    return _handle


# ---------------------------------------------------------------------------
# PD3: picture_rules.read extracts caption_credit, show_name, episode_link
# ---------------------------------------------------------------------------

def test_pd3_rule_reading_extracts_credit_and_episode_link():
    brief = (
        "Credit the Lick The Rapper Podcast in your caption and link the full episode.\n"
        "Tag @imaniblair in every post on TikTok, Instagram and YouTube."
    )
    demands = picture_rules.read(brief, campaign_title="Lick The Rapper Podcast")
    assert demands.caption_credit.strip()
    assert demands.episode_link.strip()
    assert "lick the rapper" in demands.show_name.lower()


def test_pd3_rule_reading_empty_when_not_demanded_or_optional():
    for brief in (
        "Clip the funniest moments and tag @imaniblair.",
        "Linking the full episode is optional.",
        "Credit is not required in the caption.",
    ):
        demands = picture_rules.read(brief, campaign_title="Some Show")
        assert demands.episode_link == "", f"unexpected episode_link for {brief!r}: {demands}"
        assert demands.caption_credit == "", f"unexpected caption_credit for {brief!r}: {demands}"


# ---------------------------------------------------------------------------
# PD3: episodes.resolve via local Apple Podcasts HTTP server & saved YouTube metadata
# ---------------------------------------------------------------------------

def test_pd3_apple_right_episode_resolves_verified_url(monkeypatch):
    ep_url = "https://podcasts.apple.com/us/podcast/lick-the-rapper-podcast/id1700000001?i=1000666111"
    rows = [
        _apple_ep(
            1700000001, "Lick The Rapper Podcast", 1000666111,
            "Episode 42: Late Night Studio Confessions", 3600_000, ep_url,
        ),
        _apple_ep(
            1700000001, "Lick The Rapper Podcast", 1000666112,
            "Episode 41: Tour Bus Stories", 3400_000,
            "https://podcasts.apple.com/us/podcast/lick-the-rapper-podcast/id1700000001?i=1000666112",
        ),
    ]
    monkeypatch.setattr(episodes, "_youtube_metadata", lambda _target: [])
    camp = make_campaign(
        id="pd3-apple-ok",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://podcasts.apple.com/us/podcast/lick-the-rapper-podcast/id1700000001"],
    )
    with _local_apple_server(monkeypatch, _apple_handler(1700000001, "Lick The Rapper Podcast", rows)):
        got = episodes.resolve(
            "/tmp/Episode 42 Late Night Studio Confessions.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            source_duration=2400.0,
        )
    assert got == ep_url


def test_pd3_youtube_right_episode_resolves_verified_url(monkeypatch):
    yt_url = "https://www.youtube.com/watch?v=AbCdEf12345"
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry("AbCdEf12345", "Lick The Rapper Podcast Ep 42 - Late Night Studio Confessions",
                      "Lick The Rapper Podcast", 3900),
            _yt_entry("ZyXwVu98765", "Lick The Rapper Podcast Ep 41 - Tour Bus Stories",
                      "Lick The Rapper Podcast", 3500),
        ],
    )
    camp = make_campaign(
        id="pd3-yt-ok",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://www.youtube.com/@licktherapper"],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (200, {"resultCount": 0, "results": []})):
        got = episodes.resolve(
            "/tmp/Ep 42 Late Night Studio Confessions.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            channels=["https://www.youtube.com/@licktherapper"],
            source_duration=3000.0,
        )
    assert got == yt_url


def test_pd3_wrong_episode_similar_title_returns_empty(monkeypatch):
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry("SimEp000012", "Lick The Rapper Podcast Episode 12 - Dating Advice Part 1",
                      "Lick The Rapper Podcast", 3600),
        ],
    )
    camp = make_campaign(
        id="pd3-wrong-ep",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://www.youtube.com/@licktherapper"],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (200, {"resultCount": 0, "results": []})):
        got = episodes.resolve(
            "/tmp/Episode 21 Dating Advice Part 2.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            channels=["https://www.youtube.com/@licktherapper"],
            source_duration=3200.0,
        )
    assert got == ""


def test_pd3_two_ambiguous_matches_return_empty(monkeypatch):
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry("AmbMatch001", "Lick The Rapper Podcast Ep 19 - Studio Stories",
                      "Lick The Rapper Podcast", 3600),
            _yt_entry("AmbMatch002", "Lick The Rapper Podcast Ep 19 - Studio Stories",
                      "Lick The Rapper Podcast", 3650),
        ],
    )
    camp = make_campaign(
        id="pd3-ambig",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://www.youtube.com/@licktherapper"],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (200, {"resultCount": 0, "results": []})):
        got = episodes.resolve(
            "/tmp/Ep 19 Studio Stories.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            channels=["https://www.youtube.com/@licktherapper"],
            source_duration=3000.0,
        )
    assert got == ""


@pytest.mark.parametrize(
    "bad_title",
    [
        "Lick The Rapper Podcast Episode 42 Trailer",
        "Lick The Rapper Podcast Episode 42 Teaser",
        "Lick The Rapper Podcast Episode 42 Highlights",
        "Lick The Rapper Podcast Episode 42 Clips",
        "Lick The Rapper Podcast Episode 42 Short",
    ],
)
def test_pd3_trailer_or_clip_of_same_title_rejected(monkeypatch, bad_title: str):
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry("TrlVid12345", bad_title, "Lick The Rapper Podcast", 3600),
        ],
    )
    camp = make_campaign(
        id="pd3-trailer",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://www.youtube.com/@licktherapper"],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (200, {"resultCount": 0, "results": []})):
        got = episodes.resolve(
            "/tmp/Episode 42.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            channels=["https://www.youtube.com/@licktherapper"],
            source_duration=1800.0,
        )
    assert got == ""


def test_pd3_shorter_than_source_rejected(monkeypatch):
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry("ShortVid123", "Lick The Rapper Podcast Episode 42 - Late Night Studio Confessions",
                      "Lick The Rapper Podcast", 600),
        ],
    )
    camp = make_campaign(
        id="pd3-short",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://www.youtube.com/@licktherapper"],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (200, {"resultCount": 0, "results": []})):
        got = episodes.resolve(
            "/tmp/Episode 42 Late Night Studio Confessions.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            channels=["https://www.youtube.com/@licktherapper"],
            source_duration=3000.0,
        )
    assert got == ""


@pytest.mark.parametrize("bad_duration", [None, 0, -15])
def test_pd3_unknown_or_non_positive_length_rejected_returns_empty(monkeypatch, bad_duration):
    """PD3: the listing must report a positive duration; an entry with missing or non-positive length returns ''."""
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry(
                "UnkLen12345",
                "Lick The Rapper Podcast Episode 55 - Unfiltered Q&A",
                "Lick The Rapper Podcast",
                bad_duration,
            ),
        ],
    )
    camp = make_campaign(
        id="pd3-unklen",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://www.youtube.com/@licktherapper"],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (200, {"resultCount": 0, "results": []})):
        got = episodes.resolve(
            "/tmp/Episode 55 Unfiltered Q&A.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            channels=["https://www.youtube.com/@licktherapper"],
            source_duration=0.0,
        )
    assert got == "", f"PD3 breach: listing with duration={bad_duration!r} returned {got!r}"


def test_pd3_wrong_show_rejected(monkeypatch):
    rows = [
        _apple_ep(
            1999999999, "Completely Different Show", 9000001,
            "Episode 42: Late Night Studio Confessions", 3600_000,
            "https://podcasts.apple.com/us/podcast/completely-different-show/id1999999999?i=9000001",
        ),
    ]
    monkeypatch.setattr(
        episodes,
        "_youtube_metadata",
        lambda _target: [
            _yt_entry("WrongShow11", "Episode 42: Late Night Studio Confessions",
                      "Completely Different Show", 3600, handle="@completelydifferent"),
        ],
    )
    camp = make_campaign(
        id="pd3-wrong-show",
        title="Lick The Rapper Podcast",
        source_footage_urls=["https://podcasts.apple.com/us/podcast/completely-different-show/id1999999999"],
    )
    with _local_apple_server(
        monkeypatch, _apple_handler(1999999999, "Completely Different Show", rows)
    ):
        got = episodes.resolve(
            "/tmp/Episode 42 Late Night Studio Confessions.mp4",
            "",
            camp,
            "Lick The Rapper Podcast",
            source_duration=2400.0,
        )
    assert got == ""


@pytest.mark.parametrize("status,body", [(500, "internal error"), (404, "not found"), (200, "{bad json")])
def test_pd3_page_down_returns_empty_and_never_invents_url(monkeypatch, status: int, body: str):
    monkeypatch.setattr(episodes, "_youtube_metadata", lambda _target: [])
    camp = make_campaign(
        id="pd3-down",
        title="Lick The Rapper Podcast",
        source_footage_urls=[
            "https://www.youtube.com/@licktherapper",
            "https://podcasts.apple.com/us/podcast/lick-the-rapper-podcast/id1700000001",
        ],
    )
    with _local_apple_server(monkeypatch, lambda _p, _q: (status, body)):
        got = episodes.resolve(
            "/tmp/Episode 42 Late Night Studio Confessions.mp4",
            "https://www.youtube.com/@licktherapper",
            camp,
            "Lick The Rapper Podcast",
            source_duration=2400.0,
        )
    assert got == ""


# ---------------------------------------------------------------------------
# PD4: clip.build_caption placement, deduplication, and credit_problem
# ---------------------------------------------------------------------------

def test_pd4_build_caption_adds_credit_and_episode_url_before_mentions_and_hashtags():
    camp = make_campaign(
        id="pd4-cap",
        title="Lick The Rapper Podcast",
        brief_text=(
            "Credit the Lick The Rapper Podcast in your caption and link the full episode.\n"
            "Tag @imaniblair in every post on TikTok, Instagram and YouTube."
        ),
        required_mentions=["@imaniblair"],
        required_tags=["#podcast"],
    )
    ep_url = "https://www.youtube.com/watch?v=AbCdEf12345"
    res = clip.build_caption(
        camp,
        "He really walked out mid interview!",
        ["#comedy", "#rap", "#clips"],
        "instagram",
        episode_url=ep_url,
    )
    text = res["caption"]
    low = text.lower()
    pos_show = low.find("lick the rapper podcast")
    pos_url = text.find(ep_url)
    pos_mention = low.find("@imaniblair")
    # Campaign hashtags (not the AD1 #ad disclosure at index 0)
    pos_camp_hash = low.find("#podcast")

    assert pos_show != -1, f"show credit missing from caption: {text!r}"
    assert pos_url != -1, f"episode URL missing from caption: {text!r}"
    assert pos_mention != -1, f"mention missing from caption: {text!r}"
    assert pos_camp_hash != -1, f"campaign hashtag missing from caption: {text!r}"
    assert pos_show < pos_mention, f"show credit must come before mentions: {text!r}"
    assert pos_url < pos_mention, f"episode URL must come before mentions: {text!r}"
    assert pos_show < pos_camp_hash, f"show credit must come before hashtags: {text!r}"
    assert pos_url < pos_camp_hash, f"episode URL must come before hashtags: {text!r}"

    demands = picture_rules.read(camp.brief_text, camp.title)
    assert clip.credit_problem(demands, text, ep_url) is None


def test_pd4_build_caption_never_repeats_existing_credit_or_url():
    camp = make_campaign(
        id="pd4-dedupe",
        title="Lick The Rapper Podcast",
        brief_text="Credit the Lick The Rapper Podcast in your caption and link the full episode.",
        required_mentions=["@imaniblair"],
    )
    ep_url = "https://www.youtube.com/watch?v=AbCdEf12345"
    hook = f"Wildest line on Lick The Rapper Podcast {ep_url}"
    res = clip.build_caption(camp, hook, ["#podcast", "#comedy"], "youtube", episode_url=ep_url)
    text = res["caption"]
    # PD4: explicit "Credit: <show>" line stays even when the opening line names the show,
    # must not be duplicated into two Credit lines, and the episode URL must appear exactly once.
    assert "credit: lick the rapper podcast" in text.lower(), f"explicit Credit line missing: {text!r}"
    assert text.lower().count("credit:") == 1, f"duplicated Credit line: {text!r}"
    assert text.count(ep_url) == 1, f"duplicated episode URL: {text!r}"


def test_pd4_credit_problem_flags_missing_show_or_url():
    demands = picture_rules.read(
        "Credit the Lick The Rapper Podcast in your caption and link the full episode.",
        "Lick The Rapper Podcast",
    )
    ep_url = "https://www.youtube.com/watch?v=AbCdEf12345"

    assert clip.credit_problem(demands, "Funny clip @imaniblair #podcast", ep_url) is not None
    assert clip.credit_problem(demands, "Funny clip on Lick The Rapper Podcast @imaniblair", "") is not None
    assert clip.credit_problem(demands, "Funny clip on Lick The Rapper Podcast @imaniblair", ep_url) is not None
    assert clip.credit_problem(
        demands, f"Funny clip on Lick The Rapper Podcast {ep_url} @imaniblair", ep_url
    ) is None


# ---------------------------------------------------------------------------
# PD4: platform-handed text, rebuild for posting, old clips, exact captions, post hold
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("platform", ["tiktok", "instagram", "youtube"])
def test_pd4_paid_text_checks_rebuilt_platform_text_for_old_clips(platform: str):
    camp = make_campaign(
        id=f"pd4-paid-{platform}",
        title="Lick The Rapper Podcast",
        brief_text="Credit the Lick The Rapper Podcast in your caption and link the full episode.",
        required_mentions=["@imaniblair"],
    )
    ep_url = "https://www.youtube.com/watch?v=AbCdEf12345"
    res = clip.build_caption(
        camp,
        "She froze when he said that!",
        ["#podcast", "#comedy"],
        platform,
        episode_url=ep_url,
    )
    handed_cap, handed_title = post_mod.paid_text(
        platform, res["caption"], res["hashtags"], None, camp
    )
    assert "lick the rapper podcast" in handed_cap.lower()
    assert ep_url in handed_cap
    assert "@imaniblair" in handed_cap.lower()
    assert handed_title.strip()

    old_cap, _ = post_mod.paid_text(
        platform,
        "Old hook from before the change @imaniblair",
        ["#podcast"],
        None,
        camp,
    )
    demands = picture_rules.read(camp.brief_text, camp.title)
    assert clip.credit_problem(demands, old_cap, "") is not None
    assert "http://" not in old_cap and "https://" not in old_cap


def test_pd4_post_holds_old_clip_missing_episode_link_and_never_touches_browser(
    make_env, tmp_path: Path, browser
):
    env = make_env([{"id": "ig-1", "platform": "instagram", "niche": "podcasts"}])
    camp = make_campaign(
        id="pd4-hold-old",
        title="Lick The Rapper Podcast",
        brief_text=(
            "Credit the Lick The Rapper Podcast in your caption and link the full episode.\n"
            "Tag @imaniblair in every post."
        ),
        required_mentions=["@imaniblair"],
    )
    db.save_campaign(env.conn, camp, status="active")
    mp4 = tmp_path / "old_clip.mp4"
    mp4.write_bytes(b"fake-mp4-bytes")
    rec = ClipRecord(
        id="clip-old-001",
        campaign_id=camp.id,
        source_sha256="c" * 64,
        path=str(mp4),
        duration_s=25.0,
        score=88.0,
        best_platform="instagram",
        caption_text="Clip from before PD4 without credit or link @imaniblair",
        hashtags=["#podcast", "#comedy"],
        title="Clip from before PD4",
    )
    db.save_clip(env.conn, rec, status="ready")

    key = "pd4-old-key-1"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) "
        "VALUES (?, ?, ?, ?, 'pending')",
        (rec.id, "ig-1", "instagram", key),
    )
    env.conn.commit()

    result = post_mod.post(
        env.cfg,
        "instagram",
        "ig-1",
        mp4,
        rec.caption_text,
        rec.hashtags,
        None,
        key,
    )
    assert result.status != "published", f"old clip missing episode link was published: {result}"
    assert (result.error or "").strip(), f"expected plain hold reason, got: {result}"
    assert not browser.calls, f"browser must never be touched when PD4 holds a clip: {browser.calls}"


def test_pd4_exact_caption_missing_credit_or_url_refused_or_held(make_env, tmp_path: Path, browser):
    env = make_env([{"id": "yt-1", "platform": "youtube", "niche": "podcasts"}])
    camp = make_campaign(
        id="pd4-exact",
        title="Lick The Rapper Podcast",
        brief_text="Credit the Lick The Rapper Podcast in your caption and link the full episode.",
        required_mentions=["@imaniblair"],
    )
    db.save_campaign(env.conn, camp, status="active")
    mp4 = tmp_path / "exact_clip.mp4"
    mp4.write_bytes(b"fake-mp4-bytes")
    rec = ClipRecord(
        id="clip-exact-001",
        campaign_id=camp.id,
        source_sha256="d" * 64,
        path=str(mp4),
        duration_s=24.0,
        score=86.0,
        best_platform="youtube",
        caption_text="Custom clip @imaniblair #podcast",
        hashtags=["#podcast"],
        title="Custom clip",
    )
    db.save_clip(env.conn, rec, status="ready")

    rejected_at_set = False
    try:
        exactcaption.set(env.conn, rec.id, "Custom text without show or link @imaniblair #podcast", "Custom title")
    except ValueError as exc:
        rejected_at_set = True
        assert str(exc).strip()

    if not rejected_at_set:
        key = "pd4-exact-key-1"
        env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) "
            "VALUES (?, ?, ?, ?, 'pending')",
            (rec.id, "yt-1", "youtube", key),
        )
        env.conn.commit()
        result = post_mod.post(
            env.cfg,
            "youtube",
            "yt-1",
            mp4,
            rec.caption_text,
            rec.hashtags,
            None,
            key,
        )
        assert result.status != "published"
        assert (result.error or "").strip()
        assert not browser.calls


#

def test_pd4_clip_run_holds_clip_when_demanded_episode_link_unverified(make_env, tmp_path: Path, monkeypatch):
    from autoclip.types import Source

    env = make_env()
    camp = make_campaign(
        id="pd4-run-unverified",
        title="Lick The Rapper Podcast",
        brief_text=(
            "Credit the Lick The Rapper Podcast in your caption and link the full episode.\n"
            "Tag @imaniblair in every post."
        ),
        required_mentions=["@imaniblair"],
    )
    db.save_campaign(env.conn, camp, status="active")
    src_mp4 = tmp_path / "src_ep.mp4"
    src_mp4.write_bytes(b"fake-source-video")
    source = Source(campaign_id=camp.id, path=str(src_mp4), sha256="e" * 64)
    db.save_source(env.conn, source)

    job_dir = env.cfg.home / "jobs" / "pd4-job-001"
    job_dir.mkdir(parents=True, exist_ok=True)
    clip_mp4 = job_dir / "clip_1.mp4"
    clip_mp4.write_bytes(b"fake-rendered-clip")
    (job_dir / "render.json").write_text(json.dumps({
        "job_id": "pd4-job-001",
        "captions_burned": True,
        "outputs": [{
            "clip": 0,
            "clip_index": 0,
            "job_id": "pd4-job-001",
            "path": str(clip_mp4),
            "segments": [{"start": 10.0, "end": 34.0}],
            "duration": 24.0,
            "score": 8.8,
            "mode": "spoken",
            "captions_burned": True,
            "caption_preset": "viral_gold",
            "card_style": "headline",
            "hook_overlay": {"text": "He walked out live on air", "archetype": "bold_claim"},
            "originality": ["captions", "headline"],
            "cap_dialogue_count": 6,
            "qc": {"ok": True},
        }],
    }), encoding="utf-8")
    (job_dir / "score.json").write_text(json.dumps({
        "job_id": "pd4-job-001",
        "clips": [{
            "clip": 0,
            "score": 8.8,
            "best_platform": "instagram",
            "summary": "He walked out live on air.",
            "quote": "He walked out live on air.",
            "mode": "spoken",
            "hashtags": ["#podcast", "#comedy"],
        }],
    }), encoding="utf-8")

    monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {"job_id": "pd4-job-001"}))
    monkeypatch.setattr(clip, "_compute_phash", lambda _p: "1" * 16, raising=False)
    monkeypatch.setattr(clip, "_probe_duration", lambda _p: 24.0, raising=False)
    monkeypatch.setattr(episodes, "resolve", lambda *a, **k: "")

    ready = clip.run(env.conn, env.cfg, source, camp)
    assert ready == [], f"PD4 breach: clip returned as ready despite unverified demanded episode link: {ready}"
    rows = env.conn.execute(
        "SELECT id, status, json FROM clips WHERE campaign_id = ?",
        (camp.id,),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "excluded"
    data = json.loads(rows[0]["json"])
    reason = data.get("exclude_reason") or db.kv_get(env.conn, f"exclude_reason:{rows[0]['id']}") or ""
    assert str(reason).strip(), f"excluded PD4 clip missing plain reason: {data!r}"


# ---------------------------------------------------------------------------
# Property / model test (fixed seed): independent PD3/PD4 model
# ---------------------------------------------------------------------------

@seed(SEED)
@_prop(30)
@given(
    ep_num=st.integers(min_value=1, max_value=200),
    n_matching=st.integers(min_value=0, max_value=2),
    is_trailer=st.booleans(),
    wrong_show=st.booleans(),
    shorter=st.booleans(),
    src_dur=st.floats(min_value=1200.0, max_value=4000.0),
)
def test_pd3_property_episode_resolve_matches_independent_model(
    ep_num: int,
    n_matching: int,
    is_trailer: bool,
    wrong_show: bool,
    shorter: bool,
    src_dur: float,
):
    show = "Founder Truths Podcast"
    other_show = "Random Sports Radio"
    cand_show = other_show if wrong_show else show
    cand_handle = "@randomsports" if wrong_show else "@foundertruths"
    suffix = " Trailer" if is_trailer else " - Deep Dive"
    cand_dur = int(src_dur * 0.4) if shorter else int(src_dur + 300)

    yt_rows = []
    for idx in range(n_matching):
        vid = f"Ep{ep_num:03d}Id{idx:04d}"[:11].ljust(11, "x")
        yt_rows.append(
            _yt_entry(vid, f"{cand_show} Episode {ep_num}{suffix}", cand_show, cand_dur, handle=cand_handle)
        )
    other_ep = ep_num + 37
    yt_rows.append(
        _yt_entry("Distract999", f"{show} Episode {other_ep} - Unrelated Topic",
                  show, int(src_dur + 500), handle="@foundertruths")
    )

    orig_yt = episodes._youtube_metadata
    orig_apple = episodes._apple_rows
    episodes._youtube_metadata = lambda _t: yt_rows
    episodes._apple_rows = lambda _r, **_p: []
    try:
        camp = make_campaign(
            id="pd3-prop",
            title=show,
            source_footage_urls=["https://www.youtube.com/@foundertruths"],
        )
        got = episodes.resolve(
            f"/tmp/Episode {ep_num} Deep Dive.mp4",
            "",
            camp,
            show,
            channels=["https://www.youtube.com/@foundertruths"],
            source_duration=src_dur,
        )
    finally:
        episodes._youtube_metadata = orig_yt
        episodes._apple_rows = orig_apple

    valid_urls = {r["webpage_url"] for r in yt_rows}
    if got:
        assert got in valid_urls

    should_match = (n_matching == 1) and (not is_trailer) and (not wrong_show) and (not shorter)
    if should_match:
        assert got == yt_rows[0]["webpage_url"], (
            f"expected unique match for ep={ep_num}, got {got!r}"
        )
    else:
        assert got == "", (
            f"expected empty for n={n_matching} trailer={is_trailer} "
            f"wrong_show={wrong_show} shorter={shorter}, got {got!r}"
        )
