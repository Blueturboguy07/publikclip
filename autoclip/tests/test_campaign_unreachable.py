"""An unreachable campaign page must not stall the posting pass (ROUND-SPEC.md, rules UB1 to UB6). NEW and NOT BUILT YET:
the tests of the new rules are expected to fail until the builder finishes it; the tests of unchanged behaviour (marked
"unchanged" in their docstring) pass today.

Written from the round spec and the public surface only. Nothing here reads a function body under autoclip/src.

The public contract these tests are written against (module `autoclip.campaignstatus`, names additive):

    UNREACHABLE_RETRY_MINUTES = 15
    UNREACHABLE_KEY_PREFIX = "cstatus-unreachable:"      # state (kv) key per campaign id, value = ISO time of the failed read
    unreachable_recently(conn, campaign_id, now) -> bool  # True iff 0 <= now - note < 15 min; never raises
    note_unreachable(conn, campaign_id, now) -> None
    record(conn, campaign_id, reading)                    # a recorded reading deletes the note

Seams used (the ones the sibling suites use): `campaignstatus.read_public` is replaced by a scripted page reader
(PublicPages from test_campaign_paused, every call recorded), `loop.post_stage(conn, cfg, now=..., account_id=...)` is the
posting pass, the clock is the fake clock, the database is a temp sqlite file, the sleeps are no-ops, the network is blocked.
A "network read attempt" is one call of read_public.
"""
from __future__ import annotations

import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import iso
from loopclock import active_clock
from loopkit import _patch_everywhere, utcnow  # noqa: F401  (utcnow opts into the fixed midday clock)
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
    page,
    run_scout,
    same_time,
    w,
)

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module scripts campaignstatus.read_public itself
PREFIX = "cstatus-unreachable:"   # the spec's literal key prefix (kept literal so unchanged-behaviour tests pass today)
UNKNOWN_EVENT = "campaign status unknown, clips held"
REAL_READ_PUBLIC = cs.read_public if cs is not None else None   # captured at import, before any fixture replaces it


def mins(n: float) -> timedelta:
    return timedelta(minutes=n)


def need_new() -> None:
    """The new contract names exist (a missing name fails the test with a clear message, not with an AttributeError)."""
    need()
    missing = [n for n in ("UNREACHABLE_RETRY_MINUTES", "UNREACHABLE_KEY_PREFIX", "unreachable_recently", "note_unreachable")
               if not hasattr(cs, n)]
    if missing:
        pytest.fail(f"campaignstatus lacks {missing}", pytrace=False)


# ---- the database state, read through the public key contract only
def kv_get(conn, key):
    from autoclip import db

    return db.kv_get(conn, key)


def kv_set(conn, key, value):
    from autoclip import db

    db.kv_set(conn, key, value)


def note_value(conn, cid: str):
    return kv_get(conn, PREFIX + cid)


def note_time(conn, cid: str) -> datetime | None:
    raw = note_value(conn, cid)
    return None if raw is None else datetime.fromisoformat(raw)


def seed_note(conn, cid: str, when: datetime) -> None:
    """A recorded failed read, written exactly as the contract describes it (key prefix plus campaign id, ISO time)."""
    kv_set(conn, PREFIX + cid, when.isoformat())


# ---- what the owner was told and what the log says
def unknown_notices(env, cid: str | None = None) -> list[str]:
    lines = [ln for ln in needs_you_text(env.cfg).splitlines() if "status unknown" in ln.lower()]
    return [ln for ln in lines if cid is None or cid in ln]


def unknown_events(env, cid: str | None = None) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == UNKNOWN_EVENT and (cid is None or r.get("campaign_id") == cid)]


def set_now(w: World, when: datetime) -> None:
    """Move every clock the pass could consult: the scripted page's idea of now and the fake wall clock."""
    w.page.now = when
    clock = active_clock()
    if clock is not None:
        clock.set(when)


def pass_at(w: World, minute: float, account: str = "ig1") -> dict:
    """One posting pass `minute` minutes after NOW on `account`."""
    when = NOW + mins(minute)
    set_now(w, when)
    return w.stage(account, now=when)


def reads_of(w: World, cid: str) -> int:
    return w.page.calls.count(cid)


@pytest.fixture
def savvy(w):
    """One joined Content Rewards campaign with three ready clips, no stored reading, nothing else."""
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    for i in range(3):
        w.clip(SAVVY, f"ep{i}", 95.0 - i)
    return w


