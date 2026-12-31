"""Rules SB1 to SB5 (Account reach) of docs/INVARIANTS.md.

Written solely from the rule text and the public builder contract:
  - autoclip.appdata.preview(db_path, home, now)
  - autoclip.remote.tick(conn, cfg, now=..., ...)

Every test runs against a real temporary SQLite database and bot home with real rows
in `posts`, `metrics`, and `kv` (via `track.save_post_refresh_meta` for offline posts).
No mocks replace the database or the builders.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, example, given, seed, settings
from hypothesis import strategies as st

import appdatakit as kit
from appdatakit import NOW, iso
from autoclip import appdata, track
from test_remote import Desk

SEED = 20261229
UTC = timezone.utc
REACH_KEYS = frozenset({"state", "median", "sampled", "views", "reason", "suggestions"})
SUGGESTION_KEYS = frozenset({"code", "text"})
VALID_STATES = frozenset({"unknown", "likely_shadowbanned", "low", "ok"})
EM_DASH = chr(0x2014)

FLEET_ACCOUNTS = [
    {
        "id": "ig1",
        "platform": "instagram",
        "niche": "podcasts",
        "created_at": "2026-09-01T00:00:00+00:00",
        "handle": "@ig.one",
    },
    {
        "id": "yt1",
        "platform": "youtube",
        "niche": "podcasts",
        "created_at": "2026-09-01T00:00:00+00:00",
        "channel_id": "UC" + "a1B2-_" * 3 + "abcd",
    },
    {
        "id": "tt1",
        "platform": "tiktok",
        "niche": "podcasts",
        "created_at": "2026-09-01T00:00:00+00:00",
        "handle": "@tt.one",
    },
    {
        "id": "ig_off",
        "platform": "instagram",
        "niche": "podcasts",
        "created_at": "2026-09-01T00:00:00+00:00",
        "handle": "@ig.off",
        "active": False,
    },
]

ACCOUNT_PLATFORMS = {
    "ig1": "instagram",
    "yt1": "youtube",
    "tt1": "tiktok",
    "ig_off": "instagram",
    "old_ig": "instagram",
    "old_yt": "youtube",
}

NON_PUBLISHED_STATUSES = (
    "failed",
    "failed_safe",
    "unknown",
    "pending",
    "lost",
    "blocked",
    "posting",
    "pending_verify",
    "deleted",
    "removed",
    "offline",
)

CERTAINTY_WORDS_RE = re.compile(
    r"\b(confirmed|guaranteed|definitely|officially|proven|certainly)\b",
    re.I,
)
INFERENCE_WORDS_RE = re.compile(
    r"\b(likely|may|might|could|possible|possibly|looks|suggest|suggests|point|points|"
    r"often|sign|appear|appears|seem|seems|infer|inferred|indicat\w*|may be|might be|"
    r"restricted|shadowban\w*|held back|limited|suppressed|reach)\b",
    re.I,
)
SLOW_RE = re.compile(r"\b(slow|slowly|gradual|gradually|few|small|pace|sparingly)\b", re.I)
HAND_RE = re.compile(r"\b(by hand|hand|manual|manually|yourself)\b", re.I)
AUTO_RE = re.compile(r"\b(automat\w*|bot|bots|script\w*|auto[\s-]?follow\w*)\b", re.I)
WORSE_RE = re.compile(r"\b(worse|hurt|harm|flag\w*|restrict\w*|ban\w*|punish\w*|deepen\w*)\b", re.I)


def prop(max_examples: int = 30):
    def wrap(fn):
        extra = {"phases": [Phase.explicit, Phase.generate]} if os.environ.get("MUTATION_RUN") else {}
        return seed(SEED)(
            settings(
                max_examples=max_examples,
                derandomize=True,
                deadline=None,
                database=None,
                suppress_health_check=list(HealthCheck),
                **extra,
            )(fn)
        )

    return wrap


# ---------------------------------------------------------------------------
# Independent oracle derived strictly from docs/INVARIANTS.md (SB1 to SB5)
# ---------------------------------------------------------------------------
def _parse_ts(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _offline_post_ids(conn: sqlite3.Connection) -> set[int]:
    """Read offline post markers stored by the product in kv."""
    out: set[int] = set()
    rows = conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE ?",
        (f"{track.VIEWS_REFRESH_POST_PREFIX}%",),
    ).fetchall()
    for row in rows:
        key = str(row["key"] or "")
        suffix = key[len(track.VIEWS_REFRESH_POST_PREFIX):]
        try:
            pid = int(suffix)
            meta = json.loads(row["value"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(meta, dict) and bool(meta.get("offline")):
            out.add(pid)
    return out


def oracle_reach(conn: sqlite3.Connection, account_id: str, platform: str) -> dict[str, Any]:
    """Compute expected SB1 to SB3 fields directly from SQLite rows and the rule text."""
    offline_ids = _offline_post_ids(conn)
    posts = conn.execute(
        "SELECT id, account_id, status, posted_at FROM posts WHERE account_id = ?",
        (account_id,),
    ).fetchall()
    metrics_rows = conn.execute(
        "SELECT rowid, post_id, ts, views FROM metrics ORDER BY rowid ASC"
    ).fetchall()

    metrics_by_post: dict[int, list[tuple[int, Any, Any]]] = {}
    for row in metrics_rows:
        pid = row["post_id"]
        if isinstance(pid, int):
            metrics_by_post.setdefault(pid, []).append((int(row["rowid"]), row["ts"], row["views"]))

    # SB1: S(a) = published, neither deleted nor offline, with >=1 observation (t, v)
    # where t - posted_at >= 48 hours and v in Z>=0. Latest eligible observation per p,
    # last stored (largest rowid) when observation times tie.
    eligible: list[tuple[datetime, int, int]] = []
    for p in posts:
        pid = p["id"]
        status = str(p["status"] or "").strip().lower()
        if status != "published":
            continue
        if pid in offline_ids:
            continue
        posted_dt = _parse_ts(p["posted_at"])
        if posted_dt is None:
            continue
        best: tuple[datetime, int, int] | None = None
        for rowid, ts_raw, views_raw in metrics_by_post.get(pid, ()):
            obs_dt = _parse_ts(ts_raw)
            if obs_dt is None:
                continue
            if obs_dt - posted_dt < timedelta(hours=48):
                continue
            if isinstance(views_raw, bool) or not isinstance(views_raw, int) or views_raw < 0:
                continue
            cand = (obs_dt, rowid, views_raw)
            if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                best = cand
        if best is not None:
            eligible.append((posted_dt, int(pid), best[2]))

    # SB2: R(a) = first min(5, |S(a)|) ordered by (posted_at, id) descending.
    eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    sample = eligible[:5]
    views = [v for _, _, v in sample]
    sampled = len(sample)

    if len(eligible) < 5:
        state = "unknown"
        median: int | None = None
    else:
        median = sorted(views)[2]
        if median < 10:
            state = "likely_shadowbanned"
        elif median < 100:
            state = "low"
        else:
            state = "ok"

    # SB5: any-age latest observations can only lift a known five-post label.
    any_age: list[tuple[datetime, int, int]] = []
    for p in posts:
        pid = p["id"]
        if str(p["status"] or "").strip().lower() != "published" or pid in offline_ids:
            continue
        posted_dt = _parse_ts(p["posted_at"])
        if posted_dt is None:
            continue
        candidates = []
        for rowid, ts_raw, views_raw in metrics_by_post.get(pid, ()):
            obs_dt = _parse_ts(ts_raw)
            if obs_dt is None or isinstance(views_raw, bool) or not isinstance(views_raw, int) or views_raw < 0:
                continue
            candidates.append((obs_dt, rowid, views_raw))
        if candidates:
            latest = max(candidates, key=lambda item: (item[0], item[1]))
            any_age.append((posted_dt, int(pid), latest[2]))
    any_age.sort(key=lambda item: (item[0], item[1]), reverse=True)
    recovery_sample = any_age[:5]
    recovery_views = [v for _, _, v in recovery_sample]
    recovery_median = sorted(recovery_views)[2] if len(recovery_views) == 5 else None
    level = lambda value: 0 if value < 10 else 1 if value < 100 else 2
    if len(eligible) >= 5 and recovery_median is not None and level(recovery_median) > level(median):
        views = recovery_views
        sampled = len(recovery_sample)
        median = recovery_median
        state = "likely_shadowbanned" if median < 10 else "low" if median < 100 else "ok"

    # SB3: expected suggestion codes in exact order, using the selected SB2 or SB5 level.
    plat = (platform or "").strip().lower()
    if state == "likely_shadowbanned":
        codes = ["appeal", "change_niche", "follow_back"] if plat == "instagram" else ["appeal", "change_niche"]
    elif state == "low":
        codes = ["change_niche"]
    else:
        codes = []

    return {
        "state": state,
        "median": median,
        "sampled": sampled,
        "views": views,
        "codes": codes,
    }


# ---------------------------------------------------------------------------
# Contract and rule assertions
# ---------------------------------------------------------------------------
def assert_reach_matches_oracle(reach: Any, expected: dict[str, Any], platform: str) -> None:
    assert isinstance(reach, dict), f"reach must be a dict, got {type(reach).__name__}"
    assert set(reach.keys()) == REACH_KEYS, f"unexpected reach keys: {sorted(reach.keys())}"

    # SB1 & SB2 numeric / structural fields
    assert reach["state"] in VALID_STATES
    assert reach["state"] == expected["state"], f"state mismatch: got {reach!r}, want {expected!r}"
    assert isinstance(reach["sampled"], int) and not isinstance(reach["sampled"], bool)
    assert reach["sampled"] == expected["sampled"], f"sampled mismatch: got {reach!r}, want {expected!r}"
    assert isinstance(reach["views"], list)
    for v in reach["views"]:
        assert isinstance(v, int) and not isinstance(v, bool) and v >= 0
    assert reach["views"] == expected["views"], f"views mismatch: got {reach!r}, want {expected!r}"

    if expected["median"] is None:
        assert reach["median"] is None, f"expected null median when sampled < 5: {reach!r}"
    else:
        assert isinstance(reach["median"], int) and not isinstance(reach["median"], bool)
        assert reach["median"] == expected["median"], f"median mismatch: got {reach!r}, want {expected!r}"

    # SB2 reason: one plain sentence presenting possible reach restriction as an inference from views.
    reason = reach["reason"]
    assert isinstance(reason, str) and reason.strip(), f"reason must be non-empty string: {reach!r}"
    assert "\n" not in reason and "\r" not in reason, f"reason must be single line: {reason!r}"
    assert EM_DASH not in reason, f"reason must not contain an em dash: {reason!r}"
    stripped = reason.strip()
    assert stripped.endswith("."), f"reason must be a plain sentence ending with a period: {reason!r}"
    sentences = [s for s in re.split(r"[.!?]+\s+", stripped) if s.strip()]
    assert len(sentences) == 1, f"reason must be exactly one sentence, got {len(sentences)}: {reason!r}"
    if expected["state"] in ("likely_shadowbanned", "low"):
        assert "view" in stripped.lower(), f"reason should infer from views: {reason!r}"
        assert not CERTAINTY_WORDS_RE.search(stripped), f"reason should not claim confirmed certainty: {reason!r}"
    if expected["state"] == "likely_shadowbanned":
        assert INFERENCE_WORDS_RE.search(stripped), (
            f"likely_shadowbanned reason must present possible restriction as an inference: {reason!r}"
        )

    # SB3 suggestions: contract, codes in order, and follow_back warning.
    suggestions = reach["suggestions"]
    assert isinstance(suggestions, list)
    for item in suggestions:
        assert isinstance(item, dict), f"suggestion must be a dict: {item!r}"
        assert set(item.keys()) == SUGGESTION_KEYS, f"unexpected suggestion keys: {item!r}"
        assert isinstance(item["code"], str) and item["code"].strip()
        assert isinstance(item["text"], str) and item["text"].strip()
        assert EM_DASH not in item["text"], f"suggestion text must not contain an em dash: {item!r}"

    got_codes = [item["code"] for item in suggestions]
    assert got_codes == expected["codes"], (
        f"suggestion codes mismatch for platform={platform!r} state={expected['state']!r}: "
        f"got {got_codes!r}, want {expected['codes']!r}"
    )
    assert (len(suggestions) > 0) == (expected["state"] in ("likely_shadowbanned", "low"))

    for item in suggestions:
        if item["code"] == "follow_back":
            txt = item["text"]
            assert SLOW_RE.search(txt), f"follow_back must say to do it slowly: {txt!r}"
            assert HAND_RE.search(txt), f"follow_back must say to do it by hand: {txt!r}"
            assert AUTO_RE.search(txt) and WORSE_RE.search(txt), (
                f"follow_back must warn that automated following can make it worse: {txt!r}"
            )


def _dump_bytes(conn: sqlite3.Connection) -> bytes:
    return "\n".join(conn.iterdump()).encode("utf-8")


def _accounts_by_id(status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = status.get("accounts")
    assert isinstance(rows, list), f"status['accounts'] must be a list, got {rows!r}"
    return {r["account"]: r for r in rows}


def _url_for(platform: str, pid: int) -> str:
    if platform == "youtube":
        return f"https://www.youtube.com/shorts/P{pid}"
    if platform == "tiktok":
        return f"https://www.tiktok.com/@acct/video/{pid}"
    return f"https://www.instagram.com/reel/P{pid}/"


# ---------------------------------------------------------------------------
# Real DB harness (shared across tests, always real sqlite + real bot home)
# ---------------------------------------------------------------------------
class ReachWorld:
    def __init__(self, make_env, tmp_path: Path, monkeypatch, accounts=None) -> None:
        self.env = make_env(accounts=accounts or FLEET_ACCOUNTS)
        self.db = kit.Db(self.env, tmp_path)
        self.tmp = tmp_path
        self.mp = monkeypatch
        self._tick_n = 0
        self._next_pid = 1
        self._ensure_base_clip()

    def _ensure_base_clip(self) -> None:
        self.db.campaign("cr-1", status="picked")
        self.db.clip("clip0", "cr-1", "posted")

    def reset(self) -> None:
        self.db.reset()
        self._next_pid = 1
        self._ensure_base_clip()

    def add_post(
        self,
        account: str,
        posted_at: datetime | str | None,
        *,
        platform: str | None = None,
        status: str = "published",
        offline_meta: bool | None = None,
        observations: list[tuple[datetime | str | None, int | None]] = (),
        pid: int | None = None,
        clip_id: str = "clip0",
        commit: bool = True,
    ) -> int:
        plat = platform or ACCOUNT_PLATFORMS.get(account, "instagram")
        if pid is None:
            pid = self._next_pid
            self._next_pid += 1
        else:
            self._next_pid = max(self._next_pid, pid + 1)
        url = _url_for(plat, pid) if status == "published" else ""
        if isinstance(posted_at, datetime):
            posted_str = iso(posted_at)
        elif isinstance(posted_at, str):
            posted_str = posted_at
        else:
            posted_str = ""
        self.env.conn.execute(
            "INSERT INTO posts(id, clip_id, account_id, platform, idempotency_key, status, post_url, error, posted_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, '', ?)",
            (pid, clip_id, account, plat, f"k{pid}", status, url, posted_str),
        )
        if offline_meta is not None:
            if commit:
                track.save_post_refresh_meta(
                    self.env.conn,
                    pid,
                    offline=offline_meta,
                    error="Post was taken offline" if offline_meta else None,
                    read_at=iso(NOW - timedelta(minutes=5)),
                )
            else:
                self.env.conn.execute(
                    "INSERT INTO kv(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (
                        f"{track.VIEWS_REFRESH_POST_PREFIX}{int(pid)}",
                        json.dumps(
                            {
                                "offline": bool(offline_meta),
                                "error": "Post was taken offline" if offline_meta else None,
                                "read_at": iso(NOW - timedelta(minutes=5)),
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
        for obs_dt, views in observations:
            if isinstance(obs_dt, datetime):
                ts_str = iso(obs_dt)
            elif isinstance(obs_dt, str):
                ts_str = obs_dt
            else:
                ts_str = ""
            self.env.conn.execute(
                "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, 0, 0, 't')",
                (pid, ts_str, views),
            )
        if commit:
            self.env.conn.commit()
        return pid

    def seed_sequence(
        self,
        account: str,
        newest_first_views: list[int],
        *,
        platform: str | None = None,
        base_time: datetime = NOW - timedelta(days=3),
    ) -> list[int]:
        """Seed published posts with 48h+ readings so newest-first order equals `newest_first_views`."""
        pids: list[int] = []
        for idx, v in enumerate(newest_first_views):
            posted_at = base_time - timedelta(hours=6 * idx)
            obs_at = posted_at + timedelta(hours=50)
            pids.append(
                self.add_post(account, posted_at, platform=platform, observations=[(obs_at, v)], commit=False)
            )
        self.env.conn.commit()
        return pids

    def preview(self, now: datetime = NOW) -> dict[str, Any]:
        return appdata.preview(self.env.cfg.db_path, self.env.home, now)

    def tick(self, now: datetime = NOW) -> dict[str, Any]:
        self._tick_n += 1
        desk = Desk(self.env, self.tmp / f"desk-{self._tick_n}", self.mp)
        return desk.tick(now=now)

    def verify_all_accounts(self, status: dict[str, Any]) -> None:
        by_id = _accounts_by_id(status)
        for a in FLEET_ACCOUNTS:
            assert a["id"] in by_id, f"configured account {a['id']!r} missing from status['accounts']"
        for aid, row in by_id.items():
            assert "reach" in row, f"SB4: account row {aid!r} missing 'reach'"
            plat = str(row.get("platform") or ACCOUNT_PLATFORMS.get(aid, ""))
            exp = oracle_reach(self.env.conn, aid, plat)
            assert_reach_matches_oracle(row["reach"], exp, plat)


@pytest.fixture
def world(make_env, tmp_path, monkeypatch):
    return ReachWorld(make_env, tmp_path, monkeypatch)


# ---------------------------------------------------------------------------
# Hypothesis strategies for interleaved multi-account worlds
# ---------------------------------------------------------------------------
_POSTED_SLOTS = [
    NOW - timedelta(days=12),
    NOW - timedelta(days=10),
    NOW - timedelta(days=8),
    NOW - timedelta(days=6),
    NOW - timedelta(days=4),
    NOW - timedelta(days=3),
]

_OBS_OFFSETS_SECONDS = [
    -3600,          # before posted_at
    0,              # at posted_at
    3600 * 12,      # 12h early
    48 * 3600 - 1,  # 1 second before 48h (early)
    48 * 3600,      # exactly 48h (eligible)
    48 * 3600 + 1,  # 1 second after 48h (eligible)
    72 * 3600,      # 72h (eligible)
    96 * 3600,      # 96h (eligible)
]

_VIEW_VALUES = [
    None, -5, -1,
    0, 1, 2, 3, 7, 8, 9,
    10, 11, 45, 61, 63, 76, 98, 99,
    100, 101, 500, 1265, 2530, 4003,
]

_OBS_STRATEGY = st.lists(
    st.tuples(
        st.sampled_from(_OBS_OFFSETS_SECONDS),
        st.sampled_from(_VIEW_VALUES),
    ),
    min_size=0,
    max_size=5,
)

_POST_STRATEGY = st.fixed_dictionaries(
    {
        "account": st.sampled_from(["ig1", "yt1", "tt1", "ig_off", "old_ig"]),
        "posted_idx": st.integers(0, len(_POSTED_SLOTS) - 1),
        "status": st.sampled_from(["published"] * 8 + list(NON_PUBLISHED_STATUSES)),
        "offline_meta": st.sampled_from([None, None, None, False, True]),
        "observations": _OBS_STRATEGY,
    }
)


_EARLY_OFFSETS_SECONDS = [
    -3600,
    0,
    3600 * 6,
    3600 * 24,
    48 * 3600 - 1,
]

_ELIGIBLE_OFFSETS_SECONDS = [
    48 * 3600,
    48 * 3600 + 1,
    72 * 3600,
    96 * 3600,
]

_NON_NEG_VIEWS = [0, 1, 2, 3, 7, 8, 9, 10, 11, 45, 61, 63, 76, 98, 99, 100, 101, 500, 1265, 2530, 4003]


@st.composite
def _sb1_world_specs(draw) -> list[dict[str, Any]]:
    """Generate interleaved multi-account worlds where a large share include a busy account
    with a long run (6 to 30) of newer ineligible posts ahead of older posts (up to ~40 total)."""
    busy = draw(st.sampled_from([False, True, True]))
    if not busy:
        return draw(st.lists(_POST_STRATEGY, min_size=16, max_size=36))

    busy_acct = draw(st.sampled_from(["ig1", "yt1", "tt1", "ig_off"]))
    n_newer = draw(st.integers(6, 30))
    n_older = draw(st.integers(3, 12))

    specs: list[dict[str, Any]] = []

    # Older posts for the busy account: strictly earlier than NOW - 3 days, mostly eligible.
    older_base = NOW - timedelta(days=4)
    for i in range(n_older):
        # Occasional shared hour bucket creates posted_at ties among older posts.
        step_hours = draw(st.sampled_from([4 * i, 4 * i, 4 * (i // 2)]))
        posted_dt = older_base - timedelta(hours=step_hours)
        make_eligible = draw(st.sampled_from([True, True, True, True, False]))
        if make_eligible:
            n_obs = draw(st.integers(1, 3))
            obs = [
                (draw(st.sampled_from(_ELIGIBLE_OFFSETS_SECONDS)), draw(st.sampled_from(_NON_NEG_VIEWS)))
                for _ in range(n_obs)
            ]
            # Optional early decoy reading alongside eligible observations.
            if draw(st.booleans()):
                obs.append((draw(st.sampled_from(_EARLY_OFFSETS_SECONDS)), draw(st.sampled_from(_NON_NEG_VIEWS))))
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": "published",
                    "offline_meta": draw(st.sampled_from([None, None, False])),
                    "observations": obs,
                }
            )
        else:
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": draw(st.sampled_from(["published", "failed", "unknown", "deleted"])),
                    "offline_meta": draw(st.sampled_from([None, True])),
                    "observations": draw(_OBS_STRATEGY),
                }
            )

    # Long contiguous run of newer ineligible posts for the busy account (last ~2.5 days).
    newer_base = NOW - timedelta(hours=1)
    for i in range(n_newer):
        posted_dt = newer_base - timedelta(hours=2 * i)
        kind = draw(st.sampled_from(["early", "early", "unread", "unread", "offline", "bad_status", "bad_views"]))
        if kind == "early":
            n_obs = draw(st.integers(1, 3))
            obs = [
                (draw(st.sampled_from(_EARLY_OFFSETS_SECONDS)), draw(st.sampled_from(_NON_NEG_VIEWS)))
                for _ in range(n_obs)
            ]
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": "published",
                    "offline_meta": draw(st.sampled_from([None, False])),
                    "observations": obs,
                }
            )
        elif kind == "unread":
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": "published",
                    "offline_meta": None,
                    "observations": [],
                }
            )
        elif kind == "offline":
            obs = [(draw(st.sampled_from(_ELIGIBLE_OFFSETS_SECONDS)), draw(st.sampled_from(_NON_NEG_VIEWS)))]
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": "published",
                    "offline_meta": True,
                    "observations": obs,
                }
            )
        elif kind == "bad_status":
            obs = [(draw(st.sampled_from(_ELIGIBLE_OFFSETS_SECONDS)), draw(st.sampled_from(_NON_NEG_VIEWS)))]
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": draw(st.sampled_from(NON_PUBLISHED_STATUSES)),
                    "offline_meta": None,
                    "observations": obs,
                }
            )
        else:
            obs = [
                (draw(st.sampled_from(_ELIGIBLE_OFFSETS_SECONDS)), draw(st.sampled_from([None, -1, -5])))
            ]
            specs.append(
                {
                    "account": busy_acct,
                    "posted_at": posted_dt,
                    "status": "published",
                    "offline_meta": None,
                    "observations": obs,
                }
            )

    # Interleave with posts from other accounts so accounts share the table and timestamps.
    other_accounts = [a for a in ("ig1", "yt1", "tt1", "ig_off", "old_ig") if a != busy_acct]
    other_strat = st.fixed_dictionaries(
        {
            "account": st.sampled_from(other_accounts),
            "posted_idx": st.integers(0, len(_POSTED_SLOTS) - 1),
            "status": st.sampled_from(["published"] * 8 + list(NON_PUBLISHED_STATUSES)),
            "offline_meta": st.sampled_from([None, None, None, False, True]),
            "observations": _OBS_STRATEGY,
        }
    )
    specs.extend(draw(st.lists(other_strat, min_size=2, max_size=10)))

    # Shuffle DB insertion order while keeping timestamps intact.
    order_keys = draw(st.lists(st.integers(0, 10000), min_size=len(specs), max_size=len(specs)))
    return [spec for _, spec in sorted(zip(order_keys, specs), key=lambda pair: pair[0])]


def _populate_world(w: ReachWorld, post_specs: list[dict[str, Any]]) -> None:
    w.reset()
    for spec in post_specs:
        posted_dt = spec["posted_at"] if "posted_at" in spec else _POSTED_SLOTS[spec["posted_idx"]]
        obs = [(posted_dt + timedelta(seconds=delta_s), v) for delta_s, v in spec["observations"]]
        w.add_post(
            spec["account"],
            posted_dt,
            status=spec["status"],
            offline_meta=spec["offline_meta"],
            observations=obs,
            commit=False,
        )
    w.env.conn.commit()


# ---------------------------------------------------------------------------
# Property tests (named by rule id, fixed seed + derandomize)
# ---------------------------------------------------------------------------
@prop(max_examples=45)
@example(post_specs=[])
@given(post_specs=_sb1_world_specs())
def test_sb1_property_eligible_observations_interleaved_and_ties(world, post_specs):
    """SB1: interleaved accounts, long runs of up to 30 newer ineligible posts ahead of older
    eligible posts (accounts up to ~40 posts), early vs exact 48h readings, unread posts,
    ties in posted_at and reading ts, deleted/offline, failed/unknown, and ineligible views."""
    _populate_world(world, post_specs)
    status = world.preview()
    world.verify_all_accounts(status)


@prop(max_examples=32)
@given(
    target_median=st.sampled_from([9, 10, 99, 100]),
    platform_account=st.sampled_from(["ig1", "yt1", "tt1"]),
    lo1=st.integers(0, 9),
    lo2=st.integers(0, 9),
    hi1=st.integers(100, 5000),
    hi2=st.integers(100, 5000),
    perm_idx=st.integers(0, 119),
    extra_older=st.lists(st.integers(0, 9000), min_size=0, max_size=4),
    include_distractors=st.booleans(),
)
def test_sb2_property_sample_ordering_and_boundary_medians_9_10_99_100(
    world, target_median, platform_account, lo1, lo2, hi1, hi2, perm_idx, extra_older, include_distractors
):
    """SB2: top-5 ordering by (posted_at, id) desc, boundary medians 9, 10, 99, 100,
    older eligible posts outside top 5, and ineligible distractors."""
    world.reset()
    base_five = [
        min(lo1, target_median),
        min(lo2, target_median),
        target_median,
        max(hi1, target_median),
        max(hi2, target_median),
    ]
    perms = list(itertools.permutations(base_five))
    chosen = list(perms[perm_idx % len(perms)])

    # Older eligible posts (must not enter R(a) since 5 newer eligible posts exist).
    for i, old_v in enumerate(extra_older):
        t_old = NOW - timedelta(days=20 + i)
        world.add_post(platform_account, t_old, observations=[(t_old + timedelta(hours=72), old_v)], commit=False)

    # Five newest eligible posts (using tied posted_at pairs to stress (posted_at, id) desc).
    t_tie = NOW - timedelta(days=5)
    t_mid = NOW - timedelta(days=4)
    t_new = NOW - timedelta(days=3)
    post_times = [t_tie, t_tie, t_mid, t_mid, t_new]
    for t_post, v in zip(post_times, reversed(chosen)):
        obs = [
            (t_post + timedelta(hours=47, minutes=59, seconds=59), 99999),
            (t_post + timedelta(hours=48), v),
        ]
        world.add_post(platform_account, t_post, observations=obs, commit=False)

    if include_distractors:
        t_d = NOW - timedelta(days=2)
        world.add_post(platform_account, t_d, observations=[], commit=False)
        world.add_post(platform_account, t_d, observations=[(t_d + timedelta(hours=47, minutes=59, seconds=59), 0)], commit=False)
        world.add_post(platform_account, t_d, offline_meta=True, observations=[(t_d + timedelta(hours=48), 0)], commit=False)
        world.add_post(platform_account, t_d, status="deleted", observations=[(t_d + timedelta(hours=48), 0)], commit=False)
        world.add_post(platform_account, t_d, status="failed", observations=[(t_d + timedelta(hours=48), 0)], commit=False)
        world.add_post(platform_account, t_d, status="unknown", observations=[(t_d + timedelta(hours=48), 0)], commit=False)

    world.env.conn.commit()
    status = world.preview()
    row = _accounts_by_id(status)[platform_account]
    plat = ACCOUNT_PLATFORMS[platform_account]
    exp = oracle_reach(world.env.conn, platform_account, plat)
    assert exp["median"] == target_median
    assert_reach_matches_oracle(row["reach"], exp, plat)


@prop(max_examples=28)
@given(
    account=st.sampled_from(["ig1", "yt1", "tt1", "ig_off"]),
    count=st.integers(0, 7),
    bucket=st.sampled_from(["shadow", "low", "ok"]),
    noise=st.lists(st.integers(0, 4000), min_size=7, max_size=7),
)
def test_sb3_property_suggestions_by_state_and_platform(world, account, count, bucket, noise):
    """SB3: suggestions non-empty iff likely_shadowbanned or low; exact code order;
    follow_back only on Instagram likely_shadowbanned with slow/by-hand/anti-automation warning."""
    world.reset()
    base = NOW - timedelta(days=3)
    for i in range(count):
        t = base - timedelta(hours=6 * i)
        if bucket == "shadow":
            v = noise[i] % 10
        elif bucket == "low":
            v = 10 + (noise[i] % 90)
        else:
            v = 100 + noise[i]
        world.add_post(account, t, observations=[(t + timedelta(hours=48), v)], commit=False)
    world.env.conn.commit()

    status = world.preview()
    row = _accounts_by_id(status)[account]
    plat = ACCOUNT_PLATFORMS[account]
    exp = oracle_reach(world.env.conn, account, plat)
    assert_reach_matches_oracle(row["reach"], exp, plat)


@prop(max_examples=15)
@given(
    initial_specs=st.lists(_POST_STRATEGY, min_size=12, max_size=28),
    other_views=st.lists(st.integers(0, 5000), min_size=1, max_size=7),
)
def test_sb4_property_isolation_readonly_and_builder_parity(world, browser, guards, initial_specs, other_views):
    """SB4: every account carries reach; appdata.preview and remote.tick match;
    database dump is byte for byte identical before and after; mutating yt1 never changes
    any other account's reach."""
    _populate_world(world, initial_specs)

    yaml_path = world.env.home / "accounts.yaml"
    yaml_before = yaml_path.read_bytes()
    db_before = _dump_bytes(world.env.conn)
    assert not (world.env.home / "PAUSE").exists()

    app_st = world.preview()
    assert _dump_bytes(world.env.conn) == db_before, "SB4: appdata.preview mutated the database"
    assert yaml_path.read_bytes() == yaml_before
    assert not (world.env.home / "PAUSE").exists()
    assert browser.calls == []
    assert guards.net == []

    rem_st = world.tick()
    assert _dump_bytes(world.env.conn) == db_before, "SB4: remote.tick mutated the database"
    assert yaml_path.read_bytes() == yaml_before
    assert not (world.env.home / "PAUSE").exists()
    assert browser.calls == []
    assert guards.net == []

    world.verify_all_accounts(app_st)
    world.verify_all_accounts(rem_st)

    app_reach = {a["account"]: a["reach"] for a in app_st["accounts"]}
    rem_reach = {a["account"]: a["reach"] for a in rem_st["accounts"]}
    assert app_reach == rem_reach, f"SB4: appdata and remote builders disagreed: {app_reach!r} vs {rem_reach!r}"

    # Mutate ONLY yt1's posts (add new posts, mark existing offline, delete one).
    world.seed_sequence("yt1", other_views, base_time=NOW - timedelta(days=2))
    yt_pids = [
        r["id"]
        for r in world.env.conn.execute("SELECT id FROM posts WHERE account_id='yt1' ORDER BY id").fetchall()
    ]
    if yt_pids:
        track.save_post_refresh_meta(
            world.env.conn,
            yt_pids[0],
            offline=True,
            error="Post was taken offline",
            read_at=iso(NOW),
        )
    if len(yt_pids) >= 2:
        world.db.x("DELETE FROM posts WHERE id = ?", (yt_pids[1],))

    app_after = {a["account"]: a["reach"] for a in world.preview()["accounts"]}
    rem_after = {a["account"]: a["reach"] for a in world.tick()["accounts"]}
    assert app_after == rem_after

    for aid, before_val in app_reach.items():
        if aid == "yt1":
            continue
        assert app_after[aid] == before_val, (
            f"SB4 isolation failed: changing yt1 changed {aid}'s reach from {before_val!r} to {app_after[aid]!r}"
        )


