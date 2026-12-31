"""Posting schedule review tests: rules PSR1 to PSR9 (docs/INVARIANTS.md, "Sharper wording after the review of 6ca2880").

Written from the rules, the existing test kits and the names, arguments and docstrings of the functions called. No
expected value comes from a function body under autoclip/src. Only the outside world is faked: the upload, YouTube,
the video host, the marketplace page and the clock. No test reaches the network, a browser or a real account.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, Phase, given, seed, settings, strategies as st

from schedulekit import A, CREATIVE_COMMONS, account, day, video_url, world
from test_posting_schedule_ps4_ps9 import StudioPage
from test_posting_schedule_recovery import Maker, Site, _patch_everywhere, dies, pass_once, restart

SEED = 20261223
UTC = timezone.utc
C = "yt_clips5"
E3 = "yt_paid1"
ALL_DAY = "00:00-23:59"
OLD = day(-10).isoformat()  # a schedule start long ago: the account is in the paid phase
MIN, SEC = timedelta(minutes=1), timedelta(seconds=1)
NOTICES = {"claim": "Copyright claim found", "block": "Copyright: video blocked in 12 countries",
           "strike": "Copyright strike received"}


def hyp(n: int):
    return settings(max_examples=n, deadline=None, database=None, phases=[Phase.explicit, Phase.generate],
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture,
                                           HealthCheck.filter_too_much])


@contextmanager
def fresh(accounts=None, **k):
    """A world in a folder of its own, for generated inputs."""
    with tempfile.TemporaryDirectory() as tmp, world(Path(tmp), accounts, **k) as bot:
        yield bot


def acct_of(bot, account_id: str = A):
    return next(a for a in bot.cfg.accounts if a.id == account_id)


def studio(bot, *, notes=(), during=None, status="Checks complete. No issues found."):
    """With `real_post=True`: replace only the Studio upload. Returns the list of videos that reached the Publish click;
    `bot.reached` lists those whose upload was opened. `during(bot)` runs while the upload is open, before the click.
    The upload runs on a thread of its own, so the hook gets a database connection of its own."""
    from autoclip.post import youtube

    clicked: list[str] = []
    bot.reached = []

    def upload_short(_ctx, _page, *, video, mark_unknown, clean_checks_only=False, **_k):
        bot.reached.append(Path(video).stem)
        if clean_checks_only:
            ticks = iter(range(0, 10**6, 30))
            youtube.wait_clean_checks(StudioPage(status), None, limit_seconds=600, clock=lambda: next(ticks),
                                      sleep=lambda _s: None)
        if during is not None:
            shared, bot.conn = bot.conn, bot.db.connect(bot.cfg)
            try:
                during(bot)
            finally:
                bot.conn.close()
                bot.conn = shared
        mark_unknown()  # raising here means Publish is never clicked
        clicked.append(Path(video).stem)
        vid = f"studio{len(clicked):05d}"
        return youtube.Outcome(post_url=f"https://www.youtube.com/shorts/{vid}", post_id=vid, notes=list(notes))

    bot.mp.setattr(youtube, "upload_short", upload_short)
    bot.mp.setattr(youtube, "check_short", lambda *_a, **_k: True)
    return clicked


def stored(bot, clip_id: str) -> str:
    """What the post's row says, lower case."""
    row = bot.conn.execute("SELECT error FROM posts WHERE clip_id=?", (clip_id,)).fetchone()
    return (row[0] or "").lower()


# ================================================================================================
# PSR1: "For every warm-up, every niche and every platform: the stored hashtags and the caption that is posted hold
# neither #gameplay nor #esports, in any upper or lower case. Tags come from more than one place; the rule is about
# the result. Paid clips keep the tags they get today."
# ================================================================================================
BANNED = ("#gameplay", "#esports")
NICHES = ["gaming", "gaming and esports", "podcasts", "music", "sports", "business", ""]
PLATFORMS = ["youtube", "instagram", "tiktok"]


def holds_banned(*texts) -> bool:
    return any(tag in str(t).lower() for t in texts for tag in BANNED)


def warmup_caption(bot, stored_tags, platform: str, niche: str, caption_text: str | None = None):
    """(caption, hashtags) of the one caption path, for a warm-up whose stored clip holds these tags."""
    from autoclip import db, loop, warmup

    cid = bot.add_warmup(A)
    data = json.loads(bot.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
    data["hashtags"] = list(stored_tags)
    if caption_text is not None:
        data["caption_text"] = caption_text
    bot.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(data), cid))
    bot.conn.commit()
    camp = warmup.campaign_for(bot.conn, cid, acct_of(bot))
    caption, hashtags, _title = loop.build_caption(db.get_clip(bot.conn, cid), camp, platform, niche=niche)
    return caption, hashtags


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("niche", NICHES)
def test_psr1_posted_warmup_caption(tmp_path, niche, platform):
    """Every niche, every platform: nothing banned in the posted caption, whether the tags come from the niche's own
    list (none stored) or from the stored clip in any case."""
    with world(tmp_path, [account(niche=niche or "gaming")]) as bot:
        for tags in ([], ["#GamePlay", "#ESPORTS", "#gaming", "#clips"]):
            caption, hashtags = warmup_caption(bot, tags, platform, niche)
            assert not holds_banned(caption, hashtags), (tags, hashtags, caption)


@pytest.mark.parametrize("niche", ["gaming", "gaming and esports", "podcasts"])
def test_psr1_made_and_posted_warmup(tmp_path, niche):
    """The real lane makes the clip, the real loop posts it: the stored hashtags and what was uploaded."""
    from autoclip import db

    with world(tmp_path, [account(niche=niche)]) as bot:
        maker = Maker(bot)
        bot.list_item(url=video_url("psr1made"), title="The clutch nobody in the arena expected")
        bot.go(day(1), "08:00")
        assert maker.keep_trying(hours=2) >= 1, "setup: no warm-up was made"
        for (cid,) in bot.conn.execute("SELECT clip_id FROM warmups").fetchall():
            tags = db.get_clip(bot.conn, cid).hashtags
            assert not holds_banned(tags), f"stored hashtags of the warm-up: {tags}"
        bot.go(day(1), "09:00")
        bot.play(bot.when(day(1), "21:00"), step=15)
        assert bot.upload.calls, "setup: nothing was posted"
        for call in bot.upload.calls:
            assert not holds_banned(call["caption"], call["hashtags"]), (call["hashtags"], call["caption"])


def test_psr1_paid_clip_keeps_both_tags(tmp_path):
    from autoclip import db, loop

    with world(tmp_path, [account(niche="gaming", schedule_start=OLD)]) as bot:
        bot.campaign("cr-g", title="Gaming clipping", required_tags=["#gameplay", "#esports"])
        cid = bot.add_paid("cr-g")
        for platform in ("youtube", "instagram"):
            caption, hashtags, _ = loop.build_caption(db.get_clip(bot.conn, cid), db.get_campaign(bot.conn, "cr-g"),
                                                      platform, niche="gaming")
            assert set(BANNED) <= {t.lower() for t in hashtags}, hashtags
            assert all(t in caption.lower() for t in BANNED), caption


@seed(SEED)
@hyp(80)
@given(niche=st.sampled_from(NICHES), platform=st.sampled_from(PLATFORMS),
       tags=st.lists(st.sampled_from(["#gameplay", "#Gameplay", "#GAMEPLAY", "#esports", "#eSports", "#ESPORTS",
                                      "#gaming", "#clips", "#podcast"]), max_size=6),
       text=st.sampled_from(["He did it", "He did it #gameplay", "He did it #ESports"]))
def test_psr1_property(niche, platform, tags, text):
    with fresh([account(niche=niche or "gaming")]) as bot:
        caption, hashtags = warmup_caption(bot, tags, platform, niche, text)
        assert not holds_banned(caption, hashtags), (tags, text, hashtags, caption)


def assert_clean_post(bot) -> dict:
    """The loop posts the waiting warm-up; what was uploaded holds neither tag."""
    bot.go(day(1), "19:00")
    before = len(bot.upload.calls)
    bot.tick()
    assert len(bot.upload.calls) == before + 1, f"setup: the warm-up was not posted: {bot.plan(A)}"
    call = bot.upload.calls[-1]
    assert not holds_banned(call["caption"], call["hashtags"]), (call["hashtags"], call["caption"])
    return call


def stored_tags(bot, clip_id: str) -> list[str]:
    from autoclip import db

    return db.get_clip(bot.conn, clip_id).hashtags


@pytest.mark.parametrize("channel", ["Daily #GamePlay", "Pro #eSports Moments", "#ESPORTS #gameplay"])
def test_psr1_tag_in_the_credit_of_the_source_video(tmp_path, channel):
    with world(tmp_path, [account(niche="gaming")]) as bot:
        cid = bot.add_warmup(url=video_url("psr1cred"), evidence=CREATIVE_COMMONS)
        (url,) = bot.conn.execute("SELECT source_url FROM warmups WHERE clip_id=?", (cid,)).fetchone()
        bot.channel_is(url, channel)
        call = assert_clean_post(bot)
        assert "credit:" in call["caption"].lower(), f"setup: no credit in the caption: {call['caption']}"


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("person", ["eSports", "GamePlay", "Game Play"])
def test_psr1_person_whose_name_is_a_banned_tag(tmp_path, person, platform):
    """The person's name is one of the places a warm-up's tags come from. Whether such a clip goes out at all is not
    said by the rule, so the caption path is asked, and whatever the loop does upload is looked at."""
    from autoclip import db, loop, warmup

    with world(tmp_path, [account(niche="gaming")]) as bot:
        cid = bot.add_warmup(person=person)
        camp = warmup.campaign_for(bot.conn, cid, acct_of(bot))
        caption, hashtags, _ = loop.build_caption(db.get_clip(bot.conn, cid), camp, platform, niche="gaming")
        assert not holds_banned(caption, hashtags), (hashtags, caption)
        bot.go(day(1), "19:00")
        bot.tick()
        for call in bot.upload.calls:
            assert not holds_banned(call["caption"], call["hashtags"]), (call["hashtags"], call["caption"])