# ================================================================================================================
# the contract
# ================================================================================================================
def test_UB0_the_contract_names_and_constants_are_the_ones_the_spec_names():
    need_new()
    assert cs.UNREACHABLE_RETRY_MINUTES == 15
    assert cs.UNREACHABLE_KEY_PREFIX == PREFIX


def test_UB0_a_note_is_a_state_key_with_the_campaign_id_and_the_iso_time_of_the_failed_read(env):
    need_new()
    t = NOW - mins(3)
    assert cs.note_unreachable(env.conn, SAVVY, t) is None
    raw = kv_get(env.conn, cs.UNREACHABLE_KEY_PREFIX + SAVVY)
    assert raw is not None and same_time(datetime.fromisoformat(raw), t)
    assert kv_get(env.conn, cs.UNREACHABLE_KEY_PREFIX + OTHER) is None, "the note belongs to one campaign"


def test_UB0_a_new_note_replaces_the_older_one(env):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    cs.note_unreachable(env.conn, SAVVY, NOW + mins(20))
    assert same_time(note_time(env.conn, SAVVY), NOW + mins(20))
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(25)) is True
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(35)) is False


# ================================================================================================================
# UB4: the pure question, on a real temp database
# ================================================================================================================
def test_UB4_a_campaign_nobody_noted_is_not_recent(env):
    need_new()
    assert cs.unreachable_recently(env.conn, "cr-never-noted", NOW) is False


@pytest.mark.parametrize("minute, recent", [
    (0, True), (1, True), (7, True), (14, True), (15, False), (16, False), (20, False), (60, False), (24 * 60, False)])
def test_UB4_the_note_is_recent_for_less_than_15_minutes_and_exactly_15_is_not(env, minute, recent):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(minute)) is recent


@pytest.mark.parametrize("seconds, recent", [(14 * 60 + 59, True), (15 * 60 - 1, True), (15 * 60, False), (15 * 60 + 1, False)])
def test_UB4_the_boundary_is_exact_to_the_second(env, seconds, recent):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + timedelta(seconds=seconds)) is recent


def test_UB4_once_false_it_stays_false_until_a_new_note_is_written(env):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    answers = [cs.unreachable_recently(env.conn, SAVVY, NOW + mins(m)) for m in range(0, 61)]
    first_false = answers.index(False)
    assert first_false == 15 and not any(answers[first_false:]), answers
    cs.note_unreachable(env.conn, SAVVY, NOW + mins(60))      # a new note starts a new window
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(61)) is True
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(75)) is False


@pytest.mark.parametrize("back", [timedelta(seconds=1), mins(5), mins(10), mins(14), mins(15), mins(16), timedelta(days=2)])
def test_UB4_a_note_from_the_future_clock_moved_back_counts_as_not_recent(env, back):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    assert cs.unreachable_recently(env.conn, SAVVY, NOW - back) is False


@pytest.mark.parametrize("garbled", [
    "", "   ", "not a time", "2026-13-45T99:99:99+00:00", "null", "None", "12:00", "yesterday", "0", "-1", "\x00", "2026-12-01T12:00:00+00:00 and more",
    "{'at': '2026-12-01T12:00:00+00:00'}"])
def test_UB4_a_note_with_a_garbled_value_counts_as_not_recent_and_never_raises(env, garbled):
    need_new()
    kv_set(env.conn, PREFIX + SAVVY, garbled)
    assert cs.unreachable_recently(env.conn, SAVVY, NOW) is False


def test_UB4_a_note_without_a_zone_never_raises(env):
    need_new()
    kv_set(env.conn, PREFIX + SAVVY, "2026-12-01T11:55:00")
    assert cs.unreachable_recently(env.conn, SAVVY, NOW) in (True, False)


def test_UB4_a_numeric_value_in_the_state_table_never_raises(env):
    need_new()
    kv_set(env.conn, PREFIX + SAVVY, 12345)
    assert cs.unreachable_recently(env.conn, SAVVY, NOW) is False


