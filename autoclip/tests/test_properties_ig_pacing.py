"""Hypothesis property tests for the Instagram pacing ramp (ROUND-SPEC.md).

Properties P1 to P6 over generated account histories through the public contract
(autoclip.config, autoclip.db, autoclip.post.pacing, account_events, posts,
kv pacing:plan:*). Nothing here reads autoclip/src.
"""
from __future__ import annotations

import dataclasses
import json
import os
import random
import tempfile
import types
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from hypothesis import given, settings, strategies as st

from autoclip import config, db
from autoclip.post import pacing

UTC = timezone.utc
TODAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)

COUNTED_STATUSES = ("published", "unknown", "lost")
NON_COUNTED_STATUSES = ("failed_safe", "failed", "blocked", "posting", "pending", "pending_verify")
ALL_STATUSES = COUNTED_STATUSES + NON_COUNTED_STATUSES

HYP_SETTINGS = settings(max_examples=150, deadline=None, derandomize=True, database=None)


@dataclasses.dataclass(frozen=True)
class History:
    platform: str
    age_days: int
    resumed_events: tuple[tuple[int, bool], ...]  # (days_ago, with_prior_challenge)
    posts: tuple[tuple[int, str, int], ...]       # (days_ago >= 1, status, hour in 8..18)
    daily_cap: int | None
    warmup_offset: int | None                     # days relative to TODAY (>0 means future)
    active: bool

    @property
    def created_at(self) -> date:
        return TODAY - timedelta(days=self.age_days)

    @property
    def warmup_until(self) -> date | None:
        if self.warmup_offset is None:
            return None
        return TODAY + timedelta(days=self.warmup_offset)

    @property
    def start_date(self) -> date:
        if self.resumed_events:
            latest_days_ago = min(d for d, _c in self.resumed_events)
            return TODAY - timedelta(days=latest_days_ago)
        return self.created_at

    @property
    def posting_days_before_today(self) -> set[date]:
        start = self.start_date
        out: set[date] = set()
        for days_ago, status, _hour in self.posts:
            if status not in COUNTED_STATUSES:
                continue
            d = TODAY - timedelta(days=days_ago)
            if start <= d < TODAY:
                out.add(d)
        return out

    @property
    def forbidden_by_unchanged_rule(self) -> bool:
        if not self.active:
            return True
        if self.age_days < 0:
            return True
        if self.platform != "youtube" and self.age_days <= 2:
            return True
        wu = self.warmup_until
        if wu is not None and wu > TODAY:
            return True
        return False


class _Harness:
    """Reusable temp home and SQLite DB reset between Hypothesis examples."""

    def __init__(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="autoclip-igp-")
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / "profiles" / "acc1").mkdir(parents=True)
        self._prev_home = os.environ.get("AUTOCLIP_HOME")
        self._prev_repo = os.environ.get("PUBLIKCLIP_REPO")
        os.environ["AUTOCLIP_HOME"] = str(self.home)
        os.environ["PUBLIKCLIP_REPO"] = str(self.root / "publikclip")
        self._write_cfg(
            History(
                platform="instagram",
                age_days=10,
                resumed_events=(),
                posts=(),
                daily_cap=None,
                warmup_offset=None,
                active=True,
            )
        )
        cfg = config.load()
        self.conn = db.connect(cfg)

    def _write_cfg(self, h: History) -> None:
        acct: dict = {
            "id": "acc1",
            "platform": h.platform,
            "niche": "podcasts",
            "created_at": h.created_at.isoformat(),
            "active_hours": "00:00-23:00",
            "profile_dir": str(self.home / "profiles" / "acc1"),
            "active": h.active,
        }
        if h.daily_cap is not None:
            acct["daily_cap"] = h.daily_cap
        if h.warmup_until is not None:
            acct["warmup_until"] = h.warmup_until.isoformat()
        (self.home / "accounts.yaml").write_text(json.dumps({"accounts": [acct]}))

    def eval_count(self, h: History, *, rng_seed: int | None = None) -> int:
        os.environ["AUTOCLIP_HOME"] = str(self.home)
        os.environ["PUBLIKCLIP_REPO"] = str(self.root / "publikclip")
        self._write_cfg(h)
        cfg = config.load()
        self.conn.execute("DELETE FROM posts")
        self.conn.execute("DELETE FROM account_events")
        self.conn.execute("DELETE FROM kv")
        for days_ago, with_challenge in h.resumed_events:
            d = TODAY - timedelta(days=days_ago)
            resumed_dt = datetime(d.year, d.month, d.day, 6, 0, tzinfo=UTC)
            if with_challenge:
                ch_dt = resumed_dt - timedelta(hours=2)
                self.conn.execute(
                    "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
                    ("acc1", ch_dt.isoformat(), "challenge", "generated"),
                )
            self.conn.execute(
                "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
                ("acc1", resumed_dt.isoformat(), "resumed", "generated"),
            )
        for idx, (days_ago, status, hour) in enumerate(h.posts, start=1):
            d = TODAY - timedelta(days=days_ago)
            ts = datetime(d.year, d.month, d.day, hour, 0, tzinfo=UTC)
            self.conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                "VALUES (?,?,?,?,?,?)",
                (idx, "acc1", h.platform, f"k-{idx}", status, ts.isoformat()),
            )
        self.conn.commit()
        with _seeded_pacing_rng(rng_seed):
            slot = pacing.next_slot(self.conn, cfg, "acc1", NOW)
            if slot is None:
                return 0
            pacing.plan_allows(self.conn, cfg, "acc1", NOW)
        row = self.conn.execute(
            "SELECT value FROM kv WHERE key=?",
            (f"pacing:plan:acc1:{TODAY.isoformat()}",),
        ).fetchone()
        if row is None:
            return 0
        plan = json.loads(row[0])
        assert len(plan["slots"]) == plan["n"], f"slots length mismatch: {plan}"
        return int(plan["n"])

    def close(self) -> None:
        self.conn.close()
        self._td.cleanup()
        if self._prev_home is None:
            os.environ.pop("AUTOCLIP_HOME", None)
        else:
            os.environ["AUTOCLIP_HOME"] = self._prev_home
        if self._prev_repo is None:
            os.environ.pop("PUBLIKCLIP_REPO", None)
        else:
            os.environ["PUBLIKCLIP_REPO"] = self._prev_repo


