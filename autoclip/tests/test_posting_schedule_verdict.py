"""Posting schedule tests: rules PSR10 to PSR13 and "PSR4, more words" (docs/INVARIANTS.md, commit f4c0950).

Written from the text of the rules. No expected value comes from a function body under autoclip/src. The status texts go
through the real post(), the real wait for Studio's checks and the real reactions of the loop; only the Studio upload,
YouTube, the video host and the clock are fake. No test reaches the network, a browser or a real account.
"""
from __future__ import annotations

import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given, seed, strategies as st

from schedulekit import A, account, day, video_url, world
from test_posting_schedule_recovery import Killed, Site, dies, pass_once, restart
from test_posting_schedule_review import ALL_DAY, C, E3, MIN, OLD, SEC, SEED, fresh, hyp, read, stored, studio, wait_on

CLEAN = "Checks complete. No issues found."
MIXED = day(-2).isoformat()  # with this schedule start, day 1 wants one warm-up and one paid post


# ================================================================================================ helpers
def reaction(folder: Path, text: str, path: str, die_at: int | None = None) -> tuple[bool, bool, int, str]:
    """(warm-ups stopped, paid posts stopped too, database steps of the posting pass, stored post status).

    `path` "refused": Studio's checks say `text` before the Publish click. `path` "published": Studio answers the click
    with `text`. `die_at`: the posting pass dies after that many database steps and the bot starts again."""
    from autoclip import warmup

    with world(folder, [account(schedule_start=MIXED, active_hours=ALL_DAY)], real_post=True) as bot:
        studio(bot, status=text) if path == "refused" else studio(bot, notes=[text])
        cid = bot.add_warmup()
        bot.go(day(1), "09:00")
        steps = 0
        if die_at is None:
            bot.tick()
            assert cid in bot.reached, "setup: the warm-up upload was never opened"
        else:
            steps = dies(bot, bot.tick, die_at)
        row = bot.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()
        status = row[0] if row else ""
        for _ in range(3):  # the next passes: an unfinished upload is looked at and a stored verdict acted on
            pass_once(bot)
            bot.clock.advance(timedelta(minutes=40))
        stopped = bool(warmup.stopped(bot.conn, A))
        clicked = studio(bot)  # from here on Studio finds nothing
        paid = bot.add_paid("c1")
        bot.play(bot.now + timedelta(hours=9), step=30)
        return stopped, paid not in clicked, steps, status


def react(text: str, path: str) -> tuple[bool, bool]:
    with tempfile.TemporaryDirectory() as tmp:
        return reaction(Path(tmp) / "w", text, path)[:2]


def steps_of(folder: Path, text: str, path: str) -> int:
    """The database steps of one posting pass that is never killed."""
    return reaction(folder, text, path, die_at=10**9)[2]


PATHS = ["refused", "published"]


# ================================================================================================
# PSR10: "Let T be the status text as Studio shows it, with its line breaks and at any length. Whether a warm-up has a
# claim, and whether it has a strike, is decided on T. Joining lines, shortening, storing, or a restart at any moment
# never changes either answer: the reaction to T is the same with a restart as without one, also when the statement
# stands after character 200 or on a line of its own. A line that reads only "Copyright strike" is a claim and a strike
# whatever line follows it, unless the line before is an unfinished or denying sentence it completes, or the line after
# takes it back ("No", "None")."
# ================================================================================================
FILLER = ["Video uploaded to your channel.", "Title and description are saved.", "Thumbnail is set.",
          "Audience is set to everyone.", "Standard definition is ready to watch.", "Playlist is selected.",
          "Visibility settings are open.", "Captions were added by the owner of the channel."]
PAD = "\n".join(FILLER)
assert len(PAD) > 200
FOLLOWERS = ["Learn more", "See details", "If you think this is a mistake, you can appeal.",
             "This affects your channel for 90 days", "Your channel is affected.", "Ad suitability check complete",
             "Penalties may apply"]
BEFORE = ["Checks complete", "Copyright claim found", "Details", "Video uploaded to your channel."]
CUTS_IT = ["This is not a", "You have not received a", "There is no", "This does not count as a"]
LONG_STRIKE = f"{PAD}\nCopyright strike received"
LONG_CLAIM = f"{PAD}\nCopyright claim found"
LONG_TEXTS = {  # name: (text, strike)
    "strike after 200 characters": (LONG_STRIKE, True),
    "claim after 200 characters": (LONG_CLAIM, False),
    "heading after 200 characters": (f"{PAD}\nCopyright strike\nLearn more", True),
    "one long line": (" ".join(FILLER) + " You have received a copyright strike.", True),
    "statement far down": ("\n".join(FILLER * 4) + "\nA copyright strike was issued", True),
    "claim first, strike far down": (f"Copyright claim found\n{PAD}\nCopyright strike", True),
}


@pytest.mark.parametrize("follower", FOLLOWERS)
@pytest.mark.parametrize("before", BEFORE)
def test_psr10_a_heading_line_is_a_strike_whatever_follows(before, follower):
    assert read(f"{before}\nCopyright strike\n{follower}") == ("claim", True, True)


@pytest.mark.parametrize("before", CUTS_IT)
def test_psr10_a_line_that_completes_a_denying_sentence_is_no_strike(before):
    assert read(f"Copyright claim found.\n{before}\ncopyright strike")[2] is False


@pytest.mark.parametrize("after", ["No", "None"])
def test_psr10_the_next_line_takes_the_heading_back(after):
    assert read(f"Copyright claim found\nCopyright strike\n{after}")[2] is False


@pytest.mark.parametrize("text, strike", LONG_TEXTS.values(), ids=LONG_TEXTS)
def test_psr10_the_reading_of_a_long_text(text, strike):
    assert read(text) == ("claim", True, strike)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text, strike", LONG_TEXTS.values(), ids=LONG_TEXTS)
def test_psr10_the_reaction_to_a_long_text(text, strike, path):
    assert react(text, path) == (True, strike)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("follower", ["Learn more", "If you think this is a mistake, you can appeal."])
def test_psr10_the_reaction_to_a_heading_line(follower, path):
    assert react(f"Checks complete\nCopyright strike\n{follower}", path) == (True, True)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text", ["Copyright claim found.\nThis is not a\ncopyright strike",
                                  "Copyright claim found\nCopyright strike\nNone"], ids=["completes", "taken back"])