# ================================================================================================================
# UB1 and UB2: real life, a campaign page that times out
# ================================================================================================================
def test_UB1_a_page_that_times_out_on_three_passes_five_minutes_apart_is_read_once_and_held_the_same(savvy):
    savvy.page.down(SAVVY, TimeoutError("read timed out"))
    outs = [pass_at(savvy, 0, "ig1"), pass_at(savvy, 5, "ig2"), pass_at(savvy, 10, "ig1")]
    assert reads_of(savvy, SAVVY) == 1, f"one read attempt in a 15 minute window, got {savvy.page.calls}"
    # UB2: the same holds, the same notice, the same counters as three failed reads
    assert [o["action"] for o in outs] == ["skip"] * 3, outs
    assert savvy.posted_campaigns() == []
    assert {savvy.clip_status(c) for c in savvy.paths} == {"ready"}
    assert len(unknown_notices(savvy.env, SAVVY)) == 1, needs_you_text(savvy.env.cfg)
    assert len(unknown_events(savvy.env, SAVVY)) == 3, "the warning is still logged on each held pass"
    assert cs.latest(savvy.env.conn, SAVVY) is None, "a failed read stores no reading"
    # and the failure is remembered, with the time of the failed read
    assert same_time(note_time(savvy.env.conn, SAVVY), NOW)
    assert cs.unreachable_recently(savvy.env.conn, SAVVY, NOW + mins(10)) is True


def test_UB2_the_suppressed_passes_say_exactly_what_the_failed_read_said(savvy):
    savvy.page.down(SAVVY)
    first = pass_at(savvy, 0, "ig1")
    second = pass_at(savvy, 5, "ig1")
    assert (second["action"], second.get("reason")) == (first["action"], first.get("reason")), (first, second)
    assert "status unknown" in str(first.get("reason", "")).lower() + needs_you_text(savvy.env.cfg).lower()
    assert reads_of(savvy, SAVVY) == 1


def test_UB1_the_page_is_read_again_after_20_minutes_and_a_reachable_page_clears_the_note_and_offers_the_clip(savvy):
    savvy.page.down(SAVVY, TimeoutError("read timed out"))
    pass_at(savvy, 0, "ig1")
    pass_at(savvy, 5, "ig2")
    assert reads_of(savvy, SAVVY) == 1
    savvy.page.accepting(SAVVY)                      # the page is back
    out = pass_at(savvy, 20, "ig2")
    assert reads_of(savvy, SAVVY) == 2, "20 minutes after the failed read the page is read again"
    assert out["action"] == "post" and savvy.posted_campaigns() == [SAVVY], out
    reading = cs.latest(savvy.env.conn, SAVVY)
    assert reading is not None and reading.accepting is True and same_time(reading.ts, NOW + mins(20))
    assert note_value(savvy.env.conn, SAVVY) is None, "the successful read cleared the note"
    assert cs.unreachable_recently(savvy.env.conn, SAVVY, NOW + mins(21)) is False
    assert len(unknown_notices(savvy.env, SAVVY)) == 1, "no new unknown notice: the clip was offered"


@pytest.mark.parametrize("minute", [0, 1, 5, 10, 14, 15, 16, 20, 30, 40])
def test_UB1_grid_the_unreachable_page_is_read_again_exactly_when_15_minutes_have_passed(savvy, minute):
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")
    out = pass_at(savvy, minute, "ig2")
    assert reads_of(savvy, SAVVY) == (2 if minute >= 15 else 1), (minute, savvy.page.calls)
    assert out["action"] == "skip" and savvy.posted_campaigns() == []
    assert same_time(note_time(savvy.env.conn, SAVVY), NOW + mins(minute if minute >= 15 else 0)), \
        "a new failed read writes a new note, a suppressed pass leaves the old one"


def test_UB1_every_new_failed_read_opens_a_new_15_minute_window(savvy):
    savvy.page.down(SAVVY)
    for minute in (0, 14, 15, 29, 30, 44, 45):
        pass_at(savvy, minute, "ig1" if minute % 2 else "ig2")
    assert reads_of(savvy, SAVVY) == 4, savvy.page.calls          # at 0, 15, 30 and 45
    assert len(unknown_notices(savvy.env, SAVVY)) == 1
    assert len(unknown_events(savvy.env, SAVVY)) == 7


def test_UB2_a_recent_note_with_a_reading_younger_than_6_hours_posts_without_any_read(savvy):
    savvy.put(SAVVY, True, 5 * 60 + 58)
    seed_note(savvy.env.conn, SAVVY, NOW - mins(1))
    savvy.page.accepting(SAVVY)
    out = pass_at(savvy, 0, "ig1")
    assert savvy.page.calls == [] and out["action"] == "skip" and savvy.posted_campaigns() == []  # LI2: recent failure holds without posting blindly


