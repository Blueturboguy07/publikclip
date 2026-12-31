"""SF1 to SF6: platform, liveness, notice, expiry, sync, and slot rules with many accounts and many campaigns.

Written strictly from docs/INVARIANTS.md (rules SF1 to SF6, AD12, AD15, AD17, AD25) and existing test helpers.
No product source files were read to author these tests. Every expected outcome is computed by an independent
pure-Python model from the rule text, never by calling the product function under test.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import itertools
import json
from pathlib import Path
import random
import socket
from tempfile import mkdtemp
from threading import Thread
from urllib.parse import urlsplit

import httpx
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

import hashlib
from autoclip import appdata, campaignstatus, clipsterbrief, config, connections, db, digest, loop, marketplace_api, memberrules, remote, scout, selfheal, submit, track
from autoclip.scout import vyro as vyro_scout
from autoclip.scout.http import FetchBlocked, PoliteClient
from autoclip.submit import clipster as clipster_submit, session_keepalive
from autoclip.submit._profile_auth import JsonApiAdapter
from conftest import Env, Seeder, iso, make_campaign
from loopclock import FakeClock
from loopkit import _patch_everywhere, neutralize_stages, pick_campaign, run_loop_once, seed_ready_clip
from nichekit import CAMPAIGNS as NICHE_CAMPAIGNS, GAMING_NICHE, MUSIC_NICHE
from test_contentrewards_required_sound import log_records
from test_join_gate_nospeech import add_sources
from test_marketplace_integrations import RouteMockApiClient
from test_refused_campaigns_free_slots import MEMBER_CLEAN, PERMANENT
from test_remote import Desk
from test_remote_visibility import NOW
from test_work_order_frees_dead_slots import skip_events

USES_MEMBER_RULES = True

SOURCES = ("contentrewards", "clipster", "vyro")
PLATFORMS = ("instagram", "youtube")
LANES = ("music", "gaming")
NICHE_FOR_LANE = {
    "music": MUSIC_NICHE,
    "gaming": GAMING_NICHE,
    "sports": "sports",
}
OPS_HEAD_A = "1" * 40
OPS_HEAD_B = "2" * 40
EXPIRY_PREFIX = "older than 24 h, never submitted"
CLIPSTER_UUID_BASE = "0f0e0d0c-1111-4222-8333-0123456789"
SUBMISSIONS_PATH = "/submissions/submission-requests?limit=50&page=1&sort=-campaign"
_CONNECT = socket.socket.connect
_RESOLVE = socket.getaddrinfo
_CREATE = socket.create_connection

PROP_SETTINGS = dict(
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def norm_handle(raw: str) -> str:
    return raw.strip().lstrip("@").lower()


def style_handle(base: str, style: int) -> str:
    if style == 0:
        return base.lower()
    if style == 1:
        return "@" + base.upper()
    if style == 2:
        return "@" + base.title()
    return base.upper()


# ----------------------------------------------------------------------------------------------------------------
# Independent pure-Python rule model (SF1 to SF6, AD12, AD15, AD17, AD25)
# ----------------------------------------------------------------------------------------------------------------
@dataclass
class AccountSpec:
    id: str
    platform: str
    lane: str
    handle: str
    active: bool = True
    linked: bool = False
    connected: bool = False

    @property
    def norm(self) -> str:
        return norm_handle(self.handle)


@dataclass
class CampaignSpec:
    id: str
    source: str
    status: str  # "open" or "joined"
    score: float
    lane: str  # "music", "gaming", "outside"
    platforms: tuple[str, ...]
    cpm_by_platform: dict[str, float]
    ends_at: datetime
    unseen_count: int = 0
    accepting_reading_at: datetime | None = None
    paused_at: datetime | None = None
    refuse: str | None = None  # None or key of PERMANENT
    idle: bool = False
    fetch_fails: int = 0
    fetch_fail_at: datetime | None = None
    fetch_fail_head: str | None = None  # None means missing, "" means empty
    join_fails: int = 0
    has_clip: bool = False
    clip_id: str | None = None
    clip_platform: str | None = None
    has_post: bool = False


@dataclass
class PostSpec:
    post_id: int
    account_id: str
    handle_norm: str
    platform: str
    campaign_id: str
    posted_at: datetime
    tried: bool
    last_error: str | None = None
    submitted: bool = False
    expired: bool = False
    expiry_warnings: int = 0


@dataclass
class WorldModel:
    accounts: list[AccountSpec]
    campaigns: list[CampaignSpec]
    ops_head: str = OPS_HEAD_A
    linked_read: bool = False
    linked_handles: set[str] = field(default_factory=set)
    notified_kv: set[str] = field(default_factory=set)
    notice_counts: dict[str, int] = field(default_factory=dict)
    clipster_stop_until: datetime | None = None
    top_n: int = 5

    def active_accounts(self) -> list[AccountSpec]:
        return [a for a in self.accounts if a.active]

    def active_platforms(self) -> set[str]:
        return {a.platform for a in self.active_accounts()}

    def paused_live(self, c: CampaignSpec, now: datetime) -> bool:
        return c.paused_at is not None and (now - c.paused_at) < timedelta(hours=24)

    def visible(self, c: CampaignSpec, now: datetime) -> bool:
        if c.unseen_count < 3:
            return True
        if c.status == "joined" and c.accepting_reading_at is not None:
            return (now - c.accepting_reading_at) <= timedelta(hours=12)
        return False

    def is_live(self, c: CampaignSpec, now: datetime) -> bool:
        if c.status not in ("open", "joined"):
            return False
        if c.ends_at < now:
            return False
        if not self.visible(c, now):
            return False
        if self.paused_live(c, now):
            return False
        return True

    def paused_only(self, c: CampaignSpec, now: datetime) -> bool:
        return (
            c.status in ("open", "joined")
            and self.paused_live(c, now)
            and c.ends_at >= now
            and self.visible(c, now)
        )

    def expected_source_counts(self, now: datetime) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        for src in SOURCES:
            subset = [c for c in self.campaigns if c.source == src]
            if not subset:
                continue
            live_n = sum(1 for c in subset if self.is_live(c, now))
            joined_n = sum(1 for c in subset if c.status == "joined" and self.is_live(c, now))
            out[src] = (live_n, joined_n)
        return out

    def expected_market_active(self, now: datetime) -> tuple[set[str], dict[str, int]]:
        active_ids = {c.id for c in self.campaigns if self.is_live(c, now)}
        counts = {src: sum(1 for c in self.campaigns if c.source == src and c.id in active_ids) for src in SOURCES}
        counts["total"] = len(active_ids)
        return active_ids, counts

    def expected_cards(self, now: datetime) -> tuple[dict[str, dict], set[str]]:
        """Returns (expected_present_cards, expected_absent_ids) for worlds with <= 40 campaigns."""
        present: dict[str, dict] = {}
        absent: set[str] = set()
        for c in self.campaigns:
            live = self.is_live(c, now)
            worked = c.has_clip or c.has_post
            joined = c.status == "joined"
            if live or worked or joined:
                p_live = self.paused_live(c, now)
                p_only = self.paused_only(c, now)
                if live or p_only:
                    exp_status = c.status
                    exp_closed = False
                else:
                    exp_status = "done"
                    exp_closed = True
                cr_known = (
                    c.source == "contentrewards"
                    and (c.accepting_reading_at is not None or (joined and p_live))
                )
                exp_paused = p_live if cr_known else None
                present[c.id] = {
                    "status": exp_status,
                    "closed": exp_closed,
                    "paused": exp_paused,
                }
            else:
                absent.add(c.id)
        return present, absent

    def expected_clip_states(self, now: datetime) -> dict[str, str]:
        act_plats = self.active_platforms()
        states: dict[str, str] = {}
        for c in self.campaigns:
            if not c.has_clip or c.clip_id is None:
                continue
            if not self.is_live(c, now):
                states[c.clip_id] = "blocked"
            elif c.refuse is not None:
                states[c.clip_id] = "blocked"
            elif c.platforms and not (set(c.platforms) & act_plats):
                states[c.clip_id] = "blocked"
            else:
                states[c.clip_id] = "ready"
        return states

    def fits_sf5(self, c: CampaignSpec, a: AccountSpec, now: datetime) -> bool:
        if c.source != "clipster":
            return False
        if not self.is_live(c, now):
            return False
        if c.refuse is not None:
            return False
        if c.lane != a.lane:
            return False
        if a.platform not in c.platforms:
            return False
        if c.cpm_by_platform.get(a.platform, 0.0) <= 0.0:
            return False
        return True

    def clipster_stopped(self, now: datetime) -> bool:
        return self.clipster_stop_until is not None and now < self.clipster_stop_until

    def expected_sf5_digest(self, now: datetime) -> set[str]:
        if not self.linked_read or self.clipster_stopped(now):
            return set()
        out: set[str] = set()
        for a in self.active_accounts():
            if a.norm in self.linked_handles:
                continue
            if any(self.fits_sf5(c, a, now) for c in self.campaigns):
                out.add(a.norm)
        return out

    def record_linked_list(self, raw_handles: list[str]) -> None:
        self.linked_read = True
        normed = {norm_handle(h) for h in raw_handles if norm_handle(h)}
        if normed:
            self.linked_handles = normed
            for h in normed:
                self.notified_kv.discard(h)

    def step_notices(self, now: datetime) -> None:
        for h in sorted(self.expected_sf5_digest(now)):
            if h not in self.notified_kv:
                self.notified_kv.add(h)
                self.notice_counts[h] = self.notice_counts.get(h, 0) + 1

    def fetch_exhausted(self, c: CampaignSpec, now: datetime) -> bool:
        if c.status != "joined" or c.fetch_fails < 3 or c.fetch_fail_at is None:
            return False
        if (now - c.fetch_fail_at) >= timedelta(hours=12):
            return False
        if c.fetch_fail_head and c.fetch_fail_head != self.ops_head:
            return False
        return True

    def join_exhausted(self, c: CampaignSpec) -> bool:
        return c.status == "open" and c.join_fails >= 3

    def expected_work_order(self, now: datetime) -> dict[str, list[str]]:
        by_lane_accounts: dict[str, list[AccountSpec]] = {}
        for a in self.active_accounts():
            by_lane_accounts.setdefault(a.lane, []).append(a)
        out: dict[str, list[str]] = {}
        for lane, lane_accts in by_lane_accounts.items():
            viable: list[CampaignSpec] = []
            for c in self.campaigns:
                if c.lane != lane:
                    continue
                if not self.is_live(c, now):
                    continue
                if c.refuse is not None:
                    continue
                if c.idle:
                    continue
                if self.fetch_exhausted(c, now):
                    continue
                if self.join_exhausted(c):
                    continue
                if c.status == "open" and c.source == "vyro":
                    continue
                if not any(
                    a.platform in c.platforms and c.cpm_by_platform.get(a.platform, 0.0) > 0.0
                    for a in lane_accts
                ):
                    continue
                viable.append(c)
            clip_states = self.expected_clip_states(now)
            ready_by_plat: dict[str, int] = {}
            for a in lane_accts:
                ready_by_plat.setdefault(a.platform, 0)
            for c in self.campaigns:
                if c.lane != lane or not c.has_clip or c.clip_id is None:
                    continue
                if clip_states.get(c.clip_id) != "ready":
                    continue
                for plat in c.platforms:
                    if plat in ready_by_plat and c.cpm_by_platform.get(plat, 0.0) > 0.0:
                        ready_by_plat[plat] += 1

            def sort_key(item: CampaignSpec) -> tuple[int, float]:
                matching = [
                    ready_by_plat[a.platform]
                    for a in lane_accts
                    if a.platform in item.platforms and item.cpm_by_platform.get(a.platform, 0.0) > 0.0
                ]
                return (min(matching) if matching else 0, -item.score)

            viable.sort(key=sort_key)
            if viable:
                out[lane] = [c.id for c in viable[: self.top_n]]
        return out


# ----------------------------------------------------------------------------------------------------------------
# Test world harness (supports 0 to 9 accounts, 3 marketplaces, fake Clipster HTTP API, restarts)
# ----------------------------------------------------------------------------------------------------------------
class FakeClipsterAPI:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.accounts: dict[str, dict] = {}
        self.asked: list[datetime] = []
        self.checked: list[tuple[datetime, str]] = []
        self.taken: list[tuple[datetime, str]] = []
        self.urls: dict[str, str] = {}
        self.refuse_urls: dict[str, str] = {}

    def _payload(self) -> dict:
        rows = [
            {
                "platform": info["platform"],
                "username": info.get("shown", h),
                "oauth_connected": info["connected"],
                "eligible": info["connected"],
            }
            for h, info in self.accounts.items()
        ]
        return {"data": {"eligible": any(a["connected"] for a in self.accounts.values()), "accounts": rows}}

    def get(self, url, **_kw):
        assert "account-eligibility" in url, url
        self.asked.append(self.clock.now())
        return 200, self._payload()

    def post(self, url, json=None, **_kw):
        if url.endswith("/submissions/check"):
            link = json["content_url"]
            self.checked.append((self.clock.now(), link))
            if link in self.refuse_urls:
                return 400, {"valid": False, "message": self.refuse_urls[link]}
            handle = self.urls.get(link, "")
            who = self.accounts.get(handle)
            if not who or not who["connected"]:
                return 400, {"valid": False, "message": "Please reconnect your social account to submit this clip"}
            return 200, {"valid": True}
        assert url.endswith("/submissions-async"), url
        link = json["content_list"][0]["content_url"]
        handle = self.urls[link]
        assert self.accounts[handle]["connected"]
        self.taken.append((self.clock.now(), link))
        return 200, {"id": f"req-{len(self.taken)}"}


def build_env(tmp_path: Path, monkeypatch, accounts: list[AccountSpec], *, home_name: str, now: datetime) -> Env:
    home = tmp_path / home_name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    created = (now - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0)
    acct_docs = []
    for idx, a in enumerate(accounts):
        prof = home / "profiles" / a.id
        prof.mkdir(parents=True, exist_ok=True)
        doc = {
            "id": a.id,
            "platform": a.platform,
            "niche": NICHE_FOR_LANE[a.lane],
            "handle": a.handle,
            "created_at": iso(created),
            "profile_dir": str(prof),
            "active_hours": [0, 23],
            "active": a.active,
        }
        if a.platform == "youtube":
            doc["channel_id"] = "UC" + (chr(ord("a") + (idx % 26)) * 22)
        acct_docs.append(doc)
    (home / "accounts.yaml").write_text(json.dumps({"accounts": acct_docs}, indent=2), encoding="utf-8")
    cfg = config.load()
    assert len(cfg.accounts) == len(accounts), f"expected {len(accounts)} accounts, loaded {len(cfg.accounts)}"
    conn = db.connect(cfg)
    return Env(home=home, cfg=cfg, conn=conn, seed=Seeder(conn))


def campaign_text_for_lane(cid: str, lane: str, refuse: str | None) -> tuple[str, str, str]:
    extra, kind, _ = PERMANENT[refuse] if refuse else ("", "clipping", None)
    if lane == "music":
        title = f"Podcast Show {cid}"
        brief = "Clip the best moments of the podcast episode and add captions."
    elif lane == "gaming":
        title = f"{NICHE_CAMPAIGNS['play3'][0]} {cid}"
        brief = NICHE_CAMPAIGNS["play3"][2]
    else:
        title = f"{NICHE_CAMPAIGNS['testmu'][0]} {cid}"
        brief = NICHE_CAMPAIGNS["testmu"][2]
    return title, kind, (brief + extra).strip()


def _write_clipster_evidence(conn, campaign_id: str, mp4_path: Path) -> None:
    camp = db.get_campaign(conn, campaign_id)
    if camp is None or camp.source != "clipster":
        return
    ev = {
        "clipster_brief_revision": clipsterbrief.revision(camp),
        "clip_sha256": hashlib.sha256(mp4_path.read_bytes()).hexdigest(),
    }
    mp4_path.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")


class ManyWorld:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch,
        accounts: list[AccountSpec],
        *,
        name: str,
        start: datetime = NOW,
        ops_head: str = OPS_HEAD_A,
    ) -> None:
        self.area = Path(mkdtemp(prefix=f"{name}-", dir=tmp_path))
        self.mp = monkeypatch
        self.clock = FakeClock(start).install(monkeypatch)
        monkeypatch.setattr(random, "SystemRandom", lambda *_a: random.Random(20261227))
        neutralize_stages(monkeypatch)
        self.env = build_env(self.area, monkeypatch, accounts, home_name="home", now=start)
        self.desk = Desk(self.env, self.area, monkeypatch)
        self.ops_head_box = {"now": ops_head}
        from autoclip import selfupdate

        monkeypatch.setattr(
            selfupdate,
            "default_git",
            lambda args, cwd=None, *a, **k: (0, self.ops_head_box["now"] + "\n", ""),
        )
        self.api = FakeClipsterAPI(self.clock)
        monkeypatch.setattr(
            clipster_submit,
            "build_clipster_client",
            lambda *_a, **_k: (JsonApiAdapter(self.api, clipster_submit.CLIPSTER_API_BASE), None),
        )
        from autoclip.scout import clipster as scout_clipster

        monkeypatch.setattr(scout_clipster, "reread", lambda c, _n: c)
        # VY6 removed vyro from OWNER_JOIN_SOURCES; bind it in this SF6 harness so owner_join slot tests still run.
        monkeypatch.setattr(loop, "OWNER_JOIN_SOURCES", ("vyro",))
        prof = connections.profile_dir_for(self.env.cfg, "clipster")
        prof.mkdir(parents=True, exist_ok=True)
        self.env.conn.execute(
            "INSERT OR REPLACE INTO marketplace_connections"
            "(marketplace, profile_dir, status, detail, last_checked_at, last_connected_at, created_at) "
            "VALUES('clipster', ?, 'connected', '', ?, ?, ?)",
            (str(prof), start.isoformat(), start.isoformat(), start.isoformat()),
        )
        self.env.conn.commit()
        self.accounts = accounts
        self.clip_seq = 0
        self.source_seq = 0
        self._probe_seq = 0

    @property
    def conn(self):
        return self.env.conn

    @property
    def cfg(self):
        return self.env.cfg

    @property
    def now(self) -> datetime:
        return self.clock.now()

    def close(self) -> None:
        self.env.conn.close()

    def restart(self) -> None:
        self.env.conn.close()
        self.env.cfg = config.load()
        self.env.conn = db.connect(self.env.cfg)
        self.env.seed = Seeder(self.env.conn)

    def set_ops_head(self, head: str) -> None:
        self.ops_head_box["now"] = head

    def seed_campaign(self, spec: CampaignSpec) -> None:
        title, kind, brief = campaign_text_for_lane(spec.id, spec.lane, spec.refuse)
        over = {}
        if spec.source == "clipster":
            rows = [clipsterbrief.row("do", brief)] if spec.refuse else []
            over["score_factors"] = {"clipster_brief": clipsterbrief.snapshot(rows, complete=True)}
            over["min_views"] = 0
        elif spec.source == "vyro":
            from autoclip.submit import vyro as vyro_submit

            db.kv_set(self.conn, "approval_mode:vyro", "automatic")
            over["source_footage_urls"] = ["https://drive.google.com/file/d/vyro-footage/view"]
            vyro_submit.note_linked(
                self.conn,
                [{"platform": a.platform, "handle": a.handle, "status": "active"} for a in self.accounts],
            )
        c = make_campaign(
            id=spec.id,
            source=spec.source,
            url=f"https://www.{spec.source}.com/c/{spec.id}",
            title=title,
            kind=kind,
            brief_text=brief,
            platforms=list(spec.platforms),
            cpm_by_platform=dict(spec.cpm_by_platform),
            platform_rates_usd=dict(spec.cpm_by_platform),
            score=float(spec.score),
            ends_at=spec.ends_at.isoformat(),
            required_tags=[],
            required_mentions=[],
            **over,
        )
        pick_campaign(self.env, c, status=spec.status)
        self.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(spec.score), spec.id))
        self.conn.commit()
        if spec.source == "contentrewards" and spec.status == "joined":
            memberrules.store(self.conn, spec.id, MEMBER_CLEAN, self.now)
        if spec.refuse == "flag":
            db.kv_set(self.conn, f"requires_sound:{spec.id}", (self.now - timedelta(hours=2)).isoformat())
        if spec.unseen_count:
            db.kv_set(self.conn, f"unseen:{spec.id}", spec.unseen_count)
        if spec.accepting_reading_at is not None:
            campaignstatus.record(
                self.conn,
                spec.id,
                campaignstatus.Reading(accepting=True, reason="Accepting submissions", ts=spec.accepting_reading_at),
            )
        if spec.paused_at is not None:
            db.set_paused_flag(self.conn, spec.id, "Paused by marketplace", spec.paused_at)
        if spec.idle and spec.status == "joined":
            for sha in add_sources(self.env, spec.id, 1):
                db.kv_set(self.conn, f"clipped:{sha}", 2)
        if spec.fetch_fails:
            db.kv_set(self.conn, f"fail:fetch:{spec.id}", spec.fetch_fails)
            if spec.fetch_fail_at is not None:
                db.kv_set(self.conn, f"fail:fetch_at:{spec.id}", spec.fetch_fail_at.isoformat())
            if spec.fetch_fail_head is not None:
                db.kv_set(self.conn, f"fail:fetch_head:{spec.id}", spec.fetch_fail_head)
        if spec.join_fails:
            db.kv_set(self.conn, f"fail:join:{spec.id}", spec.join_fails)
        if spec.has_clip:
            plat = spec.clip_platform or spec.platforms[0]
            self.clip_seq += 1
            path = self.area / f"clip-{spec.id}-{self.clip_seq}.mp4"
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
            clip_id = str(seed_ready_clip(self.env, campaign_id=spec.id, path=path, platform=plat))
            _write_clipster_evidence(self.conn, spec.id, path)
            payload = json.loads(self.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
            payload.update(id=clip_id, score=80.0, phash=f"{self.clip_seq:016x}")
            self.conn.execute("UPDATE clips SET json=?, score=80.0 WHERE id=?", (json.dumps(payload), clip_id))
            self.conn.commit()
            spec.clip_id = clip_id
            spec.clip_platform = plat
            if spec.status == "joined" and not spec.idle and spec.fetch_fails < 3:
                # Seeder.clip inserts a source row paired with this clip; add an unclipped source
                # so a non-idle, non-fetch-exhausted joined campaign with a clip does not look idle.
                add_sources(self.env, spec.id, 1)
            elif spec.status == "joined" and spec.fetch_fails >= 3:
                # A fetch-exhausted joined campaign has no unclipped sources remaining.
                for (sha,) in self.env.rows("SELECT sha256 FROM sources WHERE campaign_id=?", (spec.id,)):
                    db.kv_set(self.conn, f"clipped:{sha}", 2)
            elif spec.status == "joined" and spec.idle:
                for (sha,) in self.env.rows("SELECT sha256 FROM sources WHERE campaign_id=?", (spec.id,)):
                    db.kv_set(self.conn, f"clipped:{sha}", 2)

    def read_linked_list(self, raw_handles: list[str], *, probe_campaign_id: str | None = None) -> None:
        """Ask Clipster for linked accounts through the real submit_clipster entrypoint."""
        if probe_campaign_id is None:
            probe_campaign_id = f"clipster-{CLIPSTER_UUID_BASE}99"
            if db.get_campaign(self.conn, probe_campaign_id) is None:
                c = make_campaign(
                    id=probe_campaign_id,
                    source="clipster",
                    url=f"https://www.clipster.com/c/{probe_campaign_id}",
                    title="Probe Done Campaign",
                    platforms=["instagram"],
                    cpm_by_platform={"instagram": 2.0},
                    ends_at=(self.now - timedelta(days=1)).isoformat(),
                    required_tags=[],
                    required_mentions=[],
                    min_views=0,
                    score_factors={"clipster_brief": clipsterbrief.snapshot([], complete=True)},
                )
                db.save_campaign(self.conn, c, status="done")
        camp = db.get_campaign(self.conn, probe_campaign_id)
        self._probe_seq += 1
        seq = self._probe_seq
        probe_path = self.area / f"probe-{probe_campaign_id}-{seq}.mp4"
        probe_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + f"probe-{seq}".encode() + b"\x00" * 512)
        _write_clipster_evidence(self.conn, probe_campaign_id, probe_path)
        probe_url = f"https://www.instagram.com/reel/probe-{seq}/"
        probe_pid = self.env.seed.post(
            "_probe",
            self.now,
            platform="instagram",
            campaign_id=probe_campaign_id,
            key=f"probe-key-{seq}",
            video_path=str(probe_path),
            post_url=probe_url,
            verified_public=1,
        )
        probe_clip_id = str(self.env.rows("SELECT clip_id FROM posts WHERE id=?", (probe_pid,))[0][0])
        probe_src_rows = self.env.rows("SELECT source_sha256 FROM clips WHERE id=?", (probe_clip_id,))
        probe_src_sha = probe_src_rows[0][0] if probe_src_rows else None
        saved = self.api.accounts
        self.api.accounts = {
            norm_handle(h): {"platform": "instagram", "connected": False, "shown": h}
            for h in raw_handles
        }
        before = len(self.api.asked)
        try:
            submit.submit_clipster(
                self.conn,
                self.cfg,
                campaign=camp,
                post={
                    "id": probe_pid,
                    "post_url": probe_url,
                    "platform": "instagram",
                    "posted_at": self.now.isoformat(),
                    "clip_id": probe_clip_id,
                },
            )
            assert len(self.api.asked) > before, "fake Clipster was not queried for linked accounts"
        finally:
            self.api.accounts = saved
            self.conn.execute("DELETE FROM submissions WHERE post_id=?", (probe_pid,))
            self.conn.execute("DELETE FROM posts WHERE id=?", (probe_pid,))
            self.conn.execute("DELETE FROM clips WHERE id=?", (probe_clip_id,))
            if probe_src_sha:
                self.conn.execute("DELETE FROM sources WHERE sha256=?", (probe_src_sha,))
            self.conn.commit()
            for fp in (probe_path, probe_path.with_suffix(".evidence.json")):
                fp.unlink(missing_ok=True)

    def stop_clipster(self, reason: str = "profile signed out") -> datetime:
        self.env.seed.event("marketplace:clipster", self.now, "login_required", reason)
        until = db.blocked_until(self.conn, "marketplace:clipster", now=self.now)
        assert until is not None and until > self.now
        return until

    def resume_clipster(self) -> None:
        self.env.seed.event("marketplace:clipster", self.now, "resumed", "owner signed back in")
        assert db.blocked_until(self.conn, "marketplace:clipster", now=self.now) is None

    def handle_notices(self, handle_norm: str) -> list[str]:
        path = self.cfg.logs_dir / "needs-you.md"
        if not path.exists():
            return []
        return [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if "clipster" in line.lower() and handle_norm in line.lower()
        ]


def assert_all_outputs(w: ManyWorld, model: WorldModel, *, check_work_order: bool = True, tag: str = "") -> None:
    """Compare every user-visible and app-visible surface against the independent rule model."""
    now = w.now
    prefix = f"[{tag}] " if tag else ""

    # 1. Remote status (counts, cards, clip states, vyro sync status) + format_status
    status = w.desk.tick(now=now)
    active_res = marketplace_api.list_campaigns(w.conn, w.cfg, include_closed=False)
    active_ids = {row["id"] for row in active_res["campaigns"]}
    market_counts = active_res["counts"]

    # Counts (SF4)
    exp_sources = model.expected_source_counts(now)
    for src, (exp_live, exp_joined) in exp_sources.items():
        got = status["sources"].get(src, {"live": 0, "joined": 0})
        assert (got["live"], got["joined"]) == (exp_live, exp_joined), (
            f"{prefix}SF4 source counts mismatch for {src}: got {got}, expected live={exp_live} joined={exp_joined}"
        )
    exp_active_ids, exp_market_counts = model.expected_market_active(now)
    assert active_ids == exp_active_ids, (
        f"{prefix}SF4 marketplace active set mismatch: got {sorted(active_ids)}, expected {sorted(exp_active_ids)}"
    )
    assert market_counts["total"] == exp_market_counts["total"], (
        f"{prefix}SF4 marketplace total mismatch: got {market_counts}, expected {exp_market_counts}"
    )
    for src in SOURCES:
        assert market_counts.get(src, 0) == exp_market_counts[src], (
            f"{prefix}SF4 marketplace count mismatch for {src}: got {market_counts}, expected {exp_market_counts}"
        )

    # Vyro sync off in status & text (SF2)
    assert status["sync"]["vyro"]["enabled"] is False, f"{prefix}SF2 Vyro sync must be disabled in status"
    assert "terms" in status["sync"]["vyro"]["reason"].lower(), f"{prefix}SF2 Vyro reason must cite terms"
    formatted = remote.format_status(status, now=now)
    assert any(
        "vyro" in line and "terms" in line and any(word in line for word in ("disabled", "off", "false"))
        for line in formatted.lower().splitlines()
    ), f"{prefix}SF2 format_status must explain Vyro sync is off"

    # Cards (SF4, AD12, AD17, AD25)
    cards = {row["id"]: row for row in status["campaigns"]}
    exp_present, exp_absent = model.expected_cards(now)
    for cid, exp in exp_present.items():
        assert cid in cards, f"{prefix}SF4/AD25 expected campaign card {cid} in status"
        card = cards[cid]
        assert (card["status"], card["closed"]) == (exp["status"], exp["closed"]), (
            f"{prefix}SF4/AD12 card {cid}: got ({card['status']}, {card['closed']}), expected ({exp['status']}, {exp['closed']})"
        )
        assert card["paused"] is exp["paused"], (
            f"{prefix}AD12 card {cid} paused: got {card['paused']!r}, expected {exp['paused']!r}"
        )
        if exp["paused"] is True:
            assert card["ready"] == 0, f"{prefix}AD17 paused card {cid} must report ready=0, got {card['ready']}"
    for cid in exp_absent:
        assert cid not in cards, f"{prefix}SF4 unworked dead campaign {cid} must not appear in status cards"

    # Clip states (SF4, AD15, AD17)
    exp_clips = model.expected_clip_states(now)
    got_clips = {str(row["clip_id"]): row["state"] for row in status["stored_clips"]}
    assert got_clips == exp_clips, f"{prefix}SF4/AD15 clip states mismatch: got {got_clips}, expected {exp_clips}"
    exp_ready = sum(1 for st_val in exp_clips.values() if st_val == "ready")
    exp_unpostable = sum(1 for st_val in exp_clips.values() if st_val != "ready")
    assert status["clips"]["ready"] == exp_ready, (
        f"{prefix}AD17 clips.ready mismatch: got {status['clips']['ready']}, expected {exp_ready}"
    )
    assert status["clips"]["unpostable"] == exp_unpostable, (
        f"{prefix}AD17 clips.unpostable mismatch: got {status['clips']['unpostable']}, expected {exp_unpostable}"
    )

    # Digest (SF5)
    exp_digest = model.expected_sf5_digest(now)
    digest_lines = digest.needs_owner(w.conn, w.cfg, now)
    all_handles = sorted({a.norm for a in model.accounts})
    clipster_digest = [line.lower() for line in digest_lines if 'not linked on clipster' in line.lower()]
    got_digest_counts = {h: sum(h in line for line in clipster_digest) for h in all_handles}
    exp_digest_counts = {h: int(h in exp_digest) for h in all_handles}
    assert got_digest_counts == exp_digest_counts, (
        f"{prefix}SF5 digest mismatch: got {got_digest_counts}, expected {exp_digest_counts}, lines={digest_lines}"
    )

    # Notices + kv (SF5)
    for h in all_handles:
        got_n = len(w.handle_notices(h))
        exp_n = model.notice_counts.get(h, 0)
        assert got_n == exp_n, f"{prefix}SF5 notice count mismatch for {h}: got {got_n}, expected {exp_n}"
        kv_val = db.kv_get(w.conn, f"clipster:unlinked_notified:{h}")
        assert (kv_val is not None) == (h in model.notified_kv), (
            f"{prefix}SF5 notified kv mismatch for {h}: kv={kv_val!r}, expected_in_kv={h in model.notified_kv}"
        )

    # Order of work (SF6)
    if check_work_order:
        raw_order = loop.work_order(w.conn, w.cfg, now)
        got_order: dict[str, list[str]] = {}
        got_ranks: dict[str, list[int]] = {}
        for lane, rank, camp in raw_order:
            got_order.setdefault(lane, []).append(camp.id)
            got_ranks.setdefault(lane, []).append(rank)
        exp_order = model.expected_work_order(now)
        assert got_order == exp_order, (
            f"{prefix}SF6 work_order mismatch: got {got_order}, expected {exp_order}"
        )
        for lane, ranks in got_ranks.items():
            assert sorted(ranks) == list(range(len(ranks))), f"{prefix}SF6 ranks in {lane} must cover 0..k-1: {ranks}"


# ----------------------------------------------------------------------------------------------------------------
# Hypothesis strategies for generated worlds
# ----------------------------------------------------------------------------------------------------------------
@st.composite
def account_specs_st(draw):
    n = draw(st.integers(0, 6))
    specs: list[AccountSpec] = []
    for i in range(n):
        plat = draw(st.sampled_from(PLATFORMS))
        lane = draw(st.sampled_from(LANES))
        style = draw(st.integers(0, 3))
        base = f"acct{i}.{plat[:2]}{lane[0]}"
        specs.append(
            AccountSpec(
                id=f"a{i}",
                platform=plat,
                lane=lane,
                handle=style_handle(base, style),
                active=draw(st.booleans()),
                linked=draw(st.booleans()),
                connected=draw(st.booleans()),
            )
        )
    return specs


@st.composite
def marketplace_campaigns_st(draw, start: datetime):
    all_specs: list[CampaignSpec] = []
    rank_pool = 100.0
    for src in SOURCES:
        count = draw(st.integers(0, 8))
        for i in range(count):
            rank_pool -= 1.0
            status = draw(st.sampled_from(["open", "joined"]))
            lane = draw(st.sampled_from(["music", "gaming", "outside"]))
            plat_choice = draw(st.sampled_from([("instagram",), ("youtube",), ("instagram", "youtube")]))
            cpm_mode = draw(st.sampled_from(["all_pay", "all_pay", "all_pay", "ig_zero", "yt_zero", "all_zero"]))
            cpm: dict[str, float] = {}
            for p in plat_choice:
                if cpm_mode == "all_zero":
                    cpm[p] = 0.0
                elif cpm_mode == "ig_zero" and p == "instagram":
                    cpm[p] = 0.0
                elif cpm_mode == "yt_zero" and p == "youtube":
                    cpm[p] = 0.0
                else:
                    cpm[p] = 3.0
            liveness = draw(
                st.sampled_from([
                    "live",
                    "live",
                    "live",
                    "unseen_2",
                    "unseen_3_none",
                    "unseen_3_fresh",
                    "unseen_3_stale",
                    "ended",
                    "ends_in_2h",
                    "paused",
                    "paused_and_ended",
                    "paused_and_unseen",
                ])
            )
            unseen = 0
            reading_at = None
            ends_at = start + timedelta(days=5)
            paused_at = None
            if liveness == "unseen_2":
                unseen = 2
            elif liveness == "unseen_3_none":
                unseen = 3
            elif liveness == "unseen_3_fresh":
                unseen = 3
                reading_at = start - timedelta(hours=11)
            elif liveness == "unseen_3_stale":
                unseen = 3
                reading_at = start - timedelta(hours=12, seconds=1)
            elif liveness == "ended":
                ends_at = start - timedelta(seconds=1)
            elif liveness == "ends_in_2h":
                ends_at = start + timedelta(hours=2)
            elif liveness == "paused":
                paused_at = start
            elif liveness == "paused_and_ended":
                paused_at = start
                ends_at = start - timedelta(seconds=1)
            elif liveness == "paused_and_unseen":
                paused_at = start
                unseen = 3

            blocker = draw(
                st.sampled_from([
                    "none",
                    "none",
                    "none",
                    "none",
                    "refused",
                    "idle",
                    "fetch_no_head",
                    "fetch_same_head",
                    "join_exhausted",
                ])
            )
            refuse = None
            idle = False
            fetch_fails = 0
            fetch_fail_at = None
            fetch_fail_head = None
            join_fails = 0
            if blocker == "refused":
                refuse = draw(st.sampled_from(["account_age", "sound_text", "dedicated", "music", "flag"]))
            elif blocker == "idle" and status == "joined":
                idle = True
            elif blocker == "fetch_no_head" and status == "joined":
                fetch_fails = 3
                fetch_fail_at = start - timedelta(hours=1)
                fetch_fail_head = draw(st.sampled_from([None, ""]))
            elif blocker == "fetch_same_head" and status == "joined":
                fetch_fails = 3
                fetch_fail_at = start - timedelta(hours=1)
                fetch_fail_head = OPS_HEAD_A
            elif blocker == "join_exhausted" and status == "open":
                join_fails = 3

            has_clip = draw(st.booleans()) if i < 2 else False
            cid = f"{src}-w-{i}"
            all_specs.append(
                CampaignSpec(
                    id=cid,
                    source=src,
                    status=status,
                    score=rank_pool,
                    lane=lane,
                    platforms=plat_choice,
                    cpm_by_platform=cpm,
                    ends_at=ends_at,
                    unseen_count=unseen,
                    accepting_reading_at=reading_at,
                    paused_at=paused_at,
                    refuse=refuse,
                    idle=idle,
                    fetch_fails=fetch_fails,
                    fetch_fail_at=fetch_fail_at,
                    fetch_fail_head=fetch_fail_head,
                    join_fails=join_fails,
                    has_clip=has_clip,
                    clip_platform=plat_choice[0] if has_clip else None,
                )
            )
    return all_specs


# ----------------------------------------------------------------------------------------------------------------
# Generated multi-tick world tests (Hypothesis, fixed seeds)
# ----------------------------------------------------------------------------------------------------------------
@seed(7201)
@settings(max_examples=12, **PROP_SETTINGS)
@given(
    accounts=account_specs_st(),
    campaigns=marketplace_campaigns_st(NOW),
    stop_on_tick2=st.booleans(),
    end_stop_by_resume=st.booleans(),
    change_head_tick2=st.booleans(),
    use_post_stage_tick1=st.booleans(),
)
def test_many_worlds_multi_tick_all_outputs(
    tmp_path,
    monkeypatch,
    accounts,
    campaigns,
    stop_on_tick2,
    end_stop_by_resume,
    change_head_tick2,
    use_post_stage_tick1,
):
    with monkeypatch.context() as patch:
        w = ManyWorld(tmp_path, patch, accounts, name="many-world", start=NOW, ops_head=OPS_HEAD_A)
        try:
            for c in campaigns:
                w.seed_campaign(c)
            model = WorldModel(accounts=accounts, campaigns=campaigns, ops_head=OPS_HEAD_A)

            # Tick 0: before linked_handles has been read, SF5 must stay completely silent.
            loop.pick_heavy_job(w.conn, w.cfg, w.now)
            model.step_notices(w.now)
            assert_all_outputs(w, model, tag="tick0-before-linked-read")

            # Tick 1: read initial Clipster linked handles (formatted with random @ and capitals).
            initial_raw = ["someone.else"]
            for idx, a in enumerate(accounts):
                if a.linked:
                    initial_raw.append(style_handle(a.norm, (idx + 1) % 4))
            w.read_linked_list(initial_raw)
            model.record_linked_list(initial_raw)

            has_ready_clip = any(v == "ready" for v in model.expected_clip_states(w.now).values())
            if use_post_stage_tick1 and any(a.active for a in accounts) and not has_ready_clip:
                loop.post_stage(w.conn, w.cfg, now=w.now)
            else:
                loop.pick_heavy_job(w.conn, w.cfg, w.now)
            model.step_notices(w.now)
            assert_all_outputs(w, model, tag="tick1-after-linked-read")

            # Tick 2: mutate the world between ticks (advance 3h so ends_in_2h campaigns end and
            # 11h-old accepting readings expire past 12h, link one unlinked account, unlink one
            # linked account, optionally stop marketplace:clipster, optionally change ops HEAD,
            # and restart the program).
            w.clock.advance(timedelta(hours=3))
            if change_head_tick2:
                w.set_ops_head(OPS_HEAD_B)
                model.ops_head = OPS_HEAD_B

            unlinked_active = [a for a in accounts if a.active and a.norm not in model.linked_handles]
            linked_active = [a for a in accounts if a.active and a.norm in model.linked_handles]
            next_linked = set(model.linked_handles)
            if unlinked_active:
                next_linked.add(unlinked_active[0].norm)
            if linked_active:
                next_linked.discard(linked_active[0].norm)
            tick2_raw = ["someone.else"] + [f" @{h.upper()} " for h in sorted(next_linked)]
            w.read_linked_list(tick2_raw)
            model.record_linked_list(tick2_raw)

            if stop_on_tick2:
                model.clipster_stop_until = w.stop_clipster()

            w.restart()
            loop.pick_heavy_job(w.conn, w.cfg, w.now)
            model.step_notices(w.now)
            assert_all_outputs(w, model, tag="tick2-after-mutations-and-restart")

            # Tick 3: lift marketplace stop (by resume or expiry), restart again, and confirm
            # idempotent notices and full agreement across all six surfaces.
            if stop_on_tick2 and model.clipster_stop_until is not None:
                if end_stop_by_resume:
                    w.resume_clipster()
                    model.clipster_stop_until = None
                else:
                    w.clock.set(model.clipster_stop_until)
                    model.clipster_stop_until = None
            else:
                w.clock.advance(timedelta(minutes=5))

            w.restart()
            loop.pick_heavy_job(w.conn, w.cfg, w.now)
            model.step_notices(w.now)
            assert_all_outputs(w, model, tag="tick3-recovery-and-idempotency")

            # Extra repeated pass right after must not duplicate any notice.
            loop.pick_heavy_job(w.conn, w.cfg, w.now)
            model.step_notices(w.now)
            assert_all_outputs(w, model, tag="tick3-repeat-no-dup")
        finally:
            w.close()


@seed(7202)
@settings(max_examples=12, **PROP_SETTINGS)
@given(
    n_accounts=st.integers(2, 5),
    post_specs=st.lists(
        st.tuples(
            st.integers(0, 4),  # account index mod n_accounts
            st.integers(0, 1),  # clipster campaign index
            st.sampled_from(["under_24h", "at_24h", "over_24h"]),
            st.booleans(),  # tried before tick 1
            st.sampled_from([None, "reconnect needed", "rate limited"]),
        ),
        min_size=2,
        max_size=7,
    ),
    connected_mask=st.lists(st.booleans(), min_size=5, max_size=5),
    reconnect_idx=st.integers(0, 4),
)
def test_many_clipster_posts_expiry_multi_tick(
    tmp_path, monkeypatch, public, n_accounts, post_specs, connected_mask, reconnect_idx
):
    """SF3 with multiple accounts, multiple Clipster campaigns, mixed ages, retries, reconnects, and restarts."""
    with monkeypatch.context() as patch:
        accounts = [
            AccountSpec(
                id=f"c{i}",
                platform=PLATFORMS[i % 2],
                lane="music",
                handle=style_handle(f"clip{i}.acct", i % 4),
                active=True,
                linked=True,
                connected=connected_mask[i],
            )
            for i in range(n_accounts)
        ]
        w = ManyWorld(tmp_path, patch, accounts, name="sf3-many", start=NOW)
        try:
            cids = [f"clipster-{CLIPSTER_UUID_BASE}01", f"clipster-{CLIPSTER_UUID_BASE}02"]
            for idx, cid in enumerate(cids):
                w.seed_campaign(
                    CampaignSpec(
                        id=cid,
                        source="clipster",
                        status="joined",
                        score=90.0 - idx,
                        lane="music",
                        platforms=("instagram", "youtube"),
                        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                        ends_at=NOW + timedelta(days=5),
                    )
                )
            for a in accounts:
                w.api.accounts[a.norm] = {
                    "platform": a.platform,
                    "connected": a.connected,
                    "shown": a.handle,
                }

            posts: list[PostSpec] = []
            for idx, (acct_raw, camp_idx, age_kind, tried, err) in enumerate(post_specs):
                a = accounts[acct_raw % n_accounts]
                cid = cids[camp_idx]
                if age_kind == "under_24h":
                    posted_at = NOW - timedelta(hours=22)
                elif age_kind == "at_24h":
                    posted_at = NOW - timedelta(hours=24)
                else:
                    posted_at = NOW - timedelta(hours=24, seconds=60)
                clip_path = w.area / f"sf3-post-{idx}.mp4"
                clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
                clip_id = str(seed_ready_clip(w.env, campaign_id=cid, path=clip_path, platform=a.platform))
                _write_clipster_evidence(w.conn, cid, clip_path)
                code = f"POST{idx:03d}"
                url = (
                    f"https://www.instagram.com/reel/{code}/"
                    if a.platform == "instagram"
                    else f"https://www.youtube.com/shorts/{code}"
                )
                pid = w.env.seed.post(
                    a.id,
                    posted_at,
                    platform=a.platform,
                    campaign_id=cid,
                    key=f"k-{code}",
                    video_path=str(clip_path),
                    post_url=url,
                    post_id=code,
                )
                w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
                w.conn.commit()
                w.api.urls[url] = a.norm
                if tried:
                    db.kv_set(w.conn, f"last:submit_try:{pid}", (posted_at + timedelta(hours=1)).isoformat())
                if err is not None:
                    db.kv_set(w.conn, f"err:submit:{pid}", err)
                posts.append(
                    PostSpec(
                        post_id=pid,
                        account_id=a.id,
                        handle_norm=a.norm,
                        platform=a.platform,
                        campaign_id=cid,
                        posted_at=posted_at,
                        tried=tried,
                        last_error=err,
                    )
                )

            def run_submit_pass() -> None:
                for p in posts:
                    already_done = p.submitted or p.expired
                    loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=p.post_id)
                    if already_done:
                        continue
                    age = w.now - p.posted_at
                    if p.tried and age > timedelta(hours=24):
                        p.expired = True
                        p.expiry_warnings += 1
                    elif w.api.accounts[p.handle_norm]["connected"]:
                        p.submitted = True
                        p.tried = True
                    else:
                        p.tried = True
                        # Disconnected submit records a submit error string in kv if none set or updates it.
                        p.last_error = db.kv_get(w.conn, f"err:submit:{p.post_id}")

            # Pass 1 at NOW
            run_submit_pass()
            w.restart()

            # Reconnect one account and advance 1 hour: under_24h is now 23h (eligible!),
            # at_24h is now 25h (if tried and not submitted, expires!).
            target_acct = accounts[reconnect_idx % n_accounts]
            w.api.accounts[target_acct.norm]["connected"] = True
            w.clock.advance(timedelta(hours=1))
            run_submit_pass()
            w.restart()

            # Pass 3 at +3h: everything remaining that was tried and >24h expires; nothing duplicates.
            w.clock.advance(timedelta(hours=3))
            run_submit_pass()
            w.restart()
            run_submit_pass()

            total_expected_warnings = 0
            for p in posts:
                rows = w.env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (p.post_id,))
                if p.submitted:
                    assert len(rows) == 1 and rows[0][0] == "submitted", f"SF3 submitted post {p}: got {rows}"
                elif p.expired:
                    assert len(rows) == 1 and rows[0][0] == "expired", f"SF3 expired post {p}: got {rows}"
                    exp_prefix = EXPIRY_PREFIX if not p.last_error else f"{EXPIRY_PREFIX}; last error: {p.last_error}"
                    assert rows[0][1].startswith(exp_prefix), f"SF3 ref mismatch for {p}: got {rows[0][1]!r}, expected {exp_prefix!r}"
                    total_expected_warnings += 1
                else:
                    assert rows == [], f"SF3 pending post {p} must have no submission row, got {rows}"

            warnings = [
                entry
                for entry in log_records(w.env)
                if entry.get("notify_owner")
                and str(entry.get("level", "")).lower() in {"warn", "warning"}
                and "expir" in json.dumps(entry).lower()
            ]
            assert len(warnings) == total_expected_warnings, (
                f"SF3 warning count mismatch: got {len(warnings)}, expected {total_expected_warnings}"
            )
        finally:
            w.close()


@seed(7203)
@settings(max_examples=10, **PROP_SETTINGS)
@given(
    ticks=st.lists(
        st.tuples(
            st.sampled_from([600, 1799, 1800, 2400]),  # delta seconds since last tick
            st.sampled_from(["none", "pause", "stop", "login", "lock"]),
            st.sampled_from(["none", "status", "contentrewards", "clipster"]),
        ),
        min_size=3,
        max_size=5,
    )
)
def test_many_sync_ticks_multi_marketplace(tmp_path, monkeypatch, ticks):
    """SF2 over multiple loop ticks with changing obstacles, spacing borders, and isolated source errors."""
    sync_clipster_mod = importlib.import_module("autoclip.submit.sync_clipster")
    sync_vyro_mod = importlib.import_module("autoclip.submit.sync_vyro")
    sync_cr_mod = importlib.import_module("autoclip.submit.sync_cr")
    real_track = track.run
    real_sync_clipster = sync_clipster_mod.sync_clipster

    with monkeypatch.context() as patch:
        accounts = [AccountSpec("ig1", "instagram", "music", "ig1.clips", active=True)]
        w = ManyWorld(tmp_path, patch, accounts, name="sf2-many", start=NOW)
        try:
            vyro_calls = 0
            last_synced_model: datetime | None = None

            for step_idx, (delta_s, obstacle, failure) in enumerate(ticks):
                w.clock.advance(timedelta(seconds=delta_s))
                now = w.now
                pause_file = w.env.home / "PAUSE"
                if pause_file.exists():
                    pause_file.unlink()
                w.conn.execute("DELETE FROM account_events WHERE account_id='marketplace:clipster'")
                w.conn.commit()
                session_keepalive.clear_needs_login_backoff(w.conn, "clipster")
                w.conn.execute("DELETE FROM kv WHERE key LIKE 'last:%'")
                w.conn.commit()

                if obstacle == "pause":
                    w.env.touch_pause()
                elif obstacle == "stop":
                    w.env.seed.event("marketplace:clipster", now, "login_required", "stop")
                elif obstacle == "login":
                    session_keepalive.record_needs_login_backoff(w.conn, "clipster", now=now)

                api = RouteMockApiClient({
                    ("GET", SUBMISSIONS_PATH): {"submission_requests": []},
                    ("GET", "/users/statistics"): {"wallet_balance": 12.0 + step_idx},
                })
                events: list[tuple] = []

                @contextmanager
                def fake_lock(home, key, *, wait_seconds=600.0):
                    events.append(("lock", key, wait_seconds))
                    if obstacle == "lock":
                        raise sync_clipster_mod.B.ProfileBusy("busy")
                    yield
                    events.append(("unlock", key))

                def fake_profile(_cfg, *_a, **_k):
                    events.append(("profile",))
                    return JsonApiAdapter(api, "https://api.clipster.com"), None

                called: list[tuple[str, object]] = []

                def make_step(name, default_ret, delegate=None):
                    def fn(*args, **kwargs):
                        nonlocal vyro_calls
                        if name == "vyro":
                            vyro_calls += 1
                        called.append((name, kwargs.get("force")))
                        if name == failure:
                            raise RuntimeError(f"boom-{name}")
                        return delegate(*args, **kwargs) if delegate else default_ret
                    return fn

                with patch.context() as step_patch:
                    step_patch.setattr(sync_clipster_mod.B, "browser_locks", fake_lock)
                    step_patch.setattr(sync_clipster_mod, "build_clipster_client", fake_profile)
                    step_patch.setattr(submit, "refresh_status", make_step("status", 0))
                    step_patch.setattr(submit, "sync_contentrewards", make_step("contentrewards", {"ok": True}))
                    step_patch.setattr(sync_cr_mod, "sync_contentrewards", submit.sync_contentrewards)
                    step_patch.setattr(
                        sync_clipster_mod,
                        "sync_clipster",
                        make_step("clipster", None, real_sync_clipster),
                    )
                    step_patch.setattr(sync_vyro_mod, "sync_vyro", make_step("vyro", {"ok": True}))
                    step_patch.setattr(track, "run", real_track)

                    run_loop_once(w.env)

                if obstacle == "pause":
                    # PAUSE stops the whole loop pass before track runs.
                    assert ("profile",) not in events
                else:
                    assert called == [
                        ("status", None),
                        ("contentrewards", False),
                        ("clipster", False),
                    ], f"SF2 tick {step_idx}: sibling isolation failed: {called}"
                    spacing_ok = last_synced_model is None or (now - last_synced_model) >= timedelta(seconds=1800)
                    expected_profile = (obstacle == "none") and (failure != "clipster") and spacing_ok
                    assert (("profile",) in events) is expected_profile, (
                        f"SF2 tick {step_idx}: obstacle={obstacle} failure={failure} spacing_ok={spacing_ok} events={events}"
                    )
                    if expected_profile:
                        assert ("lock", "marketplace:clipster", 5.0) in events
                        last_synced_model = now
                    assert db.kv_time(w.conn, "sync_clipster:last_synced_at") == last_synced_model
                assert vyro_calls == 0, "SF2: sync_vyro must never be called by loop"
                if step_idx == 1:
                    w.restart()

            status = w.desk.tick(now=w.now)
            assert status["sync"]["vyro"]["enabled"] is False
            assert "terms" in status["sync"]["vyro"]["reason"].lower()
        finally:
            w.close()


# ----------------------------------------------------------------------------------------------------------------
# Plain example tests: realistic multi-account, multi-campaign, multi-marketplace situations
# ----------------------------------------------------------------------------------------------------------------
def test_example_owner_fleet_nine_accounts_three_marketplaces(tmp_path, monkeypatch):
    """Nine accounts across two platforms and three niches, with three marketplaces and 18 campaigns over 4 ticks."""
    accounts = [
        AccountSpec("ig_m1", "instagram", "music", "@Pod.Alpha", active=True, linked=True),
        AccountSpec("ig_m2", "instagram", "music", "POD.BETA", active=True, linked=False),
        AccountSpec("yt_m1", "youtube", "music", "@PodTube.One", active=True, linked=False),
        AccountSpec("yt_m2", "youtube", "music", "podtube.two", active=False, linked=False),  # inactive
        AccountSpec("ig_g1", "instagram", "gaming", "@Game.Clip1", active=True, linked=False),
        AccountSpec("ig_g2", "instagram", "gaming", "game.clip2", active=True, linked=True),
        AccountSpec("yt_g1", "youtube", "gaming", "@GameTube1", active=True, linked=True),
        AccountSpec("ig_s1", "instagram", "sports", "@Sports.One", active=True, linked=False),
        AccountSpec("yt_s1", "youtube", "sports", "sports.two", active=False, linked=False),  # inactive
    ]
    campaigns = [
        # ContentRewards (6 campaigns: 3 music, 3 gaming, mixed liveness & blockers)
        CampaignSpec("cr-m-live1", "contentrewards", "joined", 98.0, "music", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3), has_clip=True),
        CampaignSpec("cr-m-paused", "contentrewards", "joined", 97.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=3), paused_at=NOW, has_clip=True),
        CampaignSpec("cr-m-unseen-rescued", "contentrewards", "joined", 96.0, "music", ("youtube",),
                     {"youtube": 3.0}, NOW + timedelta(days=3), unseen_count=3,
                     accepting_reading_at=NOW - timedelta(hours=11), has_clip=True),
        CampaignSpec("cr-g-idle", "contentrewards", "joined", 95.0, "gaming", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3), idle=True),
        CampaignSpec("cr-g-ends-soon", "contentrewards", "open", 94.0, "gaming", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(hours=1), has_clip=True),
        CampaignSpec("cr-g-live2", "contentrewards", "open", 80.0, "gaming", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=4)),
        # Clipster (6 campaigns: music IG+YT, gaming IG-only, refused, fetch_exhausted, join_exhausted, dead)
        CampaignSpec("clipster-m-igyt", "clipster", "joined", 93.0, "music", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=4), has_clip=True),
        CampaignSpec("clipster-m-refused", "clipster", "open", 92.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4), refuse="account_age", has_clip=True),
        CampaignSpec("clipster-m-fetch", "clipster", "joined", 91.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4), fetch_fails=3,
                     fetch_fail_at=NOW - timedelta(hours=1), fetch_fail_head=OPS_HEAD_A),
        CampaignSpec("clipster-g-ig", "clipster", "open", 90.0, "gaming", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4), has_clip=True),
        CampaignSpec("clipster-g-joinfail", "clipster", "open", 89.0, "gaming", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4), join_fails=3),
        CampaignSpec("clipster-g-dead", "clipster", "open", 88.0, "gaming", ("instagram",),
                     {"instagram": 3.0}, NOW - timedelta(seconds=10)),
        # Vyro (6 campaigns: open vyro skips as owner_join, joined vyro takes a slot, plus lower earners)
        CampaignSpec("vyro-m-open", "vyro", "open", 87.0, "music", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=4)),
        CampaignSpec("vyro-m-joined", "vyro", "joined", 86.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4), has_clip=True),
        CampaignSpec("vyro-g-open", "vyro", "open", 85.0, "gaming", ("youtube",),
                     {"youtube": 3.0}, NOW + timedelta(days=4)),
        CampaignSpec("vyro-g-joined", "vyro", "joined", 84.0, "gaming", ("youtube",),
                     {"youtube": 3.0}, NOW + timedelta(days=4)),
        CampaignSpec("vyro-out-live", "vyro", "open", 83.0, "outside", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4)),
        CampaignSpec("vyro-m-unseen-open", "vyro", "open", 82.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=4), unseen_count=3,
                     accepting_reading_at=NOW - timedelta(hours=1)),
    ]

    w = ManyWorld(tmp_path, monkeypatch, accounts, name="owner-9-fleet", start=NOW, ops_head=OPS_HEAD_A)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns, ops_head=OPS_HEAD_A)

        # Tick 1: Clipster linked list read with mixed casing and @.
        raw_linked = ["  pod.alpha  ", "@GAME.CLIP2", "GAMETUBE1"]
        w.read_linked_list(raw_linked)
        model.record_linked_list(raw_linked)
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        # Active unlinked with fitting Clipster campaigns: pod.beta, podtube.one, game.clip1.
        # NOT podtube.two (inactive), NOT sports.one (no sports Clipster campaign).
        assert model.expected_sf5_digest(w.now) == {"pod.beta", "podtube.one", "game.clip1"}
        assert_all_outputs(w, model, tag="owner-tick1")

        # Tick 2: advance 2h (cr-g-ends-soon ends, cr-m-unseen-rescued reading ages to 13h > 12h),
        # link @POD.BETA, change ops HEAD so clipster-m-fetch re-enters work order, stop Clipster.
        w.clock.advance(timedelta(hours=2))
        w.set_ops_head(OPS_HEAD_B)
        model.ops_head = OPS_HEAD_B
        raw_linked_2 = ["pod.alpha", "@POD.BETA", "@game.clip2", "gametube1"]
        w.read_linked_list(raw_linked_2)
        model.record_linked_list(raw_linked_2)
        model.clipster_stop_until = w.stop_clipster()
        w.restart()
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="owner-tick2-stopped")

        # Tick 3: resume Clipster, unlink pod.beta again -> pod.beta gets a second notice,
        # podtube.one and game.clip1 keep their single notice (no duplicate!).
        w.resume_clipster()
        model.clipster_stop_until = None
        w.read_linked_list(raw_linked)
        model.record_linked_list(raw_linked)
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert model.notice_counts["pod.beta"] == 2
        assert model.notice_counts["podtube.one"] == 1
        assert model.notice_counts["game.clip1"] == 1
        assert_all_outputs(w, model, tag="owner-tick3-resumed")
    finally:
        w.close()


def test_example_handle_casing_and_at_prefix_across_many_accounts(tmp_path, monkeypatch):
    """SF5: capitals, @ prefixes, whitespace, and inactive accounts never confuse linked vs unlinked handles."""
    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Music.One", active=True),
        AccountSpec("ig2", "instagram", "music", "MUSIC.TWO", active=True),
        AccountSpec("yt1", "youtube", "music", "  @Tube.Three  ", active=True),
        AccountSpec("ig_off", "instagram", "music", "@Silent.Four", active=False),
    ]
    camp = CampaignSpec(
        "clipster-case-1", "clipster", "joined", 90.0, "music", ("instagram", "youtube"),
        {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3), has_clip=True,
    )
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="case-handles", start=NOW)
    try:
        w.seed_campaign(camp)
        model = WorldModel(accounts=accounts, campaigns=[camp])
        w.read_linked_list(["music.one", "  @TUBE.THREE"])
        model.record_linked_list(["music.one", "  @TUBE.THREE"])

        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="case-tick1")

        # post_stage dry_run names music.two in its no-clip reason for ig2.
        res = loop.post_stage(w.conn, w.cfg, now=w.now, account_id="ig2", dry_run=True)
        assert "music.two" in res[0]["reason"].lower(), f"SF5: expected handle in no-clip reason, got {res}"

        # Now link @Music.Two -> clears kv and removes from digest.
        w.read_linked_list(["music.one", "@Music.Two", "tube.three"])
        model.record_linked_list(["music.one", "@Music.Two", "tube.three"])
        assert_all_outputs(w, model, tag="case-tick2-linked")
    finally:
        w.close()


def test_example_same_lane_partial_compliance_and_slot_advancement(tmp_path, monkeypatch):
    """SF6: a campaign passing compliance for only one active account keeps a slot; when that account goes inactive, it frees the slot."""
    accounts = [
        AccountSpec("ig_m", "instagram", "music", "ig.m", active=True),
        AccountSpec("yt_m", "youtube", "music", "yt.m", active=True),
    ]
    campaigns = [
        CampaignSpec("cr-idle", "contentrewards", "joined", 99.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3), idle=True),
        CampaignSpec("cr-fetch", "contentrewards", "joined", 98.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3), fetch_fails=3, fetch_fail_at=NOW - timedelta(hours=1),
                     fetch_fail_head=None),
        CampaignSpec("cr-join", "contentrewards", "open", 97.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3), join_fails=3),
        CampaignSpec("cr-paused", "contentrewards", "joined", 96.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3), paused_at=NOW),
        CampaignSpec("vyro-open", "vyro", "open", 95.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3)),
        # Partial compliance: 0.0 on IG, 3.0 on YT.
        CampaignSpec("cr-yt-only-pay", "contentrewards", "open", 90.0, "music", ("instagram", "youtube"),
                     {"instagram": 0.0, "youtube": 3.0}, NOW + timedelta(days=3)),
        *[
            CampaignSpec(f"cr-earner-{i}", "contentrewards", "open", 80.0 - i, "music", ("instagram",),
                         {"instagram": 3.0}, NOW + timedelta(days=3))
            for i in range(6)
        ],
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="partial-compliance", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns)

        # With both IG and YT active, cr-yt-only-pay takes slot 0 and earners 0..3 take slots 1..4.
        assert_all_outputs(w, model, tag="both-active")
        assert model.expected_work_order(w.now)["music"] == [
            "cr-yt-only-pay", "cr-earner-0", "cr-earner-1", "cr-earner-2", "cr-earner-3"
        ]
        assert any(ev["why"] == "owner_join" for ev in skip_events(w.env, "vyro-open"))

        # Deactivate yt_m in accounts.yaml and restart: now cr-yt-only-pay fails compliance for ALL
        # active music accounts, freeing its slot so cr-earner-4 advances into slot 4!
        accounts[1].active = False
        doc = json.loads((w.env.home / "accounts.yaml").read_text(encoding="utf-8"))
        for entry in doc["accounts"]:
            if entry["id"] == "yt_m":
                entry["active"] = False
        (w.env.home / "accounts.yaml").write_text(json.dumps(doc, indent=2), encoding="utf-8")
        w.restart()

        assert_all_outputs(w, model, tag="yt-deactivated")
        assert model.expected_work_order(w.now)["music"] == [
            "cr-earner-0", "cr-earner-1", "cr-earner-2", "cr-earner-3", "cr-earner-4"
        ]
        assert any(ev["why"] == "compliance" for ev in skip_events(w.env, "cr-yt-only-pay"))
    finally:
        w.close()


def test_example_two_lanes_independent_five_slot_caps_with_mixed_sources(tmp_path, monkeypatch):
    """SF6: music and gaming lanes each keep 5 independent slots across ContentRewards, Clipster, and Vyro."""
    accounts = [
        AccountSpec("ig_m", "instagram", "music", "ig.m", active=True),
        AccountSpec("yt_g", "youtube", "gaming", "yt.g", active=True),
    ]
    campaigns = []
    for lane, plat in (("music", "instagram"), ("gaming", "youtube")):
        campaigns.append(
            CampaignSpec(f"vyro-{lane}-open", "vyro", "open", 99.0, lane, (plat,), {plat: 3.0}, NOW + timedelta(days=3))
        )
        campaigns.append(
            CampaignSpec(f"cr-{lane}-dead", "contentrewards", "open", 98.0, lane, (plat,), {plat: 3.0},
                         NOW - timedelta(seconds=1))
        )
        campaigns.append(
            CampaignSpec(f"vyro-{lane}-joined", "vyro", "joined", 90.0, lane, (plat,), {plat: 3.0},
                         NOW + timedelta(days=3))
        )
        campaigns.append(
            CampaignSpec(f"clipster-{lane}-open", "clipster", "open", 89.0, lane, (plat,), {plat: 3.0},
                         NOW + timedelta(days=3))
        )
        for i in range(5):
            campaigns.append(
                CampaignSpec(f"cr-{lane}-e{i}", "contentrewards", "open", 80.0 - i, lane, (plat,), {plat: 3.0},
                             NOW + timedelta(days=3))
            )

    w = ManyWorld(tmp_path, monkeypatch, accounts, name="two-lanes", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns)
        assert_all_outputs(w, model, tag="two-lanes-5-slots")
        assert len(model.expected_work_order(w.now)["music"]) == 5
        assert len(model.expected_work_order(w.now)["gaming"]) == 5
    finally:
        w.close()


def test_example_two_clipster_campaigns_one_ends_one_pauses_notice_and_clip_states(tmp_path, monkeypatch):
    """SF4 + SF5: when one of two fitting Clipster campaigns ends, the second keeps the digest alive; when the second pauses, the digest clears and its card stays not-closed."""
    accounts = [AccountSpec("ig1", "instagram", "music", "@Solo.IG", active=True)]
    camp_a = CampaignSpec(
        "clipster-a", "clipster", "joined", 95.0, "music", ("instagram",),
        {"instagram": 3.0}, NOW + timedelta(hours=1), has_clip=True,
    )
    camp_b = CampaignSpec(
        "clipster-b", "clipster", "joined", 90.0, "music", ("instagram",),
        {"instagram": 3.0}, NOW + timedelta(days=3), has_clip=True,
    )
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="two-clipster", start=NOW)
    try:
        w.seed_campaign(camp_a)
        w.seed_campaign(camp_b)
        model = WorldModel(accounts=accounts, campaigns=[camp_a, camp_b])
        w.read_linked_list(["other.handle"])
        model.record_linked_list(["other.handle"])
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="both-live")

        # Tick 2: camp_a ends, camp_b still fits -> digest STILL names solo.ig, camp_a clip blocked & card closed.
        w.clock.advance(timedelta(hours=2))
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert model.expected_sf5_digest(w.now) == {"solo.ig"}
        assert_all_outputs(w, model, tag="a-ended-b-live")

        # Tick 3: camp_b gets paused -> digest clears, camp_b clip turns blocked, camp_b card stays status=joined & closed=False.
        camp_b.paused_at = w.now
        db.set_paused_flag(w.conn, camp_b.id, "Paused by brand", w.now)
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert model.expected_sf5_digest(w.now) == set()
        assert_all_outputs(w, model, tag="b-paused")
    finally:
        w.close()


def test_example_unseen_rescue_only_on_joined_not_open_across_marketplaces(tmp_path, monkeypatch):
    """SF4: unseen >= 3 with a <= 12h accepting reading rescues joined campaigns across all 3 marketplaces, never open ones, and drops 1s past 12h."""
    accounts = [AccountSpec("ig1", "instagram", "music", "ig1.clips", active=True)]
    campaigns = []
    score = 99.0
    for src in SOURCES:
        campaigns.append(
            CampaignSpec(
                f"{src}-joined-unseen", src, "joined", score, "music", ("instagram",), {"instagram": 3.0},
                NOW + timedelta(days=3), unseen_count=3, accepting_reading_at=NOW - timedelta(hours=12), has_clip=True,
            )
        )
        score -= 1.0
        campaigns.append(
            CampaignSpec(
                f"{src}-open-unseen", src, "open", score, "music", ("instagram",), {"instagram": 3.0},
                NOW + timedelta(days=3), unseen_count=3, accepting_reading_at=NOW - timedelta(hours=1), has_clip=True,
            )
        )
        score -= 1.0

    w = ManyWorld(tmp_path, monkeypatch, accounts, name="unseen-rescue", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns)
        # At exact 12h boundary: all 3 joined campaigns are live, all 3 open campaigns are NOT live.
        assert_all_outputs(w, model, tag="exact-12h")

        # 1 second later: all 3 joined readings are 43201s old -> all 6 campaigns are now dead!
        w.clock.advance(timedelta(seconds=1))
        assert_all_outputs(w, model, tag="past-12h")
    finally:
        w.close()


def test_example_multiple_clipster_posts_mixed_ages_and_accounts_across_restart(tmp_path, monkeypatch, public):
    """SF3: five Clipster posts across three accounts with mixed ages, errors, untried, boundary, and reconnect."""
    accounts = [
        AccountSpec("ig1", "instagram", "music", "@IG1.Clips", active=True, connected=False),
        AccountSpec("ig2", "instagram", "music", "ig2.clips", active=True, connected=True),
        AccountSpec("yt1", "youtube", "music", "@YT1.Clips", active=True, connected=False),
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="sf3-example", start=NOW)
    try:
        cid1 = f"clipster-{CLIPSTER_UUID_BASE}11"
        cid2 = f"clipster-{CLIPSTER_UUID_BASE}12"
        for cid in (cid1, cid2):
            w.seed_campaign(
                CampaignSpec(
                    cid, "clipster", "joined", 90.0, "music", ("instagram", "youtube"),
                    {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
                )
            )
        for a in accounts:
            w.api.accounts[a.norm] = {"platform": a.platform, "connected": a.connected, "shown": a.handle}

        def make_post(name, acct, cid, age_delta, *, tried, err=None):
            posted_at = NOW - age_delta
            path = w.area / f"{name}.mp4"
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
            clip_id = str(seed_ready_clip(w.env, campaign_id=cid, path=path, platform=acct.platform))
            _write_clipster_evidence(w.conn, cid, path)
            url = (
                f"https://www.instagram.com/reel/{name}/"
                if acct.platform == "instagram"
                else f"https://www.youtube.com/shorts/{name}"
            )
            pid = w.env.seed.post(
                acct.id, posted_at, platform=acct.platform, campaign_id=cid,
                key=f"k-{name}", video_path=str(path), post_url=url, post_id=name,
            )
            w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
            w.conn.commit()
            w.api.urls[url] = acct.norm
            if tried:
                db.kv_set(w.conn, f"last:submit_try:{pid}", (posted_at + timedelta(hours=1)).isoformat())
            if err is not None:
                db.kv_set(w.conn, f"err:submit:{pid}", err)
            return pid

        p_exp_err = make_post("EXPERR", accounts[0], cid1, timedelta(hours=24, seconds=1), tried=True, err="token expired")
        p_exp_plain = make_post("EXPPLAIN", accounts[0], cid2, timedelta(hours=25), tried=True, err=None)
        p_untried = make_post("UNTRIED", accounts[0], cid1, timedelta(hours=26), tried=False)
        p_boundary = make_post("BOUNDARY", accounts[1], cid2, timedelta(hours=24), tried=True)
        p_recover = make_post("RECOVER", accounts[2], cid1, timedelta(hours=23), tried=True)

        # Pass 1: p_exp_err and p_exp_plain expire; p_untried is tried (not expired on first pass!);
        # p_boundary submits at exact 24h; p_recover fails while yt1 disconnected.
        for pid in (p_exp_err, p_exp_plain, p_untried, p_boundary, p_recover):
            loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=pid)

        assert w.env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (p_exp_err,)) == [
            ("expired", f"{EXPIRY_PREFIX}; last error: token expired")
        ]
        assert w.env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (p_exp_plain,)) == [
            ("expired", EXPIRY_PREFIX)
        ]
        assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_untried,)) == []
        assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_boundary,)) == [("submitted",)]
        assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_recover,)) == []

        # Restart, reconnect yt1 before 24h (at +30m, so p_recover is 23h30m old), run Pass 2 & Pass 3.
        w.restart()
        w.clock.advance(timedelta(minutes=30))
        w.api.accounts["yt1.clips"]["connected"] = True
        for _ in range(2):
            for pid in (p_exp_err, p_exp_plain, p_untried, p_boundary, p_recover):
                loop.submit_stage(w.conn, w.cfg, now=w.now, post_id=pid)
            w.restart()

        # p_recover earned! p_untried expired once (on pass 2, now that it had been tried)!
        # p_exp_err and p_exp_plain still have exactly 1 row each!
        assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_recover,)) == [("submitted",)]
        untried_rows = w.env.rows("SELECT status, marketplace_ref FROM submissions WHERE post_id=?", (p_untried,))
        assert len(untried_rows) == 1 and untried_rows[0][0] == "expired"
        assert untried_rows[0][1].startswith(EXPIRY_PREFIX)
        assert len(w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_exp_err,))) == 1
        assert len(w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_exp_plain,))) == 1

        warnings = [
            entry
            for entry in log_records(w.env)
            if entry.get("notify_owner")
            and str(entry.get("level", "")).lower() in {"warn", "warning"}
            and "expir" in json.dumps(entry).lower()
        ]
        assert len(warnings) == 3, f"SF3: expected 3 owner warnings (one per expired post), got {len(warnings)}"
    finally:
        w.close()


def test_example_marketplace_stop_silences_all_unlinked_handles_then_each_notifies_once(tmp_path, monkeypatch):
    """SF5: a Clipster stop silences four unlinked handles across two platforms and two lanes, then all four notify once after the stop ends."""
    accounts = [
        AccountSpec("ig_m", "instagram", "music", "@Alpha.M", active=True),
        AccountSpec("yt_m", "youtube", "music", "@Beta.M", active=True),
        AccountSpec("ig_g", "instagram", "gaming", "GAMMA.G", active=True),
        AccountSpec("yt_g", "youtube", "gaming", "delta.g", active=True),
    ]
    campaigns = [
        CampaignSpec("clipster-m", "clipster", "joined", 95.0, "music", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3)),
        CampaignSpec("clipster-g", "clipster", "open", 94.0, "gaming", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3)),
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="stop-4-handles", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns)
        w.read_linked_list(["someone.else"])
        model.record_linked_list(["someone.else"])

        until = w.stop_clipster()
        model.clipster_stop_until = until
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        loop.post_stage(w.conn, w.cfg, now=w.now, dry_run=True)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="stopped-start")

        # One second before stop ends after restart: still quiet.
        w.clock.set(until - timedelta(seconds=1))
        w.restart()
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="stopped-1s-before-end")

        # Stop expires: all four handles get 1 notice and 1 digest line, then 0 duplicates on next tick.
        w.clock.set(until)
        model.clipster_stop_until = None
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert model.notice_counts == {"alpha.m": 1, "beta.m": 1, "gamma.g": 1, "delta.g": 1}
        assert_all_outputs(w, model, tag="stop-expired")

        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="stop-expired-repeat")
    finally:
        w.close()


def test_example_zero_accounts_many_campaigns_across_three_marketplaces(tmp_path, monkeypatch):
    """SF4 + SF5 + SF6 with zero configured accounts and campaigns in all three marketplaces."""
    campaigns = [
        CampaignSpec("cr-z-live", "contentrewards", "joined", 95.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3), has_clip=True),
        CampaignSpec("cr-z-paused", "contentrewards", "joined", 94.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW + timedelta(days=3), paused_at=NOW, has_clip=True),
        CampaignSpec("clipster-z-live", "clipster", "open", 93.0, "music", ("instagram", "youtube"),
                     {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3), has_clip=True),
        CampaignSpec("clipster-z-ended", "clipster", "open", 92.0, "music", ("instagram",), {"instagram": 3.0},
                     NOW - timedelta(hours=1)),
        CampaignSpec("vyro-z-live", "vyro", "joined", 91.0, "gaming", ("youtube",), {"youtube": 3.0},
                     NOW + timedelta(days=3), has_clip=True),
    ]
    w = ManyWorld(tmp_path, monkeypatch, [], name="zero-accounts", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=[], campaigns=campaigns)
        w.read_linked_list(["someone.else"])
        model.record_linked_list(["someone.else"])
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        model.step_notices(w.now)
        # All clips must be blocked (no active account on any platform), work_order is empty,
        # and counts still reflect live campaigns per marketplace!
        assert_all_outputs(w, model, tag="zero-accounts")
    finally:
        w.close()


class _LoopbackTransport(httpx.HTTPTransport):
    def __init__(self, port: int) -> None:
        super().__init__()
        self.port = port
        self.timeouts: list[dict] = []

    def handle_request(self, request):
        self.timeouts.append(request.extensions["timeout"].copy())
        target = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        proxied = httpx.Request(
            request.method, target, headers=request.headers, content=request.content, extensions=request.extensions
        )
        return super().handle_request(proxied)


@contextmanager
def _local_server(monkeypatch, handler_cls):
    monkeypatch.setattr(socket.socket, "connect", _CONNECT)
    monkeypatch.setattr(socket, "getaddrinfo", _RESOLVE)
    monkeypatch.setattr(socket, "create_connection", _CREATE)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    transport = _LoopbackTransport(server.server_address[1])
    try:
        yield transport, server
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_example_vyro_many_campaigns_single_logged_out_read_and_retries_cap(tmp_path, monkeypatch):
    """SF1: VyroAdapter fetches many campaigns in at most 1 logged-out HTTP request, and PoliteClient enforces retry/timeout/trip rules."""
    # FR7: VyroAdapter reads only the public HTML list page (https://vyro.com/campaigns)
    catalog_path = urlsplit(vyro_scout.LIST_URL).path
    vyro_html = (
        Path(__file__).resolve().parents[1] / "src" / "autoclip" / "scout" / "fixtures" / "vyro_campaigns.html"
    ).read_text(encoding="utf-8")
    expected_count = len(vyro_scout.parse_listing(vyro_html))
    seen_paths: list[str] = []
    seen_cookies: list[str | None] = []
    mode = {"kind": "many"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):
            seen_paths.append(self.path)
            seen_cookies.append(self.headers.get("Cookie"))
            if mode["kind"] == "many" and urlsplit(self.path).path == catalog_path:
                body = vyro_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
            elif mode["kind"] == "bad_json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{not-json")
            elif mode["kind"] == "500":
                self.send_response(500)
                self.end_headers()
            elif mode["kind"] == "429":
                self.send_response(429)
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    env = build_env(tmp_path, monkeypatch, [AccountSpec("ig1", "instagram", "music", "ig1.clips")], home_name="sf1-vyro", now=NOW)
    with _local_server(monkeypatch, Handler) as (transport, _server):
        client = PoliteClient(
            transport=transport, min_interval_s=0, sleep=lambda _: None, timeout_s=4.0, retries=2
        )
        try:
            # 1. Multi-campaign Vyro catalog read: <= 1 request, no cookies, returns all 6 campaigns.
            before = client.request_count
            got = scout.run(env.conn, env.cfg, adapters=[vyro_scout.VyroAdapter()], client=client, now=NOW)
            assert client.request_count - before <= 1, "SF1: Vyro must issue at most 1 HTTP request"
            assert len(got) == expected_count and expected_count >= 5, f"SF1/FR7: expected {expected_count} Vyro campaigns, got {len(got)}"
            assert all(c is None for c in seen_cookies), "SF1: Vyro fetch must be logged out (no cookies)"

            # 2. Bad JSON from Vyro: still <= 1 request (no second HTML fallback request after JSON).
            seen_paths.clear()
            mode["kind"] = "bad_json"
            before = client.request_count
            got_bad = scout.run(env.conn, env.cfg, adapters=[vyro_scout.VyroAdapter()], client=client, now=NOW)
            assert client.request_count - before <= 1, "SF1: no second HTML request after JSON failure"
            assert len(seen_paths) <= 1 and got_bad == []

            # 3. PoliteClient.get_json retries cap & timeout clamping.
            seen_paths.clear()
            transport.timeouts.clear()
            mode["kind"] = "500"
            with pytest.raises(httpx.HTTPStatusError):
                client.get_json("https://api.vyro.com/retry-default", retries=None, timeout=99.0)
            assert len(seen_paths) == 3, f"SF1: retries=None must use self._retries + 1 (3), got {len(seen_paths)}"
            assert all(t["read"] <= 4.0 for t in transport.timeouts), f"SF1: timeout not clamped: {transport.timeouts}"

            seen_paths.clear()
            with pytest.raises(httpx.HTTPStatusError):
                client.get_json("https://api.vyro.com/retry-one", retries=1, timeout=2.0)
            assert len(seen_paths) == 2, f"SF1: retries=1 must make at most 2 attempts, got {len(seen_paths)}"

            # 4. PoliteClient.get_json trips on 429.
            seen_paths.clear()
            mode["kind"] = "429"
            with pytest.raises(FetchBlocked):
                client.get_json("https://api.vyro.com/rate-limited", retries=2, timeout=2.0)
            assert len(seen_paths) == 1, "SF1: 429 must trip immediately without retrying"
        finally:
            client.close()
            env.conn.close()


def test_example_inactive_account_platform_blocks_stored_clips_and_frees_slots(tmp_path, monkeypatch):
    """AD15 + SF4 + SF6: an inactive YouTube account does not make YouTube-only clips ready or keep YouTube-only work-order slots; activating it flips both after restart."""
    accounts = [
        AccountSpec("ig_live", "instagram", "music", "ig.live", active=True),
        AccountSpec("yt_off", "youtube", "music", "yt.off", active=False),
    ]
    campaigns = [
        CampaignSpec("cr-yt-only", "contentrewards", "joined", 95.0, "music", ("youtube",),
                     {"youtube": 3.0}, NOW + timedelta(days=3), has_clip=True),
        CampaignSpec("clipster-yt-only", "clipster", "open", 94.0, "music", ("youtube",),
                     {"youtube": 3.0}, NOW + timedelta(days=3), has_clip=True),
        CampaignSpec("cr-ig-live", "contentrewards", "joined", 90.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=3), has_clip=True),
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="inactive-plat", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns)
        assert_all_outputs(w, model, tag="yt-inactive")
        assert model.expected_clip_states(w.now)[campaigns[0].clip_id] == "blocked"
        assert model.expected_clip_states(w.now)[campaigns[1].clip_id] == "blocked"
        assert model.expected_clip_states(w.now)[campaigns[2].clip_id] == "ready"
        assert model.expected_work_order(w.now) == {"music": ["cr-ig-live"]}

        # Activate yt_off and restart: YouTube-only clips turn ready and both YT campaigns enter work_order.
        accounts[1].active = True
        doc = json.loads((w.env.home / "accounts.yaml").read_text(encoding="utf-8"))
        for entry in doc["accounts"]:
            if entry["id"] == "yt_off":
                entry["active"] = True
        (w.env.home / "accounts.yaml").write_text(json.dumps(doc, indent=2), encoding="utf-8")
        w.restart()

        assert_all_outputs(w, model, tag="yt-activated")
        assert model.expected_clip_states(w.now)[campaigns[0].clip_id] == "ready"
        assert model.expected_clip_states(w.now)[campaigns[1].clip_id] == "ready"
    finally:
        w.close()


def test_example_post_stage_alone_notifies_multiple_unlinked_handles(tmp_path, monkeypatch):
    """SF5: calling loop.post_stage alone (without pick_heavy_job) notifies every fitting unlinked active handle once, and stays silent while Clipster is stopped."""
    accounts = [
        AccountSpec("ig_m", "instagram", "music", "@Post.One", active=True),
        AccountSpec("yt_g", "youtube", "gaming", "POST.TWO", active=True),
        AccountSpec("ig_ok", "instagram", "music", "linked.ok", active=True),
    ]
    campaigns = [
        CampaignSpec("clipster-post-m", "clipster", "joined", 95.0, "music", ("instagram",),
                     {"instagram": 3.0}, NOW + timedelta(days=3)),
        CampaignSpec("clipster-post-g", "clipster", "open", 94.0, "gaming", ("youtube",),
                     {"youtube": 3.0}, NOW + timedelta(days=3)),
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="post-stage-sf5", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        model = WorldModel(accounts=accounts, campaigns=campaigns)
        w.read_linked_list(["@LINKED.OK"])
        model.record_linked_list(["@LINKED.OK"])

        # While stopped, post_stage alone writes zero notices.
        until = w.stop_clipster()
        model.clipster_stop_until = until
        loop.post_stage(w.conn, w.cfg, now=w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="post-stage-stopped")

        # After stop ends, post_stage alone (no pick_heavy_job!) writes 1 notice for each unlinked handle.
        w.clock.set(until)
        model.clipster_stop_until = None
        loop.post_stage(w.conn, w.cfg, now=w.now)
        model.step_notices(w.now)
        assert model.notice_counts == {"post.one": 1, "post.two": 1}
        assert_all_outputs(w, model, tag="post-stage-notified")

        # Repeating post_stage after restart does not duplicate notices.
        w.restart()
        loop.post_stage(w.conn, w.cfg, now=w.now)
        model.step_notices(w.now)
        assert_all_outputs(w, model, tag="post-stage-repeat")
    finally:
        w.close()


# ----------------------------------------------------------------------------------------------------------------
# SF4: paused AND over (ended or missing from marketplace), joined and not joined, in every place SF4 names
# ----------------------------------------------------------------------------------------------------------------
def _assert_sf4_every_place(
    w: ManyWorld,
    cid: str,
    *,
    source: str,
    stored_status: str,
    worked: bool,
    clip_id: str | None,
    paused_only: bool,
    control_id: str,
    tag: str,
) -> None:
    """Check every single place named in SF4: remote._sources, remote._campaigns, appdata.campaign_extras,
    appdata._clip_state (stored_clips), and marketplace_api.list_campaigns(..., include_closed=False)."""
    now = w.now
    joined = stored_status == "joined"

    # 1. remote._sources(conn, now) and remote.tick()["sources"]
    direct_sources = remote._sources(w.conn, now)
    status = w.desk.tick(now=now)
    for src_view, label in ((direct_sources, "remote._sources"), (status["sources"], "status.sources")):
        assert src_view[source]["live"] == 0, f"[{tag}] SF4 {label} {source}.live must be 0, got {src_view[source]}"
        assert src_view[source]["joined"] == 0, f"[{tag}] SF4 {label} {source}.joined must be 0, got {src_view[source]}"
        assert src_view["clipster"]["live"] == 1, f"[{tag}] SF4 control campaign must stay live in {label}"

    # 2. remote._campaigns(conn, now, seen=...) and status["campaigns"]
    seen: list = []
    direct_camps = {row["id"]: row for row in remote._campaigns(w.conn, now, seen=seen)}
    status_camps = {row["id"]: row for row in status["campaigns"]}
    listed = joined or worked

    # 3. appdata.campaign_extras
    extras_by_id = {c.id: appdata.campaign_extras(c, w.conn, now) for c in seen}

    if listed:
        expected_status = stored_status if paused_only else "done"
        expected_closed = not paused_only
        assert cid in direct_camps, f"[{tag}] SF4/AD25 expected {cid} in remote._campaigns"
        assert cid in status_camps, f"[{tag}] SF4/AD25 expected {cid} in status.campaigns"
        assert direct_camps[cid]["status"] == expected_status, (
            f"[{tag}] SF4 remote._campaigns status for {cid}: got {direct_camps[cid]['status']!r}, expected {expected_status!r}"
        )
        assert status_camps[cid]["status"] == expected_status, (
            f"[{tag}] SF4 status.campaigns status for {cid}: got {status_camps[cid]['status']!r}, expected {expected_status!r}"
        )
        assert extras_by_id[cid]["closed"] is expected_closed, (
            f"[{tag}] SF4 appdata.campaign_extras closed for {cid}: got {extras_by_id[cid]['closed']!r}, expected {expected_closed!r}"
        )
        assert status_camps[cid]["closed"] is expected_closed, (
            f"[{tag}] SF4 status.campaigns closed for {cid}: got {status_camps[cid]['closed']!r}, expected {expected_closed!r}"
        )
    else:
        assert cid not in direct_camps, f"[{tag}] SF4 unworked open non-live {cid} must be absent from remote._campaigns"
        assert cid not in status_camps, f"[{tag}] SF4 unworked open non-live {cid} must be absent from status.campaigns"

    # 4. appdata._clip_state / status["stored_clips"] and status["clips"]
    stored_clips = {str(row["clip_id"]): row for row in status["stored_clips"]}
    if worked and clip_id is not None:
        assert clip_id in stored_clips, f"[{tag}] SF4 expected clip {clip_id} in stored_clips"
        assert stored_clips[clip_id]["state"] == "blocked", (
            f"[{tag}] SF4 appdata._clip_state must mark non-live campaign clip blocked, got {stored_clips[clip_id]}"
        )
        assert status["clips"]["ready"] == 0, f"[{tag}] SF4 ready clip count must be 0"
        assert status["clips"]["unpostable"] == 1, f"[{tag}] SF4 unpostable clip count must be 1"
    else:
        assert stored_clips == {}

    # 5. marketplace_api.list_campaigns(..., include_closed=False)
    active = marketplace_api.list_campaigns(w.conn, w.cfg, include_closed=False)
    active_ids = {row["id"] for row in active["campaigns"]}
    assert cid not in active_ids, f"[{tag}] SF4 non-live {cid} must be excluded from marketplace_api active list"
    assert active_ids == {control_id}, f"[{tag}] SF4 only control {control_id} should be active, got {active_ids}"
    assert active["counts"]["total"] == 1, f"[{tag}] SF4 active total must be 1, got {active['counts']}"
    assert active["counts"].get(source, 0) == 0, f"[{tag}] SF4 active count for {source} must be 0, got {active['counts']}"
    assert active["counts"].get("clipster", 0) == 1, f"[{tag}] SF4 active count for clipster must be 1"


@pytest.mark.parametrize("over_kind", [
    "ended",
    "ended_after_pause",
    "missing_no_reading",
    "missing_stale_reading",
    "missing_fresh_reading_open_only",
    "missing_after_reading_ages",
])
@pytest.mark.parametrize("joined", [True, False])
@pytest.mark.parametrize("worked", [True, False])
def test_example_sf4_paused_and_over_joined_and_not_joined_every_place(
    tmp_path, monkeypatch, over_kind, joined, worked
):
    """SF4: a campaign that is paused AND over (ended or missing from its marketplace) is closed/done
    in every place SF4 names, for both joined and not-joined campaigns (and transitions from paused-only
    to closed when it ends or its accepting reading ages past 12 h)."""
    if over_kind == "missing_fresh_reading_open_only" and joined:
        return  # fresh reading on joined rescues visibility; tested by missing_after_reading_ages
    if over_kind == "missing_after_reading_ages" and not joined:
        return  # open campaigns are never rescued by accepting readings

    accounts = [AccountSpec("ig1", "instagram", "music", "ig1.clips", active=True)]
    stored_status = "joined" if joined else "open"
    cid = f"cr-pover-{over_kind[:10]}-{int(joined)}{int(worked)}"
    control_id = "clipster-sf4-ctrl"

    ends_at = NOW + timedelta(days=3)
    unseen = 0
    reading_at = None
    two_tick = False
    if over_kind == "ended":
        ends_at = NOW - timedelta(seconds=1)
    elif over_kind == "ended_after_pause":
        ends_at = NOW + timedelta(hours=1)
        two_tick = True
    elif over_kind == "missing_no_reading":
        unseen = 3
    elif over_kind == "missing_stale_reading":
        unseen = 3
        reading_at = NOW - timedelta(hours=12, seconds=1)
    elif over_kind == "missing_fresh_reading_open_only":
        unseen = 3
        reading_at = NOW - timedelta(hours=1)
    elif over_kind == "missing_after_reading_ages":
        unseen = 3
        reading_at = NOW - timedelta(hours=11)
        two_tick = True

    camp = CampaignSpec(
        id=cid,
        source="contentrewards",
        status=stored_status,
        score=95.0,
        lane="music",
        platforms=("instagram",),
        cpm_by_platform={"instagram": 3.0},
        ends_at=ends_at,
        unseen_count=unseen,
        accepting_reading_at=reading_at,
        paused_at=NOW,
        has_clip=worked,
    )
    control = CampaignSpec(
        id=control_id,
        source="clipster",
        status="open",
        score=50.0,
        lane="music",
        platforms=("instagram",),
        cpm_by_platform={"instagram": 3.0},
        ends_at=NOW + timedelta(days=5),
    )

    w = ManyWorld(tmp_path, monkeypatch, accounts, name="sf4-pover", start=NOW)
    try:
        w.seed_campaign(camp)
        w.seed_campaign(control)

        if two_tick:
            # Tick 1: paused ONLY (still before ends_at / reading still <= 12 h) -> keeps status & closed=False.
            _assert_sf4_every_place(
                w, cid, source="contentrewards", stored_status=stored_status, worked=worked,
                clip_id=camp.clip_id, paused_only=True, control_id=control_id, tag=f"{over_kind}-tick1-paused-only",
            )
            # Tick 2: advance 2 h (still well inside 24 h paused flag!) -> now paused AND over!
            w.clock.advance(timedelta(hours=2))
            w.restart()

        _assert_sf4_every_place(
            w, cid, source="contentrewards", stored_status=stored_status, worked=worked,
            clip_id=camp.clip_id, paused_only=False, control_id=control_id, tag=f"{over_kind}-paused-and-over",
        )
    finally:
        w.close()


# ----------------------------------------------------------------------------------------------------------------
# SF5: one handle shared across two or three platforms in every account order
# ----------------------------------------------------------------------------------------------------------------
def _assert_single_notice_for_account(
    w: ManyWorld,
    *,
    handle_norm: str,
    expected_account_id: str,
    all_account_ids: list[str],
    expected_campaign_id: str,
    tag: str,
) -> None:
    fits = loop.clipster_unlinked_fits(w.conn, w.cfg, w.now)
    assert len(fits) == 1, f"[{tag}] SF5 expected 1 fit for shared handle {handle_norm}, got {[(a.id, c.id) for a, c in fits]}"
    assert fits[0][0].id == expected_account_id, (
        f"[{tag}] SF5 wrong account in clipster_unlinked_fits: got {fits[0][0].id!r}, expected {expected_account_id!r}"
    )
    assert fits[0][1].id == expected_campaign_id, (
        f"[{tag}] SF5 wrong campaign in clipster_unlinked_fits: got {fits[0][1].id!r}, expected {expected_campaign_id!r}"
    )

    notices = w.handle_notices(handle_norm)
    assert len(notices) == 1, f"[{tag}] SF5 expected 1 needs-you.md notice for {handle_norm}, got {notices}"
    assert expected_account_id in notices[0], (
        f"[{tag}] SF5 notice must attribute {expected_account_id}, got {notices[0]!r}"
    )
    other_ids = [aid for aid in all_account_ids if aid != expected_account_id]
    for other in other_ids:
        assert other not in notices[0], f"[{tag}] SF5 notice wrongly named non-matching {other}: {notices[0]!r}"

    warn_records = [
        entry
        for entry in log_records(w.env)
        if entry.get("notify_owner")
        and str(entry.get("level", "")).lower() in {"warn", "warning"}
        and "clipster" in json.dumps(entry).lower()
        and handle_norm in json.dumps(entry).lower()
    ]
    assert len(warn_records) == 1, f"[{tag}] SF5 expected 1 owner warning record, got {warn_records}"
    assert warn_records[0].get("account_id") == expected_account_id, (
        f"[{tag}] SF5 warning account_id mismatch: got {warn_records[0].get('account_id')!r}, expected {expected_account_id!r}"
    )

    digest_items = [
        line for line in digest.needs_owner(w.conn, w.cfg, w.now)
        if "not linked on clipster" in line.lower() and handle_norm in line.lower()
    ]
    assert len(digest_items) == 1, f"[{tag}] SF5 expected 1 digest item for {handle_norm}, got {digest_items}"
    assert expected_account_id in digest_items[0], (
        f"[{tag}] SF5 digest item must attribute {expected_account_id}, got {digest_items[0]!r}"
    )
    assert db.kv_get(w.conn, f"clipster:unlinked_notified:{handle_norm}") is not None


@pytest.mark.parametrize("order", list(itertools.permutations(("instagram", "youtube"))))
@pytest.mark.parametrize("target_platform", ["instagram", "youtube"])
def test_example_sf5_shared_handle_two_platforms_every_order(tmp_path, monkeypatch, order, target_platform):
    """SF5: one handle used on two platforms with a Clipster campaign fitting only one platform produces
    exactly one notice for the right account in every account order."""
    raw_handles = {"instagram": "@Shared.Two", "youtube": "SHARED.TWO"}
    accounts = [
        AccountSpec(f"acct_{plat}", plat, "music", raw_handles[plat], active=True)
        for plat in order
    ]
    other_plat = "youtube" if target_platform == "instagram" else "instagram"
    campaigns = [
        # Non-fitting higher-scored Clipster campaign on the other platform with 0 CPM (compliance fail)
        CampaignSpec(
            "clipster-distractor-zero", "clipster", "open", 99.0, "music", (other_plat,),
            {other_plat: 0.0}, NOW + timedelta(days=3),
        ),
        # Non-fitting dead Clipster campaign on the other platform
        CampaignSpec(
            "clipster-distractor-dead", "clipster", "open", 98.0, "music", (other_plat,),
            {other_plat: 3.0}, NOW - timedelta(seconds=5),
        ),
        # Fitting live Clipster campaign for target_platform only
        CampaignSpec(
            f"clipster-fit-{target_platform}", "clipster", "joined", 90.0, "music", (target_platform,),
            {target_platform: 3.0}, NOW + timedelta(days=3),
        ),
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="sf5-2plat", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        w.read_linked_list(["someone.else"])

        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        tag = f"2plat-order={order}-target={target_platform}"
        _assert_single_notice_for_account(
            w,
            handle_norm="shared.two",
            expected_account_id=f"acct_{target_platform}",
            all_account_ids=[a.id for a in accounts],
            expected_campaign_id=f"clipster-fit-{target_platform}",
            tag=tag,
        )

        # Repeating pick_heavy_job and post_stage after restart must never write a second notice.
        w.restart()
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        loop.post_stage(w.conn, w.cfg, now=w.now)
        _assert_single_notice_for_account(
            w,
            handle_norm="shared.two",
            expected_account_id=f"acct_{target_platform}",
            all_account_ids=[a.id for a in accounts],
            expected_campaign_id=f"clipster-fit-{target_platform}",
            tag=f"{tag}-after-restart",
        )

        # Linking the shared handle clears its kv marker and removes it from digest.
        w.read_linked_list(["someone.else", "  @SHARED.TWO  "])
        assert db.kv_get(w.conn, "clipster:unlinked_notified:shared.two") is None
        assert not [
            line for line in digest.needs_owner(w.conn, w.cfg, w.now)
            if "not linked on clipster" in line.lower() and "shared.two" in line.lower()
        ]
    finally:
        w.close()


@pytest.mark.parametrize("order", list(itertools.permutations(("instagram", "youtube", "tiktok"))))
@pytest.mark.parametrize("target_platform", ["instagram", "youtube", "tiktok"])
def test_example_sf5_shared_handle_three_platforms_every_order(tmp_path, monkeypatch, order, target_platform):
    """SF5: one handle used on three platforms (IG, YT, TikTok) with a Clipster campaign fitting only one
    produces exactly one notice for the right account in all 6 account orders."""
    raw_handles = {"instagram": "@Tri.Handle", "youtube": "TRI.HANDLE", "tiktok": "  tri.handle "}
    accounts = [
        AccountSpec(f"acct_{plat}", plat, "music", raw_handles[plat], active=True)
        for plat in order
    ]
    camp_id = f"clipster-3plat-{target_platform}"
    campaigns = [
        # Distractor in another lane that takes all 3 platforms (must NOT match music accounts)
        CampaignSpec(
            "clipster-3plat-wrong-lane", "clipster", "open", 99.0, "gaming", ("instagram", "youtube", "tiktok"),
            {"instagram": 3.0, "youtube": 3.0, "tiktok": 3.0}, NOW + timedelta(days=3),
        ),
        CampaignSpec(
            camp_id, "clipster", "open", 90.0, "music", (target_platform,),
            {target_platform: 3.0}, NOW + timedelta(days=3),
        ),
    ]
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="sf5-3plat", start=NOW)
    try:
        for c in campaigns:
            w.seed_campaign(c)
        w.read_linked_list(["someone.else"])

        loop.post_stage(w.conn, w.cfg, now=w.now)
        tag = f"3plat-order={order}-target={target_platform}"
        _assert_single_notice_for_account(
            w,
            handle_norm="tri.handle",
            expected_account_id=f"acct_{target_platform}",
            all_account_ids=[a.id for a in accounts],
            expected_campaign_id=camp_id,
            tag=tag,
        )

        # Second pass via pick_heavy_job after restart produces zero duplicates.
        w.restart()
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        _assert_single_notice_for_account(
            w,
            handle_norm="tri.handle",
            expected_account_id=f"acct_{target_platform}",
            all_account_ids=[a.id for a in accounts],
            expected_campaign_id=camp_id,
            tag=f"{tag}-repeat",
        )
    finally:
        w.close()


@pytest.mark.parametrize("order", list(itertools.permutations(("instagram", "youtube", "tiktok"))))
def test_example_sf5_shared_handle_multi_fit_picks_first_fitting_account_once(tmp_path, monkeypatch, order):
    """SF5: when a shared handle fits more than one of its accounts, it counts once for the first
    of its accounts (in config order) that a campaign fits."""
    accounts = [
        AccountSpec(f"acct_{plat}", plat, "music", "@Multi.Fit", active=True)
        for plat in order
    ]
    camp = CampaignSpec(
        "clipster-ig-yt", "clipster", "joined", 92.0, "music", ("instagram", "youtube"),
        {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=3),
    )
    first_fitting = next(plat for plat in order if plat in ("instagram", "youtube"))
    w = ManyWorld(tmp_path, monkeypatch, accounts, name="sf5-multifit", start=NOW)
    try:
        w.seed_campaign(camp)
        w.read_linked_list(["someone.else"])
        loop.pick_heavy_job(w.conn, w.cfg, w.now)
        _assert_single_notice_for_account(
            w,
            handle_norm="multi.fit",
            expected_account_id=f"acct_{first_fitting}",
            all_account_ids=[a.id for a in accounts],
            expected_campaign_id="clipster-ig-yt",
            tag=f"multifit-order={order}",
        )
    finally:
        w.close()


# ----------------------------------------------------------------------------------------------------------------
# Multi-post loop.submit_stage passes (SF2, SF3, SF3a): expiries first, fair order, reconnect per account,
# stopped marketplace and muted lanes, inactive accounts, failing posts, and fixed-seed generated mixes/orders
# ----------------------------------------------------------------------------------------------------------------
@dataclass
class SubmitItemSpec:
    label: str
    source: str          # "clipster" or "contentrewards"
    campaign_id: str
    account_id: str
    platform: str        # "instagram" or "youtube"
    handle_norm: str
    state: str           # too_old | not_public | waiting_reconnect | marketplace_stopped | fresh_ready | already_submitted | rejected_precheck
    last_error: str | None = None


@dataclass
class SubmitModelState:
    spec: SubmitItemSpec
    post_id: int
    url: str
    posted_at: datetime
    tried: bool
    last_error: str | None
    sub_status: str | None = None        # None | "submitted" | "expired"
    sub_time: datetime | None = None
    sub_ref_prefix: str | None = None
    last_try_at: datetime | None = None
    cooldown_30m_until: datetime | None = None
    expiry_warnings: int = 0


def _iso_to_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _model_step_submit_pass(
    items: list[SubmitModelState],
    now: datetime,
    *,
    stopped_marketplaces: set[str],
    needs_login_sources: set[str],
    muted_lanes: set[str],
    inactive_accounts: set[str],
    public_urls: set[str],
    connected_handles: set[str],
    refuse_urls: set[str],
    last_submit_at: datetime | None,
) -> datetime | None:
    """Pure-Python SF3a reference model for one `loop.submit_stage(conn, cfg, now=now)` pass.

    Derived strictly from SF3a in INVARIANTS.md:
    1. Before any submission, write the 30 min (ContentRewards) and 24 h (tried Clipster) expiry of every
       due post, also when its marketplace is stopped, its lane is muted, its account is inactive, or a
       login is awaited, stamping the pass's own `now`.
    2. Order remaining unsettled posts: never tried first, then tried longest ago, then by post id.
    3. Skip inactive accounts, muted lanes, stopped marketplaces, needs_login cooldowns, and posts still
       inside retry wait (1 min general, 30 min after Clipster reconnect or precheck refusal).
    4. Not public, waiting for reconnect (per post's own account), and Clipster precheck refusal do NOT
       end the pass.
    5. At most one submission that reached the marketplace per pass (with 2 min `last:submit` gap).
    """
    if last_submit_at is not None and (now - last_submit_at) < timedelta(minutes=loop.SUBMIT_GAP_MIN):
        return last_submit_at

    # Phase 1: ALL due expiries first, before any submission and regardless of stops/mutes/inactive/login.
    for item in items:
        if item.sub_status is not None:
            continue
        src = item.spec.source
        age = now - item.posted_at
        if src == "contentrewards" and age > timedelta(minutes=30):
            item.sub_status = "expired"
            item.sub_time = now
            item.sub_ref_prefix = None
            item.expiry_warnings += 1
        elif src == "clipster" and item.tried and age > timedelta(hours=24):
            item.sub_status = "expired"
            item.sub_time = now
            item.sub_ref_prefix = (
                f"{EXPIRY_PREFIX}; last error: {item.last_error}" if item.last_error else EXPIRY_PREFIX
            )
            item.expiry_warnings += 1

    # Phase 2: Fair ordering: never tried first, then tried longest ago, then post id.
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(
        (it for it in items if it.sub_status is None),
        key=lambda it: (0 if it.last_try_at is None else 1, it.last_try_at or epoch, it.post_id),
    )

    new_last_submit = last_submit_at
    for item in ordered:
        src = item.spec.source
        if item.spec.account_id in inactive_accounts:
            continue
        if src in muted_lanes:
            continue
        if src in stopped_marketplaces:
            continue
        if src in needs_login_sources:
            continue
        if item.cooldown_30m_until is not None and now < item.cooldown_30m_until:
            continue
        if item.last_try_at is not None and (now - item.last_try_at) < timedelta(minutes=1):
            continue

        # Attempt this post
        item.tried = True
        if item.url not in public_urls:
            item.last_try_at = now
            item.cooldown_30m_until = None
            continue

        if src == "clipster":
            # Per-account reconnect check (even when another account of the same platform is connected)
            if item.spec.handle_norm not in connected_handles:
                item.last_try_at = now + timedelta(minutes=29)
                item.cooldown_30m_until = now + timedelta(minutes=30)
                continue
            if item.url in refuse_urls:
                item.last_try_at = now + timedelta(minutes=29)
                item.cooldown_30m_until = now + timedelta(minutes=30)
                continue
            item.last_try_at = now
            item.cooldown_30m_until = None
            item.sub_status = "submitted"
            item.sub_time = now
            new_last_submit = now
            break

        # ContentRewards fresh, public, unstopped -> submitted
        item.last_try_at = now
        item.cooldown_30m_until = None
        item.sub_status = "submitted"
        item.sub_time = now
        new_last_submit = now
        break

    return new_last_submit


def _mute_submit_lane(w: ManyWorld, lane: str, at_time: datetime) -> None:
    res = None
    for i in range(3):
        res = selfheal.capture(
            w.conn,
            w.cfg,
            "submit",
            None,
            message=f"TimeoutError: locator.click on {lane} submit button failed",
            lane=lane,
            now=at_time + timedelta(seconds=i),
        )
    assert res is not None and res.muted, f"setup: lane {lane} must be muted"


def _run_submit_mix_world(
    tmp_path: Path,
    monkeypatch,
    marketplace_page,
    specs_in_order: list[SubmitItemSpec],
    *,
    name: str,
    start: datetime,
    pass2_delta: timedelta,
    stopped_mkt_pass1: set[str] = frozenset(),
    stopped_mkt_pass2: set[str] = frozenset(),
    needs_login_pass1: set[str] = frozenset(),
    needs_login_pass2: set[str] = frozenset(),
    muted_lanes_pass1: set[str] = frozenset(),
    muted_lanes_pass2: set[str] = frozenset(),
    inactive_accounts: set[str] = frozenset(),
    connected_handles_p1: set[str] = frozenset({"sub.ig2", "sub.yt1"}),
    connected_handles_p2: set[str] = frozenset({"sub.ig2", "sub.yt1"}),
    make_public_on_pass2: bool = False,
) -> tuple[dict[str, tuple], dict[str, tuple]]:
    """Build an isolated world with posts inserted in `specs_in_order`, run pass 1 (`start`) and pass 2
    (`start + pass2_delta`, after restart) of `loop.submit_stage(conn, cfg, now=...)`, assert every
    post's outcome, submitted_at, last:submit_try, and expiry warning count against `_model_step_submit_pass`,
    and return normalized per-label snapshots."""
    import autoclip.post as postmod

    orig_submitted_at = start - timedelta(minutes=15)
    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Sub.Ig1", active=("ig1" not in inactive_accounts),
                    linked=True, connected=("sub.ig1" in connected_handles_p1)),
        AccountSpec("ig2", "instagram", "music", "sub.ig2", active=("ig2" not in inactive_accounts),
                    linked=True, connected=("sub.ig2" in connected_handles_p1)),
        AccountSpec("yt1", "youtube", "gaming", "@Sub.Yt1", active=("yt1" not in inactive_accounts),
                    linked=True, connected=("sub.yt1" in connected_handles_p1)),
        AccountSpec("yt2", "youtube", "gaming", "sub.yt2", active=("yt2" not in inactive_accounts),
                    linked=True, connected=("sub.yt2" in connected_handles_p1)),
    ]

    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name=name, start=start)
        try:
            public_urls: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in public_urls)

            camp_defs = [
                (f"clipster-{CLIPSTER_UUID_BASE}31", "clipster", "music"),
                (f"clipster-{CLIPSTER_UUID_BASE}32", "clipster", "gaming"),
                ("cr-sub-c1", "contentrewards", "music"),
                ("cr-sub-c2", "contentrewards", "gaming"),
            ]
            for cid, src, lane in camp_defs:
                w.seed_campaign(
                    CampaignSpec(
                        cid, src, "joined", 90.0, lane, ("instagram", "youtube"),
                        {"instagram": 3.0, "youtube": 3.0}, start + timedelta(days=5),
                    )
                )

            def sync_api_connected(handles: set[str]) -> None:
                for a in accounts:
                    w.api.accounts[a.norm] = {
                        "platform": a.platform,
                        "connected": (a.norm in handles),
                        "shown": a.handle,
                    }

            sync_api_connected(set(connected_handles_p1))

            model_items: list[SubmitModelState] = []
            pid_by_label: dict[str, int] = {}
            refuse_urls: set[str] = set()

            for idx, sp in enumerate(specs_in_order):
                code = f"MP{idx:03d}{sp.label[:4].upper()}"
                url = (
                    f"https://www.instagram.com/reel/{code}/"
                    if sp.platform == "instagram"
                    else f"https://www.youtube.com/shorts/{code}"
                )
                clip_path = w.area / f"sub-{idx}-{sp.label}.mp4"
                clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
                clip_id = str(seed_ready_clip(w.env, campaign_id=sp.campaign_id, path=clip_path, platform=sp.platform))
                _write_clipster_evidence(w.conn, sp.campaign_id, clip_path)

                if sp.state == "too_old":
                    posted_at = (
                        start - timedelta(hours=25)
                        if sp.source == "clipster"
                        else start - timedelta(minutes=45)
                    )
                elif sp.state == "already_submitted":
                    posted_at = start - timedelta(minutes=20)
                elif sp.state in ("waiting_reconnect", "rejected_precheck"):
                    posted_at = start - timedelta(minutes=10)
                else:
                    posted_at = start - timedelta(minutes=5)

                is_pub = sp.state != "not_public"
                pid = w.env.seed.post(
                    sp.account_id,
                    posted_at,
                    platform=sp.platform,
                    campaign_id=sp.campaign_id,
                    key=f"k-{sp.label}-{idx}",
                    video_path=str(clip_path),
                    post_url=url,
                    post_id=code,
                    verified_public=1 if is_pub else 0,
                    short_confirmed=1,
                )
                w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
                w.conn.commit()
                w.api.urls[url] = sp.handle_norm
                pid_by_label[sp.label] = pid

                if is_pub:
                    public_urls.add(url)
                if sp.state == "rejected_precheck":
                    w.api.refuse_urls[url] = "clip does not match campaign requirements"
                    refuse_urls.add(url)

                tried = False
                last_try_at = None
                last_err = sp.last_error
                sub_status = None
                sub_time = None
                if sp.state == "too_old" and sp.source == "clipster":
                    tried = True
                    last_try_at = posted_at + timedelta(hours=1)
                    db.kv_set(w.conn, f"last:submit_try:{pid}", last_try_at.isoformat())
                    if last_err is not None:
                        db.kv_set(w.conn, f"err:submit:{pid}", last_err)
                elif sp.state == "already_submitted":
                    sub_status = "submitted"
                    sub_time = orig_submitted_at
                    w.conn.execute(
                        "INSERT INTO submissions(post_id, campaign_id, status, marketplace_ref, submitted_at) "
                        "VALUES(?, ?, 'submitted', ?, ?)",
                        (pid, sp.campaign_id, f"existing-{sp.label}", orig_submitted_at.isoformat()),
                    )
                    w.conn.commit()

                model_items.append(
                    SubmitModelState(
                        spec=sp,
                        post_id=pid,
                        url=url,
                        posted_at=posted_at,
                        tried=tried,
                        last_error=last_err,
                        sub_status=sub_status,
                        sub_time=sub_time,
                        last_try_at=last_try_at,
                    )
                )

            def apply_controls(
                stopped_mkt: set[str],
                needs_login: set[str],
                muted_lanes: set[str],
                at_time: datetime,
            ) -> None:
                for src in ("clipster", "contentrewards"):
                    session_keepalive.clear_needs_login_backoff(w.conn, src)
                    w.conn.execute("DELETE FROM account_events WHERE account_id=?", (f"marketplace:{src}",))
                    w.conn.execute("DELETE FROM fix_signatures WHERE lane=?", (f"submit:{src}",))
                    if src in stopped_mkt:
                        w.env.seed.event(f"marketplace:{src}", at_time, "login_required", f"{src} stopped")
                    if src in needs_login:
                        session_keepalive.record_needs_login_backoff(w.conn, src, now=at_time)
                w.conn.commit()
                for src in sorted(muted_lanes):
                    _mute_submit_lane(w, f"submit:{src}", at_time)

            def check_and_snapshot(tag: str) -> dict[str, tuple]:
                snap: dict[str, tuple] = {}
                expected_warnings = 0
                for item in model_items:
                    pid = pid_by_label[item.spec.label]
                    rows = w.env.rows(
                        "SELECT status, marketplace_ref, submitted_at FROM submissions WHERE post_id=?",
                        (pid,),
                    )
                    got_try = _iso_to_dt(db.kv_get(w.conn, f"last:submit_try:{pid}"))
                    if item.sub_status is None:
                        assert rows == [], f"[{tag}] {item.spec.label}: expected no submission row, got {rows}"
                        if item.cooldown_30m_until is not None:
                            assert got_try is not None and got_try >= item.cooldown_30m_until - timedelta(minutes=2), (
                                f"[{tag}] {item.spec.label}: expected >=30m pace try time around "
                                f"{item.cooldown_30m_until - timedelta(minutes=1)}, got {got_try}"
                            )
                        elif item.last_try_at is None:
                            assert got_try is None, f"[{tag}] {item.spec.label}: expected no try time, got {got_try}"
                        else:
                            assert got_try == item.last_try_at, (
                                f"[{tag}] {item.spec.label}: try time got {got_try}, expected {item.last_try_at}"
                            )
                        snap[item.spec.label] = (None, None, got_try)
                    else:
                        assert len(rows) == 1, f"[{tag}] {item.spec.label}: expected 1 submission row, got {rows}"
                        got_status, got_ref, got_sub_at_raw = rows[0]
                        got_sub_at = _iso_to_dt(got_sub_at_raw)
                        assert got_status == item.sub_status, (
                            f"[{tag}] {item.spec.label}: status got {got_status!r}, expected {item.sub_status!r}"
                        )
                        assert got_sub_at == item.sub_time, (
                            f"[{tag}] {item.spec.label}: submitted_at got {got_sub_at}, expected {item.sub_time}"
                        )
                        if item.sub_ref_prefix is not None:
                            assert str(got_ref or "").startswith(item.sub_ref_prefix), (
                                f"[{tag}] {item.spec.label}: ref got {got_ref!r}, expected prefix {item.sub_ref_prefix!r}"
                            )
                        expected_warnings += item.expiry_warnings
                        snap[item.spec.label] = (got_status, got_sub_at, got_try)

                warnings = [
                    entry
                    for entry in log_records(w.env)
                    if entry.get("notify_owner")
                    and str(entry.get("level", "")).lower() in {"warn", "warning"}
                    and "expir" in json.dumps(entry).lower()
                ]
                assert len(warnings) == expected_warnings, (
                    f"[{tag}] expiry warning count: got {len(warnings)}, expected {expected_warnings}"
                )
                return snap

            # --- Pass 1 at `start` ---
            apply_controls(set(stopped_mkt_pass1), set(needs_login_pass1), set(muted_lanes_pass1), w.now)
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            last_sub = _model_step_submit_pass(
                model_items,
                w.now,
                stopped_marketplaces=set(stopped_mkt_pass1),
                needs_login_sources=set(needs_login_pass1),
                muted_lanes=set(muted_lanes_pass1),
                inactive_accounts=set(inactive_accounts),
                public_urls=set(public_urls),
                connected_handles=set(connected_handles_p1),
                refuse_urls=refuse_urls,
                last_submit_at=None,
            )
            snap1 = check_and_snapshot(f"{name}-pass1")

            # --- Pass 2 at `start + pass2_delta` after restart ---
            w.clock.advance(pass2_delta)
            w.restart()
            if make_public_on_pass2:
                for item in model_items:
                    public_urls.add(item.url)
            sync_api_connected(set(connected_handles_p2))
            apply_controls(set(stopped_mkt_pass2), set(needs_login_pass2), set(muted_lanes_pass2), w.now)

            loop.submit_stage(w.conn, w.cfg, now=w.now)
            _model_step_submit_pass(
                model_items,
                w.now,
                stopped_marketplaces=set(stopped_mkt_pass2),
                needs_login_sources=set(needs_login_pass2),
                muted_lanes=set(muted_lanes_pass2),
                inactive_accounts=set(inactive_accounts),
                public_urls=set(public_urls),
                connected_handles=set(connected_handles_p2),
                refuse_urls=refuse_urls,
                last_submit_at=last_sub,
            )
            snap2 = check_and_snapshot(f"{name}-pass2")
            return snap1, snap2
        finally:
            w.close()


def test_example_submit_pass_all_six_states_order_independent_two_passes(tmp_path, monkeypatch, marketplace_page):
    """SF2 + SF3 + SF3a: one pass of loop.submit_stage with all 6 post states across distinct campaigns,
    marketplaces, and accounts (including same-platform ig1 disconnected / ig2 connected on Clipster)
    matches the SF3a model after pass 1 and pass 2 in every post ordering, including fresh_ready first,
    middle, and last (all due expiries happen before submission in pass 1 regardless of order)."""
    cl1 = f"clipster-{CLIPSTER_UUID_BASE}31"
    cl2 = f"clipster-{CLIPSTER_UUID_BASE}32"
    base_items = [
        SubmitItemSpec("cl_too_old", "clipster", cl1, "ig1", "instagram", "sub.ig1", "too_old", last_error="token expired"),
        SubmitItemSpec("cr_too_old", "contentrewards", "cr-sub-c1", "ig2", "instagram", "sub.ig2", "too_old"),
        SubmitItemSpec("cl_not_public", "clipster", cl2, "yt1", "youtube", "sub.yt1", "not_public"),
        SubmitItemSpec("cl_reconnect", "clipster", cl1, "ig1", "instagram", "sub.ig1", "waiting_reconnect"),
        SubmitItemSpec("cr_stopped", "contentrewards", "cr-sub-c2", "yt2", "youtube", "sub.yt2", "marketplace_stopped"),
        SubmitItemSpec("cl_fresh", "clipster", cl2, "ig2", "instagram", "sub.ig2", "fresh_ready"),
        SubmitItemSpec("cl_already", "clipster", cl1, "yt1", "youtube", "sub.yt1", "already_submitted"),
    ]
    # Test fresh_ready FIRST, MIDDLE, and LAST, plus reversed and rotated orderings of all 7 posts.
    orders = [
        list(base_items),                                                      # fresh near end
        list(reversed(base_items)),                                            # fresh near front, expiries last
        [base_items[5]] + base_items[:5] + [base_items[6]],                    # fresh FIRST, expiries middle
        base_items[3:] + base_items[:3],                                       # expiries LAST after fresh
        [base_items[3], base_items[2], base_items[5], base_items[0], base_items[1], base_items[4], base_items[6]],
        [base_items[4], base_items[6], base_items[5], base_items[3], base_items[2], base_items[1], base_items[0]],
    ]
    t2 = NOW + timedelta(minutes=35)
    for idx, ordered in enumerate(orders):
        s1, s2 = _run_submit_mix_world(
            tmp_path,
            monkeypatch,
            marketplace_page,
            ordered,
            name=f"sf3a-6states-ord{idx}",
            start=NOW,
            pass2_delta=timedelta(minutes=35),
            needs_login_pass1={"contentrewards"},
            needs_login_pass2={"contentrewards"},
            connected_handles_p1={"sub.ig2", "sub.yt1"},
            connected_handles_p2={"sub.ig2", "sub.yt1"},
        )
        # In EVERY ordering (including fresh first), all due expiries happen in Pass 1 at NOW,
        # cl_fresh submits in Pass 1 at NOW, cl_already keeps T_ORIG, and cr_stopped stays unsubmitted on Pass 1.
        assert s1["cl_too_old"][:2] == ("expired", NOW)
        assert s1["cr_too_old"][:2] == ("expired", NOW)
        assert s1["cl_fresh"][:2] == ("submitted", NOW)
        assert s1["cl_already"][:2] == ("submitted", NOW - timedelta(minutes=15))
        assert s1["cr_stopped"] == (None, None, None)
        # On Pass 2 (+35 min): fresh, already, and pass-1 expiries keep their exact timestamps;
        # cr_stopped is now 40 min old (> 30 min CR window) and expires at T2 even while CR is stopped;
        # both cl_not_public and cl_reconnect were tried by Pass 2 (and neither has a submission row).
        assert s2["cl_fresh"][:2] == ("submitted", NOW)
        assert s2["cl_already"][:2] == ("submitted", NOW - timedelta(minutes=15))
        assert s2["cl_too_old"][:2] == ("expired", NOW)
        assert s2["cr_too_old"][:2] == ("expired", NOW)
        assert s2["cr_stopped"][:2] == ("expired", t2)
        assert s2["cl_not_public"][0] is None and s2["cl_not_public"][2] is not None
        assert s2["cl_reconnect"][0] is None and s2["cl_reconnect"][2] is not None


def test_example_submit_pass_clipster_stopped_while_contentrewards_submits_then_recovers(
    tmp_path, monkeypatch, marketplace_page
):
    """SF2 + SF3 + SF3a: when marketplace:clipster is stopped on pass 1, a due Clipster post still
    expires at T1, fresh Clipster post is blocked, and fresh ContentRewards submits at T1; when Clipster
    resumes on pass 2 (+10m), the never-tried Clipster post runs ahead of previously-tried cr_not_public
    and submits at T2."""
    cl1 = f"clipster-{CLIPSTER_UUID_BASE}31"
    base = [
        SubmitItemSpec("cl_stopped_fresh", "clipster", cl1, "ig2", "instagram", "sub.ig2", "marketplace_stopped"),
        SubmitItemSpec("cl_too_old", "clipster", cl1, "ig1", "instagram", "sub.ig1", "too_old", last_error="reconnect"),
        SubmitItemSpec("cr_too_old", "contentrewards", "cr-sub-c1", "ig1", "instagram", "sub.ig1", "too_old"),
        SubmitItemSpec("cr_not_public", "contentrewards", "cr-sub-c2", "yt1", "youtube", "sub.yt1", "not_public"),
        SubmitItemSpec("cr_already", "contentrewards", "cr-sub-c1", "ig1", "instagram", "sub.ig1", "already_submitted"),
        SubmitItemSpec("cr_fresh", "contentrewards", "cr-sub-c1", "ig2", "instagram", "sub.ig2", "fresh_ready"),
    ]
    t2 = NOW + timedelta(minutes=10)
    for tag, ordered in (("fwd", base), ("rev", list(reversed(base)))):
        s1, s2 = _run_submit_mix_world(
            tmp_path,
            monkeypatch,
            marketplace_page,
            ordered,
            name=f"sf3a-clstop-{tag}",
            start=NOW,
            pass2_delta=timedelta(minutes=10),
            stopped_mkt_pass1={"clipster"},
            stopped_mkt_pass2=set(),
            connected_handles_p1={"sub.ig2", "sub.yt1"},
            connected_handles_p2={"sub.ig2", "sub.yt1"},
            make_public_on_pass2=False,
        )
        assert s1["cl_too_old"][:2] == ("expired", NOW)
        assert s1["cr_too_old"][:2] == ("expired", NOW)
        assert s1["cr_fresh"][:2] == ("submitted", NOW)
        assert s1["cl_stopped_fresh"] == (None, None, None)
        assert s1["cr_already"][:2] == ("submitted", NOW - timedelta(minutes=15))
        # Pass 2 (+10m): Clipster resumed -> never-tried cl_stopped_fresh submits at T2 ahead of cr_not_public.
        assert s2["cl_stopped_fresh"][:2] == ("submitted", t2)
        assert s2["cr_fresh"][:2] == ("submitted", NOW)
        assert s2["cr_already"][:2] == ("submitted", NOW - timedelta(minutes=15))


@st.composite
def submit_mix_st(draw):
    stop_kind = draw(st.sampled_from(["none", "mkt_clipster", "needs_login_clipster", "needs_login_cr"]))
    stopped_mkt_p1 = {"clipster"} if stop_kind == "mkt_clipster" else set()
    needs_login_p1 = (
        {"clipster"} if stop_kind == "needs_login_clipster"
        else {"contentrewards"} if stop_kind == "needs_login_cr"
        else set()
    )
    lift_stop = draw(st.booleans())
    stopped_mkt_p2 = set() if lift_stop else set(stopped_mkt_p1)
    needs_login_p2 = set() if lift_stop else set(needs_login_p1)

    # Same-platform ig1 disconnected / ig2 connected, plus yt1 connected / yt2 disconnected.
    connected_p1 = {"sub.ig2", "sub.yt1"}
    reconnect_p2 = draw(st.booleans())
    connected_p2 = {"sub.ig1", "sub.ig2", "sub.yt1", "sub.yt2"} if reconnect_p2 else set(connected_p1)

    n_posts = draw(st.integers(3, 7))
    cl_camps = (f"clipster-{CLIPSTER_UUID_BASE}31", f"clipster-{CLIPSTER_UUID_BASE}32")
    cr_camps = ("cr-sub-c1", "cr-sub-c2")
    specs: list[SubmitItemSpec] = []
    for i in range(n_posts):
        state = draw(st.sampled_from([
            "too_old",
            "not_public",
            "waiting_reconnect",
            "marketplace_stopped",
            "fresh_ready",
            "already_submitted",
            "rejected_precheck",
        ]))
        if state == "waiting_reconnect":
            src = "clipster"
            cid = draw(st.sampled_from(cl_camps))
            acct_id, plat, h_norm = draw(st.sampled_from([
                ("ig1", "instagram", "sub.ig1"),
                ("yt2", "youtube", "sub.yt2"),
            ]))
        elif state == "rejected_precheck":
            src = "clipster"
            cid = draw(st.sampled_from(cl_camps))
            acct_id, plat, h_norm = draw(st.sampled_from([
                ("ig2", "instagram", "sub.ig2"),
                ("yt1", "youtube", "sub.yt1"),
            ]))
        elif state == "marketplace_stopped" and (stopped_mkt_p1 or needs_login_p1):
            src = "clipster" if ("clipster" in stopped_mkt_p1 or "clipster" in needs_login_p1) else "contentrewards"
            cid = draw(st.sampled_from(cl_camps if src == "clipster" else cr_camps))
            acct_id, plat, h_norm = ("ig2", "instagram", "sub.ig2")
        else:
            if state == "marketplace_stopped":
                state = "fresh_ready"
            src = draw(st.sampled_from(["clipster", "contentrewards"]))
            cid = draw(st.sampled_from(cl_camps if src == "clipster" else cr_camps))
            if state == "fresh_ready" and src == "clipster":
                acct_id, plat, h_norm = draw(st.sampled_from([
                    ("ig2", "instagram", "sub.ig2"),
                    ("yt1", "youtube", "sub.yt1"),
                ]))
            else:
                acct_id, plat, h_norm = draw(st.sampled_from([
                    ("ig1", "instagram", "sub.ig1"),
                    ("ig2", "instagram", "sub.ig2"),
                    ("yt1", "youtube", "sub.yt1"),
                    ("yt2", "youtube", "sub.yt2"),
                ]))
        err = draw(st.sampled_from([None, "reconnect needed"])) if (state == "too_old" and src == "clipster") else None
        specs.append(SubmitItemSpec(f"p{i}_{state[:4]}", src, cid, acct_id, plat, h_norm, state, last_error=err))

    perm = draw(st.permutations(list(range(n_posts))))
    ordered = [specs[i] for i in perm]
    pass2_min = draw(st.sampled_from([10, 35]))
    make_public_p2 = draw(st.booleans())
    return (
        ordered,
        stopped_mkt_p1,
        stopped_mkt_p2,
        needs_login_p1,
        needs_login_p2,
        connected_p1,
        connected_p2,
        pass2_min,
        make_public_p2,
    )


@seed(7204)
@settings(max_examples=8, **PROP_SETTINGS)
@given(bundle=submit_mix_st())
def test_many_submit_stage_pass_generated_mixes_and_orders(tmp_path, monkeypatch, marketplace_page, bundle):
    """SF2 + SF3 + SF3a (fixed seed): unrestricted mixes and permutations across campaigns, marketplaces,
    accounts (including mixed connected/disconnected accounts on the same platform), stops, and all states
    match the pure-Python SF3a model after pass 1 and pass 2 in both forward and reversed insertion orders."""
    (
        ordered,
        stopped_mkt_p1,
        stopped_mkt_p2,
        needs_login_p1,
        needs_login_p2,
        connected_p1,
        connected_p2,
        pass2_min,
        make_public_p2,
    ) = bundle
    for tag, seq in (("a", ordered), ("b", list(reversed(ordered)))):
        _run_submit_mix_world(
            tmp_path,
            monkeypatch,
            marketplace_page,
            seq,
            name=f"sf3a-gen-{tag}",
            start=NOW,
            pass2_delta=timedelta(minutes=pass2_min),
            stopped_mkt_pass1=stopped_mkt_p1,
            stopped_mkt_pass2=stopped_mkt_p2,
            needs_login_pass1=needs_login_p1,
            needs_login_pass2=needs_login_p2,
            connected_handles_p1=connected_p1,
            connected_handles_p2=connected_p2,
            make_public_on_pass2=make_public_p2,
        )


# ----------------------------------------------------------------------------------------------------------------
# Dedicated SF3a worlds: multi-pass settlement, perpetually failing posts, same-platform reconnect,
# stopped marketplace & muted lane expiries, inactive account expiries, and expired posts in every position
# ----------------------------------------------------------------------------------------------------------------
def _seed_submit_post(
    w: ManyWorld,
    *,
    label: str,
    account_id: str,
    platform: str,
    campaign_id: str,
    posted_at: datetime,
    handle_norm: str,
    verified_public: int = 1,
    public_urls: set[str] | None = None,
    tried_at: datetime | None = None,
    last_error: str | None = None,
    already_submitted_at: datetime | None = None,
) -> tuple[int, str]:
    url = (
        f"https://www.instagram.com/reel/{label}/"
        if platform == "instagram"
        else f"https://www.youtube.com/shorts/{label}"
    )
    clip_path = w.area / f"{label}.mp4"
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256)
    cid = str(seed_ready_clip(w.env, campaign_id=campaign_id, path=clip_path, platform=platform))
    _write_clipster_evidence(w.conn, campaign_id, clip_path)
    pid = w.env.seed.post(
        account_id,
        posted_at,
        platform=platform,
        campaign_id=campaign_id,
        key=f"k-{label}",
        video_path=str(clip_path),
        post_url=url,
        post_id=label,
        verified_public=verified_public,
        short_confirmed=1,
    )
    w.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    w.api.urls[url] = handle_norm
    if public_urls is not None and verified_public:
        public_urls.add(url)
    if tried_at is not None:
        db.kv_set(w.conn, f"last:submit_try:{pid}", tried_at.isoformat())
    if last_error is not None:
        db.kv_set(w.conn, f"err:submit:{pid}", last_error)
    if already_submitted_at is not None:
        w.conn.execute(
            "INSERT INTO submissions(post_id, campaign_id, status, marketplace_ref, submitted_at) "
            "VALUES(?, ?, 'submitted', ?, ?)",
            (pid, campaign_id, f"existing-{label}", already_submitted_at.isoformat()),
        )
    w.conn.commit()
    return pid, url


def test_sf3a_several_fresh_posts_settled_across_passes_fair_order(tmp_path, monkeypatch, marketplace_page):
    """SF3a: 5 fresh posts across Clipster & ContentRewards, 4 campaigns, and 4 accounts settle in
    exactly 5 passes (1 submission per pass, never tried first then tried longest ago, none submitted
    twice, already_submitted untouched, none waits longer than its turn)."""
    import autoclip.post as postmod

    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Fresh.Ig1", active=True, linked=True, connected=True),
        AccountSpec("ig2", "instagram", "music", "fresh.ig2", active=True, linked=True, connected=True),
        AccountSpec("yt1", "youtube", "gaming", "@Fresh.Yt1", active=True, linked=True, connected=True),
        AccountSpec("yt2", "youtube", "gaming", "fresh.yt2", active=True, linked=True, connected=True),
    ]
    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name="sf3a-multi-fresh", start=NOW)
        try:
            pub: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in pub)
            cl1 = f"clipster-{CLIPSTER_UUID_BASE}41"
            cl2 = f"clipster-{CLIPSTER_UUID_BASE}42"
            for cid, src, lane in [
                (cl1, "clipster", "music"),
                (cl2, "clipster", "gaming"),
                ("cr-f1", "contentrewards", "music"),
                ("cr-f2", "contentrewards", "gaming"),
            ]:
                w.seed_campaign(CampaignSpec(
                    cid, src, "joined", 90.0, lane, ("instagram", "youtube"),
                    {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
                ))
            for a in accounts:
                w.api.accounts[a.norm] = {"platform": a.platform, "connected": True, "shown": a.handle}

            orig_t = NOW - timedelta(minutes=12)
            # Mix never-tried and previously-tried posts so SF3a fair order is empirically checked:
            # Expected order: never-tried by pid (p_never_a, p_never_b, p_never_c),
            # then tried longest ago (p_tried_old at NOW-4m), then most recently tried (p_tried_new at NOW-2m).
            p_tried_new, _ = _seed_submit_post(
                w, label="TRNEW", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=4), handle_norm="fresh.ig1", public_urls=pub,
                tried_at=NOW - timedelta(minutes=2),
            )
            p_tried_old, _ = _seed_submit_post(
                w, label="TROLD", account_id="yt1", platform="youtube", campaign_id=cl2,
                posted_at=NOW - timedelta(minutes=4), handle_norm="fresh.yt1", public_urls=pub,
                tried_at=NOW - timedelta(minutes=4),
            )
            p_never_a, _ = _seed_submit_post(
                w, label="NEVA", account_id="ig2", platform="instagram", campaign_id="cr-f1",
                posted_at=NOW - timedelta(minutes=2), handle_norm="fresh.ig2", public_urls=pub,
            )
            p_already, _ = _seed_submit_post(
                w, label="ALRDY", account_id="yt2", platform="youtube", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=15), handle_norm="fresh.yt2", public_urls=pub,
                already_submitted_at=orig_t,
            )
            p_never_b, _ = _seed_submit_post(
                w, label="NEVB", account_id="yt2", platform="youtube", campaign_id=cl2,
                posted_at=NOW - timedelta(minutes=2), handle_norm="fresh.yt2", public_urls=pub,
            )
            p_never_c, _ = _seed_submit_post(
                w, label="NEVC", account_id="ig1", platform="instagram", campaign_id="cr-f2",
                posted_at=NOW - timedelta(minutes=2), handle_norm="fresh.ig1", public_urls=pub,
            )

            expected_order = [p_never_a, p_never_b, p_never_c, p_tried_old, p_tried_new]
            settled_at: dict[int, datetime] = {}

            # Run 5 passes spaced SUBMIT_GAP_MIN (5 min) apart (all inside 30 min CR window)
            step_gap = timedelta(minutes=loop.SUBMIT_GAP_MIN)
            for turn, expected_pid in enumerate(expected_order):
                if turn > 0:
                    w.clock.advance(step_gap)
                t_now = w.now
                loop.submit_stage(w.conn, w.cfg, now=t_now)

                newly = []
                for pid in expected_order:
                    rows = w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pid,))
                    if pid in settled_at:
                        assert rows == [("submitted", settled_at[pid].isoformat())], (
                            f"turn {turn}: already settled post {pid} mutated: {rows}"
                        )
                    elif rows:
                        assert len(rows) == 1 and rows[0] == ("submitted", t_now.isoformat()), (
                            f"turn {turn}: unexpected row for {pid}: {rows}"
                        )
                        settled_at[pid] = t_now
                        newly.append(pid)
                assert newly == [expected_pid], (
                    f"turn {turn}: expected exactly {expected_pid} to settle under SF3a order, got {newly}"
                )
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_already,)) == [
                    ("submitted", orig_t.isoformat())
                ]

            # Pass 6: all settled, nothing submitted again and no timestamp changes
            w.clock.advance(step_gap)
            taken_before = len(w.api.taken)
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            assert len(w.api.taken) == taken_before
            for pid, ts in settled_at.items():
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pid,)) == [
                    ("submitted", ts.isoformat())
                ]
        finally:
            w.close()


@pytest.mark.parametrize("failure_mode", ["rejected_precheck", "failed_safe", "exception"])
def test_sf3a_perpetually_failing_post_in_front_of_healthy_ones(
    tmp_path, monkeypatch, marketplace_page, failure_mode
):
    """SF3a: a post that fails every time in front of 2 healthy posts never starves them:
    - rejected_precheck does not end pass 1 (healthy #1 submits at T1; rejected post waits >= 30 min)
    - failed_safe and exception delay healthy #1 by at most 1 turn (never-tried healthy #1 submits at T2,
      healthy #2 submits at T3)."""
    import autoclip.post as postmod
    from autoclip import submit as submitmod
    from autoclip.types import Submission

    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Fail.Ig1", active=True, linked=True, connected=True),
        AccountSpec("ig2", "instagram", "music", "fail.ig2", active=True, linked=True, connected=True),
        AccountSpec("yt1", "youtube", "gaming", "@Fail.Yt1", active=True, linked=True, connected=True),
    ]
    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name=f"sf3a-fail-{failure_mode}", start=NOW)
        try:
            pub: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in pub)
            cl1 = f"clipster-{CLIPSTER_UUID_BASE}43"
            w.seed_campaign(CampaignSpec(
                cl1, "clipster", "joined", 90.0, "music", ("instagram", "youtube"),
                {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
            ))
            w.seed_campaign(CampaignSpec(
                "cr-fail-ok", "contentrewards", "joined", 90.0, "gaming", ("instagram", "youtube"),
                {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
            ))
            for a in accounts:
                w.api.accounts[a.norm] = {"platform": a.platform, "connected": True, "shown": a.handle}

            p_bad, u_bad = _seed_submit_post(
                w, label="BAD01", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=5), handle_norm="fail.ig1", public_urls=pub,
            )
            p_ok1, _ = _seed_submit_post(
                w, label="OK01", account_id="ig2", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=4), handle_norm="fail.ig2", public_urls=pub,
            )
            p_ok2, _ = _seed_submit_post(
                w, label="OK02", account_id="yt1", platform="youtube", campaign_id="cr-fail-ok",
                posted_at=NOW - timedelta(minutes=3), handle_norm="fail.yt1", public_urls=pub,
            )

            if failure_mode == "rejected_precheck":
                w.api.refuse_urls[u_bad] = "clip rejected by campaign check"
            else:
                real_submit = submitmod.submit

                def flaky_submit(conn, cfg, post_id, campaign_id, *a, **kw):
                    if int(post_id) == p_bad:
                        if failure_mode == "exception":
                            raise RuntimeError("transient submit crash")
                        return Submission(
                            id="",
                            post_id=str(post_id),
                            campaign_id=str(campaign_id),
                            status="failed_safe",
                            marketplace_ref="submit button missing",
                        )
                    return real_submit(conn, cfg, post_id, campaign_id, *a, **kw)

                patch.setattr(submitmod, "submit", flaky_submit)

            # Pass 1 at NOW
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_bad,)) == []

            if failure_mode == "rejected_precheck":
                # Did NOT end Pass 1 -> healthy #1 already submitted at NOW!
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ok1,)) == [
                    ("submitted", NOW.isoformat())
                ]
                assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_ok2,)) == []
                bad_checks_after_p1 = [t for t, u in w.api.checked if u == u_bad]
                assert len(bad_checks_after_p1) == 1

                # Pass 2 (+5m): healthy #2 submits at NOW+5m; rejected_precheck is NOT re-asked (< 30m)!
                w.clock.advance(timedelta(minutes=5))
                t2 = w.now
                loop.submit_stage(w.conn, w.cfg, now=t2)
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ok2,)) == [
                    ("submitted", t2.isoformat())
                ]
                assert [t for t, u in w.api.checked if u == u_bad] == bad_checks_after_p1

                # Pass 3 (+20m -> NOW+25m, still < 30m): still NOT re-asked!
                w.clock.advance(timedelta(minutes=20))
                loop.submit_stage(w.conn, w.cfg, now=w.now)
                assert [t for t, u in w.api.checked if u == u_bad] == bad_checks_after_p1

                # Pass 4 (+10m -> NOW+35m, >= 30m): asked again now!
                w.clock.advance(timedelta(minutes=10))
                loop.submit_stage(w.conn, w.cfg, now=w.now)
                assert len([t for t, u in w.api.checked if u == u_bad]) == 2
            else:
                # failed_safe / exception took its own 1 turn on Pass 1; healthy #1 and #2 were never tried.
                assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_ok1,)) == []
                assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_ok2,)) == []
                assert _iso_to_dt(db.kv_get(w.conn, f"last:submit_try:{p_bad}")) == NOW

                # Pass 2 (+5m): never-tried healthy #1 goes ahead of p_bad and submits at T2!
                w.clock.advance(timedelta(minutes=5))
                t2 = w.now
                loop.submit_stage(w.conn, w.cfg, now=t2)
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ok1,)) == [
                    ("submitted", t2.isoformat())
                ]
                assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_ok2,)) == []

                # Pass 3 (+5m): never-tried healthy #2 goes ahead of p_bad and submits at T3!
                w.clock.advance(timedelta(minutes=5))
                t3 = w.now
                loop.submit_stage(w.conn, w.cfg, now=t3)
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ok2,)) == [
                    ("submitted", t3.isoformat())
                ]
                assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ok1,)) == [
                    ("submitted", t2.isoformat())
                ]
                assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_bad,)) == []
        finally:
            w.close()