def test_psr10_a_denied_heading_does_not_stop_paid_posts(text, path):
    assert react(text, path) == (True, False)


@pytest.mark.parametrize("path", PATHS)
def test_psr10_a_restart_at_any_step_gives_the_same_reaction(tmp_path, path):
    total = steps_of(tmp_path / "whole", LONG_STRIKE, path)
    wrong, checked = {}, 0
    for k in range(total + 1):
        stopped, blocked, _steps, status = reaction(tmp_path / f"at{k}", LONG_STRIKE, path, die_at=k)
        if path == "published" and status != "published":
            continue  # died before anything Studio said was stored
        checked += 1
        if (stopped, blocked) != (True, True):
            wrong[k] = (stopped, blocked)
    assert checked, "setup: no step was checked"
    assert not wrong, f"(warm-ups stopped, paid stopped) after dying at these of {total} steps: {wrong}"


STATEMENTS = {"Copyright claim found": False, "Copyright: video blocked in 12 countries": False,
              "Copyright strike received": True, "A copyright strike was issued": True, "Copyright strike": True}


@seed(SEED)
@hyp(30)
@given(statement=st.sampled_from(list(STATEMENTS)), before=st.lists(st.sampled_from(FILLER), max_size=14),
       after=st.lists(st.sampled_from(FILLER), max_size=3), path=st.sampled_from(PATHS),
       glue=st.sampled_from(["\n", "\n\n", ". "]), die=st.one_of(st.none(), st.floats(0, 1)))
def test_psr10_property(statement, before, after, path, glue, die):
    if statement == "Copyright strike" and glue == ". ":
        glue = "\n"  # the bare heading is a line of its own
    lines = [*before, statement, *after]
    text = glue.join(line.rstrip(".") if glue == ". " else line for line in lines)
    strike = STATEMENTS[statement]
    assert read(text) == ("claim", True, strike), text
    with tempfile.TemporaryDirectory() as tmp:
        die_at = None if die is None else int(die * steps_of(Path(tmp) / "whole", text, path))
        stopped, blocked, _steps, status = reaction(Path(tmp) / "w", text, path, die_at=die_at)
    if die is not None and path == "published" and status != "published":
        return
    assert (stopped, blocked) == (True, strike), (text, path, die_at, status)


# ================================================================================================
# PSR11: "Not, can't, cannot, couldn't, unable, without, no and never deny only what stands in the same clause, up to
# the next comma, colon, bracket, dash or end of sentence. [...] A condition (if, may, might, could, learn, avoid) that
# stands before the statement binds the rest of its sentence [...] a denial of the strike itself after a comma or
# bracket ("A copyright strike, however, has not been issued") is no strike."
# ================================================================================================
QUOTED = {  # text: (claim, strike), every sentence the rule quotes
    "Video can't be monetized, copyright strike received": (True, True),
    "This video cannot be published: a copyright strike was issued": (True, True),
    "Your video was not published, you received a copyright strike": (True, True),
    "No issues with ad suitability, but a copyright claim was found": (True, False),
    "If your video is blocked, a copyright strike may be issued": (False, False),
    # "May not" is a condition, "could not" a denial
    "Your video may not be visible: a copyright strike was issued": (False, False),
    "Your video could not be published: a copyright strike was issued": (True, True),
    # a condition inside a closed bracket binds only that bracket
    "Video blocked (learn more): copyright strike received": (True, True),
}
HOWEVER = "Copyright claim found. A copyright strike, however, has not been issued"


def judged(text: str) -> tuple[bool, bool]:
    result, notice, strike = read(text)
    assert notice == (result == "claim"), (text, result, notice)
    return notice, strike


@pytest.mark.parametrize("text, expected", QUOTED.items(), ids=range(len(QUOTED)))
def test_psr11_the_reading_of_the_quoted_sentences(text, expected):
    assert judged(text) == expected, text


def test_psr11_a_denial_of_the_strike_itself_after_a_comma():
    assert judged(HOWEVER) == (True, False)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text, expected", [*QUOTED.items(), (HOWEVER, (True, False))], ids=range(len(QUOTED) + 1))
def test_psr11_the_reaction_to_the_quoted_sentences(text, expected, path):
    assert react(text, path) == expected, text


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text, expected", [*QUOTED.items(), (HOWEVER, (True, False))], ids=range(len(QUOTED) + 1))
def test_psr11_a_restart_in_the_posting_pass_gives_the_same_reaction(tmp_path, text, expected, path):
    total = steps_of(tmp_path / "whole", text, path)
    wrong, checked = {}, 0
    for k in sorted({int(total * part) for part in (0.3, 0.6, 0.8, 0.9, 0.97, 1.0)}):
        stopped, blocked, _steps, status = reaction(tmp_path / f"at{k}", text, path, die_at=k)
        if path == "published" and status != "published":
            continue  # died before anything Studio said was stored
        checked += 1
        if (stopped, blocked) != expected:
            wrong[k] = (stopped, blocked)
    assert checked, "setup: no step was checked"
    assert not wrong, f"{text!r}: expected {expected}, after dying at these of {total} steps: {wrong}"


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text, expected", QUOTED.items(), ids=range(len(QUOTED)))
def test_psr11_the_reaction_to_a_quoted_sentence_after_a_long_text(text, expected, path):
    assert react(f"{PAD}\n{text}", path) == expected, text


@pytest.mark.parametrize("text", ["No copyright strike was issued", "A copyright strike couldn't be issued",
                                  "Copyright strike not issued", "A copyright strike was never issued"])
def test_psr11_a_denial_in_the_same_clause_still_denies(text):
    assert judged(text)[1] is False


DENIALS = ["Video can't be monetized", "This video cannot be published", "Your video was not published",
           "We couldn\u2019t verify the upload", "You are unable to go live", "The video went up without ads",
           "No ads will run on it", "Monetization was never started"]
FOUND = {"copyright strike received": True, "a copyright strike was issued": True,
         "you received a copyright strike": True, "a copyright claim was found": False,
         "copyright claim detected": False}
BREAKS = ["{d}, {s}", "{d}: {s}", "{d} - {s}", "{d} \u2013 {s}", "{d}. {S}", "{d}! {S}", "{d} ({s})", "{S} ({d})"]
CONDITIONS = ["If your video is blocked", "If you upload it again, for any reason", "If the owner objects: then",
              "Learn what happens when, for example", "To avoid a penalty, know that when",
              "It could happen that, for this video", "You might find that, later on",
              "This may mean that, in some cases"]


