"""Campaigns that only accept accounts above a size or age are scored out and never worked (spec-rules.md, Part D).

Written from the spec only: autoclip.requirements (unmet, describe, CODES), autoclip.scout.score (the gate reason
`requirements_unmet:account_minimum`), autoclip.loop.campaign_block, autoclip.loop.post_stage, autoclip.remote.tick (the
`blocked` text of a campaign entry) and autoclip.rulelinks (a minimum that arrives only through a linked rule page).
Nothing here reads the implementation.

Groups:
  1. the code and its position in CODES, its describe() sentence
  2. wordings that DEMAND a follower or subscriber minimum, an account age minimum (every one a separate case, with
     case, whitespace, number and wording variations) and the near misses that must NOT (negated minimums, bare
     follower counts, minimum VIEW counts, a minimum of 0, minimums that are not about the account)
  3. title, brief and extra_text all count; extra_text="" changes nothing; order and uniqueness among the other codes
  4. the scoring gate, campaign_block, the remote status `blocked` text
  5. the post stage and the heavy picker leave such a campaign alone
  6. the code arriving only through a linked rule page
"""
from __future__ import annotations

import importlib
import json
import re
from datetime import timedelta

import pytest

from conftest import make_campaign
from test_remote_visibility import NOW, world  # noqa: F401  (world is a pytest fixture)
from test_requirements_check import cfg, frozen, req_reasons, scored  # noqa: F401  (pytest fixtures and helpers)

CODE = "account_minimum"
ORDER = ["required_sound", "music_campaign", "dedicated_account", "required_overlay", "caption_text", "ai_generated",
         "audience_requirement", CODE]
LATER = ["manual_only", "creator_footage", "pinned_comment", "paid_label", "bio_setup", "analytics_proof", "brand_end_card"]
CLEAN_TITLE = "Clip the Daily Podcast"
CLEAN_BRIEF = "Clip the best moments of the podcast episode and add captions."
FAR_END = "2027-06-30T00:00:00+00:00"
CID = "cr-min"


@pytest.fixture
def req():
    return importlib.import_module("autoclip.requirements")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


def camp(title: str = CLEAN_TITLE, brief: str | None = CLEAN_BRIEF, kind: str = "clipping", **over):
    return make_campaign(title=title, brief_text=brief, kind=kind, **over)


def wrap(line: str) -> str:
    """A realistic brief around one line (the sentences around it trigger nothing)."""
    return f"Earn $2 per 1,000 views clipping the podcast. {line} Post on Reels or Shorts."


def spaced(text: str) -> str:
    return text.replace(" ", " \n  ")


# ================================================================================================================
# 1. the code, its place, its sentence
# ================================================================================================================
def test_account_minimum_is_the_last_code_after_audience_requirement(req):
    codes = list(req.CODES)
    assert codes[:len(ORDER)] == ORDER, "the older eight codes keep their order and place, account_minimum last of them"
    assert codes[len(ORDER):] == LATER, "every reason added since comes after them"
    assert len(codes) == len(set(codes))


def test_describe_gives_one_plain_sentence_about_follower_counts_or_age(req):
    text = req.describe(CODE)
    assert isinstance(text, str) and text.strip() == text and len(text) >= 15
    assert "\n" not in text and "_" not in text and CODE not in text and chr(0x2014) not in text
    assert re.search(r"[A-Za-z]{3,}\s+[A-Za-z]{2,}\s+[A-Za-z]{2,}", text), text
    low = text.lower()
    assert "account" in low and "follower" in low and re.search(r"\bage\b", low), text
    others = {req.describe(c) for c in ORDER if c != CODE}
    assert text not in others, "its own sentence"


def test_every_code_still_has_its_own_sentence(req):
    seen = [req.describe(c) for c in ORDER]
    assert len(set(seen)) == len(ORDER)


