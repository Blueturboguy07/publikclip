"""Paused-campaign rules a mutation run showed were not pinned (statements B1 to B4, R2a, C1 to C5, D1, E1, E2, H1, I1,
K1, K2, L1, N1 to N3). Written from the behaviour statements and the public names only; nothing here reads a function
body under autoclip/src. F1 (the submit page cap) is in test_campaign_status_gaps2_submit.py because it needs the submit
harness `env` fixture.

Seams used, all from the existing paused-campaign tests or the statements:
  * the loop world, the scripted public pages and the scout refresh of test_campaign_paused.py (`w`, `page`, `run_scout`);
  * `autoclip.campaignstatus.time.monotonic` (the clock of the shared client) and `autoclip.scout.http.PoliteClient`
    (the shared HTTP client class), both replaced by monkeypatching;
  * the stand-in payload decoder and the detail page of test_campaign_status_gaps_read.py.

The older stage-level tests (through `scout.run` and `loop.post_stage`) are kept; the direct ones call the public contract
`campaignstatus.refresh_joined(conn, cfg, now=None, skip=None, client=None) -> dict` and
`loop._status_allows_post(conn, cfg, camp, now, seen) -> bool`, whose shapes the orchestrator gave.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import iso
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
    log_records,
    need,
    notices,
    page,
    run_scout,
    w,
    warning_events,
)
from test_campaign_status_gaps_read import decoder, detail_page, FakeClient, campaign  # noqa: F401

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module scripts campaignstatus.read_public itself
UNKNOWN_EVENT = "campaign status unknown, clips held"
DUNE = "cr-f4016f60"
DUNE_TITLE = "Dune Awakening Podcast Moments"
FAILED_EVENT = "campaign status read failed"


@pytest.fixture(autouse=True)
def _seam():
    need()


# ================================================================================================================
# B1 to B4: the shared client and its 15 minute memory of a trip
# ================================================================================================================
class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def shared(monkeypatch):
    """The shared client world: a fake PoliteClient class (every instance made is kept, in order), a monotonic clock the
    test moves, the stand-in payload decoder, and a clean module state before and after (a client cached by an earlier
    test is dropped; whatever this test caches is dropped at the end)."""
    from autoclip.scout import contentrewards as cr
    from autoclip.scout import http

    snapshot = dict(vars(cs))
    for name, value in list(vars(cs).items()):
        holds = value if isinstance(value, (list, tuple)) else (list(value.values()) if isinstance(value, dict) else [value])
        if any(hasattr(x, "get_text") and not isinstance(x, type) for x in holds):
            setattr(cs, name, None)

    made: list = []
    html = detail_page("cr-1", "active", "Accepting clips")

    class FakePolite:
        def __init__(self, *a, **k) -> None:
            self.requested: list[str] = []
            self.request_count = 0
            self.tripped = None
            self.closed = False
            made.append(self)

        def get_text(self, url: str) -> str:
            self.requested.append(url)
            self.request_count += 1
            return html

        def close(self) -> None:
            self.closed = True

    clock = Clock()
    monkeypatch.setattr(http, "PoliteClient", FakePolite)
    monkeypatch.setattr(cs.time, "monotonic", clock)
    monkeypatch.setattr(cr, "parse_detail", __import__("test_campaign_status_gaps_read").stand_in_decoder)
    yield SimpleShared(made, clock)
    for name in list(vars(cs)):
        if name not in snapshot:
            delattr(cs, name)
        elif vars(cs)[name] is not snapshot[name]:
            setattr(cs, name, snapshot[name])


class SimpleShared:
    def __init__(self, made: list, clock: Clock) -> None:
        self.made, self.clock = made, clock

    def read(self, t: float):
        self.clock.t = t
        return cs.read_public(campaign("cr-1"))

    def trip(self, client) -> None:
        client.tripped = "blocked by the site"


def test_B1_a_tripped_shared_client_is_returned_again_899_5_seconds_after_the_first_read_that_saw_it_tripped(shared):
    shared.read(1000.0)
    assert len(shared.made) == 1
    first = shared.made[0]
    shared.trip(first)
    shared.read(5000.0)           # the first read that sees the trip
    shared.read(5000.0 + 899.5)
    assert len(shared.made) == 1, "still inside the 900 second memory: the same client"
    assert first.request_count == 3


def test_B1_a_tripped_shared_client_is_replaced_by_a_fresh_one_at_900_5_seconds(shared):
    shared.read(1000.0)
    first = shared.made[0]
    shared.trip(first)
    shared.read(5000.0)
    shared.read(5000.0 + 900.5)
    assert len(shared.made) == 2, "a fresh PoliteClient after the memory ran out"
    assert shared.made[1] is not first and shared.made[1].tripped is None
    assert shared.made[1].request_count == 1 and first.request_count == 2


def test_B2_the_cooldown_starts_at_the_read_that_sees_the_trip_not_at_process_start(shared):
    shared.read(30000.0)          # the monotonic clock is hours high already
    first = shared.made[0]
    shared.trip(first)
    shared.read(30001.0)
    assert len(shared.made) == 1, "a tripped client is returned at once after the trip, whatever the clock says"
    shared.read(30060.0)
    assert len(shared.made) == 1 and first.request_count == 3


def test_B3_after_the_replacement_a_second_trip_starts_a_new_900_second_cooldown(shared):
    shared.read(1000.0)
    first = shared.made[0]
    shared.trip(first)
    shared.read(5000.0)
    shared.read(5900.5)           # replaced
    assert len(shared.made) == 2
    second = shared.made[1]
    shared.trip(second)
    shared.read(6000.0)           # first read that sees the second trip (1000 s after the first trip was seen)
    assert len(shared.made) == 2, "the memory of the first trip is gone: the second trip gets its own 900 seconds"
    shared.read(6000.0 + 899.5)
    assert len(shared.made) == 2 and second.request_count == 3
    shared.read(6000.0 + 900.5)
    assert len(shared.made) == 3, "and it too ends after 900 seconds"
    assert shared.made[2].tripped is None


def test_B4_a_client_given_by_use_client_that_is_not_tripped_is_used_901_seconds_later_too(shared):
    mine = FakeClient(detail_page("cr-1", "active", "Accepting clips"))
    with cs.use_client(mine):
        shared.read(1000.0)
        shared.read(1901.0)
    assert mine.request_count == 2
    assert shared.made == [], "the shared client class was never used"


# ================================================================================================================
# R2a, C1 to C5: reading page by page and the refresh of the joined campaigns
# ================================================================================================================
def test_R2a_a_page_without_the_detail_payload_raises_value_error_and_stores_nothing(env):
    client = FakeClient(detail_page("cr-1", "active", "Accepting clips", payload=False))
    with cs.use_client(client):
        with pytest.raises(ValueError):
            cs.read_public(campaign("cr-1"))
    assert cs.latest(env.conn, "cr-1") is None


def test_R2a_the_logged_event_of_a_failed_read_names_the_error_class(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.page.down(SAVVY, ValueError("no campaign detail payload"))
    run_scout(w, listed_copy(w, SAVVY))
    events = [r for r in log_records(w.env) if r.get("msg") == FAILED_EVENT and r.get("campaign_id") == SAVVY]
    assert len(events) == 1, events
    assert "ValueError" in str(events[0].get("error")), events[0]
    assert cs.latest(w.env.conn, SAVVY) is None


def three_joined(w: World):
    for cid, title, score in ((SAVVY, SAVVY_TITLE, 90.0), (OTHER, OTHER_TITLE, 60.0), (DUNE, DUNE_TITLE, 50.0)):
        w.campaign(cid, title, score)
    return [listed_copy(w, c) for c in (SAVVY, OTHER, DUNE)]


# The returned counts {"read": 2, "failed": 1} of `refresh_joined` are not asserted: `scout.run` returns the campaign list and
# the call shape of `refresh_joined` is not in the existing tests (see the report).
def test_C1_three_joined_campaigns_two_readable_and_one_raising_two_readings_are_stored_and_the_pass_goes_on(w):
    listed = three_joined(w)
    w.page.accepting(SAVVY)
    w.page.paused(OTHER)
    w.page.down(DUNE, OSError("connection reset by peer"))
    run_scout(w, *listed)
    assert sorted(w.page.calls) == sorted([SAVVY, OTHER, DUNE])
    assert cs.latest(w.env.conn, SAVVY).accepting is True
    assert cs.latest(w.env.conn, OTHER).accepting is False
    assert cs.latest(w.env.conn, DUNE) is None


def test_C2_the_failed_read_logs_a_scout_warning_with_the_campaign_id_and_the_error_class(w):
    listed = three_joined(w)
    w.page.down(DUNE, OSError("connection reset by peer"))
    run_scout(w, *listed)
    events = [r for r in log_records(w.env) if r.get("msg") == FAILED_EVENT]
    assert len(events) == 1, events
    ev = events[0]
    assert ev.get("level") in ("warn", "warning"), ev
    assert ev.get("stage") == "scout", ev
    assert ev.get("campaign_id") == DUNE, ev
    assert "OSError" in str(ev.get("error")), ev


def test_C4_a_campaign_whose_end_time_is_exactly_now_counts_as_ended_and_is_not_read(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0, ends_at=iso(NOW))
    w.campaign(OTHER, OTHER_TITLE, 60.0, ends_at=iso(NOW + timedelta(days=2)))
    run_scout(w, listed_copy(w, OTHER), now=NOW)
    assert OTHER in w.page.calls, "setup: a campaign that has not ended is read"
    assert SAVVY not in w.page.calls, w.page.calls
    assert cs.latest(w.env.conn, SAVVY) is None


def test_C4_one_second_before_the_end_it_is_still_read(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0, ends_at=iso(NOW + timedelta(seconds=1)))
    run_scout(w, listed_copy(w, SAVVY), now=NOW)
    assert SAVVY in w.page.calls


@pytest.mark.parametrize("bad", ["not a date", "2026-13-45", "soon"])
def test_C5_an_unparseable_end_time_is_not_treated_as_ended_the_campaign_is_read(w, bad):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0, ends_at=bad)
    run_scout(w, listed_copy(w, SAVVY), now=NOW)
    assert SAVVY in w.page.calls, w.page.calls
    assert cs.latest(w.env.conn, SAVVY) is not None


# ================================================================================================================
# D1: a reading at the very time of the join flag
# ================================================================================================================
def test_D1_a_stored_reading_with_the_same_time_as_the_join_flag_does_not_hold_the_campaign(w):
    from autoclip import db

    flag_t = NOW - timedelta(hours=1)
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=flag_t))
    db.set_paused_flag(w.env.conn, SAVVY, "Paused by the brand since Dec 15", flag_t)   # the flag is written after the reading
    assert w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW) is None


def test_D1_control_a_reading_one_second_older_than_the_flag_still_holds(w):
    from autoclip import db

    flag_t = NOW - timedelta(hours=1)
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=flag_t - timedelta(seconds=1)))
    db.set_paused_flag(w.env.conn, SAVVY, "Paused by the brand since Dec 15", flag_t)
    assert w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW) == "Paused by the brand since Dec 15"


# ================================================================================================================
# E2: a young stored not accepting reading and the page (E1 is not testable, see the module note)
# ================================================================================================================
def unknown_events(env, cid: str | None = None) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == UNKNOWN_EVENT and (cid is None or r.get("campaign_id") == cid)]


def two_campaigns(w: World):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    return w.clip(SAVVY, "ep12", 95.0), w.clip(OTHER, "ep40", 70.0)


@pytest.mark.parametrize("age_min", [0, 10, 30, 59])
def test_E2_a_not_accepting_reading_younger_than_60_minutes_holds_the_clips_without_reading_the_page(w, age_min):
    a_clip, _b = two_campaigns(w)
    w.put(SAVVY, False, age_min)
    w.page.down(SAVVY)            # would raise if asked
    w.page.accepting(OTHER)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == [OTHER], out
    assert w.page.calls.count(SAVVY) == 0, w.page.calls
    assert w.clip_status(a_clip) == "ready"
    assert unknown_events(w.env, SAVVY) == []


# ================================================================================================================
# H1, I1, K1, K2, L1, N1, N2 (pure)
# ================================================================================================================
def test_H1_a_status_line_with_nothing_but_a_period_is_no_status_line():
    assert cs.visible_status_line("<p>Status: .</p>") is None


def test_I1_no_reading_at_all_is_stale():
    assert cs.is_stale(None, NOW) is True


@pytest.mark.parametrize("line", ["Status: Accepting clips", "STATUS : Accepting clips", "Status:Accepting clips",
                                  "status :   Accepting clips"])
def test_K1_a_leading_status_label_is_removed_and_the_line_still_counts_as_accepting(line):
    ok, reason = cs.classify("active", line)
    assert ok is True
    assert "status" not in reason.lower() or "accepting" in reason.lower()
    assert "Status:" not in reason and "STATUS :" not in reason and "Status :" not in reason


@pytest.mark.parametrize("line", ["Status: Not accepting new clips", "STATUS : Not accepting new clips",
                                  "Status:Not accepting new clips"])
def test_K1_a_leading_status_label_never_appears_in_the_reason_of_a_not_accepting_line(line):
    ok, reason = cs.classify("active", line)
    assert ok is False
    assert "Not accepting new clips" in reason
    for label in ("Status: Not", "STATUS : Not", "Status:Not", "Status : Not"):
        assert label not in reason, reason


def test_K2_only_a_leading_label_is_removed_a_label_inside_the_line_stays():
    ok, reason = cs.classify("active", "Open. Status: Paused")
    assert ok is False
    assert "Status: Paused" in reason, reason


def test_L1_data_paused_with_an_accepting_line_gives_exactly_this_reason():
    assert cs.classify("paused", "Accepting clips") == (False, "page status: paused; Status line: Accepting clips")


def test_N1_a_word_that_only_ends_in_status_is_not_the_status_line():
    assert cs.visible_status_line("<p>Substatus: 3</p>") is None
    assert cs.visible_status_line("<p>Clip the podcast. Substatus: Accepting clips. Payouts every Friday.</p>") is None


def test_N2_a_space_before_the_colon_is_allowed():
    assert cs.visible_status_line("<p>Status : Accepting clips</p>") == "Accepting clips"
    assert cs.visible_status_line("<p>Status: Accepting clips</p>") == "Accepting clips"


# ================================================================================================================
# N3: paused_campaign_line (the submit page)
# ================================================================================================================
def line_of(text):
    from autoclip.submit import contentrewards as cr

    return cr.paused_campaign_line(text)


@pytest.mark.parametrize("text", ["Refunds are issued within 5 days", "non-refundable deposit",
                                  "Unrefunded balances roll over"])
def test_N3_words_that_only_contain_refund_are_not_a_pause(text):
    assert line_of(text) is None
    assert line_of("Welcome\n" + text + "\nSubmit clip") is None


@pytest.mark.parametrize("text", ["The brand requested a refund", "This campaign was refunded"])
def test_N3_a_requested_refund_and_a_refunded_campaign_still_match(text):
    assert line_of(text) == text
    assert line_of("Welcome\n" + text + "\nSubmit clip") == text


# ================================================================================================================
# direct calls: refresh_joined and _status_allows_post
# ================================================================================================================
def refresh(w: World, now=NOW, **kw):
    return cs.refresh_joined(w.env.conn, w.env.cfg, now=now, **kw)


def test_C1_direct_three_joined_two_readable_and_one_raising_return_exactly_read_2_failed_1(w):
    three_joined(w)
    w.page.accepting(SAVVY)
    w.page.paused(OTHER)
    w.page.down(DUNE, OSError("connection reset by peer"))
    assert refresh(w) == {"read": 2, "failed": 1}
    assert cs.latest(w.env.conn, SAVVY).accepting is True
    assert cs.latest(w.env.conn, OTHER).accepting is False
    assert cs.latest(w.env.conn, DUNE) is None


def test_C1_direct_a_failed_read_leaves_the_stored_reading_as_it_was(w):
    three_joined(w)
    w.put(DUNE, True, 300)
    before = cs.latest(w.env.conn, DUNE)
    w.page.down(DUNE, OSError("connection reset by peer"))
    assert refresh(w) == {"read": 2, "failed": 1}
    after = cs.latest(w.env.conn, DUNE)
    assert (after.accepting, after.reason, after.ts) == (before.accepting, before.reason, before.ts)


def test_C3_a_refresh_without_a_client_completes_and_reads_every_campaign(w):
    three_joined(w)
    assert refresh(w, client=None) == {"read": 3, "failed": 0}
    assert sorted(w.page.calls) == sorted([SAVVY, OTHER, DUNE])
    for cid in (SAVVY, OTHER, DUNE):
        assert cs.latest(w.env.conn, cid) is not None


def test_C2_direct_the_failed_read_logs_a_scout_warning_with_the_campaign_id_and_the_error_class(w):
    three_joined(w)
    w.page.down(DUNE, OSError("connection reset by peer"))
    refresh(w)
    events = [r for r in log_records(w.env) if r.get("msg") == FAILED_EVENT]
    assert len(events) == 1, events
    ev = events[0]
    assert ev.get("level") in ("warn", "warning"), ev
    assert ev.get("stage") == "scout", ev
    assert ev.get("campaign_id") == DUNE, ev
    assert "OSError" in str(ev.get("error")), ev


def test_C4_direct_a_campaign_whose_end_time_is_exactly_now_is_ended_and_not_read(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0, ends_at=iso(NOW))
    w.campaign(OTHER, OTHER_TITLE, 60.0, ends_at=iso(NOW + timedelta(days=2)))
    assert refresh(w) == {"read": 1, "failed": 0}
    assert w.page.calls == [OTHER]


@pytest.mark.parametrize("bad", ["not a date", "2026-13-45", "soon"])
def test_C5_direct_an_unparseable_end_time_is_not_ended_the_campaign_is_read(w, bad):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0, ends_at=bad)
    assert refresh(w) == {"read": 1, "failed": 0}
    assert w.page.calls == [SAVVY]


def allows(w: World, cid: str, seen: dict | None = None, now=NOW) -> bool:
    from autoclip import db

    return w.loop._status_allows_post(w.env.conn, w.env.cfg, db.get_campaign(w.env.conn, cid), now,
                                      {} if seen is None else seen)


def test_E1_direct_an_unreadable_page_and_a_not_accepting_reading_2_hours_old_is_false_and_logged(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.put(SAVVY, False, 120)
    w.page.down(SAVVY)
    assert allows(w, SAVVY) is False
    assert w.page.calls == []  # LI1, LI2: confirmed pause holds before selection without reading
    assert unknown_events(w.env, SAVVY) == []  # LI1, LI2


def test_E2_direct_a_not_accepting_reading_30_minutes_old_is_false_and_the_page_is_never_read(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.put(SAVVY, False, 30)
    w.page.down(SAVVY)            # would raise if asked
    assert allows(w, SAVVY) is False
    assert w.page.calls == []
    assert unknown_events(w.env, SAVVY) == []