# conditions that stand inside a closed bracket, the statement outside it
BRACKETED = {
    "Video blocked (if you upload it again): copyright strike received": (True, True),
    "Video blocked (this may change): copyright strike received": (True, True),
    "Video hidden (you might appeal) and a copyright strike was issued": (True, True),
    "Video blocked (to avoid more trouble, read this): a copyright claim was found": (True, False),
    "Video blocked (it could change) - copyright claim detected": (True, False),
    "Copyright strike received (learn more)": (True, True),
}
# the condition and the statement in the same bracket, or a condition before the bracket that holds the statement
SAME_BRACKET = [
    "Video uploaded (if your video is blocked, a copyright strike may be issued)",
    "Status (learn what happens when a copyright strike is issued)",
    "Status (if a video is blocked, a copyright strike is issued)",
    "Status (you might see this: a copyright claim was found)",
    "If your video is blocked (a copyright strike is issued)",
]


@pytest.mark.parametrize("text, expected", BRACKETED.items(), ids=range(len(BRACKETED)))
def test_psr11_a_condition_inside_a_bracket_binds_only_that_bracket(text, expected):
    assert judged(text) == expected, text


@pytest.mark.parametrize("text", SAME_BRACKET, ids=range(len(SAME_BRACKET)))
def test_psr11_a_condition_binds_a_statement_in_the_same_bracket(text):
    assert judged(text) == (False, False), text


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text, expected", [(list(BRACKETED)[0], (True, True)), (SAME_BRACKET[2], (False, False))],
                         ids=["bracket outside", "same bracket"])
def test_psr11_the_reaction_to_a_condition_in_a_bracket(text, expected, path):
    assert react(text, path) == expected, text


def test_psr11_an_unclosed_bracket_does_not_end_a_condition():
    """Only a closed bracket keeps a condition to itself. Whether "Video blocked" is a claim by itself is not asked."""
    assert read("Video blocked (learn more, copyright strike received")[2] is False


# a denial covers the whole list it stands before; the list ends where a part has its own subject and verb
LISTS = {
    "No penalties, strikes or restrictions were applied": (False, False),
    "No claims, strikes or matches were detected": (False, False),
    "No restrictions, a copyright strike was issued": (True, True),
    "No issues, copyright strike received": (True, True),
}
MORE_LISTS = {
    "Copyright claim found. No penalties, strikes or restrictions were applied.": (True, False),
    "Copyright claim found. No claims, strikes or matches were detected on your other videos.": (True, False),
    "No copyright claims, strikes, or matches have been detected": (False, False),
    "No claims or strikes were found on this video": (False, False),
    "No penalties and strikes were applied": (False, False),
    "No claims nor strikes were identified": (False, False),
    "No restrictions, a copyright claim was found": (True, False),
    "No appeal is possible, you received a copyright strike": (True, True),
    "No ads will run and a copyright strike was issued": (True, True),
    "No changes or edits were made, a copyright strike was received": (True, True),
    "No restrictions or penalties apply, and a copyright strike was issued": (True, True),
}


@pytest.mark.parametrize("text, expected", [*LISTS.items(), *MORE_LISTS.items()], ids=range(len(LISTS) + len(MORE_LISTS)))
def test_psr11_the_reading_of_a_denied_list(text, expected):
    assert judged(text) == expected, text


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("text, expected", LISTS.items(), ids=range(len(LISTS)))
def test_psr11_the_reaction_to_a_denied_list(text, expected, path):
    assert react(text, path) == expected, text


NOUNS = ["claims", "penalties", "restrictions", "matches", "blocks", "warnings"]


@seed(SEED)
@hyp(300)
@given(nouns=st.lists(st.sampled_from(NOUNS), min_size=1, max_size=3, unique=True), at=st.integers(0, 3),
       strikes=st.sampled_from(["strikes", "copyright strikes"]),
       last=st.sampled_from([" or ", " and ", " nor ", ", ", ", or ", ", and "]),
       verb=st.sampled_from(["applied", "detected", "found", "issued", "received", "identified", "added", "given"]),
       head=st.sampled_from(["", "Copyright claim found. "]))
def test_psr11_property_a_denial_covers_its_list(nouns, at, strikes, last, verb, head):
    items = [*nouns[:at], strikes, *nouns[at:]]
    text = f"{head}No {', '.join(items[:-1])}{last}{items[-1]} were {verb}"
    assert judged(text) == (bool(head), False), text
    ended = f"No {items[0]}, a copyright strike was {verb}"  # the next part has its own subject and verb
    assert judged(ended) == (True, True), ended


@seed(SEED)
@hyp(400)
@given(denial=st.sampled_from(DENIALS), found=st.sampled_from(list(FOUND)), shape=st.sampled_from(BREAKS),
       condition=st.sampled_from(CONDITIONS), comma=st.sampled_from([", ", " "]))
def test_psr11_property(denial, found, shape, condition, comma):
    text = shape.format(d=denial, s=found, S=found[0].upper() + found[1:])
    assert judged(text) == (True, FOUND[found]), text
    held = f"{condition}{comma}{found}"
    assert judged(held) == (False, False), held
    later = f"{condition}{comma}something changes. {found[0].upper() + found[1:]}"  # the next sentence is free again
    assert judged(later) == (True, FOUND[found]), later
    outside = f"{denial} ({condition}): {found}"  # the condition is kept to its bracket
    assert judged(outside) == (True, FOUND[found]), outside
    inside = f"Status ({condition}{comma}{found})"
    assert judged(inside) == (False, False), inside


# ================================================================================================
# PSR12: "After a claim, strike, block or match on a warm-up of source video v, no other moment of v goes out as a
# warm-up on any account: waiting clips of v are not handed over and not posted, and no item of v is rendered. It holds
# from the same transaction as the stop, over restarts and after `allow`. Warm-ups of other videos on other accounts go
# on. Paid clips are not touched by this rule."
# ================================================================================================
B = "yt_clips3"
V, U = "claimedVid1", "otherVideo1"
FORMS = ["https://www.youtube.com/watch?v={}", "https://youtu.be/{}", "https://www.youtube.com/shorts/{}",
         "https://m.youtube.com/watch?v={}&t=100s", "https://youtube.com/watch?feature=share&v={}"]