# ================================================================================================================
# 2. what produces the code
# ================================================================================================================
FOLLOWER_DEMANDS = [
    "Minimum 1,000 followers.",
    "minimum 1,000 followers",
    "Minimum 1000 followers required.",
    "Minimum of 10,000 followers.",
    "Min 2k followers.",
    "min. 500 followers",
    "Min. 500 Followers",
    "1k+ followers",
    "5k+ subscribers",
    "10K+ followers needed.",
    "500+ subs",
    "1M+ followers",
    "1m+ followers",
    "1,000+ followers on Instagram.",
    "accounts must have 10K+ followers",
    "Accounts must have 1,000 followers.",
    "You must have 5,000 subscribers.",
    "must have at least 3k subscribers",
    "at least 500 subs",
    "At least 1,000 followers.",
    "At least 5k subscribers to join.",
    "followers: 5,000 minimum",
    "Followers: 5,000 minimum.",
    "5,000 followers minimum",
    "5,000 followers or more",
    "1000 followers or more.",
    "over 10k followers",
    "Over 10,000 followers.",
    "more than 1,000 subscribers",
    "More than 500 followers required.",
    "You need 1,000 followers to join.",
    "Need 2k subs.",
    "Required: 2,000 followers.",
    "2,000 followers required",
    "Minimum 5K followers on TikTok or Instagram.",
    "minimum 1k subs",
    "Minimum 100 subscribers on YouTube.",
]
FOLLOWER_IDS = [f"{i:02d}-{line[:30]}" for i, line in enumerate(FOLLOWER_DEMANDS)]


@pytest.mark.parametrize("line", FOLLOWER_DEMANDS, ids=FOLLOWER_IDS)
def test_a_follower_or_subscriber_minimum_triggers_exactly_account_minimum(req, line):
    assert req.unmet(camp(brief=line)) == [CODE], f"bare line {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == [CODE], f"line inside a longer brief {line!r}"


AGE_DEMANDS = [
    "Account must be at least 30 days old.",
    "account must be at least 30 days old",
    "Accounts must be at least 30 days old.",
    "Your account must be at least 6 months old.",
    "accounts older than 3 months",
    "Accounts older than 90 days only.",
    "Minimum account age.",
    "minimum account age: 30 days",
    "Minimum account age of 2 weeks.",
    "Account must be at least 1 year old.",
    "Your account needs to be at least 2 weeks old.",
]
AGE_IDS = [f"{i:02d}-{line[:30]}" for i, line in enumerate(AGE_DEMANDS)]


@pytest.mark.parametrize("line", AGE_DEMANDS, ids=AGE_IDS)
def test_a_minimum_account_age_triggers_exactly_account_minimum(req, line):
    assert req.unmet(camp(brief=line)) == [CODE], f"bare line {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == [CODE], f"line inside a longer brief {line!r}"


@pytest.mark.parametrize("line", FOLLOWER_DEMANDS[:12] + AGE_DEMANDS[:4], ids=lambda s: s[:26])
def test_matching_ignores_letter_case_and_extra_whitespace(req, line):
    assert req.unmet(camp(brief=line.upper())) == [CODE]
    assert req.unmet(camp(brief=line.lower())) == [CODE]
    assert req.unmet(camp(brief=wrap(line.upper()))) == [CODE]
    assert req.unmet(camp(brief=spaced(line))) == [CODE]
    assert req.unmet(camp(brief=wrap(spaced(line)))) == [CODE]
    assert req.unmet(camp(brief="  \n" + line + "\n\n  ")) == [CODE]


@pytest.mark.parametrize("number", ["1,000", "1000", "10,000", "10000", "2k", "2K", "10k", "1m", "1M", "3,500"])
def test_every_number_shape_counts_in_either_word_order(req, number):
    for noun in ("followers", "subscribers", "subs"):
        assert req.unmet(camp(brief=f"Minimum {number} {noun}.")) == [CODE], (number, noun)
        assert req.unmet(camp(brief=f"{noun.capitalize()}: {number} minimum.")) == [CODE], (number, noun)
        assert req.unmet(camp(brief=f"At least {number} {noun}.")) == [CODE], (number, noun)
        assert req.unmet(camp(brief=f"{number}+ {noun}.")) == [CODE], (number, noun)
        assert req.unmet(camp(brief=f"{number} {noun} or more.")) == [CODE], (number, noun)


@pytest.mark.parametrize("word", ["minimum", "min", "min.", "at least", "over", "more than", "must have", "need",
                                  "required"])