def test_psr1_tag_in_the_reviewers_title(tmp_path):
    with world(tmp_path, [account(niche="gaming")]) as bot:
        maker = Maker(bot)
        bot.list_item(url=video_url("psr1titl"), title="Nobody saw this #GamePlay #eSports trick coming")
        bot.go(day(1), "08:00")
        assert maker.keep_trying(hours=2) >= 1, "setup: no warm-up was made"
        assert_clean_post(bot)


def test_psr1_warmup_stored_with_the_tags_is_stored_clean_once_posted(tmp_path):
    """A warm-up rendered before the rule: after it went out, neither the upload nor its stored hashtags hold a tag."""
    with world(tmp_path, [account(niche="gaming")]) as bot:
        cid = bot.add_warmup()
        data = json.loads(bot.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
        data["hashtags"] = ["#GamePlay", "#ESPORTS", "#gaming"]
        bot.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(data), cid))
        bot.conn.commit()
        assert_clean_post(bot)
        assert not holds_banned(stored_tags(bot, cid)), stored_tags(bot, cid)


def test_psr1_clip_saved_before_the_rule_is_clean_when_it_becomes_a_warmup(tmp_path):
    """The lane died after the clip was saved, the clip carries the tags: the warm-up made from it holds neither."""
    def lane(bot):
        maker = Maker(bot)
        bot.list_item(url=video_url("psr1save"), title="The clutch nobody in the arena expected")
        bot.go(day(1), "08:00")
        return maker

    def clips(bot):
        return [r[0] for r in bot.conn.execute("SELECT id FROM clips WHERE status='ready'").fetchall()]

    with world(tmp_path / "whole", [account(niche="gaming")]) as bot:
        maker = lane(bot)
        total = dies(bot, maker.once, None)
        assert bot.conn.execute("SELECT COUNT(*) FROM warmups").fetchone()[0] == 1, "setup: no warm-up was made"
    low, high = 0, total  # the first death that leaves the clip saved
    while high - low > 1:
        mid = (low + high) // 2
        with world(tmp_path / f"at{mid}", [account(niche="gaming")]) as bot:
            dies(bot, lane(bot).once, mid)
            low, high = (low, mid) if clips(bot) else (mid, high)
    with world(tmp_path / "died", [account(niche="gaming")]) as bot:
        maker = lane(bot)
        dies(bot, maker.once, high)
        (cid,) = clips(bot)
        assert bot.conn.execute("SELECT COUNT(*) FROM warmups").fetchone()[0] == 0, "setup: already a warm-up"
        data = json.loads(bot.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
        data["hashtags"] = ["#GamePlay", "#esports", "#gaming"]
        bot.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(data), cid))
        bot.conn.commit()
        assert maker.keep_trying(hours=12) >= 1, "setup: the saved clip never became a warm-up"
        assert not holds_banned(stored_tags(bot, cid)), stored_tags(bot, cid)


# ================================================================================================
# PSR2: "Let p be a paid post with status published or unknown, posted less than 30 minutes ago, with no submission,
# on a source that takes submissions with a time window. No warm-up starts while such a p exists, whatever the status
# of its campaign (active, gated, done). The other exceptions of today (inactive account, a submission the rules gate
# refused) stay."
# ================================================================================================
CAMPAIGN_STATUSES = ["open", "picked", "joined", "gated", "done"]


def paid_and_warmup(bot, *, age: timedelta, source="contentrewards", camp_status="picked", post_status="published",
                    ends_at=None) -> int:
    """A warm-up ready on A, and a paid post made `age` ago by the other account. Returns the paid post's row id.
    The campaign's status is set in its own column: that is what the bot reads."""
    over = {"source": source} | ({"ends_at": ends_at} if ends_at else {})
    bot.campaign("c1", **over)
    bot.db.set_campaign_status(bot.conn, "c1", camp_status)
    assert bot.db.get_campaign(bot.conn, "c1").status == camp_status, "setup: the status did not stick"
    bot.cfg.min_gap_between_posts_min = 0.0  # the machine-wide pause between posts is not under test
    bot.add_warmup(A)
    bot.go(day(1), "19:00")
    return bot.already_posted(bot.add_paid("c1"), E3, bot.now - age, status=post_status)


def psr2_accounts(active=True):
    return [account(A), account(E3, schedule_start=OLD, active=active)]


# After any post that went out the pacing adds 15 to 240 s of random slack before the next post of any account, also
# with the machine-wide pause set to 0. A paid post younger than this holds a warm-up back for that reason alone, and
# the reason text then names the spacing: at such ages nothing can be seen about the submission window.
SLACK_S = 240


def age_and_status(statuses):
    """A post status with an age in seconds. A post that went out is drawn older than the slack; one that did not go
    out adds no spacing and may be any age. The 1800 s edge is drawn exactly, from both sides."""
    def ages(status):
        low = 0 if status == "failed_safe" else SLACK_S + 1
        edges = [low, 1799, 1800, 1801]
        return st.tuples(st.one_of(st.sampled_from(edges), st.integers(low, 3600)), st.just(status))
    return st.sampled_from(statuses).flatmap(ages)


def warmup_may_start(bot) -> bool:
    """The plan and the loop itself must agree: plan says would_post exactly when a tick uploads the warm-up."""
    planned = bot.plan(A)["action"] == "would_post"
    before = len(bot.upload.calls)
    bot.tick(account_id=A)
    went = len(bot.upload.calls) > before
    assert planned == went, f"the plan says {bot.plan(A)} but the loop {'posted' if went else 'did not post'}"
    return went


def assert_held_by_the_window(bot) -> None:
    """No warm-up starts, and the reason is the submission window, not spacing or anything else."""
    reason = bot.plan(A)["reason"]
    assert not warmup_may_start(bot), f"a warm-up started: {reason}"
    assert "submission window" in reason.lower(), f"held for another reason: {reason}"


@pytest.mark.parametrize("post_status", ["published", "unknown"])
@pytest.mark.parametrize("camp_status", CAMPAIGN_STATUSES)
def test_psr2_no_warmup_inside_the_window_whatever_the_campaign_status(tmp_path, camp_status, post_status):
    with world(tmp_path, psr2_accounts()) as bot:
        paid_and_warmup(bot, age=10 * MIN, camp_status=camp_status, post_status=post_status)
        assert_held_by_the_window(bot)


def test_psr2_a_campaign_that_has_ended_still_holds(tmp_path):
    with world(tmp_path, psr2_accounts()) as bot:
        paid_and_warmup(bot, age=10 * MIN, camp_status="done", ends_at="2026-12-22T10:00:00+00:00")
        assert_held_by_the_window(bot)


@pytest.mark.parametrize("camp_status", ["picked", "gated", "done"])
@pytest.mark.parametrize("age, starts", [(30 * MIN - SEC, False), (30 * MIN, True), (31 * MIN, True)],
                         ids=["29m59s", "30m00s", "31m"])
def test_psr2_edge_of_thirty_minutes(tmp_path, camp_status, age, starts):
    with world(tmp_path, psr2_accounts()) as bot:
        paid_and_warmup(bot, age=age, camp_status=camp_status)
        if starts:
            assert warmup_may_start(bot)
        else:
            assert_held_by_the_window(bot)


@pytest.mark.parametrize("case", ["inactive account", "safe failure", "no time window", "already submitted"])
def test_psr2_what_does_not_hold_warmups_back(tmp_path, case):
    with world(tmp_path, psr2_accounts(active=case != "inactive account")) as bot:
        pid = paid_and_warmup(bot, age=10 * MIN,
                              source="clipster" if case == "no time window" else "contentrewards",
                              post_status="failed_safe" if case == "safe failure" else "published")
        if case == "already submitted":
            bot.conn.execute("INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at) "
                             "VALUES ('s1', ?, 'c1', 'submitted', 'ref-1', ?)", (pid, bot.now.isoformat()))
            bot.conn.commit()
        assert warmup_may_start(bot)


@pytest.mark.parametrize("camp_status", ["picked", "gated", "done"])
def test_psr2_a_submission_the_rules_gate_refused_does_not_hold(tmp_path, marketplace_page, public, camp_status):
    """The refusal is made by the real submit on the fake marketplace page: the rules ask for 15 to 30 s, the clip
    is 45 s long."""
    from autoclip import submit

    marketplace_page("Before you submit\nRules:\n- Clip must be 15 to 30 seconds long.\nHold to confirm")
    public.result = True
    with world(tmp_path, psr2_accounts()) as bot:
        pid = paid_and_warmup(bot, age=10 * MIN, camp_status="picked")
        cid = bot.conn.execute("SELECT clip_id FROM posts WHERE id=?", (pid,)).fetchone()[0]
        data = json.loads(bot.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
        data["duration_s"] = 45.0
        bot.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(data), cid))
        bot.conn.execute("UPDATE posts SET post_url='https://www.youtube.com/shorts/rgate000001', "
                         "post_id='rgate000001' WHERE id=?", (pid,))
        bot.conn.commit()
        res = submit.submit(bot.conn, bot.cfg, pid, "c1")
        assert str(res.marketplace_ref or "").startswith("rules gate:"), f"setup: not a rules-gate refusal: {res}"
        bot.db.set_campaign_status(bot.conn, "c1", camp_status)
        assert warmup_may_start(bot)


def _set_vyro_mode_public(bot, mode: str) -> None:
    from unittest.mock import patch
    from autoclip import appbridge, approvals

    with patch.object(approvals, "desktop_mark", return_value=True):
        res = appbridge.dispatch(bot.cfg, ["review-mode-set", "--name", "vyro", "--mode", mode])
    assert res["ok"] is True, res


@seed(SEED)
@hyp(60)
@given(post=age_and_status(["published", "unknown", "failed_safe"]),
       camp_status=st.sampled_from(CAMPAIGN_STATUSES),
       source=st.sampled_from(["contentrewards", "vyro", "clipster"]), active=st.booleans())
def test_psr2_property(post, camp_status, source, active):
    age_s, post_status = post
    holds = active and source != "clipster" and post_status != "failed_safe" and age_s < 1800
    with fresh(psr2_accounts(active)) as bot:
        if source == "vyro":
            _set_vyro_mode_public(bot, "automatic")
        paid_and_warmup(bot, age=age_s * SEC, source=source, camp_status=camp_status, post_status=post_status)
        if holds:
            assert_held_by_the_window(bot)
        else:
            assert warmup_may_start(bot), bot.plan(A)["reason"]