CLAIMS = {"claim": "Copyright claim found", "strike": "Copyright strike received",
          "block": "Copyright: video blocked in 12 countries", "match": "Copyright match found"}
HOW = ["refused", "published", "blocked later"]


def two_accounts(*more):
    return [account(A, active_hours=ALL_DAY), account(C, active_hours=ALL_DAY), *more]


def claimed_world(bot, verdict: str, how: str, forms=(0, 1, 2)) -> dict:
    """A has a warm-up of V at the front, C has another moment of V before a moment of another video, and the list has a
    third moment of V. Returns the clip ids."""
    text = CLAIMS[verdict]
    if how == "blocked later":
        bot.youtube = Site()
        studio(bot)
    else:
        studio(bot, status=text) if how == "refused" else studio(bot, notes=[text])
    ids = {"first": bot.add_warmup(A, url=FORMS[forms[0]].format(V), moment=(100, 130)),
           "same": bot.add_warmup(C, url=FORMS[forms[1]].format(V), moment=(200, 230)),
           "other": bot.add_warmup(C, url=video_url(U), moment=(100, 130))}
    bot.list_item(accounts=(C,), url=FORMS[forms[2]].format(V), moment=(300, 330))
    bot.go(day(1), "19:00")
    return ids


def post_the_claimed_one(bot, ids: dict, how: str) -> None:
    from autoclip import warmup

    bot.tick(account_id=A)
    assert ids["first"] in bot.reached, "setup: the first warm-up was never tried"
    if how == "blocked later":
        bot.youtube.state["studio00001"] = "blocked"
        bot.clock.advance(timedelta(hours=2))
        warmup.check_blocks(bot.conn, bot.cfg, bot.now)
    assert warmup.stopped(bot.conn, A), "setup: the verdict did not stop the account"


def days_go_by(bot, days: int = 2) -> list[str]:
    """Clean uploads from now on. Returns the clips that reached the Publish click."""
    clicked = studio(bot)
    bot.play(bot.when(day(1 + days), "20:00"), step=30)
    return clicked


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("verdict", CLAIMS)
def test_psr12_no_other_moment_goes_out_on_another_account(tmp_path, verdict, how):
    if how == "blocked later" and verdict not in ("claim", "block"):
        pytest.skip("the logged-out look cannot tell these apart")
    with world(tmp_path, two_accounts(), real_post=True) as bot:
        ids = claimed_world(bot, verdict, how)
        post_the_claimed_one(bot, ids, how)
        clicked = days_go_by(bot)
        assert ids["same"] not in clicked, "another moment of the claimed video went out"
        assert ids["other"] in clicked, "a warm-up of another video did not go on"


@pytest.mark.parametrize("form", range(1, len(FORMS)))
def test_psr12_the_same_video_under_another_link(tmp_path, form):
    with world(tmp_path, two_accounts(), real_post=True) as bot:
        ids = claimed_world(bot, "claim", "refused", forms=(0, form, 0))
        post_the_claimed_one(bot, ids, "refused")
        clicked = days_go_by(bot)
        assert ids["same"] not in clicked and ids["other"] in clicked, (FORMS[form], clicked)


@pytest.mark.parametrize("how", HOW)
def test_psr12_holds_after_allow_and_a_restart(tmp_path, how):
    from autoclip import warmup

    with world(tmp_path, two_accounts(), real_post=True) as bot:
        ids = claimed_world(bot, "claim", how)
        mine = bot.add_warmup(A, url=video_url(V), moment=(500, 530))
        fresh_one = bot.add_warmup(A, url=video_url("thirdVideo1"), moment=(100, 130))
        post_the_claimed_one(bot, ids, how)
        warmup.allow(bot.conn, A)
        restart(bot)
        clicked = days_go_by(bot)
        assert mine not in clicked and ids["same"] not in clicked, ("after allow", clicked)
        assert fresh_one in clicked, "setup: after allow the account does post warm-ups again"


def test_psr12_waiting_clips_are_not_handed_over(tmp_path):
    with world(tmp_path, two_accounts(), real_post=True) as bot:
        studio(bot, status=CLAIMS["claim"])
        first = bot.add_warmup(A, url=video_url(V), moment=(100, 130))
        for video, moment in ((V, (200, 230)), (U, (100, 130))):
            bot.list_item(accounts=(A, C), url=video_url(video), moment=moment)
        same = bot.add_warmup(A, url=video_url(V), moment=(200, 230))
        other = bot.add_warmup(A, url=video_url(U), moment=(100, 130))
        bot.go(day(1), "19:00")
        post_the_claimed_one(bot, {"first": first}, "refused")
        clicked = days_go_by(bot)
        assert other in clicked, "setup: the stopped account's other clip was never handed over"
        assert same not in clicked


@pytest.mark.parametrize("allowed", [False, True], ids=["stopped", "after allow"])
def test_psr12_no_item_of_the_video_is_rendered(tmp_path, allowed):
    from autoclip import warmup
    from autoclip.sourceage import video_id

    with world(tmp_path, two_accounts(account(B, active_hours=ALL_DAY)), real_post=True) as bot:
        studio(bot, status=CLAIMS["claim"])
        first = bot.add_warmup(A, url=video_url(V), moment=(100, 130))
        for form, moment in ((0, (200, 230)), (1, (300, 330)), (2, (400, 430))):
            bot.list_item(accounts=(C, B, A), url=FORMS[form].format(V), moment=moment)
        bot.go(day(1), "19:00")
        picked = warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert picked is not None and video_id(picked[1].url) == V, "setup: the video's items are not renderable"
        post_the_claimed_one(bot, {"first": first}, "refused")
        if allowed:
            warmup.allow(bot.conn, A)
        picked = warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert picked is None, f"an item of the claimed video would be rendered: {picked[0].id} {picked[1].url}"
        bot.list_item(accounts=(C,), url=video_url(U), moment=(100, 130))
        picked = warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert picked is not None and video_id(picked[1].url) == U, ("other videos are no longer rendered", picked)


