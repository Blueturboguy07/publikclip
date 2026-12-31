"""Spec-driven tests for warm-up rules WU1, WU4, and WU5 (autoclip/docs/INVARIANTS.md).

Written strictly from rules WU1, WU4, WU5, public function signatures/docstrings, and neighbouring tests.
Exercises real temporary SQLite databases, real accounts.yaml and warmup_sources.yaml files, real
loop.post_stage, loop.plan_posts, post.post, and warmup entry points, with only the website upload
driver, HTTP transport, yt_dlp lookup, and clock replaced by local stand-ins.
"""
from __future__ import annotations

import contextlib
import json
import re
import sys
import tempfile
import threading
import time
import types
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from conftest import install_accepting_campaign_status, make_campaign
from loopclock import FakeClock

UTC = timezone.utc
START = date(2026, 12, 22)
SEED = 20261228
PLATFORMS = ("youtube", "tiktok", "instagram")
POLICY = (
    "https://example.com/clipping-policy",
    "You may cut clips from our videos and post them on your own channel.",
)


def video_url(tag: str) -> str:
    vid = (re.sub(r"[^A-Za-z0-9_-]", "", tag) + "00000000000")[:11]
    return f"https://www.youtube.com/watch?v={vid}"


def make_account_entry(
    account_id: str,
    platform: str = "youtube",
    *,
    schedule_start: str | None = START.isoformat(),
    daily_cap: int = 4,
    min_gap_minutes: int = 180,
    active_hours: str = "08:00-22:00",
    paid_per_day: int = 2,
    created_at: str = "2026-12-20",
    handle: str | None = None,
    channel_id: str | None = None,
    active: bool = True,
    posting: bool = True,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": account_id,
        "platform": platform,
        "handle": handle or f"{account_id}_handle",
        "niche": "podcasts",
        "created_at": created_at,
        "active_hours": active_hours,
        "daily_cap": daily_cap,
        "min_gap_minutes": min_gap_minutes,
        "paid_per_day": paid_per_day,
        "active": active,
        "posting": posting,
    }
    if schedule_start is not None:
        entry["schedule_start"] = schedule_start
    if platform == "youtube":
        entry["channel_id"] = channel_id or ("UC" + (re.sub(r"\W", "", account_id) + "0" * 22)[:22])
    return entry


@dataclass
class RecordedUpload:
    platform: str
    account_id: str
    caption: str
    is_paid: bool
    when: datetime
    post_url: str


