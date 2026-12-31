"""SV6: a campaign refusal of one clip never cools the account down (docs/INVARIANTS.md).

Written from the rule. The posting stage runs for real; only the upload itself (autoclip.post.post) is a stand-in.
"""
from __future__ import annotations

import importlib
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import db
from conftest import iso, make_campaign
from loopkit import pick_campaign, seed_ready_clip
from selfimprovekit import NOW
from test_selfheal_loop import install_post, post_result, rows

VERIFY = "Clipster check could not verify row 6. Use a different video for every post you submit"
BREAKS = "Clipster check breaks row 2. The on screen text must name the streamer"
REFUSALS = [VERIFY, BREAKS]
FAULT = "Timeout 30000ms exceeded. waiting for selector \"button[aria-label='Share']\""
NEAR_MISSES = ["Clipster submit button is missing", "could not verify the upload form"]
A, K_FAIL, K_COOL = "yt1", "consec_fail:yt1", "cooldown:yt1"


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def env(make_env):
    e = make_env([{"id": A, "platform": "youtube", "niche": "podcasts", "created_at": iso(NOW - timedelta(days=12))}])
    # long-running: the generated sequences move the clock on by many days
    pick_campaign(e, make_campaign(platforms=["youtube"], cpm_by_platform={"youtube": 3.0},
                                   ends_at="2027-06-01T00:00:00+00:00"))
    return e


class World:
    """One account, a clock in minutes, and the real posting stage."""

    def __init__(self, env, loop, monkeypatch, tmp_path):
        self.env, self.loop, self.tmp, self.minute, self.n = env, loop, tmp_path, 0, 0
        self.stub = install_post(monkeypatch, post_result("failed_safe", VERIFY))

    @property
    def now(self):
        return NOW + timedelta(minutes=self.minute)

    def add_clip(self):
        """A new ready clip; earlier ones leave the ready pool so that this one is the one offered."""
        self.env.conn.execute("UPDATE clips SET status='failed' WHERE status='ready'")
        self.n += 1
        path = self.tmp / f"clip{self.env.conn.total_changes}-{self.n}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + str(path).encode() + b"\x00" * 2048)
        return seed_ready_clip(self.env, path=path, platform="youtube")

    def forget_self_healing(self):
        """The lane stop after repeated errors is another rule (SV5); only the account is under test here."""
        self.env.conn.execute("DELETE FROM fix_signatures")
        self.env.conn.execute("DELETE FROM fix_bundles")
        self.env.conn.commit()

    def attempt(self, error):
        """One pass of the posting stage. `error` None means the upload succeeds. True when an upload was tried."""
        self.forget_self_healing()
        self.stub.outcomes = [post_result("published" if error is None else "failed_safe", error, n=self.stub_n())]
        before = len(self.stub.calls)
        self.loop.post_stage(self.env.conn, self.env.cfg, now=self.now, account_id=A)
        made = self.stub.calls[before:]
        assert [c["account_id"] for c in made] in ([], [A])
        if made and error is None:  # the stage stamps the real clock; the post went out on the test's clock
            self.env.conn.execute("UPDATE posts SET posted_at=? WHERE id=(SELECT MAX(id) FROM posts)", (iso(self.now),))
            self.env.conn.commit()
        return bool(made)

    def stub_n(self):
        return len(self.stub.calls) + 1

    def ready(self):
        acct = next(a for a in self.env.cfg.accounts if a.id == A)
        return self.loop.account_ready(self.env.conn, self.env.cfg, acct, self.now)

    def fails(self):
        return int(db.kv_get(self.env.conn, K_FAIL, "0") or 0)

    def cooldown(self):
        t = db.kv_time(self.env.conn, K_COOL)
        return None if t is None else t.replace(tzinfo=t.tzinfo or NOW.tzinfo)

    def tries(self, clip):
        return int(db.kv_get(self.env.conn, f"post_attempts:{clip}:{A}", "0") or 0)


@pytest.fixture
def world(env, loop, monkeypatch, tmp_path):
    return World(env, loop, monkeypatch, tmp_path)


@pytest.mark.parametrize("error", [*REFUSALS, VERIFY.upper(), f"publikclip: {BREAKS.lower()}"],
                         ids=["could not verify", "breaks", "upper case", "prefixed lower case"])
def test_SV6_snapdub_clip_refused_three_times_then_the_next_clip_posts(world, error):
    first = world.add_clip()
    for i in range(3):
        world.minute = 10 * i
        assert world.attempt(error), f"attempt {i + 1} was not made: {world.ready()}"
        assert world.fails() == 0 and world.cooldown() is None, (i, world.fails(), world.cooldown())
        assert world.tries(first) == i + 1
        world.minute += 9
        assert world.ready() is not None and not world.attempt(error), "the 10 minute wait is gone"

    second = world.add_clip()
    world.env.conn.execute("UPDATE clips SET status='ready' WHERE id=?", (first,))
    world.env.conn.commit()
    world.stub.calls.clear()
    world.minute = 30
    assert world.ready() is None, world.ready()
    # the pass may first have to give the refused clip up; either way the next clip is out within a minute
    world.attempt(None) or (setattr(world, "minute", 31), world.attempt(None))
    assert [c["key"] for c in world.stub.calls] == [f"{second}:{A}"]
    done = rows(world.env, "SELECT clip_id, status FROM posts WHERE status='published'")
    assert [int(d["clip_id"]) for d in done] == [second], done