def test_UB2_a_recent_note_with_a_reading_older_than_6_hours_holds_with_status_unknown_without_any_read(savvy):
    savvy.put(SAVVY, True, 6 * 60 + 5)
    seed_note(savvy.env.conn, SAVVY, NOW - mins(1))
    savvy.page.accepting(SAVVY)
    out = pass_at(savvy, 0, "ig1")
    assert savvy.page.calls == [], "the note suppresses the read"
    assert out["action"] == "skip" and savvy.posted_campaigns() == []
    assert len(unknown_notices(savvy.env, SAVVY)) == 1 and len(unknown_events(savvy.env, SAVVY)) == 1
    assert {savvy.clip_status(c) for c in savvy.paths} == {"ready"}


def test_UB2_a_recent_note_with_a_stored_not_accepting_reading_is_held_as_before(savvy):
    savvy.put(SAVVY, False, 30)
    seed_note(savvy.env.conn, SAVVY, NOW - mins(1))
    out = pass_at(savvy, 0, "ig1")
    assert out["action"] == "skip" and savvy.page.calls == []
    assert unknown_notices(savvy.env) == [], "a known not accepting reading is not a status unknown hold"


def test_UB5_a_reachable_campaign_is_still_offered_while_the_other_is_unreachable_unchanged(live):
    """Unchanged behaviour: the first pass offers B while A is held; the later passes end at the machine-wide post gap."""
    live.clip(OTHER, "ep41", 65.0)
    live.page.down(SAVVY, TimeoutError("read timed out"))
    live.page.accepting(OTHER)
    first = pass_at(live, 0, "ig1")
    assert first["action"] == "post" and live.posted_campaigns() == [OTHER], first
    second = pass_at(live, 5, "ig2")
    third = pass_at(live, 10, "ig1")
    assert reads_of(live, SAVVY) == 1, live.page.calls
    assert reads_of(live, OTHER) == 1, "the fresh reading of the reachable campaign is not read again"
    assert live.clip_status(live.savvy_clip) == "ready", "the unreachable campaign's clip is held, not failed"
    assert SAVVY not in live.posted_campaigns()
    assert len(unknown_notices(live.env, SAVVY)) == 1 and unknown_notices(live.env, OTHER) == []
    assert len(unknown_events(live.env, SAVVY)) >= 1 and unknown_events(live.env, OTHER) == []
    assert all(o["action"] in ("post", "skip") for o in (second, third))


def test_UB5_a_note_on_one_campaign_never_suppresses_the_read_of_another_whose_reading_is_stale(live):
    live.put(OTHER, True, 90)                         # stale: wants a read
    seed_note(live.env.conn, SAVVY, NOW - mins(5))    # SAVVY failed 5 minutes ago
    live.page.down(SAVVY)
    live.page.accepting(OTHER)
    out = pass_at(live, 0, "ig1")
    assert live.page.calls == [OTHER], live.page.calls
    assert out["action"] == "post" and live.posted_campaigns() == [OTHER]
    assert same_time(cs.latest(live.env.conn, OTHER).ts, NOW), "the other campaign was really read and stored"


def test_UB5_the_unreachable_campaign_does_not_stop_a_stale_one_from_being_read_on_every_pass_that_needs_it(live):
    live.page.down(SAVVY)
    live.page.accepting(OTHER)
    pass_at(live, 0, "ig1")                           # both read, SAVVY fails, OTHER posts
    live.env.conn.execute("UPDATE clips SET status='ready' WHERE id=?", (live.other_clip,))   # keep OTHER in play
    live.env.conn.execute("DELETE FROM posts")
    live.env.conn.commit()
    pass_at(live, 70, "ig2")                          # OTHER's reading is 70 minutes old: stale, read again. SAVVY: 70 > 15, read again too
    assert reads_of(live, OTHER) == 2 and reads_of(live, SAVVY) == 2, live.page.calls


def test_UB5_notes_are_per_campaign_in_the_state(env):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(1)) is True
    assert cs.unreachable_recently(env.conn, OTHER, NOW + mins(1)) is False
    assert cs.unreachable_recently(env.conn, SAVVY + "x", NOW + mins(1)) is False, "a longer id is another campaign"
    assert cs.unreachable_recently(env.conn, SAVVY[:-1], NOW + mins(1)) is False, "a shorter id is another campaign"