# ---------------------------------------------------------------------------
# SB1 focused edge-case tests
# ---------------------------------------------------------------------------
def test_sb1_reading_at_exact_48h_is_eligible_while_47h59m59s_is_early(world):
    """SB1: t - posted_at == 48h is eligible; 48h - 1s is early and contributes no sample."""
    base = NOW - timedelta(days=5)
    for i in range(4):
        t = base - timedelta(hours=i * 2)
        world.add_post("ig1", t, observations=[(t + timedelta(hours=48), 200 + i)])

    t5 = NOW - timedelta(days=3)
    p5 = world.add_post(
        "ig1",
        t5,
        observations=[(t5 + timedelta(hours=47, minutes=59, seconds=59), 500)],
    )

    st_early = world.preview()
    r_early = _accounts_by_id(st_early)["ig1"]["reach"]
    assert r_early["sampled"] == 4
    assert r_early["state"] == "unknown"
    assert r_early["median"] is None
    assert r_early["views"] == [200, 201, 202, 203]

    # Add an observation at exact 48h (172800s after posted_at).
    world.db.x(
        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, 0, 0, 't')",
        (p5, iso(t5 + timedelta(hours=48)), 0),
    )

    for st_now in (world.preview(), world.tick()):
        r_exact = _accounts_by_id(st_now)["ig1"]["reach"]
        assert r_exact["sampled"] == 5
        assert r_exact["views"] == [0, 200, 201, 202, 203]
        assert r_exact["median"] == 201
        assert r_exact["state"] == "ok"