def test_SV6_three_ordinary_faults_still_cool_the_account_for_3_hours(world):
    world.add_clip()
    for i in range(3):
        world.minute = 11 * i
        assert world.attempt(FAULT)
    assert world.fails() == 0
    assert world.cooldown() == NOW + timedelta(minutes=22 + 180)
    world.add_clip()
    world.minute = 22 + 179
    assert world.ready() is not None and not world.attempt(None)
    world.minute = 22 + 181
    assert world.ready() is None and world.attempt(None)


@pytest.mark.parametrize("error", NEAR_MISSES)
def test_SV6_a_near_miss_wording_counts_as_an_ordinary_fault(world, error):
    world.add_clip()
    for i in range(3):
        world.minute = 11 * i
        assert world.attempt(error)
    assert world.cooldown() == NOW + timedelta(minutes=22 + 180)


@pytest.mark.parametrize("refusal", REFUSALS, ids=["could not verify", "breaks"])
def test_SV6_fault_fault_refusal_fault_cools_the_account(world, refusal):
    expected = [(FAULT, 1), (FAULT, 2), (refusal, 2)]
    for i, (error, count) in enumerate(expected):
        world.minute = 11 * i
        world.add_clip()
        assert world.attempt(error)
        assert world.fails() == count and world.cooldown() is None, (i, world.fails(), world.cooldown())
    world.minute = 33
    world.add_clip()
    assert world.attempt(FAULT)
    assert world.fails() == 0 and world.cooldown() == NOW + timedelta(minutes=33 + 180)


def test_SV6_a_refusal_leaves_an_earlier_cooldown_time_as_it_is(world):
    world.add_clip()
    for i in range(3):
        world.minute = 11 * i
        assert world.attempt(FAULT)
    before = world.cooldown()
    world.minute = 22 + 181
    world.add_clip()
    assert world.attempt(VERIFY)
    assert world.cooldown() == before and world.fails() == 0


PHRASES = ["clipster check could not verify", "clipster check breaks"]
_AROUND = st.text(alphabet="qzxjk .:", max_size=12)


@st.composite
def refusal_text(draw):
    phrase = draw(st.sampled_from(PHRASES))
    ups = draw(st.lists(st.booleans(), min_size=len(phrase), max_size=len(phrase)))
    cased = "".join(c.upper() if u else c for c, u in zip(phrase, ups))
    return draw(_AROUND) + cased + draw(_AROUND)


outcomes = st.one_of(refusal_text(), refusal_text(), st.sampled_from([FAULT, *NEAR_MISSES]), st.just(None))
steps = st.lists(st.tuples(st.sampled_from([5, 11, 11, 1440]), outcomes, st.booleans()), min_size=3, max_size=10)


def test_SV6_property_the_stage_matches_the_model_of_the_rule(env, loop, monkeypatch, tmp_path):
    world = World(env, loop, monkeypatch, tmp_path)

    @seed(20261230)
    @settings(max_examples=50, deadline=None, database=None, suppress_health_check=list(HealthCheck))
    @given(steps)
    def run(sequence):
        for table in ("posts", "clips", "submissions"):
            env.conn.execute(f"DELETE FROM {table}")
        env.conn.execute("DELETE FROM kv WHERE key LIKE '%:%'")
        env.conn.commit()
        world.minute = 0
        fails, cool, retry, clip, tries, spent = 0, None, 0, None, 0, True
        for gap, error, fresh in sequence:
            # after a post goes out the next one waits for its own pacing slot, so move a day on
            world.minute += gap
            if fresh or spent:
                clip, tries, spent = world.add_clip(), 0, False
            ready = world.minute >= retry and (cool is None or world.minute >= cool)
            assert (world.ready() is None) == ready, (sequence, world.minute, world.ready())
            assert world.attempt(error) == ready, (sequence, world.minute, error)
            if ready:
                if error is None:
                    fails, spent = 0, True
                    tries += 1
                    world.minute += 1440
                else:
                    tries += 1
                    retry = world.minute + 10
                    spent = tries >= 3
                    if not any(p in error.lower() for p in PHRASES):
                        fails += 1
                        if fails >= 3:
                            fails, cool = 0, world.minute + 180
            want = None if cool is None else NOW + timedelta(minutes=cool)
            assert (world.fails(), world.cooldown()) == (fails, want), (sequence, world.minute, error)
            assert world.tries(clip) == tries, (sequence, world.minute, error)

    run()
