"""Two additions to the property coverage of the paused-campaign rules (derandomized, no network, no sleeps).

(a) Ruling 4, join-time pause flag against an accepting reading. For a joined campaign with a join-time flag at time T
    and an accepting reading at time R:  held  <=>  R < T.  A tie (R = T) lifts the hold. Generated together:
    T, the gap R - T (ties, one second either side, minutes, hours), and the zone the reading's time is written in.
(b) classify, by enumeration and by generated strings: the data status counts as active only when it is exactly
    "active" ("Active", "ACTIVE", " active", "active " and every other spelling are not). Ruling 7.

Written from ROUND-SPEC.md and ROUND-BEHAVIOURS.md and the public names only. Nothing here reads a function body under
autoclip/src.
"""
from __future__ import annotations

import itertools
from datetime import timedelta, timezone

import pytest
from hypothesis import given, settings, strategies as st

from autoclip import db, loop
from loopkit import utcnow  # noqa: F401  (opts into the fixed midday clock)
from test_campaign_paused import cs, need
from test_properties_campaign_paused import NOW, SETTINGS, pworld

FLAG_TEXT = "Paused by the brand since Dec 15"
STATS = {"held": 0, "lifted": 0, "ties": 0}


@pytest.fixture(autouse=True)
def _seam():
    need()


# ================================================================================================================
# (a) hold  <=>  R < T
# ================================================================================================================
@settings(**SETTINGS)
@given(t_back=st.integers(0, 3 * 3600),
       gap=st.sampled_from([-6 * 3600, -3600, -61, -60, -2, -1, 0, 0, 1, 2, 60, 3600]),
       zone_h=st.sampled_from([0, 0, 2, -8, 14]))
def _hold_iff_reading_older_than_flag(t_back, gap, zone_h) -> None:
    flag_time = NOW - timedelta(seconds=t_back)
    reading_time = flag_time + timedelta(seconds=gap)
    if reading_time > NOW:
        reading_time = NOW
        gap = int((reading_time - flag_time).total_seconds())
    with pworld() as ctx:
        ctx.campaign("cr-t", 80.0)
        clip = ctx.clip("cr-t", 90.0)
        db.set_paused_flag(ctx.conn, "cr-t", FLAG_TEXT, flag_time)
        written = reading_time.astimezone(timezone(timedelta(hours=zone_h)))
        cs.record(ctx.conn, "cr-t", cs.Reading(accepting=True, reason="Accepting submissions", ts=written))
        camp = db.get_campaign(ctx.conn, "cr-t")
        text = loop.campaign_paused(ctx.conn, camp, NOW)
        held = reading_time < flag_time
        assert (text is not None) is held, (t_back, gap, zone_h, text)
        if held:
            assert text == FLAG_TEXT
        assert (clip in ctx.eligible("ig1")) is (not held), (t_back, gap, zone_h)
        STATS["held" if held else "lifted"] += 1
        STATS["ties"] += gap == 0


def test_hold_iff_the_accepting_reading_is_older_than_the_join_time_flag_a_tie_lifts_it():
    _hold_iff_reading_older_than_flag()
    assert STATS["held"] > 0 and STATS["lifted"] > 0, "the generator never produced both outcomes"
    assert STATS["ties"] > 0, "the generator never produced a tie between the flag time and the reading time"


# ================================================================================================================
# (b) classify: only the exact value "active" counts
# ================================================================================================================
DATA_ALPHABET = [None, "", " ", "active", "Active", "ACTIVE", " active", "active ", "\tactive", "active\n", "aCtive", "actIve",
                 "inactive", "activ", "actives", "active!", "paused", "completed", "closed", "draft", "pending"]
LINES = [None, "", " ", "\t\n", "Accepting", "accepting", "ACCEPTING", "AcCePtInG submissions", "  Accepting submissions  ",
         "\tAccepting until Dec 30\n", "Accepting " + "x" * 400, "Not accepting submissions", "not accepting",
         "Currently accepting", "Re-accepting", "Unaccepting", "Paused by the brand since Dec 15", "Out of budget",
         "Refunded", "Closed", "Completed", "Pending review", "Accept", "Not " + "accepting " * 60]


def expected_accepting(data_status, line) -> bool:
    return data_status == "active" and line is not None and line.strip().lower().startswith("accepting")


def test_classify_enumeration_with_the_exact_case_value_active_next_to_its_misspellings():
    accepted_data = set()
    for data_status, line in itertools.product(DATA_ALPHABET, LINES):
        expected = expected_accepting(data_status, line)
        got, reason = cs.classify(data_status, line)
        assert got is expected, (data_status, line)
        assert isinstance(reason, str) and len(reason) <= 200, (data_status, line, len(reason))
        if not expected:
            assert reason.strip(), (data_status, line)
        else:
            accepted_data.add(data_status)
    assert accepted_data == {"active"}, f"only the exact value counts as active, got {accepted_data}"


def test_classify_enumeration_with_case_variants_of_active_only():
    """The same rule without the whitespace padded spellings, so a case rule fault shows up on its own."""
    data = [None, "", "active", "Active", "ACTIVE", "aCtive", "actIve", "ActivE", "inactive", "paused"]
    accepted = {d for d, line in itertools.product(data, LINES) if cs.classify(d, line)[0]}
    assert accepted == {"active"}, accepted


@pytest.mark.parametrize("variant", ["Active", "ACTIVE", " active", "active ", "\tactive", "active\n", "aCtive", "actIve"])
def test_classify_a_misspelled_active_is_never_accepting_whatever_the_line_says(variant):
    for line in ("Accepting", "accepting submissions", "  ACCEPTING  "):
        got, reason = cs.classify(variant, line)
        assert got is False, (variant, line)
        assert reason.strip()
    assert cs.classify("active", "Accepting")[0] is True, "the exact value with the same line is accepting"


FRAGMENTS = ["Accepting", "accepting", "ACCEPTING", "Not ", "Currently ", "Re-", "un", " ", "\t", "\n", "x", "submissions",
             "Paused", "Closed", ""]


@st.composite
def lines(draw):
    if draw(st.integers(0, 9)) == 0:
        return None
    return "".join(draw(st.lists(st.sampled_from(FRAGMENTS), max_size=6)))


@settings(max_examples=200, deadline=None, derandomize=True)
@given(data_status=st.one_of(st.none(), st.sampled_from(DATA_ALPHABET), st.text(alphabet="activeACTIVE ", max_size=8)),
       line=lines())
def test_classify_property_accepting_iff_the_data_status_is_exactly_active_and_the_line_starts_with_accepting(data_status, line):
    got, reason = cs.classify(data_status, line)
    assert got is expected_accepting(data_status, line), (data_status, line)
    assert isinstance(reason, str) and len(reason) <= 200
    if not got:
        assert reason.strip()