def test_psr12_paid_clips_of_the_video_are_not_touched(tmp_path):
    with world(tmp_path, [account(A, schedule_start=MIXED, active_hours=ALL_DAY),
                          account(C, schedule_start=MIXED, active_hours=ALL_DAY)], real_post=True) as bot:
        studio(bot, status=CLAIMS["claim"])
        first = bot.add_warmup(A, url=video_url(V), moment=(100, 130))
        bot.go(day(1), "09:00")
        post_the_claimed_one(bot, {"first": first}, "refused")
        clicked = studio(bot)
        bot.campaign("c1")
        paid = [bot.add_paid("c1", url=video_url(V), moment=(0, 30)), bot.add_paid("c1", url=video_url(V), moment=(40, 70))]
        bot.play(bot.when(day(1), "20:00"), step=30)
        assert set(paid) <= set(clicked), ("paid clips of the video were held back", clicked)


@pytest.mark.parametrize("how", ["refused", "published"])
def test_psr12_holds_from_the_same_transaction_as_the_stop(tmp_path, how):
    """Die at every database step of the pass that learns of the claim. Once the stop is stored, V is used up."""
    from autoclip import warmup
    from autoclip.sourceage import video_id

    def one(folder: Path, k):
        with world(folder, two_accounts(), real_post=True) as bot:
            ids = claimed_world(bot, "claim", how)
            steps = dies(bot, lambda: bot.tick(account_id=A), k)
            if not warmup.stopped(bot.conn, A):  # what the restarted loop does before it posts anything
                bot.loop.recover_orphaned_posting_clips(bot.conn, bot.cfg, bot.now)
                bot.loop.recheck_stage(bot.conn, bot.cfg, bot.now)
                warmup.check_blocks(bot.conn, bot.cfg, bot.now)
            if not warmup.stopped(bot.conn, A):
                return steps, False, None
            picked = warmup.pick_job(bot.conn, bot.cfg, bot.now)
            clicked = studio(bot)
            for hhmm in ("19:30", "23:00"):
                bot.go(day(1), hhmm)
                bot.tick(account_id=C)
            bot.go(day(2), "12:00")
            bot.tick(account_id=C)
            wrong = []
            if ids["same"] in clicked:
                wrong.append("posted")
            if picked is not None and video_id(picked[1].url) == V:
                wrong.append("rendered")
            if ids["other"] not in clicked:
                wrong.append("other video held")
            return steps, True, wrong

    total = one(tmp_path / "whole", 10**9)[0]
    bad, checked = {}, 0
    for k in range(total + 1):
        _steps, stopped, wrong = one(tmp_path / f"at{k}", k)
        checked += stopped
        if wrong:
            bad[k] = wrong
    assert checked, "setup: no step left the account stopped"
    assert not bad, f"stopped, but the video was not used up, after dying at these of {total} steps: {bad}"


@seed(SEED)
@hyp(50)
@given(verdict=st.sampled_from(list(CLAIMS)), how=st.sampled_from(["refused", "published"]),
       forms=st.tuples(*[st.integers(0, len(FORMS) - 1)] * 3), restarts=st.booleans(), allow=st.booleans())
def test_psr12_property(verdict, how, forms, restarts, allow):
    from autoclip import warmup
    from autoclip.sourceage import video_id

    with fresh(two_accounts(), real_post=True) as bot:
        ids = claimed_world(bot, verdict, how, forms)
        post_the_claimed_one(bot, ids, how)
        if allow:
            warmup.allow(bot.conn, A)
        if restarts:
            restart(bot)
        picked = warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert picked is None or video_id(picked[1].url) != V, ("rendered", picked[1].url)
        clicked = days_go_by(bot, days=1)
        assert ids["same"] not in clicked, ("posted", verdict, how, forms, allow, clicked)
        assert ids["other"] in clicked, ("another video was held back", clicked)


# ================================================================================================
# PSR13: "When a warm-up may not start only because a paid post is in its submission window (PSR2), the account's open
# paid slot may be used at once by an eligible paid clip, under PS6 and all limits. With no open paid slot or no
# eligible paid clip the account waits, and the reason names the submission window."
# ================================================================================================
def in_window(bot, *, age: timedelta = 10 * MIN, clip: str | None = "ready", gap: float = 0.0,
              window: bool = True, at: str = "20:30") -> tuple[str, str | None]:
    """A warm-up ready on A, a paid clip for A (`clip`: ready, gated, done or None), and a paid post of the other
    account `age` ago with no submission (`window=False`: that post was never made). It is `at` on day 1, late enough
    that a post is due at once. Returns (warm-up id, paid clip id)."""
    bot.cfg.min_gap_between_posts_min = gap
    warm = bot.add_warmup(A)
    bot.campaign("c1")
    bot.go(day(1), at)
    if window:
        bot.already_posted(bot.add_paid("c1"), E3, bot.now - age)
    paid = None
    if clip:
        bot.campaign("c2")
        paid = bot.add_paid("c2")
        if clip != "ready":
            bot.db.set_campaign_status(bot.conn, "c2", clip)
    return warm, paid


def psr13_accounts(start: str = MIXED, **over):
    return [account(A, schedule_start=start, **over), account(E3, schedule_start=OLD)]


def warmup_would_go_out(start: str = MIXED, *, made: str | None = None, **setup) -> bool:
    """The control: the same moment without the submission window. True if the warm-up is published then."""
    with fresh(psr13_accounts(start), real_post=True) as bot:
        clicked = studio(bot)
        if made:
            bot.already_posted(bot.add_paid("c1") if made == "paid" else bot.add_warmup(), A, bot.when(day(1), "09:00"))
        warm, _paid = in_window(bot, clip=None, window=False, **setup)
        bot.tick(account_id=A)
        return clicked == [warm]


def names_the_window(bot) -> None:
    reason = bot.plan(A)["reason"]
    assert "submission window" in reason.lower(), f"the reason does not name the submission window: {reason}"


@pytest.mark.parametrize("age", [241 * SEC, 10 * MIN, 1799 * SEC], ids=["241s", "10m", "29m59s"])
def test_psr13_the_open_paid_slot_is_used_at_once(tmp_path, age):
    with world(tmp_path, psr13_accounts(), real_post=True) as bot:
        clicked = studio(bot)
        warm, paid = in_window(bot, age=age)
        bot.tick(account_id=A)
        assert clicked == [paid], (clicked, bot.plan(A))


