"""DL7: a missing paid promotion label is retried by itself (docs/INVARIANTS.md; builds on DL3, DL4, DL5).

Written from the rule and the public contract. The database, the config, the pacing rules, the locks and the post lane
are real. Only the outside edges are fakes: the YouTube Studio step, the browser launch and the clock.
"""
from __future__ import annotations

import contextlib
import json
import types
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import adlabel, db, loop, unpaid
from autoclip.post import browser, youtube
from conftest import make_campaign
from loopclock import FakeClock

UTC = timezone.utc
# Early morning: every posting window in this file opens at 12:00 or later, so nothing is due unless a test says so.
T0 = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
# The rule's table, worked out by hand: min(12 h, 15 min * 2^(tries - 1)).
DELAYS = [15, 30, 60, 120, 240, 480, 720, 720, 720, 720]


def minutes(n):
    return timedelta(minutes=n)


def channel(n):
    return "UC" + f"{n:022d}"


def yt_account(aid, n, **over):
    a = {"id": aid, "platform": "youtube", "niche": "podcasts", "created_at": "2026-10-01T00:00:00Z",
         "active_hours": "12:00-20:00", "channel_id": channel(n), "caps": {"daily_cap": 0}}
    a.update(over)
    return a


class World:
    """One bot home with real rows, a fake Studio and a clock."""

    def __init__(self, env, monkeypatch):
        self.env = env
        self.conn, self.cfg = env.conn, env.cfg
        self.clock = FakeClock(T0).install(monkeypatch)
        monkeypatch.setattr(browser, "pause", lambda *_a, **_k: None)
        self.tried: list[str] = []  # video id of every Studio attempt
        self.answer: dict[str, object] = {}  # video id -> outcome; default "mismatch"
        self.default = "mismatch"
        self.on_open = None  # something that happens while the browser is starting
        self.studio_times: list[datetime] = []
        self.posts: dict[str, dict] = {}
        self.n = 0

        @contextlib.contextmanager
        def open_profile(profile_dir, **_k):
            if self.on_open:
                self.on_open()
            yield None, types.SimpleNamespace(url="https://studio.youtube.com/")

        def studio(page, *, video_id, expected, **_k):
            self.tried.append(video_id)
            self.studio_times.append(self.clock.now())
            outcome = self.answer.get(video_id, self.default)
            if outcome == "ok":
                return expected[0]
            if outcome == "mismatch":
                return None
            if outcome == "raise":
                raise browser.StepError("Save button missing")
            assert outcome == "blocked", outcome
            raise browser.BlockedError("login_required", "sign in to continue")

        monkeypatch.setattr(browser, "open_profile", open_profile)
        monkeypatch.setattr(youtube, "backfill_paid_promotion", studio)
        env.seed.campaign(make_campaign())

    def post(self, account="yt1", *, name=None, age_days=3, platform="youtube", status="published",
             mark="pending", campaign="cr-1", posted=None):
        self.n += 1
        name = name or f"p{self.n}"
        video = f"vid{self.n:08d}"
        key = f"key-{name}"
        url = f"https://www.youtube.com/shorts/{video}"
        when = posted or (T0 - timedelta(days=age_days) + minutes(self.n))
        self.env.seed.post(account, when, platform=platform, status=status, key=key, post_url=url,
                           post_id=video, campaign_id=campaign)
        db.kv_set(self.conn, f"handed_text:{key}", json.dumps(["A clip #podcast", "A title"]))
        if mark:
            db.kv_set(self.conn, f"adlabel:youtube:{key}", mark)
        p = {"name": name, "key": key, "video": video, "url": url}
        self.posts[name] = p
        return p

    def retry(self, at):
        """One call of the retry at `at`. Returns the names of the posts Studio was asked about."""
        self.clock.set(at)
        before = len(self.tried)
        adlabel.retry_pending(self.conn, self.cfg, at)
        by_video = {p["video"]: n for n, p in self.posts.items()}
        return [by_video[v] for v in self.tried[before:]]

    def mark(self, p):
        return db.kv_get(self.conn, f"adlabel:youtube:{p['key']}")

    def next(self, p):
        v = db.kv_get(self.conn, f"adlabel:next:{p['key']}")
        if v is None:
            return None
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)

    def tries(self, p):
        return int(db.kv_get(self.conn, f"adlabel:tries:{p['key']}", "0") or 0)

    def told(self, p):
        """How many lines of needs-you.md speak of this post."""
        f = self.cfg.logs_dir / "needs-you.md"
        return sum(1 for line in f.read_text().splitlines() if p["url"] in line) if f.exists() else 0


