"""Clips without a campaign, over days of posting: rules UC1 to UC8 of docs/INVARIANTS.md as examples.

Written from the rules and the public entry points only (unpaid.add, pick, text; loop.post_stage, submit_stage,
recheck_stage). The world is unpaidkit.World: the bot is real down to the upload drivers, the sites are fake.
The generated-input tests are in test_unpaid_properties.py.
"""
from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest

from unpaidkit import (CARD, HIDDEN_CARD, HOOK_LAYER, LICENCE, STORY, TAGS, Crash, World, account, distinct_line, flip,
                       phash_of, posted_as_stored)


@pytest.fixture
def world(make_env, monkeypatch, tmp_path):
    return World(make_env, monkeypatch, tmp_path)


def only_live(w: World, cid: str) -> dict:
    live = w.live(cid)
    assert len(live) == 1, f"{cid} must be live exactly once, it is live {len(live)} times"
    return live[0]


# ================================================================================================================
# UC1 word for word
# ================================================================================================================
FIRST_LINES = {
    "plain": "Nobody holds a knife like this",
    "reads like a summary": "A man explains how he lost his restaurant in one night",
    "speaker lead": "The host reveals that the oven was never on",
    "ends on a loose word": "This is the cut everybody gets wrong and",
    "ends on dots": "He waited thirty years for this...",
    "two spaces": "Slow is smooth,  smooth is fast",
    "says a word twice": "Cut it thin, cut it thin, cut it thin",
    "lower case": "she never measures the salt",
    "a question": "Why does he salt the board first?",
    "a tag inside": "Knife skills with #RaeHolt on camera",
    "a mention inside": "Rae shows @opentable the slow cut",
    "accents and emoji": "Crème brûlée, à la minute 🔪",
    "longer than a title": "He says the first cut decides how the whole evening goes, and thirty years of dinners agree with him",
    "one word": "Finally",
}


# Lines the bot's own caption cleaner would reword or cut. Such a clip is not posted at all (UC1, ruling of 2026-12-22).
REWORDED = {"reads like a summary", "speaker lead", "ends on a loose word", "two spaces", "accents and emoji"}


def live_or_held(w: World, cid: str, name: str) -> list[dict]:
    if name in REWORDED:
        assert w.tries(cid) == [], "a clean-up would change this caption: the clip must not be posted"
        return []
    return [only_live(w, cid)]


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
@pytest.mark.parametrize("name", list(FIRST_LINES))
def test_uc1_the_typed_text_is_the_stored_text(world, acct, name):
    made = world.add_unpaid("u1", acct, caption=world.caption(FIRST_LINES[name]))
    world.run(30)
    for rec in live_or_held(world, "u1", name):
        assert posted_as_stored(made, rec) is None


@pytest.mark.parametrize("name", list(FIRST_LINES))
def test_uc1_the_youtube_title_only_uses_words_as_they_were_written(world, name):
    """A Short's title is the headline of the post. It may be cut to YouTube's length, never reworded."""
    title = f"{FIRST_LINES[name]}"[:69].rstrip()
    world.add_unpaid("u1", "yt1", caption=world.caption(FIRST_LINES[name]), title=title)
    world.run(30)
    source = " ".join(FIRST_LINES[name].split())
    for rec in live_or_held(world, "u1", name):
        shown = rec["title"].rstrip(". ")
        assert shown and (source.startswith(shown) or " ".join(source.replace("#RaeHolt", "").split()).startswith(shown)), \
            f"title shown {shown!r}, written {source!r}"


def test_uc1_the_licence_line_survives_a_long_caption_or_the_clip_is_not_posted(world):
    """Instagram takes 2,200 characters. A longer text must not go out without its end, where the licence line is."""
    long = "The whole story of the knife.\n\n" + "He cuts, he waits, he cuts again. " * 70 + "\n" + LICENCE
    assert len(long) > 2300
    try:
        world.add_unpaid("u1", "ig1", caption=long)
    except Exception:  # refusing it at the door is a fine answer
        return
    world.run(30)
    for rec in world.live("u1"):
        assert LICENCE in rec["text"], "a post went live without the licence line"
        assert long in rec["text"]


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
@pytest.mark.parametrize("tags, out", [
    (["#cooking"], ["#cooking"]),
    (["#a1", "#b2", "#c3", "#d4", "#e5", "#f6", "#g7"], ["#a1", "#b2", "#c3", "#d4", "#e5", "#f6", "#g7"]),
    (["#Cooking", "#KnifeSkills", "#RaeHolt"], ["#Cooking", "#KnifeSkills", "#RaeHolt"]),
    (["#viral", "#cooking", "#FYP", "#reels", "#knife"], ["#cooking", "#knife"]),
    (["#cooking", "#knife", "#Cooking", "#knife"], ["#cooking", "#knife"]),
    (["#fyp"], []),
    ([], []),
])
def test_uc1_the_stored_hashtags_go_out_without_banned_and_repeated_ones(world, acct, tags, out):
    """The account's niche adds none, no cap drops one."""
    made = world.add_unpaid("u1", acct, tags=tags)
    world.run(30)
    text = only_live(world, "u1")["text"]
    assert text.startswith(made.caption) and text[len(made.caption):].split() == out


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
@pytest.mark.parametrize("name", ["plain", "ends on dots", "a tag inside", "longer than a title"])
def test_uc1_the_later_check_looks_for_the_text_that_was_posted(world, acct, name):
    """The bot lost sight of the upload. The next check must recognise the video by the same text and close the case."""
    world.site.script[acct] = ["unknown_live"]
    world.add_unpaid("u1", acct, caption=world.caption(FIRST_LINES[name]))
    world.run(30)
    rec = only_live(world, "u1")
    looks = [q for q in world.site.looked_for if q["account"] == acct]
    assert looks, "nobody looked for the post"
    assert {q["wanted"] for q in looks} == {rec["text"] if acct == "ig1" else rec["title"]}
    assert world.rows("SELECT status FROM posts WHERE clip_id='u1'") == [("published",)]


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
def test_uc1_a_licence_link_in_angle_brackets_goes_out_whole_or_not_at_all(world, acct):
    """Links are often written as <https://...>. YouTube takes no angle brackets in a description."""
    licence = "Footage: Open Table by Rae Holt, CC BY 4.0 <https://example.org/open-table>"
    try:
        made = world.add_unpaid("u1", acct, caption=world.caption("Salt goes on the board", licence), licence=licence)
    except Exception:
        return
    world.run(30)
    for rec in world.live("u1"):
        assert posted_as_stored(made, rec) is None