class LocalWebsiteStandIn:
    """Stand-in for YouTube, TikTok, and Instagram web upload drivers at the outermost browser boundary."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.uploads: list[RecordedUpload] = []
        self._lock = threading.Lock()
        self._counter = 0
        self.before_mark_unknown: Any = None  # optional hook(platform, caption)

    def _finish(self, platform: str, account_id: str, caption: str, is_paid: bool, mark_unknown) -> Any:
        from autoclip.post.browser import Outcome

        if self.before_mark_unknown is not None:
            self.before_mark_unknown(platform, account_id, caption)
        if mark_unknown is not None:
            mark_unknown()
        with self._lock:
            self._counter += 1
            n = self._counter
            if platform == "youtube":
                pid = f"ytwu{n:07d}"
                url = f"https://www.youtube.com/shorts/{pid}"
            elif platform == "tiktok":
                pid = f"741100000000{n:07d}"
                url = f"https://www.tiktok.com/@acct/video/{pid}"
            else:
                pid = f"igwu{n:07d}"
                url = f"https://www.instagram.com/reel/{pid}/"
            self.uploads.append(
                RecordedUpload(
                    platform=platform,
                    account_id=account_id,
                    caption=caption,
                    is_paid=bool(is_paid),
                    when=self.clock.now(),
                    post_url=url,
                )
            )
            return Outcome(post_url=url, post_id=pid, notes=[])


class WarmupEnv:
    """Real AUTOCLIP_HOME + SQLite DB + accounts.yaml + warmup_sources.yaml on a FakeClock."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        accounts: list[dict[str, Any]],
        *,
        settings_extra: dict[str, Any] | None = None,
        start_utc: datetime = datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
    ) -> None:
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.home = tmp_path / "autoclip_home"
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "logs").mkdir(exist_ok=True)
        pub_home = tmp_path / "pub_home"
        pub_home.mkdir(exist_ok=True)
        pub_repo = tmp_path / "pub_repo"
        pub_repo.mkdir(exist_ok=True)

        monkeypatch.setenv("AUTOCLIP_HOME", str(self.home))
        monkeypatch.setenv("PUBLIKCLIP_HOME", str(pub_home))
        monkeypatch.setenv("PUBLIKCLIP_REPO", str(pub_repo))

        cfg_settings = {
            "timezone": "UTC",
            "min_gap_between_posts_min": 15,
            "block_hours": 48,
            "publikclip_repo": str(pub_repo),
        }
        if settings_extra:
            cfg_settings.update(settings_extra)
        (self.home / "accounts.yaml").write_text(
            yaml.safe_dump({"settings": cfg_settings, "accounts": accounts}, sort_keys=False),
            encoding="utf-8",
        )

        self.clock = FakeClock(start_utc).install(monkeypatch)
        self.site = LocalWebsiteStandIn(self.clock)

        from autoclip import config, db, loop, post, warmup
        from autoclip.post import browser as B, instagram as ig, tiktok as tk, youtube as yt

        self.config = config
        self.db = db
        self.loop = loop
        self.post = post
        self.warmup = warmup

        install_accepting_campaign_status(monkeypatch)
        monkeypatch.setattr(post, "public_check", lambda url: True)
        monkeypatch.setattr(B, "pause", lambda *a, **k: None)
        monkeypatch.setattr(B, "presence", lambda *a, **k: None)
        monkeypatch.setattr(time, "sleep", lambda *a, **k: None)

        @contextlib.contextmanager
        def _fake_open_profile(profile_dir, **_kw):
            yield None, types.SimpleNamespace(account_id=Path(profile_dir).name)

        @contextlib.contextmanager
        def _fake_browser_locks(_home, _key, **_kw):
            yield

        monkeypatch.setattr(B, "open_profile", _fake_open_profile)
        monkeypatch.setattr(B, "browser_locks", _fake_browser_locks)
        monkeypatch.setattr(post, "open_profile", _fake_open_profile, raising=False)
        monkeypatch.setattr(post, "browser_locks", _fake_browser_locks, raising=False)

        def _yt_upload(ctx, page, *, video, title, description, cover=None, expected_channel=None,
                       evidence_dir=None, mark_unknown=None, paid_promotion=False, **kw):
            return self.site._finish(
                "youtube", getattr(page, "account_id", ""), f"{title}\n{description}",
                bool(paid_promotion), mark_unknown,
            )

        def _tk_upload(ctx, page, *, video_path, caption, expected_handle, is_paid=False,
                       mark_unknown=None, **kw):
            return self.site._finish(
                "tiktok", getattr(page, "account_id", ""), caption, bool(is_paid), mark_unknown,
            )

        def _ig_upload(ctx, page, *, video, caption, cover, expected_handle, evidence_dir,
                       mark_unknown, **kw):
            return self.site._finish(
                "instagram", getattr(page, "account_id", ""), caption, False, mark_unknown,
            )

        monkeypatch.setattr(yt, "upload_short", _yt_upload)
        monkeypatch.setattr(tk, "upload_video", _tk_upload)
        monkeypatch.setattr(ig, "upload_reel", _ig_upload)

        # Fake yt_dlp for note_channel
        self.channels: dict[str, dict[str, Any]] = {}

        class _FakeYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                info = env_self.channels.get(url)
                if info is None:
                    return {"channel": "Creator Channel", "uploader": "Creator Channel", "webpage_url": url}
                return dict(info)

        env_self = self
        fake_yt_dlp = types.ModuleType("yt_dlp")
        fake_yt_dlp.YoutubeDL = _FakeYDL
        monkeypatch.setitem(sys.modules, "yt_dlp", fake_yt_dlp)

        self.cfg = config.load(self.home)
        self.conn = db.connect(self.cfg)
        self.items: list[dict[str, Any]] = []
        self._n = 0
        self._campaigns: set[str] = set()

    def close(self) -> None:
        self.conn.close()

    def write_sources(self) -> None:
        (self.home / "warmup_sources.yaml").write_text(
            yaml.safe_dump(self.items, sort_keys=False),
            encoding="utf-8",
        )

    def add_source_item(
        self,
        *,
        person: str = "Jordan Hale",
        accounts: tuple[str, ...] = (),
        url: str | None = None,
        moment: tuple[float, float] = (100.0, 130.0),
        evidence: tuple[str, str] = POLICY,
        commercial_music: bool | None = False,
        title: str | None = None,
    ) -> dict[str, Any]:
        self._n += 1
        item: dict[str, Any] = {
            "person": person,
            "accounts": list(accounts),
            "url": url or video_url(f"wu{self._n:06d}"),
            "start": moment[0],
            "end": moment[1],
            "permission_url": evidence[0],
            "permission_quote": evidence[1],
            "why": "famous moment",
            "title": title or f"Famous interview moment {self._n}",
        }
        if commercial_music is not None:
            item["commercial_music"] = commercial_music
        self.items.append(item)
        self.write_sources()
        return item

    def _save_clip(
        self,
        cid: str,
        campaign_id: str,
        platform: str,
        moment: tuple[float, float],
        phash: str = "",
        caption: str | None = None,
    ) -> str:
        from autoclip.types import ClipRecord, Source

        clip_path = self.tmp / f"{cid}.mp4"
        clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode() * 64)
        self.db.save_source(self.conn, Source(campaign_id, str(clip_path) + ".src", f"sha-{cid}"))
        self.db.save_clip(
            self.conn,
            ClipRecord(
                id=cid,
                campaign_id=campaign_id,
                source_sha256=f"sha-{cid}",
                path=str(clip_path),
                duration_s=float(moment[1] - moment[0]),
                score=85.0,
                best_platform=platform,
                originality=["context_card"],
                caption_preset="bold",
                card_style="a",
                phash=phash,
                caption_text=caption or f"Story highlight {cid} with context",
                title=f"Highlight {cid}",
                hashtags=["#podcast", "#story"],
                segments=[{"start": float(moment[0]), "end": float(moment[1])}],
            ),
        )
        return str(clip_path)

    def add_warmup(
        self,
        account_id: str,
        *,
        platform: str,
        person: str = "Jordan Hale",
        url: str | None = None,
        moment: tuple[float, float] = (100.0, 130.0),
        evidence: tuple[str, str] = POLICY,
        phash: str = "",
        commercial_music: bool | None = False,
        listed: bool = True,
    ) -> str:
        self._n += 1
        cid = f"w{self._n:04d}"
        src_url = url or video_url(f"wuv{self._n:05d}")
        if listed:
            from autoclip.sourceage import video_id

            matching = [
                it for it in self.items
                if (video_id(it["url"]), it.get("start"), it.get("end")) == (video_id(src_url), moment[0], moment[1])
            ]
            if matching:
                matching[0]["accounts"] = sorted({*matching[0]["accounts"], account_id})
                self.write_sources()
            else:
                self.add_source_item(
                    person=person,
                    accounts=(account_id,),
                    url=src_url,
                    moment=moment,
                    evidence=evidence,
                    commercial_music=commercial_music,
                )
            for loaded in self.warmup.load_items(self.cfg, self.clock.now())[0]:
                if video_id(loaded.url) == video_id(src_url) and (loaded.start, loaded.end) == moment:
                    src_url = loaded.url
                    break
        self._save_clip(cid, "", platform, moment, phash=phash)
        self.conn.execute(
            "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, "
            "permission_url, permission_quote, why, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                account_id,
                f"item-{cid}",
                person,
                src_url,
                json.dumps([[moment[0], moment[1]]]),
                evidence[0],
                evidence[1],
                "famous moment",
                self.clock.now().isoformat(),
            ),
        )
        self.conn.commit()
        return cid

    def add_paid(self, platform: str, campaign_id: str = "cr-wu") -> str:
        self._n += 1
        cid = f"p{self._n:04d}"
        if campaign_id not in self._campaigns:
            self._campaigns.add(campaign_id)
            self.db.save_campaign(
                self.conn,
                make_campaign(
                    id=campaign_id,
                    url=f"https://www.contentrewards.example/c/{campaign_id}",
                    title=f"Campaign {campaign_id}",
                    platforms=["youtube", "tiktok", "instagram"],
                    cpm_by_platform={"youtube": 3.0, "tiktok": 3.0, "instagram": 3.0},
                    ends_at="2027-06-01T00:00:00+00:00",
                ),
                "picked",
            )
        self._save_clip(cid, campaign_id, platform, (0.0, 30.0))
        return cid

    def tick(self, when: datetime) -> None:
        self.clock.set(when)
        self.loop.post_stage(self.conn, self.cfg)

    def play_local_day(self, local_day: date, tz_name: str = "UTC", step_minutes: int = 30) -> None:
        tz = ZoneInfo(tz_name)
        cur = datetime(local_day.year, local_day.month, local_day.day, 0, 5, tzinfo=tz)
        end = cur + timedelta(hours=23, minutes=50)
        while cur <= end:
            self.tick(cur.astimezone(UTC))
            cur += timedelta(minutes=step_minutes)

    def posted_rows(self, account_id: str | None = None, local_day: date | None = None, tz_name: str = "UTC") -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT p.id, p.clip_id, p.account_id, p.platform, p.status, p.posted_at, "
            "CASE WHEN w.clip_id IS NOT NULL THEN 'warmup' ELSE 'paid' END AS kind "
            "FROM posts p LEFT JOIN warmups w ON w.clip_id = p.clip_id "
            "WHERE p.status IN ('published', 'unknown', 'lost') ORDER BY p.id"
        ).fetchall()
        tz = ZoneInfo(tz_name)
        out = []
        for r in rows:
            d = dict(r)
            if account_id is not None and d["account_id"] != account_id:
                continue
            dt = datetime.fromisoformat(d["posted_at"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            local_dt = dt.astimezone(tz)
            if local_day is not None and local_dt.date() != local_day:
                continue
            d["local_dt"] = local_dt
            d["utc_dt"] = dt.astimezone(UTC)
            out.append(d)
        return out

    def kinds_on(self, account_id: str, local_day: date, tz_name: str = "UTC") -> list[str]:
        return [r["kind"] for r in self.posted_rows(account_id, local_day, tz_name)]

    def needs_you_lines(self) -> list[str]:
        p = self.home / "logs" / "needs-you.md"
        if not p.exists():
            return []
        return [line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip().startswith("- ")]


# ==============================================================================
# WU1: New-account schedule on YouTube, TikTok, and Instagram
# ==============================================================================


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu1_day_by_day_schedule_days_0_to_7_per_platform(tmp_path, monkeypatch, platform):
    """WU1: Day 0 posts nothing; days 1-3 allow up to 2 warm-ups and 0 paid;
    days 4-5 allow up to 1 warm-up and 1 paid; day 6 onward allows paid only."""
    acct_id = f"{platform[:2]}_new1"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(acct_id, platform, active_hours="08:00-22:00", daily_cap=4, paid_per_day=2)],
        settings_extra={"timezone": "UTC", "min_gap_between_posts_min": 15},
    )
    try:
        for i in range(12):
            env.add_warmup(acct_id, platform=platform, moment=(10.0 + i * 70, 40.0 + i * 70))
        for _ in range(12):
            env.add_paid(platform)

        # Day 0 (before schedule_start): nothing may go out
        day0 = START - timedelta(days=1)
        env.play_local_day(day0)
        assert env.kinds_on(acct_id, day0) == []

        # Days 1 to 3: 2 warm-ups, 0 paid
        for offset in (0, 1, 2):
            d = START + timedelta(days=offset)
            env.play_local_day(d)
            assert env.kinds_on(acct_id, d) == ["warmup", "warmup"], f"{platform} day {offset + 1}"

        # Days 4 and 5: 1 warm-up and 1 paid
        for offset in (3, 4):
            d = START + timedelta(days=offset)
            env.play_local_day(d)
            assert sorted(env.kinds_on(acct_id, d)) == ["paid", "warmup"], f"{platform} day {offset + 1}"

        # Days 6 and 7: paid only, zero warm-ups
        for offset in (5, 6):
            d = START + timedelta(days=offset)
            env.play_local_day(d)
            kinds = env.kinds_on(acct_id, d)
            assert kinds and set(kinds) == {"paid"} and len(kinds) <= 2, f"{platform} day {offset + 1}: {kinds}"
    finally:
        env.close()


