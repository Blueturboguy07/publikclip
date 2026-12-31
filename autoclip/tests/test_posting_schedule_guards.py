"""Posting schedule: the guards around the warm-ups (rules PS4 to PS9, the rulings of 2026-12-22, docs/INVARIANTS.md section PS).

Written from the rules. The source of the warm-up lane, the posting parts of the loop and the Studio upload was not read.
The worlds, the fake Studio and the fake render engine are those of schedulekit.py and test_posting_schedule_recovery.py.

Nine groups, each with plain examples and at least one test over generated input:
  1. copyright text         published means that Studio's text was clean
  2. one bad thing          a bad list entry or a fault of one account stops no account
  3. the paid post first    no warm-up starts while a paid post waits inside its 30 minutes for the submission
  4. a long upload          nothing becomes public outside active hours, during a pause or after a stop
  5. campaign clips         a clip of a campaign is never a warm-up, also when both come from the same file
  6. stock                  counts what can go out on the day it is needed
  7. slow checks            the waits count from the end of the attempt
  8. listed twice           one moment for two accounts is exactly one post
  9. a restart after a claim the stop stays
"""
from __future__ import annotations

import json
import tempfile
from collections import Counter
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, seed, strategies as st

from loopkit import _patch_everywhere
from schedulekit import A, account, day, video_url
from test_posting_schedule_ps4_ps9 import NO_WARMUP, SEED, StudioPage, props, stock
from test_posting_schedule_recovery import (C, CHECKING, CLAIM, CLEAN, STRIKE, Channel, Maker, aired,  # noqa: F401
                                            assert_the_channel_is_in_order, assert_told_and_stopped, dies, listed, made,
                                            pass_once, ready_count, restart, run_days, world)

W, P = "warmup", "paid"
V = video_url("guardvideo")


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


@pytest.fixture
def studio_world(marketplace_page, public):
    """Opens worlds with the real post() on the fake Studio, for tests that need several."""
    marketplace_page("Submitted")

    def open_world(tmp, accounts=None):
        return world(Path(tmp), accounts, real_post=True)

    return open_world


class Uploads:
    """Every upload to Studio, with its start and end. `slow[clip]` runs while Studio still checks the video, `at_click[clip]`
    right before the Publish click. Both may move the clock or change the world, once. A mistake in them fails the test:
    the bot would take it for a failed upload."""

    def __init__(self, bot) -> None:
        from autoclip.post import youtube

        self.bot, self.slow, self.at_click, self.seen = bot, {}, {}, []
        inner = youtube.upload_short

        def once(hooks, clip) -> None:
            try:
                hooks.pop(clip, lambda: None)()
            except Exception as e:  # noqa: BLE001
                pytest.fail(f"the test could not change the world during the upload: {e!r}")

        def upload_short(ctx, page, *, video, mark_unknown, **k):
            clip = Path(video).stem
            entry = SimpleNamespace(clip=clip, start=bot.now, end=None)
            self.seen.append(entry)

            def click():
                once(self.at_click, clip)
                mark_unknown()

            try:
                once(self.slow, clip)
                return inner(ctx, page, video=video, mark_unknown=click, **k)
            finally:
                entry.end = bot.now

        bot.mp.setattr(youtube, "upload_short", upload_short)


def on_air(ch, account_id: str = A) -> list[str]:
    return [v.clip for v in ch.live if ch.account_of(v.clip) == account_id]


def play_until(bot, until, step: int = 5, done=lambda: False) -> None:
    while bot.now < until and not done():
        pass_once(bot)
        bot.clock.advance(minutes(step))


def every_step(steps, story) -> None:
    """Dies before each of `steps` in turn. Names every step after which the story goes wrong, not only the first."""
    wrong = {}
    for left in steps:
        try:
            story(left)
        except AssertionError as e:
            wrong[left] = str(e).splitlines()[0]
    assert not wrong, f"{len(wrong)} of {len(steps)} restarts go wrong:\n" + "\n".join(map(str, wrong.items()))


# ================================================================================================ 1. copyright text
NOT_CLEAN = ["Copyright claim found", "Copyright claims found", "Claimed by a music label", "Content claimed by a partner",
             "1 claim detected", "Video blocked in 12 countries", "Blocked worldwide", "Copyrighted content found",
             "Copyright-protected content detected", "Match found in your video", "Match detected"]
NO_STRIKE = ["No strike", "No strikes", "No copyright strike", "This is no strike on your channel"]


def waits_for_clean_checks(text: str) -> str:
    """What the wait before the Publish click makes of Studio's text: "clean" when it lets the upload go on."""
    from autoclip.post import youtube

    ticks = iter(range(0, 10**6, 60))
    try:
        youtube.wait_clean_checks(StudioPage(text), None, limit_seconds=600, clock=lambda: next(ticks), sleep=lambda _s: None)
    except Exception:  # noqa: BLE001  how it says no is not the point here
        return "held back"
    return "clean"


@pytest.mark.parametrize("text", [CLEAN, CLEAN.rstrip("."), CLEAN.upper(), "Checks complete. Copyright: No issues found.",
                                  "Checks complete.\nCopyright\nNo issues found"])
def test_1_plain_no_issues_found_is_clean(text):
    assert waits_for_clean_checks(text) == "clean"


@pytest.mark.parametrize("more", ["", ". No strike.", " (no strike)", ", no copyright strike"])
@pytest.mark.parametrize("notice", NOT_CLEAN)
def test_1_a_notice_is_never_clean_also_when_it_adds_no_strike(notice, more):
    assert waits_for_clean_checks(f"Checks complete. {notice}{more}") == "held back"