def test_every_demand_word_of_the_spec_counts(req, word):
    line = f"Accounts: {word} 2,500 followers."
    assert req.unmet(camp(brief=line)) == [CODE], line


def test_the_demand_may_name_the_follower_count_after_or_before_the_word(req):
    assert req.unmet(camp(brief="Followers: 5,000 minimum")) == [CODE]
    assert req.unmet(camp(brief="minimum 1,000 followers")) == [CODE]


def test_the_realistic_briefs_of_the_spec_trigger_it(req):
    for brief in (
        "Earn $1 per 1,000 views. Requirements: minimum 1,000 followers on Instagram. Post 3 clips a week.",
        "Open to creators on TikTok and Reels. Accounts must have 10K+ followers. Payouts every Friday.",
        "Clip our streams! Your account must be at least 30 days old and have at least 500 subs.",
    ):
        assert req.unmet(camp(brief=brief)) == [CODE], brief


# ---- near misses: nothing is triggered
NEGATED = [
    "no follower minimum",
    "No follower minimum.",
    "No minimum followers required.",
    "no minimum followers required",
    "No minimum follower count.",
    "No minimum followers needed, everyone can join.",
    "Any account size welcome.",
    "any account size welcome",
    "Accounts of any size are welcome.",
    "No minimum account age.",
    "New accounts welcome, no minimum followers.",
]


@pytest.mark.parametrize("line", NEGATED, ids=lambda s: s[:34])
def test_a_negated_or_softened_minimum_triggers_nothing(req, line):
    assert req.unmet(camp(brief=line)) == []
    assert req.unmet(camp(brief=wrap(line))) == []
    assert req.unmet(camp(brief=line.upper())) == []


BARE_COUNTS = [
    "The creator has 2M followers.",
    "the creator has 2M followers",
    "Emiru has 3.5M followers and 1.2M subscribers.",
    "Grow your followers with every post.",
    "Gain 1,000 followers by posting daily.",
    "Join 50,000 subscribers who watch every week.",
    "Follow us for updates.",
    "Tag your followers in the comments.",
    "Show your followers the best moments.",
    "Her channel is loved by millions of subscribers.",
]


@pytest.mark.parametrize("line", BARE_COUNTS, ids=lambda s: s[:34])
def test_a_bare_follower_count_that_is_not_a_demand_triggers_nothing(req, line):
    assert req.unmet(camp(brief=line)) == []
    assert req.unmet(camp(brief=wrap(line))) == []
    assert req.unmet(camp(brief=spaced(line))) == []


VIEW_MINIMUMS = [
    "Min Views 10,000",
    "Min Views: 10,000.",
    "Minimum 10k views to get paid.",
    "minimum 10k views to get paid",
    "Minimum 1,000 views per clip.",
    "At least 5,000 views to qualify.",
    "Min. views: 1k",
    "10k+ views to be paid",
    "You need 1,000 views before a clip is paid.",
    "Minimum 1,000 views and 100 likes per clip.",
    "Required: 5,000 views per clip.",
]


@pytest.mark.parametrize("line", VIEW_MINIMUMS, ids=lambda s: s[:34])
def test_a_minimum_view_count_is_a_payout_threshold_not_an_account_minimum(req, line):
    assert req.unmet(camp(brief=line)) == []
    assert req.unmet(camp(brief=wrap(line))) == []
    assert req.unmet(camp(brief=line.upper())) == []


ZERO_MINIMUMS = [
    "Minimum 0 followers.",
    "minimum 0 followers",
    "Min. followers: 0",
    "Minimum followers: 0.",
    "0 followers minimum",
    "At least 0 subscribers.",
    "Minimum 0 subs.",
    "Min 0 followers, anyone can join.",
]


@pytest.mark.parametrize("line", ZERO_MINIMUMS, ids=lambda s: s[:34])
def test_a_minimum_of_zero_does_not_count(req, line):
    assert req.unmet(camp(brief=line)) == []
    assert req.unmet(camp(brief=wrap(line))) == []