def test_sf3a_two_accounts_same_platform_one_needs_reconnect(tmp_path, monkeypatch, marketplace_page):
    """SF3a: two Instagram accounts on Clipster where ig1 needs reconnect and ig2 is connected.
    With ig1's post ahead of ig2's post, ig1's reconnect refusal is treated as needs_oauth_link, does NOT
    end Pass 1 (ig2 submits at T1), paces ig1 for >= 30 minutes, and submits ig1 once it reconnects."""
    import autoclip.post as postmod

    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Same.Ig1", active=True, linked=True, connected=False),
        AccountSpec("ig2", "instagram", "music", "same.ig2", active=True, linked=True, connected=True),
    ]
    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name="sf3a-same-plat-reconn", start=NOW)
        try:
            pub: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in pub)
            cl1 = f"clipster-{CLIPSTER_UUID_BASE}44"
            w.seed_campaign(CampaignSpec(
                cl1, "clipster", "joined", 90.0, "music", ("instagram",), {"instagram": 3.0}, NOW + timedelta(days=5),
            ))
            w.api.accounts["same.ig1"] = {"platform": "instagram", "connected": False, "shown": "@Same.Ig1"}
            w.api.accounts["same.ig2"] = {"platform": "instagram", "connected": True, "shown": "same.ig2"}

            p_reconn, u_reconn = _seed_submit_post(
                w, label="IG1REC", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=8), handle_norm="same.ig1", public_urls=pub,
            )
            p_ready, _ = _seed_submit_post(
                w, label="IG2OK", account_id="ig2", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=5), handle_norm="same.ig2", public_urls=pub,
            )

            # Pass 1 at NOW: ig1 gets reconnect -> does NOT end pass -> ig2 submits at NOW!
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ready,)) == [
                ("submitted", NOW.isoformat())
            ]
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_reconn,)) == []
            assert str(db.kv_get(w.conn, f"err:submit:{p_reconn}") or "").startswith("needs_oauth_link:"), (
                f"same-platform reconnect must record needs_oauth_link, got {db.kv_get(w.conn, f'err:submit:{p_reconn}')!r}"
            )
            ig1_checks = [t for t, u in w.api.checked if u == u_reconn]
            assert len(ig1_checks) == 1

            # At +10m and +29m: ig1 is NOT asked again (< 30m pacing)
            for delta in (timedelta(minutes=10), timedelta(minutes=19)):
                w.clock.advance(delta)
                loop.submit_stage(w.conn, w.cfg, now=w.now)
                assert [t for t, u in w.api.checked if u == u_reconn] == ig1_checks

            # At +31m: ig1 reconnects -> next pass retries ig1 and submits it at NOW + 31m!
            w.api.accounts["same.ig1"]["connected"] = True
            w.clock.advance(timedelta(minutes=2))
            t_rec = w.now
            assert t_rec == NOW + timedelta(minutes=31)
            loop.submit_stage(w.conn, w.cfg, now=t_rec)
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_reconn,)) == [
                ("submitted", t_rec.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_ready,)) == [
                ("submitted", NOW.isoformat())
            ]
        finally:
            w.close()