@pytest.mark.parametrize("text", [
    "Checks complete.\nCopyright\nNo issues found\nCommunity guidelines\nStrike",
    "Checks complete. Copyright: No issues found. Community guidelines: 1 strike.",
    "Checks complete. Community guidelines strike. Copyright: No issues found.",
    "Copyright: No issues found. Your channel has a community guidelines strike.",
])
def test_1_a_clean_copyright_line_beside_a_community_guidelines_strike_is_not_clean(text):
    assert waits_for_clean_checks(text) == "held back"


@seed(SEED)
@props(400)
@given(notice=st.sampled_from(NOT_CLEAN), around=st.lists(st.sampled_from([
    *NO_STRIKE, "No issues found", "Community guidelines: No issues found", "Your video is not affected"]), max_size=3),
    where=st.integers(0, 3), glue=st.sampled_from([". ", "\n", ", ", " - ", " "]),
    case=st.sampled_from([str, str.upper, str.lower]), checks=st.booleans())
def test_1_property_no_words_around_a_notice_make_it_clean(notice, around, where, glue, case, checks):
    parts = [*around[:where], notice, *around[where:]]
    assert waits_for_clean_checks(case(("Checks complete. " if checks else "") + glue.join(parts))) == "held back"


@pytest.mark.parametrize("line", ["Checks complete. Copyright claim found. No strike.",
                                  "Checks complete. Copyright: video blocked in 12 countries, no strike."])
def test_1_a_claim_that_adds_no_strike_stops_the_warmups_and_only_those(aired, line):
    """A claim or block stops the warm-ups of the account. It says itself that it is no strike, so paid posts go on (PS6)."""
    bot, ch = aired
    first = bot.add_warmup()
    stock(bot, warmups=5, paid=4)
    ch.next[first] = [line] * 100
    bot.go(day(4))
    run_days(bot, 2)
    assert ch.days(A) == {4: "P", 5: "P"} and ch.tried.count(first) == 1
    assert_told_and_stopped(bot)


@seed(SEED)
@props(14)
@given(notice=st.none() | st.sampled_from(NOT_CLEAN), more=st.sampled_from(["", *NO_STRIKE, "No issues found"]))
def test_1_property_published_means_the_text_was_clean(studio_world, notice, more):
    """The whole way, from the due slot to the channel: on air exactly when no notice was in the text."""
    line = "Checks complete. " + ". ".join(x for x in ([notice, more] if notice else ["No issues found"]) if x)
    with tempfile.TemporaryDirectory() as tmp, studio_world(tmp) as bot:
        ch = Channel(bot)
        only = bot.add_warmup()
        ch.next[only] = [line] * 100
        bot.go(day(1), "12:00")
        play_until(bot, bot.when(day(1), "21:10"), step=20)
        assert ch.tried, "the warm-up was due"
        assert on_air(ch) == ([] if notice else [only]), line


# ================================================================================================ 2. one bad thing stops no account
BAD_ACCOUNTS = {"a number": 7, "true": True, "text": A, "nested": [[A]], "nested beside a good one": [A, [C]],
                "a mapping": {A: C}}
E3 = "yt_clips5"


def bad_entry(**over) -> dict:
    return {"person": "Joe Rogan", "accounts": [A], "url": video_url("badentry"), "start": 100, "end": 130,
            "permission_url": "https://example.com/clipping-policy", "why": "a famous moment", "title": "An entry with a slip",
            "permission_quote": "You may cut clips from our videos and post them on your own channel.", **over}


def put_first(bot, entry) -> None:
    bot.items.insert(0, entry)
    bot._write_list()


@pytest.mark.parametrize("value", BAD_ACCOUNTS.values(), ids=BAD_ACCOUNTS)
def test_2_an_entry_with_bad_accounts_is_skipped_and_reported_and_stops_nobody(tmp_path, value, capsys):
    from autoclip import cli

    with world(tmp_path, [account(), account(C)]) as bot:
        stock(bot, warmups=2)
        stock(bot, warmups=2, account_id=C)
        put_first(bot, bad_entry(accounts=value))
        items, skipped = bot.warmup.load_items(bot.cfg, bot.now)
        assert len(items) == 4 and "account" in " ".join(skipped).lower(), "the entry is skipped, and the list says why"
        capsys.readouterr()
        assert cli.main(["warmups", "--json"]) in (0, None)
        assert len(json.loads(capsys.readouterr().out)["skipped"]) == 1, "the owner sees it"
        bot.play_day(day(1))
        assert bot.kinds(A) == bot.kinds(C) == [W, W]


def test_2_the_lane_makes_the_good_items_beside_a_bad_entry(made):
    bot, maker = made
    for who in (A, A, C):
        listed(bot, (who,))
    good = {i["url"][-11:] for i in bot.items}
    for value in BAD_ACCOUNTS.values():
        put_first(bot, bad_entry(accounts=value))
    assert maker.keep_trying(hours=12, want=2) == 2 and maker.keep_trying(hours=12, account_id=C) == 1
    assert set(maker.asked) == good


ODD = st.none() | st.booleans() | st.integers(-5, 10**12) | st.text(max_size=8) | st.just(A)
ODD_VALUES = st.recursive(ODD, lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner, max_size=2),
                          max_leaves=5)


@seed(SEED)
@props(45)
@given(field=st.sampled_from(["accounts", "accounts", "person", "url", "start", "end", "title", "why", "permission_url",
                              "permission_quote", "post_by", "skip", "the whole entry"]), value=ODD_VALUES)
