"""Posting schedule rules PS4 to PS9 (docs/POSTING_SCHEDULE.md, owner decision 2026-12-22).

Written from the spec, its Clarifications, docs/POSTING_SCHEDULE_ACCEPTANCE.md and the public contract. The source of
the schedule, the pacing, the loop, the warm-up lane and the submit lane was not read. The scenario ids (PS4-1 and so on) are
those of the acceptance file. Expected numbers are the spec's own. If a test here fails, fix the code or change the
spec, never the number here.

The bot is played over whole days on a fake clock with a fake upload and a real temporary database (schedulekit.py).
What is checked is what a person would check: which posts went out and when, what was submitted, and what the post plan
says about an empty slot.

Two things the acceptance file states more exactly than the spec, and what is asserted instead:
  * "posted at 13:00": posting times are jittered on purpose (SPEC.md section 4), so a due post must come at 13:00 or
    later the same day, and never before 13:00.
  * "2 paid posts" from day 6 on: the spec's table says "1 to 2", so 1 or 2 is accepted there.

Under WU1 to WU3, YouTube, TikTok and Instagram accounts all receive warm-ups checked before publishing; platforms
outside those three receive none. PS7-2 and the PS7 property keep two YouTube accounts to focus on cross-account spacing.
"""
from __future__ import annotations

import dataclasses
import json
import re
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from loopkit import _patch_everywhere
from schedulekit import (A, CREATIVE_COMMONS, GAP, POLICY, PROGRAMME, account, day, video_url, world)

W, P = "warmup", "paid"
SEED = 20261222
B = "yt_clips4"
IG = "ig_clips3"
SS = "yt_pebblo"
PEBBLO = account(SS, niche="gaming", only_creator="Pebblo")
TWO_ACCOUNTS = [account(), account("yt_clips3")]

NO_WARMUP = re.compile(r"warm-?up due, none eligible|no warm-?up|warm-?ups? (are )?stopped")
UNSUPPORTED_PLATFORM = re.compile(r"only supported on youtube, tiktok and instagram|unsupported platform|no copyright check", re.I)
NO_PAID = re.compile(r"no eligible clip|no ready clip|clips ran out|paid (post )?due")


def props(examples: int) -> settings:
    """Each example plays a whole day or more, so a failure is reported as found, without minutes of shrinking."""
    return settings(max_examples=examples, deadline=None, database=None, phases=[Phase.explicit, Phase.generate],
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])


@pytest.fixture
def bot(tmp_path):
    with world(tmp_path) as b:
        yield b


def assert_spaced(posts) -> None:
    for first, second in zip(posts, posts[1:]):
        assert second["at"] - first["at"] >= GAP, f"{first['at']} then {second['at']}: closer than 180 minutes"


def stock(bot, warmups: int = 0, paid: int = 0, account_id: str = A) -> None:
    for _ in range(warmups):
        bot.add_warmup(account_id)
    for _ in range(paid):
        bot.add_paid()


# ================================================================================================ PS4 safety wins
@pytest.mark.parametrize("n, second", [(1, W), (4, P)], ids=["PS4-1 two warm-ups", "PS4-2 across kinds"])
def test_PS4_the_second_post_waits_180_minutes(bot, n, second):
    bot.already_posted(bot.add_warmup(), A, bot.when(day(n), "10:00"))
    stock(bot, warmups=1, paid=1)
    bot.go(day(n), "10:01")
    bot.play(bot.when(day(n), "13:00"), step=1)  # the last try is at 12:59, 179 minutes after the first post
    assert bot.kinds(d=day(n)) == [W], "nothing may go out within 180 minutes of the first post"
    bot.play(bot.when(day(n + 1)))
    assert bot.kinds(d=day(n)) == [W, second]


def test_PS4_3_spacing_counts_across_midnight(tmp_path):
    with world(tmp_path, [account(active_hours="00:00-23:59")]) as bot:
        bot.already_posted(bot.add_warmup(), A, bot.when(day(3), "23:00"))
        stock(bot, warmups=1)
        bot.go(day(4))
        bot.play(bot.when(day(4), "02:00"), step=1)
        assert bot.kinds(d=day(4)) == [], "01:59 is 179 minutes after the post of the day before"
        bot.play(bot.when(day(5)))
        assert bot.kinds(d=day(4)) == [W], "the post after midnight counts for day 4"


def test_PS4_4_nothing_goes_out_outside_the_active_hours(bot):
    stock(bot, warmups=2)
    for start, end in (("00:00", "09:00"), ("21:01", "23:59")):
        bot.go(day(1), start)
        bot.play(bot.when(day(1), end), step=1)
        assert bot.posts() == [], f"2 warm-ups are due, but {start} to {end} is outside 09:00 to 21:00"
    bot.play_day(day(2), step=1)
    assert bot.kinds() == [W, W]
    assert all("09:00" <= p["at"].strftime("%H:%M") <= "21:00" for p in bot.posts())


def test_PS4_5_a_short_window_gives_one_post_not_two_squeezed_ones(tmp_path):
    with world(tmp_path, [account(active_hours="09:00-11:00")]) as bot:
        stock(bot, warmups=2)
        bot.play_day(day(1), step=1)
        (post,) = bot.posts()
        assert 9 <= post["at"].hour < 11


def test_PS4_6_a_stopped_day_is_not_caught_up_later(bot):
    stock(bot, warmups=8)
    bot.play_day(day(1))
    bot.stop(A, bot.when(day(2)), kind="login_required")
    bot.play_day(day(2))
    bot.resume(A, bot.when(day(3)), full=True)
    bot.play_day(day(3))
    assert [bot.kinds(d=day(n)) for n in (1, 2, 3)] == [[W, W], [], [W, W]]
    assert_spaced(bot.posts())


@pytest.mark.parametrize("n, warmups, paid, want", [
    (1, 2, 2, W), (6, 2, 2, P), (4, 1, 1, W), (5, 1, 1, W), (4, 0, 2, P),
], ids=["PS4-7 day 1", "PS4-7 day 6", "PS4-8 day 4", "PS4-8 day 5", "PS4-8 day 4 without a warm-up"])
def test_PS4_half_volume_means_one_post_that_day(bot, n, warmups, paid, want):
    bot.half_volume(A, bot.when(day(n)) - timedelta(hours=12))
    stock(bot, warmups, paid)
    bot.play_day(day(n))
    assert bot.kinds() == [want]


def test_PS4_9_half_volume_switched_on_after_the_first_post(bot):
    bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "10:00"))
    stock(bot, warmups=1)
    bot.half_volume(A, bot.when(day(1), "11:00"))
    bot.go(day(1), "11:00")
    bot.play(bot.when(day(2)))
    assert bot.kinds() == [W]