def test_sb1_timezone_aware_48h_comparison(world):
    """SB1: t - posted_at >= 48 hours compares UTC instants across Z and offset formats."""
    base = NOW - timedelta(days=5)
    for i in range(4):
        t = base - timedelta(hours=i * 2)
        world.add_post("yt1", t, observations=[(t + timedelta(hours=48), 300 + i)])

    # posted_at in +00:00, reading formatted in +02:00 that is 47h59m59s later in UTC (early),
    # then a reading formatted with Z that is exactly 48h0m0s later in UTC (eligible).
    t5 = NOW - timedelta(days=3)
    plus2 = timezone(timedelta(hours=2))
    early_plus2 = (t5 + timedelta(hours=47, minutes=59, seconds=59)).astimezone(plus2).isoformat(timespec="seconds")
    p5 = world.add_post("yt1", t5, observations=[(early_plus2, 999)])

    r_early = _accounts_by_id(world.preview())["yt1"]["reach"]
    assert r_early["sampled"] == 4 and r_early["state"] == "unknown"

    exact_z = (t5 + timedelta(hours=48)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    world.db.x(
        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, 0, 0, 't')",
        (p5, exact_z, 400),
    )
    for status in (world.preview(), world.tick()):
        r_ok = _accounts_by_id(status)["yt1"]["reach"]
        assert r_ok["sampled"] == 5 and r_ok["views"] == [400, 300, 301, 302, 303] and r_ok["state"] == "ok"


