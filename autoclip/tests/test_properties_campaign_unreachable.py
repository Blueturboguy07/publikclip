"""Property tests for the unreachable-page back-off, rules UB1 to UB6 (ROUND-SPEC.md, mathematical form). NEW and NOT
BUILT YET: they are expected to fail until the builder finishes it.

Written from the round spec and the public surface only, never from the implementation. The public seam is the one
documented at the top of tests/test_campaign_unreachable.py and tests/test_campaign_paused.py: `campaignstatus.read_public`
is the single function replaced (a scripted page reader that records every call), `loop.post_stage` is the posting pass,
`unreachable_recently` / `note_unreachable` / `record` are the public state functions.

Notation. For a campaign c, N(c) is its note time (none after a successful read), R = UNREACHABLE_RETRY_MINUTES = 15,
age(c, t) = t - N(c).

  UB4  recent(c, t)  <=>  N(c) exists and 0 <= t - N(c) < R minutes.  For t >= N(c) it is monotone: True up to N + R,
       False from N + R on, until a new note is written. A note from the future (t < N(c)) is not recent.
  UB1  while the page stays unreachable the posting pass reads c at pass time t iff no note exists or t - N(c) >= R.
       So two read attempts of c are always at least R minutes apart.
  UB2  the holds, the offers from other campaigns, the notices and the counters are identical with and without the note
       (the note disabled through `unreachable_recently`); only the number of read attempts differs, and without the note
       it is one per pass.
  UB3  recording a reading of c deletes N(c); it leaves every other campaign's note alone.
  UB5  notes are per campaign: a campaign with a recent note never suppresses the read of another campaign.
  UB6  a fresh stored reading (accepting, at most 60 minutes old) and a stored not accepting reading never trigger a
       read or a note.

Where the rule can be checked exhaustively on a small grid (minutes -30 to 45 around the boundary, seconds 895 to 905) it is
enumerated instead of sampled. All property tests are derandomized and each one counts what it really exercised, failing
when the generator never produced the situation (a rule that never suppresses, or always suppresses, cannot pass).

NOTE ON UB4. Read literally "False at t implies False at every later t" disagrees with "a record from the future counts as
not recent": at a time before the note the answer is False, and at the later time of the note it is True. The monotone
property is therefore stated for times at or after the note (see the report).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, settings, strategies as st

from loopkit import _patch_everywhere
from loopclock import active_clock
from selfimprovekit import needs_you_text
from test_campaign_paused import cs, need, log_records, as_utc
from test_properties_campaign_paused import NOW, SETTINGS, pworld

PREFIX = "cstatus-unreachable:"
RETRY = timedelta(minutes=15)
UNKNOWN_EVENT = "campaign status unknown, clips held"
FEW = dict(SETTINGS, max_examples=25)
A, B, C = "cr-ua", "cr-ub", "cr-uc"
ACC = "Accepting submissions"
PAUSED = "Paused by the brand since Dec 15"


def need_new() -> None:
    need()
    missing = [n for n in ("UNREACHABLE_RETRY_MINUTES", "unreachable_recently", "note_unreachable") if not hasattr(cs, n)]
    if missing:
        pytest.fail(f"campaignstatus lacks {missing}", pytrace=False)


def model_recent(note: datetime | None, t: datetime) -> bool:
    return note is not None and timedelta(0) <= t - note < RETRY


def kv_get(conn, key):
    from autoclip import db

    return db.kv_get(conn, key)


def kv_set(conn, key, value):
    from autoclip import db

    db.kv_set(conn, key, value)


def note_time(conn, cid: str) -> datetime | None:
    raw = kv_get(conn, PREFIX + cid)
    return None if raw is None else datetime.fromisoformat(raw)


def reading(accepting: bool, ts: datetime):
    return cs.Reading(accepting=accepting, reason=ACC if accepting else PAUSED, ts=ts)


# ================================================================================================================
# UB4 by enumeration: every minute from 30 before to 45 after the note, and every second around the boundary
# ================================================================================================================
def test_UB4_exhaustive_grid_recent_exactly_when_0_le_age_lt_15_minutes():
    need_new()
    with pworld() as ctx:
        cs.note_unreachable(ctx.conn, A, NOW)
        offsets = [timedelta(minutes=m) for m in range(-30, 46)] + [timedelta(seconds=s) for s in range(895, 906)] + \
                  [timedelta(seconds=-s) for s in (1, 2, 59, 61)] + [timedelta(microseconds=1), timedelta(minutes=15) - timedelta(microseconds=1)]
        trues = 0
        for off in offsets:
            got = cs.unreachable_recently(ctx.conn, A, NOW + off)
            want = timedelta(0) <= off < RETRY
            assert got is want, (off, got, want)
            trues += want
        assert 0 < trues < len(offsets)
        assert cs.unreachable_recently(ctx.conn, A, NOW + RETRY) is False, "exactly UNREACHABLE_RETRY_MINUTES is not recent"


def test_UB4_exhaustive_grid_the_note_time_does_not_matter_only_the_age():
    need_new()
    with pworld() as ctx:
        for shift in [timedelta(0), timedelta(hours=7), timedelta(days=-3), timedelta(days=400), timedelta(hours=23, minutes=55)]:
            note = NOW + shift
            cs.note_unreachable(ctx.conn, A, note)
            for m in range(-20, 31):
                t = note + timedelta(minutes=m)
                assert cs.unreachable_recently(ctx.conn, A, t) is (0 <= m < 15), (shift, m)


# ================================================================================================================
# UB4 over arbitrary sequences of notes, probes and records, against a model
# ================================================================================================================
PROBE_OFFSETS = st.one_of(st.integers(-1500, 3000), st.integers(895, 905), st.sampled_from([-1, 0, 1, 899, 900, 901, 14 * 60 + 59, 15 * 60, 15 * 60 + 1]))
OPS = st.lists(st.one_of(
    st.tuples(st.just("note"), st.sampled_from([A, B, C]), st.integers(0, 3600)),
    st.tuples(st.just("probe"), st.sampled_from([A, B, C]), PROBE_OFFSETS),
    st.tuples(st.just("probe"), st.sampled_from([A, B, C]), PROBE_OFFSETS),
    st.tuples(st.just("record"), st.sampled_from([A, B, C]), st.integers(0, 600)),
), min_size=1, max_size=24).map(lambda ops: [("note", A, 0), ("note", B, 5), ("note", C, 5)] + ops)
STATS_MODEL = {"probes": 0, "true": 0, "false_after_note": 0, "cleared": 0, "other_unaffected": 0}


def test_UB3_UB4_UB5_the_state_functions_equal_a_model_over_arbitrary_sequences():
    """One model per campaign: note(t) sets N=t (times move forward), record clears N, probe is recent iff 0 <= t-N < 15 min.
    Campaigns never leak into each other (UB5) and a record clears only its own campaign (UB3)."""
    need_new()
    with pworld() as ctx:
        @settings(**FEW)
        @given(ops=OPS)
        def prop(ops):
            for cid in (A, B, C):                                # a clean state per example
                ctx.conn.execute("DELETE FROM kv WHERE key=?", (PREFIX + cid,))
            ctx.conn.commit()
            model: dict[str, datetime | None] = {A: None, B: None, C: None}
            cursor = NOW
            for kind, cid, n in ops:
                if kind == "note":
                    cursor = cursor + timedelta(seconds=n)
                    cs.note_unreachable(ctx.conn, cid, cursor)
                    model[cid] = cursor
                elif kind == "record":
                    others = {k: v for k, v in model.items() if k != cid}
                    cs.record(ctx.conn, cid, reading(bool(n % 2), cursor + timedelta(seconds=n)))
                    STATS_MODEL["cleared"] += model[cid] is not None
                    model[cid] = None
                    for k, v in others.items():                  # UB3, UB5: nobody else's note moved
                        assert cs.unreachable_recently(ctx.conn, k, v if v is not None else cursor) is model_recent(v, v if v is not None else cursor)
                        STATS_MODEL["other_unaffected"] += v is not None
                else:
                    t = (model[cid] or cursor) + timedelta(seconds=n)
                    got = cs.unreachable_recently(ctx.conn, cid, t)
                    want = model_recent(model[cid], t)
                    assert got is want, (cid, kind, n, model[cid], t, got, want)
                    STATS_MODEL["probes"] += 1
                    STATS_MODEL["true"] += want
                    STATS_MODEL["false_after_note"] += (not want) and model[cid] is not None and t >= model[cid]
            for cid in (A, B, C):                                # the stored value is the model's note, never anything else
                stored = note_time(ctx.conn, cid)
                assert (stored is None) == (model[cid] is None), (cid, stored, model[cid])
                if stored is not None:
                    assert as_utc(stored) == model[cid]

        prop()
    assert STATS_MODEL["probes"] > 0 and STATS_MODEL["true"] > 0, STATS_MODEL
    assert STATS_MODEL["false_after_note"] > 0 and STATS_MODEL["cleared"] > 0 and STATS_MODEL["other_unaffected"] > 0, STATS_MODEL


STATS_MONO = {"true_run": 0, "false_run": 0}


def test_UB4_monotone_after_the_note_true_then_false_and_never_true_again():
    need_new()
    with pworld() as ctx:
        @settings(**FEW)
        @given(note_off=st.integers(-5000, 5000), probes=st.lists(st.integers(0, 3600), min_size=2, max_size=14))
        def prop(note_off, probes):
            note = NOW + timedelta(seconds=note_off)
            cs.note_unreachable(ctx.conn, A, note)
            answers = [cs.unreachable_recently(ctx.conn, A, note + timedelta(seconds=s)) for s in sorted(probes)]
            seen_false = False
            for ans in answers:
                if not ans:
                    seen_false = True
                assert not (seen_false and ans), (sorted(probes), answers)
            STATS_MONO["true_run"] += any(answers)
            STATS_MONO["false_run"] += not all(answers)

        prop()
    assert STATS_MONO["true_run"] > 0 and STATS_MONO["false_run"] > 0, STATS_MONO


def test_UB4_a_new_note_after_false_makes_it_true_again_and_only_then():
    need_new()
    with pworld() as ctx:
        cs.note_unreachable(ctx.conn, A, NOW)
        t_false = NOW + timedelta(minutes=40)
        assert cs.unreachable_recently(ctx.conn, A, t_false) is False
        cs.note_unreachable(ctx.conn, A, t_false)
        assert cs.unreachable_recently(ctx.conn, A, t_false + timedelta(minutes=14)) is True
        assert cs.unreachable_recently(ctx.conn, A, t_false + timedelta(minutes=15)) is False


def test_UB4_garbled_values_are_never_recent_and_never_raise():
    need_new()
    with pworld() as ctx:
        @settings(**FEW)
        @given(text=st.text(max_size=40))
        def prop(text):
            try:
                datetime.fromisoformat(text)
            except (ValueError, TypeError):
                pass
            else:
                return                                           # a real time: not garbled, the model tests cover it
            kv_set(ctx.conn, PREFIX + A, text)
            assert cs.unreachable_recently(ctx.conn, A, NOW) is False

        prop()


# ================================================================================================================
# the posting pass against a model: UB1 and UB2 over arbitrary pass times and reachable or unreachable outcomes
# ================================================================================================================
def set_clock(t: datetime) -> None:
    clock = active_clock()
    if clock is not None:
        clock.set(t)


def run_pass(ctx, i: int, t: datetime) -> dict:
    ctx.page.now = t
    set_clock(t)
    return ctx.stage("ig1" if i % 2 == 0 else "ig2", now=t)


def unknown_count(ctx) -> tuple[int, int]:
    notices = [ln for ln in needs_you_text(ctx.cfg).splitlines() if "status unknown" in ln.lower()]
    events = [r for r in log_records(ctx) if r.get("msg") == UNKNOWN_EVENT]
    return len(notices), len(events)


def clip_states(ctx) -> dict:
    return {c: ctx.clip_status(c) for cid in ctx.clips for c in ctx.clips[cid]}


STATS_UB1 = {"passes": 0, "suppressed": 0, "reads": 0, "reads_after_window": 0, "recoveries": 0, "suppressed_while_up": 0}


def test_UB1_the_page_is_read_iff_no_failed_read_in_the_last_15_minutes_and_a_returning_page_clears_the_note():
    need_new()

    @settings(**FEW)
    @given(gaps=st.lists(st.sampled_from([0, 1, 2, 5, 7, 10, 14, 15, 16, 20, 30, 40]), min_size=1, max_size=7),
           up_at=st.integers(0, 9))
    def prop(gaps, up_at):
        with pworld() as ctx:
            ctx.campaign(A, 80.0)
            for k in range(3):
                ctx.clip(A, 90.0 - k)
            t = NOW
            last_attempt: datetime | None = None
            attempts: list[datetime] = []
            for i, gap in enumerate(gaps):
                t = t + timedelta(minutes=gap)
                page_up = i >= up_at
                (ctx.page.accepting if page_up else ctx.page.down)(A)
                suppressed = model_recent(last_attempt, t)
                before = ctx.page.calls.count(A)
                out = run_pass(ctx, i, t)
                made = ctx.page.calls.count(A) - before
                assert made == (0 if suppressed else 1), (i, t, last_attempt, suppressed, made, gaps, up_at)
                STATS_UB1["passes"] += 1
                STATS_UB1["suppressed"] += suppressed
                STATS_UB1["suppressed_while_up"] += suppressed and page_up
                if made:
                    STATS_UB1["reads"] += 1
                    STATS_UB1["reads_after_window"] += last_attempt is not None and t - last_attempt >= RETRY
                    attempts.append(t)
                if made and page_up:                            # the page answered: reading stored, note gone, clip offered
                    STATS_UB1["recoveries"] += 1
                    assert note_time(ctx.conn, A) is None and cs.unreachable_recently(ctx.conn, A, t) is False
                    got = cs.latest(ctx.conn, A)
                    assert got is not None and got.accepting is True and as_utc(got.ts) == t
                    assert out["action"] == "post" and [c for _p, c in ctx.posted()] == [A], out
                    break
                # the page stayed unreachable, or the read was suppressed: held as a failed read is held
                assert out["action"] == "skip" and ctx.posted() == [], (i, out)
                assert set(clip_states(ctx).values()) == {"ready"}
                assert cs.latest(ctx.conn, A) is None
                notices, events = unknown_count(ctx)
                assert notices == 1 and events == i + 1, (i, notices, events)
                if made:                                        # a failed read of an up page cannot happen here
                    assert not page_up
                    last_attempt = t
                    assert as_utc(note_time(ctx.conn, A)) == t
            for x, y in zip(attempts, attempts[1:]):            # UB1: two attempts are always at least 15 minutes apart
                assert y - x >= RETRY, attempts

    prop()
    assert STATS_UB1["suppressed"] > 0, STATS_UB1
    assert STATS_UB1["reads_after_window"] > 0 and STATS_UB1["recoveries"] > 0, STATS_UB1
    assert STATS_UB1["suppressed_while_up"] > 0, "the generator never made the page come back inside a window"


def scenario_world(ctx, with_other: bool) -> None:
    """A is the best ranked campaign and unreachable. With `with_other`, B accepts and its clips are what gets offered
    instead (the first post is followed by the machine-wide post gap, so later passes end before any status check)."""
    ctx.campaign(A, 90.0)
    for k in range(3):
        ctx.clip(A, 95.0 - k)
    if with_other:
        ctx.campaign(B, 60.0)
        for k in range(3):
            ctx.clip(B, 80.0 - k)


def play(ctx, gaps) -> list[tuple]:
    """Run the passes of one example, A unreachable all the way, B accepting. Everything the owner or the bot could notice."""
    ctx.page.down(A)
    ctx.page.accepting(B)                                        # B exists in only some worlds
    trace = []
    t = NOW
    for i, gap in enumerate(gaps):
        t = t + timedelta(minutes=gap)
        out = run_pass(ctx, i, t)
        notices, events = unknown_count(ctx)
        trace.append((out["action"], str(out.get("clip")), str(out.get("reason")), tuple(sorted(clip_states(ctx).items())),
                      tuple(ctx.posted()), notices, events))
    return trace


STATS_UB2 = {"examples": 0, "suppressed_reads": 0, "offers": 0}


def test_UB2_holds_offers_notices_and_counters_are_identical_with_and_without_the_note_only_attempts_differ():
    need_new()

    @settings(**dict(FEW, max_examples=15))
    @given(gaps=st.lists(st.sampled_from([0, 1, 5, 10, 14, 15, 16, 30]), min_size=2, max_size=6), with_other=st.booleans())
    def prop(gaps, with_other):
        with pworld() as with_note:
            scenario_world(with_note, with_other)
            trace_a = play(with_note, gaps)
            reads_a = with_note.page.calls.count(A)
            readings_a = (cs.latest(with_note.conn, A), cs.latest(with_note.conn, B))
        with pworld() as no_note:
            original = cs.unreachable_recently
            with pytest.MonkeyPatch.context() as mp:
                fake = lambda *_a, **_k: False  # noqa: E731
                _patch_everywhere(mp, original, fake)
                mp.setattr(cs, "unreachable_recently", fake)
                scenario_world(no_note, with_other)
                trace_b = play(no_note, gaps)
                reads_b = no_note.page.calls.count(A)
                readings_b = (cs.latest(no_note.conn, A), cs.latest(no_note.conn, B))
        assert trace_a == trace_b, (gaps, trace_a, trace_b)
        assert readings_a[0] is None and readings_b[0] is None
        assert (readings_a[1] is None) == (readings_b[1] is None)
        assert 1 <= reads_a <= reads_b, "only the number of attempts differs, and the note never adds one"
        STATS_UB2["examples"] += 1
        STATS_UB2["suppressed_reads"] += reads_b - reads_a
        STATS_UB2["offers"] += any(row[4] for row in trace_a)

    prop()
    assert STATS_UB2["suppressed_reads"] > 0, "the generator never produced a suppressed read: the property was vacuous"
    assert STATS_UB2["offers"] > 0, "the other campaign was never offered a clip: the property was vacuous"


# ================================================================================================================
# UB5 over generated notes on one campaign beside a stale campaign that must still be read
# ================================================================================================================
STATS_UB5 = {"a_read": 0, "a_suppressed": 0, "b_read": 0, "b_fresh": 0}


def test_UB5_a_note_on_the_unreachable_campaign_never_changes_whether_the_other_campaign_is_read():
    need_new()

    @settings(**FEW)
    @given(note_ago=st.one_of(st.none(), st.integers(-20, 40)),                 # minutes before the pass; negative: from the future
           b_age=st.one_of(st.none(), st.integers(0, 400)))                     # minutes since B was last read; None: never
    def prop(note_ago, b_age):
        with pworld() as ctx:
            ctx.campaign(A, 90.0)
            ctx.campaign(B, 60.0)
            ctx.clip(A, 95.0)
            ctx.clip(B, 80.0)
            ctx.page.down(A)
            ctx.page.accepting(B)
            if b_age is not None:
                ctx.put(B, True, b_age)
            note = None if note_ago is None else NOW - timedelta(minutes=note_ago)
            if note is not None:
                cs.note_unreachable(ctx.conn, A, note)
            out = run_pass(ctx, 0, NOW)
            a_read = ctx.page.calls.count(A)
            b_read = ctx.page.calls.count(B)
            assert a_read == (0 if model_recent(note, NOW) else 1), (note_ago, ctx.page.calls)
            assert b_read == 1, (b_age, ctx.page.calls)  # LI1: live read always happens for selected campaign B
            assert out["action"] == "post" and [c for _p, c in ctx.posted()] == [B], out
            STATS_UB5["a_read"] += a_read
            STATS_UB5["a_suppressed"] += a_read == 0
            STATS_UB5["b_read"] += b_read
            STATS_UB5["b_fresh"] += (b_age is not None and b_age <= 60)  # LI1: tracks previously cached cases now live-read

    prop()
    assert all(v > 0 for v in STATS_UB5.values()), STATS_UB5


# ================================================================================================================
# UB6 over generated stored readings (unchanged behaviour)
# ================================================================================================================
STATS_UB6 = {"fresh": 0, "not_accepting": 0}


def test_UB6_a_fresh_or_not_accepting_stored_reading_never_triggers_a_read_or_a_note():
    need()

    @settings(**FEW)
    @given(kind=st.sampled_from(["fresh", "not_accepting"]), age=st.integers(0, 60), old_age=st.integers(61, 4000),
           page=st.sampled_from(["down", "accepting", "paused"]))
    def prop(kind, age, old_age, page):
        with pworld() as ctx:
            ctx.campaign(A, 80.0)
            ctx.clip(A, 90.0)
            if kind == "fresh":
                ctx.put(A, True, age)
            else:
                ctx.put(A, False, old_age)
            getattr(ctx.page, page)(A)
            out = run_pass(ctx, 0, NOW)
            if kind == "not_accepting":
                assert ctx.page.calls == [], "LI1: stored not_accepting reading holds without network read"  # LI1
                assert kv_get(ctx.conn, PREFIX + A) is None  # LI1
                assert out["action"] == "skip", out  # LI1
            else:
                assert ctx.page.calls == [A], "LI1: fresh accepting reading still requires a live read"  # LI1
                assert (out["action"] == "post") is (page == "accepting"), (page, out)  # LI1, LI2
                assert (kv_get(ctx.conn, PREFIX + A) is not None) is (page == "down"), (page, out)  # LI2
            STATS_UB6[kind] += 1

    prop()
    assert all(v > 0 for v in STATS_UB6.values()), STATS_UB6