def test_uc1_the_text_stays_the_same_after_a_failed_try_and_a_restart(world):
    world.site.script["ig1"] = ["fail", "crash_before"]
    made = world.add_unpaid("u1", "ig1")
    world.run(72, each=world.recover)
    assert {t["text"] for t in world.tries("u1")} and len({t["text"] for t in world.tries("u1")}) == 1
    for rec in world.tries("u1"):
        assert posted_as_stored(made, rec) is None


def test_uc1_two_clips_of_one_account_keep_their_own_texts(world):
    a = world.add_unpaid("ua", "ig1", caption=world.caption("Salt goes on the board"), tags=["#salt", "#board"])
    b = world.add_unpaid("ub", "ig1", caption=world.caption("Butter is a verb here"), tags=["#butter", "#pan"])
    c = world.add_unpaid("uc", "yt1", caption=world.caption("Rest the dough twice"), tags=["#dough", "#bread"])
    world.run(72)
    for m in (a, b, c):
        assert posted_as_stored(m, only_live(world, m.id)) is None


def test_uc1_text_returns_what_was_stored(world):
    from autoclip import unpaid

    made = world.add_unpaid("u1", "ig1", title="Slow cut")
    caption, tags, title = unpaid.text(world.conn, "u1")
    assert caption.startswith(made.caption) and list(tags) == made.tags and title == "Slow cut"


# ================================================================================================================
# UC2 its own account only
# ================================================================================================================
def test_uc2_the_clip_waits_for_its_account_while_others_of_the_same_niche_are_free(world):
    world.block_account("ig2")
    world.add_unpaid("u1", "ig2")
    world.run(30)
    assert world.tries("u1") == [], "ig2 is stopped: the clip must wait, not move to ig1"
    world.run(48)
    assert {r["account"] for r in world.tries("u1")} == {"ig2"}
    only_live(world, "u1")


def test_uc2_a_niche_that_does_not_fit_does_not_move_the_clip(make_env, monkeypatch, tmp_path):
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram", niche="cooking"),
                                                account("ig2", "instagram", niche="gaming and esports"),
                                                account("yt1", "youtube", niche="cooking")])
    w.add_unpaid("u1", "ig2")
    w.run(30)
    assert only_live(w, "u1")["account"] == "ig2"


def test_uc2_asking_by_hand_for_another_account_posts_nothing_there(world):
    from autoclip import loop

    world.add_unpaid("u1", "ig2")
    for other in ("ig1", "yt1"):
        for _ in range(60):
            loop.post_stage(world.conn, world.cfg, world.now, account_id=other, clip_id="u1")
            world.clock.advance(timedelta(minutes=20))
    assert world.tries("u1") == []
    world.run(30)
    assert only_live(world, "u1")["account"] == "ig2"


def test_uc2_an_account_that_was_switched_off_keeps_its_clip(make_env, monkeypatch, tmp_path):
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram"), account("ig2", "instagram", active=False)])
    try:
        w.add_unpaid("u1", "ig2")
    except Exception:
        return
    w.run(48)
    assert w.tries("u1") == []


# ================================================================================================================
# UC3 never submitted
# ================================================================================================================
CLAIMS = "('submitted','approved','pending','eligible','paid','unknown')"


def assert_no_claim(w: World, *cids: str) -> None:
    for cid in cids:
        for pid in w.post_ids(cid):
            assert pid not in {c["post_id"] for c in w.desk.calls}, f"{cid} was handed to a marketplace"
            rows = w.rows("SELECT status, paid_usd, accrued_gross_usd, accrued_net_usd FROM submissions WHERE post_id=?", (pid,))
            assert not [r for r in rows if str(r[0]) not in ("expired", "none")], f"a submission row claims {cid}: {rows}"
            assert not any(r[1] or r[2] or r[3] for r in rows)


def test_uc3_an_unpaid_post_beside_paid_posts_that_wait(world):
    """Unpaid first, paid 15 to 20 minutes later on another account: the paid one is handed in inside its 30 minutes."""
    world.add_unpaid("u1", "ig1", before_paid=True)
    world.add_unpaid("u2", "yt1", before_paid=True)
    paid = [world.add_paid("p1", "instagram"), world.add_paid("p2", "youtube"), world.add_paid("p3", "instagram")]
    world.run(72, step_min=1)
    assert len(world.live("u1")) == len(world.live("u2")) == 1
    handed = {c["post_id"]: c["at"] for c in world.desk.calls}
    for cid in paid:
        at = only_live(world, cid)["at"]
        (pid,) = world.post_ids(cid)
        assert pid in handed, f"paid clip {cid} was never handed in"
        assert handed[pid] - at <= timedelta(minutes=30)
    assert len(world.desk.calls) == len(paid)
    assert_no_claim(world, "u1", "u2")


def test_uc3_a_not_yet_public_unpaid_post_does_not_hold_up_a_paid_one(world):
    world.add_unpaid("u1", "ig1", before_paid=True)
    world.site.public = False
    world.run(12, step_min=5)
    only_live(world, "u1")
    paid = world.add_paid("p1", "youtube")
    world.site.public = True
    world.run(40, step_min=1)
    (pid,) = world.post_ids(paid)
    (call,) = world.desk.calls
    assert call["post_id"] == pid and call["at"] - only_live(world, paid)["at"] <= timedelta(minutes=30)
    assert_no_claim(world, "u1")