def test_a_minimum_of_zero_is_not_confused_with_numbers_that_merely_contain_a_zero(req):
    for line in ("Minimum 10 followers.", "Minimum 100 followers.", "Minimum 1,000 followers."):
        assert req.unmet(camp(brief=line)) == [CODE], line
    assert req.unmet(camp(brief="Minimum 0 followers.")) == []


OTHER_MINIMUMS = [
    "Post at least 3 times a week.",
    "Videos must be at least 30 seconds long.",
    "Minimum clip length 15 seconds.",
    "Minimum 3 clips per week.",
    "Keep every clip posted for at least 30 days.",
    "The campaign stays open for at least 30 days.",
    "Minimum payout $50.",
    "Use your own account and post on Reels.",
    "Create an account on the site to see the odds.",
    "Footage from the last 30 days only.",
    "Minimum 2 hashtags per post.",
    "Older clips of the stream are fine to use.",
]


@pytest.mark.parametrize("line", OTHER_MINIMUMS, ids=lambda s: s[:34])
def test_minimums_that_are_not_about_the_account_trigger_nothing(req, line):
    assert req.unmet(camp(brief=line)) == []
    assert req.unmet(camp(brief=wrap(line))) == []


def test_a_clean_campaign_and_a_campaign_with_a_view_minimum_field_trigger_nothing(req):
    assert req.unmet(camp()) == []
    assert req.unmet(camp(min_views=10000)) == [], "the structured min_views field is not an account minimum"
    assert req.unmet(camp(brief="")) == [] and req.unmet(camp(brief=None)) == []


def test_a_view_minimum_next_to_a_follower_demand_does_not_hide_it_and_does_not_cause_it(req):
    both = "Min Views 10,000 and minimum 1,000 followers."
    assert req.unmet(camp(brief=both)) == [CODE]
    only_views = "Min Views 10,000. Grow your followers."
    assert req.unmet(camp(brief=only_views)) == []


def test_a_demand_for_followers_inside_a_negation_of_another_sentence_still_counts(req):
    brief = "No AI voiceover needed. Minimum 1,000 followers."
    assert req.unmet(camp(brief=brief)) == [CODE]


# ================================================================================================================
# 3. title, brief, extra_text, order, uniqueness
# ================================================================================================================
def test_the_code_is_found_in_the_title_the_brief_and_the_extra_text(req):
    assert req.unmet(camp(title="Podcast Clips: minimum 1,000 followers", brief=CLEAN_BRIEF)) == [CODE]
    assert req.unmet(camp(title="PODCAST CLIPS | MIN. 500 FOLLOWERS", brief=CLEAN_BRIEF)) == [CODE]
    assert req.unmet(camp(brief="Minimum 1,000 followers.")) == [CODE]
    assert req.unmet(camp(), extra_text="Minimum 1,000 followers.") == [CODE]
    assert req.unmet(camp(), extra_text="Your account must be at least 30 days old.") == [CODE]


def test_the_title_near_misses_trigger_nothing(req):
    for title in ("Min Views 10,000 Podcast Clips", "Grow Your Followers Challenge", "No Minimum Followers Clip Contest",
                  "Podcast Clips 2M Followers Creator"):
        assert req.unmet(camp(title=title)) == [], title


def test_extra_text_is_judged_by_the_same_rules_as_the_brief(req):
    for line in FOLLOWER_DEMANDS[:10] + AGE_DEMANDS[:3]:
        assert req.unmet(camp(), extra_text=line) == [CODE], line
    for line in NEGATED[:4] + BARE_COUNTS[:3] + VIEW_MINIMUMS[:3] + ZERO_MINIMUMS[:3] + OTHER_MINIMUMS[:3]:
        assert req.unmet(camp(), extra_text=line) == [], line


def test_an_empty_extra_text_gives_exactly_the_old_result(req):
    for brief in (CLEAN_BRIEF, "Minimum 1,000 followers.", "Official sound at 100% volume. Min Views 10,000.", None):
        c = camp(brief=brief)
        assert req.unmet(c, extra_text="") == req.unmet(c)
    assert req.unmet(camp(brief="Minimum 1,000 followers."), extra_text="") == [CODE]