def test_psr2_vyro_ask_first_does_not_hold_warmup(tmp_path):
    from autoclip import approval_policy

    with world(tmp_path, psr2_accounts()) as bot:
        assert approval_policy.mode(bot.conn, "vyro") == approval_policy.ASK
        paid_and_warmup(bot, age=10 * MIN, source="vyro", post_status="published")
        assert warmup_may_start(bot), bot.plan(A)["reason"]


# ================================================================================================
# PSR3: "A sentence under the copyright topic that states a claim, strike, block or match is a claim, also when words
# follow the statement [...] A word of doubt counts only before the end of the statement [...] The same holds for a
# strike. Text that is not understood is still unknown: not published, nothing stopped. No text that is clean today
# stops being clean, and no text that is not clean today becomes clean, except PSR4."
# ================================================================================================
CLAIMS = ["Copyright claim found", "Copyright claim detected", "Copyright-protected content found",
          "Copyright: Content ID claim found", "Copyright: video blocked in 12 countries", "Copyright: audio match found"]
STRIKES = ["Copyright strike received", "Copyright strike detected"]
TAILS = ["", ", learn more", ": video cannot be monetized", ", this does not affect your channel",
         ", learn what happens if you dispute it", " - no impact on your channel"]
NO_CLAIMS = ["If a copyright claim is found, you can edit your video.", "Learn what happens when a copyright claim is found.",
             "No copyright claim was found.", "If a copyright strike is received, your channel could lose features.",
             "Learn what happens when a copyright strike is issued.", "No copyright strike was found."]


def read(text: str) -> tuple:
    from autoclip.post import youtube

    return youtube.copyright_result(text), youtube.copyright_notice(text), youtube.copyright_strike(text)


@pytest.mark.parametrize("statement, strike",
                         [*((c, False) for c in CLAIMS), *((s, True) for s in STRIKES)])
@pytest.mark.parametrize("tail", TAILS)
def test_psr3_words_after_the_statement_change_nothing(statement, strike, tail):
    for text in (f"{statement}{tail}", f"Checks complete. {statement}{tail}."):
        assert read(text) == ("claim", True, strike), text


@pytest.mark.parametrize("text", NO_CLAIMS)
def test_psr3_doubt_before_the_end_of_the_statement_is_no_claim(text):
    result, notice, strike = read(text)
    assert (result != "claim", notice, strike) == (True, False, False), (text, result)


@pytest.mark.parametrize("text", ["Checks complete. No issues found.", "Checks complete.\nCopyright\nNo issues found",
                                  "Copyright: No issues found",
                                  "Checks complete. Copyright: No issues found. Community guidelines: No issues found."])
def test_psr3_clean_texts_stay_clean(text):
    assert read(text) == ("clean", False, False)


@pytest.mark.parametrize("text", ["If a copyright claim is found, you can trim the segment.",
                                  "Learn what happens when a copyright claim is found.",
                                  "Studio is reviewing your upload details."])
def test_psr3_text_not_understood_is_neither_published_nor_a_stop(tmp_path, text):
    from autoclip import warmup

    with world(tmp_path, real_post=True) as bot:
        clicked = studio(bot, status=text)
        bot.add_warmup()
        bot.go(day(1), "19:00")
        pass_once(bot)
        assert bot.reached, "setup: the upload was never opened"
        assert clicked == []
        assert not warmup.stopped(bot.conn, A)


@seed(SEED)
@hyp(150)
@given(statement=st.sampled_from(CLAIMS + STRIKES), tail=st.sampled_from(TAILS[1:]),
       doubt=st.sampled_from([None, "If a ", "Learn what happens when a ", "What happens if a "]),
       head=st.sampled_from(["", "Checks complete. "]))
def test_psr3_property(statement, tail, doubt, head):
    """A statement stays what it is with words behind it. The same words with a doubt in front state nothing."""
    strike = statement in STRIKES
    if doubt is None:
        assert read(f"{head}{statement}{tail}.") == ("claim", True, strike)
    else:
        phrase = "copyright strike is received" if strike else "copyright claim is found"
        result, notice, struck = read(f"{doubt}{phrase}{tail}.")
        assert (result != "claim", notice, struck) == (True, False, False)


# ================================================================================================
# PSR4: ""Copyright check complete" ends the wait exactly like "Checks complete": the wait ends as soon as the text
# says a check is complete and no check is still running, and it publishes only on a clean result."
# ================================================================================================
def wait_on(texts: list[str]) -> tuple[bool, int]:
    """(published, sleeps) of the real wait on a status line that shows the next text after every sleep."""
    from autoclip.post import youtube

    page, slept = StudioPage(texts[0]), []

    def sleep(_s=0):
        slept.append(1)
        page.status = texts[min(len(slept), len(texts) - 1)]

    ticks = iter(range(0, 10**6, 30))
    try:
        youtube.wait_clean_checks(page, None, limit_seconds=600, clock=lambda: next(ticks), sleep=sleep)
    except Exception:  # noqa: BLE001  however it says no
        return False, len(slept)
    return True, len(slept)


@pytest.mark.parametrize("text", ["Copyright check complete. No issues found.", "Copyright check complete\nNo issues found",
                                  "Copyright: No issues found. Copyright check complete.",
                                  "COPYRIGHT CHECK COMPLETE. NO ISSUES FOUND."])
def test_psr4_singular_clean_ends_the_wait_at_once(text):
    assert read(text) == ("clean", False, False)
    assert wait_on([text]) == (True, 0)


@pytest.mark.parametrize("rest", ["Copyright claim found.", "Copyright strike received.",
                                  "Studio needs extra review for this upload."])
def test_psr4_publishes_only_on_a_clean_result(rest):
    assert wait_on([f"Copyright check complete. {rest}"])[0] is False


def test_psr4_waits_while_a_check_is_still_running():
    running = ["Checking your video for copyright issues...", "Copyright check complete. Checking ad suitability...",
               "Checking copyright..."]
    assert wait_on([*running, "Copyright check complete. No issues found."]) == (True, 3)
    assert wait_on(["Copyright check complete. Checking copyright..."])[0] is False


@seed(SEED)
@hyp(100)
@given(rest=st.sampled_from(["", "No issues found.", "Copyright: No issues found.", "Copyright claim found.",
                             "Copyright claim found, learn more.", "Copyright strike received.",
                             "Checking ad suitability...", "Something Studio never showed before."]),
       before=st.booleans(), glue=st.sampled_from([". ", "\n", " "]), case=st.sampled_from([str, str.lower, str.upper]))
def test_psr4_property(rest, before, glue, case):
    """The singular and the plural header read, wait and publish alike."""
    def text(header: str) -> str:
        parts = [header, rest] if before else [rest, header]
        return case(glue.join(p for p in parts if p))

    one, many = text("Copyright check complete"), text("Checks complete")
    assert read(one) == read(many), (one, many)
    assert wait_on([one]) == wait_on([many]), (one, many)


# ================================================================================================
# PSR5: "For every published warm-up with a copyright notice: the notice is still in the stored post after the post
# is finished, whether or not the video was confirmed public or a Short, and after the later look that finds it
# public, until the claim was acted on. Restarting the loop at any moment in between gives the same stop as no
# restart. The note "not yet public" or "not a Short" may stand beside it."
# ================================================================================================
def ready_to_publish(bot, notice: str, *, public: bool, short: bool) -> str:
    """A warm-up ready to go; Studio will answer the Publish click with `notice`."""
    from autoclip.post import youtube

    bot.clicked = studio(bot, notes=[notice])
    bot.mp.setattr(youtube, "check_short", lambda *_a, **_k: short)
    bot.youtube = Site()
    if not public:
        bot.youtube.state["studio00001"] = "down"  # the logged-out look gets no answer
    cid = bot.add_warmup()
    bot.add_warmup()
    bot.go(day(1), "19:00")
    return cid


def published_with_notice(bot, notice: str, *, public: bool, short: bool) -> str:
    """The loop posts the warm-up through the real post()."""
    cid = ready_to_publish(bot, notice, public=public, short=short)
    bot.tick()
    assert bot.clicked == [cid], "setup: the warm-up was not published"
    return cid


def is_published(bot, cid: str) -> bool:
    row = bot.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()
    return row is not None and row[0] == "published"


def later_look(bot) -> None:
    """The video has become public, and the bot looks again, as it does hourly."""
    bot.youtube.state["studio00001"] = "public"
    bot.clock.advance(timedelta(hours=2))
    bot.loop.recheck_stage(bot.conn, bot.cfg, bot.now)
    bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now, unconfirmed_only=True)


def assert_kept_or_acted_on(bot, cid: str, notice: str, when: str) -> None:
    from autoclip.post import youtube

    text = stored(bot, cid)
    assert youtube.copyright_notice(text) or bot.warmup.stopped(bot.conn, A), f"{when}: notice gone, no stop: {text!r}"
    if "strike" in notice.lower() and youtube.copyright_notice(text):
        assert youtube.copyright_strike(text), f"{when}: the strike became a plain notice: {text!r}"


def assert_stopped_for_good(bot) -> None:
    bot.warmup.act_on_stored(bot.conn, bot.cfg, bot.now)
    assert bot.warmup.stopped(bot.conn, A), "the claim was never acted on"
    restart(bot)
    assert bot.warmup.stopped(bot.conn, A)
    bot.go(day(5), "19:00")
    assert bot.plan(A)["action"] == "skip", bot.plan(A)


@pytest.mark.parametrize("notice", NOTICES.values(), ids=NOTICES)
@pytest.mark.parametrize("public, short", [(True, True), (True, False), (False, True), (False, False)],
                         ids=["public short", "public not short", "not public short", "neither"])