def test_2_property_no_value_in_one_entry_stops_any_account(field, value):
    """Whatever stands in one field, or in place of the entry: the other entries are read and both accounts post their two."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [account(), account(C)]) as bot:
        stock(bot, warmups=2)
        stock(bot, warmups=2, account_id=C)
        good = {i["url"] for i in bot.items}
        put_first(bot, value if field == "the whole entry" else bad_entry(**{field: value}))
        items, skipped = bot.warmup.load_items(bot.cfg, bot.now)
        assert good <= {i.url for i in items}
        # a flat list of numbers is not ruled on: YAML reads an account called 7 as a number
        if field == "accounts" and (not isinstance(value, list) or any(isinstance(v, (list, dict)) for v in value)):
            assert len(items) == 4 and len(skipped) == 1, f"accounts: {value!r} was not skipped and reported"
        bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
        bot.play_day(day(1), step=20)
        assert bot.kinds(A) == bot.kinds(C) == [W, W]


def waiting_of(bot, who: str) -> list[str]:
    return [r[0] for r in bot.conn.execute("SELECT clip_id FROM warmups WHERE account_id=?", (who,))]


def lane_raises(bot, who: str) -> None:
    """Something unforeseen inside the lane, for this one account: the check of a waiting clip against the account breaks."""
    real = bot.warmup.account_problem
    bot.broke = 0

    def account_problem(*a, **k):
        if any(getattr(x, "id", None) == who for x in (*a, *k.values())):
            bot.broke += 1
            raise RuntimeError(f"kaputt while looking at the warm-ups of {who}")
        return real(*a, **k)

    _patch_everywhere(bot.mp, real, account_problem)


def spoil(bot, table: str, column: str, value, who: str) -> None:
    key = "clip_id" if table == "warmups" else "id"
    for cid in waiting_of(bot, who):
        bot.conn.execute(f"UPDATE {table} SET {column}=? WHERE {key}=?", (value, cid))
    bot.conn.commit()


FAULTS = {"the lane raises": lane_raises,
          "a damaged moment": lambda bot, who: spoil(bot, "warmups", "moment_json", "{broken", who),
          "a moment of another shape": lambda bot, who: spoil(bot, "warmups", "moment_json", '[7, "x", null]', who),
          "a damaged clip": lambda bot, who: spoil(bot, "clips", "json", "{broken", who),
          "a source that is no link": lambda bot, who: spoil(bot, "warmups", "source_url", "http://[broken", who)}


def post_all_day(bot, n: int, step: int = 10) -> None:
    """The bot posts through day n. The post plan is not asked for: it has a test of its own."""
    bot.go(day(n))
    while bot.now < bot.when(day(n + 1)):
        bot.tick()
        bot.clock.advance(minutes(step))


@pytest.mark.parametrize("fault", FAULTS)
def test_2_the_post_plan_still_speaks_for_every_account(tmp_path, fault):
    """PS6: the reason for an empty slot is in the post plan, also when the warm-ups of one account are damaged."""
    with world(tmp_path, [account(), account(C)]) as bot:
        stock(bot, warmups=1)
        FAULTS[fault](bot, A)
        bot.go(day(1), "12:00")
        rows = {r["account"]: r["reason"] for r in bot.loop.plan_posts(bot.conn, bot.cfg, bot.now)}
        assert set(rows) == {A, C} and NO_WARMUP.search(rows[C].lower()), rows


@pytest.mark.parametrize("fault", FAULTS)
def test_2_a_fault_in_one_accounts_warmups_stops_neither_the_others_nor_its_paid_posts(tmp_path, fault):
    with world(tmp_path, [account(), account(C)]) as bot:
        stock(bot, warmups=3)
        stock(bot, warmups=3, account_id=C)
        stock(bot, paid=6)
        FAULTS[fault](bot, A)
        for n in (3, 4):
            post_all_day(bot, n)
        # PSR13: with several accounts only the number of each kind per day is promised, not their order
        assert [sorted(bot.kinds(C, day(n))) for n in (3, 4)] == [[W, W], [P, W]], "the other account"
        assert P in bot.kinds(A, day(4)), "its own paid posts"


def test_2_a_fault_in_one_accounts_warmups_is_reported(tmp_path):
    with world(tmp_path, [account(), account(C)]) as bot:
        stock(bot, warmups=2, account_id=C)
        stock(bot, warmups=1)
        lane_raises(bot, A)
        post_all_day(bot, 1)
        assert bot.broke, "the fault was never met"
        logs = "\n".join(f.read_text(errors="replace") for f in (bot.home / "logs").rglob("*") if f.is_file())
        assert "kaputt" in logs


def test_2_a_damaged_record_of_a_posted_warmup_stops_no_other_account(tmp_path):
    """The other accounts compare their moments with it (PS7)."""
    with world(tmp_path, [account(), account(C)]) as bot:
        bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "00:30"))
        spoil(bot, "warmups", "moment_json", "{broken", A)
        stock(bot, warmups=2, account_id=C)
        bot.play_day(day(1))
        assert bot.kinds(C) == [W, W]


@pytest.mark.parametrize("fault", ["the look at its video fails", "no link on record", "a link of another shape"])
def test_2_a_fault_at_one_accounts_video_does_not_hide_a_block_on_another(tmp_path, fault):
    with world(tmp_path, [account(), account(C)]) as bot:
        stock(bot, warmups=2)
        stock(bot, warmups=2, account_id=C)
        bot.play_day(day(1))
        mine, theirs = bot.posts(A), bot.posts(C)
        assert len(mine) == len(theirs) == 2
        if fault == "the look at its video fails":
            handle, ids = bot.youtube.handle, [p["url"][-11:] for p in mine]

            def broken(transport, request):
                if any(i in str(request.url) for i in ids):
                    raise RuntimeError("kaputt")
                return handle(transport, request)

            bot.youtube.handle = broken
        else:
            url = None if fault.startswith("no") else "http://[broken"
            bot.conn.execute("UPDATE posts SET post_url=?, post_id=NULL WHERE account_id=?", (url, A))
            bot.conn.commit()
        bot.youtube.state[theirs[0]["url"][-11:]] = "blocked"
        bot.go(day(2), "02:00")
        bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now)
        assert bot.warmup.stopped(bot.conn, C) and bot.warmup.stopped(bot.conn, A) is None


@seed(SEED)
@props(18)
@given(faults=st.dictionaries(st.sampled_from([A, C, E3]), st.sampled_from(sorted(FAULTS)), min_size=1, max_size=2),
       n=st.sampled_from([1, 4]))
def test_2_property_every_account_without_a_fault_has_its_full_day(faults, n):
    everyone = [A, C, E3]
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [account(a) for a in everyone]) as bot:
        for a in everyone:
            stock(bot, warmups=2, account_id=a)
        stock(bot, paid=9)
        for who, fault in faults.items():
            FAULTS[fault](bot, who)
        post_all_day(bot, n, step=20)
        for a in everyone:
            if a not in faults:
                assert sorted(bot.kinds(a)) == ([W, W] if n == 1 else [P, W]), f"{a} beside {faults}"  # PSR13: counts
            elif n == 4:
                assert P in bot.kinds(a), f"the paid post of {a}, {faults}"


# ================================================================================================ 3. the paid post first
LATER = account(C, schedule_start=day(-10).isoformat())  # further on in its schedule: paid posts only


def paid_post(bot, when, campaign: str = "cr-1") -> int:
    return bot.already_posted(bot.add_paid(campaign), C, when)


def submitted(bot, post_id: int, campaign: str = "cr-1") -> None:
    bot.conn.execute("INSERT INTO submissions(id, post_id, campaign_id, status, submitted_at) VALUES (?,?,?,?,?)",
                     (f"sub-{post_id}", post_id, campaign, "submitted", bot.now.isoformat()))
    bot.conn.commit()


def first_upload(bot, until: str = "15:00"):
    """Try every minute from now on. When the first warm-up of A started, or None."""
    while bot.now < bot.when(day(1), until):
        bot.tick(account_id=A)
        if bot.upload.calls:
            return bot.now
        bot.clock.advance(minutes(1))
    return None


@pytest.fixture
def due_at_noon(tmp_path):
    """The bot starts at noon of day 1, when a warm-up of A is due at once."""
    with world(tmp_path, [account(), LATER]) as bot:
        stock(bot, warmups=2)
        bot.go(day(1), "12:00")
        yield bot


def test_3_control_without_a_paid_post_the_warmup_starts_at_once(due_at_noon):
    assert first_upload(due_at_noon) == due_at_noon.when(day(1), "12:00")


def test_3_no_warmup_starts_while_a_paid_post_waits_for_its_submission(due_at_noon):
    bot = due_at_noon
    paid_post(bot, bot.now)
    started = first_upload(bot)
    assert started is not None and bot.when(day(1), "12:30") <= started <= bot.when(day(1), "12:32")


def test_3_the_warmup_starts_as_soon_as_the_paid_post_is_submitted(due_at_noon):
    bot = due_at_noon
    post = paid_post(bot, bot.now)
    assert first_upload(bot, "12:10") is None
    submitted(bot, post)
    started = first_upload(bot)
    assert started is not None and started < bot.when(day(1), "12:30"), "the 30 minutes are for a post that waits"


def test_3_one_submitted_post_does_not_answer_for_another(due_at_noon):
    bot = due_at_noon
    submitted(bot, paid_post(bot, bot.now - minutes(20)))
    paid_post(bot, bot.now - minutes(5))
    started = first_upload(bot)
    assert started is not None and started >= bot.when(day(1), "12:25")


def test_3_a_campaign_without_a_deadline_does_not_hold_warmups_for_ever(due_at_noon):
    """Clipster takes a link at any time. Outside the 30 minutes its unsubmitted post holds nothing back."""
    bot = due_at_noon
    bot.campaign("clip-1", source="clipster", url="https://www.clipster.example/c/1")
    paid_post(bot, bot.now - minutes(45), "clip-1")
    assert first_upload(bot) == bot.when(day(1), "12:00")


@seed(SEED)
@props(40)
@given(earlier=st.lists(st.tuples(st.integers(0, 90).filter(lambda m: m != 30), st.booleans()), max_size=4))
def test_3_property_a_warmup_starts_when_the_last_paid_post_stopped_waiting(earlier):
    """Paid posts `m` minutes ago, submitted or not. A warm-up due now starts when the 30 minutes of the last waiting one are
    over, and not much later (two accounts never post in the same minute, so a fresh post may cost some minutes more)."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [account(), LATER]) as bot:
        stock(bot, warmups=1)
        bot.go(day(1), "12:00")
        for m, sent in earlier:
            post = paid_post(bot, bot.now - minutes(m))
            if sent:
                submitted(bot, post)
        noon, free = bot.now, max([30 - m for m, sent in earlier if m < 30 and not sent], default=0)
        started = first_upload(bot)
        assert started is not None and minutes(free) <= started - noon <= minutes(free + 30), f"free after {free} minutes"