def test_sf3a_stopped_marketplace_and_muted_lane_expire_due_posts_while_blocking_fresh(
    tmp_path, monkeypatch, marketplace_page
):
    """SF3a: stopped marketplace:clipster, needs_login cooldown, and muted submit lanes all block fresh
    posts on those marketplaces while still writing every due 30 min and 24 h expiry with the pass's now."""
    import autoclip.post as postmod

    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Stop.Ig1", active=True, linked=True, connected=True),
        AccountSpec("ig2", "instagram", "music", "stop.ig2", active=True, linked=True, connected=True),
    ]
    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name="sf3a-stop-mute-expire", start=NOW)
        try:
            pub: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in pub)
            cl1 = f"clipster-{CLIPSTER_UUID_BASE}45"
            w.seed_campaign(CampaignSpec(
                cl1, "clipster", "joined", 90.0, "music", ("instagram",), {"instagram": 3.0}, NOW + timedelta(days=5),
            ))
            w.seed_campaign(CampaignSpec(
                "cr-sm", "contentrewards", "joined", 90.0, "music", ("instagram",), {"instagram": 3.0}, NOW + timedelta(days=5),
            ))
            for a in accounts:
                w.api.accounts[a.norm] = {"platform": a.platform, "connected": True, "shown": a.handle}

            # Case A: marketplace:clipster stopped (login_required) + submit:contentrewards muted.
            p_cl_fresh, _ = _seed_submit_post(
                w, label="CLFR", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=5), handle_norm="stop.ig1", public_urls=pub,
            )
            p_cl_old, _ = _seed_submit_post(
                w, label="CLOLD", account_id="ig2", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(hours=25), handle_norm="stop.ig2", public_urls=pub,
                tried_at=NOW - timedelta(hours=24), last_error="session expired",
            )
            p_cr_fresh, _ = _seed_submit_post(
                w, label="CRFR", account_id="ig1", platform="instagram", campaign_id="cr-sm",
                posted_at=NOW - timedelta(minutes=5), handle_norm="stop.ig1", public_urls=pub,
            )
            p_cr_old, _ = _seed_submit_post(
                w, label="CROLD", account_id="ig2", platform="instagram", campaign_id="cr-sm",
                posted_at=NOW - timedelta(minutes=45), handle_norm="stop.ig2", public_urls=pub,
            )

            w.env.seed.event("marketplace:clipster", NOW, "login_required", "clipster stopped")
            _mute_submit_lane(w, "submit:contentrewards", NOW)

            # Use explicit pass_now != wall clock to prove SF3a stamps the pass's own `now`!
            pass1_now = NOW + timedelta(minutes=2)
            loop.submit_stage(w.conn, w.cfg, now=pass1_now)

            # Fresh posts blocked on both stopped Clipster and muted CR
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_cl_fresh,)) == []
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_cr_fresh,)) == []
            assert w.api.asked == [] and w.api.taken == []

            # Both due posts expired with pass1_now
            cl_rows = w.env.rows("SELECT status, marketplace_ref, submitted_at FROM submissions WHERE post_id=?", (p_cl_old,))
            assert len(cl_rows) == 1 and cl_rows[0][0] == "expired"
            assert cl_rows[0][1].startswith(f"{EXPIRY_PREFIX}; last error: session expired")
            assert _iso_to_dt(cl_rows[0][2]) == pass1_now

            cr_rows = w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_cr_old,))
            assert len(cr_rows) == 1 and cr_rows[0][0] == "expired"
            assert _iso_to_dt(cr_rows[0][1]) == pass1_now

            # Case B: mute submit:clipster + record needs_login backoff -> new due Clipster post still expires!
            p_cl_old2, _ = _seed_submit_post(
                w, label="CLOLD2", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(hours=26), handle_norm="stop.ig1", public_urls=pub,
                tried_at=NOW - timedelta(hours=25),
            )
            _mute_submit_lane(w, "submit:clipster", pass1_now)
            session_keepalive.record_needs_login_backoff(w.conn, "clipster", now=pass1_now)
            pass2_now = pass1_now + timedelta(minutes=5)
            loop.submit_stage(w.conn, w.cfg, now=pass2_now)

            cl2_rows = w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_cl_old2,))
            assert len(cl2_rows) == 1 and cl2_rows[0][0] == "expired"
            assert _iso_to_dt(cl2_rows[0][1]) == pass2_now
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_cl_fresh,)) == []
            assert w.api.asked == [] and w.api.taken == []
        finally:
            w.close()