def test_uc3_asking_by_hand_to_submit_an_unpaid_post_submits_nothing(world):
    from autoclip import loop

    world.add_unpaid("u1", "ig1")
    world.run(30, stages=("recheck", "post"))
    (pid,) = world.post_ids("u1")
    world.clock.set(only_live(world, "u1")["at"] + timedelta(minutes=5))
    loop.submit_stage(world.conn, world.cfg, world.now, post_id=pid)
    assert world.desk.calls == []
    assert_no_claim(world, "u1")


def test_uc3_a_post_found_again_after_an_unknown_outcome_is_not_submitted_either(world):
    world.site.script["ig1"] = ["unknown_live"]
    world.add_unpaid("u1", "ig1")
    world.run(48, step_min=10)
    assert world.rows("SELECT status FROM posts WHERE clip_id='u1'") == [("published",)]
    assert world.desk.calls == []
    assert_no_claim(world, "u1")


def test_uc3_the_real_submit_refuses_an_unpaid_post(make_env, monkeypatch, tmp_path, browser):
    from autoclip import submit

    w = World(make_env, monkeypatch, tmp_path, fake_desk=False)
    w.add_unpaid("u1", "ig1")
    w.run(30)
    (pid,) = w.post_ids("u1")
    browser.reset()
    for camp in ("unpaid", "", w.campaign("cr-instagram", "instagram", source="unsupported")):
        out = submit.submit(w.conn, w.cfg, pid, camp)
        assert out is None or out.status != "submitted"
    assert not browser.touched
    assert w.rows("SELECT COUNT(*) FROM submissions WHERE status='submitted'") == [(0,)]


def test_uc3_the_earnings_report_knows_nothing_of_an_unpaid_post(world):
    """One unpaid and one paid post are live. The daily digest is written and counts one submission, for the paid one."""
    import json

    from autoclip import digest, report_earnings

    world.add_unpaid("u1", "ig1", before_paid=True)
    paid = world.add_paid("p1", "youtube")
    world.run(30, step_min=5)
    only_live(world, "u1")
    only_live(world, paid)
    assert digest.build(world.conn, world.cfg)
    summary = json.dumps(report_earnings.summarize_earnings(world.conn), default=str)
    assert "unpaid" not in summary and "u1" not in summary
    assert world.rows("SELECT p.clip_id FROM submissions s JOIN posts p ON p.id=s.post_id") == [(paid,)]
    assert world.rows("SELECT COUNT(*) FROM submissions WHERE post_id IS NULL OR campaign_id='unpaid'") == [(0,)]


# ================================================================================================================
# UC4 at most once
# ================================================================================================================
@pytest.mark.parametrize("acct", ["ig1", "yt1"])
@pytest.mark.parametrize("before_paid", [True, False])
def test_uc4_once_over_four_days_with_a_restart_every_few_hours(world, acct, before_paid):
    world.add_unpaid("u1", acct, before_paid=before_paid)
    for _ in range(12):
        world.run(8, each=world.recover)
        world.restart()
    only_live(world, "u1")
    assert len(world.tries("u1")) == 1


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
def test_uc4_power_cut_between_the_share_click_and_the_record(world, acct):
    """The video is live, the bot died before it could write that down. After the restart it must never upload again."""
    world.site.script[acct] = ["crash_after"]
    world.site.readable = False  # and for a day the profile does not show the video either
    world.add_unpaid("u1", acct)
    world.run(30, each=world.recover)
    world.site.readable = True
    world.run(96, each=world.recover)
    assert len(world.live("u1")) == 1 and len(world.tries("u1")) == 1


def test_uc4_power_cut_after_the_post_returned_and_before_the_loop_wrote_it_down(world, monkeypatch):
    """post() has recorded the upload, the loop has not yet marked the clip as used."""
    import autoclip.post as postmod

    real, cut = postmod.post, []

    def post_then_die(*a, **k):
        res = real(*a, **k)
        if not cut:
            cut.append(res.status)
            world._snapshot()
            raise Crash("after post()")
        return res

    from loopkit import _patch_everywhere

    _patch_everywhere(monkeypatch, real, post_then_die)
    world.add_unpaid("u1", "ig1")
    world.run(120, each=world.recover)
    assert cut == ["published"]
    assert len(world.live("u1")) == 1 and len(world.tries("u1")) == 1


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
def test_uc4_an_unknown_outcome_blocks_a_second_upload_for_good(world, acct):
    """The check never finds the video, a day passes and the post counts as lost: still no second upload."""
    world.site.script[acct] = ["unknown_live"]
    world.site.readable = False
    world.add_unpaid("u1", acct, before_paid=True)
    world.run(24 * 6, each=world.recover)
    assert len(world.tries("u1")) == 1
    assert world.rows("SELECT status FROM posts WHERE clip_id='u1'") == [("lost",)], "no longer hidden as open"