def test_psr13_the_warmup_follows_once_the_window_is_over(tmp_path):
    """The paid post starts 180 minutes of spacing (PS4), which is longer than the window. It is 20:00, so that the
    spacing ends well before the day does: what is promised within a day does not depend on the drawn minutes."""
    with world(tmp_path, psr13_accounts(active_hours=ALL_DAY), real_post=True) as bot:
        clicked = studio(bot)
        warm, paid = in_window(bot, at="20:00")
        bot.tick(account_id=A)
        assert clicked == [paid], bot.plan(A)
        bot.play(bot.when(day(1), "23:59"), step=5)
        assert clicked == [paid, warm], (clicked, bot.plan(A))


@pytest.mark.parametrize("clip", [None, "gated", "done"], ids=["no paid clip", "gated campaign", "ended campaign"])
def test_psr13_without_an_eligible_paid_clip_the_account_waits(tmp_path, clip):
    assert warmup_would_go_out(), "setup: without the window the warm-up would not go out either"
    with world(tmp_path, psr13_accounts(), real_post=True) as bot:
        clicked = studio(bot)
        in_window(bot, clip=clip)
        bot.tick(account_id=A)
        assert clicked == []
        names_the_window(bot)


@pytest.mark.parametrize("case", ["warm-up phase", "paid already made today"])
def test_psr13_without_an_open_paid_slot_the_account_waits(tmp_path, case):
    start = day(1).isoformat() if case == "warm-up phase" else MIXED
    assert warmup_would_go_out(start, made="paid" if case != "warm-up phase" else None), "setup: the warm-up is not due"
    with world(tmp_path, psr13_accounts(start), real_post=True) as bot:
        clicked = studio(bot)
        if case == "paid already made today":
            bot.already_posted(bot.add_paid("c1"), A, bot.when(day(1), "09:00"))
        in_window(bot)
        bot.tick(account_id=A)
        assert clicked == []
        names_the_window(bot)


@pytest.mark.parametrize("made", ["paid", "warmup"])
def test_psr13_half_volume_with_the_days_post_made(tmp_path, made):
    with world(tmp_path, psr13_accounts(), real_post=True) as bot:
        clicked = studio(bot)
        bot.half_volume(A, bot.when(day(1), "08:00"))
        bot.already_posted(bot.add_paid("c1") if made == "paid" else bot.add_warmup(), A, bot.when(day(1), "09:00"))
        in_window(bot)
        bot.tick(account_id=A)
        assert clicked == [], "half volume allows one post a day"


def test_psr13_half_volume_with_nothing_made_gives_one_post(tmp_path):
    with world(tmp_path, psr13_accounts(active_hours=ALL_DAY), real_post=True) as bot:
        clicked = studio(bot)
        bot.half_volume(A, bot.when(day(1), "08:00"))
        warm, paid = in_window(bot, at="20:00")  # early enough that the spacing alone would still let a warm-up out
        bot.tick(account_id=A)
        assert clicked == [paid], bot.plan(A)
        bot.play(bot.when(day(1), "23:59"), step=15)
        assert clicked == [paid], "half volume allows one post a day"


@pytest.mark.parametrize("case", ["spacing", "daily cap", "outside active hours", "account stopped"])
def test_psr13_every_limit_still_applies(tmp_path, case):
    over = {"daily cap": {"daily_cap": 1, "caps": {"daily_cap": 1}},
            "outside active hours": {"active_hours": "09:00-18:00"}}.get(case, {})
    with world(tmp_path, psr13_accounts(**over), real_post=True) as bot:
        clicked = studio(bot)
        if case == "spacing":
            bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "20:00"))
        if case == "daily cap":
            bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "09:00"))
        in_window(bot, gap=120.0 if case == "spacing" else 0.0)
        if case == "account stopped":
            bot.stop(A, bot.when(day(1), "20:00"))
        bot.tick(account_id=A)
        assert clicked == [], (case, bot.plan(A))


@seed(SEED)
@hyp(80)
@given(phase=st.sampled_from(["warmup", "mixed"]), made=st.sampled_from([None, "warmup", "paid"]), half=st.booleans(),
       clip=st.sampled_from(["ready", "ready", "gated", "done", None]), age=st.integers(241, 1799))
def test_psr13_property(phase, made, half, clip, age):
    start = day(1).isoformat() if phase == "warmup" else MIXED
    with fresh(psr13_accounts(start), real_post=True) as bot:
        clicked = studio(bot)
        if half:
            bot.half_volume(A, bot.when(day(1), "08:00"))
        if made:
            bot.already_posted(bot.add_paid("c1") if made == "paid" else bot.add_warmup(), A, bot.when(day(1), "09:00"))
        warm, paid = in_window(bot, age=age * SEC, clip=clip)
        bot.tick(account_id=A)
        limit_reached = half and made is not None
        paid_open = phase == "mixed" and made != "paid" and not limit_reached
        expected = [paid] if paid_open and clip == "ready" else []
        assert clicked == expected, (phase, made, half, clip, age, bot.plan(A))
        if not expected and not limit_reached and warmup_would_go_out(start, made=made):
            names_the_window(bot)


# ================================================================================================
# PSR4, more words: ""Has not yet been completed", "is not yet complete", "is still not complete", "isn't finished yet"
# and "incomplete" about a check all mean that it is still running: the clip waits, it is not refused."
# ================================================================================================
NOT_OVER = ["has not yet been completed", "is not yet complete", "is still not complete", "isn't finished yet",
            "isn\u2019t finished yet", "incomplete"]
CHECKS = ["Ad suitability check", "Community guidelines check", "Monetization check"]
DONE = "Copyright check complete. No issues found."


def still(check: str, words: str) -> str:
    return f"{check} is incomplete" if words == "incomplete" else f"{check} {words}"


def check_wait(text: str, tmp: Path) -> tuple[list[str], str, bool]:
    """(videos published by a pass that reads `text`, the clip's status after it, warm-ups stopped). The next day the
    check is over: a clip that only waited is published then, else the status says that it never was."""
    from autoclip import warmup

    with world(tmp, [account(active_hours=ALL_DAY)], real_post=True) as bot:
        clicked = studio(bot, status=text)
        cid = bot.add_warmup()
        bot.go(day(1), "09:00")
        bot.tick()
        assert cid in bot.reached, "setup: the upload was never opened"
        first = list(clicked)
        status = bot.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]
        stopped = bool(warmup.stopped(bot.conn, A))
        later = studio(bot)
        bot.go(day(2), "09:00")
        bot.play(bot.when(day(2), "20:00"), step=60)
        return first, status if later == [cid] else f"{status}, never published later", stopped