def test_PS4_the_pause_file_stops_the_schedule_too(bot):
    stock(bot, warmups=2)
    (bot.home / "PAUSE").write_text("paused by the test\n")
    bot.play_day(day(1))
    assert bot.posts() == [] and bot.upload.calls == []


def test_PS4_a_paid_clip_already_posted_on_day_1_leaves_room_for_one_warmup(bot):
    """Clarification "day already over its limit": the total of 2 (PS2) holds on top of the target of 2 warm-ups."""
    bot.already_posted(bot.add_paid(), A, bot.when(day(1), "10:00"))
    stock(bot, warmups=3, paid=3)
    bot.go(day(1), "10:01")
    bot.play(bot.when(day(2)))
    assert bot.kinds(d=day(1)) == [P, W]
    assert_spaced(bot.posts())
    bot.play_day(day(2))
    assert bot.kinds(d=day(2)) == [W, W], "the next day is an ordinary day 2"


def test_PS4_two_warmups_on_day_6_leave_no_room_for_a_paid_post(bot):
    for at in ("09:00", "12:00"):
        bot.already_posted(bot.add_warmup(), A, bot.when(day(6), at))
    stock(bot, paid=2)
    bot.go(day(6), "12:01")
    bot.play(bot.when(day(7)))
    assert bot.kinds(d=day(6)) == [W, W]


@pytest.mark.parametrize("status, more", [("lost", 1), ("failed_safe", 2)])
def test_PS4_which_earlier_attempts_count_as_a_post(bot, status, more):
    """Clarification "what counts as a post": lost counts, a safe failure that never reached publish does not."""
    bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "09:05"), status=status)
    stock(bot, warmups=3)
    bot.go(day(1), "09:30")
    bot.play(bot.when(day(2)))
    assert len(bot.upload.calls) == more


def test_PS4_the_day_is_a_day_of_the_pacing_time_zone(tmp_path):
    with world(tmp_path, tz="America/Los_Angeles") as bot:
        stock(bot, warmups=9, paid=3)
        bot.go(day(0), "08:00")  # local 21 December. It is 22 December in UTC from 16:00 local time on
        bot.play(bot.when(day(5)))
        assert [bot.kinds(d=day(n)) for n in range(0, 5)] == [[], [W, W], [W, W], [W, W], [W, P]]
        assert all(9 <= p["at"].hour <= 21 for p in bot.posts())


@seed(SEED)
@props(45)
@given(n=st.integers(1, 7), warmups=st.integers(0, 3), paid=st.integers(0, 3), opens=st.integers(0, 14),
       length=st.integers(1, 9), earlier=st.none() | st.tuples(st.sampled_from([W, P]), st.integers(0, 59)),
       half=st.booleans(), stop_after=st.none() | st.integers(0, 600), paid_per_day=st.sampled_from([1, 2]))
def test_PS4_property_no_safety_limit_is_ever_broken(n, warmups, paid, opens, length, earlier, half, stop_after,
                                                     paid_per_day):
    """For every day, stock, window, stop and earlier post: spacing, hours, stop, half volume and targets all hold."""
    acct = account(active_hours=f"{opens:02d}:00-{opens + length:02d}:00", paid_per_day=paid_per_day)
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [acct]) as bot:
        if half:
            bot.half_volume(A, bot.when(day(n)) - timedelta(hours=6))
        begin = bot.when(day(n))
        if earlier:
            kind, minute = earlier
            first = bot.when(day(n), f"{opens:02d}:{minute:02d}")
            bot.already_posted(bot.add_warmup() if kind == W else bot.add_paid(), A, first)
            begin = first + timedelta(minutes=1)
        stop = None
        if stop_after is not None:
            stop = begin + timedelta(minutes=stop_after)
            bot.stop(A, stop)
        stock(bot, warmups, paid)
        bot.clock.set(begin)
        if stop is not None:  # the stop is on record only once it happened: play up to it, then on
            bot.conn.execute("DELETE FROM account_events WHERE ts = ?", (stop.isoformat(),))
            bot.conn.commit()
            bot.play(min(stop, bot.when(day(n + 1))), step=10)
            bot.clock.set(max(bot.now, stop))
            bot.stop(A, stop)
        bot.play(bot.when(day(n + 1)), step=10)

        posts = bot.posts(d=day(n))
        assert_spaced(posts)
        new = posts[1:] if earlier else posts
        for p in new:
            minute_of_day = p["at"].hour * 60 + p["at"].minute
            assert opens * 60 <= minute_of_day <= (opens + length) * 60, f"posted at {p['at']}, outside active hours"
            assert stop is None or p["at"] < stop, "posted while the account was stopped"
        kinds = [p["kind"] for p in posts]
        assert len(kinds) <= (1 if half else 2)
        target = {W: 2 if n <= 3 else 1 if n <= 5 else 0, P: 0 if n <= 3 else 1 if n <= 5 else paid_per_day}
        for kind in (W, P):
            made_before = 1 if earlier and earlier[0] == kind else 0
            assert kinds.count(kind) <= max(target[kind], made_before)


# ================================================================================================ PS5 money separation
MARKETS = ("contentrewards", "clipster", "vyro")


def test_PS5_1_a_warmup_is_never_submitted_anywhere(bot, marketplace_page, public, browser):
    marketplace_page("Submitted")
    for source in MARKETS:
        bot.campaign(f"{source}-rogan", source=source, title="Clip Joe Rogan", brief_text="Clip Joe Rogan.",
                     url=f"https://www.{source}.example/c/rogan")
    bot.add_warmup(person="Joe Rogan")
    bot.play_day(day(1))
    (post,) = bot.posts()
    assert (post["kind"], post["campaign"]) == (W, "")
    bot.clock.set(post["at"] + timedelta(minutes=2))
    for _ in range(3):
        bot.loop.submit_stage(bot.conn, bot.cfg, now=bot.now)
    bot.loop.submit_stage(bot.conn, bot.cfg, now=bot.now, post_id=post["id"])
    for source in MARKETS:  # and not when it is asked for by name
        for ask in (lambda c: bot.submit.submit(bot.conn, bot.cfg, post["id"], c),
                    lambda c: bot.submit.submit_url(bot.conn, bot.cfg, campaign_id=c, post_url=post["url"])):
            try:
                answer = ask(f"{source}-rogan")
            except Exception:  # noqa: BLE001  a refusal may be an exception
                continue
            assert str(answer.status).lower() not in {"submitted", "pending", "approved", "accepted", "unknown"}
    assert bot.submissions() == []
    assert not browser.touched, "not even an attempt may reach a marketplace"