@pytest.mark.parametrize("clip_status", ["unpaid", "ready"])
@pytest.mark.parametrize(
    "post_status, posted_at_set, blocks",
    [
        ("published", True, True),
        ("unknown", True, True),
        ("lost", True, True),
        ("pending", True, True),
        ("failed_safe", False, False),
        ("failed_safe", True, True),
    ],
    ids=["published", "unknown", "lost", "pending", "failed_safe-no-posted_at", "failed_safe-with-posted_at"],
)
def test_uc4_a_post_that_is_or_may_be_live_blocks_whatever_the_clip_row_says(
    world, clip_status, post_status, posted_at_set, blocks
):
    """The posts table decides. A clip row that fell back to waiting (a clean-up, a restored copy) is no second chance.
    Per PS3, any row carrying posted_at also blocks because the click may have happened; failed_safe without posted_at does not.
    Without a picture hash, so the look-alike rule cannot help out."""
    from autoclip import unpaid

    made = world.add_unpaid("u1", "ig1", phash="")
    world.env.seed.clip_ids[str(made.path)] = "u1"
    world.env.seed.post("ig1", world.now - timedelta(days=2), key="u1:ig1", video_path=str(made.path), status=post_status)
    if not posted_at_set:
        world.conn.execute("UPDATE posts SET posted_at=NULL WHERE idempotency_key='u1:ig1'")
    world.conn.execute("UPDATE clips SET status=? WHERE id='u1'", (clip_status,))
    world.conn.commit()
    picked = unpaid.pick(world.conn, world.cfg.account("ig1"), before_paid=False)
    assert (picked is None) is blocks
    world.run(12, stages=("post",))
    assert bool(world.tries("u1")) is not blocks


@pytest.mark.parametrize("acct", ["ig1", "yt1"])
@pytest.mark.parametrize("what", ["crash_before", "crash_after", "fail", "unknown_live"])
def test_uc4_the_whole_loop_finishes_the_clip_after_one_accident(world, monkeypatch, what, acct):
    """loop.run with all its clean-ups between the passes. The clip is not forgotten and not posted twice."""
    from loopkit import neutralize_stages, run_loop_once

    neutralize_stages(monkeypatch)
    world.site.script[acct] = [what]
    world.add_unpaid("u1", acct)
    for _ in range(3 * 24):
        try:
            run_loop_once(world.env)
        except Crash:
            world.restart()
        world.clock.advance(timedelta(minutes=60))
    only_live(world, "u1")


@pytest.mark.parametrize("kind", ["paid", "unpaid"])
def test_uc4_a_power_cut_before_the_share_click_at_the_end_of_the_day_does_not_lose_the_clip(make_env, monkeypatch, tmp_path, kind):
    """The power goes at noon, the account's window closes at 12:20. The clean-up frees the clip half an hour later; it
    has to wait for the next day, with the whole loop running, and is then posted, as the paid clip in its place is."""
    from loopkit import neutralize_stages, run_loop_once

    neutralize_stages(monkeypatch)
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram", active_hours=["09:00", "12:20"])])
    w.site.script["ig1"] = ["crash_before"]
    cid = w.add_paid("p1") if kind == "paid" else w.add_unpaid("u1", "ig1").id
    for _ in range(3 * 24 * 6):
        try:
            run_loop_once(w.env)
        except Crash:
            w.restart()
        w.clock.advance(timedelta(minutes=10))
    assert [t["outcome"] for t in w.tries(cid)] == ["crash_before", "ok"], w.rows("SELECT id, status, json FROM clips")


def test_uc4_a_definite_failure_is_tried_again_after_a_wait(world):
    world.site.script["ig1"] = ["fail"]
    world.add_unpaid("u1", "ig1")
    world.run(72, step_min=1)
    tries = world.tries("u1")
    assert [t["outcome"] for t in tries] == ["fail", "ok"], "one failure, then one success"
    assert tries[1]["at"] - tries[0]["at"] >= timedelta(minutes=10), "an account waits after a failed try"


@pytest.mark.parametrize("acct,platform", [("ig1", "instagram"), ("yt1", "youtube")])
@pytest.mark.parametrize("what", ["fail", "crash_before", "challenge"])
def test_uc4_a_clip_that_keeps_failing_is_tried_exactly_as_often_as_a_paid_one(make_env, monkeypatch, tmp_path, acct,
                                                                              platform, what):
    counts = {}
    for kind in ("paid", "unpaid"):
        w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram"), account("yt1", "youtube")], name=f"home-{kind}")
        w.site.default = what
        cid = w.add_paid("p1", platform) if kind == "paid" else w.add_unpaid("u1", acct).id
        w.run(24 * 10, step_min=10, each=w.recover)
        counts[kind] = [t["at"] for t in w.tries(cid)]
        assert w.live(cid) == []
    assert counts["paid"], "the control must try at least once"
    assert counts["unpaid"] == counts["paid"], \
        f"tries of the paid clip: {len(counts['paid'])}, of the unpaid clip: {len(counts['unpaid'])}"


def test_uc4_a_clip_that_keeps_failing_does_not_stop_the_account(world):
    """The first of two unpaid clips can never be uploaded. The second one and the paid ones still get their turn."""
    bad = world.add_unpaid("u-bad", "ig1", before_paid=True)
    # a different error each time, so the platform's lane is not muted for three equal ones (that is another rule)
    world.site.on_upload = lambda rec: rec["sha"] == bad.sha and _step_error(len(world.site.attempts))
    world.add_unpaid("u-good", "ig1", before_paid=True)
    paid = world.add_paid("p1")
    world.block_account("ig2")
    world.run(24 * 8, step_min=10)
    assert world.live("u-bad") == []
    only_live(world, "u-good")
    only_live(world, paid)


@pytest.mark.parametrize("before_paid", [True, False])
def test_uc4_uc9_after_its_last_try_a_clip_takes_no_more_turns(make_env, monkeypatch, tmp_path, before_paid):
    """A clip that failed as often as it may is out of the game: the next clip goes out in the first pass that allows a
    post, exactly when it would if the failing clip had been a paid one. No pass is spent on giving up."""
    runs = {}
    for kind in ("paid", "unpaid"):
        w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram")], name=f"home-{kind}")
        w.site.script["ig1"] = ["fail"] * 3
        w.site.on_upload = lambda rec, w=w: rec["outcome"] == "fail" and _step_error(len(w.site.attempts))
        if kind == "paid":
            w.add_paid("bad", score=99)
        else:
            w.add_unpaid("bad", "ig1", before_paid=before_paid)
        if before_paid or kind == "paid":
            w.add_paid("next", score=1)
        else:
            w.add_unpaid("next", "ig1")
        w.run(48, step_min=7)
        runs[kind] = [(t["at"], t["outcome"]) for t in w.site.attempts]
        assert [o for _t, o in runs[kind]] == ["fail"] * 3 + ["ok"]
    assert runs["unpaid"] == runs["paid"]