def test_wu1_unsupported_platform_refused_with_no_copyright_check(tmp_path, monkeypatch):
    """WU1 preamble: warm-ups apply only to youtube, tiktok, and instagram; any other platform is refused."""
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry("x_acct", "x", active_hours="08:00-22:00")],
    )
    try:
        assert env.warmup.WARMUP_PLATFORMS == frozenset({"youtube", "tiktok", "instagram"})
        env.add_warmup("x_acct", platform="x")
        env.clock.set(datetime(2026, 12, 22, 12, 0, tzinfo=UTC))
        acct = env.cfg.accounts[0]

        assert env.warmup.pick_job(env.conn, env.cfg, env.clock.now()) is None
        reason = env.warmup.not_due(env.conn, env.cfg, acct, env.clock.now())
        assert reason is not None
        assert env.warmup.NO_COPYRIGHT_CHECK.format("x") in reason
        assert env.warmup._slots(env.conn, env.cfg, acct, env.clock.now()) == []

        env.play_local_day(START)
        assert env.kinds_on("x_acct", START) == []
    finally:
        env.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu1_daily_cap_wins_over_schedule_in_posting_and_slot_planning(tmp_path, monkeypatch, platform):
    """WU1: daily_cap wins over schedule targets in both posting (pacing/not_due) and warmup._slots."""
    acct_id = f"{platform[:2]}_cap1"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(acct_id, platform, daily_cap=1, active_hours="08:00-22:00")],
    )
    try:
        for i in range(6):
            env.add_warmup(acct_id, platform=platform, moment=(10.0 + i * 70, 40.0 + i * 70))
        for _ in range(4):
            env.add_paid(platform)

        env.clock.set(datetime(2026, 12, 22, 9, 0, tzinfo=UTC))
        acct = env.cfg.accounts[0]
        slots = env.warmup._slots(env.conn, env.cfg, acct, env.clock.now())
        assert slots, "expected at least one slot planned when daily_cap=1"
        assert all(need <= 1 for _day, need in slots), f"daily_cap=1 violated in _slots: {slots}"

        # Day 1: target is 2 warm-ups, daily_cap=1 -> only 1 warm-up goes out
        env.play_local_day(START)
        assert env.kinds_on(acct_id, START) == ["warmup"]

        # Day 4: target is 1 warm-up + 1 paid, daily_cap=1 -> at most 1 post total
        day4 = START + timedelta(days=3)
        env.play_local_day(day4)
        assert len(env.kinds_on(acct_id, day4)) == 1
    finally:
        env.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu1_account_gap_and_active_hours_win_over_schedule_targets(tmp_path, monkeypatch, platform):
    """WU1: account_gap_minutes and active_hours win over schedule targets."""
    acct_id = f"{platform[:2]}_tight"
    # 120-minute active window (10:00-12:00) with 180-minute account gap can fit at most 1 post per day
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(acct_id, platform, daily_cap=4, min_gap_minutes=180, active_hours="10:00-12:00")],
    )
    try:
        for i in range(4):
            env.add_warmup(acct_id, platform=platform, moment=(10.0 + i * 70, 40.0 + i * 70))

        # Before active_hours (09:30 UTC): not_due refuses and nothing posts
        env.tick(datetime(2026, 12, 22, 9, 30, tzinfo=UTC))
        assert env.kinds_on(acct_id, START) == []
        assert env.warmup.not_due(env.conn, env.cfg, env.cfg.accounts[0], env.clock.now()) is not None

        # Play entire day 1: only 1 post fits inside 10:00-12:00 with a 180-min gap
        env.play_local_day(START, step_minutes=15)
        rows = env.posted_rows(acct_id, START)
        assert len(rows) == 1
        assert 10 <= rows[0]["local_dt"].hour < 12

        # After active_hours (12:30 UTC): still refused
        env.tick(datetime(2026, 12, 22, 12, 30, tzinfo=UTC))
        assert len(env.posted_rows(acct_id, START)) == 1
    finally:
        env.close()