@pytest.fixture
def world(make_env, monkeypatch):
    def _make(accounts=None):
        return World(make_env(accounts or [yt_account("yt1", 1), yt_account("yt2", 2)]), monkeypatch)

    return _make


# ------------------------------------------------------------------------------------------ the backoff
@pytest.mark.parametrize("outcome", ["mismatch", "raise", "blocked"])
def test_dl7_each_failed_try_is_counted_and_spaced_further(world, outcome):
    w = world()
    p = w.post()
    w.default = outcome
    now = T0
    for tries, delay in enumerate(DELAYS[:9], 1):
        assert w.retry(now) == ["p1"], f"try {tries} at {now}"
        assert w.tries(p) == tries
        assert w.next(p) == now + minutes(delay), f"after try {tries}"
        assert w.mark(p) == "pending"
        assert w.told(p) == (1 if tries >= 3 else 0), f"owner told after try {tries}"
        assert w.retry(now + minutes(delay - 1)) == [], f"tried one minute early after try {tries}"
        assert w.tries(p) == tries and w.next(p) == now + minutes(delay)
        now += minutes(delay)


def test_dl7_a_verified_label_is_confirmed_and_never_tried_again(world):
    w = world()
    p = w.post()
    assert w.retry(T0) == ["p1"]  # mismatch first
    w.default = "ok"
    assert w.retry(T0 + minutes(15)) == ["p1"]
    assert w.mark(p) == "confirmed"
    for later in (16, 45, 24 * 60, 9 * 24 * 60):
        assert w.retry(T0 + minutes(later)) == []
    assert w.told(p) == 0


def test_dl7_one_try_a_pass_newest_first_across_accounts(world):
    w = world()
    old = w.post("yt1", age_days=5)
    mid = w.post("yt2", age_days=4)
    new = w.post("yt1", age_days=3)
    w.default = "raise"
    assert w.retry(T0) == ["p3"]
    assert w.retry(T0 + minutes(1)) == ["p2"]
    assert w.retry(T0 + minutes(2)) == ["p1"]
    assert w.retry(T0 + minutes(3)) == []
    # p3 is due again at +15, p2 at +16, p1 at +17: with all three due the newest goes first
    assert w.retry(T0 + minutes(20)) == ["p3"]
    assert w.retry(T0 + minutes(21)) == ["p2"]
    assert w.retry(T0 + minutes(22)) == ["p1"]
    assert [w.tries(x) for x in (old, mid, new)] == [2, 2, 2]


# ------------------------------------------------------------------------------------------ who is in Q
def test_dl7_only_published_paid_pending_youtube_posts_are_tried(world):
    w = world([yt_account("yt1", 1),
               {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": "2026-10-01T00:00:00Z",
                "active_hours": "12:00-20:00", "caps": {"daily_cap": 0}}])
    w.env.seed.campaign(make_campaign(id=unpaid.CAMPAIGN_ID))
    w.default = "ok"
    wanted = w.post(age_days=9)
    w.post(age_days=8, mark="confirmed")
    w.post(age_days=7, mark=None)
    w.post(age_days=6, status="unknown")
    w.post(age_days=5, status="failed_safe")
    w.post(age_days=4, campaign=unpaid.CAMPAIGN_ID)
    w.post("ig1", age_days=3, platform="instagram")
    tried = [name for i in range(10) for name in w.retry(T0 + minutes(i))]
    assert tried == [wanted["name"]]
    assert w.mark(wanted) == "confirmed"