def test_PS5_2_a_paid_post_goes_to_its_own_campaign_only(bot, marketplace_page, public):
    marketplace_page("Submitted")
    bot.campaign("made-for-x", title="Clip the Daily Podcast")
    bot.campaign("also-fits-y", title="Clip the Daily Podcast too")
    bot.add_paid("made-for-x")
    bot.play_day(day(6), submit=True)
    (post,) = bot.posts()
    assert (post["kind"], post["campaign"]) == (P, "made-for-x")
    assert [s[:2] for s in bot.submissions()] == [(post["id"], "made-for-x")]


@pytest.mark.parametrize("n", [4, 6])
def test_PS5_3_a_paid_clip_without_a_campaign_is_refused(bot, n):
    bot.add_paid(campaign_id=None)
    bot.play_day(day(n))
    assert bot.posts() == [] and bot.upload.calls == []
    assert NO_PAID.search(bot.reasons(day(n)))


@pytest.mark.parametrize("n", [1, 4, 6])
def test_PS5_4_a_warmup_with_a_campaign_is_refused(bot, marketplace_page, public, n):
    """Refused as a warm-up, and not let out as a paid post on the days that have paid slots either."""
    marketplace_page("Submitted")
    bot.campaign("cr-x")
    bot.add_warmup(campaign_id="cr-x")
    bot.play_day(day(n), submit=True)
    assert bot.posts() == [] and bot.submissions() == []
    assert bot.reasons(day(n)).strip()
    if n <= 5:
        assert NO_WARMUP.search(bot.reasons(day(n)))


def test_PS5_5_the_first_ten_days(bot, marketplace_page, public):
    marketplace_page("Submitted")
    stock(bot, warmups=12, paid=16)
    for n in range(1, 11):
        bot.play_day(day(n), submit=True)
    days = [bot.kinds(d=day(n)) for n in range(1, 11)]
    assert days[:5] == [[W, W], [W, W], [W, W], [W, P], [W, P]]
    assert all(d in ([P], [P, P]) for d in days[5:]), days[5:]
    assert_spaced(bot.posts())
    warm = [p for p in bot.posts() if p["kind"] == W]
    paid = [p for p in bot.posts() if p["kind"] == P]
    assert len(warm) == 8 and all(p["campaign"] == "" for p in warm)
    assert all(p["campaign"] == "cr-1" for p in paid)
    assert {s[0] for s in bot.submissions()} == {p["id"] for p in paid}, "every paid post and no warm-up is submitted"


@seed(SEED)
@props(20)
@given(n=st.integers(1, 7), clips=st.lists(st.sampled_from(
    ["warmup", "warmup with a campaign", "paid x", "paid y", "paid without a campaign"]), min_size=1, max_size=6))
def test_PS5_property_one_campaign_or_none(marketplace_page, public, n, clips):
    """Every warm-up post has no campaign and no submission. Every paid post has one campaign, and goes there only."""
    marketplace_page("Submitted")
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp)) as bot:
        bot.campaign("x"), bot.campaign("y")
        for what in clips:
            if what.startswith("warmup"):
                bot.add_warmup(campaign_id="x" if "with a" in what else "")
            else:
                bot.add_paid(None if "without" in what else what[-1])
        bot.play_day(day(n), step=10, submit=True)
        sent = {}
        for post_id, campaign_id, _status in bot.submissions():
            assert post_id not in sent, "one post was submitted twice"
            sent[post_id] = campaign_id
        for p in bot.posts():
            if p["kind"] == W:
                assert p["campaign"] == "" and p["id"] not in sent
            else:
                assert p["campaign"] in ("x", "y") and sent.get(p["id"], p["campaign"]) == p["campaign"]
        usable = clips.count("warmup") if n <= 5 else 0
        usable += clips.count("paid x") + clips.count("paid y") if n >= 4 else 0
        assert bool(bot.posts()) == bool(usable), "usable stock is posted, unusable stock never"


# ================================================================================================ PS6 no silent swap
def test_PS6_1_no_warmup_on_a_warmup_day_means_no_post(bot):
    stock(bot, paid=3)
    bot.play_day(day(1))
    assert bot.posts() == []
    assert NO_WARMUP.search(bot.reasons(day(1)))


def test_PS6_2_no_paid_clip_on_a_paid_day_means_no_post(bot):
    stock(bot, warmups=5)
    bot.play_day(day(6))
    assert bot.posts() == []
    assert NO_PAID.search(bot.reasons(day(6)))


def test_PS6_3_a_missing_paid_clip_is_not_replaced_by_a_warmup(bot):
    bot.already_posted(bot.add_warmup(), A, bot.when(day(4), "10:00"))
    stock(bot, warmups=5)
    bot.go(day(4), "13:00")
    bot.play(bot.when(day(5)))
    assert bot.kinds(d=day(4)) == [W]
    assert NO_PAID.search(bot.reasons(day(4)))


@pytest.mark.parametrize("n", [4, 5])
def test_PS6_4_a_missing_warmup_leaves_exactly_one_paid_post(bot, n):
    """The spec's own example: "day 4 with no warm-up ready gives 1 paid post, not 0 and not 2"."""
    stock(bot, paid=3)
    bot.play_day(day(n))
    assert bot.kinds() == [P]
    assert NO_WARMUP.search(bot.reasons(day(n)))


def test_PS6_5_a_warmup_that_becomes_ready_later_still_goes_out(bot):
    stock(bot, paid=3)
    bot.go(day(1))
    bot.play(bot.when(day(1), "14:00"))
    assert bot.posts() == []
    stock(bot, warmups=1)
    bot.play(bot.when(day(2)))
    (post,) = bot.posts()
    assert post["kind"] == W and 14 <= post["at"].hour < 21


def test_PS6_paid_per_day_1_gives_one_paid_post(tmp_path):
    with world(tmp_path, [account(paid_per_day=1)]) as bot:
        stock(bot, warmups=2, paid=8)
        for n in range(6, 10):
            bot.play_day(day(n))
            assert bot.kinds(d=day(n)) == [P]