def test_wu1_midnight_and_timezone_edges_la_and_tokyo(tmp_path, monkeypatch):
    """WU1: schedule day boundaries, active_hours, and day-phase flips follow the pacing timezone, not UTC."""
    # Case 1: America/Los_Angeles (UTC-8 in December), schedule_start=2026-12-22, active_hours=22:00-23:55
    la_dir = tmp_path / "la"
    la_dir.mkdir()
    env_la = WarmupEnv(
        la_dir,
        monkeypatch,
        [make_account_entry("tt_la", "tiktok", active_hours="22:00-23:55", daily_cap=2)],
        settings_extra={"timezone": "America/Los_Angeles", "min_gap_between_posts_min": 15},
    )
    try:
        for i in range(4):
            env_la.add_warmup("tt_la", platform="tiktok", moment=(10.0 + i * 70, 40.0 + i * 70))

        # 2026-12-22T07:50Z is 2026-12-21 23:50 LA (day 0 in LA even though UTC is already Dec 22!)
        env_la.tick(datetime(2026, 12, 22, 7, 50, tzinfo=UTC))
        assert env_la.posted_rows("tt_la") == []

        # 2026-12-22T08:05Z is 2026-12-22 00:05 LA (day 1, but outside active_hours 22:00-23:55)
        env_la.tick(datetime(2026, 12, 22, 8, 5, tzinfo=UTC))
        assert env_la.posted_rows("tt_la") == []

        # Step across the entire LA window 2026-12-22 22:00-23:55 LA (2026-12-23T06:00Z-07:55Z, already Dec 23 UTC)
        # so every permitted pacing jitter and day-plan offset inside the window is covered.
        la_tz = ZoneInfo("America/Los_Angeles")
        cur = datetime(2026, 12, 22, 22, 0, tzinfo=la_tz)
        end = datetime(2026, 12, 22, 23, 55, tzinfo=la_tz)
        while cur <= end:
            env_la.tick(cur.astimezone(UTC))
            cur += timedelta(minutes=10)
        all_rows = env_la.posted_rows("tt_la", tz_name="America/Los_Angeles")
        # Window is 115 min < 180 min account gap, so exactly 1 warm-up fits on LA day 1.
        assert [r["kind"] for r in all_rows] == ["warmup"]
        for r in all_rows:
            assert r["local_dt"].date() == date(2026, 12, 22)
            t_min = r["local_dt"].hour * 60 + r["local_dt"].minute
            assert 22 * 60 <= t_min <= 23 * 60 + 55, f"posted outside LA window: {r['local_dt']}"
    finally:
        env_la.close()

    # Case 2: Asia/Tokyo (UTC+9), day 3 -> day 4 and day 5 -> day 6 flips happen at 15:00 UTC!
    tyo_dir = tmp_path / "tyo"
    tyo_dir.mkdir()
    env_tyo = WarmupEnv(
        tyo_dir,
        monkeypatch,
        [make_account_entry("ig_tyo", "instagram", active_hours="00:00-23:59", daily_cap=4)],
        settings_extra={"timezone": "Asia/Tokyo", "min_gap_between_posts_min": 15},
    )
    try:
        for i in range(6):
            env_tyo.add_warmup("ig_tyo", platform="instagram", moment=(10.0 + i * 70, 40.0 + i * 70))
        for _ in range(6):
            env_tyo.add_paid("instagram")

        # Day 5 in Tokyo is 2026-12-26 (ends at 2026-12-26T15:00Z).
        # Tick inside the last 25 minutes of Dec 26 JST (day 5): a warm-up is still due.
        for minute in (30, 40, 50):
            env_tyo.tick(datetime(2026, 12, 26, 14, minute, tzinfo=UTC))
        assert env_tyo.kinds_on("ig_tyo", date(2026, 12, 26), tz_name="Asia/Tokyo") == ["warmup"]

        # Step across 2026-12-26T18:05Z..19:05Z (= Dec 27 03:05..04:05 JST, day 6 in Tokyo while still Dec 26 UTC),
        # covering the full 180 min account gap + up to 20 min pacing jitter: warm-ups have ended -> paid only!
        for offset_min in (0, 15, 30, 45, 60):
            env_tyo.tick(datetime(2026, 12, 26, 18, 5, tzinfo=UTC) + timedelta(minutes=offset_min))
        assert env_tyo.kinds_on("ig_tyo", date(2026, 12, 27), tz_name="Asia/Tokyo") == ["paid"]
    finally:
        env_tyo.close()

    # Case 2b: Clean Tokyo account first ticked on Dec 27 JST (day 6) while UTC is still Dec 26 (day 5).
    # With no prior warm-up on Dec 26, using UTC for the warm-up day would wrongly post a warm-up here.
    tyo_d6_dir = tmp_path / "tyo_d6"
    tyo_d6_dir.mkdir()
    env_tyo_d6 = WarmupEnv(
        tyo_d6_dir,
        monkeypatch,
        [make_account_entry("ig_tyo_d6", "instagram", active_hours="00:00-23:59", daily_cap=4)],
        settings_extra={"timezone": "Asia/Tokyo", "min_gap_between_posts_min": 15},
    )
    try:
        for i in range(4):
            env_tyo_d6.add_warmup("ig_tyo_d6", platform="instagram", moment=(10.0 + i * 70, 40.0 + i * 70))
        for _ in range(4):
            env_tyo_d6.add_paid("instagram")

        # 2026-12-26T16:15Z..17:15Z = 2026-12-27 01:15..02:15 JST (day 6 in Tokyo, still Dec 26 = day 5 in UTC).
        for offset_min in (0, 15, 30, 45, 60):
            env_tyo_d6.tick(datetime(2026, 12, 26, 16, 15, tzinfo=UTC) + timedelta(minutes=offset_min))
        assert env_tyo_d6.kinds_on("ig_tyo_d6", date(2026, 12, 27), tz_name="Asia/Tokyo") == ["paid"]
    finally:
        env_tyo_d6.close()