# ================================================================================================ 4. a long upload
def pause(bot) -> None:
    (bot.home / "PAUSE").write_text("paused by the test\n")


def from_outside(bot, change) -> None:
    """The owner or another part of the bot writes to the database while the upload is open, on a connection of its own."""
    with closing(bot.db.connect(bot.cfg)) as conn:
        change(conn)


def account_stop(bot, kind: str = "action_block") -> None:
    from_outside(bot, lambda conn: bot.db.record_event(conn, A, kind, "seen by the test", ts=bot.now))


BEGINS = {"active hours end": lambda bot, ch: bot.go(day(1), "21:01"),
          "the night comes": lambda bot, ch: bot.go(day(2), "03:00"),
          "the owner pauses the bot": lambda bot, ch: pause(bot),
          "the account is blocked": lambda bot, ch: account_stop(bot),
          "the account is signed out": lambda bot, ch: account_stop(bot, "login_required"),
          "the owner stops the warm-ups": lambda bot, ch: from_outside(
              bot, lambda conn: bot.warmup.stop(conn, bot.cfg, A, "claim seen in Studio")),
          "the owner holds the warm-ups": lambda bot, ch: from_outside(
              bot, lambda conn: bot.warmup.hold(conn, A, "waiting for an answer"))}


@pytest.mark.parametrize("when", ["slow", "at_click"], ids=["during the checks", "right before the click"])
@pytest.mark.parametrize("what", BEGINS)
def test_4_what_begins_during_the_upload_keeps_the_warmup_in(aired, what, when):
    bot, ch = aired
    up = Uploads(bot)
    only = bot.add_warmup()

    def begins():
        bot.clock.advance(minutes(40))
        BEGINS[what](bot, ch)

    getattr(up, when)[only] = begins
    bot.go(day(1), "12:00")
    pass_once(bot)
    assert ch.tried == [only], "the upload was open"
    assert ch.live == [], f"it became public although {what}"
    play_until(bot, max(bot.now, bot.when(day(1), "23:55")), step=20)
    if not what.startswith(("active", "the night")):
        assert ch.live == []