def test_psr5_notice_is_kept_after_finishing_and_after_the_later_look(tmp_path, notice, public, short):
    from autoclip.post import youtube

    with world(tmp_path, real_post=True) as bot:
        cid = published_with_notice(bot, notice, public=public, short=short)
        assert_kept_or_acted_on(bot, cid, notice, "after the post was finished")
        if not bot.warmup.stopped(bot.conn, A):
            assert youtube.copyright_notice(stored(bot, cid))
        later_look(bot)
        assert_kept_or_acted_on(bot, cid, notice, "after the later look")
        assert_stopped_for_good(bot)


MOMENTS = ["after finishing", "after acting", "before the later look", "after the later look"]


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("public, short", [(False, False), (True, True)], ids=["not yet public", "public"])
def test_psr5_restart_at_each_moment(tmp_path, moment, public, short):
    with world(tmp_path, real_post=True) as bot:
        cid = published_with_notice(bot, NOTICES["claim"], public=public, short=short)
        if moment == "after finishing":
            restart(bot)
        if moment == "after acting":
            bot.warmup.act_on_stored(bot.conn, bot.cfg, bot.now)
            restart(bot)
        if moment == "before the later look":
            bot.clock.advance(timedelta(hours=1))
            restart(bot)
        later_look(bot)
        if moment == "after the later look":
            restart(bot)
        assert_kept_or_acted_on(bot, cid, NOTICES["claim"], moment)
        assert_stopped_for_good(bot)


@pytest.mark.parametrize("kind, public, short", [("claim", False, True), ("claim", True, False),
                                                 ("strike", False, False), ("claim", True, True)],
                         ids=["claim not yet public", "claim not a short", "strike neither", "claim public short"])
def test_psr5_process_dies_at_every_database_step_of_the_posting_pass(tmp_path, kind, public, short):
    """Wherever the pass that posts dies, once the stored post says published the stop comes as without the restart."""
    def one(folder: Path, left):
        with world(folder, real_post=True) as bot:
            cid = ready_to_publish(bot, NOTICES[kind], public=public, short=short)
            steps = dies(bot, bot.tick, left)
            published = is_published(bot, cid)
            if published:
                later_look(bot)
                bot.warmup.act_on_stored(bot.conn, bot.cfg, bot.now)
            return steps, published, bool(bot.warmup.stopped(bot.conn, A))

    total, published, stopped = one(tmp_path / "whole", None)
    assert published and stopped, "setup: without a restart the warm-up is published and stopped"
    lost, checked = [], 0
    for left in range(total):
        _steps, published, stopped = one(tmp_path / f"at{left}", left)
        checked += published
        if published and not stopped:
            lost.append(left)
    assert checked, "setup: no step left the post published"
    assert lost == [], f"published, the notice gone and no stop after dying at database steps {lost} of {total}"


def test_psr5_later_look_before_anything_has_acted_keeps_the_notice(tmp_path):
    """The pass dies after publishing, and the look that finds the video public is the next thing that happens."""
    def one(folder: Path, left):
        with world(folder, real_post=True) as bot:
            cid = ready_to_publish(bot, NOTICES["claim"], public=False, short=True)
            steps = dies(bot, bot.tick, left)
            unacted = is_published(bot, cid) and not bot.warmup.stopped(bot.conn, A)
            if unacted:
                bot.youtube.state["studio00001"] = "public"
                bot.clock.advance(timedelta(hours=2))
                bot.warmup.check_blocks(bot.conn, bot.cfg, bot.now, unconfirmed_only=True)
                assert_kept_or_acted_on(bot, cid, NOTICES["claim"], f"later look after dying at step {left}")
                assert_stopped_for_good(bot)
            return steps, unacted

    total, _ = one(tmp_path / "whole", None)
    seen = sum(one(tmp_path / f"at{left}", left)[1] for left in range(total))
    assert seen, "setup: no death left a published warm-up that nothing had acted on"


@seed(SEED)
@hyp(60)
@given(notice=st.sampled_from(sorted(NOTICES)), public=st.booleans(), short=st.booleans(),
       dies_at=st.one_of(st.none(), st.integers(60, 120)), restarts=st.lists(st.booleans(), min_size=2, max_size=2))
def test_psr5_property(notice, public, short, dies_at, restarts):
    """A process death in the posting pass (`dies_at`) and restarts around the later look change nothing."""
    with fresh(real_post=True) as bot:
        cid = ready_to_publish(bot, NOTICES[notice], public=public, short=short)
        dies(bot, bot.tick, dies_at)
        if not is_published(bot, cid):
            return  # the rule speaks of published warm-ups
        assert_kept_or_acted_on(bot, cid, NOTICES[notice], "finished")
        if restarts[0]:
            restart(bot)
        later_look(bot)
        if restarts[1]:
            restart(bot)
        assert_kept_or_acted_on(bot, cid, NOTICES[notice], "looked at again")
        assert_stopped_for_good(bot)


# ================================================================================================
# PSR3, added after the second review: "(a) applied, added and given are words of a statement like found, detected,
# received, identified and issued. (b) A strike is stated only when the word strike and such a verb belong together:
# the verb follows strike in the same sentence, or stands before it with no comma, colon, bracket or dash between
# them, and no word of doubt or denial [...] stands between the start of that clause and the later of the two; commas
# and brackets between strike and a later verb do not end it. The bare heading "Copyright strike" is a strike as
# today. [...] A claim without a strike stops warm-ups only, never the whole account."
# ================================================================================================
DENIED = [  # each states a claim and no strike
    "Copyright claim found. A copyright strike, however, has not been issued",
    "Copyright claim found: a strike (penalty) was not issued",
    "Copyright claim found, unlike a strike, does not hurt your channel",
    "Copyright claim detected, strike: no",
    "Copyright claim found. No copyright strike was given.",
    "Copyright claim found. A copyright strike was never applied.",
    "Copyright claim found. A strike has not been added to your channel.",
    "Copyright claim found. Your channel has not received a strike.",
    "Copyright claim found, without a strike being applied.",
    "Copyright claim found. A strike may be issued if you do nothing.",
    "Copyright claim found. A strike could be added later.",
    "Copyright claim found. This is not a strike.",
    "Copyright claim found (no strike issued)",
    "Copyright claim found - no strike applied",
    "Copyright claim added. We have not given you a strike.",
    "Copyright claim applied: not a strike, nothing was added to your record",
]
REAL = [  # each states a strike, with words behind or around it that change nothing
    "Copyright strike received, this does not affect your other videos",
    "Copyright strike issued. This does not affect your other videos.",
    "Copyright strike applied, you cannot go live for one week",
    "Copyright strike added: learn more",
    "Copyright strike given - your other videos are not affected",
    "A copyright strike, your first, was issued",
    "Copyright: a strike (penalty) has been applied to your channel",
    "A copyright strike (the first of three) was added, not the last warning",
    "You have received a copyright strike",
    "We have applied a copyright strike to your channel. No action is needed.",
    "YouTube added a copyright strike, do not upload it again",
    "Copyright strike",
    "Checks complete. Copyright strike.",
]
NEW_CLAIMS = ["Copyright claim applied", "Copyright claim added", "A copyright claim was given to this video",
              "Copyright block applied", "Copyright match added"]
NEW_DOUBTS = ["If a copyright claim is added, your video stays up.", "No copyright claim has been applied.",
              "Learn what happens when a copyright strike is given.", "No copyright strike was added."]


@pytest.mark.parametrize("text", DENIED)
def test_psr3_denied_strike_is_a_claim_and_no_strike(text):
    assert read(text) == ("claim", True, False), text


@pytest.mark.parametrize("text", REAL)
def test_psr3_strike_with_harmless_words_is_a_strike(text):
    assert read(text) == ("claim", True, True), text


@pytest.mark.parametrize("statement", NEW_CLAIMS)
@pytest.mark.parametrize("tail", ["", ", learn more", ", this does not affect your channel"])
def test_psr3_applied_added_and_given_state_a_claim(statement, tail):
    assert read(f"{statement}{tail}.") == ("claim", True, False)


@pytest.mark.parametrize("text", NEW_DOUBTS)
def test_psr3_applied_added_and_given_after_a_doubt_state_nothing(text):
    result, notice, strike = read(text)
    assert (result != "claim", notice, strike) == (True, False, False), (text, result)


@pytest.mark.parametrize("notice, strike", [*((t, False) for t in DENIED[:4]), (REAL[0], True), (REAL[5], True),
                                            (REAL[6], True)])
def test_psr3_only_a_strike_stops_the_paid_posts(tmp_path, notice, strike):
    """Day 4, one warm-up and one paid clip. Studio's checks say `notice`: without a strike the paid one still goes."""
    from autoclip import warmup

    with world(tmp_path, [account(schedule_start=day(-2).isoformat())], real_post=True) as bot:
        clicked = studio(bot, status=f"Checks complete. {notice}")
        cid = bot.add_warmup()
        bot.campaign("c1")
        paid = bot.add_paid("c1")
        bot.go(day(1), "09:00")
        bot.play(bot.when(day(1), "21:00"), step=15)
        assert cid in bot.reached and cid not in clicked, "setup: the warm-up was not tried and refused"
        assert warmup.stopped(bot.conn, A)
        assert (paid in clicked) is (not strike), (notice, clicked)


VERBS = ["found", "detected", "received", "identified", "issued", "applied", "added", "given"]
HARMLESS = ["", ", learn more", ", this does not affect your other videos", ": your video is still up",
            " - no other videos are affected"]


@seed(SEED)
@hyp(200)
@given(verb=st.sampled_from(VERBS), tail=st.sampled_from(HARMLESS),
       shape=st.sampled_from(["Copyright strike {v}", "A copyright strike was {v}", "A copyright strike has been {v}",
                              "A copyright strike, the first, was {v}", "A copyright strike (penalty) was {v}",
                              "We have {v} a copyright strike"]))
def test_psr3_property_strike_with_its_verb(verb, tail, shape):
    text = shape.format(v=verb) + tail
    assert read(f"{text}.") == ("claim", True, True), text


