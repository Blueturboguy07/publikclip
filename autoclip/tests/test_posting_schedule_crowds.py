"""Posting schedule: the guards around the warm-ups when there are several things at once.

Written from the rules (the owner's spec of 2026-12-22, docs/INVARIANTS.md section PS, the headings and docstrings of
test_posting_schedule_guards.py). No product source was read. The nine groups are those of the guards file; there one post,
one clip, one claim or one bad entry is looked at, here 2 to 5 of mixed kinds, in any order, on one account and on several.

What is expected comes from a small model beside each group, which always says whether its rule is an ANY or an ALL:
  1. copyright text         clean when ALL parts of the text are clean; the clips of an account are judged one by one
  2. one bad thing          ANY number of bad entries, damaged clips and faulty accounts: the good ones go on
  3. the paid post first    a warm-up waits while ANY paid post waits for its submission
  4. a long upload          public when ALL of hours, pause, stop and hold allow it at the click
  5. campaign clips         a warm-up needs ALL of its records to be free of a campaign
  6. stock                  a clip is stock when ALL checks pass, counted for each account on its own
  7. slow checks            ALL waits hold at once: 1 hour for the account, 6 hours for each clip
  8. listed twice           ANY post of the moment uses it up, for every account
  9. a restart after a claim ANY claim, block or strike stops its account, and only its account
"""
from __future__ import annotations

import random
import subprocess
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given, seed, strategies as st

from loopkit import _patch_everywhere
from schedulekit import A, GAP, account, day, video_url
from test_posting_schedule_guards import (E3, FAULTS, LATER, LONG_DAY, NO_STRIKE, NOT_CLEAN, Uploads, assert_still_a_campaign_clip,
                                          bad_entry, every_step, footage, from_outside, lane_raises, minutes, on_air, play_until, post_all_day,
                                          studio_world, submitted, waits_for_clean_checks)  # noqa: F401
from test_posting_schedule_ps4_ps9 import NO_WARMUP, SEED, props, stock
from test_posting_schedule_recovery import (BLOCK, C, CHECKING, CLAIM, CLEAN, STRIKE, UNCLEAR_LINE, Channel, Maker, Mortal,  # noqa: F401
                                            assert_the_channel_is_in_order, dies, made, pass_once, restart, run_days, world)

W, P = "warmup", "paid"
D4, D5 = "yt_clips6", "yt_clips7"
FLEET = [A, C, E3, D4]


@pytest.fixture(autouse=True)
def the_same_times_every_run(monkeypatch):
    """Posting times are drawn from the operating system, which no seed of a test reaches. Here they come from the generator
    that every world seeds."""
    monkeypatch.setattr(random, "SystemRandom", lambda *_a: random._inst)


def crowd(kinds, low: int = 2, high: int = 5):
    return st.lists(st.sampled_from(list(kinds)), min_size=low, max_size=high)


def temp_world(open_world=None, accounts=None):
    """A world in a folder of its own, for one generated example."""
    class Opened:
        def __enter__(self):
            self.tmp = tempfile.TemporaryDirectory()
            self.world = (open_world or world)(Path(self.tmp.__enter__()), accounts)
            return self.world.__enter__()

        def __exit__(self, *exc):
            try:
                return self.world.__exit__(*exc)
            finally:
                self.tmp.__exit__(*exc)

    return Opened()


def write_items(bot, items) -> None:
    bot.items[:] = items
    bot._write_list()


def owner(*words: str) -> None:
    from autoclip import cli

    assert cli.main(["warmups", *words]) in (0, None)


def is_stopped(bot, who: str) -> bool:
    return bool(bot.warmup.stopped(bot.conn, who))


def told_about(bot, who: str) -> bool:
    return any("warm-ups stopped" in line and who in line for line in bot.owner_was_told().splitlines())


def as_wanted(bot, who: str, got: list, want: list, n: int = 1, waits: int = 0) -> bool:
    """Posting times are drawn at random: the last post of day n may be missing when 180 minutes and the drawn delay no longer
    fit between the one before it and the end of the active hours (PS4), nor do `waits` hours for slow checks. Everything else
    has to be there, in this order."""
    if got == want:
        return True
    acct = next(a for a in bot.cfg.accounts if a.id == who)
    closes = bot.when(day(n), str(acct.active_hours).split("-")[-1].strip()) if "-" in str(acct.active_hours) else bot.when(day(n), "21:00")
    last = [p["at"] for p in bot.posts(who, day(n))][-1:]
    return len(want) > 1 and got == want[:-1] and bool(last) and last[0] + GAP + minutes(60 + 60 * waits) > closes


FIRST = ["The pilot", "Her coach", "A stranger", "The chef", "My rival", "The judge", "One nurse", "The miner"]
THEN = ["burned the only map", "sold the winning ticket", "ran back into the storm", "kept the letter for decades",
        "refused every medal", "opened the wrong door"]


def fresh_item(bot, who, **k) -> dict:
    """A reviewed item that is not rendered yet, with a title that no other item resembles."""
    n = len(bot.items)
    return bot.list_item(accounts=(who,) if isinstance(who, str) else who, title=f"{FIRST[n % 8]} {THEN[(n // 8 + n) % 6]}", **k)


# ================================================================================================ 1. copyright text
# ALL parts have to be clean. One notice, one strike or one check that still runs is enough to hold the video back.
CLEAN_PARTS = ["Copyright: No issues found", "Community guidelines: No issues found"]
STRIKES = ["Community guidelines: 1 strike", "Copyright strike", "Your channel has a community guidelines strike"]


@pytest.mark.parametrize("parts", [
    ["Copyright: No issues found", "Community guidelines: No issues found", "Video blocked in 12 countries"],
    ["Copyright claim found", "Copyright: No issues found", "Community guidelines: No issues found"],
    ["No strike", "No issues found", "Match found in your video", "No issues found"],
    ["Copyright: No issues found", CHECKING],
    ["No strike", "Copyright strike"],
    ["No copyright strike", "Community guidelines: 1 strike", "Copyright: No issues found"],
    ["Copyright: No issues found, claimed by a music label", "Copyright: No issues found"],
], ids=["the notice is last", "the notice is first", "in the middle", "one check still runs", "no strike, then a strike",
        "a strike in the middle", "in the first of two results"])
def test_1_one_bad_part_among_good_ones_is_not_clean(parts):
    assert waits_for_clean_checks("Checks complete. " + ". ".join(parts)) == "held back"


@pytest.mark.parametrize("bad", ["Video blocked in 12 countries", "Claimed by a music label", "Match found in your video", CHECKING])
def test_1_a_clean_copyright_result_does_not_hide_what_stands_before_it_on_the_line(bad):
    assert waits_for_clean_checks(f"Checks complete. {bad}. Copyright: No issues found") == "held back"


def test_1_control_two_clean_results_are_clean():
    assert waits_for_clean_checks("Checks complete. " + ". ".join(CLEAN_PARTS)) == "clean"


@pytest.mark.parametrize("glues", [["\n"], [", ", " - "], [". ", ", "]],
                         ids=["each on its line", "on one line", "sentences on one line"])
@seed(SEED)
@props(400)
@given(parts=crowd([*CLEAN_PARTS * 4, *NO_STRIKE, *STRIKES, "Copyright claim found", "Video blocked in 12 countries",
                    "Match detected", "Claimed by a music label", CHECKING]),
       data=st.data(), case=st.sampled_from([str, str.upper, str.lower]))
def test_1_property_clean_only_when_all_parts_are(glues, parts, data, case):
    text = parts[0] + "".join(data.draw(st.sampled_from(glues)) + part for part in parts[1:])
    verdict = waits_for_clean_checks(case(f"Checks complete. {text}"))
    if not all(p in CLEAN_PARTS or p in NO_STRIKE for p in parts):
        assert verdict == "held back"
    elif set(parts) == set(CLEAN_PARTS):  # what "no strike" is worth without a copyright result is not ruled on
        assert verdict == "clean"


ANSWERS = {"clean": CLEAN, "claim": CLAIM, "block": BLOCK, "unclear": UNCLEAR_LINE, "still checking": CHECKING,
           "clean lines, then a claim": "Checks complete. Copyright: No issues found. Community guidelines: No issues found. "
                                        "Copyright claim found."}
STOPPING = ("claim", "block", "clean lines, then a claim")


def judged(answers) -> tuple[list[int], bool]:
    """One account on day 1, its clips in the order of the list: which ones are published, and whether the warm-ups stop.
    Two a day. A claim or block ends it, an unclear or unfinished check costs only that clip."""
    out = []
    for i, answer in enumerate(answers):
        if len(out) == 2:
            break
        if answer in STOPPING:
            return out, True
        if answer == "clean":
            out.append(i)
    return out, False