@pytest.mark.parametrize("what", ["active hours end", "the owner pauses the bot"])
def test_4_a_warmup_kept_in_that_way_is_not_used_up(aired, what):
    """It never reached publish, so it is no post (Clarifications): it goes out when posting is allowed again."""
    bot, ch = aired
    up = Uploads(bot)
    only = bot.add_warmup()
    up.at_click[only] = lambda: BEGINS[what](bot, ch)
    bot.go(day(1), "12:00")
    pass_once(bot)
    assert ch.live == []
    (bot.home / "PAUSE").unlink(missing_ok=True)
    bot.go(day(2))
    run_days(bot)
    assert on_air(ch) == [only]


def test_4_control_a_long_upload_inside_the_active_hours_goes_out(aired):
    bot, ch = aired
    up = Uploads(bot)
    only = bot.add_warmup()
    up.slow[only] = lambda: bot.clock.advance(minutes(200))
    bot.go(day(1), "12:00")
    pass_once(bot)
    assert on_air(ch) == [only]


@seed(SEED)
@props(40)
@given(closes=st.integers(13, 23), lasts=st.integers(1, 800), after=st.none() | st.integers(0, 800),
       what=st.sampled_from(["pause", "stop"]))
def test_4_property_public_only_when_posting_is_allowed_at_that_minute(studio_world, closes, lasts, after, what):
    """An upload that starts at noon and lasts `lasts` minutes, in a day that closes at `closes`, with a pause or a stop that
    begins `after` minutes: it goes public exactly when at its end the hours are active and nothing has begun."""
    with tempfile.TemporaryDirectory() as tmp, studio_world(tmp, [account(active_hours=f"09:00-{closes}:00")]) as bot:
        ch, up = Channel(bot), Uploads(bot)
        only = bot.add_warmup()

        def meanwhile():
            begin = bot.now
            if after is not None and after <= lasts:
                bot.clock.advance(minutes(after))
                pause(bot) if what == "pause" else account_stop(bot)
            bot.clock.set(begin + minutes(lasts))

        up.at_click[only] = meanwhile
        bot.go(day(1), "12:00")
        bot.tick()
        assert ch.tried == [only]
        begun = after is not None and after <= lasts
        allowed = lasts <= (closes - 12) * 60 and not begun
        if lasts != (closes - 12) * 60:  # the closing minute itself is not ruled on
            assert on_air(ch) == ([only] if allowed else [])


# ================================================================================================ 5. campaign clips
def footage(tmp: Path, moment) -> tuple[str, bytes]:
    """Checksum and content of the footage file the lane cuts for this moment (always the same bytes)."""
    from autoclip import clip

    with world(tmp) as bot:
        maker, seen = Maker(bot), []
        engine = maker._engine

        def look(cfg, source, options):
            seen.append((source.sha256, Path(source.path).read_bytes()))
            return engine(cfg, source, options)

        bot.mp.setattr(clip, "_run_pipeline", look)
        bot.list_item(url=V, moment=moment)
        maker.once()
        return seen[0]


def campaign_clip_of_file(bot, file: tuple[str, bytes], by_clip_stage: bool = True) -> str:
    """A campaign has fetched the very same file, and has a clip of it ready: the one the clip stage makes of it, which shows
    the same seconds as the warm-up, or a shorter cut."""
    from autoclip import clip
    from autoclip.types import Source

    sha, content = file
    campaign = bot.campaign("cr-1")
    path = bot.tmp / f"campaign-{sha[:12]}.mp4"
    path.write_bytes(content)
    source = Source(campaign, str(path), sha)
    bot.db.save_source(bot.conn, source)
    if by_clip_stage:
        clip.run(bot.conn, bot.cfg, source, bot.db.get_campaign(bot.conn, campaign))
        rows = bot.conn.execute("SELECT id FROM clips WHERE source_sha256=? AND campaign_id='cr-1'", (sha,)).fetchall()
        assert len(rows) == 1, "the campaign has its own clip of the file"
        return rows[0][0]
    cid = bot.add_paid("cr-1", moment=(3, 18))
    bot.conn.execute("DELETE FROM sources WHERE sha256=?", (f"sha-{cid}",))
    bot.conn.execute("UPDATE clips SET source_sha256=?, json=json_set(json, '$.source_sha256', ?) WHERE id=?", (sha, sha, cid))
    bot.conn.commit()
    return cid