@seed(SEED)
@hyp(200)
@given(verb=st.sampled_from(VERBS), claim=st.sampled_from(["claim found", "claim detected", "claim applied"]),
       glue=st.sampled_from([". ", ", ", ": ", " - ", "\n"]),
       denial=st.sampled_from(["A copyright strike has not been {v}", "No strike was {v}", "A strike was never {v}",
                               "A strike, however, was not {v}", "A strike (penalty) was not {v}",
                               "You have not {v} a strike", "Unlike a strike", "Strike: no", "This is not a strike",
                               "If you ignore this a strike is {v}", "A strike might be {v} later",
                               "Without a strike being {v}"]),
       tail=st.sampled_from(HARMLESS))
def test_psr3_property_denied_strike(verb, claim, glue, denial, tail):
    text = f"Copyright {claim}{glue}{denial.format(v=verb)}{tail}"
    assert read(text) == ("claim", True, False), text


# ================================================================================================
# PSR4, added after the second review: "A check is still running also when the text says so in other words: "running",
# "pending", "not finished" or "not complete" about any check, before or after the word check."
# ================================================================================================
STILL_RUNNING = ["{c} check running", "{c} check is running", "Running {c} check", "Running: {c} check",
                 "{c} check pending", "Pending {c} check", "{c} check is still pending", "{c} check not finished",
                 "{c} check is not finished", "Not finished: {c} check", "{c} check not complete",
                 "{c} check is not complete", "Not complete: {c} check"]
OTHER_CHECKS = ["Ad suitability", "Community guidelines"]
CLEAN = "Copyright check complete. No issues found."


@pytest.mark.parametrize("running", STILL_RUNNING)
@pytest.mark.parametrize("first", [True, False], ids=["before the header", "after the header"])
def test_psr4_a_check_still_running_in_other_words_holds_the_publish(running, first):
    line = running.format(c="Ad suitability")
    text = f"{line}. {CLEAN}" if first else f"{CLEAN} {line}."
    assert wait_on([text])[0] is False, f"published while it says: {text}"
    assert wait_on([text, CLEAN]) == (True, 1), text


@seed(SEED)
@hyp(150)
@given(running=st.sampled_from(STILL_RUNNING), check=st.sampled_from(OTHER_CHECKS), first=st.booleans(),
       header=st.sampled_from(["Copyright check complete. No issues found.", "Checks complete. No issues found."]),
       glue=st.sampled_from([". ", "\n"]), case=st.sampled_from([str, str.lower, str.upper]))
def test_psr4_property_other_words_for_running(running, check, first, header, glue, case):
    parts = [running.format(c=check), header.rstrip(".")]
    text = case(glue.join(parts if first else parts[::-1]))
    assert wait_on([text])[0] is False, f"published while it says: {text}"
    assert wait_on([text, header]) == (True, 1), text


# ================================================================================================
# PSR5, added after the second review: "This holds also when the last write of the finish fails: the text of the
# failure stands beside the notice and does not replace it."
# ================================================================================================
def fails_once(bot, work, k: int) -> bool:
    """Run `work()`; the k-th database step made while the post's row already holds a copyright notice fails, once, as
    a locked database does. Returns whether that happened."""
    from autoclip.post import youtube

    box = SimpleNamespace(seen=0, fired=False)
    connect, real = bot.db.connect, bot.conn
    # a plain reader of what is committed, usable from the upload's thread too
    peek = sqlite3.connect(real.execute("PRAGMA database_list").fetchone()[2], check_same_thread=False)
    opened = []

    def step(conn) -> None:
        if box.fired:
            return
        if any(youtube.copyright_notice(r[0]) for r in peek.execute("SELECT error FROM posts").fetchall()):
            box.seen += 1
            if box.seen == k:
                box.fired = True
                conn.rollback()
                raise sqlite3.OperationalError("database is locked")

    class Flaky:
        def __init__(self, conn) -> None:
            self.__dict__["_conn"] = conn

        def __getattr__(self, name):
            found = getattr(self._conn, name)
            if name in ("execute", "executemany", "executescript", "commit"):
                def call(*a, **kw):
                    step(self._conn)
                    return found(*a, **kw)
                return call
            return found

        def __setattr__(self, name, value) -> None:
            setattr(self._conn, name, value)

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, kind, exc, tb):
            if kind is None:
                step(self._conn)
            return self._conn.__exit__(kind, exc, tb)

    def flaky_connect(*a, **kw):
        opened.append(connect(*a, **kw))
        return Flaky(opened[-1])

    with pytest.MonkeyPatch.context() as mp:
        _patch_everywhere(mp, connect, flaky_connect)
        bot.conn = Flaky(real)
        try:
            work()
        except sqlite3.OperationalError:
            pass  # the loop's own handler lives one level up: the pass ends here
        finally:
            bot.conn = real
    bot.conn.rollback()
    for conn in [*opened, peek]:
        try:
            conn.close()
        except Exception:  # noqa: BLE001  opened on a thread that is gone
            pass
    return box.fired


def assert_still_stops(bot, cid: str, notice: str) -> None:
    """After a failed write: the notice is stored or acted on, and the account ends up stopped, restarts and all."""
    assert_kept_or_acted_on(bot, cid, notice, "after the failed write")
    restart(bot)
    pass_once(bot)
    later_look(bot)
    bot.warmup.act_on_stored(bot.conn, bot.cfg, bot.now)
    assert bot.warmup.stopped(bot.conn, A), f"no stop; the stored post says {stored(bot, cid)!r}"
    restart(bot)
    assert bot.warmup.stopped(bot.conn, A)


@pytest.mark.parametrize("kind, public, short", [("claim", True, True), ("claim", False, True),
                                                 ("claim", True, False), ("strike", False, False)],
                         ids=["claim public short", "claim not yet public", "claim not a short", "strike neither"])
def test_psr5_any_write_after_the_notice_is_stored_may_fail(tmp_path, kind, public, short):
    failed, lost = 0, []
    for k in range(1, 200):
        with world(tmp_path / f"k{k}", real_post=True) as bot:
            cid = ready_to_publish(bot, NOTICES[kind], public=public, short=short)
            if not fails_once(bot, bot.tick, k):
                break
            assert bot.clicked == [cid], "setup: the warm-up was not published"
            failed += 1
            try:
                assert_still_stops(bot, cid, NOTICES[kind])
            except AssertionError as e:
                lost.append((k, str(e).splitlines()[0][:120]))
    assert failed, "setup: no write was made after the notice was stored"
    assert lost == [], f"{len(lost)} of {failed} failing steps lose the stop: {lost[:3]}"


@seed(SEED)
@hyp(60)
@given(notice=st.sampled_from(sorted(NOTICES)), public=st.booleans(), short=st.booleans(), k=st.integers(1, 60))
def test_psr5_property_a_write_fails(notice, public, short, k):
    with fresh(real_post=True) as bot:
        cid = ready_to_publish(bot, NOTICES[notice], public=public, short=short)
        if fails_once(bot, bot.tick, k):
            assert_still_stops(bot, cid, NOTICES[notice])


# ================================================================================================
# PSR8, added after the second review: "An item that failed in any way today still goes behind every other item, on
# all accounts, before this order is applied."
# ================================================================================================
HOW_IT_FAILED = {"refused again": ("download", "403"), "download broke": ("download", "fails"),
                 "render broke": ("render", "fails")}


@contextmanager
def two_days_world(today: list[str | None], stocked: tuple[int, ...] = ()):
    """One account and item per entry. All items are refused on day 1, item 0 longest ago. On day 2 the items with an
    entry in `today` fail again in that way, then the retry waits pass, still on day 2. Yields (bot, account ids)."""
    ids = [f"yt_r{i}" for i in range(len(today))]
    with fresh([account(i) for i in ids]) as bot:
        maker = Maker(bot)
        items = [bot.list_item(accounts=(i,), url=video_url(f"psr8d{k}"), title=f"A story about thing number {k}")
                 for k, i in enumerate(ids)]

        def run(k: int, step: str, trouble: str) -> None:
            maker.trouble[step] = [trouble]
            (item,) = [i for i in bot.warmup.load_items(bot.cfg, bot.now)[0] if i.url[-11:] == items[k]["url"][-11:]]
            try:
                bot.warmup.run_job(bot.conn, bot.cfg, acct_of(bot, ids[k]), item, bot.now)
            except Exception:  # noqa: BLE001  the failure
                pass
            assert not maker.trouble[step], "setup: the trouble was never met"
            bot.clock.advance(timedelta(minutes=65))

        bot.go(day(1), "08:00")
        for k in range(len(ids)):
            run(k, "download", "403")
        bot.go(day(2), "06:00")
        for k, how in enumerate(today):
            if how is not None:
                run(k, *HOW_IT_FAILED[how])
        bot.go(day(2), "20:00")
        for k in stocked:
            bot.add_warmup(ids[k])
        yield bot, ids


@pytest.mark.parametrize("failure", HOW_IT_FAILED)
@pytest.mark.parametrize("how", ["held", "blocked"])
def test_psr8_an_item_that_failed_today_goes_behind_one_of_a_waiting_account(how, failure):
    with two_days_world([failure, None]) as (bot, ids):
        cannot_post(bot, ids[1], how)
        assert picked(bot) == ids[1]


@pytest.mark.parametrize("failure", HOW_IT_FAILED)
def test_psr8_an_item_that_failed_today_goes_behind_one_refused_later(failure):
    with two_days_world([failure, None]) as (bot, ids):
        assert picked(bot) == ids[1]


@seed(SEED)
@hyp(30)
@given(data=st.data(), n=st.integers(2, 3))
def test_psr8_property_failed_today_goes_last(data, n):
    today = data.draw(st.lists(st.sampled_from([None, *HOW_IT_FAILED]), min_size=n, max_size=n)
                      .filter(lambda t: None in t and any(t)))
    state = data.draw(st.lists(st.sampled_from(["can", "held", "blocked"]), min_size=n, max_size=n))
    with two_days_world(today) as (bot, ids):
        for account_id, how in zip(ids, state):
            if how != "can":
                cannot_post(bot, account_id, how)
        first = min((k for k in range(n) if today[k] is None), key=lambda k: (state[k] != "can", k))
        assert picked(bot) == ids[first], (today, state)