@pytest.mark.parametrize("words", NOT_OVER)
def test_psr4_more_words_the_wait_goes_on(words):
    running = f"{DONE} {still('Ad suitability check', words)}."
    published, slept = wait_on([running, running, CLEAN])
    assert published and slept >= 2, (running, published, slept)


@pytest.mark.parametrize("words", NOT_OVER)
def test_psr4_more_words_the_clip_waits_and_is_not_refused(tmp_path, words):
    text = f"{DONE} {still('Ad suitability check', words)}."
    assert check_wait(text, tmp_path) == ([], "ready", False), text


@pytest.mark.parametrize("words", NOT_OVER)
def test_psr4_more_words_at_the_end_of_a_long_text(tmp_path, words):
    text = f"{PAD}\n{DONE}\n{still('Ad suitability check', words)}."
    assert check_wait(text, tmp_path) == ([], "ready", False), text


@pytest.mark.parametrize("words", NOT_OVER)
def test_psr4_more_words_a_death_during_the_wait_refuses_nothing(tmp_path, words):
    """The bot dies while it waits. After the restart the clip is still waiting and goes out once the check is over."""
    from autoclip import warmup
    from autoclip.post import youtube

    text = f"{DONE} {still('Ad suitability check', words)}."
    with world(tmp_path, [account(active_hours=ALL_DAY)], real_post=True) as bot:
        clicked = studio(bot, status=text)
        real, sleeps = youtube.wait_clean_checks, []

        def killed_while_waiting(page, evidence_dir, **kw):
            def sleep(_s=0):
                sleeps.append(1)
                if len(sleeps) >= 3:
                    raise Killed()

            return real(page, evidence_dir, **{**kw, "sleep": sleep})

        bot.mp.setattr(youtube, "wait_clean_checks", killed_while_waiting)
        cid = bot.add_warmup()
        bot.go(day(1), "09:00")
        try:
            bot.tick()
        except Killed:
            pass
        assert len(sleeps) == 3 and clicked == [], ("it did not wait for the check", text, len(sleeps), clicked)
        bot.mp.setattr(youtube, "wait_clean_checks", real)
        restart(bot)
        later = studio(bot)
        bot.go(day(2), "09:00")
        for _ in range(12):
            pass_once(bot)
            bot.clock.advance(timedelta(minutes=55))
        assert later == [cid] and not warmup.stopped(bot.conn, A), (later, bot.plan(A))


@pytest.mark.parametrize("text", ["Checks complete. No issues found. Your profile is incomplete.",
                                  "Checks complete. No issues found. Your channel setup isn't finished yet."])
def test_psr4_words_about_something_else_are_no_running_check(text):
    assert wait_on([text])[1] == 0, text


@seed(SEED)
@hyp(200)
@given(words=st.sampled_from(NOT_OVER), check=st.sampled_from(CHECKS), first=st.booleans(),
       glue=st.sampled_from([". ", "\n", ".\n", " | "]), upper=st.booleans(), waits=st.integers(1, 4))
def test_psr4_property_more_words(words, check, first, glue, upper, waits):
    part = still(check, words)
    part = part.upper() if upper else part
    done = DONE.rstrip(".")
    text = glue.join([part, done] if first else [done, part]) + "."
    published, slept = wait_on([text] * waits + [CLEAN])
    assert published and slept >= waits, (text, published, slept)
    assert wait_on([text])[0] is False, ("published while a check is not over", text)


# ================================================================================================
# Cases the mutation run showed to be missing, each written from the rule.
# ================================================================================================
# PSR11: "Not, can't, cannot, couldn't, unable, without, no and never deny only what stands in the same clause"
DENYING = ["A copyright claim was not found", "A copyright claim can't be found", "A copyright claim cannot be found",
           "A copyright claim couldn't be found", "We are unable to say that a copyright claim was found",
           "Published without a copyright claim being found", "No copyright claim was found",
           "A copyright claim was never found",
           # the denial stands with the claim, the other clause speaks of something else
           "Your video has not got a copyright claim, and a playlist was added.",
           "Published without a copyright claim - ads were added."]
# a denial that stands after the statement, about something else, takes nothing away
DENIED_LATER = ["A copyright claim was found that you cannot dispute",
                "Copyright claim detected on a video that is not monetized"]


@pytest.mark.parametrize("text", DENYING)
def test_psr11_every_denial_word_denies_its_own_clause(text):
    assert judged(text) == (False, False), text


@pytest.mark.parametrize("text", DENIED_LATER)
def test_psr11_a_denial_after_the_statement_takes_nothing_away(text):
    assert judged(text) == (True, False), text


# PSR10: "Let T be the status text as Studio shows it, with its line breaks". "Joining lines [...] never changes either
# answer". A line that ends in the middle of a sentence goes on in the next one.
@pytest.mark.parametrize("text", ["There is no\nCopyright claim found on your video.",
                                  "This video cannot be\nBlocked for copyright"])
def test_psr10_a_denial_goes_on_to_the_next_line(text):
    assert judged(text) == (False, False), text


@pytest.mark.parametrize("text, expected", [("Your video can't be monetized\nCopyright strike received", (True, True)),
                                            ("Penalties may apply\nCopyright claim found", (True, False)),
                                            ("Ad revenue is not available\nCopyright claim found", (True, False))])
def test_psr10_a_denial_or_condition_of_one_line_does_not_take_the_next(text, expected):
    assert judged(text) == expected, text
    assert react(text, "refused") == (True, expected[1]), text


@pytest.mark.parametrize("seen", ["Video can't be monetized", "Penalties may apply"])
def test_psr10_a_claim_shown_during_the_wait_refuses_at_once(seen):
    """The claim stands on a line of its own while another check still runs; the next reading no longer shows it."""
    first = f"Checking 50% ... 2 minutes left\n{seen}\nCopyright claim found"
    assert wait_on([first, CLEAN, CLEAN]) == (False, 0), first


# PSR10: "Joining lines, shortening, storing, or a restart at any moment never changes either answer". Neither text
# below reports a claim; joined into one line, or cut after 200 characters, it would look like one.
def cut_to_a_heading() -> str:
    start = ("Checks complete. " + "Video uploaded to your channel. " * 10)[:200 - len(". Copyright claim")]
    return start.rstrip().ljust(200 - len(". Copyright claim"), "x") + ". Copyright claim disputes are explained in Help."