@contextmanager
def _seeded_pacing_rng(seed: int | None):
    if seed is None:
        yield
        return
    orig = pacing.random
    rng = random.Random(seed)

    class _SeededSystemRandom:
        def __getattr__(self, name: str):
            return getattr(rng, name)

    pacing.random = types.SimpleNamespace(Random=random.Random, SystemRandom=_SeededSystemRandom)
    try:
        yield
    finally:
        pacing.random = orig


@contextmanager
def _harness():
    h = _Harness()
    try:
        yield h
    finally:
        h.close()


@st.composite
def histories(
    draw,
    *,
    platform: str | None = None,
    min_age: int = 0,
    max_age: int = 40,
    allow_today_resume: bool = True,
    daily_cap_override: st.SearchStrategy[int | None] | None = None,
    active_strategy: st.SearchStrategy[bool] | None = None,
    warmup_strategy: st.SearchStrategy[int | None] | None = None,
) -> History:
    plat = platform if platform is not None else draw(st.sampled_from(["instagram", "youtube"]))
    age_days = draw(st.integers(min_value=min_age, max_value=max_age))
    min_res_offset = 0 if allow_today_resume else 1
    if age_days >= min_res_offset:
        resumed = draw(
            st.lists(
                st.tuples(st.integers(min_value=min_res_offset, max_value=age_days), st.booleans()),
                min_size=0,
                max_size=3,
            )
        )
    else:
        resumed = []
    posts = draw(
        st.lists(
            st.tuples(
                st.integers(min_value=1, max_value=40),
                st.sampled_from(ALL_STATUSES),
                st.integers(min_value=8, max_value=18),
            ),
            min_size=0,
            max_size=20,
        )
    )
    cap_strat = (
        daily_cap_override
        if daily_cap_override is not None
        else st.one_of(st.none(), st.integers(min_value=1, max_value=3))
    )
    daily_cap = draw(cap_strat)
    wu_strat = (
        warmup_strategy
        if warmup_strategy is not None
        else st.one_of(st.none(), st.integers(min_value=-5, max_value=10))
    )
    warmup_offset = draw(wu_strat)
    act_strat = (
        active_strategy
        if active_strategy is not None
        else st.sampled_from([True, True, True, True, False])
    )
    active = draw(act_strat)
    return History(
        platform=plat,
        age_days=age_days,
        resumed_events=tuple(resumed),
        posts=tuple(posts),
        daily_cap=daily_cap,
        warmup_offset=warmup_offset,
        active=active,
    )


@st.composite
def monotone_cases(draw) -> tuple[History, int, str]:
    h = draw(histories(platform="instagram", min_age=1, max_age=40, allow_today_resume=False))
    start_days_ago = (TODAY - h.start_date).days
    extra_days_ago = draw(st.integers(min_value=1, max_value=max(1, start_days_ago)))
    extra_status = draw(st.sampled_from(COUNTED_STATUSES))
    return h, extra_days_ago, extra_status


