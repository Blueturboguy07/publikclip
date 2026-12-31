"""Owner notice for a "status unknown" hold (ROUND-SPEC.md ruling 8, invariant PZ8n). NEW and NOT BUILT YET: these tests
are expected to fail until the builder finishes it.

Ruling 8 in plain words. When the post stage holds a clip of a Content Rewards campaign c because its status is
unknown (the public page is unreadable and there is no accepting reading younger than 6 hours), the owner gets exactly
one notice for c through the same channel as the new-pause notice (logs/needs-you.md). The notice text contains the
campaign id and the words "status unknown". No further status-unknown notice is sent for c until a reading of c has
been recorded by a successful read (accepting or not); after that, a new unknown hold of c sends one notice again.
The warning event "campaign status unknown, clips held" stays as it is (logged on each held pass).

PZ8n: over any sequence of passes, notices_unknown(c) = the number of maximal runs of unknown-held passes of c that are
separated by a successful read of c.

Written from ROUND-SPEC.md and the public names only. Nothing here reads a function body under autoclip/src.
"""
from __future__ import annotations

import dataclasses
from datetime import timedelta
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from loopkit import utcnow  # noqa: F401  (opts into the fixed midday clock)
from selfimprovekit import needs_you_text
from test_campaign_paused import (  # noqa: F401  (fixtures and helpers re-exported on purpose)
    ACCEPTING_LINE,
    NOW,
    OTHER,
    OTHER_TITLE,
    SAVVY,
    SAVVY_TITLE,
    World,
    cs,
    env,
    listed_copy,
    live,
    log_records,
    need,
    notices,
    page,
    run_scout,
    w,
    warning_events,
)
from test_campaign_status_gaps_post import other_sources_submit  # noqa: F401
from test_properties_campaign_paused import SETTINGS, pworld

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module scripts campaignstatus.read_public itself
UNKNOWN_EVENT = "campaign status unknown, clips held"
STEP = timedelta(hours=7)   # longer than the 6 hour stale limit: an accepting reading is always stale at the next step


@pytest.fixture(autouse=True)
def _seam():
    need()


# ---- what the owner was told
def unknown_notices(env, cid: str | None = None) -> list[str]:
    lines = [ln for ln in needs_you_text(env.cfg).splitlines() if "status unknown" in ln.lower()]
    return [ln for ln in lines if cid is None or cid in ln]


def unknown_events(env, cid: str | None = None) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == UNKNOWN_EVENT and (cid is None or r.get("campaign_id") == cid)]


def at(n: int):
    return NOW + n * STEP


def unknown_pass(w: World, cid: str, n: int) -> dict:
    """One post pass at step n with the public page of `cid` unreadable."""
    w.page.now = at(n)
    w.page.down(cid)
    return w.stage("ig1", now=at(n))


def read_pass(w: World, cid: str, n: int, accepting: bool) -> None:
    """One successful read of `cid` at step n, made by the scout refresh (the one place a held campaign is re-read)."""
    (w.page.accepting if accepting else w.page.paused)(cid)
    run_scout(w, *[listed_copy(w, c) for c in (SAVVY, OTHER) if c in w.campaigns_seeded], now=at(n))


@pytest.fixture
def one(w):
    """One joined Content Rewards campaign with three ready clips and no reading."""
    w.campaigns_seeded = [SAVVY]
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    for i in range(3):
        w.clip(SAVVY, f"ep{i}", 95.0 - i)
    return w


# ================================================================================================================
# the notice
# ================================================================================================================
def test_ruling8_the_first_unknown_hold_sends_one_notice_with_the_campaign_id_and_the_words(one):
    out = unknown_pass(one, SAVVY, 0)
    assert one.posted_campaigns() == [] and out["action"] == "skip"
    got = unknown_notices(one.env)
    assert len(got) == 1, needs_you_text(one.env.cfg)
    assert SAVVY in got[0] and "status unknown" in got[0].lower()