NO_CLAIM_WHOLE = {"joined": "Checks complete\nAbout Copyright strikes\nAppeals and disputes", "cut": cut_to_a_heading()}


@pytest.mark.parametrize("text", NO_CLAIM_WHOLE.values(), ids=NO_CLAIM_WHOLE)
def test_psr10_shortening_and_storing_add_no_claim(text):
    assert judged(text) == (False, False), "setup: the whole text reports nothing"
    assert react(text, "refused") == (False, False), text


# PSR10 and PSR11 over an upgrade: the version before this one stored a held-back warm-up as one line of at most 200
# characters, without its verdict, and could die before acting on it. "storing, or a restart at any moment never changes
# either answer"; where the stored line no longer says, "it counts as a strike".
BEFORE_UPGRADE = {  # name: (text Studio showed, the words the old version put first)
    "strike cut off": (LONG_TEXTS["claim first, strike far down"][0], "not published, copyright:"),
    "all cut off": (LONG_STRIKE, "not published, copyright:"),
    "heading joined": ("Checks complete\nCopyright strike\nLearn more", "not published, Studio's checks are not clean:"),
}


@pytest.mark.parametrize("text, prefix", BEFORE_UPGRADE.values(), ids=BEFORE_UPGRADE)
def test_psr10_a_strike_stored_by_the_version_before_is_still_a_strike(tmp_path, text, prefix):
    from autoclip import warmup
    from autoclip.post import StepError, youtube

    with world(tmp_path, [account(schedule_start=MIXED, active_hours=ALL_DAY)], real_post=True) as bot:
        studio(bot, status=text)
        cid = bot.add_warmup()
        bot.go(day(1), "09:00")
        with pytest.MonkeyPatch.context() as old:  # the version before: it stores its line and dies before acting
            old.setattr(youtube, "_refusal", lambda _p, status: StepError(f"{prefix} {' '.join(status.split())[:200]}"))
            old.setattr(warmup, "after_failed", lambda *_a, **_k: True)
            bot.tick()
        assert prefix in stored(bot, cid) or prefix.lower() in stored(bot, cid), "setup: the old line was not stored"
        assert not warmup.stopped(bot.conn, A), "setup: the old version did not act"
        restart(bot)
        for _ in range(3):
            pass_once(bot)
            bot.clock.advance(timedelta(minutes=40))
        assert warmup.stopped(bot.conn, A), "the stored verdict was not acted on"
        clicked = studio(bot)
        paid = bot.add_paid("c1")
        bot.play(bot.now + timedelta(hours=9), step=30)
        assert paid not in clicked, "a strike was taken for a claim: paid posts went on"


# PSR12 over an upgrade: the version before kept no list of used-up videos, only the stored posts and block records.
@pytest.mark.parametrize("how", HOW)
def test_psr12_a_claim_stored_by_the_version_before_still_uses_up_the_video(tmp_path, how):
    with world(tmp_path, two_accounts(), real_post=True) as bot:
        ids = claimed_world(bot, "claim", how)
        post_the_claimed_one(bot, ids, how)
        bot.conn.execute("DELETE FROM kv WHERE key LIKE 'warmup:claimed:%'")  # that version wrote no such mark
        bot.conn.commit()
        restart(bot)
        clicked = days_go_by(bot)
        assert ids["same"] not in clicked, "another moment of the claimed video went out"
        assert ids["other"] in clicked, "setup: warm-ups of other videos go on"


# PSR4, more words: ""incomplete" about a check [means] that it is still running: the clip waits, it is not refused."
ABOUT_A_CHECK = ["Copyright check of your video is incomplete", "Check of the video: incomplete",
                 "Check for this video is incomplete", "Copyright check on your video is unfinished",
                 "Check of ad suitability is incomplete", "The check for community guidelines is incomplete"]


@pytest.mark.parametrize("words", ABOUT_A_CHECK)
def test_psr4_more_words_incomplete_said_about_a_check(tmp_path, words):
    text = f"{DONE} {words}."
    assert check_wait(text, tmp_path) == ([], "ready", False), text


# PSR11 lists: "A denial covers the whole list it stands before: nouns joined by commas, "or", "nor" or "and" up to the
# shared verb are one clause." "The list ends where a part has its own subject and verb" and "When it is unclear, it
# counts as a strike."
NOTHING, A_STRIKE, ONLY_A_CLAIM = (False, False), (True, True), (True, False)
DONE_HEAD, CLAIM_HEAD = "Copyright check complete. ", "Copyright claim found. "
WHOLE_LISTS = [
    "Your video has not had any claims and copyright strikes applied",
    "We have not seen any penalties and strikes issued",
    "No penalty, block or strike was applied",
    "No claim, strike or warning was issued",
    "No penalty or warning was applied to claim or strike",
    "Published without penalties, strikes or restrictions being applied",
    "No penalties, strikes and restrictions have been applied",
    "No claims and strikes have been applied",
    "No claims or strikes on your content were found",
    "No claims or blocks, penalties or strikes were applied",
]
ENDED_LISTS = [  # a part with its own subject and verb, or no plain list: it counts
    "No issues, copyright strikes received",
    "No changes, copyright strikes received",
    "No appeals, the strikes were applied",
    "No changes and your strikes were applied",
    "No appeals, claim or strike received",
    "No appeal was, copyright strikes were applied",
    "No appeal exists, copyright strikes were applied",
    "No review helps, copyright strikes were issued",
]
A_CLAIM_AND_A_LIST = ["No claims or blocks, penalties or strikes were applied",
                      "No penalties or restrictions, claims or strikes were found"]


@pytest.mark.parametrize("text", WHOLE_LISTS)
def test_psr11_one_denial_covers_the_whole_list(text):
    assert judged(DONE_HEAD + text) == NOTHING, text


@pytest.mark.parametrize("text", ENDED_LISTS)
def test_psr11_a_part_with_its_own_subject_and_verb_is_not_in_the_list(text):
    assert judged(DONE_HEAD + text) == A_STRIKE, text


@pytest.mark.parametrize("text", A_CLAIM_AND_A_LIST)
def test_psr11_a_denied_list_adds_no_strike_to_a_claim(text):
    assert judged(CLAIM_HEAD + text) == ONLY_A_CLAIM, text