def test_sb1_observation_tie_picks_last_stored_and_latest_eligible_ts_wins(world):
    """SB1: latest eligible observation per post; when observation times tie, last stored wins;
    negative or null views at a later timestamp are ignored."""
    base = NOW - timedelta(days=6)
    t_tie = base
    world.add_post(
        "yt1",
        t_tie,
        observations=[
            (t_tie + timedelta(hours=48), 9999),  # stored first at 48h
            (t_tie + timedelta(hours=48), 4),     # stored second at same ts -> must win
        ],
    )
    t_oo = base - timedelta(hours=2)
    world.add_post(
        "yt1",
        t_oo,
        observations=[
            (t_oo + timedelta(hours=72), 3),      # later ts stored first -> must win
            (t_oo + timedelta(hours=48), 8888),   # earlier ts stored second -> must lose
        ],
    )
    t_bad = base - timedelta(hours=4)
    world.add_post(
        "yt1",
        t_bad,
        observations=[
            (t_bad + timedelta(hours=48), 2),     # eligible
            (t_bad + timedelta(hours=72), -1),    # ineligible negative
            (t_bad + timedelta(hours=96), None),  # ineligible null
        ],
    )
    for idx, v in enumerate([1, 0], start=1):
        t = base - timedelta(hours=4 + 2 * idx)
        world.add_post("yt1", t, observations=[(t + timedelta(hours=50), v)])

    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["yt1"]["reach"]
        exp = oracle_reach(world.env.conn, "yt1", "youtube")
        assert exp["views"] == [4, 3, 2, 1, 0]
        assert exp["median"] == 2
        assert exp["state"] == "likely_shadowbanned"
        assert_reach_matches_oracle(reach, exp, "youtube")