# ================================================================================================
# PSR6: "Right before the Publish click warmup.not_due also says no when the posts already made that day reach the
# account's limit of that day (half volume, daily_cap in caps, warmup_until and every other limit pacing.daily_cap
# knows), or when the last post on the account is less than its spacing ago. The post now being published does not
# count against itself. schedule_state, the post plan and the idle warning use the same limit: once it is reached,
# open is empty, next_kind is None and no idle warning is raised."
# ================================================================================================
def at_the_click(bot, during=None):
    """A warm-up goes through the real post(). Just before the Publish click, with the post's row as it is then, ask
    not_due. Returns (what the loop did, videos clicked, [(row status, not_due)])."""
    seen: list[tuple] = []

    def look(b):
        if during is not None:
            during(b)
        current = b.cfg.with_current_accounts()
        acct = current.account(A) or acct_of(b)
        row = b.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()
        assert row is not None, "setup: no stored row of the post being published"
        seen.append((row[0], b.warmup.not_due(b.conn, current, acct, b.now)))

    clicked = studio(bot, during=look)
    cid = bot.add_warmup()
    return bot.tick(), clicked, seen


def another_post(age: timedelta):
    """While the upload is open, another post of the account turns up in the store."""
    def during(b):
        b.already_posted(b.add_paid(), A, b.now - age)

    return during


@pytest.mark.parametrize("over, earlier", [
    ({}, []),
    ({"daily_cap": 1, "caps": {"daily_cap": 1}}, []),
    ({"caps": {"daily_cap": 2}}, [240 * MIN]),
    ({"warmup_until": day(1).isoformat()}, []),
], ids=["first of the day", "limit 1", "limit 2 second", "warmup_until is today"])
def test_psr6_the_post_being_published_does_not_count_against_itself(tmp_path, over, earlier):
    with world(tmp_path, [account(**over)], real_post=True) as bot:
        bot.go(day(1), "20:45")
        for age in earlier:
            bot.already_posted(bot.add_warmup(), A, bot.now - age)
        out, clicked, seen = at_the_click(bot)
        assert seen, f"setup: the upload was never reached: {out}"
        assert seen[0][1] is None, f"said no to the post itself: {seen}"
        assert len(clicked) == 1, "the Publish click did not happen"


def test_psr6_publishes_when_the_other_post_is_exactly_the_spacing_old(tmp_path):
    """The loop itself plans a little after the spacing, so the other post turns up while the upload is open."""
    with world(tmp_path, real_post=True) as bot:
        bot.go(day(1), "20:45")
        _out, clicked, seen = at_the_click(bot, another_post(180 * MIN))
        assert seen and seen[0][1] is None, f"180 minutes are enough: {seen}"
        assert len(clicked) == 1


def update_account_file(bot, **changes) -> None:
    """Write changes to A's row in accounts.yaml as the app does, leaving bot.cfg in memory untouched."""
    path = bot.home / "accounts.yaml"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for row in doc["accounts"]:
        if row["id"] == A:
            for key, val in changes.items():
                if key == "caps":
                    row.setdefault("caps", {}).update(val)
                else:
                    row[key] = val
    path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.mark.parametrize("case", ["half volume, one made", "daily_cap 1, one made", "warmup_until", "daily_cap 0",
                                  "another post 179 minutes ago", "another post 10 minutes ago"])
def test_psr6_no_publish_click_when_the_limit_or_the_spacing_is_reached_during_the_upload(tmp_path, case):
    """The limit or the spacing is met only while the upload is open, so only the last gate can stop it."""
    with world(tmp_path, None, real_post=True) as bot:
        bot.go(day(1), "20:45")
        if case == "half volume, one made":
            bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "09:00"))

            def during(b):
                b.half_volume(A, b.now - MIN)
        elif case == "daily_cap 1, one made":
            bot.already_posted(bot.add_warmup(), A, bot.when(day(1), "09:00"))

            def during(b):
                update_account_file(b, daily_cap=1, caps={"daily_cap": 1})
        elif case == "warmup_until":
            def during(b):
                update_account_file(b, warmup_until=day(2).isoformat())
        elif case == "daily_cap 0":
            def during(b):
                update_account_file(b, daily_cap=0, caps={"daily_cap": 0})
        else:
            during = another_post(179 * MIN if "179" in case else 10 * MIN)
        _out, clicked, seen = at_the_click(bot, during)
        assert seen, "setup: the upload was never reached"
        assert seen[0][1] is not None, f"{case}: not_due has no objection"
        assert clicked == [], f"{case}: Publish was clicked"


def test_psr6_publish_click_happens_when_daily_cap_is_raised_during_the_upload(tmp_path):
    """Raising daily_cap in accounts.yaml while the upload is open lets the last gate click Publish."""
    with world(tmp_path, [account(daily_cap=1, caps={"daily_cap": 1})], real_post=True) as bot:
        bot.go(day(1), "20:45")

        def during(b):
            # Another post arrives while uploading (would hit old daily_cap=1 in memory), and accounts.yaml raises daily_cap to 2.
            b.already_posted(b.add_paid(), A, b.when(day(1), "09:00"))
            update_account_file(b, daily_cap=2, caps={"daily_cap": 2})

        _out, clicked, seen = at_the_click(bot, during)
        assert seen, "setup: the upload was never reached"
        assert seen[0][1] is None, f"raised daily_cap should allow Publish: {seen}"
        assert len(clicked) == 1, f"Publish was not clicked after raising daily_cap: {clicked}"


def not_due_after(bot, posts: list[datetime], now: datetime, status: str = "published", paid: bool = False):
    for when in posts:
        bot.already_posted(bot.add_paid() if paid else bot.add_warmup(), A, when, status=status)
    bot.clock.set(now)
    return bot.warmup.not_due(bot.conn, bot.cfg, acct_of(bot), now)


@pytest.mark.parametrize("over, gap", [({}, 180), ({"min_gap_minutes": 360, "caps": {"min_gap_minutes": 360}}, 360),
                                       ({"min_gap_minutes": 60, "caps": {"min_gap_minutes": 60}}, 180)],
                         ids=["default", "own 360", "own 60 is still 180"])
@pytest.mark.parametrize("short", [True, False], ids=["a second short", "exactly"])
def test_psr6_spacing_edge(tmp_path, over, gap, short):
    with world(tmp_path, [account(active_hours=ALL_DAY, **over)]) as bot:
        first = bot.when(day(1), "09:00")
        now = first + gap * MIN - (SEC if short else 0 * SEC)
        assert (not_due_after(bot, [first], now) is not None) is short


@pytest.mark.parametrize("minutes_on, refused", [(179, True), (180, False)])
def test_psr6_spacing_holds_across_midnight(tmp_path, minutes_on, refused):
    with world(tmp_path, [account(active_hours=ALL_DAY)]) as bot:
        first = bot.when(day(1), "23:00")
        assert (not_due_after(bot, [first], first + minutes_on * MIN) is not None) is refused


@pytest.mark.parametrize("start", [datetime(2027, 3, 14, 0, 30), datetime(2027, 11, 7, 0, 30)], ids=["spring", "fall"])
@pytest.mark.parametrize("minutes_on, refused", [(179, True), (180, False)])
def test_psr6_spacing_is_real_time_over_a_clock_change(tmp_path, start, minutes_on, refused):
    zone = ZoneInfo("America/New_York")
    accounts = [account(active_hours=ALL_DAY, schedule_start=start.date().isoformat())]
    with world(tmp_path, accounts, tz="America/New_York") as bot:
        first = start.replace(tzinfo=zone).astimezone(UTC)
        assert (not_due_after(bot, [first], first + minutes_on * MIN) is not None) is refused


@pytest.mark.parametrize("status, refused", [("published", True), ("unknown", True), ("lost", True),
                                             ("failed_safe", False)])
def test_psr6_which_posts_count(tmp_path, status, refused):
    with world(tmp_path, [account(active_hours=ALL_DAY, caps={"daily_cap": 1})]) as bot:
        now = bot.when(day(1), "19:00")
        assert (not_due_after(bot, [bot.when(day(1), "09:00")], now, status) is not None) is refused


@pytest.mark.parametrize("status, refused", [("published", True), ("unknown", True), ("lost", True),
                                             ("failed_safe", False)])
def test_psr6_spacing_counts_every_post_that_may_be_out(tmp_path, status, refused):
    """No daily limit is near: only the spacing can say no."""
    with world(tmp_path, [account(active_hours=ALL_DAY)]) as bot:
        first = bot.when(day(1), "09:00")
        assert (not_due_after(bot, [first], first + 179 * MIN, status) is not None) is refused


def test_psr6_half_volume_is_over_at_the_instant_it_ends(tmp_path):
    """A day whose active hours open exactly when half volume ends is a full day."""
    from autoclip.db import HALF_VOLUME_DAYS
    from autoclip.post import pacing

    with world(tmp_path, [account()]) as bot:
        bot.half_volume(A, bot.when(day(1), "09:00"))
        end = day(1 + HALF_VOLUME_DAYS)
        for when, full in ((day(HALF_VOLUME_DAYS), True), (end, False)):
            bot.already_posted(bot.add_warmup(), A, bot.when(when, "09:00"))
            state = pacing.schedule_state(bot.conn, bot.cfg, acct_of(bot), bot.when(when, "15:00"))
            assert (state["open"] == []) is full, (when, state)


def test_psr6_a_warmup_held_back_at_the_click_is_no_claim_on_that_clip(tmp_path):
    """The account is stopped for a claim while the upload is open. The clip was only held back: nothing was said about
    it, and once the owner allows warm-ups again it goes out."""
    from autoclip import warmup

    with world(tmp_path, [account(active_hours=ALL_DAY)], real_post=True) as bot:
        def claim_elsewhere(b):
            if not b.held:
                b.held = True
                b.warmup.stop(b.conn, b.cfg, A, "warm-up post 3: Copyright check complete. Copyright claim found.")

        bot.held = False
        clicked = studio(bot, during=claim_elsewhere)
        cid = bot.add_warmup()
        bot.go(day(1), "19:00")
        bot.tick()
        assert bot.reached == [cid] and clicked == [], "setup: the warm-up was not held back at the click"
        warmup.allow(bot.conn, A)
        bot.go(day(2), "19:00")
        pass_once(bot)
        assert clicked == [cid], bot.plan(A)