def _step_error(n: int):
    from autoclip.post.browser import StepError

    raise StepError(f"this file is refused: {distinct_line(n)}")


def test_uc4_a_waiting_clip_keeps_its_file_through_the_clean_up(world):
    """The janitor runs every half hour. A clip that waits for days must still be there when its turn comes."""
    from autoclip import janitor

    world.block_account("ig1")
    made = world.add_unpaid("u1", "ig1")
    world.run(47, step_min=60, each=lambda: janitor.sweep(world.conn, world.cfg, now=world.now))
    assert world.tries("u1") == [] and Path(made.path).is_file()
    world.run(48, step_min=30, each=lambda: janitor.sweep(world.conn, world.cfg, now=world.now))
    only_live(world, "u1")


def test_uc4_through_the_whole_loop_with_a_power_cut_and_a_lost_outcome(world, monkeypatch):
    """The same promise with loop.run itself, all stages in their real order."""
    from loopkit import neutralize_stages, run_loop_once

    neutralize_stages(monkeypatch)
    world.site.script = {"ig1": ["crash_after"], "ig2": ["unknown_live"], "yt1": ["fail"]}
    made = [world.add_unpaid(f"u-{a}", a) for a in ("ig1", "ig2", "yt1")]
    for _ in range(3 * 24):
        try:
            run_loop_once(world.env)
        except Crash:
            world.restart()
        world.clock.advance(timedelta(minutes=60))
    for m in made:
        rec = only_live(world, m.id)
        assert rec["account"] == m.account and posted_as_stored(m, rec) is None
    assert world.desk.calls == []


# ================================================================================================================
# UC5 the account's limits
# ================================================================================================================
def test_uc5_active_hours(make_env, monkeypatch, tmp_path):
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram", active_hours=[14, 18]),
                                                account("yt1", "youtube", active_hours=[8, 10])])
    for i in range(4):
        w.add_unpaid(f"i{i}", "ig1", before_paid=bool(i % 2))
        w.add_unpaid(f"y{i}", "yt1", before_paid=bool(i % 2))
    w.run(24 * 4)
    assert len(w.site.live) >= 4
    for rec in w.site.live:
        lo, hi = {"ig1": (14, 18), "yt1": (8, 10)}[rec["account"]]
        assert lo <= rec["at"].hour + rec["at"].minute / 60 <= hi, f"{rec['account']} posted at {rec['at']:%H:%M}"


def test_uc5_gaps_and_posts_a_day(world):
    """More unpaid clips than fit, on every account, with paid ones in between."""
    for i in range(9):
        for a in ("ig1", "ig2", "yt1"):
            world.add_unpaid(f"{a}-{i}", a, before_paid=i % 2 == 0)
    for i in range(6):
        world.add_paid(f"i{i}", "instagram")
        world.add_paid(f"y{i}", "youtube")
    world.run(24 * 4, step_min=5)
    live = world.site.live
    assert len(live) > 12
    for a, b in zip(live, live[1:]):
        assert b["at"] - a["at"] >= timedelta(minutes=15), "two posts of the machine too close"
    for acct in ("ig1", "ig2", "yt1"):
        own = [r["at"] for r in live if r["account"] == acct]
        for a, b in zip(own, own[1:]):
            assert b - a >= timedelta(hours=3), f"two posts of {acct} too close"
        per_day: dict = {}
        for t in own:
            per_day[t.date()] = per_day.get(t.date(), 0) + 1
        assert max(per_day.values()) <= (2 if acct.startswith("ig") else 3), per_day


@pytest.mark.parametrize("before_paid", [True, False])
def test_uc5_unpaid_clips_get_the_very_same_slots_as_paid_ones(make_env, monkeypatch, tmp_path, before_paid):
    slots = {}
    for kind in ("paid", "unpaid"):
        w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram", days_old=4), account("yt1", "youtube")],
                  name=f"home-{kind}")
        for i in range(12):
            for a, p in (("ig1", "instagram"), ("yt1", "youtube")):
                if kind == "paid":
                    w.add_paid(f"{a}{i}", p)
                else:
                    w.add_unpaid(f"{a}-{i}", a, before_paid=before_paid)
        w.run(24 * 5, step_min=10)
        slots[kind] = [(r["at"], r["account"]) for r in w.site.live]
    assert len(slots["paid"]) > 8
    assert slots["unpaid"] == slots["paid"]


def test_uc5_pause(world):
    world.add_unpaid("u1", "ig1", before_paid=True)
    pause = world.env.touch_pause()
    world.run(48)
    assert world.site.attempts == []
    pause.unlink()
    world.run(30)
    only_live(world, "u1")


@pytest.mark.parametrize("kind", ["challenge", "captcha", "login_required", "action_block"])
def test_uc5_a_stopped_account_posts_no_unpaid_clip_for_48_hours(world, kind):
    start = world.now
    world.block_account("ig1", kind=kind)
    world.add_unpaid("u1", "ig1", before_paid=True)
    world.run(24 * 4)
    assert only_live(world, "u1")["at"] - start >= timedelta(hours=48)


def test_uc5_a_challenge_on_an_unpaid_clip_stops_the_account_for_paid_ones_too(world):
    world.site.script["ig1"] = ["challenge"]
    world.block_account("ig2", world.now + timedelta(days=1))
    world.add_unpaid("u1", "ig1", before_paid=True)
    world.add_paid("p1")
    world.run(24 * 4)
    first = [r for r in world.site.attempts if r["account"] == "ig1"]
    assert first[0]["outcome"] == "challenge" and first[1]["at"] - first[0]["at"] >= timedelta(hours=48)