def test_dl7_an_inactive_account_is_left_alone(world):
    w = world([yt_account("yt1", 1), yt_account("off", 2, active=False)])
    mine = w.post("yt1", age_days=5)
    theirs = w.post("off", age_days=3)
    w.default = "raise"
    assert w.retry(T0) == ["p1"]
    for i in range(1, 5):
        assert "p2" not in w.retry(T0 + timedelta(hours=i * 13))
    assert w.next(theirs) is None and w.tries(theirs) == 0
    assert w.tries(mine) > 0


def test_dl7_a_blocked_account_waits_until_the_block_is_over(world):
    w = world()
    other = w.post("yt1", age_days=5)
    p = w.post("yt2", age_days=3)
    w.env.seed.event("yt2", T0 - timedelta(hours=1), "challenge")  # blocked for 48 h from 01:00
    w.default = "ok"
    assert w.retry(T0) == ["p1"]
    assert w.retry(T0 + timedelta(hours=24)) == []
    assert w.next(p) is None and w.tries(p) == 0 and w.mark(p) == "pending"
    assert w.retry(T0 + timedelta(hours=48, minutes=5)) == ["p2"]
    assert w.mark(p) == w.mark(other) == "confirmed"


def test_dl7_a_paused_bot_tries_nothing_and_counts_nothing(world):
    w = world()
    p = w.post()
    pause = w.env.touch_pause()
    for i in range(5):
        assert w.retry(T0 + minutes(20 * i)) == []
    assert w.next(p) is None and w.tries(p) == 0 and w.told(p) == 0
    pause.unlink()
    assert w.retry(T0 + minutes(100)) == ["p1"]


# ------------------------------------------------------------------------------------------ not started
def assert_put_off(w, p, at, tries=0):
    assert w.tries(p) == tries, "a try that could not start was counted"
    assert w.next(p) == at + minutes(15), "a try that could not start is asked again in 15 minutes"
    assert w.mark(p) == "pending" and w.told(p) == 0


def test_dl7_a_post_made_within_15_minutes_puts_the_retry_off(world):
    w = world()
    p = w.post()
    w.post("yt2", mark=None, posted=T0 - minutes(10), name="fresh")
    assert w.retry(T0) == []
    assert_put_off(w, p, T0)
    assert w.retry(T0 + minutes(14)) == []
    assert w.next(p) == T0 + minutes(15)
    assert w.retry(T0 + minutes(15)) == ["p1"]
    assert w.tries(p) == 1


def test_dl7_a_post_in_progress_puts_the_retry_off(world):
    w = world()
    p = w.post()
    w.post("yt2", mark=None, status="pending", name="going", posted=T0 - timedelta(hours=1))
    w.conn.execute("UPDATE posts SET error='in_progress' WHERE idempotency_key='key-going'")
    w.conn.commit()
    assert w.retry(T0) == []
    assert_put_off(w, p, T0)
    w.conn.execute("DELETE FROM posts WHERE idempotency_key='key-going'")
    w.conn.commit()
    assert w.retry(T0 + minutes(15)) == ["p1"]


def test_dl7_a_post_due_within_15_minutes_goes_before_the_retry(world):
    w = world([yt_account("yt1", 1), yt_account("due", 2, caps={}, active_hours="12:00-20:00")])
    p = w.post()
    w.default = "raise"
    at = T0.replace(hour=10)
    assert w.retry(at) == ["p1"]  # nothing is due at 10:00
    assert w.tries(p) == 1
    # 13:05: the window of "due" has been open for more than an hour and nothing was posted, so its post is due now
    at = T0.replace(hour=13, minute=5)
    assert w.retry(at) == []
    assert w.tries(p) == 1 and w.next(p) == at + minutes(15)
    w.post("due", mark=None, posted=at + minutes(1), name="made")  # the due post goes out
    at = T0.replace(hour=13, minute=30)
    assert w.retry(at) == ["p1"], "the post went out 29 minutes ago and the next one is hours away"
    assert w.tries(p) == 2 and w.next(p) == at + minutes(30)