def test_ruling8_no_reading_and_a_reading_older_than_6_hours_both_send_the_notice(w):
    w.campaigns_seeded = [SAVVY, OTHER]
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(SAVVY, "a", 95.0)
    w.clip(OTHER, "b", 70.0)
    w.put(OTHER, True, 7 * 60)
    w.page.down(SAVVY)
    w.page.down(OTHER)
    w.stage("ig1")
    assert len(unknown_notices(w.env, SAVVY)) == 1 and len(unknown_notices(w.env, OTHER)) == 1


def test_ruling8_more_passes_with_the_page_still_unreadable_send_no_more_notices(one):
    for n in range(5):
        unknown_pass(one, SAVVY, n)
    assert len(unknown_notices(one.env)) == 1, needs_you_text(one.env.cfg)


def test_ruling8_the_warning_event_stays_and_is_logged_on_each_held_pass(one):
    for n in range(4):
        unknown_pass(one, SAVVY, n)
    events = unknown_events(one.env, SAVVY)
    assert len(events) == 4, events
    assert {e.get("reason") for e in events} == {"status unknown"}
    assert len(unknown_notices(one.env)) == 1


def test_ruling8_a_second_campaign_gets_its_own_notice(w):
    w.campaigns_seeded = [SAVVY, OTHER]
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(SAVVY, "a", 95.0)
    w.clip(OTHER, "b", 70.0)
    w.clip(OTHER, "b2", 65.0)
    w.page.down(SAVVY)
    w.page.accepting(OTHER)
    w.stage("ig1", now=NOW)
    assert len(unknown_notices(w.env, SAVVY)) == 1 and unknown_notices(w.env, OTHER) == []
    w.put(OTHER, True, 7 * 60)          # now the other one is unknown too, later
    w.page.down(OTHER)
    w.env.conn.execute("UPDATE clips SET status='posted' WHERE campaign_id=?", (SAVVY,))
    w.env.conn.commit()
    w.stage("ig2", now=NOW + STEP)
    assert len(unknown_notices(w.env, SAVVY)) == 1, "the first campaign is not told again"
    assert len(unknown_notices(w.env, OTHER)) == 1


def test_ruling8_a_successful_accepting_read_then_a_new_unknown_hold_sends_a_second_notice(one):
    unknown_pass(one, SAVVY, 0)
    assert len(unknown_notices(one.env)) == 1
    read_pass(one, SAVVY, 1, accepting=True)
    assert len(unknown_notices(one.env)) == 1, "a good read sends no unknown notice"
    unknown_pass(one, SAVVY, 2)           # the reading is 7 hours old: unknown again
    assert len(unknown_notices(one.env)) == 2, needs_you_text(one.env.cfg)


def test_ruling8_a_successful_not_accepting_read_also_ends_the_run(one):
    unknown_pass(one, SAVVY, 0)
    read_pass(one, SAVVY, 1, accepting=False)
    read_pass(one, SAVVY, 2, accepting=True)
    unknown_pass(one, SAVVY, 3)
    assert len(unknown_notices(one.env)) == 2, needs_you_text(one.env.cfg)


def test_ruling8_a_pass_held_for_a_pause_is_not_an_unknown_hold(one):
    read_pass(one, SAVVY, 0, accepting=False)
    one.page.down(SAVVY)
    one.stage("ig1", now=at(1))
    assert unknown_notices(one.env) == [], "the clips are held because of the reading, the status is known"
    assert len(notices(one.env)) == 1, "the pause notice is the one from the pause"


def test_ruling8_an_unreadable_page_with_an_accepting_reading_under_6_hours_posts_and_sends_nothing(one):
    one.put(SAVVY, True, 5 * 60 + 59)
    one.page.down(SAVVY)
    out = one.stage("ig1")
    assert out["action"] == "skip" and one.posted_campaigns() == []  # LI2: unknown intake never posts blindly
    assert len(unknown_notices(one.env, SAVVY)) == 1 and len(unknown_events(one.env, SAVVY)) == 1  # LI2