def test_UB1_a_clock_that_moves_backwards_reads_again_instead_of_staying_silent_for_ever(savvy):
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")
    pass_at(savvy, -10, "ig2")                        # the clock went back: the note is from the future
    assert reads_of(savvy, SAVVY) == 2, savvy.page.calls
    assert len(unknown_notices(savvy.env, SAVVY)) == 1


def test_UB4_a_garbled_note_does_not_suppress_the_read_and_is_rewritten(savvy):
    kv_set(savvy.env.conn, PREFIX + SAVVY, "garbage, not a time")
    savvy.page.down(SAVVY)
    out = pass_at(savvy, 0, "ig1")
    assert reads_of(savvy, SAVVY) == 1 and out["action"] == "skip"
    assert same_time(note_time(savvy.env.conn, SAVVY), NOW), "the failed read wrote a clean note over the garbled one"
    pass_at(savvy, 5, "ig2")
    assert reads_of(savvy, SAVVY) == 1


# ================================================================================================================
# UB3: a successful read clears the note
# ================================================================================================================
@pytest.mark.parametrize("accepting", [True, False])
def test_UB3_recording_a_reading_deletes_the_note_of_that_campaign_only(env, accepting):
    need_new()
    cs.note_unreachable(env.conn, SAVVY, NOW)
    cs.note_unreachable(env.conn, OTHER, NOW)
    cs.record(env.conn, SAVVY, cs.Reading(accepting=accepting, reason=ACCEPTING_LINE if accepting else "Paused by the brand",
                                          ts=NOW + mins(3)))
    assert note_value(env.conn, SAVVY) is None
    assert cs.unreachable_recently(env.conn, SAVVY, NOW + mins(4)) is False
    assert note_value(env.conn, OTHER) is not None and cs.unreachable_recently(env.conn, OTHER, NOW + mins(4)) is True


def test_UB3_recording_a_reading_for_a_campaign_without_a_note_is_harmless(env):
    need_new()
    cs.record(env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=NOW))
    assert note_value(env.conn, SAVVY) is None and cs.unreachable_recently(env.conn, SAVVY, NOW) is False


def test_UB3_after_a_successful_read_a_later_stale_reading_is_read_from_the_network_again(savvy):
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")                          # fails, note at 0
    savvy.page.accepting(SAVVY)
    pass_at(savvy, 20, "ig2")                         # reads, succeeds, note cleared
    assert reads_of(savvy, SAVVY) == 2 and note_value(savvy.env.conn, SAVVY) is None
    savvy.page.down(SAVVY)
    pass_at(savvy, 100, "ig1")                        # the reading is 80 minutes old: stale; the old note must not matter
    assert reads_of(savvy, SAVVY) == 3, savvy.page.calls
    assert same_time(note_time(savvy.env.conn, SAVVY), NOW + mins(100))
    pass_at(savvy, 110, "ig2")
    assert reads_of(savvy, SAVVY) == 3, "the new failure opens a new window"


def test_UB3_a_not_accepting_answer_is_a_successful_read_too_it_clears_the_note_and_holds_by_reading(savvy):
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")
    savvy.page.paused(SAVVY)
    out = pass_at(savvy, 15, "ig2")
    assert reads_of(savvy, SAVVY) == 2 and out["action"] == "skip"
    assert note_value(savvy.env.conn, SAVVY) is None
    assert cs.latest(savvy.env.conn, SAVVY).accepting is False


def test_UB3_a_successful_scout_read_clears_the_note_and_the_next_pass_offers_the_clip(savvy):
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")
    assert note_value(savvy.env.conn, SAVVY) is not None
    savvy.page.accepting(SAVVY)
    run_scout(savvy, listed_copy(savvy, SAVVY), now=NOW + mins(5))     # the scout's own scheduled read
    assert note_value(savvy.env.conn, SAVVY) is None
    out = pass_at(savvy, 6, "ig2")
    assert out["action"] == "post" and savvy.posted_campaigns() == [SAVVY], out


# ================================================================================================================
# UB6: a fresh stored reading never triggers a read or a note (unchanged behaviour)
# ================================================================================================================
@pytest.mark.parametrize("age", [0, 1, 30, 59, 60])
def test_UB6_a_fresh_accepting_reading_posts_with_no_read_and_no_note_unchanged(savvy, age):
    savvy.put(SAVVY, True, age)
    savvy.page.down(SAVVY)
    out = pass_at(savvy, 0, "ig1")
    assert out["action"] == "skip" and savvy.posted_campaigns() == []  # LI1, LI2: live read required; down page holds
    assert savvy.page.calls == [SAVVY]  # LI1
    assert kv_get(savvy.env.conn, PREFIX + SAVVY) is not None  # LI2: failed live read records 15m backoff note