def test_psr6_yesterdays_posts_do_not_count_today(tmp_path):
    with world(tmp_path, [account(active_hours=ALL_DAY, caps={"daily_cap": 1})]) as bot:
        now = bot.when(day(2), "19:00")
        assert not_due_after(bot, [bot.when(day(1), "09:00"), bot.when(day(1), "13:00")], now) is None


def limited(n: int, limit: str) -> dict:
    """Account settings that give day n the limit named. `half volume` is set up in the store, not here."""
    return {"daily_cap 1": {"daily_cap": 1, "caps": {"daily_cap": 1}},
            "daily_cap 0": {"daily_cap": 0, "caps": {"daily_cap": 0}},
            "warmup_until": {"warmup_until": day(n + 1).isoformat()},
            "half volume": {}, "two posts": {}}[limit]


def stock_for_day(bot, niche_stock: bool = True) -> None:
    for _ in range(3):
        bot.add_warmup()
        bot.add_paid()


@pytest.mark.parametrize("limit", ["daily_cap 1", "daily_cap 0", "warmup_until", "half volume", "two posts"])
@pytest.mark.parametrize("n", [1, 4, 6])
def test_psr6_state_plan_and_gate_once_the_limit_is_reached(tmp_path, n, limit):
    from autoclip.post import pacing

    with world(tmp_path, [account(active_hours=ALL_DAY, **limited(n, limit))]) as bot:
        stock_for_day(bot)
        bot.go(day(n), "19:00")
        if limit == "half volume":
            bot.half_volume(A, bot.when(day(n), "00:10"))
        made = 2 if limit == "two posts" else 0 if limit in ("warmup_until", "daily_cap 0") else 1
        for i in range(made):
            bot.already_posted(bot.add_paid(), A, bot.when(day(n), ["09:00", "13:00"][i]))
        state = pacing.schedule_state(bot.conn, bot.cfg, acct_of(bot), bot.now)
        assert (list(state["open"]), state["next_kind"]) == ([], None), state
        assert bot.plan(A)["action"] == "skip", bot.plan(A)
        assert bot.warmup.not_due(bot.conn, bot.cfg, acct_of(bot), bot.now) is not None


@pytest.mark.parametrize("n", [1, 4, 6])
def test_psr6_below_the_limit_the_day_stays_open(tmp_path, n):
    from autoclip.post import pacing

    with world(tmp_path, [account(active_hours=ALL_DAY)]) as bot:
        stock_for_day(bot)
        bot.go(day(n), "19:00")
        state = pacing.schedule_state(bot.conn, bot.cfg, acct_of(bot), bot.now)
        assert state["open"] and state["next_kind"] is not None, state
        assert bot.plan(A)["action"] == "would_post", bot.plan(A)


def idle(bot):
    return bot.loop.idle_reason(bot.conn, bot.cfg, acct_of(bot), bot.now)


@pytest.mark.parametrize("limit", ["daily_cap 1", "daily_cap 0", "warmup_until", "half volume"])
@pytest.mark.parametrize("n", [1, 4, 6])
def test_psr6_no_idle_warning_once_the_limit_is_reached(tmp_path, n, limit):
    """Nothing is ready, and the last post is more than 12 hours old: without the limit this account is idle."""
    over = limited(n, limit)
    with world(tmp_path, [account(active_hours=ALL_DAY, created_at="2026-12-01", **over)]) as bot:
        bot.go(day(n), "13:00")
        if limit == "half volume":
            bot.half_volume(A, bot.when(day(n), "00:10"))
        if limit in ("daily_cap 1", "half volume"):
            bot.already_posted(bot.add_paid(), A, bot.when(day(n), "00:30"))
        elif n > 1:
            bot.already_posted(bot.add_paid(), A, bot.when(day(n - 1), "00:30"))
        assert idle(bot) is None


@pytest.mark.parametrize("n", [4, 6])
def test_psr6_idle_warning_still_comes_below_the_limit(tmp_path, n):
    with world(tmp_path, [account(active_hours=ALL_DAY, created_at="2026-12-01")]) as bot:
        bot.go(day(n), "13:00")
        bot.already_posted(bot.add_paid(), A, bot.when(day(n), "00:30"))
        assert idle(bot) is not None, "one of two posts made, nothing ready for 12 hours"


@seed(SEED)
@hyp(80)
@given(n=st.integers(1, 5), half=st.booleans(), cap=st.sampled_from([None, 0, 1, 2, 3]),
       until=st.sampled_from([None, -1, 0, 1]), made=st.integers(0, 2), own_gap=st.sampled_from([None, 240, 360]),
       since=st.sampled_from([179, 180, 239, 240, 359, 360, 500]))
def test_psr6_property(n, half, cap, until, made, own_gap, since):
    """The gate says no exactly when the day's limit is reached or the last post is closer than the spacing. A day
    never takes more than 2 posts here. Only days that have a warm-up (PS1): days 1 to 3 two, days 4 and 5 one, so
    the earlier posts of those two days are paid ones and the warm-up is still to come."""
    over: dict = {}
    if cap is not None:
        over.setdefault("caps", {})["daily_cap"] = cap
        over["daily_cap"] = cap
    if own_gap is not None:
        over.setdefault("caps", {})["min_gap_minutes"] = own_gap
        over["min_gap_minutes"] = own_gap
    if until is not None:
        over["warmup_until"] = day(n + until).isoformat()
    with fresh([account(active_hours=ALL_DAY, **over)]) as bot:
        now = bot.when(day(n), "23:30")
        if half:
            bot.half_volume(A, bot.when(day(n), "00:10"))
        last = now - since * MIN
        posts = [last - 400 * MIN * i for i in range(made)]  # all of them on day n
        limit = 2 if cap is None else min(2, cap)
        if half:
            limit = min(limit, 1)
        if until == 1:
            limit = 0
        spaced = made > 0 and since < max(180, own_gap or 0)
        assert (not_due_after(bot, posts, now, paid=n >= 4) is not None) is (made >= limit or spaced)


# ================================================================================================
# PSR7: "The age of a post in warmup.check_blocks is real elapsed time. With t1, t2 as instants, age = t2 - t1 in
# every time zone, also over a clock change."
# The ages that matter (the PS section, kept on top): a warm-up that plays for nobody and was never public stops
# warm-ups after 1 hour when YouTube calls it removed, after 24 hours when the refusal is another clear one (private).
# ================================================================================================
LIMITS = {"private": timedelta(hours=24), "blocked": timedelta(hours=1)}  # Site: "blocked" answers as removed
NEW_YORK = "America/New_York"
# the instants at which the clocks change in 2027
CHANGES = {"spring": datetime(2027, 3, 14, 7, 0, tzinfo=UTC), "fall": datetime(2027, 11, 7, 6, 0, tzinfo=UTC)}
NO_DST = "Asia/Kolkata"
FORMS = ["utc", "local"]


def stops_at_age(bot, *, posted: datetime, age: timedelta, state: str, stored_as: str, asked_as: str) -> bool:
    """A warm-up posted at the instant `posted`, never seen public, looked at `age` later."""
    zone = bot.tz
    bot.youtube = Site()
    bot.youtube.state["psr7video01"] = state
    cid = bot.add_warmup()
    when = posted.astimezone(zone if stored_as == "local" else UTC)
    pid = bot.already_posted(cid, A, when)
    bot.conn.execute("UPDATE posts SET post_url='https://www.youtube.com/shorts/psr7video01', post_id='psr7video01', "
                     "verified_public=0 WHERE id=?", (pid,))
    bot.conn.commit()
    looked = posted + age
    bot.clock.set(looked)
    bot.warmup.check_blocks(bot.conn, bot.cfg, looked.astimezone(zone if asked_as == "local" else UTC))
    return bool(bot.warmup.stopped(bot.conn, A))


def psr7_world(tz: str):
    return fresh([account(schedule_start="2027-01-01", created_at="2026-12-20")], tz=tz)


@pytest.mark.parametrize("asked_as", FORMS)
@pytest.mark.parametrize("stored_as", FORMS)
@pytest.mark.parametrize("state", LIMITS)
@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("past", [False, True], ids=["a second early", "a second past"])
def test_psr7_age_over_a_clock_change(change, state, past, stored_as, asked_as):
    """Posted shortly before the change, looked at when the real age is a second under or over the limit."""
    limit = LIMITS[state]
    posted = CHANGES[change] - limit / 2
    with psr7_world(NEW_YORK) as bot:
        age = limit + (SEC if past else -SEC)
        assert stops_at_age(bot, posted=posted, age=age, state=state, stored_as=stored_as, asked_as=asked_as) is past


@pytest.mark.parametrize("state", LIMITS)
@pytest.mark.parametrize("past", [False, True], ids=["a second early", "a second past"])
@pytest.mark.parametrize("tz", [NO_DST, "UTC"])
def test_psr7_zone_without_clock_changes(tz, state, past):
    limit = LIMITS[state]
    with psr7_world(tz) as bot:
        age = limit + (SEC if past else -SEC)
        posted = CHANGES["spring"] - limit / 2
        assert stops_at_age(bot, posted=posted, age=age, state=state, stored_as="local", asked_as="local") is past


@seed(SEED)
@hyp(120)
@given(tz=st.sampled_from([NEW_YORK, NO_DST, "UTC"]), change=st.sampled_from(sorted(CHANGES)),
       state=st.sampled_from(sorted(LIMITS)), before=st.floats(0.0, 1.0),
       off=st.one_of(st.integers(-5400, 5400), st.sampled_from([-3601, -3599, -1, 1, 3599, 3601])),
       stored_as=st.sampled_from(FORMS), asked_as=st.sampled_from(FORMS))
def test_psr7_property(tz, change, state, before, off, stored_as, asked_as):
    """Stops exactly when the real age passes the limit, wherever the clock change lies in between."""
    if off == 0:
        off = 1
    limit = LIMITS[state]
    age = limit + off * SEC
    if age <= timedelta(0):
        age = SEC
    with psr7_world(tz) as bot:
        got = stops_at_age(bot, posted=CHANGES[change] - age * before, age=age, state=state, stored_as=stored_as,
                           asked_as=asked_as)
        assert got is (age > limit), (age, got)