def test_ruling8_the_unknown_notice_is_a_different_notice_from_the_new_pause_notice(w):
    w.campaigns_seeded = [SAVVY, OTHER]
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(SAVVY, "a", 95.0)
    w.clip(OTHER, "b", 70.0)
    w.page.down(SAVVY)
    w.page.paused(OTHER)
    w.stage("ig1")
    assert len(unknown_notices(w.env, SAVVY)) == 1
    assert len(warning_events(w.env, OTHER)) == 1, "the pause keeps its own warning and notice"
    assert unknown_notices(w.env, OTHER) == []


@pytest.mark.parametrize("source", ["whop", "clipster", "vyro"])
def test_ruling8_another_source_never_sends_a_status_unknown_notice(w, other_sources_submit, source):
    w.campaign("cl-1", "Podcast Moments Show", 90.0, source=source)
    w.clip("cl-1", "ep1", 90.0)
    w.page.down("cl-1")
    w.stage("ig1")
    assert unknown_notices(w.env) == [] and w.page.calls == []


def test_ruling8_a_dry_run_and_the_plan_send_no_notice(one):
    one.page.down(SAVVY)
    one.stage("ig1", dry=True)
    one.plan()
    assert unknown_notices(one.env) == [] and one.page.calls == []
    one.stage("ig1")
    assert len(unknown_notices(one.env)) == 1, "the real pass still sends it"


# ================================================================================================================
# PZ8n over generated sequences of passes
# ================================================================================================================
STATS = {"notices": 0, "multi_run": 0, "with_reads": 0, "held_after_pause": 0}


def expected_notices(ops: list[str]) -> tuple[int, int]:
    """(notices, unknown held passes) by the rule: one per maximal run of unknown held passes between successful reads."""
    notices_n, held, open_run, last_read = 0, 0, False, None
    for op in ops:
        if op == "U":
            if last_read == "N":
                continue               # held because the last reading says not accepting: the status is known
            held += 1
            if not open_run:
                notices_n += 1
                open_run = True
        else:
            last_read, open_run = op, False
    return notices_n, held


@settings(**SETTINGS)
@given(ops=st.lists(st.sampled_from(["U", "U", "A", "N"]), min_size=1, max_size=9))
def _pz8n(ops) -> None:
    from autoclip import scout

    with pworld() as ctx:
        cid = "cr-u"
        ctx.campaign(cid, 80.0)
        for k in range(3):
            ctx.clip(cid, 90.0 - k)
        want_notices, want_held = expected_notices(ops)
        for i, op in enumerate(ops):
            t = NOW + i * STEP
            ctx.page.now = t
            ctx.clock.set(t)
            if op == "U":
                ctx.page.down(cid)
                ctx.stage("ig1", now=t)
            else:
                (ctx.page.accepting if op == "A" else ctx.page.paused)(cid)
                client = SimpleNamespace(request_count=0, close=lambda: None, tripped=None)
                from autoclip import db

                listing = [db.get_campaign(ctx.conn, cid)]
                src = SimpleNamespace(name="contentrewards", fetch=lambda _c, items=listing: [dataclasses.replace(c) for c in items])
                scout.run(ctx.conn, ctx.cfg, adapters=[src], client=client, now=t)
        got = [ln for ln in needs_you_text(ctx.cfg).splitlines() if "status unknown" in ln.lower()]
        assert len(got) == want_notices, (ops, want_notices, got)
        assert all(cid in ln for ln in got), got
        events = [r for r in log_records(ctx) if r.get("msg") == UNKNOWN_EVENT]
        assert len(events) == want_held, ("the event is logged on each held pass", ops, want_held, len(events))
        assert ctx.posted() == [], "nothing is ever posted in this world"
        STATS["notices"] += want_notices
        STATS["multi_run"] += want_notices >= 2
        STATS["with_reads"] += any(o != "U" for o in ops) and want_notices >= 1
        STATS["held_after_pause"] += any(a == "N" and b == "U" for a, b in zip(ops, ops[1:]))


def test_PZ8n_one_notice_per_run_of_unknown_held_passes_between_successful_reads():
    need()
    _pz8n()
    assert STATS["notices"] > 0, "the generator never produced an unknown hold: the property was vacuous"
    assert STATS["multi_run"] > 0, "the generator never produced two separate runs"
    assert STATS["with_reads"] > 0 and STATS["held_after_pause"] > 0, STATS