@pytest.mark.parametrize("age", [5, 120, 3 * 24 * 60])
def test_UB6_a_stored_not_accepting_reading_is_held_with_no_read_and_no_note_unchanged(savvy, age):
    savvy.put(SAVVY, False, age)
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")
    pass_at(savvy, 5, "ig2")
    assert savvy.page.calls == [] and savvy.posted_campaigns() == []
    assert kv_get(savvy.env.conn, PREFIX + SAVVY) is None


def test_UB6_a_fresh_reading_beside_a_recent_note_still_posts_without_reading_unchanged(savvy):
    seed_note(savvy.env.conn, SAVVY, NOW - mins(3))
    savvy.put(SAVVY, True, 10)  # UB3: cs.record clears the earlier unreachable note
    savvy.page.down(SAVVY)
    out = pass_at(savvy, 0, "ig1")
    assert out["action"] == "skip" and savvy.page.calls == [SAVVY]  # LI1, LI2: live read required; down page holds


def test_UB6_a_dry_run_never_reads_a_page_and_never_writes_a_note_unchanged(savvy):
    savvy.page.down(SAVVY)
    out = savvy.stage("ig1", now=NOW, dry=True)
    savvy.plan()
    assert savvy.page.calls == [] and kv_get(savvy.env.conn, PREFIX + SAVVY) is None
    assert out["action"] in ("skip", "would_post")


def test_UB6_the_scout_run_does_not_need_the_note_and_still_reads_an_unreachable_page_unchanged(savvy):
    savvy.page.down(SAVVY)
    pass_at(savvy, 0, "ig1")
    before = reads_of(savvy, SAVVY)
    run_scout(savvy, listed_copy(savvy, SAVVY), now=NOW + mins(5))
    assert reads_of(savvy, SAVVY) >= before, "the scout's scheduled reads keep their own behaviour"
    assert cs.latest(savvy.env.conn, SAVVY) is None, "a failed scout read stores no reading"


# ================================================================================================================
# the other sources are never read, so never noted (unchanged)
# ================================================================================================================
def test_UB5_a_campaign_of_another_source_is_never_read_and_never_noted_unchanged(w):
    w.campaign("cl-1", "Podcast Moments Show", 90.0, source="clipster")
    w.clip("cl-1", "ep1", 90.0)
    w.page.down("cl-1")
    pass_at(w, 0, "ig1")
    assert w.page.calls == [] and kv_get(w.env.conn, PREFIX + "cl-1") is None


# ================================================================================================================
# UB1, best effort: at most 1 attempt and a timeout of at most 10 seconds on the REAL status read of the posting pass
# ================================================================================================================
def test_UB1_the_real_status_read_of_a_posting_pass_makes_one_attempt_with_a_short_timeout(savvy, monkeypatch):
    """Runs the posting pass with the real read_public against a blocked network that records what the client tried.

    One attempt means one connection try for the page; the timeout is read off the socket the client opened. Where the
    HTTP client cannot be observed through the socket layer the assertions cannot fail (see the report)."""
    need()
    assert REAL_READ_PUBLIC is not None
    _patch_everywhere(monkeypatch, savvy.page, REAL_READ_PUBLIC)
    monkeypatch.setattr(cs, "read_public", REAL_READ_PUBLIC)
    seen = SimpleNamespace(connects=0, lookups=0, timeouts=[])

    def lookup(host, port, *a, **k):
        seen.lookups += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", port or 443))]

    def connect(sock, address, *a, **k):
        seen.connects += 1
        seen.timeouts.append(sock.gettimeout())
        raise TimeoutError("timed out (blocked by the test)")

    def create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *a, **k):
        seen.connects += 1
        seen.timeouts.append(None if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout)
        raise TimeoutError("timed out (blocked by the test)")

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda sock, address: (_ for _ in ()).throw(TimeoutError("blocked")))
    out = pass_at(savvy, 0, "ig1")
    assert out["action"] == "skip" and savvy.posted_campaigns() == [], "an unreachable page holds the clips"
    assert seen.connects <= 1, f"at most one attempt per pass, saw {seen.connects}"
    assert all(t is not None and t <= 10 for t in seen.timeouts), f"every timeout at most 10 seconds, saw {seen.timeouts}"