def test_sb1_deleted_offline_failed_unknown_and_unread_posts_excluded(world):
    """SB1: posts marked offline via track.save_post_refresh_meta, deleted/removed/offline
    statuses, failed/unknown statuses, and unread posts are excluded; offline=False stays included."""
    base = NOW - timedelta(days=10)
    for idx, v in enumerate([5, 4, 3, 2, 1]):
        t = base - timedelta(hours=6 * idx)
        world.add_post(
            "ig1",
            t,
            offline_meta=(False if idx == 0 else None),
            observations=[(t + timedelta(hours=50), v)],
        )

    t_new = NOW - timedelta(days=3)
    world.add_post("ig1", t_new, status="published", offline_meta=True, observations=[(t_new + timedelta(hours=72), 90000)])
    world.add_post("ig1", t_new, status="published", observations=[])  # unread
    world.add_post("ig1", t_new, status="published", observations=[(t_new + timedelta(hours=24), 90000)])  # early only
    for bad_status in ("deleted", "removed", "offline", "failed", "failed_safe", "unknown", "pending", "lost"):
        world.add_post("ig1", t_new, status=bad_status, observations=[(t_new + timedelta(hours=72), 90000)])

    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["ig1"]["reach"]
        exp = oracle_reach(world.env.conn, "ig1", "instagram")
        assert exp["views"] == [5, 4, 3, 2, 1]
        assert exp["median"] == 3
        assert exp["state"] == "likely_shadowbanned"
        assert_reach_matches_oracle(reach, exp, "instagram")