def test_dl7_pause_set_while_the_browser_starts_is_not_a_failed_try(world):
    w = world()
    p = w.post()
    w.on_open = w.env.touch_pause
    assert w.retry(T0) == []
    assert_put_off(w, p, T0)


def test_dl7_the_day_limit_puts_the_retry_off_without_counting(world):
    w = world()
    for _ in range(10):
        w.post()
    w.clock.set(T0)
    for _ in range(3):  # thirty attempts today, by the command of DL4
        adlabel.backfill(w.conn, w.cfg, limit=10)
    assert len(w.tried) == 30
    newest = w.posts["p10"]
    assert w.retry(T0 + minutes(1)) == []
    assert_put_off(w, newest, T0 + minutes(1))
    assert w.retry(T0 + timedelta(days=1)) == ["p10"]


@contextlib.contextmanager
def held(w, which):
    home = w.cfg.home
    if which == "backfill":
        with browser.file_lock(home / "locks" / "adlabel-backfill.lock", wait_seconds=1):
            yield
    elif which == "browser":  # another session of the bot has the machine browser
        with browser.browser_locks(home, "other", wait_seconds=1):
            yield
    elif which == "account":
        with browser.browser_locks(home, "yt1", wait_seconds=1):
            yield
    else:  # the Chrome profile is in use: the real launch raises ProfileBusy
        def busy():
            raise browser.ProfileBusy("profile in use")

        w.on_open = busy
        try:
            yield
        finally:
            w.on_open = None


@pytest.mark.parametrize("which", ["backfill", "browser", "account", "profile"])
def test_dl7_a_held_lock_is_not_a_failed_try(world, which):
    w = world()
    p = w.post()
    now = T0
    with held(w, which):
        for _ in range(4):  # more times than it takes to tell the owner
            assert w.retry(now) == []
            assert_put_off(w, p, now)
            now += minutes(15)
    w.default = "ok"
    assert w.retry(now) == ["p1"]
    assert w.mark(p) == "confirmed"


# ------------------------------------------------------------------------------------------ the post lane
class Lane:
    """The real post lane; posting, handing in and rechecking are recorded stand-ins."""

    def __init__(self, w, monkeypatch):
        self.w = w
        self.order: list[str] = []
        for stage in ("post", "submit", "recheck"):
            monkeypatch.setattr(loop, f"{stage}_stage", self._fake(stage))
        real = youtube.backfill_paid_promotion

        def studio(*a, **k):
            self.order.append("label")
            return real(*a, **k)

        monkeypatch.setattr(youtube, "backfill_paid_promotion", studio)
        self.lane = loop.PostLane(w.cfg, loop.State())

    def _fake(self, name):
        def stage(*_a, **_k):
            self.order.append(name)
            return []

        return stage

    def pass_at(self, at):
        self.w.clock.set(at)
        self.order.clear()
        self.lane.one_pass(self.w.conn)
        return list(self.order)


def test_dl7_the_post_lane_retries_by_itself_after_posting_handing_in_and_rechecks(world, monkeypatch):
    w = world()
    a = w.post("yt1", age_days=4)
    b = w.post("yt2", age_days=3)
    w.default = "raise"
    lane = Lane(w, monkeypatch)
    assert lane.pass_at(T0) == ["post", "submit", "recheck", "label"]
    assert w.tried == [b["video"]], "one post a pass, the newest"
    assert lane.pass_at(T0 + minutes(1)) == ["post", "submit", "recheck", "label"]
    assert w.tried == [b["video"], a["video"]]
    assert lane.pass_at(T0 + minutes(2)) == ["post", "submit", "recheck"]
    w.default = "ok"
    assert lane.pass_at(T0 + minutes(15)) == ["post", "submit", "recheck", "label"]
    assert w.mark(b) == "confirmed" and w.mark(a) == "pending"