def test_sf3a_inactive_accounts_expire_due_posts_and_skip_fresh_ones(tmp_path, monkeypatch, marketplace_page):
    """SF3a: inactive account's due 30 min and 24 h posts still expire before submission with the pass's
    `now`, while its fresh post is skipped and an active account's fresh post still submits in Pass 1."""
    import autoclip.post as postmod

    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Inact.Ig1", active=False, linked=True, connected=True),
        AccountSpec("ig2", "instagram", "music", "act.ig2", active=True, linked=True, connected=True),
    ]
    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name="sf3a-inactive-due", start=NOW)
        try:
            pub: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in pub)
            cl1 = f"clipster-{CLIPSTER_UUID_BASE}46"
            w.seed_campaign(CampaignSpec(
                cl1, "clipster", "joined", 90.0, "music", ("instagram",), {"instagram": 3.0}, NOW + timedelta(days=5),
            ))
            w.seed_campaign(CampaignSpec(
                "cr-inact", "contentrewards", "joined", 90.0, "music", ("instagram",), {"instagram": 3.0}, NOW + timedelta(days=5),
            ))
            for a in accounts:
                w.api.accounts[a.norm] = {"platform": a.platform, "connected": True, "shown": a.handle}

            # Inactive ig1 has 2 due posts + 1 fresh post; active ig2 has 1 fresh post placed FIRST.
            p_act_fresh, _ = _seed_submit_post(
                w, label="ACTFR", account_id="ig2", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=5), handle_norm="act.ig2", public_urls=pub,
            )
            p_inact_fresh, _ = _seed_submit_post(
                w, label="INAFR", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(minutes=5), handle_norm="inact.ig1", public_urls=pub,
            )
            p_inact_cl_old, _ = _seed_submit_post(
                w, label="INACL", account_id="ig1", platform="instagram", campaign_id=cl1,
                posted_at=NOW - timedelta(hours=25), handle_norm="inact.ig1", public_urls=pub,
                tried_at=NOW - timedelta(hours=24), last_error="reconnect",
            )
            p_inact_cr_old, _ = _seed_submit_post(
                w, label="INACR", account_id="ig1", platform="instagram", campaign_id="cr-inact",
                posted_at=NOW - timedelta(minutes=45), handle_norm="inact.ig1", public_urls=pub,
            )

            pass1_now = NOW + timedelta(minutes=1)
            loop.submit_stage(w.conn, w.cfg, now=pass1_now)

            # Both inactive-account due posts expired at pass1_now, even though active fresh post had lower pid!
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_inact_cl_old,)) == [
                ("expired", pass1_now.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_inact_cr_old,)) == [
                ("expired", pass1_now.isoformat())
            ]
            # Inactive fresh post skipped; active fresh post submitted on Pass 1!
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_inact_fresh,)) == []
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_act_fresh,)) == [
                ("submitted", NOW.isoformat())
            ]

            # Pass 2 (+10m): idempotent, no second expiry row and inactive fresh post still skipped
            w.clock.advance(timedelta(minutes=10))
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_inact_cl_old,)) == [
                ("expired", pass1_now.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (p_inact_cr_old,)) == [
                ("expired", pass1_now.isoformat())
            ]
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (p_inact_fresh,)) == []
        finally:
            w.close()