@pytest.mark.parametrize(
    (
        "account",
        "platform",
        "n_newer_ineligible",
        "older_eligible_views",
    ),
    [
        (
            "ig1",
            "instagram",
            12,
            [61, 0, 0, 0, 0],
        ),
        (
            "yt1",
            "youtube",
            25,
            [10, 0, 7, 63, 76, 5000, 6000, 7000],
        ),
    ],
)
def test_sb1_sb2_example_busy_account_newer_ineligible_runs(
    world,
    account,
    platform,
    n_newer_ineligible,
    older_eligible_views,
):
    """A busy account with newer posts (mixed early readings, unread, offline,
    failed/unknown/deleted, invalid views) matches the independent SB1-SB5 model in both builders."""
    # Seed older eligible posts strictly earlier than NOW - 4 days.
    world.seed_sequence(account, older_eligible_views, platform=platform, base_time=NOW - timedelta(days=5))

    # Seed `n_newer_ineligible` strictly newer posts of mixed ineligible kinds (last ~2.5 days).
    kinds = ("early", "unread", "offline", "failed", "unknown", "deleted", "bad_views")
    newer_base = NOW - timedelta(hours=1)
    for i in range(n_newer_ineligible):
        t = newer_base - timedelta(hours=2 * i)
        kind = kinds[i % len(kinds)]
        if kind == "early":
            early_delta = timedelta(hours=47, minutes=59, seconds=59) if i % 2 == 0 else timedelta(hours=12)
            world.add_post(account, t, platform=platform, observations=[(t + early_delta, 80000)], commit=False)
        elif kind == "unread":
            world.add_post(account, t, platform=platform, observations=[], commit=False)
        elif kind == "offline":
            world.add_post(
                account,
                t,
                platform=platform,
                offline_meta=True,
                observations=[(t + timedelta(hours=72), 80000)],
                commit=False,
            )
        elif kind in ("failed", "unknown", "deleted"):
            world.add_post(
                account,
                t,
                platform=platform,
                status=kind,
                observations=[(t + timedelta(hours=72), 80000)],
                commit=False,
            )
        else:
            bad_v = -1 if i % 2 == 0 else None
            world.add_post(
                account,
                t,
                platform=platform,
                observations=[(t + timedelta(hours=72), bad_v)],
                commit=False,
            )
    world.env.conn.commit()

    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)[account]["reach"]
        exp = oracle_reach(world.env.conn, account, platform)
        # Early readings in the newest-five A(a) sample may lift the old label.
        assert_reach_matches_oracle(reach, exp, platform)


# ---------------------------------------------------------------------------
# SB2 & SB3 example tests with real numbers from the specification
# ---------------------------------------------------------------------------
def test_sb2_sb3_example_instagram_likely_shadowbanned_61_0_0_0_0(world):
    """Instagram 61, 0, 0, 0, 0 -> likely_shadowbanned with appeal, change_niche, follow_back."""
    world.seed_sequence("ig1", [61, 0, 0, 0, 0])
    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["ig1"]["reach"]
        assert reach["state"] == "likely_shadowbanned"
        assert reach["median"] == 0
        assert reach["sampled"] == 5
        assert reach["views"] == [61, 0, 0, 0, 0]
        assert [s["code"] for s in reach["suggestions"]] == ["appeal", "change_niche", "follow_back"]
        exp = oracle_reach(world.env.conn, "ig1", "instagram")
        assert_reach_matches_oracle(reach, exp, "instagram")


def test_sb2_sb3_example_youtube_likely_shadowbanned_0_0_0_3_2(world):
    """YouTube 0, 0, 0, 3, 2 -> likely_shadowbanned (median 0) with appeal and change_niche (no follow_back)."""
    world.seed_sequence("yt1", [0, 0, 0, 3, 2])
    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["yt1"]["reach"]
        assert reach["state"] == "likely_shadowbanned"
        assert reach["median"] == 0
        assert reach["sampled"] == 5
        assert reach["views"] == [0, 0, 0, 3, 2]
        assert [s["code"] for s in reach["suggestions"]] == ["appeal", "change_niche"]
        assert "follow_back" not in [s["code"] for s in reach["suggestions"]]
        exp = oracle_reach(world.env.conn, "yt1", "youtube")
        assert_reach_matches_oracle(reach, exp, "youtube")


def test_sb2_sb3_example_youtube_low_10_0_7_63_76(world):
    """YouTube 10, 0, 7, 63, 76 -> low (median 10) with change_niche only."""
    world.seed_sequence("yt1", [10, 0, 7, 63, 76])
    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["yt1"]["reach"]
        assert reach["state"] == "low"
        assert reach["median"] == 10
        assert reach["sampled"] == 5
        assert reach["views"] == [10, 0, 7, 63, 76]
        assert [s["code"] for s in reach["suggestions"]] == ["change_niche"]
        exp = oracle_reach(world.env.conn, "yt1", "youtube")
        assert_reach_matches_oracle(reach, exp, "youtube")


def test_sb2_sb3_example_ok_2530_4003_1265_3814_1629(world):
    """2530, 4003, 1265, 3814, 1629 -> ok (median 2530) with zero suggestions."""
    world.seed_sequence("ig1", [2530, 4003, 1265, 3814, 1629])
    world.seed_sequence("yt1", [2530, 4003, 1265, 3814, 1629])
    for status in (world.preview(), world.tick()):
        for aid, plat in (("ig1", "instagram"), ("yt1", "youtube")):
            reach = _accounts_by_id(status)[aid]["reach"]
            assert reach["state"] == "ok"
            assert reach["median"] == 2530
            assert reach["sampled"] == 5
            assert reach["views"] == [2530, 4003, 1265, 3814, 1629]
            assert reach["suggestions"] == []
            exp = oracle_reach(world.env.conn, aid, plat)
            assert_reach_matches_oracle(reach, exp, plat)