def day_of_answers(open_world, plans: dict[str, list[str]], fleet) -> None:
    with temp_world(open_world, [account(a, active_hours="06:00-23:59") for a in fleet]) as bot:
        ch, clips = Channel(bot), {who: [] for who in plans}
        for i in range(max(map(len, plans.values()))):  # the clips of the accounts alternate in the list
            for who, answers in plans.items():
                if i < len(answers):
                    clips[who].append(bot.add_warmup(who))
                    ch.next[clips[who][-1]] = [ANSWERS[answers[i]]] * 100
        bot.go(day(1), "05:50")
        play_until(bot, bot.when(day(1), "23:58"), step=15)
        for who, answers in plans.items():
            published, stops = judged(answers)
            assert as_wanted(bot, who, on_air(ch, who), [clips[who][i] for i in published],
                             waits=answers.count("still checking")), f"{who}: {on_air(ch, who)} of {plans}"
            assert is_stopped(bot, who) == stops == told_about(bot, who), f"{who} of {plans}"
        assert_the_channel_is_in_order(bot, ch)


@pytest.mark.parametrize("answers", [
    ["clean", "claim", "clean", "clean"], ["unclear", "claim", "clean"], ["still checking", "block", "clean"],
    ["unclear", "still checking", "clean", "unclear", "clean"], ["claim", "claim", "clean"],
    ["clean lines, then a claim", "clean", "clean"],
], ids=" then ".join)
def test_1_the_clips_of_one_account_are_judged_one_by_one(studio_world, answers):
    day_of_answers(studio_world, {A: answers, C: ["clean", "clean"]}, [A, C])


@seed(SEED)
@props(14)
@given(first=crowd(ANSWERS, 2, 4), second=crowd(ANSWERS, 1, 4), third=crowd(ANSWERS, 1, 3), fleet=st.permutations([A, C, E3]))
def test_1_property_each_clip_and_each_account_gets_its_own_verdict(studio_world, first, second, third, fleet):
    day_of_answers(studio_world, {A: first, C: second, E3: third}, fleet)


# ================================================================================================ 2. one bad thing stops no account
# ANY number of bad entries and faults may be there: each good entry and each healthy account goes on as if it were alone.
BAD_ENTRIES = {"accounts is a number": lambda: bad_entry(accounts=7), "accounts is a mapping": lambda: bad_entry(accounts={A: C}),
               "accounts is nested": lambda: bad_entry(accounts=[A, [C]]),
               "no evidence": lambda: bad_entry(permission_url="", permission_quote=""),
               "a broken link": lambda: bad_entry(url="http://[broken"), "the end before the start": lambda: bad_entry(start=130, end=100),
               "no person": lambda: bad_entry(person=None), "a number": lambda: 7, "a sentence": lambda: "just a sentence",
               "a list": lambda: [bad_entry()]}


def list_with(bot, kinds) -> dict[str, list[str]]:
    """Writes the list: an account id stands for a good entry with its clip, anything else is a bad entry. Returns the good
    clips of each account in the order of the list."""
    clips, entries = {who: [] for who in FLEET}, []
    for kind in kinds:
        if kind in FLEET:
            clips[kind].append(bot.add_warmup(kind))
            entries.append(bot.items[-1])
        else:
            entries.append(BAD_ENTRIES[kind]())
    write_items(bot, entries)
    return clips


def assert_only_the_good_entries_count(bot, kinds, clips) -> None:
    good, bad = [k for k in kinds if k in FLEET], [k for k in kinds if k not in FLEET]
    items, skipped = bot.warmup.load_items(bot.cfg, bot.now)
    assert len(items) == len(good), f"{len(items)} items read from {kinds}"
    assert len(skipped) == len(bad), f"every bad entry is reported, {kinds}: {skipped}"
    post_all_day(bot, 1, step=20)
    for who in bot.cfg.accounts:
        got = [p["clip"] for p in bot.posts(who.id)]
        assert as_wanted(bot, who.id, got, clips[who.id][:2]), f"{who.id} posted {got} of {clips[who.id]} with {kinds}"


def test_2_bad_entries_at_both_ends_and_in_the_middle(tmp_path):
    with world(tmp_path, [account(), account(C)]) as bot:
        kinds = ["accounts is nested", A, "a broken link", C, "a number", "no evidence", C, A, "accounts is a mapping"]
        assert_only_the_good_entries_count(bot, kinds, list_with(bot, kinds))


@seed(SEED)
@props(35)
@given(kinds=st.lists(st.sampled_from([A, C] * 5 + list(BAD_ENTRIES)), min_size=3, max_size=9))
def test_2_property_every_good_entry_counts_whatever_stands_around_it(kinds):
    with temp_world(accounts=[account(), account(C)]) as bot:
        assert_only_the_good_entries_count(bot, kinds, list_with(bot, kinds))


def spoil_clip(bot, cid: str, how: str) -> None:
    table, column, value = {"a damaged moment": ("warmups", "moment_json", "{broken"),
                            "a moment of another shape": ("warmups", "moment_json", '[7, "x", null]'),
                            "a damaged clip": ("clips", "json", "{broken"),
                            "a source that is no link": ("warmups", "source_url", "http://[broken")}[how]
    bot.conn.execute(f"UPDATE {table} SET {column}=? WHERE {'clip_id' if table == 'warmups' else 'id'}=?", (value, cid))
    bot.conn.commit()


DAMAGE = [f for f in FAULTS if f != "the lane raises"]
MOMENTS = ["a damaged moment", "a moment of another shape"]


@pytest.mark.parametrize("how", DAMAGE)
def test_2_a_damaged_clip_first_and_last_hides_no_good_one_of_the_same_account(tmp_path, how):
    with world(tmp_path) as bot:
        clips = [bot.add_warmup() for _ in range(4)]
        spoil_clip(bot, clips[0], how)
        spoil_clip(bot, clips[3], how)
        post_all_day(bot, 1)
        got = [p["clip"] for p in bot.posts()]
        assert as_wanted(bot, A, got, clips[1:3]), f"{got} of {clips}, the first and the last are damaged"


@pytest.mark.parametrize("how", DAMAGE)
def test_2_a_damaged_clip_among_good_ones_is_reported(tmp_path, capsys, how):
    """By its id in the owner's list, the digest or the logs, or as a failure of the warm-ups of the account."""
    from autoclip import digest

    with world(tmp_path) as bot:
        clips = [bot.add_warmup() for _ in range(5)]
        for cid in (clips[1], clips[3]):
            spoil_clip(bot, cid, how)
        post_all_day(bot, 1)
        capsys.readouterr()
        owner()
        said = capsys.readouterr().out + digest.build(bot.conn, bot.cfg) + "".join(
            f.read_text(errors="replace") for f in (bot.home / "logs").rglob("*") if f.is_file())
        assert "warm-ups failed" in said or all(cid in said for cid in (clips[1], clips[3])), "nobody was told of the damaged clips"


@pytest.mark.parametrize("own", [False, True], ids=["other accounts", "also the account of a damaged moment"])
@seed(SEED)
@props(20)
@given(stocks=st.lists(crowd(["good", "good", *DAMAGE], 2, 4), min_size=2, max_size=4), raises=st.sets(st.integers(0, 3), max_size=2),
       fleet=st.permutations(FLEET), n=st.sampled_from([1, 4]))
def test_2_property_healthy_accounts_and_good_clips_go_on(own, stocks, raises, fleet, n):
    """Several accounts, each with good and damaged clips in any order, some with a lane that raises. The post plan speaks for
    all of them, every account has its paid post, every good clip has its slot. `own` False asks this of the warm-ups of an
    account with a damaged moment not: that is the claim of the test above and of `own` True, in one place each."""
    fleet = fleet[:len(stocks)]
    with temp_world(accounts=[account(a) for a in fleet]) as bot:
        good = {}
        for who, clips in zip(fleet, stocks):
            ids = [bot.add_warmup(who) for _ in clips]
            for cid, how in zip(ids, clips):
                if how != "good":
                    spoil_clip(bot, cid, how)
            good[who] = [cid for cid, how in zip(ids, clips) if how == "good"]
        stock(bot, paid=3 * len(fleet))
        broken = {fleet[i] for i in raises if i < len(fleet)}
        for who in broken:
            lane_raises(bot, who)
        bot.go(day(n), "12:00")
        rows = {r["account"]: r["reason"] for r in bot.loop.plan_posts(bot.conn, bot.cfg, bot.now)}
        assert set(rows) == set(fleet)
        for who in fleet:
            if n == 1 and not good[who] and who not in broken:
                assert NO_WARMUP.search(rows[who].lower()), rows
        post_all_day(bot, n, step=20)
        for who in fleet:
            warm = [p["clip"] for p in bot.posts(who) if p["kind"] == W]
            if n == 4:
                assert as_wanted(bot, who, bot.kinds(who), [W] * len(warm) + [P], n), f"the paid post of {who}, raising: {broken}"
            if who not in broken and (own or not {*MOMENTS} & {*stocks[fleet.index(who)]}):
                assert as_wanted(bot, who, warm, good[who][:2 if n == 1 else 1], n), f"{who} in {dict(zip(fleet, stocks))}"


# "A copyright claim, block or strike on ANY warm-up stops all warm-ups on that account": no video hides another one.
VIDEOS = ["public", "blocked", "down", "the look fails", "the check breaks", "no link", "a broken link", "a paid clip, blocked"]