# ---------------------------------------------------------------------------
# P1: Instagram count is always 0, 1 or 2 and never 3
# ---------------------------------------------------------------------------
def test_p1_instagram_count_is_always_0_1_or_2_and_never_3():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(h=histories(platform="instagram"), rng_seed=st.integers(min_value=0, max_value=10_000))
        def _prop(h: History, rng_seed: int) -> None:
            count = harness.eval_count(h, rng_seed=rng_seed)
            assert count in (0, 1, 2), f"Instagram count must be 0, 1, or 2, got {count} for {h}"
            assert count != 3

        _prop()


# ---------------------------------------------------------------------------
# P2: Instagram count is 2 only if at least 4 posting days lie at or after start point and before today
# ---------------------------------------------------------------------------
def test_p2_instagram_count_is_2_only_with_at_least_4_posting_days_since_start_before_today():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(h=histories(platform="instagram"), rng_seed=st.integers(min_value=0, max_value=10_000))
        def _prop(h: History, rng_seed: int) -> None:
            count = harness.eval_count(h, rng_seed=rng_seed)
            n_days = len(h.posting_days_before_today)
            if count == 2:
                assert n_days >= 4, f"got count 2 with only {n_days} posting days ({h.posting_days_before_today}) for {h}"
            if not h.forbidden_by_unchanged_rule:
                if n_days < 4:
                    assert count == 1, f"expected 1 with {n_days} posting days, got {count} for {h}"
                elif h.daily_cap == 1:
                    assert count == 1, f"expected 1 with daily_cap=1, got {count} for {h}"
                else:
                    assert count == 2, f"expected 2 with {n_days} posting days, got {count} for {h}"

        _prop()


# ---------------------------------------------------------------------------
# P3: count is 0 exactly when an unchanged rule forbids posting (age 0..2, warmup_until future, inactive)
# ---------------------------------------------------------------------------
def test_p3_count_is_0_exactly_when_unchanged_rule_forbids_posting():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(h=histories(), rng_seed=st.integers(min_value=0, max_value=10_000))
        def _prop(h: History, rng_seed: int) -> None:
            count = harness.eval_count(h, rng_seed=rng_seed)
            assert (count == 0) == h.forbidden_by_unchanged_rule, (
                f"expected zero={h.forbidden_by_unchanged_rule}, got count={count} for {h}"
            )

        _prop()


# ---------------------------------------------------------------------------
# P4: monotone: adding a posting day at or after the start point never lowers the count
# ---------------------------------------------------------------------------
def test_p4_monotone_adding_posting_day_at_or_after_start_never_lowers_count():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(
            case=monotone_cases(),
            seed_before=st.integers(min_value=0, max_value=10_000),
            seed_after=st.integers(min_value=0, max_value=10_000),
        )
        def _prop(case: tuple[History, int, str], seed_before: int, seed_after: int) -> None:
            h, extra_days_ago, extra_status = case
            before = harness.eval_count(h, rng_seed=seed_before)
            h_after = dataclasses.replace(h, posts=h.posts + ((extra_days_ago, extra_status, 14),))
            after = harness.eval_count(h_after, rng_seed=seed_after)
            assert after >= before, f"adding posting day lowered count from {before} to {after} for {h}"

        _prop()


# ---------------------------------------------------------------------------
# P5: YouTube count is identical with or without posting history (ignores posting-day counts)
# ---------------------------------------------------------------------------
def test_p5_youtube_count_ignores_posting_day_history():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(h=histories(platform="youtube"), rng_seed=st.integers(min_value=0, max_value=10_000))
        def _prop(h: History, rng_seed: int) -> None:
            with_posts = harness.eval_count(h, rng_seed=rng_seed)
            without_posts = harness.eval_count(dataclasses.replace(h, posts=()), rng_seed=rng_seed)
            assert with_posts == without_posts, (
                f"YouTube count differed with posts ({with_posts}) vs without ({without_posts}) for {h}"
            )

        _prop()


# ---------------------------------------------------------------------------
# P6: a daily_cap override never raises the count
# ---------------------------------------------------------------------------
def test_p6_daily_cap_override_never_raises_count():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(
            h=histories(daily_cap_override=st.none()),
            override=st.integers(min_value=1, max_value=3),
            rng_seed=st.integers(min_value=0, max_value=10_000),
        )
        def _prop(h: History, override: int, rng_seed: int) -> None:
            base = harness.eval_count(h, rng_seed=rng_seed)
            capped = harness.eval_count(dataclasses.replace(h, daily_cap=override), rng_seed=rng_seed)
            assert capped <= base, f"daily_cap={override} raised count from {base} to {capped} for {h}"

        _prop()