@seed(SEED)
@props(35)
@given(n=st.integers(0, 7), warmups=st.integers(0, 3), paid=st.integers(0, 3))
def test_PS6_property_each_kind_fills_its_own_slots_only(n, warmups, paid):
    """Posts of a kind = min(its stock, its own target), whatever the other kind has. An empty slot has a reason."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp)) as bot:
        stock(bot, warmups, paid)
        bot.play_day(day(n), step=10)
        kinds, said = bot.kinds(d=day(n)), bot.reasons(day(n))
        t_w = 0 if n < 1 else 2 if n <= 3 else 1 if n <= 5 else 0
        t_p = 1 if n in (4, 5) else 0
        assert kinds.count(W) == min(warmups, t_w)
        if n >= 6:  # the table gives a range here: 1 to 2
            assert min(paid, 1) <= kinds.count(P) <= min(paid, 2)
        else:
            assert kinds.count(P) == min(paid, t_p)
        if warmups < t_w:
            assert NO_WARMUP.search(said), said
        if paid < t_p or (n >= 6 and paid == 0):
            assert NO_PAID.search(said), said


# ================================================================================================ PS7 one use
V = video_url("samevideo")
USED = re.compile(r"already used|already posted|used before|moment .*used")


@pytest.mark.parametrize("other", [account("yt_clips3"), account(B, schedule_start=day(-2).isoformat())],
                         ids=["PS7-1 two accounts", "PS7-2 an account further on in its schedule"])
def test_PS7_a_moment_used_on_one_account_is_gone_for_all(tmp_path, other):
    with world(tmp_path, [account(), other]) as bot:
        bot.already_posted(bot.add_warmup(url=V), A, bot.when(day(1), "00:30"))
        bot.add_warmup(other["id"], url=V)
        bot.play_day(day(1))
        assert bot.posts(other["id"]) == []
        assert USED.search(bot.reasons(day(1), other["id"]))


def test_PS7_3_a_moment_is_not_repeated_on_a_later_day(bot):
    bot.already_posted(bot.add_warmup(url=V), A, bot.when(day(1), "10:00"))
    bot.add_warmup(url=V)
    bot.play_day(day(2))
    assert bot.posts(d=day(2)) == []
    assert USED.search(bot.reasons(day(2)))


def test_PS7_4_two_accounts_at_the_same_moment(tmp_path):
    with world(tmp_path, TWO_ACCOUNTS) as bot, closing(bot.db.connect(bot.cfg)) as second:
        for a in TWO_ACCOUNTS:
            bot.add_warmup(a["id"], url=V)
        tried = []

        def the_other_account_tries(args):
            """The first upload is still open when the other account starts its own attempt."""
            if not tried:
                other = next(a["id"] for a in TWO_ACCOUNTS if a["id"] != args["account_id"])
                tried.append(other)
                bot.loop.post_stage(second, bot.cfg, now=bot.now, account_id=other)

        bot.upload.during = the_other_account_tries
        bot.play_day(day(1))
        assert tried, "the race never happened"
        assert len(bot.upload.calls) == 1 and len(bot.posts()) == 1


@pytest.mark.parametrize("moment, allowed", [
    ((600, 630), True), ((130, 160), True), ((129, 160), False), ((110, 120), False), ((50, 101), False)],
    ids=["PS7-5 another moment", "touching only", "1 second shared", "inside it", "start shared"])
def test_PS7_any_overlap_is_the_same_moment(tmp_path, moment, allowed):
    with world(tmp_path, TWO_ACCOUNTS) as bot:
        bot.already_posted(bot.add_warmup(url=V, moment=(100, 130), listed=False), A, bot.when(day(1), "00:30"))
        bot.add_warmup("yt_clips3", url=V, moment=moment)
        bot.play_day(day(1))
        assert len(bot.posts("yt_clips3")) == int(allowed)
        assert allowed or USED.search(bot.reasons(day(1), "yt_clips3"))


@pytest.mark.parametrize("spelling", ["https://youtu.be/{}", "https://www.youtube.com/shorts/{}",
                                      "https://m.youtube.com/watch?v={}&t=100s"])
def test_PS7_another_link_to_the_same_video_is_the_same_video(bot, spelling):
    bot.already_posted(bot.add_warmup(url=V, listed=False), A, bot.when(day(1), "00:30"))
    bot.add_warmup(url=spelling.format(V[-11:]))
    bot.play_day(day(2))
    assert bot.posts(d=day(2)) == []
    assert USED.search(bot.reasons(day(2)))


def test_PS7_a_moment_already_used_in_a_paid_clip_is_not_a_warmup(tmp_path):
    """Clarification "same source moment": it covers warm-ups against earlier paid clips, on every account."""
    from autoclip.sourceage import video_id

    with world(tmp_path, TWO_ACCOUNTS) as bot:
        bot.campaign("cr-v", source_footage_urls=[V])
        bot.already_posted(bot.add_paid("cr-v", url=V, moment=(100, 130)), A, bot.when(day(1), "00:30"))
        (path,) = bot.conn.execute("SELECT path FROM sources WHERE campaign_id='cr-v'").fetchone()
        assert video_id(path) == video_id(V), "the paid clip's footage is on record as this very video"
        bot.add_warmup("yt_clips3", url=V, moment=(110, 140))
        bot.play_day(day(1))
        assert bot.posts("yt_clips3") == []
        assert USED.search(bot.reasons(day(1), "yt_clips3"))


@pytest.mark.parametrize("first", [W, P])
def test_PS7_a_known_reupload_of_a_posted_moment_is_refused(bot, first):
    """Another url, the same picture (perceptual hash)."""
    same = "ffaa00ffaa00ff11"
    old = bot.add_warmup(phash=same) if first == W else bot.add_paid(phash=same)
    bot.already_posted(old, A, bot.when(day(1), "10:00"))
    bot.add_warmup(phash=same)
    bot.play_day(day(2))
    assert bot.posts(d=day(2)) == []
    assert USED.search(bot.reasons(day(2)))


def test_PS7_two_moments_of_one_video_go_out_on_different_days(bot):
    """docs/INVARIANTS.md: an account never posts two moments of one video as warm-ups on the same day."""
    for start in (100, 600):
        bot.add_warmup(url=V, moment=(start, start + 30))
    for n in (1, 2):
        bot.play_day(day(n))
        assert bot.kinds(d=day(n)) == [W]


def render(bot):
    """Let warmup.run_job run for real, with the download and the render replaced. `_fetch` is the one private name used."""
    from autoclip import clip
    from autoclip.types import ClipRecord

    made = []

    def fake_fetch(_cfg, item):
        footage = bot.tmp / f"footage-{len(made)}.mp4"
        footage.write_bytes(f"footage {len(made)}".encode())
        return footage, item.start - 5.0

    def fake_render(conn, _cfg, source, campaign, **_k):
        cid = f"r{len(made)}"
        path = bot.tmp / f"{cid}.mp4"
        path.write_bytes(cid.encode() * 64)
        (item,) = [i for i in bot.items if i["title"] == rendering[0].title]
        rec = ClipRecord(id=cid, campaign_id=campaign.id, source_sha256=source.sha256, path=str(path), duration_s=30.0,
                         score=80.0, best_platform=campaign.platforms[0], originality=["context_card"],
                         caption_text=f"{cid}a {cid}b {cid}c", title=f"{cid}a {cid}b {cid}c",
                         segments=[{"start": 5.0, "end": 5.0 + item["end"] - item["start"]}])
        bot.db.save_clip(conn, rec)
        made.append(cid)
        return [rec]

    rendering = [None]

    def job(acct, item) -> str:
        rendering[0] = item
        return bot.warmup.run_job(bot.conn, bot.cfg, acct, item, bot.now)

    _patch_everywhere(bot.mp, clip.run, fake_render)
    bot.mp.setattr(bot.warmup, "_fetch", fake_fetch)
    return made, job


def two_days_from_the_list(clips) -> list[tuple]:
    """Play two days with two accounts. `clips` are entries of the reviewed list (account, video, start, length, short link),
    made into clips by the warm-up lane itself (pick_job, run_job). Returns video and seconds of each posted warm-up."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [account(), account(B)]) as bot:
        _made, job = render(bot)
        for acct, video, start, length, short_link in clips:
            url = video_url(f"video{video}")
            bot.list_item(url=f"https://youtu.be/{url[-11:]}" if short_link else url, accounts=(acct,),
                          moment=(start, start + length))
        for n in (1, 2):
            bot.go(day(n))
            for _ in range(len(clips)):
                if (picked := bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)) is None:
                    break
                job(*picked)
            bot.play_day(day(n), step=10)
        return [(url, *map(float, json.loads(moment)[0])) for p in bot.posts() for url, moment in bot.conn.execute(
            "SELECT source_url, moment_json FROM warmups WHERE clip_id=?", (p["clip"],))]


