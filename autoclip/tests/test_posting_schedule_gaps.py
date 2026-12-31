"""Cases of PSR3, PSR4, PSR5, PSR8 and PSR11 that the first tests left open (found by changing the product on purpose)."""

from __future__ import annotations

import pytest
from hypothesis import given, seed
from hypothesis import strategies as st

from schedulekit import A, account, day, video_url, world
from test_posting_schedule_recovery import Killed, Maker, restart
from test_posting_schedule_review import (
    MIN, NOTICES, SEED, acct_of, assert_kept_or_acted_on, fresh, hyp, read, ready_to_publish, stored, studio,
    wait_on,
)
from test_posting_schedule_verdict import check_wait, react

CLAIMED = "Copyright claim found. "


# ================================================================================================ PSR3: what is a strike
@pytest.mark.parametrize("heading", ["Copyright claim", "Copyright block", "Copyright match"])
def test_psr3_a_heading_that_is_no_strike_heading_is_no_strike(heading):
    assert read(heading) == ("claim", True, False)
    text = f"Checks complete\n{heading}\nSee details"
    assert read(text)[2] is False, text  # only the "Copyright strike" line is promised to count with a line after it
    assert react(heading, "refused") == (True, False), "warm-ups stop, paid posts go on"


@pytest.mark.parametrize("sentence", [
    "Limits were applied and a copyright strike has not been issued.",
    "A penalty was applied but a copyright strike is not being added.",
])
def test_psr3_a_strike_said_not_to_be_there_is_none_after_another_verb(sentence):
    assert read(CLAIMED + sentence) == ("claim", True, False), sentence


@pytest.mark.parametrize("sentence", [
    "A claim on your video was issued instead of a strike.",
    "A block on your video was applied rather than a strike.",
    "A claim against this video was added in place of a strike.",
])
def test_psr3_a_verb_that_belongs_to_the_claim_states_no_strike(sentence):
    assert read(CLAIMED + sentence) == ("claim", True, False), sentence


@pytest.mark.parametrize("others", ["claims, strikes or matches were detected", "claims, strikes, or matches were found"])
def test_psr3_a_list_said_to_be_empty_holds_no_strike(others):
    """"No text that is clean today stops being clean": the list is one "no" phrase, its commas do not end it."""
    text = f"{CLAIMED}No {others} on your other videos."
    assert read(text) == ("claim", True, False), text


@pytest.mark.parametrize("comma", [", ", ": ", " - "])
def test_psr11_a_denial_before_the_clause_of_the_strike_does_not_deny_it(comma):
    text = f"{CLAIMED}Video can't be monetized{comma}a copyright strike was issued."
    assert read(text) == ("claim", True, True), text


# ================================================================================================ PSR4: what is waited on
@pytest.mark.parametrize("words", ["Ad suitability is still running", "Community guidelines still running"])
def test_psr4_a_check_named_without_the_word_check_that_still_runs_holds_the_publish(tmp_path, words):
    text = f"Copyright check complete. No issues found. {words}."
    assert check_wait(text, tmp_path) == ([], "ready", False), text


@pytest.mark.parametrize("words", [
    "Monetization: your payment account approval is pending",
    "Ad suitability: your appeal is pending",
])
def test_psr4_something_pending_that_is_no_check_does_not_hold_the_publish(words):
    text = f"Copyright check complete. No issues found. {words}."
    assert wait_on([text]) == (True, 0), text


@pytest.mark.parametrize("text", [
    "Checking for copyright claims detected by Content ID, 2 minutes left",
    "Checking 40% for claims found by Content ID",
])
def test_psr4_a_check_that_runs_states_no_claim_yet(tmp_path, text):
    assert check_wait(text, tmp_path) == ([], "ready", False), text


# ================================================================================================ PSR5: restarts and writes
def die_during_the_public_look(bot) -> None:
    """One pass of the loop that dies while it asks youtube.com, signed out, whether the video is public."""
    handle = bot.youtube.handle

    def killed(*_a):
        raise Killed()

    bot.youtube.handle = killed
    try:
        bot.tick()
    except Killed:
        pass
    finally:
        bot.youtube.handle = handle


@pytest.mark.parametrize("recover", [True, False], ids=["orphans recovered first", "the later look first"])
@pytest.mark.parametrize("kind", ["claim", "strike"])
def test_psr5_process_dies_during_the_public_look(tmp_path, kind, recover):
    import autoclip.post as postmod

    with world(tmp_path, real_post=True) as bot:
        cid = ready_to_publish(bot, NOTICES[kind], public=True, short=True)
        die_during_the_public_look(bot)
        assert bot.clicked == [cid], "setup: the warm-up was not published"
        restart(bot)
        bot.mp.setattr(postmod, "_recheck_profile", lambda *_a, **_k: "studio00001")  # the browser finds the video
        bot.clock.advance(120 * MIN)
        if recover:
            bot.loop.recover_orphaned_posting_clips(bot.conn, bot.cfg, bot.now)
        bot.loop.recheck_stage(bot.conn, bot.cfg, bot.now)
        row = bot.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()
        if kind == "claim":  # a strike blocks the account, and a blocked account gets no later look
            assert row[0] == "published", "setup: the later look did not finish the post"
        assert_kept_or_acted_on(bot, cid, NOTICES[kind], "after the later look")
        bot.warmup.act_on_stored(bot.conn, bot.cfg, bot.now)
        assert bot.warmup.stopped(bot.conn, A), f"no stop; the stored post says {stored(bot, cid)!r}"


