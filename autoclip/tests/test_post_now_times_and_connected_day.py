"""Tests for AH5 (next possible time in Post now refusals) and CA1 (connected day on reconnect).

Written strictly from docs/INVARIANTS.md (CA1 and AH5), exercising the public CLI
(`autoclip app ...`) against a real SQLite database and real accounts.yaml, standing in
only for the clock and the social platform.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from abkit import FakePage, make_instagram_page, make_opener, make_youtube_page, seed_profile_dir
import apphookkit as kit
from autoclip import appbridge, cli, config, db, post, signin
from autoclip.post import browser, instagram, pacing, tiktok, youtube
from conftest import install_accepting_campaign_status
from loopclock import FakeClock

UTC = timezone.utc
TZ_NAME = "America/New_York"
TZ = ZoneInfo(TZ_NAME)
CH_YT = "UC" + "d" * 22
CH_PEER = "UC" + "p" * 22
_HOME_N = 0

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Match common human time formats: "Dec 25, 00:00", "Dec 25 at 2:30 PM", "14:30", "2:30 PM"
DATE_TIME_24_RE = re.compile(r"\b([A-Z][a-z]{2})\s+(\d{1,2}),?\s+(?:at\s+)?(\d{1,2}):(\d{2})\b")
DATE_TIME_12_RE = re.compile(
    r"\b([A-Z][a-z]{2})\s+(\d{1,2}),?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", re.IGNORECASE
)
TIME_24_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
TIME_12_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", re.IGNORECASE)
ANY_TIME_HINT_RE = re.compile(
    r"(\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\b)",
    re.IGNORECASE,
)


def _run_app_cli(home: Path, monkeypatch, args: list[str]) -> dict[str, Any]:
    """Invoke the public `autoclip app ...` CLI entry point against `home`."""
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["app", *args])
    assert rc == 0, f"autoclip app {args!r} exited {rc}: {buf.getvalue()!r}"
    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected 1 JSON line from autoclip app {args!r}, got {buf.getvalue()!r}"
    return json.loads(lines[0])


def _parse_named_time(text: str, now_utc: datetime, tz: ZoneInfo) -> datetime | None:
    """Parse a local time named in a Post now refusal into an aware UTC datetime."""
    now_local = now_utc.astimezone(tz)

    m = DATE_TIME_12_RE.search(text)
    if m:
        mon = MONTHS[m.group(1).lower()]
        day_n = int(m.group(2))
        hr = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "pm" else 0)
        mn = int(m.group(4) or 0)
        year = now_local.year + (1 if (mon, day_n) < (now_local.month, now_local.day) and now_local.month == 12 else 0)
        return datetime(year, mon, day_n, hr, mn, tzinfo=tz).astimezone(UTC)

    m = DATE_TIME_24_RE.search(text)
    if m:
        mon = MONTHS[m.group(1).lower()]
        day_n = int(m.group(2))
        hr, mn = int(m.group(3)), int(m.group(4))
        year = now_local.year + (1 if (mon, day_n) < (now_local.month, now_local.day) and now_local.month == 12 else 0)
        return datetime(year, mon, day_n, hr, mn, tzinfo=tz).astimezone(UTC)

    m = TIME_12_RE.search(text)
    if m:
        hr = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        mn = int(m.group(2) or 0)
        cand = datetime(now_local.year, now_local.month, now_local.day, hr, mn, tzinfo=tz)
        if cand <= now_local:
            cand += timedelta(days=1)
        return cand.astimezone(UTC)

    m = TIME_24_RE.search(text)
    if m:
        hr, mn = int(m.group(1)), int(m.group(2))
        cand = datetime(now_local.year, now_local.month, now_local.day, hr, mn, tzinfo=tz)
        if cand <= now_local:
            cand += timedelta(days=1)
        return cand.astimezone(UTC)

    return None


def _in_posting_hours(dt_local: datetime, active_hours: str) -> bool:
    s_raw, e_raw = active_hours.split("-")
    sh, sm = (int(x) for x in s_raw.split(":"))
    eh, em = (int(x) for x in e_raw.split(":"))
    cur = dt_local.hour * 60 + dt_local.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end


def _install_platform_upload_stub(monkeypatch) -> list[dict[str, Any]]:
    """Stand in only for the social platform upload boundary."""
    uploads: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def fake_open(profile_dir, **_k):
        acc = Path(profile_dir).name
        yield SimpleNamespace(), SimpleNamespace(
            account=acc, url="", goto=lambda *a, **k: None, wait_for_timeout=lambda *_a: None
        )

    def make_uploader(plat: str):
        def _upload(ctx, page, *args, mark_unknown=None, **kwargs):
            if callable(mark_unknown):
                mark_unknown()
            n = len(uploads) + 1
            vpath = kwargs.get("video_path", args[0] if args else "")
            uploads.append({"platform": plat, "account": getattr(page, "account", ""), "video": str(vpath)})
            if plat == "youtube":
                return browser.Outcome(post_id=f"YT000000{n:03d}", post_url=f"https://www.youtube.com/shorts/YT000000{n:03d}", notes=[])
            if plat == "tiktok":
                return browser.Outcome(post_id=f"74000000000000{n:05d}", post_url=f"https://www.tiktok.com/@u/video/74000000000000{n:05d}", notes=[])
            return browser.Outcome(post_id=f"IGOK000{n:04d}", post_url=f"https://www.instagram.com/reel/IGOK000{n:04d}/", notes=[])
        return _upload

    monkeypatch.setattr(browser, "open_profile", fake_open)
    monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(instagram, "upload_reel", make_uploader("instagram"))
    monkeypatch.setattr(youtube, "upload_short", make_uploader("youtube"))
    monkeypatch.setattr(tiktok, "upload_video", make_uploader("tiktok"))
    monkeypatch.setattr(post, "public_check", lambda *a, **k: True)
    monkeypatch.setattr(post, "public_check_detail", lambda *a, **k: (True, "ok"))
    install_accepting_campaign_status(monkeypatch)
    return uploads


def _build_post_now_home(
    tmp_path: Path,
    *,
    now_utc: datetime,
    active_hours: str,
    paid_per_day: int,
    min_gap_min: int,
    platform: str = "youtube",
    created_days_ago: int = 40,
    prior_posts: list[tuple[str, datetime]] = (),
    clip_status: str = "ready",
    campaign_status: str = "joined",
    ig1_active: bool = True,
    ig1_posting: bool = True,
) -> Path:
    global _HOME_N
    _HOME_N += 1
    home = tmp_path / f"ah5-{_HOME_N}"
    home.mkdir(parents=True, exist_ok=True)
    seed_profile_dir(home, "profiles/ig1")
    seed_profile_dir(home, "profiles/ig2")

    created_day = (now_utc.astimezone(TZ) - timedelta(days=created_days_ago)).date().isoformat()
    a1: dict[str, Any] = {
        "id": "ig1",
        "platform": platform,
        "niche": "podcasts",
        "handle": "@ig_one",
        "profile_dir": "profiles/ig1",
        "active": ig1_active,
        "posting": ig1_posting,
        "active_hours": active_hours,
        "paid_per_day": paid_per_day,
        "created_at": created_day,
    }
    a2: dict[str, Any] = {
        "id": "ig2",
        "platform": platform,
        "niche": "podcasts",
        "handle": "@ig_two",
        "profile_dir": "profiles/ig2",
        "active": True,
        "posting": True,
        "active_hours": active_hours,
        "paid_per_day": 2,
        "created_at": created_day,
    }
    if platform == "youtube":
        a1["channel_id"] = CH_YT
        a2["channel_id"] = CH_PEER
    cfg_doc = {
        "settings": {
            "timezone": TZ_NAME,
            "min_gap_between_posts_min": min_gap_min,
        },
        "accounts": [a1, a2],
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(cfg_doc, sort_keys=False), encoding="utf-8")
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        kit.seed_campaign(
            conn,
            cid="cr-1",
            source="contentrewards",
            title="Podcast Campaign",
            status=campaign_status,
            platforms=[platform],
        )
        kit.seed_clip(
            conn,
            home,
            clip_id="clip-target",
            campaign_id="cr-1",
            platform=platform,
            status=clip_status,
            title="Founder advice clip",
            caption_text="He built a studio from scratch in one weekend #Ad",
        )
        for idx, (acct_id, when_utc) in enumerate(prior_posts, start=1):
            kit.seed_post(
                conn,
                account_id=acct_id,
                clip_id=f"prior-{idx}",
                platform=platform,
                status="published",
                posted_at=when_utc.astimezone(UTC).isoformat(),
            )
    finally:
        conn.close()
    return home


# ===========================================================================
# 1. AH5: Next possible time in a Post now refusal
# ===========================================================================


@seed(2026122815)
@settings(max_examples=20, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    active_hours=st.sampled_from(["09:00-17:00", "22:00-04:00", "12:00-13:00", "00:00-23:59"]),
    clock_slot=st.sampled_from(["before", "inside", "after", "near_midnight"]),
    scenario=st.sampled_from(["account_gap", "global_gap", "daily_limit", "day_change_gap"]),
    min_gap_min=st.sampled_from([15, 25, 45]),
    paid_per_day=st.sampled_from([1, 2]),
    elapsed_min=st.sampled_from([2, 7, 13]),
)
def test_ah5_named_next_time_is_exact_first_moment_post_now_goes_through(
    tmp_path, monkeypatch, active_hours, clock_slot, scenario, min_gap_min, paid_per_day, elapsed_min
):
    # Pick a local clock time that is deterministically before, inside, after, or near midnight
    # relative to active_hours.
    slot_hm = {
        ("09:00-17:00", "before"): (3, 10),
        ("09:00-17:00", "inside"): (13, 20),
        ("09:00-17:00", "after"): (20, 40),
        ("09:00-17:00", "near_midnight"): (23, 50),
        ("22:00-04:00", "before"): (14, 15),
        ("22:00-04:00", "inside"): (23, 10),
        ("22:00-04:00", "after"): (6, 30),
        ("22:00-04:00", "near_midnight"): (23, 52),
        ("12:00-13:00", "before"): (7, 25),
        ("12:00-13:00", "inside"): (12, 20),
        ("12:00-13:00", "after"): (18, 35),
        ("12:00-13:00", "near_midnight"): (23, 50),
        ("00:00-23:59", "before"): (0, 30),
        ("00:00-23:59", "inside"): (11, 45),
        ("00:00-23:59", "after"): (21, 15),
        ("00:00-23:59", "near_midnight"): (23, 50),
    }
    hr, mn = slot_hm[(active_hours, clock_slot)]
    now_local = datetime(2026, 12, 24, hr, mn, 0, tzinfo=TZ)
    now_utc = now_local.astimezone(UTC)

    eff_paid_per_day = paid_per_day
    prior_posts: list[tuple[str, datetime]] = []

    if scenario == "account_gap":
        eff_paid_per_day = 2
        prior_posts = [("ig1", now_utc - timedelta(minutes=elapsed_min))]
    elif scenario == "global_gap":
        prior_posts = [("ig2", now_utc - timedelta(minutes=min(elapsed_min, min_gap_min - 2)))]
    elif scenario == "daily_limit":
        # Mature YouTube daily_cap is 3; place 3 posts earlier on the same local calendar day.
        day_start = datetime(2026, 12, 24, 0, 1, 0, tzinfo=TZ).astimezone(UTC)
        span_min = max(3, int((now_utc - day_start).total_seconds() // 60) - 1)
        offsets = [0, max(1, span_min // 3), max(2, (2 * span_min) // 3)]
        prior_posts = [("ig1", day_start + timedelta(minutes=o)) for o in offsets]
    else:  # day_change_gap: force late-night post whose gap crosses midnight into Dec 25
        now_local = datetime(2026, 12, 24, 23, 52, 0, tzinfo=TZ)
        now_utc = now_local.astimezone(UTC)
        eff_paid_per_day = 2
        prior_posts = [("ig2", now_utc - timedelta(minutes=3))]

    with monkeypatch.context() as mp:
        clock = FakeClock(now_utc).install(mp)
        uploads = _install_platform_upload_stub(mp)
        home = _build_post_now_home(
            tmp_path,
            now_utc=now_utc,
            active_hours=active_hours,
            paid_per_day=eff_paid_per_day,
            min_gap_min=min_gap_min,
            prior_posts=prior_posts,
        )

        # 1. Initial Post now must be refused with a named next possible time t.
        r0 = _run_app_cli(home, mp, ["post-now", "--clip", "clip-target", "--account", "ig1"])
        assert r0["ok"] is False and r0["code"] == "post_refused" and r0["outcome"] == "not_posted", r0
        assert uploads == []
        named_t = _parse_named_time(str(r0.get("error") or ""), now_utc, TZ)
        assert named_t is not None, f"AH5: refusal must name next possible time, got {r0['error']!r}"
        assert named_t > now_utc, f"AH5: named time {named_t} must be after now {now_utc}: {r0['error']!r}"

        # 2. One minute BEFORE named_t: pressing Post now MUST STILL be refused!
        clock.set(named_t - timedelta(minutes=1))
        r_before = _run_app_cli(home, mp, ["post-now", "--clip", "clip-target", "--account", "ig1"])
        assert r_before["ok"] is False and r_before["code"] == "post_refused", (
            f"AH5: Post now succeeded 1 min before named time {named_t.astimezone(TZ)} "
            f"(active_hours={active_hours}, scenario={scenario}, initial={r0['error']!r}): {r_before!r}"
        )
        assert uploads == []

        # 3. AT named_t (or 1 minute after): pressing Post now MUST go through,
        # even when named_t lies outside posting hours!
        clock.set(named_t)
        r_at = _run_app_cli(home, mp, ["post-now", "--clip", "clip-target", "--account", "ig1"])
        if not r_at["ok"]:
            clock.set(named_t + timedelta(minutes=1))
            r_after = _run_app_cli(home, mp, ["post-now", "--clip", "clip-target", "--account", "ig1"])
            assert r_after["ok"] is True and r_after["outcome"] == "posted", (
                f"AH5: Post now still refused at named time {named_t.astimezone(TZ)} and +1m "
                f"(active_hours={active_hours}, scenario={scenario}, initial={r0['error']!r}): "
                f"at={r_at!r}, after={r_after!r}"
            )
        else:
            assert r_at["outcome"] == "posted", r_at
        assert len(uploads) == 1


@pytest.mark.parametrize(
    "active_hours,now_hm,scenario",
    [
        ("09:00-17:00", (20, 30), "daily_limit"),   # named time = Dec 25 00:00 (outside 09:00-17:00)
        ("09:00-17:00", (2, 10), "global_gap"),     # named time = Dec 24 02:30 (outside 09:00-17:00)
        ("22:00-04:00", (14, 0), "account_gap"),    # named time = Dec 24 afternoon (outside 22:00-04:00)
        ("12:00-13:00", (23, 50), "global_gap"),    # named time = Dec 25 00:10 (day change, outside 12:00-13:00)
    ],
)
def test_ah5_named_time_outside_posting_hours_still_goes_through_at_named_time(
    tmp_path, monkeypatch, active_hours, now_hm, scenario
):
    now_local = datetime(2026, 12, 24, now_hm[0], now_hm[1], 0, tzinfo=TZ)
    now_utc = now_local.astimezone(UTC)

    if scenario == "daily_limit":
        prior = [
            ("ig1", datetime(2026, 12, 24, 1, 0, tzinfo=TZ).astimezone(UTC)),
            ("ig1", datetime(2026, 12, 24, 7, 0, tzinfo=TZ).astimezone(UTC)),
            ("ig1", datetime(2026, 12, 24, 13, 0, tzinfo=TZ).astimezone(UTC)),
        ]
        paid_per_day = 3
    elif scenario == "account_gap":
        prior = [("ig1", now_utc - timedelta(minutes=5))]
        paid_per_day = 2
    else:
        prior = [("ig2", now_utc - timedelta(minutes=5))]
        paid_per_day = 2

    clock = FakeClock(now_utc).install(monkeypatch)
    uploads = _install_platform_upload_stub(monkeypatch)
    home = _build_post_now_home(
        tmp_path,
        now_utc=now_utc,
        active_hours=active_hours,
        paid_per_day=paid_per_day,
        min_gap_min=25,
        prior_posts=prior,
    )

    r0 = _run_app_cli(home, monkeypatch, ["post-now", "--clip", "clip-target", "--account", "ig1"])
    assert r0["ok"] is False and r0["code"] == "post_refused", r0
    named_t = _parse_named_time(str(r0.get("error") or ""), now_utc, TZ)
    assert named_t is not None, r0
    assert not _in_posting_hours(named_t.astimezone(TZ), active_hours), (
        f"test setup expected named_t {named_t.astimezone(TZ)} outside {active_hours}"
    )

    # 1 minute before named_t: still refused
    clock.set(named_t - timedelta(minutes=1))
    r_prev = _run_app_cli(home, monkeypatch, ["post-now", "--clip", "clip-target", "--account", "ig1"])
    assert r_prev["ok"] is False and r_prev["code"] == "post_refused", r_prev
    assert uploads == []

    # At named_t (or 1 min after when sub-minute seconds round in HH:MM), outside active_hours: goes through!
    clock.set(named_t)
    r_go = _run_app_cli(home, monkeypatch, ["post-now", "--clip", "clip-target", "--account", "ig1"])
    if not r_go["ok"]:
        clock.set(named_t + timedelta(minutes=1))
        r_go = _run_app_cli(home, monkeypatch, ["post-now", "--clip", "clip-target", "--account", "ig1"])
    assert r_go["ok"] is True and r_go["outcome"] == "posted", (
        f"AH5: expected Post now to go through outside posting hours at {named_t.astimezone(TZ)} (or +1m), got {r_go!r}"
    )
    assert len(uploads) == 1


@pytest.mark.parametrize(
    "cause",
    [
        "bot_paused",
        "posting_off",
        "account_inactive",
        "wrong_account",
        "unresolved_unknown_post",
        "closed_campaign",
    ],
)
def test_ah5_refusal_names_no_time_when_no_time_is_known(tmp_path, monkeypatch, cause):
    now_utc = datetime(2026, 12, 24, 15, 0, 0, tzinfo=UTC)
    FakeClock(now_utc).install(monkeypatch)
    _install_platform_upload_stub(monkeypatch)

    home = _build_post_now_home(
        tmp_path,
        now_utc=now_utc,
        active_hours="09:00-17:00",
        paid_per_day=2,
        min_gap_min=15,
        ig1_active=(cause != "account_inactive"),
        ig1_posting=(cause != "posting_off"),
        campaign_status=("closed" if cause == "closed_campaign" else "joined"),
    )
    if cause == "bot_paused":
        (home / "PAUSE").write_text("paused by user", encoding="utf-8")
    elif cause == "wrong_account":
        chk = appbridge.verb_account_check(
            config.load(home),
            account_id="ig1",
            opener=make_opener(make_youtube_page(channel_id=CH_PEER, handle="@someone_else")),
            now=now_utc,
        )
        assert chk["ok"] is True and chk["state"] == "wrong_account", chk
    elif cause == "unresolved_unknown_post":
        conn = db.connect(config.load(home))
        try:
            kit.seed_post(
                conn,
                account_id="ig1",
                clip_id="prior-unk",
                platform="instagram",
                status="unknown",
                posted_at=(now_utc - timedelta(hours=3)).isoformat(),
            )
        finally:
            conn.close()

    res = _run_app_cli(home, monkeypatch, ["post-now", "--clip", "clip-target", "--account", "ig1"])
    assert res["ok"] is False and res["code"] == "post_refused", res
    msg = str(res.get("error") or "")
    assert not ANY_TIME_HINT_RE.search(msg), (
        f"AH5 ({cause}): refusal named a time when no time is known: {msg!r}"
    )


# ===========================================================================
# 2. CA1: Reconnecting never changes an existing day; missing day gets today;
#         accounts.yaml comments and every other account stay untouched
# ===========================================================================

OLD_DAY = "2026-11-20"
TODAY_UTC = datetime(2026, 12, 28, 17, 0, 0, tzinfo=UTC)  # 12:00 PM America/New_York -> 2026-12-28
TODAY_STR = "2026-12-28"

COMMENT_TOP = "# Top comment: operator notes must stay"
COMMENT_TARGET = "# Target account comment: preserve verbatim"
COMMENT_PEER = "# Peer account comment: never alter other accounts"


def _write_ca1_yaml(
    home: Path,
    *,
    platform: str,
    day_field: str | None,
    day_value: str | None,
) -> dict[str, Any]:
    seed_profile_dir(home, "profiles/target")
    seed_profile_dir(home, "profiles/peer")
    extra_target = f"    channel_id: {CH_YT}\n" if platform == "youtube" else ""
    day_line = f"    {day_field}: '{day_value}'\n" if day_field and day_value else ""
    yaml_text = (
        f"{COMMENT_TOP}\n"
        f"settings:\n"
        f"  timezone: {TZ_NAME}\n"
        f"  min_gap_between_posts_min: 20\n"
        f"accounts:\n"
        f"  {COMMENT_TARGET}\n"
        f"  - id: target_acct\n"
        f"    platform: {platform}\n"
        f"    niche: podcasts\n"
        f"    handle: '@target_user'\n"
        f"{extra_target}"
        f"    profile_dir: profiles/target\n"
        f"    active: true\n"
        f"    posting: true\n"
        f"    active_hours: 09:00-21:00\n"
        f"{day_line}"
        f"  {COMMENT_PEER}\n"
        f"  - id: peer_acct\n"
        f"    platform: youtube\n"
        f"    niche: tech\n"
        f"    handle: '@peer_untouched'\n"
        f"    channel_id: {CH_PEER}\n"
        f"    profile_dir: profiles/peer\n"
        f"    active: true\n"
        f"    posting: false\n"
        f"    active_hours: 10:00-18:00\n"
        f"    created_at: '2026-10-05'\n"
    )
    (home / "accounts.yaml").write_text(yaml_text, encoding="utf-8")
    raw = yaml.safe_load(yaml_text)
    return next(a for a in raw["accounts"] if a["id"] == "peer_acct")


def _reconnect_via_cli(home: Path, monkeypatch, *, platform: str, mode: str) -> dict[str, Any]:
    """Start sign-in via the public CLI (`autoclip app account-signin-start`), run the worker
    with only the platform browser page stood in for, and check status via public CLI."""
    monkeypatch.setattr(signin, "_spawn_signin_worker", lambda *_a, **_k: SimpleNamespace(pid=4242))
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    start_args = ["account-signin-start", "--platform", platform]
    if mode == "by_id":
        start_args.extend(["--id", "target_acct"])
    started = _run_app_cli(home, monkeypatch, start_args)
    assert started["ok"] is True, started
    sid = started["session_id"]

    if platform == "youtube":
        page = make_youtube_page(channel_id=CH_YT, handle="@target_user")
        info = {"channel_id": CH_YT, "handle": "target_user"}
    elif platform == "instagram":
        page = FakePage(
            url="https://www.instagram.com/",
            cookies=[
                {"name": "sessionid", "value": "sess", "domain": ".instagram.com", "path": "/"},
                {"name": "ds_user_id", "value": "55667788", "domain": ".instagram.com", "path": "/"},
            ],
        )
        info = {"handle": "target_user", "instagram_user_id": "55667788"}
    else:
        page = FakePage(
            url="https://www.tiktok.com/@target_user",
            cookies=[{"name": "sessionid", "value": "tt_sess", "domain": ".tiktok.com", "path": "/"}],
        )
        info = {"handle": "target_user"}

    monkeypatch.setattr(signin, "inspect_signin_page", lambda *_a, **_k: ("signed_in", info))
    opener_calls: list = []
    rc = signin.run_signin_worker(
        home, sid, opener=make_opener(page, calls=opener_calls), poll_interval_s=0.01, awake_timeout_s=2.0
    )
    assert rc == 0
    st_out = _run_app_cli(home, monkeypatch, ["account-signin-status", "--session", sid])
    if st_out.get("status") == "connected":
        acct = config.load(home).account(st_out["account"]["id"])
        assert acct is not None and acct.profile_dir.is_dir()
        if mode == "by_handle":
            staging_dir = Path(opener_calls[0][0][0]).resolve()
            assert staging_dir != acct.profile_dir.resolve()
            assert not staging_dir.exists()
    return st_out


@pytest.mark.parametrize("platform", ["instagram", "youtube", "tiktok"])
@pytest.mark.parametrize("mode", ["by_id", "by_handle"])
@pytest.mark.parametrize("day_field", ["created_at", "connected_at", "schedule_start"])
def test_ca1_reconnect_preserves_existing_day_age_limit_comments_and_other_accounts(
    tmp_path, monkeypatch, platform, mode, day_field
):
    FakeClock(TODAY_UTC).install(monkeypatch)
    home = tmp_path / f"ca1-{platform}-{mode}-{day_field}"
    home.mkdir(parents=True, exist_ok=True)
    peer_before = _write_ca1_yaml(home, platform=platform, day_field=day_field, day_value=OLD_DAY)

    cfg_before = config.load(home)
    acct_before = cfg_before.account("target_acct")
    assert acct_before is not None
    cap_before = pacing.daily_cap(acct_before, date(2026, 12, 28))
    assert cap_before >= 1, f"expected mature account daily_cap >= 1 before reconnect, got {cap_before}"

    status_out = _reconnect_via_cli(home, monkeypatch, platform=platform, mode=mode)
    assert status_out["ok"] is True and status_out["status"] == "connected", status_out
    assert status_out["account"]["id"] == "target_acct", status_out

    yaml_after_text = (home / "accounts.yaml").read_text(encoding="utf-8")
    for comment in (COMMENT_TOP, COMMENT_TARGET, COMMENT_PEER):
        assert comment in yaml_after_text, f"CA1: YAML comment lost after reconnect: {comment!r}"

    raw_after = yaml.safe_load(yaml_after_text)
    assert len(raw_after["accounts"]) == 2, f"CA1: reconnect duplicated account: {raw_after['accounts']!r}"
    target_row = next(a for a in raw_after["accounts"] if a["id"] == "target_acct")
    peer_after = next(a for a in raw_after["accounts"] if a["id"] == "peer_acct")
    assert peer_after == peer_before, f"CA1: peer account changed: {peer_before!r} -> {peer_after!r}"

    # Stored day MUST stay OLD_DAY, and no newer connected_at may replace/reset its age or limit!
    assert str(target_row.get(day_field) or "").startswith(OLD_DAY), (
        f"CA1 ({platform}, {mode}, {day_field}): stored day changed: {target_row!r}"
    )
    if day_field != "connected_at":
        assert target_row.get("connected_at") != TODAY_STR, (
            f"CA1 ({platform}, {mode}, {day_field}): reconnect added today's connected_at onto dated account: {target_row!r}"
        )

    acct_after = config.load(home).account("target_acct")
    assert acct_after is not None
    cap_after = pacing.daily_cap(acct_after, date(2026, 12, 28))
    assert cap_after == cap_before, (
        f"CA1 ({platform}, {mode}, {day_field}): daily limit changed {cap_before} -> {cap_after} ({target_row!r})"
    )


@pytest.mark.parametrize("platform", ["instagram", "youtube", "tiktok"])
@pytest.mark.parametrize("mode", ["by_id", "by_handle"])
def test_ca1_reconnect_account_without_day_gets_today_and_preserves_comments_and_peers(
    tmp_path, monkeypatch, platform, mode
):
    FakeClock(TODAY_UTC).install(monkeypatch)
    home = tmp_path / f"ca1-noday-{platform}-{mode}"
    home.mkdir(parents=True, exist_ok=True)
    peer_before = _write_ca1_yaml(home, platform=platform, day_field=None, day_value=None)

    acct_before = config.load(home).account("target_acct")
    assert acct_before is not None
    assert pacing.daily_cap(acct_before, date(2026, 12, 28)) == 0

    status_out = _reconnect_via_cli(home, monkeypatch, platform=platform, mode=mode)
    assert status_out["ok"] is True and status_out["status"] == "connected", status_out
    assert status_out["account"]["id"] == "target_acct", status_out

    yaml_after_text = (home / "accounts.yaml").read_text(encoding="utf-8")
    for comment in (COMMENT_TOP, COMMENT_TARGET, COMMENT_PEER):
        assert comment in yaml_after_text, f"CA1: YAML comment lost: {comment!r}"

    raw_after = yaml.safe_load(yaml_after_text)
    assert len(raw_after["accounts"]) == 2
    target_row = next(a for a in raw_after["accounts"] if a["id"] == "target_acct")
    peer_after = next(a for a in raw_after["accounts"] if a["id"] == "peer_acct")
    assert peer_after == peer_before

    assert str(target_row.get("connected_at") or "").startswith(TODAY_STR), (
        f"CA1 ({platform}, {mode}): undated account did not get today's connected_at: {target_row!r}"
    )
    acct_after = config.load(home).account("target_acct")
    assert acct_after is not None
    assert pacing.daily_cap(acct_after, date(2026, 12, 28)) >= 1