LIST_ENTRIES = st.lists(st.tuples(st.sampled_from([A, B]), st.integers(0, 1), st.integers(0, 60), st.integers(5, 40),
                                  st.booleans()), min_size=2, max_size=7)


@seed(SEED)
@props(12)
@given(clips=LIST_ENTRIES)
def test_PS7_property_no_source_second_is_posted_twice(clips):
    """Over two days and two accounts no two posted warm-ups share any part of a source video."""
    posted = two_days_from_the_list(clips)
    for i, (video, start, end) in enumerate(posted):
        for video2, start2, end2 in posted[i + 1:]:
            assert video != video2 or end <= start2 or end2 <= start, f"shared source seconds: {posted}"


@seed(SEED)
@props(12)
@given(clips=LIST_ENTRIES)
def test_PS7_property_a_free_moment_is_posted(clips):
    """The same lists: whatever overlaps, at least one of the entries is free, so something is posted."""
    assert two_days_from_the_list(clips), "the first moment is free, so something must be posted"


@pytest.mark.parametrize("entries", [((A, 0, 30), (B, 0, 30)), ((B, 0, 30), (A, 0, 30)), ((B, 0, 30), (A, 20, 50))],
                         ids=["same moment", "same moment, other order", "overlap"])
def test_PS7_two_entries_of_one_moment_for_two_accounts_give_one_post(entries):
    """One use means one post, not none: the entry that is made into a clip is listed for the account it was made for."""
    assert len(two_days_from_the_list([(a, 0, start, end - start, False) for a, start, end in entries])) == 1


# ================================================================================================ PS8 permission on record
def record(bot, clip_id: str) -> tuple:
    return tuple(bot.conn.execute("SELECT person, source_url, permission_url, permission_quote FROM warmups "
                                  "WHERE clip_id=?", (clip_id,)).fetchone())


@pytest.mark.parametrize("evidence", [POLICY, PROGRAMME, CREATIVE_COMMONS], ids=["policy", "programme", "cc"])
def test_PS8_1_a_complete_record_is_posted_and_kept(bot, evidence):
    cid = bot.add_warmup(url=V, evidence=evidence)
    bot.channel_is(V, "Joe Rogan")
    bot.play_day(day(1))
    assert [p["clip"] for p in bot.posts()] == [cid]
    assert record(bot, cid) == ("Joe Rogan", V, *evidence)


MISSING = [
    ("no source url", dict(url=""), "url"),
    ("no person", dict(person=""), "person"),
    ("no evidence", dict(evidence=("", "")), "permission|evidence"),
    ("blank evidence", dict(evidence=("   ", " \n ")), "permission|evidence"),
    ("no published page", dict(evidence=("", POLICY[1])), "permission|evidence"),
    ("only a note: everyone clips them", dict(evidence=("", "everyone clips them")), "permission|evidence"),
    ("only a note: fair use", dict(evidence=(POLICY[0], "fair use")), "permission|evidence"),
]


@pytest.mark.parametrize("over, named", [m[1:] for m in MISSING], ids=[m[0] for m in MISSING])
def test_PS8_2_and_3_an_incomplete_record_is_not_posted_and_lets_no_paid_clip_in(bot, over, named):
    bot.add_warmup(**over)
    stock(bot, paid=3)
    bot.play_day(day(1))
    assert bot.posts() == [] and bot.upload.calls == []
    assert re.search(named, bot.reasons(day(1))), "the plan must name the missing part"


def test_PS8_a_creative_commons_clip_carries_its_credit(bot):
    bot.add_warmup(url=V, evidence=CREATIVE_COMMONS)
    bot.channel_is(V, "Real Podcast Channel")
    bot.play_day(day(1))
    (call,) = bot.upload.calls
    text = call["caption"]
    assert "Real Podcast Channel" in text and V in text
    assert re.search(r"creative commons|cc by", text, re.I) and re.search(r"edited|changes", text, re.I)


def test_PS8_a_creative_commons_clip_of_an_unknown_channel_waits(bot):
    bot.add_warmup(url=V, evidence=CREATIVE_COMMONS)
    bot.play_day(day(1))
    assert bot.posts() == []
    assert "channel" in bot.reasons(day(1))
    bot.channel_is(V, "Real Podcast Channel")
    bot.play_day(day(2))
    assert bot.kinds(d=day(2)) == [W]


def test_PS8_the_warmup_lane_writes_the_record_that_posting_needs(bot):
    made, job = render(bot)
    item = bot.list_item(url=V)
    acct, picked = bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
    job(acct, picked)
    assert record(bot, made[0]) == (item["person"], V, *POLICY)
    bot.play_day(day(1))
    (post,) = bot.posts()
    assert (post["clip"], post["campaign"]) == (made[0], "")