# ================================================================================================
# PSR8: "Among items the host refused before, those for accounts that can post now go before those for accounts that
# are held, stopped or blocked; within each group the one refused longest ago is first."
# ================================================================================================
CANNOT = ["held", "stopped", "blocked"]


def cannot_post(bot, account_id: str, how: str) -> None:
    if how == "held":
        bot.warmup.hold(bot.conn, account_id, "by the owner")
    elif how == "stopped":
        bot.warmup.stop(bot.conn, bot.cfg, account_id, "copyright claim")
    else:
        bot.stop(account_id, bot.now - MIN, "action_block")


@contextmanager
def refused_world(n: int, stocked: tuple[int, ...] = (), list_order=None):
    """n accounts, one listed item each. The host refuses them one after another, item 0 longest ago, 65 minutes
    apart. `stocked`: accounts that also have a ready warm-up of their own. Yields (bot, account ids)."""
    ids = [f"yt_r{i}" for i in range(n)]
    with fresh([account(i) for i in ids]) as bot:
        maker = Maker(bot)
        items = [bot.list_item(accounts=(i,), url=video_url(f"psr8i{k}"), title=f"A story about thing number {k}")
                 for k, i in enumerate(ids)]
        bot.go(day(1), "08:00")
        for k, account_id in enumerate(ids):
            maker.trouble["download"] = ["403"]
            (item,) = [i for i in bot.warmup.load_items(bot.cfg, bot.now)[0] if i.url[-11:] == items[k]["url"][-11:]]
            try:
                bot.warmup.run_job(bot.conn, bot.cfg, acct_of(bot, account_id), item, bot.now)
            except Exception:  # noqa: BLE001  the refusal
                pass
            bot.clock.advance(timedelta(minutes=65))
        assert maker.runs["download"] == n, "setup: not every item was refused"
        for k in stocked:
            bot.add_warmup(ids[k])
        if list_order is not None:
            bot.items = [items[k] for k in list_order]
            bot._write_list()
        yield bot, ids


def picked(bot) -> str:
    job = bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
    assert job is not None, "nothing picked"
    acct, item = job
    return acct.id


@pytest.mark.parametrize("how", CANNOT)
def test_psr8_an_account_that_can_post_goes_before_one_refused_longer_ago(how):
    with refused_world(2) as (bot, ids):
        cannot_post(bot, ids[0], how)
        assert picked(bot) == ids[1]


@pytest.mark.parametrize("how", CANNOT)
def test_psr8_can_post_goes_first_also_with_more_ready_clips(how):
    with refused_world(2, stocked=(1,)) as (bot, ids):
        cannot_post(bot, ids[0], how)
        assert picked(bot) == ids[1]


@pytest.mark.parametrize("stocked", [(), (0,)], ids=["even", "the oldest has a ready clip"])
@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0)], ids=["listed oldest first", "listed newest first"])
def test_psr8_refused_longest_ago_is_first_among_those_that_can_post(stocked, order):
    with refused_world(3, stocked=stocked, list_order=order) as (bot, ids):
        assert picked(bot) == ids[0]


@pytest.mark.parametrize("stocked", [(), (0,)], ids=["even", "the oldest has a ready clip"])
@pytest.mark.parametrize("how", ["held", "blocked"])  # whether a stopped account is rendered for at all is not said
def test_psr8_refused_longest_ago_is_first_among_those_that_cannot_post(how, stocked):
    with refused_world(2, stocked=stocked, list_order=(1, 0)) as (bot, ids):
        for account_id in ids:
            cannot_post(bot, account_id, how)
        assert picked(bot) == ids[0]


@seed(SEED)
@hyp(30)
@given(data=st.data(), n=st.integers(2, 3))
def test_psr8_property(data, n):
    state = data.draw(st.lists(st.sampled_from(["can", *CANNOT]), min_size=n, max_size=n))
    stocked = tuple(k for k in range(n) if data.draw(st.booleans()))
    order = data.draw(st.permutations(range(n)))
    with refused_world(n, stocked=stocked, list_order=order) as (bot, ids):
        for account_id, how in zip(ids, state):
            if how != "can":
                cannot_post(bot, account_id, how)
        first = min(range(n), key=lambda k: (state[k] != "can", k))
        allowed = {ids[first]}
        if state[first] != "can" and "stopped" in state:  # a stopped account may also be left out altogether
            rest = [k for k in range(n) if state[k] != "stopped"]
            allowed.add(ids[rest[0]] if rest else None)
        job = bot.warmup.pick_job(bot.conn, bot.cfg, bot.now)
        assert (job[0].id if job else None) in allowed, (state, stocked, order, job)


# ================================================================================================
# PSR9: "submit_url refuses a link when it names a warm-up post by its link or by its post id, also when the stored
# link is empty."
# ================================================================================================
VID = "Ab3dE6gH9jK"
FORMS_OF_LINK = [f"https://www.youtube.com/shorts/{VID}", f"https://youtube.com/shorts/{VID}/",
                 f"https://www.youtube.com/shorts/{VID}?feature=share", f"https://m.youtube.com/shorts/{VID}",
                 f"https://www.youtube.com/watch?v={VID}", f"https://youtu.be/{VID}"]


def submit_link(bot, link: str):
    """(was it sent to the marketplace, the result). The fake page accepts whatever reaches it."""
    from autoclip import submit

    res = submit.submit_url(bot.conn, bot.cfg, campaign_id="c1", post_url=link)
    return res.status == "submitted", res


def a_post(bot, *, kind="warmup", stored_url="", post_id=VID, status="published") -> None:
    cid = bot.add_warmup() if kind == "warmup" else bot.add_paid("c1")
    pid = bot.already_posted(cid, A, bot.now - 5 * MIN, status=status)
    bot.conn.execute("UPDATE posts SET post_url=?, post_id=? WHERE id=?", (stored_url, post_id, pid))
    bot.conn.commit()


@contextmanager
def market(marketplace_page, public, **k):
    marketplace_page("Submitted")
    public.result = True
    with fresh([account(active_hours=ALL_DAY)], **k) as bot:
        bot.campaign("c1", platforms=["youtube"])
        bot.go(day(1), "12:00")
        yield bot


@pytest.mark.parametrize("link", FORMS_OF_LINK)
@pytest.mark.parametrize("stored_url", ["", None], ids=["empty link", "no link"])
def test_psr9_warmup_named_by_its_post_id_with_no_stored_link(marketplace_page, public, stored_url, link):
    with market(marketplace_page, public) as bot:
        a_post(bot, stored_url=stored_url)
        sent, res = submit_link(bot, link)
        assert not sent and bot.submissions() == [], f"a warm-up was submitted: {res}"


@pytest.mark.parametrize("status", ["published", "unknown", "lost"])
def test_psr9_whatever_became_of_the_warmup_post(marketplace_page, public, status):
    with market(marketplace_page, public) as bot:
        a_post(bot, status=status)
        sent, res = submit_link(bot, FORMS_OF_LINK[0])
        assert not sent and bot.submissions() == [], res


@pytest.mark.parametrize("post_id, link", [*((VID, link) for link in FORMS_OF_LINK), ("", FORMS_OF_LINK[0])],
                         ids=[*(f"with id {i}" for i in range(len(FORMS_OF_LINK))), "link only"])
def test_psr9_warmup_named_by_its_link(marketplace_page, public, post_id, link):
    with market(marketplace_page, public) as bot:
        a_post(bot, stored_url=FORMS_OF_LINK[0], post_id=post_id)
        sent, res = submit_link(bot, link)
        assert not sent and bot.submissions() == [], res


def test_psr9_warmup_named_by_a_link_that_holds_no_readable_id(marketplace_page, public):
    link = f"https://studio.youtube.com/video/{VID}/edit"
    with market(marketplace_page, public) as bot:
        a_post(bot, stored_url=link, post_id="")
        sent, res = submit_link(bot, link)
        assert not sent and bot.submissions() == [], f"a warm-up was submitted: {res}"


def test_psr9_a_warmup_with_no_link_and_no_id_names_no_link(marketplace_page, public):
    """A lost warm-up post about which nothing is known does not make other links refused, also a link from a site
    whose video ids the bot cannot read."""
    from autoclip import submit

    with market(marketplace_page, public) as bot:
        a_post(bot, stored_url="", post_id="", status="lost")
        res = submit.submit_url(bot.conn, bot.cfg, campaign_id="c1",
                                post_url="https://www.facebook.com/reel/1234567890")
        assert "warm" not in str(res.marketplace_ref).lower(), res


@pytest.mark.parametrize("kind, stored_url, link", [
    ("paid", "", FORMS_OF_LINK[0]),
    ("paid", FORMS_OF_LINK[0], FORMS_OF_LINK[0]),
    ("warmup", "", "https://www.youtube.com/shorts/Zz9yX8wV7uT"),
    ("warmup", "", f"https://www.youtube.com/shorts/{VID.swapcase()}"),
], ids=["paid empty link", "paid", "another video", "id differs in case"])
def test_psr9_other_links_are_still_submitted(marketplace_page, public, kind, stored_url, link):
    with market(marketplace_page, public) as bot:
        a_post(bot, kind=kind, stored_url=stored_url)
        sent, res = submit_link(bot, link)
        assert sent, f"setup or over-refusal: {res}"


@seed(SEED)
@hyp(40)
@given(post_id=st.text("abcdefghijkXYZ0123456789_-", min_size=11, max_size=11),
       link=st.integers(0, len(FORMS_OF_LINK) - 1), stored_url=st.sampled_from(["", None, "link"]),
       kind=st.sampled_from(["warmup", "paid"]), status=st.sampled_from(["published", "unknown"]))
def test_psr9_property(marketplace_page, public, post_id, link, stored_url, kind, status):
    named = FORMS_OF_LINK[link].replace(VID, post_id)
    with market(marketplace_page, public) as bot:
        a_post(bot, kind=kind, post_id=post_id, status=status,
               stored_url=FORMS_OF_LINK[0].replace(VID, post_id) if stored_url == "link" else stored_url)
        sent, res = submit_link(bot, named)
        if kind == "warmup":
            assert not sent and bot.submissions() == [], res
        else:
            assert sent, res