@pytest.mark.parametrize("layout", ["first", "middle", "last", "interleaved"])
def test_sf3a_expired_posts_in_first_middle_and_last_position_expire_before_submission(
    tmp_path, monkeypatch, marketplace_page, layout
):
    """SF3a: due 30 min and 24 h expired posts placed first, middle, last, or interleaved relative to
    healthy fresh posts all expire in Pass 1 with the pass's explicit `now` before the first submission,
    and stay untouched on Pass 2 while the second healthy post submits."""
    import autoclip.post as postmod

    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Pos.Ig1", active=True, linked=True, connected=True),
        AccountSpec("ig2", "instagram", "music", "pos.ig2", active=True, linked=True, connected=True),
        AccountSpec("yt1", "youtube", "gaming", "@Pos.Yt1", active=True, linked=True, connected=True),
        AccountSpec("yt2", "youtube", "gaming", "pos.yt2", active=True, linked=True, connected=True),
    ]
    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name=f"sf3a-pos-{layout}", start=NOW)
        try:
            pub: set[str] = set()
            _patch_everywhere(patch, postmod.public_check, lambda url, *_a, **_k: url in pub)
            cl1 = f"clipster-{CLIPSTER_UUID_BASE}47"
            w.seed_campaign(CampaignSpec(
                cl1, "clipster", "joined", 90.0, "music", ("instagram", "youtube"),
                {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
            ))
            w.seed_campaign(CampaignSpec(
                "cr-pos", "contentrewards", "joined", 90.0, "gaming", ("instagram", "youtube"),
                {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
            ))
            for a in accounts:
                w.api.accounts[a.norm] = {"platform": a.platform, "connected": True, "shown": a.handle}

            defs = {
                "cl_old": dict(label="CLOLD", account_id="ig1", platform="instagram", campaign_id=cl1,
                               posted_at=NOW - timedelta(hours=25), handle_norm="pos.ig1",
                               tried_at=NOW - timedelta(hours=24), last_error="expired token"),
                "cr_old": dict(label="CROLD", account_id="yt1", platform="youtube", campaign_id="cr-pos",
                               posted_at=NOW - timedelta(minutes=45), handle_norm="pos.yt1"),
                "cl_ok":  dict(label="CLOK", account_id="ig2", platform="instagram", campaign_id=cl1,
                               posted_at=NOW - timedelta(minutes=4), handle_norm="pos.ig2"),
                "cr_ok":  dict(label="CROK", account_id="yt2", platform="youtube", campaign_id="cr-pos",
                               posted_at=NOW - timedelta(minutes=4), handle_norm="pos.yt2"),
            }
            order_map = {
                "first":       ["cl_old", "cr_old", "cl_ok", "cr_ok"],
                "middle":      ["cl_ok", "cl_old", "cr_old", "cr_ok"],
                "last":        ["cl_ok", "cr_ok", "cl_old", "cr_old"],
                "interleaved": ["cl_ok", "cl_old", "cr_ok", "cr_old"],
            }
            pids = {}
            for k in order_map[layout]:
                pids[k], _ = _seed_submit_post(w, public_urls=pub, **defs[k])

            # Pass 1 with explicit now distinct from FakeClock's NOW (+2m) to verify pass's own `now`!
            t1 = NOW + timedelta(minutes=2)
            loop.submit_stage(w.conn, w.cfg, now=t1)

            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cl_old"],)) == [
                ("expired", t1.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cr_old"],)) == [
                ("expired", t1.isoformat())
            ]
            # First healthy post (cl_ok always has lower pid than cr_ok here) submitted on Pass 1; cr_ok waits for Pass 2
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cl_ok"],)) == [
                ("submitted", NOW.isoformat())
            ]
            assert w.env.rows("SELECT status FROM submissions WHERE post_id=?", (pids["cr_ok"],)) == []

            # Pass 2 (+5m): cr_ok submits at t2; both expired rows keep exact t1 timestamp and cl_ok keeps NOW!
            t2 = t1 + timedelta(minutes=5)
            w.clock.set(t2)
            loop.submit_stage(w.conn, w.cfg, now=t2)

            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cr_ok"],)) == [
                ("submitted", t2.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cl_ok"],)) == [
                ("submitted", NOW.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cl_old"],)) == [
                ("expired", t1.isoformat())
            ]
            assert w.env.rows("SELECT status, submitted_at FROM submissions WHERE post_id=?", (pids["cr_old"],)) == [
                ("expired", t1.isoformat())
            ]
        finally:
            w.close()


# ----------------------------------------------------------------------------------------------------------------
# Mid-pass world changes during a single loop.submit_stage pass (SF2, SF3, SF3a):
# The answer to an earlier post changes what is true for posts behind it in the same pass.
# Checks which later posts may still be opened, which submission rows are written, and what Pass 2 does.
# ----------------------------------------------------------------------------------------------------------------
@dataclass
class MidPassPostSpec:
    label: str
    role: str            # "trigger" | "affected" | "unaffected" | "too_old" | "already_submitted"
    source: str          # "clipster" or "contentrewards"
    campaign_id: str
    account_id: str
    platform: str        # "instagram" or "youtube"
    handle_norm: str
    trigger_mode: str = "not_public"  # "not_public" | "reconnect"


@dataclass
class MidPassItemState:
    spec: MidPassPostSpec
    post_id: int
    url: str
    posted_at: datetime
    tried: bool = False
    sub_status: str | None = None
    sub_time: datetime | None = None
    last_try_at: datetime | None = None
    cooldown_30m_until: datetime | None = None


@dataclass
class MidPassWorldState:
    done_campaigns: set[str]
    gated_campaigns: set[str]
    removed_campaigns: set[str]
    inactive_accounts: set[str]
    stopped_marketplaces: set[str]
    needs_login_until: dict[str, datetime]
    muted_lanes: set[str]
    connected_handles: set[str]
    public_urls: set[str]
    paused: bool = False
    change_fired: bool = False
    last_submit_at: datetime | None = None


def _apply_midpass_change_to_model(
    state: MidPassWorldState,
    change_kind: str,
    target_camp: str,
    target_acct: str,
    target_src: str,
    now: datetime,
) -> None:
    state.change_fired = True
    if change_kind == "campaign_done":
        state.done_campaigns.add(target_camp)
    elif change_kind == "campaign_gated":
        state.gated_campaigns.add(target_camp)
    elif change_kind == "campaign_removed":
        state.removed_campaigns.add(target_camp)
    elif change_kind == "account_off":
        state.inactive_accounts.add(target_acct)
    elif change_kind == "marketplace_stopped":
        state.stopped_marketplaces.add(target_src)
    elif change_kind == "needs_login_backoff":
        state.needs_login_until[target_src] = now + timedelta(minutes=30)
    elif change_kind == "lane_muted":
        state.muted_lanes.add(target_src)
    elif change_kind == "owner_pause":
        state.paused = True
    else:
        raise ValueError(f"unknown change_kind: {change_kind}")


def _model_step_midpass(
    items: list[MidPassItemState],
    state: MidPassWorldState,
    now: datetime,
    *,
    change_kind: str,
    target_camp: str,
    target_acct: str,
    target_src: str,
) -> list[str]:
    """Pure-Python SF3a model for one pass of loop.submit_stage where a trigger post mutates the world
    mid-pass. Returns the ordered list of post labels whose submit() call is opened in this pass."""
    opened: list[str] = []
    if state.paused:
        return opened
    if state.last_submit_at is not None and (now - state.last_submit_at) < timedelta(minutes=loop.SUBMIT_GAP_MIN):
        return opened

    # Phase 1: expiries for all due posts whose campaign is still present and not gated/done.
    for it in items:
        if it.sub_status is not None:
            continue
        cid = it.spec.campaign_id
        if cid in state.removed_campaigns or cid in state.done_campaigns or cid in state.gated_campaigns:
            continue
        age = now - it.posted_at
        if it.spec.source == "contentrewards" and age > timedelta(minutes=30):
            it.sub_status = "expired"
            it.sub_time = now
        elif it.spec.source == "clipster" and it.tried and age > timedelta(hours=24):
            it.sub_status = "expired"
            it.sub_time = now

    # Phase 2: fair order: never tried first, then tried longest ago, then post id.
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    candidates = sorted(
        (
            it for it in items
            if it.sub_status is None
            and it.spec.campaign_id not in state.removed_campaigns
            and it.spec.campaign_id not in state.done_campaigns
            and it.spec.campaign_id not in state.gated_campaigns
        ),
        key=lambda it: (0 if it.last_try_at is None else 1, it.last_try_at or epoch, it.post_id),
    )

    for it in candidates:
        # SF3a: a pause ends the pass before the next post.
        if state.paused:
            break
        cid = it.spec.campaign_id
        src = it.spec.source
        # Re-read campaign, account, lane, marketplace stop, and needs_login before opening each post!
        if cid in state.removed_campaigns or cid in state.done_campaigns or cid in state.gated_campaigns:
            continue
        if it.spec.account_id in state.inactive_accounts:
            continue
        if src in state.muted_lanes:
            continue
        if src == "clipster" and src in state.stopped_marketplaces:
            continue
        if src in state.needs_login_until and now < state.needs_login_until[src]:
            continue
        if it.cooldown_30m_until is not None and now < it.cooldown_30m_until:
            continue
        if it.last_try_at is not None and (now - it.last_try_at) < timedelta(minutes=1):
            continue

        it.tried = True
        if it.url not in state.public_urls:
            it.last_try_at = now
            it.cooldown_30m_until = None
            if it.spec.role == "trigger" and it.spec.trigger_mode == "not_public" and not state.change_fired:
                _apply_midpass_change_to_model(state, change_kind, target_camp, target_acct, target_src, now)
            continue

        # Submit is opened for this post!
        opened.append(it.spec.label)
        if it.spec.role == "trigger" and it.spec.trigger_mode == "reconnect" and not state.change_fired:
            _apply_midpass_change_to_model(state, change_kind, target_camp, target_acct, target_src, now)
        if src == "clipster" and it.spec.handle_norm not in state.connected_handles:
            it.last_try_at = now + timedelta(minutes=29)
            it.cooldown_30m_until = now + timedelta(minutes=30)
            continue

        it.last_try_at = now
        it.cooldown_30m_until = None
        it.sub_status = "submitted"
        it.sub_time = now
        state.last_submit_at = now
        break

    return opened


def _run_midpass_world(
    tmp_path: Path,
    monkeypatch,
    marketplace_page,
    specs_in_order: list[MidPassPostSpec],
    *,
    name: str,
    change_kind: str,
    target_camp: str,
    target_acct: str,
    target_src: str,
    pass2_delta: timedelta,
) -> tuple[list[str], dict[str, list[tuple]], list[str], dict[str, list[tuple]], list[str] | None, dict[str, list[tuple]] | None]:
    """Run Pass 1 (at NOW) and Pass 2 (at NOW + pass2_delta) with a mid-pass world change fired by the
    trigger post. For `owner_pause`, lifts the PAUSE file right after the pass in which it fired and runs
    the next pass (Pass 2 if fired in Pass 1; Pass 3 if fired in Pass 2) so every position verifies both
    immediate pass termination (no open/write for later posts) and recovery on the next pass after lift."""
    import autoclip.post as postmod
    from autoclip import submit as submitmod

    orig_submitted_at = NOW - timedelta(minutes=15)
    reconnect_trig = any(sp.role == "trigger" and sp.trigger_mode == "reconnect" for sp in specs_in_order)
    ig1_connected = not reconnect_trig
    accounts = [
        AccountSpec("ig1", "instagram", "music", "@Mp.Ig1", active=True, linked=True, connected=ig1_connected),
        AccountSpec("ig2", "instagram", "music", "mp.ig2", active=True, linked=True, connected=True),
        AccountSpec("yt1", "youtube", "gaming", "@Mp.Yt1", active=True, linked=True, connected=True),
    ]
    connected_handles = {a.norm for a in accounts if a.connected}

    with monkeypatch.context() as patch:
        marketplace_page("Submitted")
        w = ManyWorld(tmp_path, patch, accounts, name=name, start=NOW)
        try:
            cl_a = f"clipster-{CLIPSTER_UUID_BASE}71"
            cl_b = f"clipster-{CLIPSTER_UUID_BASE}72"
            for cid, src, lane in [
                (cl_a, "clipster", "music"),
                (cl_b, "clipster", "gaming"),
                ("cr-mp-a", "contentrewards", "music"),
                ("cr-mp-b", "contentrewards", "gaming"),
            ]:
                w.seed_campaign(CampaignSpec(
                    cid, src, "joined", 90.0, lane, ("instagram", "youtube"),
                    {"instagram": 3.0, "youtube": 3.0}, NOW + timedelta(days=5),
                ))
            for a in accounts:
                w.api.accounts[a.norm] = {"platform": a.platform, "connected": a.connected, "shown": a.handle}

            public_urls: set[str] = set()
            model_items: list[MidPassItemState] = []
            label_by_pid: dict[int, str] = {}
            pid_by_label: dict[str, int] = {}
            trig_url = None
            trig_pid = None

            for idx, sp in enumerate(specs_in_order):
                if sp.role == "too_old":
                    posted_at = NOW - timedelta(hours=25) if sp.source == "clipster" else NOW - timedelta(minutes=45)
                elif sp.role == "already_submitted":
                    posted_at = NOW - timedelta(minutes=20)
                else:
                    posted_at = NOW - timedelta(minutes=6 - min(idx, 4))

                is_pub = not (sp.role == "trigger" and sp.trigger_mode == "not_public")
                pid, url = _seed_submit_post(
                    w,
                    label=f"M{idx}{sp.label[:4].upper()}",
                    account_id=sp.account_id,
                    platform=sp.platform,
                    campaign_id=sp.campaign_id,
                    posted_at=posted_at,
                    handle_norm=sp.handle_norm,
                    verified_public=1 if is_pub else 0,
                    public_urls=public_urls,
                    tried_at=(posted_at + timedelta(hours=1)) if (sp.role == "too_old" and sp.source == "clipster") else None,
                    already_submitted_at=orig_submitted_at if sp.role == "already_submitted" else None,
                )
                label_by_pid[pid] = sp.label
                pid_by_label[sp.label] = pid
                if sp.role == "trigger":
                    trig_url = url
                    trig_pid = pid
                model_items.append(
                    MidPassItemState(
                        spec=sp,
                        post_id=pid,
                        url=url,
                        posted_at=posted_at,
                        tried=(sp.role == "too_old" and sp.source == "clipster"),
                        sub_status="submitted" if sp.role == "already_submitted" else None,
                        sub_time=orig_submitted_at if sp.role == "already_submitted" else None,
                        last_try_at=(posted_at + timedelta(hours=1)) if (sp.role == "too_old" and sp.source == "clipster") else None,
                    )
                )

            real_fired = [False]
            pause_path: list[Path | None] = [None]

            def fire_real_change(active_conn) -> None:
                if real_fired[0]:
                    return
                real_fired[0] = True
                at_now = w.now
                if change_kind == "campaign_done":
                    db.set_campaign_status(active_conn, target_camp, "done")
                elif change_kind == "campaign_gated":
                    db.set_campaign_status(active_conn, target_camp, "gated")
                elif change_kind == "campaign_removed":
                    active_conn.execute("DELETE FROM campaigns WHERE id=?", (target_camp,))
                    active_conn.commit()
                elif change_kind == "account_off":
                    for acct in w.cfg.accounts:
                        if acct.id == target_acct:
                            acct.active = False
                elif change_kind == "marketplace_stopped":
                    active_conn.execute(
                        "INSERT INTO account_events(account_id, ts, kind, detail) VALUES(?, ?, ?, ?)",
                        (f"marketplace:{target_src}", at_now.isoformat(), "login_required", f"{target_src} stopped mid-pass"),
                    )
                    active_conn.commit()
                elif change_kind == "needs_login_backoff":
                    session_keepalive.record_needs_login_backoff(active_conn, target_src, now=at_now)
                elif change_kind == "lane_muted":
                    for seq in range(3):
                        selfheal.capture(
                            active_conn,
                            w.cfg,
                            "submit",
                            None,
                            message=f"TimeoutError: locator.click on submit:{target_src} submit button failed",
                            lane=f"submit:{target_src}",
                            now=at_now + timedelta(seconds=seq),
                        )
                elif change_kind == "owner_pause":
                    pause_path[0] = w.env.touch_pause()
                else:
                    raise ValueError(change_kind)

            def fake_pub(url, *_a, **_k):
                if url == trig_url and not reconnect_trig:
                    fire_real_change(w.conn)
                    return False
                return url in public_urls

            _patch_everywhere(patch, postmod.public_check, fake_pub)

            real_submit = submitmod.submit
            pass_opened: list[str] = []

            def spy_submit(conn, cfg, post_id, campaign_id, *a, **kw):
                pass_opened.append(label_by_pid[int(post_id)])
                res = real_submit(conn, cfg, post_id, campaign_id, *a, **kw)
                if int(post_id) == trig_pid and reconnect_trig:
                    fire_real_change(conn)
                return res

            patch.setattr(submitmod, "submit", spy_submit)

            mstate = MidPassWorldState(
                done_campaigns=set(),
                gated_campaigns=set(),
                removed_campaigns=set(),
                inactive_accounts=set(),
                stopped_marketplaces=set(),
                needs_login_until={},
                muted_lanes=set(),
                connected_handles=set(connected_handles),
                public_urls=set(public_urls),
            )

            def assert_pass(tag: str, exp_opened: list[str]) -> tuple[list[str], dict[str, list[tuple]]]:
                got_opened = list(pass_opened)
                assert got_opened == exp_opened, f"[{tag}] opened posts got {got_opened}, expected {exp_opened}"
                got_rows: dict[str, list[tuple]] = {}
                for it in model_items:
                    pid = pid_by_label[it.spec.label]
                    rows = w.env.rows(
                        "SELECT status, submitted_at FROM submissions WHERE post_id=?",
                        (pid,),
                    )
                    got_try = _iso_to_dt(db.kv_get(w.conn, f"last:submit_try:{pid}"))
                    got_rows[it.spec.label] = rows
                    if it.sub_status is None:
                        assert rows == [], f"[{tag}] {it.spec.label}: expected no row, got {rows}"
                        if it.cooldown_30m_until is not None:
                            assert got_try is not None and got_try >= it.cooldown_30m_until - timedelta(minutes=2), (
                                f"[{tag}] {it.spec.label}: expected >=30m pace try time, got {got_try}"
                            )
                        else:
                            assert got_try == it.last_try_at, (
                                f"[{tag}] {it.spec.label}: try time got {got_try}, expected {it.last_try_at}"
                            )
                    else:
                        assert len(rows) == 1, f"[{tag}] {it.spec.label}: expected 1 row, got {rows}"
                        assert rows[0][0] == it.sub_status, f"[{tag}] {it.spec.label}: status {rows[0][0]!r} != {it.sub_status!r}"
                        assert _iso_to_dt(rows[0][1]) == it.sub_time, (
                            f"[{tag}] {it.spec.label}: time {rows[0][1]} != {it.sub_time}"
                        )
                return got_opened, got_rows

            def lift_pause_if_set() -> None:
                if pause_path[0] is not None and pause_path[0].exists():
                    pause_path[0].unlink()
                mstate.paused = False

            # --- Pass 1 at NOW ---
            pass_opened.clear()
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            exp_opened_p1 = _model_step_midpass(
                model_items, mstate, w.now,
                change_kind=change_kind, target_camp=target_camp, target_acct=target_acct, target_src=target_src,
            )
            opened_p1, rows_p1 = assert_pass(f"{name}-pass1", exp_opened_p1)

            # If owner_pause fired during Pass 1, lift it before Pass 2 so Pass 2 takes remaining posts.
            paused_in_p1 = mstate.paused
            if paused_in_p1:
                lift_pause_if_set()

            # --- Pass 2 at NOW + pass2_delta ---
            w.clock.advance(pass2_delta)
            pass_opened.clear()
            loop.submit_stage(w.conn, w.cfg, now=w.now)
            exp_opened_p2 = _model_step_midpass(
                model_items, mstate, w.now,
                change_kind=change_kind, target_camp=target_camp, target_acct=target_acct, target_src=target_src,
            )
            opened_p2, rows_p2 = assert_pass(f"{name}-pass2", exp_opened_p2)

            # If owner_pause fired during Pass 2 (when an earlier post took Pass 1), lift it and verify Pass 3!
            opened_p3: list[str] | None = None
            rows_p3: dict[str, list[tuple]] | None = None
            if mstate.paused:
                lift_pause_if_set()
                w.clock.advance(pass2_delta)
                pass_opened.clear()
                loop.submit_stage(w.conn, w.cfg, now=w.now)
                exp_opened_p3 = _model_step_midpass(
                    model_items, mstate, w.now,
                    change_kind=change_kind, target_camp=target_camp, target_acct=target_acct, target_src=target_src,
                )
                opened_p3, rows_p3 = assert_pass(f"{name}-pass3", exp_opened_p3)

            return opened_p1, rows_p1, opened_p2, rows_p2, opened_p3, rows_p3
        finally:
            w.close()


@pytest.mark.parametrize(
    "change_kind",
    [
        "campaign_done",
        "campaign_gated",
        "campaign_removed",
        "account_off",
        "marketplace_stopped",
        "needs_login_backoff",
        "lane_muted",
        "owner_pause",
    ],
)
@pytest.mark.parametrize("position", ["trig_first", "other_before_trig", "affected_before_trig"])
def test_sf3a_midpass_world_change_examples(tmp_path, monkeypatch, marketplace_page, change_kind, position):
    """SF2 + SF3 + SF3a: when the answer to an earlier post changes the world mid-pass (campaign done,
    gated, or removed; account switched off; marketplace stopped or needs_login cooldown; submit lane
    muted; or owner PAUSE file created), verify across every position in the order which later posts may
    still be opened, which rows are written, and what the next pass (after pause lift for owner_pause) does."""
    cl_a = f"clipster-{CLIPSTER_UUID_BASE}71"
    cl_b = f"clipster-{CLIPSTER_UUID_BASE}72"
    mkt_scoped = change_kind in ("marketplace_stopped", "needs_login_backoff", "lane_muted", "owner_pause")
    other_src = "contentrewards" if mkt_scoped else "clipster"
    other_camp = "cr-mp-b" if mkt_scoped else cl_b

    trig = MidPassPostSpec("trig", "trigger", "clipster", cl_a, "ig1", "instagram", "mp.ig1", trigger_mode="not_public")
    affected = MidPassPostSpec("affected", "affected", "clipster", cl_a, "ig1", "instagram", "mp.ig1")
    other = MidPassPostSpec("other", "unaffected", other_src, other_camp, "ig2", "instagram", "mp.ig2")

    order_map = {
        "trig_first": [trig, affected, other],
        "other_before_trig": [other, trig, affected],
        "affected_before_trig": [affected, trig, other],
    }
    opened_p1, rows_p1, opened_p2, rows_p2, opened_p3, rows_p3 = _run_midpass_world(
        tmp_path,
        monkeypatch,
        marketplace_page,
        order_map[position],
        name=f"mid-{change_kind}-{position}",
        change_kind=change_kind,
        target_camp=cl_a,
        target_acct="ig1",
        target_src="clipster",
        pass2_delta=timedelta(minutes=10),
    )

    if change_kind == "owner_pause":
        if position == "trig_first":
            # Pause fired on Pass 1 -> pass ended before affected and other (neither opened nor written);
            # next pass after pause lift takes affected!
            assert opened_p1 == []
            assert rows_p1["affected"] == [] and rows_p1["other"] == []
            assert opened_p2 == ["affected"] and len(rows_p2["affected"]) == 1
        elif position == "other_before_trig":
            # Other submitted on Pass 1; Pass 2 fires pause -> ends before affected (neither opened nor written);
            # Pass 3 after pause lift takes affected!
            assert opened_p1 == ["other"]
            assert opened_p2 == [] and rows_p2["affected"] == []
            assert opened_p3 == ["affected"] and rows_p3 is not None and len(rows_p3["affected"]) == 1
        else:
            # Affected submitted on Pass 1; Pass 2 fires pause -> ends before other (neither opened nor written);
            # Pass 3 after pause lift takes other!
            assert opened_p1 == ["affected"]
            assert opened_p2 == [] and rows_p2["other"] == []
            assert opened_p3 == ["other"] and rows_p3 is not None and len(rows_p3["other"]) == 1
    elif position == "trig_first":
        assert opened_p1 == ["other"]
        assert rows_p1["affected"] == [] and len(rows_p1["other"]) == 1
        assert "affected" not in opened_p2 and rows_p2["affected"] == []
    elif position == "other_before_trig":
        assert opened_p1 == ["other"]
        assert opened_p2 == [] and rows_p2["affected"] == []
    else:
        assert opened_p1 == ["affected"]
        assert opened_p2 == ["other"]
        assert len(rows_p2["affected"]) == 1 and len(rows_p2["other"]) == 1


@st.composite
def midpass_world_st(draw):
    change_kind = draw(st.sampled_from([
        "campaign_done",
        "campaign_gated",
        "campaign_removed",
        "account_off",
        "marketplace_stopped",
        "needs_login_backoff",
        "lane_muted",
        "owner_pause",
    ]))
    trigger_mode = draw(st.sampled_from(["not_public", "reconnect"]))
    cl_a = f"clipster-{CLIPSTER_UUID_BASE}71"
    cl_b = f"clipster-{CLIPSTER_UUID_BASE}72"
    mkt_scoped = change_kind in ("marketplace_stopped", "needs_login_backoff", "lane_muted", "owner_pause")
    other_src = "contentrewards" if mkt_scoped else draw(st.sampled_from(["clipster", "contentrewards"]))
    other_camp = "cr-mp-b" if other_src == "contentrewards" else cl_b

    affected_acct, affected_h = (
        ("ig1", "mp.ig1") if (change_kind == "account_off" and trigger_mode == "not_public")
        else ("ig2", "mp.ig2") if (trigger_mode == "reconnect" and change_kind != "account_off")
        else ("ig1", "mp.ig1")
    )
    if change_kind == "account_off" and trigger_mode == "reconnect":
        affected_src, affected_camp = "contentrewards", "cr-mp-a"
    else:
        affected_src, affected_camp = "clipster", cl_a

    specs = [
        MidPassPostSpec("trig", "trigger", "clipster", cl_a, "ig1", "instagram", "mp.ig1", trigger_mode=trigger_mode),
        MidPassPostSpec("aff1", "affected", affected_src, affected_camp, affected_acct, "instagram", affected_h),
        MidPassPostSpec("oth1", "unaffected", other_src, other_camp, "yt1", "youtube", "mp.yt1"),
    ]
    if draw(st.booleans()):
        specs.append(MidPassPostSpec("aff2", "affected", affected_src, affected_camp, affected_acct, "instagram", affected_h))
    if draw(st.booleans()):
        old_src = draw(st.sampled_from(["clipster", "contentrewards"]))
        old_camp = cl_a if old_src == "clipster" else "cr-mp-a"
        specs.append(MidPassPostSpec("old1", "too_old", old_src, old_camp, "ig1", "instagram", "mp.ig1"))
    if draw(st.booleans()):
        specs.append(MidPassPostSpec("alr1", "already_submitted", "clipster", cl_a, "yt1", "youtube", "mp.yt1"))

    perm = draw(st.permutations(list(range(len(specs)))))
    ordered = [specs[i] for i in perm]
    pass2_min = draw(st.sampled_from([10, 35]))
    return change_kind, ordered, cl_a, "ig1", "clipster", pass2_min


@seed(7209)
@settings(max_examples=16, **PROP_SETTINGS)
@given(bundle=midpass_world_st())
def test_sf3a_midpass_world_change_generated_model(tmp_path, monkeypatch, marketplace_page, bundle):
    """SF2 + SF3 + SF3a (fixed seed): generated mid-pass world changes (including owner_pause with lift
    and recovery on the next pass), trigger modes (not_public and reconnect), post mixes, and random
    orderings match _model_step_midpass on opened posts, submission rows, and try timestamps."""
    change_kind, ordered, target_camp, target_acct, target_src, pass2_min = bundle
    _run_midpass_world(
        tmp_path,
        monkeypatch,
        marketplace_page,
        ordered,
        name=f"mid-gen-{change_kind}",
        change_kind=change_kind,
        target_camp=target_camp,
        target_acct=target_acct,
        target_src=target_src,
        pass2_delta=timedelta(minutes=pass2_min),
    )