def test_PS8_the_warmup_lane_refuses_an_item_without_evidence(bot):
    _made, job = render(bot)
    bot.list_item(url=V)
    (item,), _ = bot.warmup.load_items(bot.cfg, bot.now)
    bot.items[0].update(permission_url="", permission_quote="")
    bot._write_list()
    items, skipped = bot.warmup.load_items(bot.cfg, bot.now)
    assert items == [] and "permission" in " ".join(skipped)
    assert bot.warmup.pick_job(bot.conn, bot.cfg, bot.now) is None
    bare = dataclasses.replace(item, permission_url="", permission_quote="")
    job(bot.cfg.accounts[0], bare)
    bot.play_day(day(1))
    assert bot.posts() == []


@seed(SEED)
@props(30)
@given(blank=st.dictionaries(st.sampled_from(["person", "url", "permission_url", "permission_quote"]),
                             st.sampled_from(["", " ", "\n", "\t  "]), max_size=4))
def test_PS8_property_posted_exactly_when_the_record_is_complete(blank):
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp)) as bot:
        bot.add_warmup(person=blank.get("person", "Joe Rogan"), url=blank.get("url", V),
                       evidence=(blank.get("permission_url", POLICY[0]), blank.get("permission_quote", POLICY[1])))
        bot.play_day(day(1), step=10)
        assert len(bot.posts()) == (0 if blank else 1)


# ================================================================================================ PS9 account brand
def add_of(bot, account_id: str, person: str, channel: str | None = None) -> str:
    cid = bot.add_warmup(account_id, person=person)
    if channel:
        bot.channel_is(bot.items[-1]["url"], channel)
    return cid


@pytest.fixture
def pebblo(tmp_path):
    with world(tmp_path, [PEBBLO]) as b:
        yield b


def test_PS9_1_the_wrong_creator_is_not_posted(pebblo):
    for _ in range(2):
        add_of(pebblo, SS, "MrBeast Gaming", "MrBeast Gaming")
    pebblo.play_day(day(1))
    assert pebblo.posts() == []
    assert "pebblo" in pebblo.reasons(day(1), SS).replace(SS, "")


def test_PS9_2_the_right_creator_is_picked(pebblo):
    for _ in range(3):
        add_of(pebblo, SS, "MrBeast Gaming", "MrBeast Gaming")
    own = [add_of(pebblo, SS, "Pebblo", "Pebblo") for _ in range(2)]
    pebblo.play_day(day(1))
    assert sorted(p["clip"] for p in pebblo.posts()) == own


def test_PS9_3_an_account_without_a_limit_takes_both_creators(bot):
    both = {add_of(bot, A, "Joe Rogan"), add_of(bot, A, "Theo Von")}
    bot.play_day(day(1))
    assert {p["clip"] for p in bot.posts()} == both
    assert_spaced(bot.posts())


@pytest.mark.parametrize("channel", ["Some Fan Clips", None], ids=["another channel", "channel never checked"])
def test_PS9_pebblo_on_a_channel_that_is_not_known_to_be_theirs(pebblo, channel):
    """Clarification PS9: only videos from the creator's own channels qualify."""
    add_of(pebblo, SS, "Pebblo", channel)
    pebblo.play_day(day(1))
    assert pebblo.posts() == []
    assert "channel" in pebblo.reasons(day(1), SS)


@seed(SEED)
@props(20)
@given(clips=st.lists(st.tuples(st.sampled_from(["Pebblo", "MrBeast Gaming", "Dream"]),
                                st.sampled_from(["Pebblo", "Some Fan Clips", "Dream", None])), min_size=1, max_size=6))
def test_PS9_property_only_the_creator_from_their_own_channel(clips):
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), [PEBBLO]) as bot:
        own = [cid for person, channel in clips
               for cid in [add_of(bot, SS, person, channel)] if person == channel == "Pebblo"]
        bot.play_day(day(1), step=10)
        posted = [p["clip"] for p in bot.posts()]
        assert set(posted) <= set(own)
        assert len(posted) == min(2, len(own))


# ================================================================================================ copyright stop (PS6, PS8)
class StudioPage:
    """The upload page of YouTube Studio with nothing on it but the status line."""

    def __init__(self, status: str) -> None:
        self.status = status

    def locator(self, *_a, **_k):
        return self

    first = property(lambda self: self)

    def count(self) -> int:
        return 1

    def is_visible(self, *_a, **_k) -> bool:
        return True

    def inner_text(self, *_a, **_k) -> str:
        return self.status

    text_content = inner_text

    def wait_for_timeout(self, *_a) -> None:
        pass


@pytest.fixture
def studio(tmp_path, monkeypatch):
    """The real post() and the real wait for Studio's checks. Only the browser steps around them are replaced.
    `published` holds the videos for which the Publish button was reached."""
    from autoclip.post import youtube
    from autoclip.types import Campaign  # noqa: F401  the package is imported before the clock is faked

    with world(tmp_path, real_post=True) as b:
        b.status, b.uploads, b.published = {}, [], []

        def upload_short(_ctx, _page, *, video, mark_unknown, clean_checks_only=False, **_k):
            name = Path(video).stem
            b.uploads.append((name, Path(video).read_bytes()))
            if clean_checks_only:
                ticks = iter(range(0, 10**6, 30))
                youtube.wait_clean_checks(StudioPage(b.status.get(name, "Checks complete. No issues found.")), None,
                                          limit_seconds=600, clock=lambda: next(ticks), sleep=lambda _s: None)
            mark_unknown()
            b.published.append(name)
            vid = f"studio{len(b.published):05d}"
            return youtube.Outcome(post_url=f"https://www.youtube.com/shorts/{vid}", post_id=vid, notes=[])

        monkeypatch.setattr(youtube, "upload_short", upload_short)
        yield b


NOTICES = ["Checks complete. Copyright claim found.", "Checks complete. Copyright-protected content found. Video blocked.",
           "Checks complete. Copyright strike."]


def test_copyright_control_a_clean_warmup_is_published(studio):
    cid = studio.add_warmup()
    studio.play_day(day(1))
    assert studio.published == [cid] and studio.kinds() == [W]
    assert studio.conn.execute("SELECT status FROM posts").fetchone()[0] == "published"