@seed(SEED)
@settings(
    max_examples=24,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(PLATFORMS),
    tz_name=st.sampled_from(["UTC", "America/Los_Angeles", "America/New_York", "Asia/Tokyo"]),
    day_offset=st.integers(min_value=-1, max_value=7),
    daily_cap=st.integers(min_value=1, max_value=3),
    start_hour=st.integers(min_value=6, max_value=12),
    window_hours=st.integers(min_value=2, max_value=10),
)
def test_wu1_property_schedule_caps_gaps_and_active_hours(
    monkeypatch, platform, tz_name, day_offset, daily_cap, start_hour, window_hours
):
    """WU1 property: for any platform, timezone, schedule day, daily_cap, and active window,
    actual posts and planned warm-up slots obey schedule targets, daily_cap, active_hours, and account gap."""
    end_hour = min(23, start_hour + window_hours)
    active_hours = f"{start_hour:02d}:00-{end_hour:02d}:00"
    target_day = START + timedelta(days=day_offset)

    with tempfile.TemporaryDirectory() as td:
        env = WarmupEnv(
            Path(td),
            monkeypatch,
            [make_account_entry("acct_p", platform, daily_cap=daily_cap, min_gap_minutes=180, active_hours=active_hours)],
            settings_extra={"timezone": tz_name, "min_gap_between_posts_min": 15},
        )
        try:
            for i in range(4):
                env.add_warmup("acct_p", platform=platform, moment=(10.0 + i * 70, 40.0 + i * 70))
            for _ in range(4):
                env.add_paid(platform)

            # Check _slots before posting on target_day
            tz = ZoneInfo(tz_name)
            env.clock.set(datetime(target_day.year, target_day.month, target_day.day, start_hour, 5, tzinfo=tz).astimezone(UTC))
            slots = env.warmup._slots(env.conn, env.cfg, env.cfg.accounts[0], env.clock.now())
            for slot_day, need in slots:
                d_num = (slot_day - START).days + 1
                max_wu = 2 if 1 <= d_num <= 3 else (1 if 4 <= d_num <= 5 else 0)
                assert 0 < need <= min(max_wu, daily_cap), f"WU1 _slots violation on {slot_day}: need={need}, cap={daily_cap}"

            env.play_local_day(target_day, tz_name=tz_name, step_minutes=45)
            rows = env.posted_rows("acct_p", target_day, tz_name=tz_name)
            w_count = sum(1 for r in rows if r["kind"] == "warmup")
            p_count = sum(1 for r in rows if r["kind"] == "paid")

            day_num = day_offset + 1
            if day_num < 1:
                exp_w, exp_p = 0, 0
            elif day_num <= 3:
                exp_w, exp_p = 2, 0
            elif day_num <= 5:
                exp_w, exp_p = 1, 1
            else:
                exp_w, exp_p = 0, 2

            assert w_count <= min(exp_w, daily_cap)
            assert p_count <= min(exp_p, daily_cap)
            assert len(rows) <= daily_cap

            for r in rows:
                t_min = r["local_dt"].hour * 60 + r["local_dt"].minute
                assert start_hour * 60 <= t_min <= end_hour * 60, f"post outside active_hours {active_hours}: {r['local_dt']}"

            for a_row, b_row in zip(rows, rows[1:]):
                gap_min = (b_row["utc_dt"] - a_row["utc_dt"]).total_seconds() / 60.0
                assert gap_min >= 180.0 - 1e-6, f"account gap violated: {gap_min}m"
        finally:
            env.close()


