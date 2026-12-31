"""Posting safety rules PS3 (atomic claim, non-blocking candidates, post-click error naming,
render_sha256, post.post row protection) and PS8 (app post-now result contract).

Written strictly from docs/INVARIANTS.md ("Posting safety", PS3 and PS8) and public contracts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, config, db, loop, post
from autoclip.post import browser, instagram, tiktok, youtube
from autoclip.types import ClipRecord
from conftest import install_accepting_campaign_status, iso, make_campaign
from loopclock import FakeClock
from loopkit import neutralize_stages

UTC = timezone.utc
START = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
CH_YT1 = "UC" + "c" * 22
_ENV_COUNTER = 0


def _accounts() -> list[dict[str, Any]]:
    created = iso(START - timedelta(days=15))
    return [
        {
            "id": "ig1",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@ig_one",
            "profile_dir": "profiles/ig1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "ig2",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@ig_two",
            "profile_dir": "profiles/ig2",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "yt1",
            "platform": "youtube",
            "niche": "podcasts",
            "handle": "@yt_one",
            "channel_id": CH_YT1,
            "profile_dir": "profiles/yt1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
    ]


class ControlledUploader:
    """Outermost fake upload driver with hooks for crash-after-click, delays, and failures."""

    def __init__(self, platform_of: Callable[[str], str]):
        self.platform_of = platform_of
        self.clicks: list[dict[str, Any]] = []
        self.behavior: Callable[[dict[str, Any], Callable[[], None]], browser.Outcome] | None = None
        self._seq = 0
        self._lock = threading.Lock()

    def _run(self, page: Any, platform: str, video: Path, mark_unknown: Callable[[], None]) -> browser.Outcome:
        info = {"account": page.account, "platform": platform, "video": Path(video)}
        if self.behavior is not None:
            return self.behavior(info, mark_unknown)
        mark_unknown()
        with self._lock:
            self._seq += 1
            code = f"CLM{self._seq:04d}ABC"
            self.clicks.append({**info, "code": code})
        url = (
            f"https://www.instagram.com/reel/{code}/"
            if platform == "instagram"
            else f"https://www.youtube.com/shorts/{code}"
        )
        return browser.Outcome(post_id=code, post_url=url, notes=[])

    def install(self, monkeypatch) -> "ControlledUploader":
        @contextlib.contextmanager
        def open_profile(profile_dir, **_k):
            acc = Path(profile_dir).name
            page = SimpleNamespace(
                account=acc,
                platform=self.platform_of(acc),
                url="",
                goto=lambda *a, **k: None,
                wait_for_timeout=lambda *_a: None,
            )
            yield SimpleNamespace(), page

        monkeypatch.setattr(browser, "open_profile", open_profile)
        monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
        monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
        monkeypatch.setattr(
            instagram,
            "upload_reel",
            lambda ctx, page, *, video, mark_unknown, **k: self._run(page, "instagram", video, mark_unknown),
        )
        monkeypatch.setattr(
            youtube,
            "upload_short",
            lambda ctx, page, *, video, mark_unknown, **k: self._run(page, "youtube", video, mark_unknown),
        )
        monkeypatch.setattr(
            tiktok,
            "upload_video",
            lambda ctx, page, *, video_path, mark_unknown=None, **k: self._run(
                page, "tiktok", Path(video_path), mark_unknown or (lambda: None)
            ),
        )
        monkeypatch.setattr(post, "public_check", lambda *a, **k: True)
        monkeypatch.setattr(post, "public_check_detail", lambda *a, **k: (True, "ok"))
        return self


def _build_env(make_env, monkeypatch, *, start: datetime = START):
    global _ENV_COUNTER
    _ENV_COUNTER += 1
    clock = FakeClock(start)
    clock.install(monkeypatch)
    e = make_env(accounts=[], home_name=f"ps3-{_ENV_COUNTER}")
    raw = _accounts()
    for a in raw:
        d = e.home / a["profile_dir"] / "Default"
        d.mkdir(parents=True, exist_ok=True)
        (d / "Preferences").write_text("{}", encoding="utf-8")
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": raw}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)
    e.conn.close()
    e.conn = db.connect(e.cfg)

    camp = make_campaign(
        id="cr-ps3",
        title="Claim Safety Campaign",
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0, "tiktok": 3.0},
        ends_at="2030-06-30T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(e.conn, camp, status="joined")
    install_accepting_campaign_status(monkeypatch)
    neutralize_stages(monkeypatch)

    plat_map = {a["id"]: a["platform"] for a in raw}
    uploader = ControlledUploader(lambda aid: plat_map.get(aid, "instagram")).install(monkeypatch)
    return e, clock, uploader


_WORDS = (
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
    "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa",
    "quebec", "romeo", "sierra", "tango", "uniform", "victor", "whiskey", "xray",
)


def _distinct_phrase(cid: str) -> str:
    h = hashlib.sha256(cid.encode("utf-8")).digest()
    chosen = [_WORDS[b % len(_WORDS)] for b in h[:5]]
    return " ".join(chosen).capitalize() + " episode"


def _seed_clip(
    e,
    cid: str,
    *,
    platform: str = "instagram",
    campaign_id: str = "cr-ps3",
    status: str = "ready",
    score: float = 85.0,
) -> tuple[Path, str]:
    clip_path = e.home / "clips" / campaign_id / f"{cid}.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode("utf-8") * 40)
    digest = hashlib.sha256(clip_path.read_bytes()).hexdigest()
    clip_path.with_suffix(".evidence.json").write_text(
        json.dumps({
            "clip_sha256": digest,
            "layers": [{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Info", "adds_info": True}],
        }),
        encoding="utf-8",
    )
    rec = ClipRecord(
        id=cid,
        campaign_id=campaign_id,
        source_sha256=f"src-{cid}",
        path=str(clip_path),
        duration_s=24.0,
        score=score,
        best_platform=platform,
        originality=["card"],
        caption_preset="clean",
        card_style="dark",
        phash=digest[:16],
        caption_text=f"{_distinct_phrase(cid)} #ad",
        hashtags=["#ad", "#podcast"],
        title=_distinct_phrase(cid),
    )
    db.save_clip(e.conn, rec, status=status)
    return clip_path, digest


def _db_snapshot(conn) -> dict[str, list[tuple]]:
    return {
        "clips": [tuple(r) for r in conn.execute("SELECT id, status, path FROM clips ORDER BY id").fetchall()],
        "posts": [tuple(r) for r in conn.execute(
            "SELECT clip_id, account_id, platform, idempotency_key, status, post_url, posted_at, error "
            "FROM posts ORDER BY id"
        ).fetchall()],
        "kv": [tuple(r) for r in conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()],
    }


def _assert_ps8_shape(payload: dict[str, Any]) -> None:
    for k in ("ok", "outcome", "url", "reason"):
        assert k in payload, f"PS8: missing required key {k!r} in {payload!r}"
    assert payload["outcome"] in {"posted", "not_posted", "unknown"}, payload
    if payload["ok"] is False:
        assert "code" in payload and payload["code"], f"PS8: failure missing code: {payload!r}"
        assert "error" in payload and payload["error"], f"PS8: failure missing error: {payload!r}"
        assert payload["url"] is None, f"PS8: failure must have url=None: {payload!r}"
        assert isinstance(payload["reason"], str) and payload["reason"].strip(), payload


# ---------------------------------------------------------------------------
# PS3: Blocking statuses, posted_at, and non-candidate rule (never stall others)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "block_status,with_posted_at,same_account",
    [
        ("pending", False, True),
        ("published", True, True),
        ("unknown", True, True),
        ("lost", True, True),
        ("submitted", True, True),
        ("failed_safe", True, True),
        ("failed", True, True),
        ("unknown", True, False),   # same clip on ig2 (same platform) blocks ig1
        ("published", True, False),
        ("failed_safe", True, False),
    ],
)
def test_ps3_possibly_out_clip_is_not_a_candidate_and_never_keeps_other_clips_waiting(
    make_env, monkeypatch, block_status, with_posted_at, same_account
):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    # High-scoring clip A has a blocking row; lower-scoring clip B is clean.
    _seed_clip(e, "c-blocked-hi", platform="instagram", score=99.0)
    _seed_clip(e, "c-clean-lo", platform="instagram", score=70.0)

    other_acct = "ig1" if same_account else "ig2"
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
        "VALUES(?,?,?,?,?,?)",
        (
            "c-blocked-hi",
            other_acct,
            "instagram",
            f"c-blocked-hi:{other_acct}",
            block_status,
            iso(clock.now() - timedelta(days=2)) if with_posted_at else None,
        ),
    )
    e.conn.commit()

    # 1. pick_clip must NOT pick c-blocked-hi; it must pick c-clean-lo directly.
    acct = e.cfg.account("ig1")
    picked = loop.pick_clip(e.conn, acct, clock.now())
    assert picked is not None, "PS3: blocked clip stalled pick_clip instead of selecting clean clip"
    assert picked[0].id == "c-clean-lo", f"PS3: picked blocked clip {picked[0].id!r}"

    # 2. Direct claim on c-blocked-hi must be refused with 0 clicks and intact rows.
    before = _db_snapshot(e.conn)
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-blocked-hi")
    assert uploader.clicks == []
    assert _db_snapshot(e.conn)["posts"] == before["posts"]

    # 3. plan_posts and post_stage must immediately post c-clean-lo (never stall on c-blocked-hi).
    # Note: per AD11, an unresolved unknown post on ig1 pauses ig1 itself until recheck,
    # so ig2 (same platform) still posts c-clean-lo while ig1 waits only for recheck, never c-blocked-hi.
    target_acct = "ig2" if (block_status == "unknown" and same_account) else "ig1"
    plan = loop.plan_posts(e.conn, e.cfg, now=clock.now())
    t_plans = [p for p in plan if p.get("account") == target_acct]
    assert t_plans and t_plans[0].get("clip") == "c-clean-lo", t_plans

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id=target_acct)
    assert len(uploader.clicks) == 1
    assert "c-clean-lo" in str(uploader.clicks[0]["video"])


def test_ps3_failed_safe_without_posted_at_still_allows_retry_and_other_platform_not_blocked(
    make_env, monkeypatch
):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-retry-ok", platform="instagram", score=95.0)
    # Safe pre-click failure (posted_at IS NULL) does NOT block future claim.
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at, error) "
        "VALUES(?,?,?,?,?,?,?)",
        ("c-retry-ok", "ig1", "instagram", "c-retry-ok:ig1", "failed_safe", None, "Posting stopped: paused"),
    )
    # A YouTube published row for the same clip does NOT block Instagram (different platform).
    _seed_clip(e, "c-cross-plat", platform="instagram", score=90.0)
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
        "VALUES(?,?,?,?,?,?)",
        ("c-cross-plat", "yt1", "youtube", "c-cross-plat:yt1", "published", iso(clock.now() - timedelta(hours=4))),
    )
    e.conn.commit()

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-retry-ok")
    assert len(uploader.clicks) == 1
    clock.advance(timedelta(days=1))
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-cross-plat")
    assert len(uploader.clicks) == 2


# ---------------------------------------------------------------------------
# PS3: Exception after click marker preserves exact error description
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_type,exc_msg",
    [
        (RuntimeError, "browser tab crashed while waiting for reel permalink"),
        (OSError, 'socket reset by peer after "Share" click \U0001f4a5'),
        (ValueError, "unexpected DOM layout: " + ("z" * 180)),
    ],
)
def test_ps3_exception_after_click_marker_stores_unknown_and_names_what_broke(
    make_env, monkeypatch, exc_type, exc_msg
):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-boom", platform="instagram")

    def boom_after_click(info, mark_unknown):
        mark_unknown()
        uploader.clicks.append({**info, "code": "UNKNOWN"})
        raise exc_type(exc_msg)

    uploader.behavior = boom_after_click
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-boom")

    assert len(uploader.clicks) == 1
    row = e.conn.execute(
        "SELECT status, posted_at, error FROM posts WHERE clip_id='c-boom'"
    ).fetchone()
    assert row is not None
    assert row[0] == "unknown", f"PS3/PS7: post after click marker must stay unknown, got {row!r}"
    assert row[1], f"PS3/PS7: posted_at must stay stamped, got {row!r}"
    err = str(row[2] or "")
    # Stored error must name what broke (not blank or generic swallow).
    assert exc_msg[:60] in err, f"PS3: stored error did not name what broke: {err!r}"

    # Subsequent pick_clip on ig1 skips c-boom, ig1 never retries c-boom, and ig2 posts c-sibling.
    _seed_clip(e, "c-sibling", platform="instagram", score=75.0)
    picked = loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now() + timedelta(days=1))
    assert picked is not None and picked[0].id == "c-sibling"
    uploader.behavior = None
    clock.advance(timedelta(days=1))
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-boom")
    assert len(uploader.clicks) == 1
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig2")
    assert len(uploader.clicks) == 2
    assert "c-sibling" in str(uploader.clicks[1]["video"])


# ---------------------------------------------------------------------------
# PS3: Atomic concurrency (same clip+account and same clip+same platform)
# ---------------------------------------------------------------------------


def test_ps3_concurrent_claims_same_clip_same_account_only_one_wins(make_env, monkeypatch):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-race-same", platform="instagram")
    gate = threading.Event()
    barrier = threading.Barrier(2, timeout=10)

    def slow_upload(info, mark_unknown):
        mark_unknown()
        gate.wait(timeout=0.3)
        with uploader._lock:
            uploader._seq += 1
            code = f"RACE{uploader._seq:04d}"
            uploader.clicks.append({**info, "code": code})
        return browser.Outcome(post_id=code, post_url=f"https://www.instagram.com/reel/{code}/", notes=[])

    uploader.behavior = slow_upload

    def worker():
        c = db.connect(e.cfg)
        try:
            barrier.wait()
            return loop.post_stage(c, config.load(e.home), now=clock.now(), account_id="ig1", clip_id="c-race-same")
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker)
        f2 = pool.submit(worker)
        f1.result(timeout=15)
        f2.result(timeout=15)

    assert len(uploader.clicks) == 1, f"PS3: double upload on same account: {uploader.clicks}"
    rows = [tuple(r) for r in e.conn.execute("SELECT status FROM posts WHERE clip_id='c-race-same'").fetchall()]
    assert rows == [("published",)]


def test_ps3_concurrent_claims_same_clip_two_accounts_same_platform_only_one_wins(make_env, monkeypatch):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-race-plat", platform="instagram")
    barrier = threading.Barrier(2, timeout=10)

    def worker(aid: str):
        c = db.connect(e.cfg)
        try:
            barrier.wait()
            return loop.post_stage(c, config.load(e.home), now=clock.now(), account_id=aid, clip_id="c-race-plat")
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, "ig1")
        f2 = pool.submit(worker, "ig2")
        f1.result(timeout=15)
        f2.result(timeout=15)

    assert len(uploader.clicks) == 1, f"PS3: same clip uploaded to two Instagram accounts: {uploader.clicks}"
    rows = e.conn.execute("SELECT account_id, status FROM posts WHERE clip_id='c-race-plat'").fetchall()
    assert len(rows) == 1 and rows[0][1] == "published"


# ---------------------------------------------------------------------------
# PS3: --render-sha256 validation, TOCTOU check, dry-run, and post.post protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_sha",
    [
        "",
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "0" * 63 + " ",
        "not-a-sha-\U0001f525",
    ],
)
def test_ps3_post_now_invalid_render_sha256_returns_bad_args_and_no_side_effects(
    make_env, monkeypatch, bad_sha
):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-sha-bad", platform="instagram")
    before = _db_snapshot(e.conn)

    res = appbridge.dispatch(
        e.cfg, ["post-now", "--clip", "c-sha-bad", "--account", "ig1", "--render-sha256", bad_sha]
    )
    _assert_ps8_shape(res)
    assert res["ok"] is False
    assert res["code"] == "bad_args", res
    assert res["outcome"] == "not_posted"
    assert uploader.clicks == []
    assert _db_snapshot(e.conn) == before


def test_ps3_render_sha256_mismatch_refuses_live_and_dry_run_without_side_effects(make_env, monkeypatch):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    clip_path, real_sha = _seed_clip(e, "c-sha-check", platform="instagram")
    wrong_sha = ("0" if real_sha[0] != "0" else "1") + real_sha[1:]
    before = _db_snapshot(e.conn)

    # Dry-run mismatch refuses read-only.
    dry_bad = appbridge.dispatch(
        e.cfg, ["post-now", "--clip", "c-sha-check", "--account", "ig1", "--render-sha256", wrong_sha, "--dry-run"]
    )
    _assert_ps8_shape(dry_bad)
    assert dry_bad["ok"] is False and dry_bad["outcome"] == "not_posted"
    assert _db_snapshot(e.conn) == before

    # Matching dry-run succeeds strictly read-only (zero DB mutations including kv).
    dry_ok = appbridge.dispatch(
        e.cfg, ["post-now", "--clip", "c-sha-check", "--account", "ig1", "--render-sha256", real_sha, "--dry-run"]
    )
    _assert_ps8_shape(dry_ok)
    assert dry_ok["ok"] is True
    assert dry_ok["outcome"] == "not_posted"
    assert dry_ok["url"] is None
    assert dry_ok["reason"] is None
    assert dry_ok.get("action") == "would_post", dry_ok
    assert _db_snapshot(e.conn) == before

    # Live mismatch refuses with zero clicks, no post, no retry, and intact clip/hold state.
    live_bad = appbridge.dispatch(
        e.cfg, ["post-now", "--clip", "c-sha-check", "--account", "ig1", "--render-sha256", wrong_sha]
    )
    _assert_ps8_shape(live_bad)
    assert live_bad["ok"] is False and live_bad["outcome"] == "not_posted"
    assert uploader.clicks == []
    after_bad = _db_snapshot(e.conn)
    assert after_bad["clips"] == before["clips"]
    assert after_bad["posts"] == before["posts"]
    assert not any("retry" in k.lower() or "clip_hold:" in k for k, _ in after_bad["kv"])

    # File mutated before live call -> refused because real_sha no longer matches disk bytes.
    clip_path.write_bytes(clip_path.read_bytes() + b"tampered")
    stale_live = appbridge.dispatch(
        e.cfg, ["post-now", "--clip", "c-sha-check", "--account", "ig1", "--render-sha256", real_sha]
    )
    _assert_ps8_shape(stale_live)
    assert stale_live["ok"] is False and stale_live["outcome"] == "not_posted"
    assert uploader.clicks == []
    after_stale = _db_snapshot(e.conn)
    assert after_stale["clips"] == before["clips"]
    assert after_stale["posts"] == before["posts"]
    assert not any("retry" in k.lower() or "clip_hold:" in k for k, _ in after_stale["kv"])


@pytest.mark.parametrize("prior_status", ["published", "unknown", "lost"])
def test_ps3_post_post_never_returns_published_or_uncertain_row_to_pending(
    make_env, monkeypatch, prior_status
):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    clip_path, _ = _seed_clip(e, f"c-prot-{prior_status}", platform="instagram")
    k = f"c-prot-{prior_status}:ig1"
    orig_url = "https://www.instagram.com/reel/PRIOR123/" if prior_status == "published" else None
    orig_ts = iso(clock.now() - timedelta(hours=1))
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (f"c-prot-{prior_status}", "ig1", "instagram", k, prior_status, orig_url, orig_ts),
    )
    e.conn.commit()

    res = post.post(
        e.cfg, "instagram", "ig1", clip_path, "Text #ad", ["#ad"], None, k, paid_content=True, disclosure="#ad"
    )
    assert uploader.clicks == [], f"PS3: post.post clicked despite existing {prior_status} row"
    assert res.status != "pending"
    row = tuple(e.conn.execute("SELECT status, post_url, posted_at FROM posts WHERE idempotency_key=?", (k,)).fetchone())
    assert row == (prior_status, orig_url, orig_ts), f"PS3: row mutated from {prior_status}: {row!r}"


# ---------------------------------------------------------------------------
# PS8: app post-now response contract across every outcome
# ---------------------------------------------------------------------------


def test_ps8_post_now_confirmed_publish_returns_posted_with_permalink(make_env, monkeypatch):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _, sha = _seed_clip(e, "c-pn-ok", platform="instagram")

    res = appbridge.dispatch(
        e.cfg, ["post-now", "--clip", "c-pn-ok", "--account", "ig1", "--render-sha256", sha]
    )
    _assert_ps8_shape(res)
    assert res["ok"] is True
    assert res["outcome"] == "posted"
    assert isinstance(res["url"], str) and res["url"].startswith("https://www.instagram.com/reel/")
    assert res["reason"] is None
    assert len(uploader.clicks) == 1


def test_ps8_post_now_safe_failure_and_refusal_return_not_posted(make_env, monkeypatch):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-pn-safe", platform="instagram")

    # Known refusal: unknown clip id.
    r_missing = appbridge.dispatch(e.cfg, ["post-now", "--clip", "no-such-clip", "--account", "ig1"])
    _assert_ps8_shape(r_missing)
    assert r_missing["ok"] is False and r_missing["outcome"] == "not_posted"

    # Safe pre-click failure (upload raises before mark_unknown).
    def fail_before_click(info, mark_unknown):
        raise browser.StepError("file chooser failed before share")

    uploader.behavior = fail_before_click
    r_safe = appbridge.dispatch(e.cfg, ["post-now", "--clip", "c-pn-safe", "--account", "ig1"])
    _assert_ps8_shape(r_safe)
    assert r_safe["ok"] is False and r_safe["outcome"] == "not_posted"
    assert uploader.clicks == []


@pytest.mark.parametrize("existing_status", ["unknown", "lost", "pending"])
def test_ps8_post_now_existing_uncertain_or_inflight_returns_unknown_and_no_second_upload(
    make_env, monkeypatch, existing_status
):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    cid = f"c-pn-{existing_status}"
    _seed_clip(e, cid, platform="instagram", status="posting" if existing_status == "pending" else "ready")
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
        "VALUES(?,?,?,?,?,?)",
        (
            cid,
            "ig1",
            "instagram",
            f"{cid}:ig1",
            existing_status,
            None if existing_status == "pending" else iso(clock.now() - timedelta(minutes=10)),
        ),
    )
    e.conn.commit()

    res = appbridge.dispatch(e.cfg, ["post-now", "--clip", cid, "--account", "ig1"])
    _assert_ps8_shape(res)
    assert res["ok"] is False
    assert res["outcome"] == "unknown", res
    assert res["url"] is None
    assert uploader.clicks == []


def test_ps8_post_now_uncertain_click_and_subsequent_retry_both_return_unknown(make_env, monkeypatch):
    e, clock, uploader = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-pn-uncertain", platform="instagram")

    def crash_after_click(info, mark_unknown):
        mark_unknown()
        uploader.clicks.append({**info, "code": "MAYBE"})
        raise browser.ShareUnknown("share button clicked but page closed")

    uploader.behavior = crash_after_click
    r1 = appbridge.dispatch(e.cfg, ["post-now", "--clip", "c-pn-uncertain", "--account", "ig1"])
    _assert_ps8_shape(r1)
    assert r1["ok"] is False and r1["outcome"] == "unknown" and r1["url"] is None
    assert len(uploader.clicks) == 1

    # Second post-now attempt MUST also return outcome=unknown and make ZERO second uploads!
    uploader.behavior = None
    r2 = appbridge.dispatch(e.cfg, ["post-now", "--clip", "c-pn-uncertain", "--account", "ig1"])
    _assert_ps8_shape(r2)
    assert r2["ok"] is False and r2["outcome"] == "unknown" and r2["url"] is None
    assert len(uploader.clicks) == 1, "PS8/PS3: second post-now uploaded an unknown clip!"


# ---------------------------------------------------------------------------
# PS3: Seeded Hypothesis generated-input property on candidate selection & order
# ---------------------------------------------------------------------------


@seed(2026122803)
@settings(max_examples=20, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    clip_specs=st.lists(
        st.tuples(
            st.floats(min_value=70.0, max_value=99.0, allow_nan=False, allow_infinity=False),
            st.sampled_from([
                "clean",
                "failed_safe_no_ts",
                "failed_safe_with_ts",
                "pending",
                "unknown",
                "lost",
                "published",
                "submitted",
                "other_ig_unknown",
                "yt_published",
            ]),
        ),
        min_size=2,
        max_size=8,
    )
)
def test_ps3_candidate_selection_and_claim_order(make_env, monkeypatch, clip_specs):
    with monkeypatch.context() as mp:
        e, clock, uploader = _build_env(make_env, mp)
        try:
            eligible_ids: set[str] = set()
            blocked_ids: set[str] = set()
            for idx, (score, kind) in enumerate(clip_specs):
                cid = f"gen-{idx}"
                _seed_clip(e, cid, platform="instagram", score=round(score, 2))
                ts = iso(clock.now() - timedelta(days=2))
                if kind == "clean":
                    eligible_ids.add(cid)
                elif kind == "failed_safe_no_ts":
                    e.conn.execute(
                        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (cid, "ig1", "instagram", f"{cid}:ig1", "failed_safe", None),
                    )
                    eligible_ids.add(cid)
                elif kind == "yt_published":
                    e.conn.execute(
                        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (cid, "yt1", "youtube", f"{cid}:yt1", "published", ts),
                    )
                    eligible_ids.add(cid)
                elif kind == "other_ig_unknown":
                    e.conn.execute(
                        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (cid, "ig2", "instagram", f"{cid}:ig2", "unknown", ts),
                    )
                    blocked_ids.add(cid)
                elif kind == "failed_safe_with_ts":
                    e.conn.execute(
                        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (cid, "ig1", "instagram", f"{cid}:ig1", "failed_safe", ts),
                    )
                    blocked_ids.add(cid)
                else:
                    e.conn.execute(
                        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (cid, "ig1", "instagram", f"{cid}:ig1", kind, None if kind == "pending" else ts),
                    )
                    blocked_ids.add(cid)
            e.conn.commit()

            has_same_acct_unknown = any(kind == "unknown" for _, kind in clip_specs)
            picked = loop.pick_clip(e.conn, e.cfg.account("ig1"), clock.now())
            if eligible_ids:
                assert picked is not None and picked[0].id in eligible_ids and picked[0].id not in blocked_ids
            else:
                assert picked is None

            target = "ig2" if has_same_acct_unknown else "ig1"
            loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id=target)
            if eligible_ids:
                assert len(uploader.clicks) == 1, f"PS3: clean clips {eligible_ids} stalled by {blocked_ids}"
                clicked_name = uploader.clicks[0]["video"].stem
                assert clicked_name in eligible_ids
                assert clicked_name not in blocked_ids
            else:
                assert uploader.clicks == []
        finally:
            e.conn.close()