@pytest.mark.parametrize("notice", NOTICES, ids=["claim", "block", "strike"])
def test_copyright_notice_before_publishing(studio, notice):
    """The clip stays unpublished, no other warm-up goes out, paid posts go on, the owner is told, nothing is altered.
    A strike is also the normal stop of the whole account: no post of any kind for 48 hours, then half volume."""
    first = studio.add_warmup()
    before = Path(studio.db.get_clip(studio.conn, first).path).read_bytes()
    studio.status[first] = notice
    stock(studio, warmups=6, paid=4)
    for n in (3, 4, 5):
        studio.play_day(day(n))
    assert first not in studio.published
    days = [studio.kinds(d=day(n)) for n in (3, 4, 5)]
    if "strike" in notice:
        assert days[:2] == [[], []] and W not in days[2]
        studio.play_day(day(6))
        assert studio.kinds(d=day(6)) == [P], "paid posts come back after the stop"
    else:
        assert days == [[], [P], [P]]
    assert NO_WARMUP.search(studio.reasons(day(4)))
    assert studio.uploads.count((first, before)) == 1 and [u[0] for u in studio.uploads].count(first) == 1, \
        "a clip with a copyright match is neither altered nor tried again"
    assert "warm-ups stopped" in studio.owner_was_told() and A in studio.owner_was_told()


@pytest.mark.parametrize("line, problem", [*((n, True) for n in NOTICES), ("Checks complete. No issues found.", False),
                                           ("Checking 40% ... 3 minutes left", False), ("", False)])
def test_copyright_notice_is_read_from_the_status_line(line, problem):
    from autoclip.post.youtube import copyright_notice

    assert copyright_notice(line) is problem


def test_copyright_checks_that_never_finish_do_not_publish(studio):
    cid = studio.add_warmup()
    studio.status[cid] = "Checking 40% ... 3 minutes left"
    studio.play_day(day(1))
    assert studio.published == [] and studio.posts() == []


def test_copyright_block_after_publishing(bot):
    """A warm-up that was public and no longer plays: no more warm-ups on that account, paid posts go on (PS6)."""
    stock(bot, warmups=8, paid=4)
    bot.play_day(day(2))
    first = bot.posts()[0]
    assert bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now) == [], "a video that plays is no reason to stop"
    bot.youtube.state[first["url"][-11:]] = "blocked"
    bot.go(day(3), "02:00")
    assert bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now) == [A]
    for n in (3, 4, 5):
        bot.play_day(day(n))
    assert [bot.kinds(d=day(n)) for n in (3, 4, 5)] == [[], [P], [P]]
    assert NO_WARMUP.search(bot.reasons(day(3)))
    assert "warm-ups stopped" in bot.owner_was_told()


def test_copyright_a_site_that_is_down_is_not_a_block(bot):
    stock(bot, warmups=4)
    bot.play_day(day(1))
    for p in bot.posts():
        bot.youtube.state[p["url"][-11:]] = "down"
    bot.go(day(2), "02:00")
    assert bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now) == []
    bot.play_day(day(2))
    assert bot.kinds(d=day(2)) == [W, W]


@pytest.mark.parametrize("strike, day4, day5", [(False, [P], [P]), (True, [], [])], ids=["claim", "strike"])
def test_copyright_notice_the_owner_reports(tmp_path, strike, day4, day5):
    """A claim that leaves the video up is entered by hand. It stops warm-ups on that account only. A strike is also the
    normal stop of the whole account (48 hours)."""
    from autoclip import cli

    with world(tmp_path, TWO_ACCOUNTS) as bot:
        stock(bot, warmups=2, paid=6)
        stock(bot, warmups=2, account_id="yt_clips3")
        bot.go(day(4), "00:00")
        cli.main(["warmups", "--stop", A, "--reason", "copyright claim in Studio", *(["--strike"] if strike else [])])
        for n in (4, 5):
            bot.play_day(day(n))
        assert [bot.kinds(A, day(n)) for n in (4, 5)] == [day4, day5]
        assert W in bot.kinds("yt_clips3", day(4)), "the other account is not concerned"


# ================================================================================================ accounts without a schedule
def test_unscheduled_accounts_keep_their_pacing_and_post_paid_only(tmp_path):
    """No schedule_start: the old limits (YouTube 1 a day on days 0 to 2, Instagram nothing on days 0 to 2) and no
    warm-ups, even with warm-ups lying ready for the account."""
    created = day(1).isoformat()
    accounts = [account("yt_old_rules", schedule_start=None, created_at=created),
                account("ig_old_rules", schedule_start=None, created_at=created, platform="instagram")]
    with world(tmp_path, accounts) as bot:
        for a in accounts:
            for _ in range(3):
                bot.add_warmup(a["id"], platform=a["platform"])
            for _ in range(8):
                bot.add_paid(platform=a["platform"])
        for n in range(1, 6):
            bot.play_day(day(n))
        assert {p["kind"] for p in bot.posts()} == {P}
        assert [bot.kinds("yt_old_rules", day(n)) for n in (1, 2, 3)] == [[P]] * 3
        assert all(1 <= len(bot.kinds("yt_old_rules", day(n))) <= 2 for n in (4, 5))
        assert [bot.kinds("ig_old_rules", day(n)) for n in (1, 2, 3)] == [[]] * 3
        assert [bot.kinds("ig_old_rules", day(n)) for n in (4, 5)] == [[P]] * 2
        assert "phase" not in bot.plan("yt_old_rules")


def test_the_old_new_account_limits_do_not_apply_with_a_schedule(tmp_path):
    """Created on the very day the schedule starts: 2 posts on day 1 all the same, on each of two accounts."""
    accounts = [account(a, created_at=day(1).isoformat()) for a in (A, B)]
    with world(tmp_path, accounts) as bot:
        for a in accounts:
            stock(bot, warmups=3, account_id=a["id"])
        bot.play_day(day(1))
        assert [bot.kinds(a["id"]) for a in accounts] == [[W, W]] * 2


def test_the_old_instagram_limit_does_not_apply_with_a_schedule(tmp_path):
    """Created on schedule day 4: the old rule kept an Instagram account silent for three days, the schedule does not."""
    with world(tmp_path, [account(IG, platform="instagram", created_at=day(4).isoformat())]) as bot:
        for _ in range(3):
            bot.add_paid(platform="instagram")
        bot.play_day(day(4))
        assert bot.kinds(IG) == [P]