def publish(bot, who: str, state: str, when) -> str:
    """A post of an earlier day in this state. Returns its video id."""
    cid = bot.add_paid() if state.startswith("a paid clip") else bot.add_warmup(who)
    bot.already_posted(cid, who, when)
    vid = bot.conn.execute("SELECT post_url FROM posts WHERE clip_id=?", (cid,)).fetchone()[0][-11:]
    if state in ("no link", "a broken link"):
        bot.conn.execute("UPDATE posts SET post_url=? WHERE clip_id=?", (None if state == "no link" else "http://[broken", cid))
        bot.conn.commit()
    bot.youtube.state[vid] = {"blocked": "blocked", "a paid clip, blocked": "blocked", "down": "down"}.get(state, "public")
    if state == "the check breaks":
        from autoclip import post

        check = post.public_check_detail

        def breaks(url, *a, **k):
            if vid in str(url):
                raise RuntimeError("kaputt")
            return check(url, *a, **k)

        _patch_everywhere(bot.mp, check, breaks)
    if state == "the look fails":
        handle = bot.youtube.handle

        def broken(transport, request):
            if vid in str(request.url):
                raise RuntimeError("kaputt")
            return handle(transport, request)

        bot.youtube.handle = broken
    return vid


def look_at_videos(bot, videos, looks: int = 3) -> None:
    """`videos`: (account, state), oldest first. The bot looks every hour, then exactly the accounts with a block are stopped."""
    for i, (who, state) in enumerate(videos):
        publish(bot, who, state, bot.when(day(1), "09:00") + minutes(40 * i))
    bot.go(day(1), "23:00")
    for look in range(looks):  # these videos were public before, so a block counts at once: all of them in the first look
        bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now)
        for acct in bot.cfg.accounts:
            blocked = any(who == acct.id and state == "blocked" for who, state in videos)
            assert is_stopped(bot, acct.id) == blocked == told_about(bot, acct.id), f"{acct.id} after look {look + 1} at {videos}"
        bot.clock.advance(minutes(61))


@pytest.mark.parametrize("trouble", ["the look fails", "the check breaks", "no link", "a broken link", "down"])
@pytest.mark.parametrize("where", [0, 1, 2], ids=["the block first", "the block between", "the block last"])
def test_2_videos_in_other_trouble_on_the_same_account_do_not_hide_a_block(tmp_path, trouble, where):
    states = [trouble, trouble]
    states.insert(where, "blocked")
    with world(tmp_path, [account(), account(C)]) as bot:
        look_at_videos(bot, [(A, s) for s in states] + [(C, "public")])


@seed(SEED)
@props(45)
@given(videos=st.lists(st.tuples(st.sampled_from([A, C, E3]), st.sampled_from([*VIDEOS, "blocked", "public"])), min_size=2,
                       max_size=6), fleet=st.permutations([A, C, E3]))
def test_2_property_every_block_is_seen_among_any_other_videos(videos, fleet):
    with temp_world(accounts=[account(a) for a in fleet]) as bot:
        look_at_videos(bot, videos)


# Making warm-ups. Each item has its own count: 4 answers of 403 give it up, a 429 or a bot check never does, an ordinary
# failure gives it up on its 3rd day. A refusal pauses ALL downloads for an hour. A broken cut or render: 3 tries.
class Host:
    """The video host, ffmpeg and the engine with a plan for each video: what goes wrong in its 1st, 2nd, ... turn."""

    def __init__(self, bot) -> None:
        self.bot, self.maker, self.plan, self.log = bot, Maker(bot), {}, []
        self.now_on, self.trouble = None, None
        download, command, engine = self.maker._download, subprocess.run, self.maker._engine

        def _download(template, url):
            self._turn_of(url[-11:])
            self._set("download")
            return download(template, url)

        def run(cmd, *a, **k):
            if "ffmpeg" in Path(str(cmd[0])).name.lower():
                self._set("cut")
            return command(cmd, *a, **k)

        def pipeline(*a, **k):
            self._set("render")
            return engine(*a, **k)

        from autoclip import clip

        self.maker._download = _download
        bot.mp.setattr(subprocess, "run", run)
        bot.mp.setattr(clip, "_run_pipeline", pipeline)

    def _turn_of(self, video: str) -> None:
        if self.now_on is None:
            self.now_on = video
            self.trouble = self.plan[video].pop(0) if self.plan.get(video) else None
            self.log.append((self.bot.now, video, self.trouble))
        assert self.now_on == video, "one turn is one item"

    def _set(self, step: str) -> None:
        mine = {"cut fails": ("cut", "fails"), "render fails": ("render", "fails")}.get(self.trouble, ("download", self.trouble))
        self.maker.trouble[step] = [mine[1]] * 50 if self.trouble and mine[0] == step else []

    def turn(self) -> None:
        self.now_on = self.trouble = None
        self.maker.once()

    def made(self) -> set[str]:
        return {r[0][-11:] for r in self.bot.conn.execute("SELECT source_url FROM warmups")}


def given_up(log, video: str) -> bool:
    mine = [(at, trouble) for at, v, trouble in log if v == video]
    return (sum(t == "403" for _, t in mine) >= 4 or len({at.date() for at, t in mine if t in ("fails", "half")}) >= 3)


HOSTS = {"fine": [], "403 for ever": ["403"] * 99, "403 three times": ["403"] * 3, "429 six times": ["429"] * 6,
         "a bot check five times": ["bot check"] * 5, "fails all day": ["fails"] * 3, "fails for ever": ["fails"] * 999,
         "half once": ["half"], "the cut fails once": ["cut fails"], "the render fails twice": ["render fails"] * 2,
         "403 and 429 in turn": ["403", "429"] * 3}
HOPELESS = {"403 for ever", "fails for ever"}


def three_days_of_making(bot, items, in_turn: bool = True) -> None:
    """`items`: (account, what its host does), in the order of the list. The items take turns: with k items, one that needs m
    tries has had them after k * m turns, each at most an hour and a bit after the last. `in_turn` False asks only which are
    made in the 3 days, not when. A turn comes every 31 minutes: the lane shares its place with renders and downloads."""
    host, videos, made_at = Host(bot), [], {}
    for who, kind in items:
        videos.append(fresh_item(bot, who)["url"][-11:])
        host.plan[videos[-1]] = list(HOSTS[kind])
    bot.go(day(1), "00:05")
    while bot.now < bot.when(day(4)):
        host.turn()
        for video in host.made():
            made_at.setdefault(video, bot.now)
        for video in videos:
            before = [e for e in host.log[:-1] if e[1] == video]
            assert not (host.log[-1:] and host.log[-1][1] == video and given_up(before, video)), f"asked after it was given up: {items}"
        bot.clock.advance(minutes(31))
    for (at, _, trouble), (then, *_rest) in zip(host.log, host.log[1:]):
        assert trouble not in ("403", "429", "bot check") or then - at >= minutes(60), f"asked {then - at} after a refusal, {items}"
    assert host.made() == {v for v, (_, kind) in zip(videos, items) if kind not in HOPELESS}, f"{items}"
    for video, (_, kind) in zip(videos, items):
        if in_turn and kind not in HOPELESS:
            took, fair = made_at[video] - bot.when(day(1), "00:05"), minutes(62 * len(items) * (len(HOSTS[kind]) + 1))
            assert took <= fair, f"the item '{kind}' was made after {took}, a fair share of the turns is {fair}: {items}"


REFUSALS = {"403 for ever", "403 three times", "429 six times", "a bot check five times", "403 and 429 in turn"}
ORDINARY = {"fails all day", "fails for ever", "half once"}
HOST_KINDS = {"no ordinary failures": sorted(set(HOSTS) - ORDINARY), "no refusals": sorted(set(HOSTS) - REFUSALS),
              "all kinds, in turn": sorted(HOSTS)}


@seed(SEED)
@props(25)
@given(kinds=st.lists(st.sampled_from(["healthy", "healthy", "a damaged moment", "the lane raises"]), min_size=2, max_size=4),
       fleet=st.permutations(FLEET), each=st.integers(1, 2))
def test_2_property_the_lane_makes_warmups_for_every_healthy_account(kinds, fleet, each):
    """Beside ANY number of accounts whose stock cannot be read, wherever they stand in the fleet and however little they have."""
    with temp_world(accounts=[account(a) for a in fleet[:len(kinds)]]) as bot:
        host, wanted = Host(bot), set()
        for who, kind in zip(fleet, kinds):
            if kind == "a damaged moment":
                spoil_clip(bot, bot.add_warmup(who), kind)
            elif kind == "the lane raises":
                lane_raises(bot, who)
            made_here = {fresh_item(bot, who)["url"][-11:] for _ in range(each)}
            wanted |= made_here if kind == "healthy" else set()
        for _ in range(3 * each * len(kinds)):
            host.turn()
            bot.clock.advance(minutes(31))
        assert wanted <= host.made(), f"{dict(zip(fleet, kinds))}"