def test_the_code_comes_after_every_other_code_whatever_the_text_order(req):
    brief = " ".join([
        "Minimum 1,000 followers.",
        "60%+ Tier 1 audience.",
        "Creative AI videos where TapCap is the star of the story.",
        '"Lola Lee by Rare Americans" in every caption.',
        "Twitch.tv/skiimasktimmy overlay on every clip.",
        "Post on a dedicated account.",
        "Official sound at 100% volume.",
    ])  # written in the reverse of the fixed order
    assert req.unmet(camp(brief=brief, kind="music")) == ORDER


def test_it_follows_audience_requirement_and_comes_alone_with_a_clean_rest(req):
    assert req.unmet(camp(brief="Minimum 1,000 followers. 60%+ Tier 1 audience.")) == ["audience_requirement", CODE]
    assert req.unmet(camp(brief="Official sound at 100% volume. Minimum 1,000 followers.")) == ["required_sound", CODE]
    assert req.unmet(camp(brief="Minimum 1,000 followers. Post on a dedicated account.")) == ["dedicated_account", CODE]
    assert req.unmet(camp(brief="Minimum 1,000 followers.", kind="music")) == ["music_campaign", CODE]


def test_the_code_is_never_repeated_however_often_the_wording_appears(req):
    brief = " ".join(["Minimum 1,000 followers. Accounts must be at least 30 days old. At least 500 subs."] * 3)
    assert req.unmet(camp(title="Min. 500 Followers Clips", brief=brief), extra_text=brief) == [CODE]


def test_extra_text_and_brief_codes_merge_in_the_fixed_order(req):
    c = camp(brief="Minimum 1,000 followers.")
    assert req.unmet(c, extra_text="Official sound at 100% volume.") == ["required_sound", CODE]
    assert req.unmet(camp(brief="Official sound at 100% volume."), extra_text="Minimum 1,000 followers.") == \
        ["required_sound", CODE]


def test_the_checker_stays_pure_for_the_new_code(req, guards):
    c = camp(brief="Minimum 1,000 followers.")
    first = req.unmet(c)
    first.append("tampered")
    assert req.unmet(c) == [CODE]
    assert guards.net == [] and guards.proc == []


# ================================================================================================================
# 4. the scoring gate, campaign_block, the status text
# ================================================================================================================
def test_the_scoring_gate_zeroes_the_campaign_with_the_new_reason(cfg):
    assert scored(cfg).score > 0, "control: the same campaign without the line scores"
    c = scored(cfg, brief_text=wrap("Minimum 1,000 followers."))
    assert c.score == 0.0, c.score_factors
    assert c.score_factors["gated"] is True
    assert req_reasons(c) == ["requirements_unmet:account_minimum"]
    assert "requirements_unmet:account_minimum" in c.score_factors["gate_reasons"]


@pytest.mark.parametrize("line", [FOLLOWER_DEMANDS[0], FOLLOWER_DEMANDS[7], FOLLOWER_DEMANDS[17], AGE_DEMANDS[0],
                                  AGE_DEMANDS[4]], ids=lambda s: s[:26])
def test_each_wording_gates_the_score(cfg, line):
    c = scored(cfg, brief_text=wrap(line))
    assert c.score == 0.0 and req_reasons(c) == ["requirements_unmet:account_minimum"]


@pytest.mark.parametrize("line", [NEGATED[0], NEGATED[3], BARE_COUNTS[0], VIEW_MINIMUMS[0], VIEW_MINIMUMS[2],
                                  ZERO_MINIMUMS[0]], ids=lambda s: s[:26])
def test_a_near_miss_does_not_gate_the_score(cfg, line):
    c = scored(cfg, brief_text=wrap(line))
    assert c.score > 0 and not c.score_factors.get("gated") and req_reasons(c) == []


def test_the_gate_lists_the_new_reason_after_the_other_requirement_reasons(cfg):
    c = scored(cfg, brief_text="Minimum 1,000 followers. 60%+ Tier 1 audience. Official sound at 100% volume.")
    assert req_reasons(c) == ["requirements_unmet:required_sound", "requirements_unmet:account_minimum"], \
        "the audience rule is a warning only and has no gate"
    assert len(c.score_factors["gate_reasons"]) == len(set(c.score_factors["gate_reasons"]))