@pytest.mark.parametrize("kind", ["claim", "strike"])
def test_psr5_the_later_look_alone_keeps_a_notice_nothing_has_acted_on(tmp_path, kind):
    """Only the look that finds the video runs, so nothing else has read the notice yet."""
    import autoclip.post as postmod

    with world(tmp_path, real_post=True) as bot:
        cid = ready_to_publish(bot, NOTICES[kind], public=True, short=True)
        die_during_the_public_look(bot)
        assert bot.clicked == [cid], "setup: the warm-up was not published"
        restart(bot)
        assert not bot.warmup.stopped(bot.conn, A), "setup: something has already acted on the notice"
        bot.mp.setattr(postmod, "_recheck_profile", lambda *_a, **_k: "studio00001")
        key = bot.conn.execute("SELECT idempotency_key FROM posts WHERE clip_id=?", (cid,)).fetchone()[0]
        found = postmod.recheck_unknown(bot.cfg, bot.conn, key, caption="a clip", hashtags=[])
        assert found.status == "published", found
        assert_kept_or_acted_on(bot, cid, NOTICES[kind], "after the later look")


@pytest.mark.parametrize("kind", ["claim", "strike"])
def test_psr5_the_failure_of_the_last_write_stands_beside_the_notice(tmp_path, kind):
    with world(tmp_path, real_post=True) as bot:
        cid = ready_to_publish(bot, NOTICES[kind], public=True, short=True)
        bot.conn.execute("CREATE TRIGGER refuse BEFORE UPDATE ON posts WHEN NEW.status='published' "
                         "BEGIN SELECT RAISE(ABORT, 'the disk refused this write'); END")
        bot.conn.commit()
        bot.tick()
        assert bot.clicked == [cid], "setup: the warm-up was not published"
        text = stored(bot, cid)
        assert NOTICES[kind].lower() in text.lower() and "the disk refused this write" in text, text


# ================================================================================================ PSR8: who is first
def refused_in_order(bot, order: list[int]) -> list[str]:
    """One account and listed item each. The host refuses them one after another in `order`, 65 minutes apart."""
    ids = [f"yt_r{i}" for i in range(len(order))]
    maker = Maker(bot)
    items = [bot.list_item(accounts=(i,), url=video_url(f"psr8o{k}"), title=f"A story about thing number {k}")
             for k, i in enumerate(ids)]
    bot.go(day(1), "08:00")
    for k in order:
        maker.trouble["download"] = ["403"]
        (item,) = [i for i in bot.warmup.load_items(bot.cfg, bot.now)[0] if i.url[-11:] == items[k]["url"][-11:]]
        try:
            bot.warmup.run_job(bot.conn, bot.cfg, acct_of(bot, ids[k]), item, bot.now)
        except Exception:  # noqa: BLE001  the refusal
            pass
        bot.clock.advance(65 * MIN)
    assert maker.runs["download"] == len(order), "setup: not every item was refused"
    return ids


@pytest.mark.parametrize("next_day", [False, True], ids=["the same day", "the next day"])
@pytest.mark.parametrize("order", [[2, 1, 0], [1, 0, 2], [1, 2, 0]], ids=["210", "102", "120"])
def test_psr8_refused_longest_ago_is_first_whatever_the_account_names(order, next_day):
    with fresh([account(f"yt_r{i}") for i in range(3)]) as bot:
        ids = refused_in_order(bot, order)
        if next_day:
            bot.go(day(2), "08:00")
        job = bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert job is not None and job[0].id == ids[order[0]], (order, job and job[0].id)


@seed(SEED)
@hyp(20)
@given(order=st.permutations(range(3)), next_day=st.booleans())
def test_psr8_property_refusal_order(order, next_day):
    with fresh([account(f"yt_r{i}") for i in range(3)]) as bot:
        ids = refused_in_order(bot, list(order))
        if next_day:
            bot.go(day(2), "08:00")
        job = bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert job is not None and job[0].id == ids[order[0]], (order, job and job[0].id)


# ================================================================================================ the stored post
@pytest.mark.parametrize("problem", ["published before processing finished (uploading)", "cover skipped: no preview"])
def test_psr5_other_problem_notes_of_a_warmup_stay_in_the_stored_post(tmp_path, problem):
    """The post module's contract: only notes that report what happened are kept out of the stored error."""
    with world(tmp_path, real_post=True) as bot:
        clicked = studio(bot, notes=[problem, "processing at publish: done"])
        cid = bot.add_warmup()
        bot.go(day(1), "19:00")
        bot.tick()
        assert clicked == [cid], "setup: the warm-up was not published"
        text = stored(bot, cid).lower()
        assert problem in text and "processing at publish" not in text, text