@pytest.mark.parametrize("beside", [False, True], ids=["control: alone", "beside a dead link"])
@pytest.mark.parametrize("trouble", [["403"], ["429"], ["bot check"], ["render fails"] * 2], ids=["403", "429", "bot check", "render"])
def test_2_a_dead_link_does_not_use_up_the_turns_of_another_item(tmp_path, trouble, beside):
    """A's item fails once or twice and is fine after that, the link of C's item is dead. The two take turns: A has its clip in
    a few hours, not when C's item is given up on the 3rd day."""
    with world(tmp_path, [account(), account(C)]) as bot:
        host = Host(bot)
        mine = fresh_item(bot, A)["url"][-11:]
        host.plan[mine] = list(trouble)
        if beside:
            host.plan[fresh_item(bot, C)["url"][-11:]] = ["fails"] * 999
        for _ in range(12):
            host.turn()
            bot.clock.advance(minutes(31))
        assert host.made() == {mine}, f"6 hours later, turns: {Counter(video for _, video, _ in host.log)}"


@pytest.mark.parametrize("every", [5, 10, 31], ids="a turn every {} minutes".format)
@pytest.mark.parametrize("dead", [1, 2, 3], ids="{} dead".format)
def test_2_dead_links_do_not_keep_the_good_item_behind_them_waiting(tmp_path, dead, every):
    """However many links at the top of the list are dead, and however long a turn takes
    (a download that times out, a paid clip in between): the good item is made today."""
    with world(tmp_path, [account(), account(C)]) as bot:
        host = Host(bot)
        for i in range(dead):
            host.plan[fresh_item(bot, A)["url"][-11:]] = ["fails"] * 999
        good = fresh_item(bot, A)["url"][-11:]
        for _ in range(600 // every):
            host.turn()
            bot.clock.advance(minutes(every))
        assert host.made() == {good}, f"10 hours later, turns: {Counter(video for _, video, _ in host.log)}"


def test_2_refused_items_and_broken_renders_cost_only_the_hopeless_item(tmp_path):
    with world(tmp_path, [account(), account(C)]) as bot:
        three_days_of_making(bot, [(A, "403 for ever"), (C, "the render fails twice"), (A, "403 and 429 in turn"),
                                   (C, "403 three times"), (A, "fine"), (C, "429 six times")])


@pytest.mark.parametrize("kinds", HOST_KINDS)
@seed(SEED)
@props(16)
@given(data=st.data(), fleet=st.permutations([A, C, E3]))
def test_2_property_every_item_is_judged_by_its_own_failures(kinds, data, fleet):
    """Which items are made is asked in every case. That they take turns, so that none waits for the tries of the others, is
    asked in the first and in the last. The middle one has at most one link that is dead for a day or more. One broken render
    at most: the 3rd identical fault of the engine stops all rendering (docs/SELF_IMPROVE.md 4.7), which is another rule."""
    items = data.draw(st.lists(st.tuples(st.sampled_from([A, C, E3]), st.sampled_from(HOST_KINDS[kinds])), min_size=2, max_size=5).filter(
        lambda drawn: max(Counter(who for who, _ in drawn).values()) <= 3 and sum("render" in kind for _, kind in drawn) <= 1
        and (kinds != "no refusals" or sum(kind in ("fails for ever", "fails all day") for _, kind in drawn) <= 1)))
    with temp_world(accounts=[account(a) for a in fleet]) as bot:
        three_days_of_making(bot, items, in_turn=kinds != "no refusals")


# ================================================================================================ 3. the paid post first
# ANY paid post that waits for its submission holds every warm-up back. Submitted, refused, unpaid and failed posts do not
# wait, and never speak for one that does. For the kinds in MAYBE the rules do not say it: both are accepted there.
WAITS = {"waiting", "waiting, account stopped"}
FREE = {"submitted", "refused", "no campaign", "warm-up", "failed before publish"}
MAYBE = {"unknown outcome", "campaign over", "no deadline"}
PAID_ACCOUNTS = [LATER, account(E3, schedule_start=day(-10).isoformat()), account(D4, schedule_start=None),
                 account(D5, schedule_start=day(-10).isoformat())]


def earlier_post(bot, kind: str, who: str, ago: int) -> int:
    when = bot.now - minutes(ago)
    if kind == "waiting, account stopped":
        bot.stop(D5, when + timedelta(seconds=30))
        return bot.already_posted(bot.add_paid(), D5, when)
    if kind == "warm-up":
        return bot.already_posted(bot.add_warmup(who), who, when)
    if kind == "no campaign":
        return bot.already_posted(bot.add_paid(None), who, when)
    campaign = {"campaign over": "cr-over", "no deadline": "clip-1"}.get(kind, "cr-1")
    if kind == "campaign over":
        bot.campaign(campaign, ends_at=(bot.now - timedelta(days=1)).isoformat())
    if kind == "no deadline":
        bot.campaign(campaign, source="clipster", url="https://www.clipster.example/c/1")
    status = {"unknown outcome": "unknown", "failed before publish": "failed_safe"}.get(kind, "published")
    post = bot.already_posted(bot.add_paid(campaign), who, when, status)
    if kind in ("submitted", "refused"):
        submitted(bot, post)
        if kind == "refused":
            bot.conn.execute("UPDATE submissions SET status='expired' WHERE post_id=?", (post,))
            bot.conn.commit()
    return post


def warmup_starts(bot, posts) -> int | None:
    """`posts`: (kind, account, minutes ago, minutes until its submission or None). When the warm-up due at noon starts."""
    later = {}
    for kind, who, ago, then in posts:
        post = earlier_post(bot, kind, who, ago)
        if kind in WAITS and then is not None:
            later.setdefault(then, []).append(post)
    for minute in range(121):
        for post in later.get(minute, ()):
            submitted(bot, post)
        bot.tick(account_id=A)
        if bot.upload.calls:
            return minute
        bot.clock.advance(minutes(1))
    return None


def assert_it_waits_for_all(bot, posts) -> None:
    def free_after(kinds):
        return max([min(30 - ago, 30 if then is None or kind in MAYBE else then) for kind, _, ago, then in posts
                    if kind in kinds and ago < 30], default=0)

    started = warmup_starts(bot, posts)
    assert started is not None, f"it never started: {posts}"
    assert started >= free_after(WAITS), f"started after {started} minutes beside {posts}"
    # two accounts never post in the same minute, so a fresh post may cost some minutes more
    assert started <= free_after(WAITS | MAYBE) + 30, f"started only after {started} minutes beside {posts}"


@pytest.fixture
def noon(tmp_path):
    with world(tmp_path, [account(), *PAID_ACCOUNTS]) as bot:
        stock(bot, warmups=2)
        bot.go(day(1), "12:00")
        yield bot


@pytest.mark.parametrize("other", sorted(FREE | MAYBE))
@pytest.mark.parametrize("where", ["older", "newer", "around it"])
def test_3_no_other_post_speaks_for_the_one_that_waits(noon, other, where):
    """The waiting post is 10 minutes old, so nothing starts before 12:20, whatever was posted before or after it."""
    around = {"older": (20,), "newer": (2,), "around it": (20, 2)}[where]
    others = [(other, C, ago, None) for ago in around]
    assert_it_waits_for_all(noon, [*others[:1], ("waiting", E3, 10, None), *others[1:]])


@pytest.mark.parametrize("who", [(C, C), (C, E3)], ids=["same account", "two accounts"])
@pytest.mark.parametrize("sent", [(3, 12), (12, 3), (3, None), (None, 3)])
def test_3_two_waiting_posts_are_waited_for_until_the_last_one(noon, who, sent):
    assert_it_waits_for_all(noon, [("waiting", who[0], 9, sent[0]), ("waiting", who[1], 4, sent[1])])


def test_3_a_waiting_post_on_a_stopped_account_still_comes_first(noon):
    assert_it_waits_for_all(noon, [("submitted", C, 25, None), ("waiting, account stopped", D5, 5, None), ("submitted", C, 1, None)])


def test_3_posts_that_do_not_wait_hold_nothing_back(noon):
    assert_it_waits_for_all(noon, [(kind, C, 5 + i, None) for i, kind in enumerate(sorted(FREE))])


@seed(SEED)
@props(90)
@given(posts=st.lists(st.tuples(st.sampled_from([*sorted(WAITS) * 3, *sorted(FREE | MAYBE)]), st.sampled_from([C, E3, D4]),
                                st.integers(0, 75).filter(lambda m: m != 30), st.none() | st.integers(1, 25)), min_size=2, max_size=5))
def test_3_property_the_warmup_starts_when_no_paid_post_waits_any_more(posts):
    with temp_world(accounts=[account(), *PAID_ACCOUNTS]) as bot:
        stock(bot, warmups=1)
        bot.go(day(1), "12:00")
        assert_it_waits_for_all(bot, posts)


# ================================================================================================ 4. a long upload
# At the click ALL of these must allow it: the hours, no PAUSE file, no stop of the account, no stop or hold of its warm-ups.
# What happens to another account does not count, and lifting one of them does not lift another.
def happens(bot, what: str, who: str) -> None:
    if what in ("pause", "unpause"):
        file = bot.home / "PAUSE"
        file.write_text("paused by the test\n") if what == "pause" else file.unlink(missing_ok=True)
    elif what in ("blocked", "signed out", "resumed"):
        kind = {"blocked": "action_block", "signed out": "login_required", "resumed": "resumed"}[what]
        from_outside(bot, lambda conn: bot.db.record_event(conn, who, kind, "", ts=bot.now))
    elif what == "claim":
        from_outside(bot, lambda conn: bot.warmup.stop(conn, bot.cfg, who, "claim seen in Studio"))
    elif what == "held":
        from_outside(bot, lambda conn: bot.warmup.hold(conn, who, "waiting for an answer"))
    elif what == "allowed":
        owner("--allow", who)


def allowed_after(events, who: str) -> bool:
    paused = stopped = warmups_off = False
    for what, account_id in events:
        if what in ("pause", "unpause"):
            paused = what == "pause"
        elif account_id == who and what in ("blocked", "signed out", "resumed"):
            stopped = what != "resumed"
        elif account_id == who:
            warmups_off = what != "allowed"
    return not (paused or stopped or warmups_off)


def upload_through(bot, events, hours_end: bool = False) -> None:
    """A warm-up of A is uploaded at noon. The events come one after the other while the upload is open."""
    ch, up = Channel(bot), Uploads(bot)
    only = bot.add_warmup()

    def meanwhile():
        for what, who in events:
            bot.clock.advance(minutes(7))
            happens(bot, what, who)
        if hours_end:
            bot.go(day(1), "21:01")

    up.at_click[only] = meanwhile
    bot.go(day(1), "12:00")
    bot.tick(account_id=A)
    assert ch.tried == [only], "the upload was open"
    assert on_air(ch) == ([only] if allowed_after(events, A) and not hours_end else []), f"{events}, hours end: {hours_end}"


@pytest.mark.parametrize("events", [
    [("blocked", A), ("pause", ""), ("unpause", "")], [("pause", ""), ("blocked", A), ("resumed", A)],
    [("blocked", A), ("blocked", C), ("resumed", C)], [("claim", A), ("claim", C), ("allowed", C)],
    [("claim", A), ("signed out", A), ("resumed", A)], [("blocked", A), ("held", A), ("allowed", A)],
    [("blocked", A), ("resumed", A), ("signed out", A)],
    [("blocked", C), ("claim", C), ("held", E3), ("pause", ""), ("unpause", "")],
    [("blocked", A), ("resumed", A), ("held", A), ("allowed", A)],
    [("held", A), ("held", C)], [("held", C), ("held", A), ("held", E3)], [("claim", C), ("claim", A)],
    [("blocked", C), ("blocked", A), ("blocked", E3)],
], ids=["a pause that ended after a stop", "a stop that ended in a pause", "the other account was resumed",
        "the other account was allowed", "a claim outlives a sign-in", "a stop outlives an allow", "stopped again",
        "only other accounts", "everything was lifted", "two are held", "three are held", "two claims", "three are blocked"])
def test_4_what_was_lifted_does_not_hide_what_still_holds(studio_world, tmp_path, events):
    with studio_world(tmp_path, [account(a) for a in (A, C, E3)]) as bot:
        upload_through(bot, events)


EVENTS = st.sampled_from(["pause", "unpause"]).map(lambda w: (w, "")) | st.tuples(
    st.sampled_from(["blocked", "signed out", "resumed", "claim", "held", "allowed"]), st.sampled_from([A, A, C, E3]))


@seed(SEED)
@props(80)
@given(events=st.lists(EVENTS, min_size=2, max_size=5), hours_end=st.integers(0, 5).map(lambda i: i == 0),
       fleet=st.permutations([A, C, E3]))
def test_4_property_public_only_when_everything_allows_it(studio_world, events, hours_end, fleet):
    # to lift a stop that is not there is not ruled on
    events = [(w, a) for i, (w, a) in enumerate(events) if w not in ("resumed", "allowed") or any(
        b == a and v in (("blocked", "signed out") if w == "resumed" else ("claim", "held")) for v, b in events[:i])]
    with temp_world(studio_world, [account(a) for a in fleet]) as bot:
        upload_through(bot, events, hours_end)


@pytest.mark.parametrize("fleet", [(A, C, E3), (E3, C, A)], ids=["in order", "in reverse"])
def test_4_three_uploads_in_a_row_each_with_a_trouble_of_its_own(studio_world, tmp_path, fleet):
    """During A's upload C is stopped, during E3's upload A is stopped: A and E3 are out, C stays in for the day."""
    with studio_world(tmp_path, [account(a) for a in fleet]) as bot:
        ch, up = Channel(bot), Uploads(bot)
        clip = {who: bot.add_warmup(who) for who in fleet}
        up.at_click[clip[A]] = lambda: happens(bot, "blocked", C)
        up.at_click[clip[C]] = lambda: happens(bot, "claim", C)
        up.at_click[clip[E3]] = lambda: happens(bot, "blocked", A if clip[A] in {v.clip for v in ch.live} else D4)
        bot.go(day(1), "12:00")
        play_until(bot, bot.when(day(1), "20:50"), step=15)
        assert {v.clip for v in ch.live} == {clip[A], clip[E3]}


# ================================================================================================ 5. campaign clips
# A clip is a warm-up only when ALL is right: a record in `warmups` and no campaign at all, whichever one it is.
def campaign_clip(bot, campaign: str, file=None, moment=(3, 18), by_clip_stage: bool = False) -> str:
    """A ready clip of this campaign, cut from the footage `file` (checksum and content) when there is one: another cut than
    the warm-up, or the same one, as the clip stage makes it."""
    from autoclip import clip
    from autoclip.types import Source

    if by_clip_stage:
        sha, content = file
        bot.campaign(campaign)
        path = bot.tmp / f"{campaign}-{sha[:12]}.mp4"
        path.write_bytes(content)
        source = Source(campaign, str(path), sha)
        bot.db.save_source(bot.conn, source)
        def mine():
            return {r[0] for r in bot.conn.execute("SELECT id FROM clips WHERE source_sha256=? AND campaign_id=?", (sha, campaign))}

        before = mine()
        clip.run(bot.conn, bot.cfg, source, bot.db.get_campaign(bot.conn, campaign))
        new = mine() - before
        assert len(new) == 1, f"{campaign} has its own clip of the file, it had {len(before)} before"
        return new.pop()
    cid = bot.add_paid(campaign, moment=moment)
    if file:
        sha, content = file
        path = bot.tmp / f"{campaign}-{sha[:12]}.mp4"
        path.write_bytes(content)
        bot.db.save_source(bot.conn, Source(campaign, str(path), sha))
        bot.conn.execute("DELETE FROM sources WHERE sha256=?", (f"sha-{cid}",))
        bot.conn.execute("UPDATE clips SET source_sha256=?, json=json_set(json, '$.source_sha256', ?) WHERE id=?", (sha, sha, cid))
        bot.conn.commit()
    return cid


STOCKED = ["warm-up", "warm-up", "record and cr-1", "record and cr-2", "record and a campaign that is over", "campaign clip"]


def assert_only_free_clips_are_warmups(bot, clips) -> None:
    """`clips`: (account, kind), in the order of the list."""
    bot.campaign("cr-over", ends_at=(bot.now - timedelta(days=3)).isoformat())
    fine, taken = {a.id: [] for a in bot.cfg.accounts}, {}
    for who, kind in clips:
        campaign = {"record and cr-1": "cr-1", "record and cr-2": "cr-2", "record and a campaign that is over": "cr-over"}.get(kind)
        if campaign:
            bot.campaign(campaign)
            taken[bot.add_warmup(who, campaign_id=campaign)] = campaign
        elif kind == "campaign clip":
            taken[bot.add_paid("cr-1")] = "cr-1"
        else:
            fine[who].append(bot.add_warmup(who))
    for acct in bot.cfg.accounts:
        ready = bot.warmup.ready(bot.conn, bot.cfg, acct)[0]
        assert len(ready) == len(fine[acct.id]) and not [cid for cid in taken if cid in str(ready)], f"{acct.id} with {clips}"
    post_all_day(bot, 1, step=20)
    for who in fine:
        got = [p["clip"] for p in bot.posts(who)]
        assert as_wanted(bot, who, got, fine[who][:2]), f"{who} posted {got} of {fine[who]} with {clips}"
    for cid, campaign in taken.items():
        assert bot.conn.execute("SELECT campaign_id FROM clips WHERE id=?", (cid,)).fetchone()[0] == campaign


@pytest.mark.parametrize("order", [(0, 1, 2, 3, 4), (4, 3, 2, 1, 0), (2, 0, 3, 1, 4)], ids=["first", "last", "between"])
def test_5_campaign_clips_with_a_record_among_real_warmups(tmp_path, order):
    kinds = [(A, "record and cr-1"), (A, "record and a campaign that is over"), (C, "record and cr-2"), (A, "warm-up"), (C, "warm-up")]
    with world(tmp_path, [account(), account(C)]) as bot:
        assert_only_free_clips_are_warmups(bot, [kinds[i] for i in order])


@seed(SEED)
@props(40)
@given(clips=st.lists(st.tuples(st.sampled_from([A, C]), st.sampled_from(STOCKED)), min_size=2, max_size=7))
def test_5_property_no_campaign_clip_goes_out_beside_real_warmups(clips):
    with temp_world(accounts=[account(), account(C)]) as bot:
        assert_only_free_clips_are_warmups(bot, clips)


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    """The footage of the moments the lane cuts in the next test, probed once."""
    moments = [(300 + 200 * i, 330 + 200 * i) for i in range(3)]
    return [(m, footage(tmp_path_factory.mktemp("probe"), m)) for m in moments]


def campaigns_and_lane(tmp: Path, files, owners, dies_at, order) -> None:
    """The lane makes one warm-up of each file. `owners[i]`: the campaigns that have a clip of file i, before or after a job
    in which the process died."""
    with world(tmp, [account(), account(C)]) as bot:
        maker, mine = Maker(bot), {}
        for i in order:
            fresh_item(bot, A if i % 2 == 0 else C, url="https://www.youtube.com/watch?v=" + "guardvideo0", moment=files[i][0])

        def works(first: bool):
            for i, campaigns in enumerate(owners):
                for n, (campaign, early) in enumerate(campaigns):
                    if early == first:  # the first campaign of a file has the very cut of the warm-up, if that is its only clip
                        alone = n == 0 and [c for c, _ in campaigns].count(campaign) == 1
                        mine[campaign_clip(bot, campaign, files[i][1], (3 + 4 * n, 18 + 4 * n), by_clip_stage=alone)] = campaign

        works(True)
        dies(bot, maker.once, dies_at)
        works(False)
        for _ in range(16):
            maker.once()
            bot.clock.advance(minutes(30))
        assert bot.conn.execute("SELECT COUNT(*) FROM warmups").fetchone()[0] == 3, f"the lane has its own clip of each file, {owners}"
        run_days(bot, 2)
        for cid, campaign in mine.items():
            row = bot.conn.execute("SELECT campaign_id, status, EXISTS(SELECT 1 FROM warmups WHERE clip_id=clips.id) FROM clips "
                                   "WHERE id=?", (cid,)).fetchone()
            assert tuple(row) == (campaign, "ready", 0), f"{tuple(row)} with {owners}"
        assert not {p["clip"] for p in bot.posts()} & set(mine), "days 1 and 2 have no paid post"
        assert all((p["kind"], p["campaign"]) == (W, "") for p in bot.posts())


def test_5_two_campaigns_with_a_clip_of_the_same_file_both_keep_theirs(tmp_path, files):
    campaigns_and_lane(tmp_path / "bot", files, [[("cr-1", True), ("cr-2", True)], [("cr-2", False), ("cr-1", False)], []], None, (0, 1, 2))


def test_5_a_job_that_died_at_any_step_finds_the_clips_of_two_campaigns(tmp_path, files):
    """The process dies in the middle of a warm-up, then two campaigns get a clip of its file. The job is started again: they
    keep theirs, and the warm-up is made all the same."""
    moment, file = files[0]

    def story(left):
        with world(tmp_path / f"dies-{left}") as bot:
            maker = Maker(bot)
            fresh_item(bot, A, moment=moment, url="https://www.youtube.com/watch?v=" + "guardvideo0")
            steps = dies(bot, maker.once, left)
            mine = {campaign_clip(bot, "cr-1", file, by_clip_stage=True): "cr-1", campaign_clip(bot, "cr-2", file): "cr-2"}
            for _ in range(4):
                maker.once()
                bot.clock.advance(minutes(45))
            for cid, campaign in mine.items():
                row = bot.conn.execute("SELECT campaign_id, status FROM clips WHERE id=?", (cid,)).fetchone()
                assert tuple(row) == (campaign, "ready"), f"step {left}: {tuple(row)}"
            warm = {r[0] for r in bot.conn.execute("SELECT clip_id FROM warmups")}
            assert len(warm) == 1 and not warm & set(mine), f"step {left}: warm-ups {warm} beside {mine}"
            return steps

    every_step(range(story(None)), story)


@seed(SEED)
@props(16)
@given(owners=st.lists(st.lists(st.tuples(st.sampled_from(["cr-1", "cr-2", "cr-3"]), st.booleans()), max_size=3), min_size=3, max_size=3),
       dies_at=st.none() | st.integers(0, 60), order=st.permutations([0, 1, 2]))
def test_5_property_every_campaign_keeps_every_clip_of_the_lanes_files(files, owners, dies_at, order):
    with tempfile.TemporaryDirectory() as tmp:
        campaigns_and_lane(Path(tmp) / "bot", files, owners, dies_at, order)


# ================================================================================================ 6. stock
# A ready clip is stock for a day when ALL checks pass, and only for its own account. Whatever else lies around, the lane
# renders what is missing, so both accounts have their two warm-ups of different videos on days 1 and 2.
STOCK_KINDS = ["good", "same video", "parked", "rejected", "of a campaign", "moment used by another account", "no permission"]


def put_in_stock(bot, who: str, kind: str) -> str:
    n = len(bot.items)
    if kind == "same video":
        return bot.add_warmup(who, url=video_url("many"), moment=(100 + 100 * n, 130 + 100 * n))
    if kind == "of a campaign":
        bot.campaign("cr-1")
        return bot.add_warmup(who, campaign_id="cr-1")
    cid = bot.add_warmup(who)
    item = bot.items[-1]
    if kind == "parked":
        item["skip"] = "parked by the owner"
    elif kind == "no permission":
        item["permission_url"] = item["permission_quote"] = ""
    elif kind == "rejected":
        owner("--reject", cid)
    elif kind.startswith("moment used"):
        bot.already_posted(bot.add_warmup(E3, url=item["url"], listed=False), E3, bot.now - timedelta(days=2))
    bot._write_list()
    return cid


def two_full_days(bot, clips, fresh_first: bool) -> None:
    """`clips`: (account, kind) of the clips that are rendered already. 4 more items for each account are only listed."""
    def fresh():
        for _ in range(4):
            for who in (A, C):
                fresh_item(bot, who)

    if fresh_first:
        fresh()
    kinds = {put_in_stock(bot, who, kind): kind for who, kind in clips}
    if not fresh_first:
        fresh()
    maker = Maker(bot)
    while bot.now < bot.when(day(3)):
        maker.once()
        if 8 <= bot.now.hour <= 21:
            bot.tick()
        bot.clock.advance(minutes(30))
    for who in (A, C):
        for n in (1, 2):
            posts = bot.posts(who, day(n))
            videos = [bot.conn.execute("SELECT source_url FROM warmups WHERE clip_id=?", (p["clip"],)).fetchone()[0][-11:] for p in posts]
            assert len(videos) == len(set(videos)), f"{who} on day {n}: {videos} with {clips}"
            assert as_wanted(bot, who, [p["kind"] for p in posts], [W, W], n), f"{who} on day {n}: {videos} with {clips}"
            assert not [p for p in posts if kinds.get(p["clip"], "good") not in ("good", "same video")], f"{who} with {clips}"


def test_6_a_full_shelf_of_which_nothing_can_go_out(tmp_path):
    """Seven clips, one of each kind that cannot go out or only one a day, are no stock. The other account has no clip at all."""
    with world(tmp_path, [account(), account(C), account(E3, schedule_start=None)]) as bot:
        two_full_days(bot, [(A, k) for k in [*STOCK_KINDS[1:], "same video"]], fresh_first=False)


def test_6_the_stock_of_one_account_is_not_the_stock_of_another(tmp_path):
    with world(tmp_path, [account(), account(C), account(E3, schedule_start=None)]) as bot:
        two_full_days(bot, [(A, "good")] * 5, fresh_first=False)


def test_6_five_clips_of_one_video_are_one_clip_a_day(tmp_path):
    """Seen before the first post: 2 days need 4 clips, the 5 fill one place a day, so 2 more are made in the night."""
    with world(tmp_path / "night", [account(), account(C)]) as bot:
        for _ in range(5):
            put_in_stock(bot, A, "same video")
        fresh = {fresh_item(bot, A)["url"][-11:] for _ in range(4)}
        maker = Maker(bot)
        while bot.now < bot.when(day(1), "08:00"):
            maker.once()
            bot.clock.advance(minutes(30))
        assert len(fresh & {r[0][-11:] for r in bot.conn.execute("SELECT source_url FROM warmups")}) == 2
    with world(tmp_path / "days", [account(), account(C), account(E3, schedule_start=None)]) as bot:
        two_full_days(bot, [(A, "same video")] * 5, fresh_first=False)


def test_6_one_video_a_day_is_a_rule_for_each_account_alone(tmp_path):
    """Three accounts have two moments each of one and the same video, and nothing else: each posts one of them every day."""
    with world(tmp_path, [account(), account(C), account(E3)]) as bot:
        for _ in range(2):
            for who in (A, C, E3):
                put_in_stock(bot, who, "same video")
        for n in (1, 2):
            post_all_day(bot, n)
            assert [bot.kinds(who, day(n)) for who in (A, C, E3)] == [[W]] * 3, f"day {n}"


@seed(SEED)
@props(18)
@given(clips=st.lists(st.tuples(st.sampled_from([A, A, C]), st.sampled_from(STOCK_KINDS)), min_size=2, max_size=7),
       fresh_first=st.booleans(), fleet=st.permutations([A, C]))
def test_6_property_both_accounts_have_full_days_whatever_lies_in_stock(clips, fresh_first, fleet):
    with temp_world(accounts=[*(account(a) for a in fleet), account(E3, schedule_start=None)]) as bot:
        two_full_days(bot, clips, fresh_first)


# ================================================================================================ 7. slow checks
# ALL waits hold at the same time: after checks that did not finish the clip itself waits 6 hours, every other warm-up of the
# account 1 hour, counted from the end of that attempt. Each clip has 3 tries of its own. Another account waits for nothing.
def attempts_of(bot, up, who: str) -> list:
    mine = {r[0] for r in bot.conn.execute("SELECT clip_id FROM warmups WHERE account_id=?", (who,))}
    return [e for e in up.seen if e.clip in mine]


def assert_all_waits_hold(bot, up, who: str, slow: set[str], until) -> None:
    """Replays the attempts of one account. `slow`: its clips whose checks never finish."""
    seen, clips = attempts_of(bot, up, who), {r[0] for r in bot.conn.execute("SELECT clip_id FROM warmups WHERE account_id=?", (who,))}
    ends: dict[str, list] = {c: [] for c in clips}
    earliest, out = bot.when(day(1), "12:00"), False
    for i in range(len(seen) + 1):
        this = seen[i] if i < len(seen) else None
        if this is not None:
            assert this.start >= earliest, f"{who}: attempt {i} of {this.clip} came {earliest - this.start} too early"
            if ends[this.clip]:
                assert this.start - ends[this.clip][-1] >= minutes(360), f"{who}: {this.clip} waited {this.start - ends[this.clip][-1]}"
            assert len(ends[this.clip]) < 3, f"{who}: a 4th try of {this.clip}"
        busy = sum(((e.end - e.start) for e in up.seen if e not in seen and e.end > earliest and (this is None or e.start < this.start)),
                   minutes(0))
        if not out and earliest + busy + minutes(60) < until and any(len(t) < 3 for t in ends.values()):
            assert this is not None, f"{who}: nothing was tried any more after {earliest}"
            assert this.start <= earliest + busy + minutes(60), f"{who}: attempt {i} only at {this.start}, possible from {earliest}"
        if this is None:
            return
        if this.clip not in slow:
            out = True  # published: from here on the 180 minutes and the limit of the day decide
            ends[this.clip] = [this.end] * 3
            earliest = this.end
            continue
        ends[this.clip].append(this.end)
        open_again = [t[-1] + minutes(360) if t else this.end for t in ends.values() if len(t) < 3]
        earliest = max(this.end + minutes(60), min(open_again, default=this.end))


def afternoon_of_checks(bot, plans, days: int = 1) -> tuple:
    """`plans`: (account, minutes the upload lasts, whether its checks never finish), in the order of the list."""
    ch, up, slow = Channel(bot), Uploads(bot), {}
    for who, lasts, never in plans:
        cid = bot.add_warmup(who)

        def wait(cid=cid, lasts=lasts):
            bot.clock.advance(minutes(lasts))
            up.slow[cid] = wait_again[cid]

        wait_again = up.__dict__.setdefault("again", {})
        wait_again[cid] = up.slow[cid] = wait
        if never:
            slow.setdefault(who, set()).add(cid)
            ch.next[cid] = [CHECKING] * 100
    bot.go(day(1), "12:00")
    until = bot.when(day(days), "23:50")
    play_until(bot, until, step=5 if days == 1 else 10)
    return ch, up, slow, until


def test_7_three_slow_clips_each_wait_their_own_6_hours(studio_world, tmp_path):
    """12:00, 13:00 and 14:00, then nothing before the first one's 6 hours are over."""
    with studio_world(tmp_path, [LONG_DAY]) as bot:
        _, up, slow, until = afternoon_of_checks(bot, [(A, 5, True)] * 3)
        assert_all_waits_hold(bot, up, A, slow[A], until)
        assert len({e.clip for e in up.seen[:3]}) == 3 and up.seen[3].clip == up.seen[0].clip


def test_7_a_slow_clip_on_one_account_keeps_no_other_account_waiting(studio_world, tmp_path):
    with studio_world(tmp_path, [LONG_DAY, account(C, active_hours="09:00-23:59")]) as bot:
        ch, up, slow, until = afternoon_of_checks(bot, [(A, 20, True), (C, 5, False), (A, 5, False), (C, 5, False)])
        for who in (A, C):
            assert_all_waits_hold(bot, up, who, slow.get(who, set()), until)
        assert attempts_of(bot, up, C)[0].start <= bot.when(day(1), "12:50") and len(on_air(ch, C)) == 2


def test_7_the_three_tries_are_counted_for_each_clip(studio_world, tmp_path):
    with studio_world(tmp_path, [LONG_DAY, account(C, active_hours="09:00-23:59")]) as bot:
        ch, *_ = afternoon_of_checks(bot, [(A, 1, True), (A, 1, True), (C, 1, True), (A, 1, True)], days=3)
        assert Counter(ch.tried) == {cid: 3 for cid in set(ch.tried)} and len(set(ch.tried)) == 4 and ch.live == []


@seed(SEED)
@props(18)
@given(plans=st.lists(st.tuples(st.sampled_from([A, A, C]), st.integers(1, 50), st.sampled_from([True, True, False])), min_size=2,
                      max_size=5), fleet=st.permutations([A, C]))
def test_7_property_all_waits_hold_for_any_mix_of_slow_and_clean_clips(studio_world, plans, fleet):
    with temp_world(studio_world, [account(a, active_hours="09:00-23:59") for a in fleet]) as bot:
        _, up, slow, until = afternoon_of_checks(bot, plans)
        for who in {who for who, *_ in plans}:
            assert_all_waits_hold(bot, up, who, slow.get(who, set()), until)


# ================================================================================================ 8. listed twice
# ANY post of a moment uses it up for ALL accounts. While no account has posted it, one that can do so does.
def assert_one_post_for_each_moment(bot, moments: set[str]) -> None:
    posted = [bot.conn.execute("SELECT source_url FROM warmups WHERE clip_id=?", (p["clip"],)).fetchone()[0][-11:] for p in bot.posts()]
    assert Counter(posted) == dict.fromkeys(moments, 1), f"{posted} for {moments}"


def lane_for_days(bot, days: int, restarts: bool = False) -> None:
    maker = Maker(bot)
    until = bot.now + timedelta(days=days)
    while bot.now < until:
        maker.once()
        if 8 <= bot.now.hour <= 21:
            pass_once(bot)
        if restarts and bot.now.hour % 5 == 0:
            restart(bot)
        bot.clock.advance(minutes(30))


@pytest.mark.parametrize("off", ["held", "claim"])
@pytest.mark.parametrize("ready", [True, False], ids=["both clips are ready", "nothing is made yet"])
def test_8_an_account_that_cannot_post_does_not_keep_the_moment_from_the_other(tmp_path, off, ready):
    """Listed for A first, but only the owner can bring A's warm-ups back: C has the one post, that same day."""
    with world(tmp_path, [account(), account(C)]) as bot:
        for who in (A, C):
            fresh_item(bot, who, url=video_url("twice"), moment=(300, 330))
            if ready:
                bot.add_warmup(who, url=video_url("twice"), moment=(300, 330), listed=False)
        bot.go(day(1), "00:10")
        happens(bot, off, A)
        lane_for_days(bot, 1)
        assert [p["account"] for p in bot.posts()] == [C]


def test_8_a_stop_that_passes_leaves_exactly_one_post_too(tmp_path):
    """A is blocked for 48 hours. Which of the two then posts it, and on which day, is not ruled on."""
    with world(tmp_path, [account(), account(C)]) as bot:
        for who in (A, C):
            fresh_item(bot, who, url=video_url("twice"), moment=(300, 330))
        bot.go(day(1), "00:10")
        happens(bot, "blocked", A)
        lane_for_days(bot, 4)
        assert_one_post_for_each_moment(bot, {video_url("twice")[-11:]})


def test_8_one_moment_for_four_accounts_beside_a_second_moment_of_the_same_video(tmp_path):
    with world(tmp_path, [account(a) for a in FLEET]) as bot:
        for who in reversed(FLEET):
            fresh_item(bot, who, url=video_url("twice"), moment=(300, 330))
        fresh_item(bot, A, url=video_url("twice"), moment=(500, 530))
        lane_for_days(bot, 3)
        spans = sorted(bot.conn.execute("SELECT moment_json FROM warmups WHERE clip_id=?", (p["clip"],)).fetchone()[0] for p in bot.posts())
        assert len(spans) == 2 and spans[0] != spans[1], spans


@seed(SEED)
@props(18)
@given(entries=st.lists(st.tuples(st.sampled_from("xyz"), st.sampled_from([A, C, E3]), st.integers(-7, 7), st.booleans()), min_size=2,
                        max_size=6), fleet=st.permutations([A, C, E3]), ready=st.sets(st.integers(0, 5), max_size=3), restarts=st.booleans())
def test_8_property_every_moment_is_exactly_one_post(entries, fleet, ready, restarts):
    """Up to 3 moments, each listed several times: for several accounts or twice for one, some seconds apart, with two
    spellings of the link, some of them rendered already."""
    with temp_world(accounts=[account(a) for a in fleet]) as bot:
        for i, (video, who, shift, short) in enumerate(entries):
            url = video_url(f"twice{video}")
            url, moment = f"https://youtu.be/{url[-11:]}" if short else url, (300 + shift, 330 + shift)
            fresh_item(bot, who, url=url, moment=moment)
            if i in ready:
                bot.add_warmup(who, url=url, moment=moment, listed=False)
        lane_for_days(bot, 3, restarts)
        assert_one_post_for_each_moment(bot, {video_url(f"twice{e[0]}")[-11:] for e in entries})


# What uses a moment up: ANY earlier post, paid or warm-up, on any account, that shows a part of it and may be public.
def candidates_after(bot, earlier) -> None:
    """`earlier`: (account, kind, video, seconds away from the moment, status), oldest first. A has one warm-up of each of 3
    videos: on day 1 it posts the first two whose moment is free."""
    for i, (who, kind, video, away, status) in enumerate(earlier):
        url, moment = video_url(f"used{video}"), (300 + away, 330 + away)
        cid = bot.add_paid(url=url, moment=moment) if kind == P else bot.add_warmup(who, url=url, moment=moment, listed=False)
        bot.already_posted(cid, who, bot.when(day(-2), "09:00") + minutes(200 * i), status)
    mine = {video: bot.add_warmup(A, url=video_url(f"used{video}"), moment=(300, 330)) for video in "xyz"}
    used = {video for _, _, video, away, status in earlier if abs(away) < 30 and status != "failed_safe"}
    post_all_day(bot, 1, step=20)
    got = [p["clip"] for p in bot.posts(A, day(1))]
    assert as_wanted(bot, A, got, [cid for video, cid in mine.items() if video not in used][:2]), f"{got} of {mine} after {earlier}"


@pytest.mark.parametrize("kind", [P, W])
@pytest.mark.parametrize("where", [0, 1, 2], ids=["used first", "used between", "used last"])
def test_8_the_post_that_used_the_moment_is_found_among_others(tmp_path, kind, where):
    """Others: a paid clip of another video, and a clip of the same video that shows other seconds."""
    earlier = [(C, P, "z", 200, "published"), (E3, kind, "x", 100, "published")]
    earlier.insert(where, (C, kind, "x", 10, "published"))
    with world(tmp_path, [account(), account(C), account(E3)]) as bot:
        candidates_after(bot, earlier)


@seed(SEED)
@props(40)
@given(earlier=st.lists(st.tuples(st.sampled_from([C, E3]), st.sampled_from([P, W]), st.sampled_from("xyz"),
                                  st.sampled_from([-29, 0, 10, 29, 30, 100, 200]),
                                  st.sampled_from(["published", "published", "unknown", "lost", "failed_safe"])), min_size=2, max_size=5))
def test_8_property_any_earlier_post_uses_its_moment_up(earlier):
    with temp_world(accounts=[account(), account(C), account(E3)]) as bot:
        candidates_after(bot, earlier)


# ================================================================================================ 9. a restart after a claim
# ANY claim, block or strike stops the warm-ups of its account, wherever the process dies. Accounts without one are not touched.
NOTICES = {"claim": CLAIM, "block": BLOCK, "strike": STRIKE, "none": None}


def notices_and_a_restart(open_world, notices: dict[str, str], at: float | None) -> None:
    """The first warm-up of each account meets its notice within the first two hours of the afternoon of day 3. In that time
    the process dies once, at the share `at` of the database steps that follow the first answer of Studio."""
    def story(left):
        with temp_world(open_world, [account(a) for a in notices]) as bot:
            ch, up, heard = Channel(bot), Uploads(bot), []
            for who, notice in notices.items():
                first = bot.add_warmup(who)
                stock(bot, warmups=3, account_id=who)
                if NOTICES[notice]:
                    ch.next[first] = [NOTICES[notice]] * 100
                    up.slow[first] = lambda: heard.append(getattr(bot.conn, "_box").steps) if isinstance(bot.conn, Mortal) else None
            stock(bot, paid=2 * len(notices))
            bot.go(day(3), "12:00")

            def two_hours():
                until = bot.now + minutes(120)
                while bot.now < until:
                    bot.tick()
                    bot.clock.advance(minutes(10))

            steps = dies(bot, two_hours, left)
            if left is None and at is not None:
                return heard[0], steps
            bot.clock.advance(minutes(10))
            run_days(bot, 2, step=30, restarts=True)
            for who, notice in notices.items():
                where = f"{who} of {notices}, database step {left}: {ch.days(who)}"
                assert is_stopped(bot, who) == (notice != "none") == told_about(bot, who), where
                if notice == "none":
                    assert ch.days(who).get(3, "")[:1] == "W" and ch.is_day(who, 4, "WP"), where
                else:
                    assert ch.days(who) == ({} if notice == "strike" else {4: "P"}), where
            assert_the_channel_is_in_order(bot, ch)

    if at is None:
        story(None)
    else:
        heard, steps = story(None)
        story(heard + int(at * (steps - heard)))


@pytest.mark.parametrize("at", [None, 0.02, 0.3, 0.6, 0.9])
def test_9_claims_on_two_accounts_and_none_on_a_third(studio_world, at):
    notices_and_a_restart(studio_world, {A: "claim", C: "none", E3: "claim"}, at)


@seed(SEED)
@props(10)
@given(notices=st.lists(st.sampled_from(sorted(NOTICES)), min_size=3, max_size=3).filter(lambda n: set(n) != {"none"}),
       fleet=st.permutations([A, C, E3]), at=st.floats(0, 0.99))
def test_9_property_every_stop_outlives_a_restart(studio_world, notices, fleet, at):
    notices_and_a_restart(studio_world, dict(zip(fleet, notices)), at)


def test_9_a_stored_claim_behind_older_verdicts_counts_before_the_next_post(studio_world):
    """Slow checks on A and on C, an hour later a claim on A's second clip, and the process dies in the steps after it. Once
    the claim is on record, the very next pass stops A: the older verdicts, which only wait, do not hide it."""
    def story(left):
        with temp_world(studio_world, [account(active_hours="09:00-23:59"), account(C, active_hours="09:00-23:59")]) as bot:
            ch, up, heard = Channel(bot), Uploads(bot), []
            for who in (A, C):
                ch.next[bot.add_warmup(who)] = [CHECKING] * 100
            claimed = bot.add_warmup()
            stock(bot, warmups=2)
            ch.next[claimed] = [CLAIM]
            up.slow[claimed] = lambda: heard.append(bot.conn._box.steps)
            bot.go(day(1), "12:00")

            def until_the_claim():
                while claimed not in ch.tried:
                    bot.tick()
                    bot.clock.advance(minutes(10))

            steps = dies(bot, until_the_claim, left)
            if left is None:
                return heard[0], steps
            on_record = bot.conn.execute("SELECT 1 FROM posts WHERE clip_id=? AND error LIKE '%copyright%'", (claimed,)).fetchone()
            bot.clock.advance(minutes(1))
            bot.tick()
            if on_record:
                assert is_stopped(bot, A) and told_about(bot, A), f"database step {left}: the claim on record was passed over"
            assert not is_stopped(bot, C)
            return bool(on_record)

    heard, steps = story(None)
    assert sum(story(left) for left in range(heard, steps)) > 2, "the claim was never on record at a restart"


def blocks_and_a_restart(videos, fleet, left: int | None) -> int:
    """Several published videos turn out blocked in one look, in which the process dies. After the next looks exactly the
    accounts with a block are stopped, and the owner knows of each."""
    with temp_world(accounts=[account(a) for a in fleet]) as bot:
        for i, (who, state) in enumerate(videos):
            publish(bot, who, state, bot.when(day(1), "09:00") + minutes(40 * i))
        bot.go(day(1), "23:00")
        steps = dies(bot, lambda: bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now), left)
        for _ in range(3):
            bot.clock.advance(minutes(61))
            bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now)
            restart(bot)
        for who in fleet:
            blocked = (who, "blocked") in videos
            assert is_stopped(bot, who) == blocked == told_about(bot, who), f"{who} with {videos}, database step {left}"
        return steps


def test_9_three_blocked_videos_in_one_look_and_a_restart_at_every_step(tmp_path):
    videos = [(A, "public"), (A, "blocked"), (C, "blocked"), (E3, "public"), (A, "blocked"), (C, "public")]
    steps = blocks_and_a_restart(videos, [A, C, E3], None)
    assert steps > 6
    for left in range(steps):
        blocks_and_a_restart(videos, [A, C, E3], left)


@seed(SEED)
@props(40)
@given(videos=st.lists(st.tuples(st.sampled_from([A, C, E3]), st.sampled_from(["blocked", "blocked", *VIDEOS])), min_size=2, max_size=6),
       fleet=st.permutations([A, C, E3]), left=st.integers(0, 60))
def test_9_property_no_block_is_lost_in_a_restart(videos, fleet, left):
    blocks_and_a_restart(videos, fleet, left)