def test_the_gate_joins_the_other_hard_gates(cfg):
    c = scored(cfg, brief_text="Minimum 1,000 followers.", cpm_by_platform={})
    assert c.score == 0.0
    assert "no_payout_rate" in c.score_factors["gate_reasons"]
    assert "requirements_unmet:account_minimum" in c.score_factors["gate_reasons"]


def put(world, brief: str, cid: str = CID, status: str = "picked", **over):
    return world.podcast(cid, f"Podcast {cid}", status=status, brief=brief, ends_at=FAR_END, **over)


def stored_campaign(world, cid: str = CID):
    from autoclip import db

    return db.get_campaign(world.env.conn, cid)


def block(world, loop, cid: str = CID):
    return loop.campaign_block(world.env.conn, stored_campaign(world, cid), NOW)


def test_campaign_block_names_the_code(world, loop):
    put(world, "Clip the podcast. Minimum 1,000 followers.")
    assert block(world, loop) == "requirements: account_minimum"
    put(world, "Clip the podcast. Accounts must be at least 30 days old.", cid="cr-age")
    assert block(world, loop, "cr-age") == "requirements: account_minimum"


@pytest.mark.parametrize("line", [NEGATED[0], BARE_COUNTS[0], VIEW_MINIMUMS[0], VIEW_MINIMUMS[2], ZERO_MINIMUMS[0],
                                  OTHER_MINIMUMS[0]], ids=lambda s: s[:26])
def test_campaign_block_stays_open_for_the_near_misses(world, loop, line):
    put(world, f"Clip the podcast. {line}")
    assert block(world, loop) is None


def test_campaign_block_lists_it_after_the_other_codes(world, loop):
    put(world, "Minimum 1,000 followers. Official sound at 100% volume. Post on a dedicated account.")
    assert block(world, loop) == "requirements: required_sound, dedicated_account, account_minimum"


@pytest.mark.parametrize("status", ["new", "open", "picked", "joined"])
def test_the_block_does_not_depend_on_the_status(world, loop, status):
    put(world, "Clip the podcast. Minimum 1,000 followers.", status=status)
    assert block(world, loop) == "requirements: account_minimum"


def test_the_requirement_comes_before_the_live_sound_flag(world, loop):
    from autoclip import db
    from conftest import iso

    put(world, "Clip the podcast. Minimum 1,000 followers.")
    db.kv_set(world.env.conn, f"requires_sound:{CID}", iso(NOW - timedelta(hours=2)))
    assert block(world, loop) == "requirements: account_minimum"


def test_the_status_report_shows_the_block_text(world):
    put(world, "Clip the podcast. Minimum 1,000 followers.", cid="cr-a")
    put(world, "Clip the podcast. Accounts must be at least 30 days old. Official sound at 100% volume.", cid="cr-b")
    put(world, "Clip the podcast. Min Views 10,000. The creator has 2M followers.", cid="cr-c")
    got = {e["id"]: e["blocked"] for e in world.tick()["campaigns"]}
    assert got == {"cr-a": "requirements: account_minimum", "cr-b": "requirements: required_sound, account_minimum",
                   "cr-c": ""}


# ================================================================================================================
# 5. the post stage and the heavy picker leave a blocked campaign alone
# ================================================================================================================
def test_a_ready_clip_of_a_campaign_with_an_account_minimum_is_never_posted(world):
    put(world, "Clip the podcast. Minimum 1,000 followers.", cid="cr-min")
    world.clip("cr-min", "a")
    assert world.stage("ig1")["action"] == "skip"
    put(world, "Clip the podcast. Minimum 1,000 views per clip.", cid="cr-ok")
    ok = world.clip("cr-ok", "a")
    res = world.stage("ig1")
    assert res["action"] == "would_post" and int(res["clip"]) == ok, "control: a view minimum is not a block"


def test_such_a_campaign_is_not_joined_while_another_one_is(world, loop):
    from test_join_gate_nospeech import job_cid, use_settings

    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    for cid, brief, score in (("cr-min", "Clip the podcast. Minimum 1,000 followers.", 90.0),
                              ("cr-fine", "Clip the podcast. Min Views 10,000.", 40.0)):
        put(world, brief, cid=cid, status="open")
        world.env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (score, cid))
    world.env.conn.commit()
    job = loop.pick_heavy_job(world.env.conn, world.env.cfg, NOW)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine"