# ==============================================================================
# WU4: No shared moment across accounts & no two accounts posting at same moment
# ==============================================================================


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu4_no_shared_source_moment_or_phash_across_accounts_same_platform(tmp_path, monkeypatch, platform):
    """WU4: Two accounts on the same platform must never post overlapping source moments or matching perceptual hashes."""
    a1, a2 = f"{platform[:2]}_one", f"{platform[:2]}_two"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(a1, platform), make_account_entry(a2, platform)],
        settings_extra={"timezone": "UTC", "min_gap_between_posts_min": 15},
    )
    try:
        shared_url = video_url("shared00001")
        # Overlapping moments on same video: [100, 130] and [115, 145]
        c1 = env.add_warmup(a1, platform=platform, url=shared_url, moment=(100.0, 130.0), phash="aabbccdd11223344")
        c2 = env.add_warmup(a2, platform=platform, url=shared_url, moment=(115.0, 145.0), phash="ff00ff0011223344")
        # Different video URL but identical perceptual hash (reupload of same footage)
        c3 = env.add_warmup(a2, platform=platform, url=video_url("reup0000002"), moment=(20.0, 50.0), phash="aabbccdd11223344")

        env.tick(datetime(2026, 12, 22, 10, 0, tzinfo=UTC))
        first_posted = env.posted_rows()
        assert len(first_posted) == 1
        winner = first_posted[0]["account_id"]
        loser = a2 if winner == a1 else a1
        loser_acct = next(a for a in env.cfg.accounts if a.id == loser)

        # Wait past machine gap (10:30 UTC): loser must STILL be blocked on overlapping moment and same phash
        env.clock.set(datetime(2026, 12, 22, 10, 30, tzinfo=UTC))
        if winner == a1:
            assert env.warmup.not_due(env.conn, env.cfg, loser_acct, env.clock.now(), clip_id=c2) is not None
            assert env.warmup.not_due(env.conn, env.cfg, loser_acct, env.clock.now(), clip_id=c3) is not None
        else:
            assert env.warmup.not_due(env.conn, env.cfg, loser_acct, env.clock.now(), clip_id=c1) is not None

        env.play_local_day(START)
        posted_ids = {r["clip_id"] for r in env.posted_rows()}
        assert not ({c1, c2} <= posted_ids), "WU4 violated: overlapping source moments both posted"
        assert not ({c1, c3} <= posted_ids), "WU4 violated: matching phash clips both posted"
    finally:
        env.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu4_no_two_accounts_post_at_same_wall_clock_moment_on_same_platform(tmp_path, monkeypatch, platform):
    """WU4: Two accounts on the same platform with distinct warm-ups must respect min_gap_between_posts_min."""
    a1, a2 = f"{platform[:2]}_gap1", f"{platform[:2]}_gap2"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(a1, platform), make_account_entry(a2, platform)],
        settings_extra={"timezone": "UTC", "min_gap_between_posts_min": 45},
    )
    try:
        env.add_warmup(a1, platform=platform, moment=(10.0, 40.0))
        env.add_warmup(a2, platform=platform, moment=(200.0, 230.0))

        # At 10:00 UTC: at most ONE account may post in this tick
        env.tick(datetime(2026, 12, 22, 10, 0, tzinfo=UTC))
        assert len(env.posted_rows()) == 1

        # At 10:20 UTC (only 20 min later < 45 min): second account must NOT post
        env.tick(datetime(2026, 12, 22, 10, 20, tzinfo=UTC))
        assert len(env.posted_rows()) == 1

        # Direct not_due check for waiting account at 10:44 UTC must still refuse
        posted_acct = env.posted_rows()[0]["account_id"]
        other_acct = next(a for a in env.cfg.accounts if a.id != posted_acct)
        assert env.warmup.not_due(env.conn, env.cfg, other_acct, datetime(2026, 12, 22, 10, 44, tzinfo=UTC)) is not None

        # After 45 min (+ pacing jitter up to 20 min): second account posts, still >= 45 min after first
        for minute in (46, 55, 65, 75):
            env.tick(datetime(2026, 12, 22, 10, 0, tzinfo=UTC) + timedelta(minutes=minute))
        rows = env.posted_rows()
        assert len(rows) == 2
        gap_min = (rows[1]["utc_dt"] - rows[0]["utc_dt"]).total_seconds() / 60.0
        assert gap_min >= 45.0
    finally:
        env.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu4_two_concurrent_workers_racing_same_instant_only_one_publishes(tmp_path, monkeypatch, platform):
    """WU4 race test: two concurrent workers calling post.post at the exact same instant on two accounts
    on the same platform synchronize right before mark_unknown() (BEGIN IMMEDIATE). Strictly one publishes."""
    a1, a2 = f"{platform[:2]}_race1", f"{platform[:2]}_race2"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(a1, platform), make_account_entry(a2, platform)],
        settings_extra={"timezone": "UTC", "min_gap_between_posts_min": 30},
        start_utc=datetime(2026, 12, 22, 11, 0, tzinfo=UTC),
    )
    try:
        c1 = env.add_warmup(a1, platform=platform, moment=(10.0, 40.0))
        c2 = env.add_warmup(a2, platform=platform, moment=(200.0, 230.0))
        p1 = env.conn.execute("SELECT path FROM clips WHERE id=?", (c1,)).fetchone()[0]
        p2 = env.conn.execute("SELECT path FROM clips WHERE id=?", (c2,)).fetchone()[0]

        barrier = threading.Barrier(2, timeout=10.0)
        env.site.before_mark_unknown = lambda _plat, _acct, _cap: barrier.wait()

        results: list[Any] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        for aid_w, cid_w in ((a1, c1), (a2, c2)):
            env.conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?, 'pending')",
                (cid_w, aid_w, platform, f"{cid_w}:{aid_w}"),
            )
        env.conn.commit()

        def worker(acct_id: str, cid: str, video_path: str) -> None:
            try:
                r = env.post.post(
                    env.cfg,
                    platform,
                    acct_id,
                    video_path,
                    f"Race clip {cid}",
                    ["#podcast"],
                    None,
                    f"{cid}:{acct_id}",
                )
                with res_lock:
                    results.append((acct_id, r))
            except BaseException as exc:
                with res_lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker, args=(a1, c1, p1))
        t2 = threading.Thread(target=worker, args=(a2, c2, p2))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)

        assert not errors, f"Worker raised unexpected exception: {errors}"
        assert len(results) == 2
        published = [r for _a, r in results if r.status in ("published", "unknown")]
        refused = [r for _a, r in results if r.status == "failed_safe"]
        assert len(published) == 1, f"WU4 race violated on {platform}: {results}"
        assert len(refused) == 1, f"WU4 race loser not safely refused on {platform}: {results}"
        assert env.warmup.NOT_DUE in (refused[0].error or ""), f"unexpected loser error: {refused[0].error}"
        assert len(env.posted_rows()) == 1
    finally:
        env.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu4_two_concurrent_workers_racing_same_source_moment_only_one_publishes(tmp_path, monkeypatch, platform):
    """WU4 race test: even with min_gap_between_posts_min=0, when Worker 2 commits the same source moment
    on a second SQLite connection in the TOCTOU window after Worker 1's unlocked check and before
    Worker 1's BEGIN IMMEDIATE, the atomic re-check inside BEGIN IMMEDIATE refuses Worker 1."""
    a1, a2 = f"{platform[:2]}_m1", f"{platform[:2]}_m2"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(a1, platform), make_account_entry(a2, platform)],
        settings_extra={"timezone": "UTC", "min_gap_between_posts_min": 0},
        start_utc=datetime(2026, 12, 22, 11, 0, tzinfo=UTC),
    )
    try:
        same_url = video_url("racemoment1")
        c1 = env.add_warmup(a1, platform=platform, url=same_url, moment=(50.0, 80.0))
        c2 = env.add_warmup(a2, platform=platform, url=same_url, moment=(60.0, 90.0))
        p1_path = env.conn.execute("SELECT path FROM clips WHERE id=?", (c1,)).fetchone()[0]

        # Only Worker 1's pending row exists when Worker 1 starts
        env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?, 'pending')",
            (c1, a1, platform, f"{c1}:{a1}"),
        )
        env.conn.commit()

        # In the exact TOCTOU window right after Worker 1's unlocked not_due() returns None,
        # Worker 2 runs on a separate thread + SQLite connection and publishes c2 (same moment).
        raced = {"done": False}
        w2_results: list[Any] = []
        orig_not_due = env.warmup.not_due

        def _inject_worker2(*a, **kw):
            res = orig_not_due(*a, **kw)
            if res is None and not raced["done"]:
                raced["done"] = True

                def _worker2():
                    # Separate worker commits c2 (same moment on a2) right before Worker 1 enters BEGIN IMMEDIATE
                    c2_conn = env.db.connect(env.cfg)
                    try:
                        c2_conn.execute(
                            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
                            "VALUES (?,?,?,?, 'published', ?, ?)",
                            (c2, a2, platform, f"{c2}:{a2}", f"https://example.com/{platform}/raced", env.clock.now().isoformat()),
                        )
                        c2_conn.commit()
                        w2_results.append("published")
                    finally:
                        c2_conn.close()

                t2 = threading.Thread(target=_worker2)
                t2.start()
                t2.join(timeout=15.0)
            return res

        monkeypatch.setattr(env.warmup, "not_due", _inject_worker2)

        r1 = env.post.post(
            env.cfg, platform, a1, p1_path, f"Moment race {c1}", ["#podcast"], None, f"{c1}:{a1}"
        )
        assert raced["done"] and w2_results == ["published"], f"Worker 2 did not execute during TOCTOU window (r1={r1})"
        assert r1.status == "failed_safe", f"WU4 same-moment TOCTOU race violated on {platform}: Worker 1 published despite Worker 2 commit ({r1})"
        assert env.warmup.NOT_DUE in (r1.error or ""), f"unexpected Worker 1 error: {r1.error}"
        assert len(env.posted_rows()) == 1
    finally:
        env.close()