def assert_still_a_campaign_clip(bot, cid: str, ready: bool = True) -> None:
    campaign, status = bot.conn.execute("SELECT campaign_id, status FROM clips WHERE id=?", (cid,)).fetchone()
    assert campaign == "cr-1" and (status == "ready" or not ready), f"campaign {campaign!r}, {status}"
    assert bot.conn.execute("SELECT 1 FROM warmups WHERE clip_id=?", (cid,)).fetchone() is None, "it became a warm-up"


@pytest.mark.parametrize("by_clip_stage", [True, False], ids=["the same cut", "another cut"])
@pytest.mark.parametrize("campaign_first", [True, False], ids=["campaign first", "warm-up first"])
def test_5_a_campaign_clip_from_the_same_file_stays_a_campaign_clip(tmp_path, campaign_first, by_clip_stage):
    file = footage(tmp_path / "probe", (300, 330))
    with world(tmp_path / "bot") as bot:
        maker = Maker(bot)
        bot.list_item(url=V, moment=(300, 330))
        paid = campaign_clip_of_file(bot, file, by_clip_stage) if campaign_first else None
        maker.keep_trying(hours=6)
        paid = paid or campaign_clip_of_file(bot, file, by_clip_stage)
        maker.keep_trying(hours=2, want=2)
        assert_still_a_campaign_clip(bot, paid)
        run_days(bot, 2)
        assert paid not in {p["clip"] for p in bot.posts()}, "days 1 and 2 have no paid post"
        assert all(p["campaign"] == "" for p in bot.posts())
        assert_still_a_campaign_clip(bot, paid)


@pytest.mark.parametrize("by_clip_stage", [True, False], ids=["the same cut", "another cut"])
def test_5_a_job_that_died_at_any_step_does_not_take_up_the_campaigns_clip(tmp_path, by_clip_stage):
    """The process dies in the middle of making the warm-up, the campaign gets its clip of the same file, the job goes on."""
    file = footage(tmp_path / "probe", (300, 330))

    def story(left):
        with world(tmp_path / f"dies-{left}") as bot:
            maker = Maker(bot)
            bot.list_item(url=V, moment=(300, 330))
            steps = dies(bot, maker.once, left)
            paid = campaign_clip_of_file(bot, file, by_clip_stage)
            for _ in range(4):
                maker.once()
                bot.clock.advance(minutes(45))
            assert_still_a_campaign_clip(bot, paid)
            return steps

    every_step(range(story(None)), story)


def test_5_a_campaign_clip_with_a_warmup_record_is_not_posted_as_a_warmup(tmp_path):
    """Even when a record was written for it and its item is on the reviewed list."""
    with world(tmp_path) as bot:
        cid = bot.add_warmup(campaign_id="cr-1")
        fine = bot.add_warmup()
        bot.campaign("cr-1")
        run_days(bot, 3)
        assert [p["clip"] for p in bot.posts()] == [fine] and cid not in str(bot.warmup.ready(bot.conn, bot.cfg, bot.cfg.accounts[0])[0])


@seed(SEED)
@props(16)
@given(cuts=st.lists(st.sampled_from(["the same cut", "another cut", "no campaign clip"]), min_size=1, max_size=3),
       dies_at=st.none() | st.integers(0, 60), before=st.booleans(), n=st.sampled_from([1, 4]))
def test_5_property_no_campaign_clip_is_ever_a_warmup(tmp_path_factory, cuts, dies_at, before, n):
    """Any mix of campaign clips from the very files the lane uses, made before or after a job in which the process died."""
    tmp = tmp_path_factory.mktemp("campaign")
    moments = [(300 + 200 * i, 330 + 200 * i) for i in range(len(cuts))]
    files = [footage(tmp / f"probe{i}", m) for i, m in enumerate(moments)]
    with world(tmp / "bot") as bot:
        maker, mine = Maker(bot), []
        for moment in moments:
            listed(bot, url=V, moment=moment)

        def campaign_works():
            mine.extend(campaign_clip_of_file(bot, file, cut == "the same cut") for file, cut in zip(files, cuts)
                        if cut != "no campaign clip")

        bot.go(day(n))
        if before:
            campaign_works()
        if dies_at is not None:
            dies(bot, maker.once, dies_at)
        if not before:
            campaign_works()
        maker.keep_trying(hours=8, want=3)
        for cid in mine:
            assert_still_a_campaign_clip(bot, cid)
        run_days(bot)
        for post in bot.posts():
            assert (post["kind"], post["campaign"]) == ((P, "cr-1") if post["clip"] in mine else (W, "")), post
        for cid in mine:
            assert_still_a_campaign_clip(bot, cid, ready=False)
        assert n != 1 or not {p["clip"] for p in bot.posts()} & set(mine)


# ================================================================================================ 6. stock
def lane_and_posts(bot, maker, days: int = 1) -> None:
    """A turn of the lane every half hour, day and night, and posting while the hours are active."""
    until = bot.now + timedelta(days=days)
    while bot.now < until:
        maker.once()
        if 8 <= bot.now.hour <= 21:
            pass_once(bot)
        bot.clock.advance(minutes(30))


def sources_of(bot, d) -> list[str]:
    return [bot.conn.execute("SELECT source_url FROM warmups WHERE clip_id=?", (p["clip"],)).fetchone()[0][-11:]
            for p in bot.posts(A, d)]


@pytest.fixture
def lane(tmp_path):
    with world(tmp_path) as bot:
        yield bot, Maker(bot)


def test_6_many_clips_of_one_video_do_not_hide_that_the_day_is_one_short(lane):
    """5 clips of one video are ready, only one of them can go out on day 1 (one moment of a video a day)."""
    bot, maker = lane
    for i in range(5):
        bot.add_warmup(url=V, moment=(100 + 100 * i, 130 + 100 * i))
    other = listed(bot)["url"][-11:]
    lane_and_posts(bot, maker)
    assert sorted(sources_of(bot, day(1))) == sorted([V[-11:], other])