# ================================================================================================================
# 6. the code arriving only through a linked rule page
# ================================================================================================================
LINK = "https://reachclipping.com/Emiru"
PAGE_RULES = ("Clipping rules for the Emiru campaign. Post your clips on Instagram Reels or YouTube Shorts. Every clip "
              "must be under 90 seconds and carry your own captions. Payments are made every Friday for approved "
              "clips. Do not repost clips made by other clippers and do not use footage older than 30 days.")


def html_page(extra: str = "", head_extra: str = "") -> str:
    return ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"UTF-8\"><title>Emiru Clipping Campaign</title>"
            "<style>body{font-family:sans-serif}</style>" + head_extra +
            "<script>window.dataLayer=[];</script></head><body><nav><a href=\"/\">Home</a></nav><main><h1>Rules</h1>"
            f"<p>{PAGE_RULES}</p>{extra}</main><footer>&copy; Reach</footer></body></html>")


def read_page(world, body: str, cid: str = CID) -> None:
    rulelinks = importlib.import_module("autoclip.rulelinks")
    rulelinks.refresh(world.env.conn, stored_campaign(world, cid), NOW, get=lambda url: (200, body))


def test_a_minimum_stated_only_on_the_linked_page_blocks_like_one_in_the_brief(world, loop):
    put(world, f"Clip the podcast. Rules & Requirements: {LINK}")
    read_page(world, html_page("<p>Accounts must have at least 1,000 followers to join.</p>"))
    assert block(world, loop) == "requirements: account_minimum"


def test_an_age_minimum_on_the_linked_page_blocks_too(world, loop):
    put(world, f"Clip the podcast. Rules: {LINK}")
    read_page(world, html_page("<p>Your account must be at least 30 days old.</p>"))
    assert block(world, loop) == "requirements: account_minimum"


def test_the_requirements_helper_sees_the_page_text_through_extra_text(world, req):
    put(world, f"Clip the podcast. Rules: {LINK}")
    read_page(world, html_page("<ul><li>Min. 500 followers</li></ul>"))
    rulelinks = importlib.import_module("autoclip.rulelinks")
    c = stored_campaign(world)
    text = rulelinks.text(world.env.conn, c)
    assert req.unmet(c) == [], "the brief alone is clean"
    assert req.unmet(c, extra_text=text) == [CODE]


def test_a_clean_page_a_view_minimum_or_a_bare_count_on_the_page_do_not_block(world, loop):
    put(world, f"Clip the podcast. Rules: {LINK}")
    read_page(world, html_page("<p>Min Views 10,000 to get paid. The creator has 2M followers. No minimum followers.</p>"))
    assert block(world, loop) is None


def test_a_minimum_only_inside_a_script_or_style_block_of_the_page_does_not_block(world, loop):
    put(world, f"Clip the podcast. Rules: {LINK}")
    hidden = ("<script>var rule = 'Minimum 1,000 followers';</script>"
              "<style>.r:after{content:'Accounts must be at least 30 days old'}</style>")
    read_page(world, html_page(head_extra=hidden))
    assert block(world, loop) is None


def test_the_page_minimum_shows_in_the_status_blocked_text(world):
    put(world, f"Clip the podcast. Rules: {LINK}")
    read_page(world, html_page("<p>Minimum 2k subscribers.</p>"))
    (e,) = world.tick()["campaigns"]
    assert e["blocked"] == "requirements: account_minimum"
    assert e["rule_links"] == [{"url": LINK, "status": "ok"}]


def test_an_unread_page_blocks_with_the_link_reason_not_this_code(world, loop):
    put(world, f"Clip the podcast. Rules: {LINK}")
    assert block(world, loop) == f"rules link not read: {LINK}"


def test_a_page_minimum_comes_after_a_brief_code_in_the_reason(world, loop):
    put(world, f"Official sound at 100% volume. Rules: {LINK}")
    read_page(world, html_page("<p>Minimum 1,000 followers.</p>"))
    assert block(world, loop) == "requirements: required_sound, account_minimum"