def test_sb2_sb3_example_four_posts_and_zero_posts_unknown(world):
    """Four eligible posts (and zero posts) -> unknown, median null, zero suggestions."""
    world.seed_sequence("ig1", [0, 0, 0, 0])
    world.seed_sequence("yt1", [5000, 4000, 3000, 2000])
    for status in (world.preview(), world.tick()):
        ig_r = _accounts_by_id(status)["ig1"]["reach"]
        yt_r = _accounts_by_id(status)["yt1"]["reach"]
        tt_r = _accounts_by_id(status)["tt1"]["reach"]
        assert ig_r["state"] == "unknown" and ig_r["median"] is None and ig_r["sampled"] == 4
        assert ig_r["views"] == [0, 0, 0, 0] and ig_r["suggestions"] == []
        assert yt_r["state"] == "unknown" and yt_r["median"] is None and yt_r["sampled"] == 4
        assert yt_r["views"] == [5000, 4000, 3000, 2000] and yt_r["suggestions"] == []
        assert tt_r["state"] == "unknown" and tt_r["median"] is None and tt_r["sampled"] == 0
        assert tt_r["views"] == [] and tt_r["suggestions"] == []
        assert_reach_matches_oracle(ig_r, oracle_reach(world.env.conn, "ig1", "instagram"), "instagram")
        assert_reach_matches_oracle(yt_r, oracle_reach(world.env.conn, "yt1", "youtube"), "youtube")
        assert_reach_matches_oracle(tt_r, oracle_reach(world.env.conn, "tt1", "tiktok"), "tiktok")


def test_sb2_posting_time_ties_ordered_by_id_descending_and_capped_at_5(world):
    """SB2: when posted_at ties across 7 eligible posts, R(a) picks the top 5 by id descending."""
    same_time = NOW - timedelta(days=4)
    for pid, v in enumerate([9000, 8000, 5, 4, 3, 2, 1], start=1):
        world.add_post("ig1", same_time, pid=pid, observations=[(same_time + timedelta(hours=48), v)], commit=False)
    world.env.conn.commit()

    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["ig1"]["reach"]
        assert reach["sampled"] == 5
        assert reach["views"] == [1, 2, 3, 4, 5]
        assert reach["median"] == 3
        assert reach["state"] == "likely_shadowbanned"


@pytest.mark.parametrize(
    ("median_target", "views_seq", "expected_state", "ig_codes", "yt_codes"),
    [
        (9, [9, 1, 2, 50, 60], "likely_shadowbanned", ["appeal", "change_niche", "follow_back"], ["appeal", "change_niche"]),
        (10, [10, 0, 5, 80, 90], "low", ["change_niche"], ["change_niche"]),
        (99, [99, 10, 20, 500, 600], "low", ["change_niche"], ["change_niche"]),
        (100, [100, 10, 20, 500, 600], "ok", [], []),
    ],
)
def test_sb2_sb3_exact_threshold_medians_9_10_99_100(
    world, median_target, views_seq, expected_state, ig_codes, yt_codes
):
    """SB2 & SB3 deterministic checks at exact threshold medians 9, 10, 99, and 100."""
    world.seed_sequence("ig1", views_seq)
    world.seed_sequence("yt1", views_seq)
    for status in (world.preview(), world.tick()):
        ig_r = _accounts_by_id(status)["ig1"]["reach"]
        yt_r = _accounts_by_id(status)["yt1"]["reach"]
        assert ig_r["median"] == median_target and ig_r["state"] == expected_state
        assert yt_r["median"] == median_target and yt_r["state"] == expected_state
        assert [s["code"] for s in ig_r["suggestions"]] == ig_codes
        assert [s["code"] for s in yt_r["suggestions"]] == yt_codes
        assert_reach_matches_oracle(ig_r, oracle_reach(world.env.conn, "ig1", "instagram"), "instagram")
        assert_reach_matches_oracle(yt_r, oracle_reach(world.env.conn, "yt1", "youtube"), "youtube")


# ---------------------------------------------------------------------------
# SB4: more posts than the status list holds (posts_omitted > 0), isolation,
# read-only DB dump, and app/remote builder parity
# ---------------------------------------------------------------------------
def test_sb4_more_posts_than_status_list_holds_and_posts_omitted_independent(world, browser, guards):
    """SB4: when the database has more posts than status['posts'] holds (posts_omitted > 0)
    and an account's 5 eligible posts are all omitted from status['posts'], reach still
    matches the full database in both appdata.preview and remote.tick, with zero DB changes."""
    world.db.clip("bigclip", "cr-1", "posted", title="T" * 150)

    # 5 OLD eligible posts for ig1 (will be dropped from status['posts'] once fit() trims oldest rows).
    ig_eligible_pids = world.seed_sequence(
        "ig1",
        [61, 0, 0, 0, 0],
        base_time=NOW - timedelta(days=30),
    )
    baseline_ig_reach = _accounts_by_id(world.preview())["ig1"]["reach"]
    assert baseline_ig_reach["state"] == "likely_shadowbanned"
    assert baseline_ig_reach["views"] == [61, 0, 0, 0, 0]

    # Insert 2500 NEWER posts in one transaction:
    # - 100 newer unread posts for ig1 (ineligible, must not affect ig1 reach)
    # - 2400 newer published posts for yt1 with eligible 48h+ readings (top 5 newest have 2530,4003,1265,3814,1629)
    yt_top5 = [2530, 4003, 1265, 3814, 1629]
    pid = max(ig_eligible_pids) + 1
    post_rows = []
    metric_rows = []
    for i in range(100):
        t = NOW - timedelta(days=10) + timedelta(minutes=i)
        post_rows.append(
            (pid, "bigclip", "ig1", "instagram", f"k{pid}", "published",
             f"https://www.instagram.com/reel/P{pid}/", "", iso(t))
        )
        pid += 1

    for i in range(2395):
        t = NOW - timedelta(days=9) + timedelta(minutes=i)
        post_rows.append(
            (pid, "bigclip", "yt1", "youtube", f"k{pid}", "published",
             f"https://www.youtube.com/shorts/P{pid}", "", iso(t))
        )
        metric_rows.append((pid, iso(t + timedelta(hours=50)), 10))
        pid += 1

    for idx, v in enumerate(reversed(yt_top5)):
        t = NOW - timedelta(days=3) + timedelta(hours=idx)
        post_rows.append(
            (pid, "bigclip", "yt1", "youtube", f"k{pid}", "published",
             f"https://www.youtube.com/shorts/P{pid}", "", iso(t))
        )
        metric_rows.append((pid, iso(t + timedelta(hours=50)), v))
        pid += 1

    world.env.conn.executemany(
        "INSERT INTO posts(id, clip_id, account_id, platform, idempotency_key, status, post_url, error, posted_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        post_rows,
    )
    world.env.conn.executemany(
        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, 0, 0, 't')",
        metric_rows,
    )
    world.env.conn.commit()

    db_before = _dump_bytes(world.env.conn)
    app_st = world.preview()
    assert _dump_bytes(world.env.conn) == db_before, "SB4: preview changed DB"
    rem_st = world.tick()
    assert _dump_bytes(world.env.conn) == db_before, "SB4: remote tick changed DB"
    assert browser.calls == []
    assert guards.net == []

    for label, st_now in (("appdata.preview", app_st), ("remote.tick", rem_st)):
        assert st_now["posts_omitted"] > 0, f"{label}: expected posts_omitted > 0 to exercise truncation"
        listed_ids = {p["id"] for p in st_now["posts"]}
        assert not (set(ig_eligible_pids) & listed_ids), (
            f"{label}: expected ig1's 5 eligible posts to be omitted from status['posts']"
        )
        by_id = _accounts_by_id(st_now)
        assert by_id["ig1"]["reach"] == baseline_ig_reach, (
            f"{label}: ig1 reach changed when posts_omitted > 0"
        )
        yt_r = by_id["yt1"]["reach"]
        assert yt_r["state"] == "ok" and yt_r["median"] == 2530 and yt_r["views"] == yt_top5
        world.verify_all_accounts(st_now)

    assert {a["account"]: a["reach"] for a in app_st["accounts"]} == {
        a["account"]: a["reach"] for a in rem_st["accounts"]
    }