def test_6_a_list_that_starts_with_one_video_still_fills_two_days(lane):
    bot, maker = lane
    for i in range(5):
        listed(bot, url=V, moment=(100 + 100 * i, 130 + 100 * i))
    for _ in range(2):
        listed(bot)
    lane_and_posts(bot, maker, 2)
    for n in (1, 2):
        assert len(set(sources_of(bot, day(n)))) == 2, f"day {n}: {sources_of(bot, day(n))}"


def test_6_a_clip_that_may_no_longer_go_out_is_no_stock(lane):
    """4 clips wait whose items the owner has parked: 2 days of stock on paper, none in fact."""
    bot, maker = lane
    stock(bot, warmups=4)
    for item in bot.items:
        item["skip"] = "parked by the owner"
    fresh = [listed(bot)["url"][-11:] for _ in range(2)]
    lane_and_posts(bot, maker)
    assert sorted(sources_of(bot, day(1))) == sorted(fresh)


@seed(SEED)
@props(14)
@given(videos=st.lists(st.integers(0, 3), min_size=1, max_size=9), ready=st.integers(0, 6))
def test_6_property_a_day_is_filled_whenever_the_list_can_fill_it(videos, ready):
    """A list of moments of up to 4 videos in any order, the first `ready` of them rendered already. Day 1 has as many posts
    as there are different videos, at most 2, and so has day 2 when two videos have a second moment or four are listed."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp)) as bot:
        maker, count = Maker(bot), Counter()
        for i, v in enumerate(videos):
            url, start = video_url(f"stock{v}video"), 100 + 100 * count[v]
            count[v] += 1
            if i < ready:
                bot.add_warmup(url=url, moment=(start, start + 30))
            else:
                listed(bot, url=url, moment=(start, start + 30))
        lane_and_posts(bot, maker, 2)
        first, second = sources_of(bot, day(1)), sources_of(bot, day(2))
        assert len(first) == len(set(first)) == min(2, len(count)), f"day 1 from {dict(count)}, {ready} ready"
        assert len(second) == len(set(second))
        if len(count) >= 4 or sum(c >= 2 for c in count.values()) >= 2:
            assert len(second) == 2, f"day 2 from {dict(count)}, {ready} ready"


# ================================================================================================ 7. slow checks
# docs/INVARIANTS.md: checks that do not finish let the clip wait 6 hours and the other warm-ups of the account 1 hour.
def slow_checks(bot, ch, up, lasts: int, others: int) -> tuple:
    """At noon the first warm-up is uploaded, its checks are still running after `lasts` minutes. Returns that attempt and
    the next one of the day."""
    first = bot.add_warmup()
    stock(bot, warmups=others)
    ch.next[first] = [CHECKING]
    up.slow[first] = lambda: bot.clock.advance(minutes(lasts))
    bot.go(day(1), "12:00")
    play_until(bot, bot.when(day(1), "23:50"), done=lambda: len(up.seen) > 1)
    assert up.seen[0].clip == first and len(up.seen) > 1, "nothing was uploaded any more that day"
    return up.seen[0], up.seen[1]


LONG_DAY = account(active_hours="09:00-23:59")


@pytest.mark.parametrize("lasts", [10, 55, 90])
@pytest.mark.parametrize("others, wait", [(2, 60), (0, 360)], ids=["another clip waits 1 hour", "the clip itself waits 6 hours"])
def test_7_the_wait_after_slow_checks_counts_from_the_end_of_the_attempt(tmp_path, studio_world, lasts, others, wait):
    with studio_world(tmp_path, [LONG_DAY]) as bot:
        slow, then = slow_checks(bot, Channel(bot), Uploads(bot), lasts, others)
        assert slow.end - slow.start == minutes(lasts)
        assert (then.clip == slow.clip) == (others == 0)
        assert minutes(wait) <= then.start - slow.end <= minutes(wait + 60), f"{then.start - slow.end} after the end"


@seed(SEED)
@props(16)
@given(lasts=st.integers(1, 180), others=st.integers(0, 2))
def test_7_property_no_wait_is_shorter_after_a_longer_attempt(studio_world, lasts, others):
    with tempfile.TemporaryDirectory() as tmp, studio_world(tmp, [LONG_DAY]) as bot:
        slow, then = slow_checks(bot, Channel(bot), Uploads(bot), lasts, others)
        assert then.start - slow.end >= minutes(60 if others else 360)


# ================================================================================================ 8. listed twice
def test_8_both_entries_already_made_into_clips_still_give_one_post(tmp_path):
    with world(tmp_path, [account(), account(C)]) as bot:
        for who in (A, C):
            bot.list_item(url=V, accounts=(who,))
            bot.add_warmup(who, url=V, listed=False)
        run_days(bot, 3)
        assert len(bot.posts()) == 1


@pytest.mark.parametrize("fleet", [(A, C), (C, A)], ids=["A first in the fleet", "C first in the fleet"])
@pytest.mark.parametrize("entries", [(A, C), (C, A)], ids=["A listed first", "C listed first"])
def test_8_one_moment_listed_for_two_accounts_is_exactly_one_post(tmp_path, entries, fleet):
    with world(tmp_path, [account(a) for a in fleet]) as bot:
        maker = Maker(bot)
        for who in entries:
            listed(bot, (who,), url=V, moment=(300, 330))
        lane_and_posts(bot, maker, 3)
        (post,) = bot.posts()
        assert post["kind"] == W and post["account"] in entries


@seed(SEED)
@props(20)
@given(entries=st.permutations([A, C]), fleet=st.permutations([A, C]), shift=st.integers(-8, 8), short=st.booleans(),
       starts=st.integers(0, 20), restarts=st.booleans())
def test_8_property_never_none_and_never_two(entries, fleet, shift, short, starts, restarts):
    """Either order of the entries and the accounts, moments that differ by some seconds, two spellings of the link, a bot
    started at any hour of day 1, with and without restarts: one post."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [account(a) for a in fleet]) as bot:
        maker = Maker(bot)
        listed(bot, (entries[0],), url=V, moment=(300, 330))
        listed(bot, (entries[1],), url=f"https://youtu.be/{V[-11:]}" if short else V, moment=(300 + shift, 330 + shift))
        bot.go(day(1), f"{starts:02d}:00")
        for _ in range(3):
            lane_and_posts(bot, maker)
            if restarts:
                restart(bot)
        assert len(bot.posts()) == 1, bot.posts()