def test_dl7_posting_goes_on_when_the_label_step_raises(world, monkeypatch):
    w = world()
    w.post()
    lane = Lane(w, monkeypatch)
    calls = []

    def broken(*_a, **_k):
        calls.append(1)
        raise RuntimeError("label step broke")

    monkeypatch.setattr(adlabel, "retry_pending", broken)
    for i in range(3):
        assert lane.pass_at(T0 + minutes(5 * i))[:3] == ["post", "submit", "recheck"]
    assert len(calls) == 3, "the lane did not reach the label step"


def test_dl7_the_post_lane_does_nothing_about_labels_while_paused(world, monkeypatch):
    w = world()
    p = w.post()
    w.env.touch_pause()
    lane = Lane(w, monkeypatch)
    lane.pass_at(T0)
    assert w.tried == [] and w.tries(p) == 0 and w.next(p) is None


# ------------------------------------------------------------------------------------------ property
STEP = st.tuples(
    st.sampled_from(["due", "one_before", 0, 1, 14, 15, 90, 800]),  # how far the clock moves
    st.sampled_from(["ok", "mismatch", "raise", "raise", "blocked", "just_posted", "paused"]),
)


def test_dl7_property_one_newest_due_try_backoff_and_one_notice(world):
    w = world()
    runs = [0]

    @seed(20261230)
    @settings(max_examples=60, deadline=None, database=None, derandomize=True,
              suppress_health_check=list(HealthCheck))
    @given(count=st.integers(1, 3), steps=st.lists(STEP, min_size=3, max_size=14))
    def check(count, steps):
        runs[0] += 1
        for table in ("kv", "posts", "account_events"):
            w.conn.execute(f"DELETE FROM {table}")
        w.conn.commit()
        (w.cfg.logs_dir / "needs-you.md").unlink(missing_ok=True)
        w.posts.clear()
        w.tried.clear()
        w.answer.clear()
        names = [w.post("yt1" if i % 2 else "yt2", name=f"r{runs[0]}-{i}", age_days=9 - i)["name"]
                 for i in range(count)]  # oldest first
        model = {n: {"next": None, "tries": 0, "done": False, "told": 0} for n in names}
        now = T0
        for move, what in steps:
            waits = [m["next"] for m in model.values() if not m["done"] and m["next"] and m["next"] > now]
            if move == "due":
                now = min(waits) if waits else now + minutes(1)
            elif move == "one_before":
                now = max(now, min(waits) - minutes(1)) if waits else now + minutes(1)
            else:
                now += minutes(move)
            due = [n for n in names if not model[n]["done"] and (model[n]["next"] is None or model[n]["next"] <= now)]
            pick = due[-1] if due else None
            w.default = what if what in ("ok", "mismatch", "raise", "blocked") else "mismatch"
            pause = None
            if what == "paused":
                pause = w.env.touch_pause()
            if what == "just_posted":
                w.post("yt2", mark=None, posted=now - minutes(3), name="fresh")
            got = w.retry(now)
            if what == "just_posted":
                w.conn.execute("DELETE FROM posts WHERE idempotency_key='key-fresh'")
                w.conn.commit()
                del w.posts["fresh"]
            if pause:
                pause.unlink()
            ctx = f"step {(move, what)} at {now}, model {model}"
            assert got == ([pick] if pick and what not in ("paused", "just_posted") else []), ctx
            if pick and what != "paused":
                m = model[pick]
                if what == "ok":
                    m["done"] = True
                elif what == "just_posted":
                    m["next"] = now + minutes(15)
                else:
                    m["tries"] += 1
                    m["next"] = now + minutes(DELAYS[min(m["tries"], len(DELAYS)) - 1])
                    m["told"] += m["tries"] == 3
            for n in names:
                p, m = w.posts[n], model[n]
                assert w.mark(p) == ("confirmed" if m["done"] else "pending"), ctx
                assert w.tries(p) == m["tries"], f"{n}: {ctx}"
                assert w.told(p) == m["told"], f"{n}: {ctx}"
                if not m["done"]:
                    assert w.next(p) == m["next"], f"{n}: {ctx}"

    check()
