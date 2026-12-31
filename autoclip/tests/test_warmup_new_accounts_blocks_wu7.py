"""Spec-driven tests for warm-up rule WU7 (autoclip/docs/INVARIANTS.md).

Written strictly from rule WU7, public signatures/docstrings, and neighbouring tests.
Tests blank empty page, login wall, CAPTCHA, HTTP 403, and HTTP 429 across real headless Chrome
upload flows (post.post + loop.post_stage) and logged-out public checks (warmup.check_blocks):
all stop at once with no retry, nothing marked as posted, account paused for block_hours, and
one plain owner-facing sentence written to logs/needs-you.md.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import time
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import yaml
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from conftest import install_accepting_campaign_status
from loopclock import FakeClock
from realbrowser import patched_browser

UTC = timezone.utc
START = date(2026, 12, 22)
SEED = 20261228
PLATFORMS = ("youtube", "tiktok", "instagram")
POLICY = (
    "https://example.com/clipping-policy",
    "You may cut clips from our videos and post them on your own channel.",
)


@pytest.fixture(autouse=True)
def guards():
    """Allow local headless Chromium driver sockets/subprocesses; every browser context aborts external URLs."""
    return None


def video_url(tag: str) -> str:
    vid = (re.sub(r"[^A-Za-z0-9_-]", "", tag) + "00000000000")[:11]
    return f"https://www.youtube.com/watch?v={vid}"


def _fast_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    from autoclip.post import browser as B

    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)


def _acct(aid: str, platform: str, *, handle: str | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": aid,
        "platform": platform,
        "handle": handle or f"{aid}_handle",
        "niche": "podcasts",
        "created_at": "2026-12-20",
        "schedule_start": START.isoformat(),
        "active_hours": "00:00-23:59",
        "daily_cap": 4,
        "min_gap_minutes": 180,
        "active": True,
    }
    if platform == "youtube":
        d["channel_id"] = "UC" + (re.sub(r"\W", "", aid) + "0" * 22)[:22]
    return d


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    accounts: list[dict[str, Any]],
    *,
    block_hours: float = 48.0,
    now: datetime = datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
):
    home = tmp_path / "autoclip_home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(exist_ok=True)
    pub_home = tmp_path / "pub_home"
    pub_home.mkdir(exist_ok=True)
    pub_repo = tmp_path / "pub_repo"
    pub_repo.mkdir(exist_ok=True)

    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pub_home))
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(pub_repo))

    (home / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "settings": {
                    "timezone": "UTC",
                    "min_gap_between_posts_min": 15,
                    "block_hours": block_hours,
                    "publikclip_repo": str(pub_repo),
                },
                "accounts": accounts,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    clock = FakeClock(now).install(monkeypatch)
    install_accepting_campaign_status(monkeypatch)

    class _FakeYDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {"channel": "Creator", "uploader": "Creator", "webpage_url": url}

    fake_yt_dlp = types.ModuleType("yt_dlp")
    fake_yt_dlp.YoutubeDL = _FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_yt_dlp)

    from autoclip import config, db, loop, post, warmup
    from autoclip.post import browser as B, pacing

    cfg = config.load(home)
    conn = db.connect(cfg)
    return types.SimpleNamespace(
        home=home,
        cfg=cfg,
        conn=conn,
        clock=clock,
        db=db,
        loop=loop,
        post=post,
        warmup=warmup,
        browser=B,
        pacing=pacing,
    )


def _seed_warmup(env, tmp_path: Path, cid: str, account_id: str, platform: str) -> tuple[str, Path]:
    from autoclip.types import ClipRecord, Source

    src_url = video_url(f"wu7{cid}")
    sources_path = env.home / "warmup_sources.yaml"
    existing = yaml.safe_load(sources_path.read_text(encoding="utf-8")) if sources_path.exists() else []
    if not isinstance(existing, list):
        existing = []
    existing.append(
        {
            "person": "Ada Lovelace",
            "accounts": [account_id],
            "url": src_url,
            "start": 10.0,
            "end": 40.0,
            "permission_url": POLICY[0],
            "permission_quote": POLICY[1],
            "why": "famous moment",
            "commercial_music": False,
        }
    )
    sources_path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")

    clip_path = tmp_path / f"{cid}.mp4"
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode() * 128)
    env.db.save_source(env.conn, Source("", str(clip_path) + ".src", f"sha-{cid}"))
    env.db.save_clip(
        env.conn,
        ClipRecord(
            id=cid,
            campaign_id="",
            source_sha256=f"sha-{cid}",
            path=str(clip_path),
            duration_s=30.0,
            score=85.0,
            best_platform=platform,
            originality=["context_card"],
            caption_preset="bold",
            card_style="a",
            phash="",
            caption_text=f"Warmup clip {cid}",
            title=f"Warmup {cid}",
            hashtags=["#story"],
            segments=[{"start": 10.0, "end": 40.0}],
        ),
    )
    env.conn.execute(
        "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, "
        "permission_url, permission_quote, why, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            cid,
            account_id,
            f"item-{cid}",
            "Ada Lovelace",
            src_url,
            json.dumps([[10.0, 40.0]]),
            POLICY[0],
            POLICY[1],
            "famous moment",
            env.clock.now().isoformat(),
        ),
    )
    env.conn.commit()
    return cid, clip_path


def _needs_you_lines(home: Path) -> list[str]:
    p = home / "logs" / "needs-you.md"
    if not p.exists():
        return []
    return [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("- ")]


class RefusalSite:
    """Local route-intercepted site serving blank page, login wall, CAPTCHA, HTTP 403, or HTTP 429."""

    HOST_BY_PLATFORM = {
        "tiktok": "www.tiktok.com",
        "instagram": "www.instagram.com",
        "youtube": "studio.youtube.com",
    }

    def __init__(self, platform: str, kind: str) -> None:
        self.platform = platform
        self.kind = kind  # blank_page | login_wall | captcha | http_403 | http_429
        self.host = self.HOST_BY_PLATFORM[platform]
        self.page_requests: list[str] = []
        self.touched: list[str] = []

    def install(self, ctx) -> None:
        ctx.set_default_timeout(4000)
        if self.platform == "instagram":
            ctx.add_cookies([{"name": "ds_user_id", "value": "5151", "url": f"https://{self.host}/"}])
        ctx.route("**/*", self._route)

    def _response(self, path: str) -> tuple[int, str, dict[str, str]]:
        if self.kind == "blank_page":
            return 200, "<!doctype html><html><head><title></title></head><body></body></html>", {}
        if self.kind == "http_403":
            return (
                403,
                "<!doctype html><html><head><title>403 Forbidden</title></head>"
                "<body><h1>403 Forbidden</h1><p>Access denied.</p></body></html>",
                {},
            )
        if self.kind == "http_429":
            return (
                429,
                "<!doctype html><html><head><title>429 Too Many Requests</title></head>"
                "<body><h1>429 Too Many Requests</h1><p>Too many requests. Please slow down.</p></body></html>",
                {},
            )
        if self.kind == "login_wall":
            if self.platform == "instagram":
                return (
                    200,
                    '<!doctype html><html><head><title>Log in - Instagram</title></head><body>'
                    '<form id="login_form"><input name="username" oninput="fetch(\'/__t/touched\')">'
                    '<input name="password" type="password">'
                    '<button type="submit" onclick="fetch(\'/__t/touched\')">Log in</button></form>'
                    '</body></html>',
                    {},
                )
            if self.platform == "tiktok":
                return (
                    200,
                    '<!doctype html><html><head><title>Log in | TikTok</title></head><body>'
                    '<div id="login-modal" role="dialog"><h2>Log in to TikTok</h2>'
                    '<input name="username" oninput="fetch(\'/__t/touched\')">'
                    '<button type="button" onclick="fetch(\'/__t/touched\')">Log in</button></div>'
                    '</body></html>',
                    {},
                )
            return (
                200,
                '<!doctype html><html><head><title>Sign in - Google Accounts</title></head><body>'
                '<h1>Sign in</h1><form><input type="email" name="identifier" oninput="fetch(\'/__t/touched\')">'
                '<button type="button" onclick="fetch(\'/__t/touched\')">Next</button></form>'
                '</body></html>',
                {},
            )
        # captcha
        return (
            200,
            '<!doctype html><html><head><title>Verify to continue</title></head><body>'
            '<div class="captcha-verify-container" role="dialog" aria-modal="true">'
            '<h2>Verify you are human</h2><p>Drag the slider to complete the puzzle CAPTCHA.</p>'
            '<button type="button" onclick="fetch(\'/__t/touched\')">Verify</button></div>'
            '</body></html>',
            {},
        )

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.path.startswith("/__t/"):
            self.touched.append(u.path)
            route.fulfill(status=204, body="")
            return
        if u.hostname not in (self.host, "accounts.google.com", "www.youtube.com"):
            route.abort()
            return
        if route.request.resource_type == "document":
            self.page_requests.append(route.request.url)
            status, body, headers = self._response(u.path)
            route.fulfill(status=status, content_type="text/html; charset=utf-8", body=body, headers=headers)
            return
        route.fulfill(status=204, body="")


# ==============================================================================
# WU7: Blank page, login wall, CAPTCHA, HTTP 403, HTTP 429 in real browser upload
# ==============================================================================


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("kind", ["blank_page", "login_wall", "captcha", "http_403", "http_429"])
def test_wu7_real_browser_refusals_stop_at_once_no_retry_nothing_posted(tmp_path, monkeypatch, platform, kind):
    """WU7: On blank page, login wall, CAPTCHA, HTTP 403, and HTTP 429, posting stops at once with NO retry,
    nothing is marked as posted (published/unknown), the account is stopped for block_hours, and one plain
    sentence is written to logs/needs-you.md."""
    _fast_browser(monkeypatch)
    aid = f"{platform[:2]}_{kind}"
    env = _make_env(tmp_path, monkeypatch, [_acct(aid, platform)], block_hours=48.0)
    try:
        cid, _path = _seed_warmup(env, tmp_path, f"wu7_{platform}_{kind}", aid, platform)
        site = RefusalSite(platform, kind)

        with patched_browser(monkeypatch, site):
            env.loop.post_stage(env.conn, env.cfg)

        # 1. Zero interaction with login/CAPTCHA controls
        assert site.touched == [], f"WU7 violated ({platform}/{kind}): interacted with refusal page controls"

        # 2. Stopped at once with NO retry (at most 1 document load; next tick does NOT attempt again)
        first_loads = len(site.page_requests)
        assert first_loads == 1, f"WU7 violated ({platform}/{kind}): expected 1 load (no retry), got {first_loads}: {site.page_requests}"

        # 3. Nothing marked as posted (no published/unknown/lost row in posts; clip not marked posted)
        posted = env.conn.execute(
            "SELECT status FROM posts WHERE clip_id=? AND status IN ('published', 'unknown', 'lost')",
            (cid,),
        ).fetchall()
        assert posted == [], f"WU7 violated ({platform}/{kind}): post was marked posted: {[dict(r) for r in posted]}"
        clip_status = env.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]
        assert clip_status != "posted", f"WU7 violated ({platform}/{kind}): clip marked posted"

        # 4. Account stopped in account_events for block_hours and next tick waits with 0 new loads
        blocked_until, _half = env.pacing.block_state(env.conn, env.cfg, aid)
        assert blocked_until is not None, f"WU7 violated ({platform}/{kind}): account was not stopped in account_events"
        expected_until = env.pacing.now_naive(env.cfg) + timedelta(hours=48.0)
        assert abs((blocked_until - expected_until).total_seconds()) < 120.0, (
            f"WU7 ({platform}/{kind}): expected ~48h stop until {expected_until}, got {blocked_until}"
        )

        # Next tick 1 hour later must NOT retry while blocked
        env.clock.advance(timedelta(hours=1))
        with patched_browser(monkeypatch, site):
            env.loop.post_stage(env.conn, env.cfg)
        assert len(site.page_requests) == first_loads, f"WU7 violated ({platform}/{kind}): retried while account blocked"

        # 5. One plain owner-facing sentence written to logs/needs-you.md
        lines = _needs_you_lines(env.home)
        acct_lines = [ln for ln in lines if aid in ln or platform in ln.lower()]
        assert acct_lines, f"WU7 violated ({platform}/{kind}): no plain owner notice in needs-you.md (lines={lines})"
        for ln in acct_lines:
            assert "Traceback" not in ln
    finally:
        env.conn.close()


@pytest.mark.parametrize(
    "kind,status_code,body",
    [
        ("http_403", 403, "403 Forbidden"),
        ("http_429", 429, "429 Too Many Requests"),
        ("bot_check", 200, "<html><body>Sign in to confirm you're not a bot</body></html>"),
        ("captcha", 200, "<html><body>Complete the CAPTCHA verification to continue</body></html>"),
        ("empty_body", 200, ""),
    ],
)
@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu7_check_blocks_refusals_stop_platform_for_pass_no_false_copyright_and_notify_once_per_day(
    tmp_path, monkeypatch, platform, kind, status_code, body
):
    """WU7: Logged-out warmup.check_blocks hitting 403, 429, bot check, CAPTCHA, or blank/unreadable body
    stops checking that platform for the pass, does NOT misclassify the post as copyright-blocked, and
    tells the owner once per day in one plain sentence."""
    aid = f"{platform[:2]}_chk"
    env = _make_env(tmp_path, monkeypatch, [_acct(aid, platform)])
    try:
        # Insert 2 recent published warm-up posts on this platform
        post_urls = []
        for idx in (1, 2):
            cid, _p = _seed_warmup(env, tmp_path, f"cb_{idx}", aid, platform)
            if platform == "youtube":
                url = f"https://www.youtube.com/shorts/ytcb000000{idx}"
            elif platform == "tiktok":
                url = f"https://www.tiktok.com/@{aid}_handle/video/741100000000000000{idx}"
            else:
                url = f"https://www.instagram.com/reel/igcb000000{idx}/"
            post_urls.append(url)
            env.conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, "
                "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?, 'published', ?, 1, 1, ?)",
                (cid, aid, platform, f"{cid}:{aid}", url, (env.clock.now() - timedelta(days=1)).isoformat()),
            )
        env.conn.commit()

        asked: list[str] = []

        def _handle(_transport, request):
            asked.append(str(request.url))
            return httpx.Response(status_code, text=body, request=request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _handle)

        # First pass
        env.warmup.check_blocks(env.conn, env.cfg, env.clock.now())
        first_pass_count = len(asked)
        assert first_pass_count >= 1
        # Second post on this platform must NOT be fetched after first post hit refusal
        second_token = f"0000002"
        assert not any(second_token in u for u in asked), (
            f"WU7 violated ({platform}/{kind}): kept checking second post on refused platform: {asked}"
        )

        # Must NOT misclassify as copyright-blocked (warm-ups on account must stay NOT stopped!)
        acct = env.cfg.accounts[0]
        assert env.warmup.not_due(env.conn, env.cfg, acct, env.clock.now()) is None, (
            f"WU7 violated ({platform}/{kind}): refusal misclassified as copyright block and stopped warm-ups"
        )

        # Owner notified in one plain sentence
        lines_after_1 = _needs_you_lines(env.home)
        assert len(lines_after_1) == 1, f"WU7 ({platform}/{kind}): expected 1 owner notice, got {lines_after_1}"
        assert "Traceback" not in lines_after_1[0]

        # Second pass later the SAME local day -> still deduplicated to 1 notice
        env.clock.advance(timedelta(hours=2))
        env.warmup.check_blocks(env.conn, env.cfg, env.clock.now())
        lines_after_2 = _needs_you_lines(env.home)
        assert len(lines_after_2) == 1, f"WU7 ({platform}/{kind}): duplicated notice same day: {lines_after_2}"
    finally:
        env.conn.close()


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("kind", ["login", "captcha", "empty_page", "http_403", "http_429", "challenge"])
def test_wu7_plain_block_sentence_is_nonempty_single_plain_sentence(platform, kind):
    """WU7: post.browser.plain_block_sentence returns a single plain owner-facing sentence."""
    from autoclip.post import browser as B

    s = B.plain_block_sentence(platform, kind, "")
    assert isinstance(s, str) and len(s.strip()) >= 12
    assert "\n" not in s.strip()
    assert "Traceback" not in s and "{" not in s


@seed(SEED)
@settings(
    max_examples=20,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(PLATFORMS),
    refusal=st.sampled_from(["http_403", "http_429", "bot_check", "captcha", "empty_body"]),
    num_posts=st.integers(min_value=2, max_value=4),
    passes_same_day=st.integers(min_value=1, max_value=3),
)
def test_wu7_property_refusals_stop_platform_pass_without_retry_or_false_block(
    monkeypatch, platform, refusal, num_posts, passes_same_day
):
    """WU7 property: across any platform, refusal type, queued post count, and repeated passes on the same day:
    1) check_blocks stops after the first refused post on that platform without checking remaining posts;
    2) warm-ups on the account are never stopped as copyright-blocked;
    3) owner receives at most 1 plain-sentence notice per local day."""
    resp_map = {
        "http_403": (403, "403 Forbidden"),
        "http_429": (429, "429 Too Many Requests"),
        "bot_check": (200, "<html><body>Sign in to confirm you're not a bot</body></html>"),
        "captcha": (200, "<html><body>Please solve this CAPTCHA</body></html>"),
        "empty_body": (200, ""),
    }
    code, body = resp_map[refusal]

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        aid = "wu7_p"
        env = _make_env(td_path, monkeypatch, [_acct(aid, platform)])
        try:
            tokens = []
            for idx in range(1, num_posts + 1):
                cid, _p = _seed_warmup(env, td_path, f"p{idx}", aid, platform)
                tok = f"wu7tok{idx:04d}"
                tokens.append(tok)
                if platform == "youtube":
                    url = f"https://www.youtube.com/shorts/{tok}x"
                elif platform == "tiktok":
                    url = f"https://www.tiktok.com/@{aid}_handle/video/741100000{idx:010d}"
                    tokens[-1] = f"741100000{idx:010d}"
                else:
                    url = f"https://www.instagram.com/reel/{tok}/"
                env.conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, "
                    "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?, 'published', ?, 1, 1, ?)",
                    (cid, aid, platform, f"{cid}:{aid}", url, (env.clock.now() - timedelta(days=1)).isoformat()),
                )
            env.conn.commit()

            asked: list[str] = []

            def _handle(_transport, request):
                asked.append(str(request.url))
                return httpx.Response(code, text=body, request=request)

            monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _handle)

            for _p in range(passes_same_day):
                asked.clear()
                env.warmup.check_blocks(env.conn, env.cfg, env.clock.now())
                # Never fetches more than 1 distinct post token per pass when refused
                distinct_seen = {tok for tok in tokens if any(tok in u for u in asked)}
                assert len(distinct_seen) <= 1, f"fetched multiple posts despite refusal: {distinct_seen}"
                env.clock.advance(timedelta(minutes=30))

            # Never falsely marked copyright-blocked
            assert env.warmup.not_due(env.conn, env.cfg, env.cfg.accounts[0], env.clock.now()) is None
            # At most 1 owner notice on the same local day (and at least 1)
            lines = _needs_you_lines(env.home)
            assert len(lines) == 1, f"expected 1 notice for {passes_same_day} passes same day, got {lines}"
        finally:
            env.conn.close()