_FAR_PHASHES = (
    "0000000000000000",
    "0f0f0f0f0f0f0f0f",
    "3333333333333333",
    "5555555555555555",
    "f0f0f0f0f0f0f0f0",
    "aaaaaaaaaaaaaaaa",
    "cccccccccccccccc",
    "ffffffffffffffff",
)


def _phash_hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def _flip_low_bits(hex_hash: str, n_bits: int) -> str:
    return f"{int(hex_hash, 16) ^ ((1 << n_bits) - 1):016x}"


@seed(SEED)
@settings(
    max_examples=24,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(PLATFORMS),
    machine_gap=st.integers(min_value=10, max_value=45),
    case=st.sampled_from([
        "diff_source_lookalike",
        "same_source_overlap",
        "same_source_disjoint_shared_phash",
    ]),
    base_start=st.integers(min_value=0, max_value=150),
    overlap_shift=st.integers(min_value=0, max_value=29),
    disjoint_gap=st.integers(min_value=31, max_value=100),
    near_bits=st.sampled_from([0, 0, 1, 2, 3, 4, 5, 6]),
    extra_starts=st.lists(st.integers(min_value=0, max_value=200), min_size=1, max_size=2),
)
def test_wu4_property_no_moment_overlap_or_wall_clock_collision(
    monkeypatch, platform, machine_gap, case, base_start, overlap_shift, disjoint_gap, near_bits, extra_starts
):
    """WU4 property:
    - Different source videos with shared or near perceptual hash (Hamming <= 6) never both post.
    - Same source video with intersecting time ranges never both post.
    - Same source video with shared perceptual hash and separate time ranges is allowed to post both.
    - All posted warm-ups across accounts on a platform respect min_gap_between_posts_min.
    """
    with tempfile.TemporaryDirectory() as td:
        a1, a2 = "wu4_a", "wu4_b"
        env = WarmupEnv(
            Path(td),
            monkeypatch,
            [make_account_entry(a1, platform), make_account_entry(a2, platform)],
            settings_extra={"timezone": "UTC", "min_gap_between_posts_min": machine_gap},
        )
        try:
            shared_url = video_url("wu4prop0001")
            meta: dict[str, tuple[str, float, float, str]] = {}
            s0 = float(base_start)
            if case == "diff_source_lookalike":
                u0, u1 = video_url("wu4looka001"), video_url("wu4lookb002")
                ph0 = _FAR_PHASHES[0]
                ph1 = _flip_low_bits(ph0, near_bits)
                c0 = env.add_warmup(a1, platform=platform, url=u0, moment=(s0, s0 + 30.0), phash=ph0)
                c1 = env.add_warmup(a2, platform=platform, url=u1, moment=(s0 + 50.0, s0 + 80.0), phash=ph1)
                meta[c0] = (u0, s0, s0 + 30.0, ph0)
                meta[c1] = (u1, s0 + 50.0, s0 + 80.0, ph1)
            elif case == "same_source_overlap":
                s1 = float(base_start + overlap_shift)
                ph0, ph1 = _FAR_PHASHES[0], _FAR_PHASHES[1]
                c0 = env.add_warmup(a1, platform=platform, url=shared_url, moment=(s0, s0 + 30.0), phash=ph0)
                c1 = env.add_warmup(a2, platform=platform, url=shared_url, moment=(s1, s1 + 30.0), phash=ph1)
                meta[c0] = (shared_url, s0, s0 + 30.0, ph0)
                meta[c1] = (shared_url, s1, s1 + 30.0, ph1)
            else:
                # Same source video, shared phash, non-intersecting ranges: both are allowed.
                s1 = float(base_start + disjoint_gap)
                ph0 = _FAR_PHASHES[0]
                c0 = env.add_warmup(a1, platform=platform, url=shared_url, moment=(s0, s0 + 30.0), phash=ph0)
                c1 = env.add_warmup(a2, platform=platform, url=shared_url, moment=(s1, s1 + 30.0), phash=ph0)
                meta[c0] = (shared_url, s0, s0 + 30.0, ph0)
                meta[c1] = (shared_url, s1, s1 + 30.0, ph0)

            if case != "same_source_disjoint_shared_phash":
                for idx, es in enumerate(extra_starts):
                    acct = a1 if idx % 2 == 0 else a2
                    u_ext = video_url(f"wu4ext{idx:05d}")
                    ph_ext = _FAR_PHASHES[idx + 2]
                    ce = env.add_warmup(acct, platform=platform, url=u_ext, moment=(float(es), float(es + 30)), phash=ph_ext)
                    meta[ce] = (u_ext, float(es), float(es + 30), ph_ext)

            env.play_local_day(START, step_minutes=15)
            rows = env.posted_rows()
            posted_ids = {r["clip_id"] for r in rows}

            # 1. Wall-clock spacing across all accounts on this platform
            for r1, r2 in zip(rows, rows[1:]):
                gap_min = (r2["utc_dt"] - r1["utc_dt"]).total_seconds() / 60.0
                assert gap_min >= machine_gap - 1e-6, f"wall-clock collision: {gap_min}m < {machine_gap}m"

            # 2. WU4 rule: same source checks intersecting ranges; different sources check shared/near phash
            for i in range(len(rows)):
                u1, s1, e1, ph1 = meta[rows[i]["clip_id"]]
                for j in range(i + 1, len(rows)):
                    u2, s2, e2, ph2 = meta[rows[j]["clip_id"]]
                    if u1 == u2:
                        overlap = min(e1, e2) > max(s1, s2)
                        assert not overlap, f"overlapping moments on same source posted: [{s1},{e1}] and [{s2},{e2}]"
                    else:
                        dist = _phash_hamming(ph1, ph2)
                        assert dist > 6, (
                            f"shared/near phash on different sources posted (dist={dist}): "
                            f"{rows[i]['clip_id']} ({ph1}) and {rows[j]['clip_id']} ({ph2})"
                        )

            # 3. Positive case: same source with shared phash and separate times must allow both clips
            if case == "same_source_disjoint_shared_phash":
                assert {c0, c1} <= posted_ids, (
                    f"WU4: same source with shared phash and separate times must allow both, got {posted_ids}"
                )
        finally:
            env.close()