@pytest.mark.parametrize("acct,platform", [("ig1", "instagram"), ("yt1", "youtube")])
def test_uc5_a_muted_lane_holds_unpaid_clips_like_paid_ones(world, acct, platform):
    world.mute(f"post:{platform}")
    world.add_unpaid("u1", acct, before_paid=True)
    paid = world.add_paid("p1", platform)
    world.run(30)
    assert world.tries(paid) == [], "control: the mute holds the paid clip"
    assert world.tries("u1") == []
    world.unmute()
    world.run(48)
    only_live(world, "u1")


def test_uc5_an_account_with_an_open_unknown_post_waits(world):
    """As with paid clips: while one post of the account is unresolved nothing else goes out there."""
    world.site.script["ig1"] = ["unknown_live"]
    world.site.readable = False
    world.add_unpaid("u1", "ig1", before_paid=True)
    world.add_unpaid("u2", "ig1", before_paid=True)
    world.run(20)
    own = [r for r in world.site.attempts if r["account"] == "ig1"]
    assert len(own) == 1
    world.site.readable = True
    world.run(72)
    only_live(world, "u1")
    only_live(world, "u2")


def test_uc5_a_young_instagram_account_posts_nothing_in_its_first_days(make_env, monkeypatch, tmp_path):
    w = World(make_env, monkeypatch, tmp_path, [account("ig1", "instagram", days_old=0)])
    w.add_unpaid("u1", "ig1", before_paid=True)
    w.run(24 * 2)
    assert w.site.attempts == []
    w.run(24 * 3)
    only_live(w, "u1")


# ================================================================================================================
# UC6 the order
# ================================================================================================================
def test_uc6_marked_first_then_paid_then_unmarked(world):
    world.block_account("ig2")
    world.block_account("ig2", world.now + timedelta(days=2))
    world.add_unpaid("u-last", "ig1")
    paid = [world.add_paid(f"p{i}", score=99 - i) for i in range(2)]
    world.add_unpaid("u-first", "ig1", before_paid=True)
    world.run(24 * 4)
    assert world.order("ig1") == ["u-first", *paid, "u-last"]


def test_uc6_asking_by_hand_for_one_clip_never_posts_another(world):
    from autoclip import loop

    world.add_unpaid("u1", "ig1", before_paid=True)
    world.add_unpaid("u2", "ig1", before_paid=True)
    world.add_unpaid("u3", "ig1")
    paid = world.add_paid("p1")
    for wanted in (paid, "u3", "u2"):
        n = len(world.site.live)
        for _ in range(200):
            loop.post_stage(world.conn, world.cfg, world.now, account_id="ig1", clip_id=wanted)
            world.clock.advance(timedelta(minutes=20))
            if len(world.site.live) > n:
                break
        assert world.order()[n:] == [wanted]


def test_uc6_the_clip_that_was_stored_first_goes_first(world):
    """unpaid.pick promises the oldest one."""
    for cid in ("u-z", "u-m", "u-a"):
        world.add_unpaid(cid, "ig1")
        world.clock.advance(timedelta(hours=1))
    world.run(24 * 4)
    assert world.order("ig1") == ["u-z", "u-m", "u-a"]


def test_uc6_the_mark_only_counts_on_its_own_account(world):
    world.add_unpaid("u1", "ig2", before_paid=True)
    paid = world.add_paid("p1")
    world.block_account("ig2")
    world.run(30)
    assert world.order() == [paid], "ig1 has a paid clip; the marked clip of ig2 is none of its business"


def test_uc6_a_paid_clip_for_another_platform_leaves_the_slot_free(world):
    world.add_unpaid("u1", "ig1")
    world.block_account("yt1")
    world.block_account("yt1", world.now + timedelta(days=1))
    world.add_paid("p1", "youtube")
    world.run(30)
    assert world.order() == ["u1"]


def test_uc6_a_paid_clip_that_may_not_be_posted_leaves_the_slot_free(world):
    from autoclip import db

    world.add_unpaid("u1", "ig1")
    world.add_paid("p1", campaign="cr-paused")
    world.add_paid("p2", campaign="cr-done")
    world.add_paid("p3", campaign="cr-ok", layers=[HOOK_LAYER, HIDDEN_CARD])
    db.set_paused_flag(world.conn, "cr-paused", "paused by the brand", now=world.now + timedelta(days=9))
    db.set_campaign_status(world.conn, "cr-done", "done")
    world.run(30)
    assert world.order() == ["u1"]


def test_uc6_when_the_page_of_the_paid_campaign_says_closed_the_slot_goes_to_the_unpaid_clip(world, monkeypatch):
    """The paid clip is chosen, then its campaign page is read right before posting and does not accept any more."""
    from autoclip import campaignstatus
    from loopkit import _patch_everywhere

    closed = lambda *_a, **_k: campaignstatus.Reading(accepting=False, reason="Budget spent", ts=world.now)  # noqa: E731
    _patch_everywhere(monkeypatch, campaignstatus.read_public, closed)
    world.add_unpaid("u1", "ig1")
    paid = world.add_paid("p1")
    world.run(30)
    assert world.tries(paid) == []
    only_live(world, "u1")


def test_uc6_a_paid_clip_that_arrives_later_still_goes_first(world):
    """u waits because the day is used up; a paid clip comes in before the next slot opens."""
    world.block_account("ig2")
    world.block_account("ig2", world.now + timedelta(days=2))
    world.already_posted("ig1", days_ago=0.05)
    world.already_posted("ig1", days_ago=0.2)
    world.add_unpaid("u1", "ig1")
    world.run(6)
    assert world.site.attempts == [], "two posts today already"
    paid = world.add_paid("late", score=1)
    world.run(72)
    assert world.order("ig1") == [paid, "u1"]