# ================================================================================================ WU1 to WU3: Instagram warm-ups & unsupported platforms
def _install_ig_yt_uploaders(monkeypatch, bot, *, ig_refuse_warmups: str | None = None):
    """Replace only the YouTube and Instagram site uploaders in a real_post=True world, recording check flags."""
    from autoclip.post import instagram, youtube
    from autoclip.post.browser import StepError

    recorded: list[tuple[str, str, bool]] = []
    published: list[tuple[str, str]] = []

    def upload_short(_ctx, _page, *, video, mark_unknown, clean_checks_only=False, **_k):
        name = Path(video).stem
        recorded.append(("youtube", name, bool(clean_checks_only)))
        mark_unknown()
        published.append(("youtube", name))
        vid = f"ytwu{len(published):05d}"
        return youtube.Outcome(post_url=f"https://www.youtube.com/shorts/{vid}", post_id=vid, notes=[])

    def upload_reel(_ctx, _page, *, video, mark_unknown, require_copyright_check=False, **_k):
        name = Path(video).stem
        recorded.append(("instagram", name, bool(require_copyright_check)))
        if require_copyright_check and ig_refuse_warmups:
            raise StepError(f"{instagram.REFUSED_COPYRIGHT} {ig_refuse_warmups}")
        mark_unknown()
        published.append(("instagram", name))
        vid = f"IGWU{len(published):05d}A"
        return instagram.Outcome(post_url=f"https://www.instagram.com/reel/{vid}/", post_id=vid, notes=[])

    monkeypatch.setattr(youtube, "upload_short", upload_short)
    monkeypatch.setattr(instagram, "upload_reel", upload_reel)
    return recorded, published


def test_an_instagram_account_gets_warmups_checked_before_publishing(tmp_path, monkeypatch):
    """WU1 to WU3: Instagram next to a YouTube account follows the warm-up schedule on days 1 and 4, checks
    every warm-up before publishing, reports no unsupported-platform reason in the plan, and leaves YouTube unaffected."""
    accounts = [account(), account(IG, platform="instagram", handle="ig_clips3")]
    with world(tmp_path, accounts, real_post=True) as bot:
        recorded, _published = _install_ig_yt_uploaders(monkeypatch, bot)
        bot.list_item(accounts=(IG,))
        bot.go(day(1))
        picked = bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert picked is not None and picked[0].id == IG, f"expected a warm-up job for Instagram under WU1, got {picked!r}"

        ig_warmups: set[str] = set()
        yt_warmups: set[str] = set()
        for _ in range(4):
            yt_warmups.add(bot.add_warmup(A, platform="youtube"))
            ig_warmups.add(bot.add_warmup(IG, platform="instagram"))
        ig_paid = {bot.add_paid(platform="instagram") for _ in range(4)}
        for _ in range(4):
            bot.add_paid(platform="youtube")

        for n in (1, 4):
            bot.play_day(day(n))
            reasons = bot.reasons(day(n), IG)
            assert not UNSUPPORTED_PLATFORM.search(reasons), reasons
            assert not NO_WARMUP.search(reasons), reasons

        assert bot.plan(IG)["phase"] == "mixed"
        assert [bot.kinds(IG, day(n)) for n in (1, 4)] == [[W, W], [W, P]]
        assert bot.kinds(A, day(1)) == [W, W] and bot.kinds(A, day(4)) == [W, P]

        ig_warm_calls = [checked for plat, cid, checked in recorded if plat == "instagram" and cid in ig_warmups]
        ig_paid_calls = [checked for plat, cid, checked in recorded if plat == "instagram" and cid in ig_paid]
        yt_warm_calls = [checked for plat, cid, checked in recorded if plat == "youtube" and cid in yt_warmups]
        assert len(ig_warm_calls) == 3 and all(ig_warm_calls), f"every Instagram warm-up must run copyright check: {recorded}"
        assert len(ig_paid_calls) == 1 and not any(ig_paid_calls), f"paid Instagram clip should not force warm-up check: {recorded}"
        assert len(yt_warm_calls) == 3 and all(yt_warm_calls), f"YouTube warm-ups next to Instagram must stay checked: {recorded}"


def test_an_instagram_warmup_refusal_keeps_paid_post_and_youtube_unaffected(tmp_path, monkeypatch):
    """WU3 + PS6: when Instagram's pre-publish copyright check refuses a warm-up on day 4, nothing is published
    for that warm-up, Instagram's paid post keeps its target, the plan explains the empty warm-up slot,
    and the YouTube account next to it is unaffected."""
    accounts = [account(), account(IG, platform="instagram", handle="ig_clips3")]
    with world(tmp_path, accounts, real_post=True) as bot:
        recorded, published = _install_ig_yt_uploaders(
            monkeypatch, bot, ig_refuse_warmups="Copyright claim detected on audio"
        )
        for _ in range(3):
            bot.add_warmup(A, platform="youtube")
            bot.add_warmup(IG, platform="instagram")
        for _ in range(4):
            bot.add_paid(platform="instagram")
            bot.add_paid(platform="youtube")

        bot.play_day(day(4))

        assert bot.kinds(IG, day(4)) == [P], "PS6: Instagram paid post keeps its day-4 target after warm-up refusal"
        assert bot.warmup.stopped(bot.conn, IG), "Instagram warm-ups must stop after a copyright claim before publishing"
        assert NO_WARMUP.search(bot.reasons(day(4), IG)), bot.reasons(day(4), IG)
        assert "warm-ups stopped" in bot.owner_was_told() and IG in bot.owner_was_told()
        assert any(plat == "instagram" and checked for plat, _cid, checked in recorded), recorded
        assert not any(plat == "instagram" and cid.startswith("w") for plat, cid in published), published
        assert bot.kinds(A, day(4)) == [W, P], "the YouTube account next to Instagram is not concerned"
        assert not bot.warmup.stopped(bot.conn, A)


def test_an_unsupported_platform_gets_no_warmup_and_the_plan_says_why(tmp_path):
    """WU1 + PS6: a platform outside youtube, tiktok and instagram gets no warm-up made or posted, the plan says
    why, its paid posts keep their own target, and a YouTube account next to it is not concerned."""
    OTHER = "x_clips1"
    with world(tmp_path, [account(), account(OTHER, platform="x")]) as bot:
        bot.list_item(accounts=(OTHER,))
        bot.go(day(1))
        assert bot.warmup.pick_job(bot.conn, bot.cfg, bot.now) is None, "a warm-up was made for an unsupported platform"
        bot.campaign("cr-x", platforms=["youtube", "x"], cpm_by_platform={"youtube": 3.0, "x": 3.0})
        for a, platform in ((A, "youtube"), (OTHER, "x")):
            for _ in range(4):
                bot.add_warmup(a, platform=platform)
        for _ in range(6):
            bot.add_paid("cr-x", platform="x")
        for n in (1, 4):
            bot.play_day(day(n))
            assert UNSUPPORTED_PLATFORM.search(bot.reasons(day(n), OTHER)), bot.reasons(day(n), OTHER)
        assert [bot.kinds(OTHER, day(n)) for n in (1, 4)] == [[], [P]]
        assert bot.kinds(A, day(1)) == [W, W] and W in bot.kinds(A, day(4))