# ================================================================================================ 9. a restart after a claim
NOTICE_LINES = {"claim": CLAIM, "block": "Checks complete. Copyright: video blocked worldwide.", "strike": STRIKE}


def restart_after_notice(open_world, tmp, notice: str, left: int | None) -> tuple[int, int]:
    """Studio reports the notice at noon of day 3, now and at any later upload of that clip. The process dies `left` database
    steps into that pass. Returns the steps made when Studio answered, and all steps of the pass."""
    with open_world(tmp, [account(), account(C)]) as bot:
        ch, up = Channel(bot), Uploads(bot)
        first = bot.add_warmup()
        stock(bot, warmups=3, paid=3)
        ch.next[first] = [NOTICE_LINES[notice]] * 100
        heard = []
        up.slow[first] = lambda: heard.append(object.__getattribute__(bot.conn, "_box").steps)
        bot.go(day(3), "12:00")
        steps = dies(bot, lambda: bot.tick(account_id=A), left)
        if left is None:
            assert ch.tried == [first] and bot.warmup.stopped(bot.conn, A)
            return heard[0], steps
        assert steps == left + 1 and ch.tried == [first], "it died after Studio's answer"
        known = bool(bot.warmup.stopped(bot.conn, A))
        bot.clock.advance(minutes(20))
        run_days(bot, 2, step=60, restarts=True)
        where = f"{notice}, database step {left}, stop on record at the restart: {known}"
        assert W[0].upper() not in "".join(ch.days(A).values()), f"{where}: a warm-up went out: {ch.days(A)}"
        assert ch.days(A) == ({} if notice == "strike" else {4: "P"}), f"{where}: {ch.days(A)}"
        if known:
            assert ch.tried.count(first) == 1, f"{where}: the clip was uploaded again"
        assert_told_and_stopped(bot)
        return heard[0], steps


@pytest.mark.parametrize("part", range(4))
@pytest.mark.parametrize("notice", ["claim", "strike"])
def test_9_a_restart_at_any_database_step_after_a_claim_keeps_the_stop(tmp_path, studio_world, notice, part):
    """The process dies before every single database step that follows Studio's answer. A strike has two stops to keep: that of
    the warm-ups and the normal one of the account."""
    heard, steps = restart_after_notice(studio_world, tmp_path / "count", notice, None)
    assert steps - heard > 5
    every_step(range(heard + part, steps, 4),
               lambda left: restart_after_notice(studio_world, tmp_path / f"dies-{left}", notice, left))


@seed(SEED)
@props(14)
@given(notice=st.sampled_from(["block", "strike"]), at=st.integers(0, 10**6))
def test_9_property_a_restart_after_a_block_or_strike_keeps_the_stop(studio_world, notice, at):
    with tempfile.TemporaryDirectory() as tmp:
        heard, steps = restart_after_notice(studio_world, Path(tmp) / "count", notice, None)
        restart_after_notice(studio_world, Path(tmp) / "dies", notice, heard + at % (steps - heard))


def test_9_a_restart_at_any_database_step_of_the_look_at_a_blocked_video(tmp_path, studio_world):
    """The block is found after publishing. Wherever the process dies, the next look stops the warm-ups and tells the owner."""

    def looks(tmp, left):
        with studio_world(tmp) as bot:
            ch = Channel(bot)
            stock(bot, warmups=5)
            bot.go(day(1), "12:00")
            pass_once(bot)
            bot.clock.advance(minutes(60))
            bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now)
            bot.youtube.state[ch.live[0].vid] = "blocked"
            bot.clock.advance(minutes(60))
            steps = dies(bot, lambda: bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now), left)
            out = len(ch.live)
            bot.clock.advance(minutes(60))
            run_days(bot, 2, step=60, restarts=True)
            assert bot.warmup.stopped(bot.conn, A), f"database step {left}: the block was forgotten, two days of looks later"
            assert_told_and_stopped(bot, others=())
            assert len(ch.live) == out, f"database step {left}: a warm-up went out after the block"
            return steps

    steps = looks(tmp_path / "count", None)
    assert steps > 3
    every_step(range(steps), lambda left: looks(tmp_path / f"dies-{left}", left))


def test_9_the_channel_is_in_order_after_all_that(aired):
    """A claim, a restart and an owner who allows warm-ups again: spacing, one use and money separation still hold."""
    bot, ch = aired
    first = bot.add_warmup()
    stock(bot, warmups=7, paid=4)
    ch.next[first] = [CLAIM]
    bot.go(day(3), "12:00")
    dies(bot, bot.tick, None)
    assert_told_and_stopped(bot)
    ch.owner("--allow", A)
    run_days(bot, 3, submit=True, restarts=True)
    assert first not in on_air(ch) and W in bot.kinds(A)
    assert_the_channel_is_in_order(bot, ch)