# ================================================================================================================
# UC7 what add refuses, and files that change
# ================================================================================================================
def untouched(w: World) -> tuple:
    return (w.rows("SELECT id, campaign_id, path, json, status FROM clips ORDER BY id"),
            sorted((p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in w.cfg.clips_dir.rglob("*") if p.is_file())
            if w.cfg.clips_dir.exists() else [])


@pytest.mark.parametrize("why, over", [
    ("unknown account", dict(acct="nobody")),
    ("empty account", dict(acct="")),
    ("no licence line in the caption", dict(caption="Salt goes on the board\n\nWatch this.")),
    ("half of the licence line", dict(caption="Salt goes on the board\n\nFootage: Open Table by Rae Holt")),
    ("another licence line", dict(caption="Salt goes on the board\n\nFootage: Other Show by A. Person, CC BY 4.0")),
    ("another file", dict(sha="0" * 64)),
    ("no file hash", dict(sha="")),
])
def test_uc7_add_refuses_and_leaves_nothing_behind(world, why, over):
    if over.get("sha") == "":
        over = dict(sha=" ")
    before = untouched(world)
    with pytest.raises(Exception):
        world.add_unpaid("u1", over.get("acct", "ig1"), caption=over.get("caption"), sha=over.get("sha"))
    assert untouched(world) == before
    world.run(30)
    assert world.site.attempts == []


def test_uc7_add_refuses_an_id_that_exists_and_keeps_the_first_clip_whole(world):
    first = world.add_unpaid("u1", "ig1", before_paid=True)
    before = untouched(world)
    with pytest.raises(Exception):
        world.add_unpaid("u1", "ig2", content=b"another video" * 50, caption=world.caption("Another text"))
    assert untouched(world) == before, "the refused clip must not touch the stored one, its file included"
    world.run(48)
    rec = only_live(world, "u1")
    assert rec["account"] == "ig1" and rec["sha"] == first.sha and posted_as_stored(first, rec) is None


def test_uc7_add_refuses_the_id_of_a_posted_clip_and_of_a_paid_one(world):
    world.add_unpaid("u1", "ig1")
    world.run(30)
    only_live(world, "u1")
    paid = world.add_paid("p1", "youtube")
    for cid in ("u1", paid):
        before = untouched(world)
        with pytest.raises(Exception):
            world.add_unpaid(cid, "ig1", content=b"fresh" * 90)
        assert untouched(world) == before
    world.run(48)
    assert len(world.live("u1")) == 1
    only_live(world, paid)


def test_uc7_add_refuses_a_file_that_is_not_there(world):
    from autoclip import unpaid

    with pytest.raises(Exception):
        unpaid.add(world.conn, world.cfg, "u1", world.dir / "gone.mp4", "ig1", world.caption(), TAGS, "t", sha256="0" * 64,
                   licence=LICENCE, layers=[HOOK_LAYER, CARD], duration_s=20.0)
    assert world.rows("SELECT COUNT(*) FROM clips") == [(0,)]


def test_uc7_the_hash_may_be_written_in_capitals_or_not_but_never_differ(world):
    path = world.file("in-x", b"abc" * 99)
    good = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(Exception):
        world.add_unpaid("u1", "ig1", content=b"abc" * 99, sha=good[:-1] + ("0" if good[-1] != "0" else "1"))
    world.add_unpaid("u1", "ig1", content=b"abc" * 99, sha=good)


@pytest.mark.parametrize("how", ["changed", "one byte more", "gone", "empty"])
@pytest.mark.parametrize("before_paid", [True, False])
def test_uc7_a_stored_file_that_changes_or_disappears_is_not_posted(world, how, before_paid):
    made = world.add_unpaid("u1", "ig1", before_paid=before_paid)
    p = Path(made.path)
    data = p.read_bytes()
    {"changed": lambda: p.write_bytes(data[:-1] + b"?"), "one byte more": lambda: p.write_bytes(data + b"\0"),
     "gone": p.unlink, "empty": lambda: p.write_bytes(b"")}[how]()
    paid = world.add_paid("p1")
    world.run(48)
    assert [r for r in world.site.attempts if r["path"] == str(p)] == []
    only_live(world, paid)


def test_uc7_a_file_that_changes_between_two_tries_is_not_posted(world):
    made = world.add_unpaid("u1", "ig1")
    world.site.script["ig1"] = ["fail"]
    world.site.on_upload = lambda rec: Path(rec["path"]).write_bytes(b"replaced by something else")
    world.run(72)
    assert len([r for r in world.site.attempts if r["path"] == str(made.path)]) == 1


def test_uc7_the_stored_copy_is_posted_when_the_original_goes_away(world):
    made = world.add_unpaid("u1", "ig1")
    original = world.dir / "in-u1.mp4"
    assert original.resolve() != Path(made.path).resolve()
    original.write_bytes(b"reused for the next download")
    world.run(30)
    assert only_live(world, "u1")["sha"] == made.sha


# ================================================================================================================
# UC8 a layer to see, no look-alike, no repeated hook
# ================================================================================================================
@pytest.mark.parametrize("layers", [
    [],
    [HOOK_LAYER],
    [HOOK_LAYER, {**CARD, "adds_info": False}],
    [HOOK_LAYER, HIDDEN_CARD],
    [HOOK_LAYER, HIDDEN_CARD, {**CARD, "start_s": 2.3}],
], ids=["none", "hook only", "a card that adds nothing", "a hidden card", "two hidden cards"])
@pytest.mark.parametrize("before_paid", [True, False])
def test_uc8_no_layer_a_viewer_can_see_no_post(world, layers, before_paid):
    try:
        world.add_unpaid("u1", "ig1", layers=layers, before_paid=before_paid)
    except Exception:
        pass
    paid = world.add_paid("p1")
    world.run(48)
    assert world.tries("u1") == []
    only_live(world, paid)


@pytest.mark.parametrize("layers", [[HOOK_LAYER, CARD], [CARD], [HOOK_LAYER, HIDDEN_CARD, STORY], [STORY]],
                         ids=["card after the hook", "card without a hook", "hidden card and a storyline", "storyline"])
def test_uc8_one_visible_layer_is_enough(world, layers):
    world.add_unpaid("u1", "ig1", layers=layers)
    world.run(30)
    only_live(world, "u1")


@pytest.mark.parametrize("bits, posted", [(0, False), (6, False), (12, True)])
@pytest.mark.parametrize("status", ["published", "unknown", "lost"])
def test_uc8_a_look_alike_of_a_post_of_another_account_on_the_platform(world, bits, posted, status):
    ph = phash_of("the same picture")
    world.already_posted("ig2", phash=ph, days_ago=2, status=status)
    world.add_unpaid("u1", "ig1", phash=flip(ph, bits), before_paid=True)
    world.run(30, stages=("post",))
    assert bool(world.live("u1")) is posted


def test_uc8_a_look_alike_on_the_other_platform_is_fine(world):
    ph = phash_of("the same picture")
    world.already_posted("yt1", phash=ph)
    world.add_unpaid("u1", "ig1", phash=ph)
    world.run(30)
    only_live(world, "u1")


@pytest.mark.parametrize("second", ["ig1", "ig2"])
def test_uc8_two_unpaid_clips_that_look_alike_only_the_first_goes_out(world, second):
    ph = phash_of("one picture")
    world.add_unpaid("u1", "ig1", phash=ph)
    world.add_unpaid("u2", second, phash=flip(ph, 2))
    world.run(24 * 4)
    assert len(world.live("u1")) + len(world.live("u2")) == 1


@pytest.mark.parametrize("second", ["ig1", "ig2"])
def test_uc8_the_same_video_stored_twice_without_a_picture_hash_goes_out_once(world, second):
    """`phash` may be left out of add(). The very same file is still a clip that was already posted."""
    video = b"one and the same video" * 60
    a = world.add_unpaid("u1", "ig1", phash="", content=video)
    try:
        world.add_unpaid("u2", second, phash="", content=video)
    except Exception:
        pass
    world.run(24 * 4)
    assert len([r for r in world.site.live if r["sha"] == a.sha]) == 1


@pytest.mark.parametrize("acct, posted", [("ig1", False), ("ig2", True)])
def test_uc8_a_hook_the_account_already_used(world, acct, posted):
    """Same first line and same words on the screen as a post of ig1: never again on ig1, fine on ig2."""
    line = "He salted the board before the meat touched it"
    world.already_posted("ig1", hook=line, days_ago=9)
    world.add_unpaid("u1", acct, caption=world.caption(line), layers=[{**HOOK_LAYER, "text": line}, CARD], before_paid=True)
    world.run(48)
    assert bool(world.live("u1")) is posted


def test_uc8_two_unpaid_clips_with_one_hook_on_one_account(world):
    line = "He salted the board before the meat touched it"
    for i in (1, 2):
        world.add_unpaid(f"u{i}", "ig1", caption=world.caption(line), layers=[{**HOOK_LAYER, "text": line}, CARD])
    world.run(24 * 4)
    assert world.order("ig1") in (["u1"], ["u2"])


def test_uc8_a_blocked_clip_does_not_stand_in_the_way_of_the_next(world):
    """Two unpaid clips of one account: the older one may not be posted, the younger one may."""
    line = "He salted the board before the meat touched it"
    world.already_posted("ig1", hook=line, days_ago=9)
    world.add_unpaid("u1", "ig1", caption=world.caption(line), layers=[{**HOOK_LAYER, "text": line}, CARD])
    world.add_unpaid("u2", "ig1", layers=[HOOK_LAYER, HIDDEN_CARD])
    gone = world.add_unpaid("u3", "ig1")
    Path(gone.path).unlink()
    world.add_unpaid("u4", "ig1")
    world.run(48)
    assert world.order("ig1") == ["u4"]


def test_uc8_paid_clips_know_the_unpaid_posts(world):
    """The other direction: a paid clip that repeats the hook or the picture of an unpaid post of the account."""
    line = "He salted the board before the meat touched it"
    ph = phash_of("one picture")
    world.block_account("ig2")
    world.block_account("ig2", world.now + timedelta(days=2))
    world.block_account("ig2", world.now + timedelta(days=4))
    world.add_unpaid("u1", "ig1", caption=world.caption(line), layers=[{**HOOK_LAYER, "text": line}, CARD], phash=ph,
                     before_paid=True)
    same_hook = world.add_paid("same-hook", hook=line, score=99)
    same_look = world.add_paid("same-look", phash=flip(ph, 3), score=98)
    other = world.add_paid("other", score=5)
    world.run(24 * 4)
    assert world.order("ig1") == ["u1", other], f"hook repeat {same_hook}, look-alike {same_look}"


@pytest.mark.parametrize("before_paid", [True, False])
def test_uc6_uc9_a_clip_that_fails_the_last_check_does_not_block_its_account(world, before_paid):
    """The check right before posting refuses the clip. The account's other clips, paid and unpaid, still go out."""
    try:
        world.add_unpaid("u-bad", "ig1", before_paid=before_paid,
                         layers=[HOOK_LAYER, {**CARD, "text": "SPEAKER_1 owns the restaurant."}])
    except Exception:  # refusing it at the door is the better answer
        pass
    world.clock.advance(timedelta(minutes=1))
    world.add_unpaid("u-good", "ig1", before_paid=before_paid)
    world.block_account("ig2")
    world.block_account("ig2", world.now + timedelta(days=2))
    paid = world.add_paid("p1")
    world.run(72)
    assert world.live("u-bad") == []
    only_live(world, paid)
    only_live(world, "u-good")