# ---------------------------------------------------------------------------
# SB5 recovery examples and generated model comparison
# ---------------------------------------------------------------------------
def _add_recovery_pair(world: ReachWorld, account: str, old_views: list[int], new_views: list[int]) -> None:
    old_base = NOW - timedelta(days=7)
    for i, value in enumerate(old_views):
        posted = old_base - timedelta(hours=i * 3)
        world.add_post(account, posted, observations=[(posted + timedelta(hours=61), value)], commit=False)
    new_base = NOW - timedelta(hours=8)
    for i, value in enumerate(new_views):
        posted = new_base - timedelta(minutes=i * 10)
        world.add_post(account, posted, observations=[(posted + timedelta(hours=2), value)], commit=False)
    world.env.conn.commit()


def test_SB5_instagram_recent_strong_sample_recovers_old_shadowban(world):
    _add_recovery_pair(world, "ig1", [61, 0, 0, 0, 0], [183, 218, 91, 150, 12])
    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)["ig1"]["reach"]
        assert reach["state"] == "ok"
        assert reach["views"] == [183, 218, 91, 150, 12]
        assert reach["median"] == 150
        assert reach["sampled"] == 5
        assert reach["suggestions"] == []
        assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, "ig1", "instagram"), "instagram")


@pytest.mark.parametrize(
    ("account", "platform", "new_views", "state", "views", "median", "codes"),
    [
        ("ig1", "instagram", [1, 2, 3, 4, 5], "likely_shadowbanned", [61, 0, 0, 0, 0], 0,
         ["appeal", "change_niche", "follow_back"]),
        ("yt1", "youtube", [11, 12, 13, 14, 15], "low", [11, 12, 13, 14, 15], 13, ["change_niche"]),
        ("tt1", "tiktok", [183, 218, 91, 150, 12], "ok", [183, 218, 91, 150, 12], 150, []),
    ],
)
def test_SB5_lift_only_to_a_better_level_and_keep_old_sample_when_level_is_same(
    world, account, platform, new_views, state, views, median, codes
):
    _add_recovery_pair(world, account, [61, 0, 0, 0, 0], new_views)
    for status in (world.preview(), world.tick()):
        reach = _accounts_by_id(status)[account]["reach"]
        assert (reach["state"], reach["views"], reach["median"]) == (state, views, median)
        assert [item["code"] for item in reach["suggestions"]] == codes
        assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, account, platform), platform)


def test_SB5_worse_recent_counts_cannot_worsen_old_level(world):
    _add_recovery_pair(world, "ig1", [100, 110, 120, 130, 140], [0, 1, 2, 3, 4])
    reach = _accounts_by_id(world.preview())["ig1"]["reach"]
    assert reach["state"] == "ok" and reach["views"] == [100, 110, 120, 130, 140]
    assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, "ig1", "instagram"), "instagram")


@pytest.mark.parametrize("target", [9, 10, 99, 100])
def test_SB5_exact_recovery_median_boundaries(world, target):
    vals = [target - 2, target - 1, target, target + 1, target + 2]
    _add_recovery_pair(world, "ig1", [0, 0, 0, 0, 0], vals)
    reach = _accounts_by_id(world.preview())["ig1"]["reach"]
    expected_state = "likely_shadowbanned" if target < 10 else "low" if target < 100 else "ok"
    if target == 9:
        assert reach["views"] == [0, 0, 0, 0, 0]
        assert reach["median"] == 0
    else:
        assert reach["views"] == vals and reach["median"] == target
    assert reach["state"] == expected_state
    assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, "ig1", "instagram"), "instagram")


def test_SB5_requires_five_old_readings_and_ignores_offline_or_deleted_recent_posts(world):
    old_base = NOW - timedelta(days=7)
    for i in range(4):
        posted = old_base - timedelta(hours=i)
        world.add_post("ig1", posted, observations=[(posted + timedelta(hours=61), 0)], commit=False)
    recent = NOW - timedelta(hours=3)
    for i in range(7):
        world.add_post("ig1", recent - timedelta(minutes=i),
                       observations=[(NOW - timedelta(hours=1), 500 + i)], commit=False)
    world.add_post("ig1", recent - timedelta(minutes=1), offline_meta=True,
                   observations=[(NOW - timedelta(hours=1), 900)], commit=False)
    world.add_post("ig1", recent - timedelta(minutes=2), status="deleted",
                   observations=[(NOW - timedelta(hours=1), 900)], commit=False)
    world.env.conn.commit()
    reach = _accounts_by_id(world.preview())["ig1"]["reach"]
    assert reach["state"] == "unknown" and reach["median"] is None
    assert reach["sampled"] == 4 and reach["views"] == [0, 0, 0, 0]
    assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, "ig1", "instagram"), "instagram")


def test_SB5_latest_reading_wins_and_newest_five_can_mix_old_and_early(world):
    old_base = NOW - timedelta(days=7)
    for i in range(5):
        posted = old_base - timedelta(hours=i)
        world.add_post("yt1", posted, observations=[(posted + timedelta(hours=61), 0)], commit=False)
    recent = NOW - timedelta(hours=2)
    pid = world.add_post("yt1", recent, observations=[(NOW - timedelta(hours=1), 150), (NOW, 10)], commit=False)
    world.db.x("INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, 0, 0, 't')",
               (pid, iso(NOW), 100))
    for i, value in enumerate([120, 130]):
        posted = recent - timedelta(minutes=(i + 1) * 10)
        world.add_post("yt1", posted, observations=[(NOW, value)], commit=False)
    world.env.conn.commit()
    reach = _accounts_by_id(world.preview())["yt1"]["reach"]
    assert reach["views"] == [100, 120, 130, 0, 0]
    assert reach["median"] == 100 and reach["state"] == "ok"
    assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, "yt1", "youtube"), "youtube")


@prop(max_examples=35)
@given(
    platform_account=st.sampled_from([("ig1", "instagram"), ("yt1", "youtube"), ("tt1", "tiktok")]),
    old_values=st.lists(st.integers(0, 5000), min_size=5, max_size=9),
    recent_values=st.lists(st.integers(0, 5000), min_size=0, max_size=9),
    tie_mode=st.booleans(),
)
def test_SB5_property_oracle_across_platforms(world, platform_account, old_values, recent_values, tie_mode):
    """SB2, SB3 and SB5: generated old and any-age samples across supported platforms."""
    account, platform = platform_account
    world.reset()
    old_base = NOW - timedelta(days=10)
    for i, value in enumerate(old_values):
        posted = old_base - timedelta(hours=i)
        world.add_post(account, posted, observations=[(posted + timedelta(hours=48), value)], commit=False)
    recent_base = NOW - timedelta(hours=8)
    for i, value in enumerate(recent_values):
        posted = recent_base - timedelta(minutes=i if tie_mode else 10 * i)
        world.add_post(account, posted, observations=[(posted + timedelta(hours=1), value)], commit=False)
    world.env.conn.commit()
    reach = _accounts_by_id(world.preview())[account]["reach"]
    assert_reach_matches_oracle(reach, oracle_reach(world.env.conn, account, platform), platform)