# ==============================================================================
# WU5: Clear owner notice once per account per local day when warm-ups run out
# ==============================================================================


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu5_shortage_notice_once_per_account_per_local_day_across_midnight(tmp_path, monkeypatch, platform):
    """WU5: Missing warm-ups at posting time notify the owner in logs/needs-you.md in one plain sentence,
    deduplicated to once per account per local day, resetting after local midnight."""
    a1, a2 = f"{platform[:2]}_dry1", f"{platform[:2]}_dry2"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [
            make_account_entry(a1, platform, active_hours="00:00-23:59"),
            make_account_entry(a2, platform, active_hours="00:00-23:59"),
        ],
        settings_extra={"timezone": "America/Los_Angeles"},
    )
    try:
        # Day 1 in LA: 2026-12-22 10:00, 12:00, 15:00, 23:30 LA -> UTC is 18:00, 20:00, 23:00, and Dec 23 07:30Z
        for utc_dt in (
            datetime(2026, 12, 22, 18, 0, tzinfo=UTC),
            datetime(2026, 12, 22, 20, 0, tzinfo=UTC),
            datetime(2026, 12, 22, 23, 0, tzinfo=UTC),
            datetime(2026, 12, 23, 7, 30, tzinfo=UTC),  # still 2026-12-22 23:30 LA!
        ):
            env.tick(utc_dt)

        lines_day1 = env.needs_you_lines()
        a1_day1 = [ln for ln in lines_day1 if a1 in ln]
        a2_day1 = [ln for ln in lines_day1 if a2 in ln]
        assert len(a1_day1) == 1, f"expected 1 notice for {a1} on LA day 1, got {a1_day1}"
        assert len(a2_day1) == 1, f"expected 1 notice for {a2} on LA day 1, got {a2_day1}"
        for ln in a1_day1 + a2_day1:
            assert "Traceback" not in ln and "\n" not in ln

        # Cross LA midnight into Day 2 (2026-12-23 LA) and tick repeatedly across the day
        env.play_local_day(date(2026, 12, 23), tz_name="America/Los_Angeles", step_minutes=60)

        lines_day2 = env.needs_you_lines()
        assert len([ln for ln in lines_day2 if a1 in ln]) == 2, f"expected 1 new notice for {a1} on day 2: {lines_day2}"
        assert len([ln for ln in lines_day2 if a2 in ln]) == 2, f"expected 1 new notice for {a2} on day 2: {lines_day2}"
    finally:
        env.close()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_wu5_pick_job_notifies_once_per_local_day_when_sources_empty(tmp_path, monkeypatch, platform):
    """WU5: When warmup.pick_job runs out of reviewed sources for a needing account, it notifies the owner
    once per account per local day instead of silently doing nothing."""
    acct_id = f"{platform[:2]}_empty_src"
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry(acct_id, platform, active_hours="08:00-22:00")],
        settings_extra={"timezone": "UTC"},
    )
    try:
        env.write_sources()  # empty warmup_sources.yaml
        for hour in (9, 11, 14, 17):
            env.clock.set(datetime(2026, 12, 22, hour, 0, tzinfo=UTC))
            assert env.warmup.pick_job(env.conn, env.cfg, env.clock.now()) is None

        day1_lines = [ln for ln in env.needs_you_lines() if acct_id in ln]
        assert len(day1_lines) == 1, f"expected 1 shortage notice from pick_job on day 1, got {day1_lines}"

        # Next local day: notifies once again
        for hour in (9, 13):
            env.clock.set(datetime(2026, 12, 23, hour, 0, tzinfo=UTC))
            assert env.warmup.pick_job(env.conn, env.cfg, env.clock.now()) is None

        day2_lines = [ln for ln in env.needs_you_lines() if acct_id in ln]
        assert len(day2_lines) == 2, f"expected 2 total notices across 2 days, got {day2_lines}"
    finally:
        env.close()


def test_wu5_no_shortage_notice_on_paid_only_day_or_when_warmups_available(tmp_path, monkeypatch):
    """WU5: No warm-up shortage notice when the account is past day 5 (paid only) or has ready warm-ups."""
    env = WarmupEnv(
        tmp_path,
        monkeypatch,
        [make_account_entry("tt_ok", "tiktok", active_hours="08:00-22:00")],
        settings_extra={"timezone": "UTC"},
    )
    try:
        env.add_warmup("tt_ok", platform="tiktok", moment=(10.0, 40.0))
        env.tick(datetime(2026, 12, 22, 10, 0, tzinfo=UTC))
        assert env.needs_you_lines() == [], f"unexpected notice when warm-up was ready: {env.needs_you_lines()}"

        # Day 6 (paid-only phase): zero warm-ups left, must NOT emit a warm-up shortage notice
        env.tick(datetime(2026, 12, 27, 10, 0, tzinfo=UTC))
        assert not [ln for ln in env.needs_you_lines() if "warm-up" in ln.lower() or "warmup" in ln.lower()]
    finally:
        env.close()


@seed(SEED)
@settings(
    max_examples=18,
    deadline=None,
    phases=[Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(PLATFORMS),
    tz_name=st.sampled_from(["UTC", "America/Los_Angeles", "Asia/Tokyo"]),
    num_days=st.integers(min_value=1, max_value=3),
    ticks_per_day=st.integers(min_value=2, max_value=5),
)
def test_wu5_property_shortage_notice_once_per_account_per_local_day(
    monkeypatch, platform, tz_name, num_days, ticks_per_day
):
    """WU5 property: across any platform, timezone, and tick count spanning 1..3 warm-up days with no
    warm-up stock, each account gets exactly one shortage notice per local day."""
    with tempfile.TemporaryDirectory() as td:
        acct_id = "wu5_prop"
        env = WarmupEnv(
            Path(td),
            monkeypatch,
            [make_account_entry(acct_id, platform, active_hours="06:00-22:00")],
            settings_extra={"timezone": tz_name},
        )
        try:
            tz = ZoneInfo(tz_name)
            for d_off in range(num_days):
                d = START + timedelta(days=d_off)
                for t_idx in range(ticks_per_day):
                    local_dt = datetime(d.year, d.month, d.day, 8 + t_idx * 2, 15, tzinfo=tz)
                    env.tick(local_dt.astimezone(UTC))
                    env.warmup.pick_job(env.conn, env.cfg, env.clock.now())

            notices = [ln for ln in env.needs_you_lines() if acct_id in ln]
            assert len(notices) == num_days, (
                f"expected exactly {num_days} notices for {acct_id} ({tz_name}, {ticks_per_day} ticks/day), "
                f"got {len(notices)}: {notices}"
            )
        finally:
            env.close()
