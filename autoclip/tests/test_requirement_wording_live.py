"""Requirement wordings seen live (spec-member.md, Part 4).

Written from the spec and the public contract only: autoclip.requirements (unmet, CODES, describe),
autoclip.loop.campaign_block and autoclip.rulelinks. Nothing here reads the implementation.

  4.1 `account_minimum` is also produced by a number with a decimal and a suffix (2.5k, 2.5K, 1.5m), by
      "<number> follower requirement", "<number> followers requirement", "follower requirement: <number>",
      "follower minimum of <number>", and by short structured lines of a requirements list ("Followers: 2,500",
      "Minimum followers 2.5K", "2.5K+ followers", "Min followers: 1,000", "Subscribers: 1,000+"). Every near miss of
      the older suite (view minimums, negated minimums, a bare "the creator has 2M followers", a minimum of 0) stays
      negative, and so do the same shapes with a view count, a zero, or a statement about the creator.
  4.2 `required_overlay` is also produced by a demanded watermark and not by a ban on watermarks.
  4.3 `ai_generated` is not produced by a ban or a warning, and still is produced by a demand for AI made videos.

Every wording is checked bare, inside a longer brief, inside a requirements list on separate lines, collapsed to one
line the way the member page text is (whitespace collapsed), in upper and lower case, and with every space turned into
a line break. Each positive has its negative twin.

Assumptions where the spec is open (marked ASSUMPTION where used):
  * "AI-generated videos only." (with a hyphen) is a demand like the older "AI generated videos only.";
  * a brief that holds both a demand for AI made videos and a ban line is still a demand.
"""
from __future__ import annotations

import importlib

import pytest

from conftest import make_campaign
from test_account_minimum import (AGE_DEMANDS, BARE_COUNTS, FOLLOWER_DEMANDS, FOLLOWER_FLOORS, NEGATED, OTHER_MINIMUMS,
                                  VIEW_MINIMUMS, ZERO_MINIMUMS, assert_follower_floor)

ACCOUNT = "account_minimum"
OVERLAY = "required_overlay"
LOGO = "required_logo"
AI = "ai_generated"
CLEAN_TITLE = "Clip the Daily Podcast"
CLEAN_BRIEF = "Clip the best moments of the podcast episode and add captions."
FAR_END = "2027-06-30T00:00:00+00:00"
PUBLIC_NOTICE = "Creator requirements: 1 requirement, visible once you join"
# the sentence the Marathon Symbiosis campaign refused six clips with (quoted in the spec)
LIVE_REFUSAL = ("page doesnt meet the 2.5k follower requirement and hasn't been approved by a CI admin for this "
                "campaign")


@pytest.fixture
def req():
    return importlib.import_module("autoclip.requirements")


def camp(title: str = CLEAN_TITLE, brief: str | None = CLEAN_BRIEF, kind: str = "clipping", **over):
    return make_campaign(title=title, brief_text=brief, kind=kind, **over)


def wrap(line: str) -> str:
    """A realistic brief around one line (the sentences around it trigger nothing)."""
    return f"Earn $2 per 1,000 views clipping the podcast. {line} Post on Reels or Shorts."


def as_list(line: str) -> str:
    """A requirements list as the campaign page prints it, one requirement per line."""
    return f"Creator requirements:\n- {line}\n- Post 3 clips a week on Reels or Shorts.\n"


def collapsed(line: str) -> str:
    """The same list with the whitespace collapsed, the way the member page text is stored."""
    return " ".join(as_list(line).split())


def spaced(text: str) -> str:
    return text.replace(" ", " \n  ")


def shapes(line: str) -> dict[str, str]:
    return {
        "bare": line,
        "wrapped": wrap(line),
        "list": as_list(line),
        "collapsed": collapsed(line),
        "upper": line.upper(),
        "lower": line.lower(),
        "spaced": spaced(line),
        "wrapped spaced": wrap(spaced(line)),
        "padded": "  \n" + line + "\n\n  ",
    }


def assert_codes(req, line: str, expected: list[str], skip: tuple[str, ...] = ()) -> None:
    for name, text in shapes(line).items():
        if name in skip:
            continue
        assert req.unmet(camp(brief=text)) == expected, f"{name}: {text!r}"


def assert_floor_in_every_shape(req, line: str, expected_floor: int, skip: tuple[str, ...] = ()) -> None:
    for name, text in shapes(line).items():
        if name in skip:
            continue
        assert_follower_floor(req, camp(brief=text), expected_floor, label=f"{name}: {text!r}")


# ================================================================================================================
# 4.1 account_minimum
# ================================================================================================================
DECIMAL_SUFFIX = [
    "Minimum 2.5k followers.",
    "Minimum 2.5K followers.",
    "minimum 2.5k followers",
    "Minimum of 2.5K followers.",
    "Minimum 1.5m followers.",
    "Minimum 1.5M followers",
    "At least 2.5k subscribers.",
    "at least 1.5m subscribers",
    "Min 2.5k followers.",
    "You need 2.5k followers to join.",
    "Accounts must have 2.5K followers.",
    "2.5k+ followers",
    "1.5m+ followers",
    "2.5k followers or more.",
    "Followers: 2.5k minimum.",
]
FOLLOWER_REQUIREMENT = [
    "2.5k follower requirement",
    "2.5K follower requirement.",
    "2,500 follower requirement",
    "2500 follower requirement",
    "10k follower requirement",
    "1.5m follower requirement",
    "2.5k followers requirement",
    "2,500 followers requirement.",
    "5,000 followers requirement",
    "follower requirement: 2,500",
    "Follower requirement: 2,500.",
    "follower requirement: 2.5k",
    "Follower requirement: 2.5K",
    "follower requirement: 10000",
    "followers requirement: 5,000",
    "follower minimum of 2,500",
    "Follower minimum of 2,500.",
    "follower minimum of 2.5k",
    "Follower minimum of 2.5K.",
    "follower minimum of 10,000",
    "followers minimum of 5,000",
]
STRUCTURED = [
    "Followers: 2,500",
    "Followers: 2,500.",
    "Followers: 2500",
    "followers: 2,500",
    "Followers: 2.5K",
    "Minimum followers 2.5K",
    "Minimum followers 2.5K.",
    "minimum followers 2,500",
    "Minimum followers 1,000",
    "2.5K+ followers",
    "2.5k+ followers",
    "2,500+ followers",
    "2500+ followers",
    "Min followers: 1,000",
    "Min followers: 1,000.",
    "min followers: 2.5k",
    "Subscribers: 1,000+",
    "Subscribers: 1,000",
    "subscribers: 1000",
    "Subscribers: 5k",
]
LIVE_SENTENCES = [
    LIVE_REFUSAL,
    "Your " + LIVE_REFUSAL,
    "Your page doesnt meet the 2.5k follower requirement.",
    "Your page doesn't meet the 2.5k follower requirement and hasn't been approved by a CI admin for this campaign.",
]
POSITIVE = DECIMAL_SUFFIX + FOLLOWER_REQUIREMENT + STRUCTURED + LIVE_SENTENCES

POSITIVE_FLOORS: dict[str, int] = {
    "Minimum 2.5k followers.": 2500,
    "Minimum 2.5K followers.": 2500,
    "minimum 2.5k followers": 2500,
    "Minimum of 2.5K followers.": 2500,
    "Minimum 1.5m followers.": 1500000,
    "Minimum 1.5M followers": 1500000,
    "At least 2.5k subscribers.": 2500,
    "at least 1.5m subscribers": 1500000,
    "Min 2.5k followers.": 2500,
    "You need 2.5k followers to join.": 2500,
    "Accounts must have 2.5K followers.": 2500,
    "2.5k+ followers": 2500,
    "1.5m+ followers": 1500000,
    "2.5k followers or more.": 2500,
    "Followers: 2.5k minimum.": 2500,
    "2.5k follower requirement": 2500,
    "2.5K follower requirement.": 2500,
    "2,500 follower requirement": 2500,
    "2500 follower requirement": 2500,
    "10k follower requirement": 10000,
    "1.5m follower requirement": 1500000,
    "2.5k followers requirement": 2500,
    "2,500 followers requirement.": 2500,
    "5,000 followers requirement": 5000,
    "follower requirement: 2,500": 2500,
    "Follower requirement: 2,500.": 2500,
    "follower requirement: 2.5k": 2500,
    "Follower requirement: 2.5K": 2500,
    "follower requirement: 10000": 10000,
    "followers requirement: 5,000": 5000,
    "follower minimum of 2,500": 2500,
    "Follower minimum of 2,500.": 2500,
    "follower minimum of 2.5k": 2500,
    "Follower minimum of 2.5K.": 2500,
    "follower minimum of 10,000": 10000,
    "followers minimum of 5,000": 5000,
    "Followers: 2,500": 2500,
    "Followers: 2,500.": 2500,
    "Followers: 2500": 2500,
    "followers: 2,500": 2500,
    "Followers: 2.5K": 2500,
    "Minimum followers 2.5K": 2500,
    "Minimum followers 2.5K.": 2500,
    "minimum followers 2,500": 2500,
    "Minimum followers 1,000": 1000,
    "2.5K+ followers": 2500,
    "2.5k+ followers": 2500,
    "2,500+ followers": 2500,
    "2500+ followers": 2500,
    "Min followers: 1,000": 1000,
    "Min followers: 1,000.": 1000,
    "min followers: 2.5k": 2500,
    "Subscribers: 1,000+": 1000,
    "Subscribers: 1,000": 1000,
    "subscribers: 1000": 1000,
    "Subscribers: 5k": 5000,
    LIVE_REFUSAL: 2500,
    "Your " + LIVE_REFUSAL: 2500,
    "Your page doesnt meet the 2.5k follower requirement.": 2500,
    "Your page doesn't meet the 2.5k follower requirement and hasn't been approved by a CI admin for this campaign.": 2500,
}

LIVE_NUMBER_VALUES = {
    "2.5k": 2500, "2.5K": 2500, "1.5m": 1500000, "1.5M": 1500000,
    "2,500": 2500, "2500": 2500, "10k": 10000, "1m": 1000000,
}


@pytest.mark.parametrize("line", POSITIVE, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(POSITIVE)])
def test_a_live_follower_minimum_wording_triggers_exactly_account_minimum_in_every_shape(req, line):
    assert_floor_in_every_shape(req, line, POSITIVE_FLOORS[line])


@pytest.mark.parametrize("line", ["Minimum 2.5k followers.", "2.5k follower requirement", "Followers: 2,500",
                                  "2.5K+ followers", "Subscribers: 1,000+"])
def test_the_wording_is_found_in_the_title_too(req, line):
    floor = POSITIVE_FLOORS[line]
    title = f"Podcast Clipping | {line}"
    assert req.unmet(camp(title=title, brief=CLEAN_BRIEF)) == []
    assert req.follower_floor(title) == floor
    assert_follower_floor(req, camp(brief=title), floor, label=f"title:{line}")


@pytest.mark.parametrize("number", list(LIVE_NUMBER_VALUES))
def test_every_number_shape_counts_in_every_new_sentence_form(req, number):
    floor = LIVE_NUMBER_VALUES[number]
    for form in (f"{number} follower requirement", f"{number} followers requirement", f"follower requirement: {number}",
                 f"follower minimum of {number}", f"Followers: {number}", f"{number}+ followers",
                 f"Minimum followers {number}", f"Min followers: {number}", f"Subscribers: {number}",
                 f"{number}+ subscribers"):
        assert_follower_floor(req, camp(brief=wrap(form)), floor, label=f"wrap:{form}")
        assert_follower_floor(req, camp(brief=as_list(form)), floor, label=f"list:{form}")


def test_the_live_marathon_brief_with_the_member_page_wording_is_blocked(req):
    brief = ("Earn $1.80 per 1,000 verified views clipping official Bungie footage for Marathon: Symbiosis. Build hype "
             f"for the December 8 update. {PUBLIC_NOTICE}.")
    c = camp(brief=brief)
    assert req.unmet(c) == [], "the public page alone shows no rule: nothing is unmet"
    assert req.follower_floor(brief) == 0
    for extra in (
        LIVE_REFUSAL,
        "Creator requirements: 1 requirement Followers: 2,500",
        "Creator requirements: 1 requirement 2.5K+ followers",
    ):
        assert_follower_floor(req, c, 2500, extra_text=extra, label=f"marathon:{extra[:30]}")


def test_the_public_notice_that_the_requirements_are_visible_once_you_join_triggers_nothing(req):
    for text in (PUBLIC_NOTICE, PUBLIC_NOTICE + ".", f"Rewards. {PUBLIC_NOTICE}. Post on Reels.", PUBLIC_NOTICE.upper(),
                 spaced(PUBLIC_NOTICE), "Creator requirements: 1 requirement", "Creator requirements: 2 requirements"):
        assert req.unmet(camp(brief=text)) == [], text
        assert req.unmet(camp(), extra_text=text) == [], text


# ---- near misses of the new shapes
NEW_NEAR_MISSES = [
    # a minimum of zero in the new shapes
    "Followers: 0",
    "Min followers: 0",
    "Minimum followers 0",
    "0 follower requirement",
    "follower requirement: 0",
    "follower minimum of 0",
    "Subscribers: 0+",
    "0+ followers",
    # the same shapes about views, likes and other counts
    "Views: 2,500",
    "Min Views: 2,500",
    "Minimum views 2.5K",
    "2.5K+ views",
    "2.5k view requirement",
    "view requirement: 2,500",
    "view minimum of 2,500",
    "Minimum 2.5k views per clip.",
    "Likes: 2,500",
    "Comments: 2.5k",
    "Posts: 2,500",
    # a statement about the creator, a promise or a goal
    "The creator has 2.5M followers.",
    "She has 1.5m subscribers and 2.5k comments.",
    "Gain 2.5k followers by posting daily.",
    "Grow to 2.5k followers with every clip.",
    "Join 1.5m subscribers who watch every week.",
    # nothing demanded
    "No follower requirement.",
    "There is no follower requirement, everyone can join.",
    "No minimum followers, any size is welcome.",
]


@pytest.mark.parametrize("line", NEW_NEAR_MISSES, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(NEW_NEAR_MISSES)])
def test_a_near_miss_of_a_new_shape_triggers_nothing_in_every_shape(req, line):
    assert_codes(req, line, [])
    for name, text in shapes(line).items():
        assert req.follower_floor(text) == 0, f"{name}: {text!r}"


def test_the_older_follower_and_age_demands_still_trigger_exactly_account_minimum(req):
    for line in FOLLOWER_DEMANDS:
        floor = FOLLOWER_FLOORS[line]
        assert_follower_floor(req, camp(brief=line), floor, label=f"old-bare:{line}")
        assert_follower_floor(req, camp(brief=wrap(line)), floor, label=f"old-wrap:{line}")
    for line in AGE_DEMANDS:
        assert req.unmet(camp(brief=line)) == [ACCOUNT], line
        assert req.unmet(camp(brief=wrap(line))) == [ACCOUNT], line


def test_every_older_near_miss_still_triggers_nothing(req):
    for group in (NEGATED, BARE_COUNTS, VIEW_MINIMUMS, ZERO_MINIMUMS, OTHER_MINIMUMS):
        for line in group:
            for text in (line, wrap(line), line.upper()):
                assert req.unmet(camp(brief=text)) == [], text
                assert req.follower_floor(text) == 0, text


def test_a_view_minimum_does_not_hide_a_new_follower_wording_and_does_not_cause_it(req):
    assert_follower_floor(req, camp(brief="Min Views 10,000 and a 2.5k follower requirement."), 2500, label="views+2.5k")
    only_views = "Min Views 10,000. Views: 2,500. Grow your followers."
    assert req.unmet(camp(brief=only_views)) == []
    assert req.follower_floor(only_views) == 0


def test_several_wordings_of_one_minimum_give_the_code_once(req):
    brief = "Followers: 2,500. Minimum followers 2.5K. 2.5K+ followers. Your 2.5k follower requirement. Min followers: 1,000."
    assert_follower_floor(req, camp(brief=brief), 2500, label="several-wordings")


def test_account_minimum_stays_after_the_other_codes_with_the_new_wordings(req):
    brief = f"Followers: 2,500. 60%+ Tier 1 audience. {LIVE_REFUSAL}. Post on a dedicated account. Official sound at 100% volume."
    assert_follower_floor(
        req,
        camp(brief=brief),
        2500,
        expected_unmet=["required_sound", "dedicated_account", "audience_requirement"],
        label="other-codes-follower",
    )
    assert req.unmet(camp(brief=brief + " Account must be at least 30 days old.")) == [
        "required_sound", "dedicated_account", "audience_requirement", ACCOUNT
    ]


def test_a_clean_brief_with_a_live_public_notice_is_still_clean(req):
    brief = ("Earn $1.80 per 1,000 verified views clipping official Bungie footage for Marathon: Symbiosis. Build hype "
             "for the December 8 update and free week by featuring Expedition PvE, Bishop, new gear, 3v3 Deathmatch, "
             f"developer insights, and squad gameplay. {PUBLIC_NOTICE}")
    assert req.unmet(camp(brief=brief)) == []
    assert req.unmet(camp(brief=spaced(brief))) == []


# ================================================================================================================
# 4.2 required_overlay: a demanded watermark
# ================================================================================================================
WATERMARK_DEMANDS = [
    "ADD @lordkebun WATERMARK TO EVERY VIDEO",
    "ADD @lordkebun WATERMARK TO EVERY VIDEO.",
    "Add @lordkebun watermark to every video.",
    "must have the Podcast watermark provided clearly visible",
    "Must have the Podcast watermark provided clearly visible.",
    "You must have the Podcast watermark provided clearly visible on every clip.",
    "watermark is required",
    "Watermark is required.",
    "The watermark is required.",
    "A watermark is required on every clip.",
    "use the provided watermark on all clips",
    "Use the provided watermark on all clips.",
    "You must use the provided watermark on all clips.",
]


@pytest.mark.parametrize("line", WATERMARK_DEMANDS, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(WATERMARK_DEMANDS)])
def test_a_demanded_watermark_triggers_exactly_required_overlay_in_every_shape(req, line):
    assert_codes(req, line, [OVERLAY])


WATERMARK_BANS = [
    "no watermarks",
    "No watermarks.",
    "No watermarks allowed.",
    "do not add a watermark",
    "Do not add a watermark.",
    "Do NOT add a watermark on the clips.",
    "remove any watermark",
    "Remove any watermark.",
    "Remove any watermark from the footage.",
    "watermarks from other apps are not allowed",
    "Watermarks from other apps are not allowed.",
    "no TikTok watermark",
    "No TikTok watermark.",
    "No TikTok watermark on the clip.",
]


@pytest.mark.parametrize("line", WATERMARK_BANS, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(WATERMARK_BANS)])
def test_a_ban_on_watermarks_triggers_nothing_in_every_shape(req, line):
    assert_codes(req, line, [])


def test_a_ban_on_watermarks_does_not_hide_a_demanded_one_and_the_ban_alone_stays_clean(req):
    both = "No TikTok watermark. ADD @lordkebun WATERMARK TO EVERY VIDEO. Remove any watermark from the footage."
    assert req.unmet(camp(brief=both)) == [OVERLAY]
    assert req.unmet(camp(brief="No TikTok watermark. Remove any watermark from the footage. Do not add a watermark.")) == []


def test_the_older_overlay_demands_and_near_misses_are_unchanged(req):
    assert req.unmet(camp(brief=wrap("Our logo overlay must be on every clip."))) == [LOGO]
    for line in ("Twitch.tv/someone overlay on every video.",
                 "Twitch.tv/skiimasktimmy overlay on every clip."):
        assert req.unmet(camp(brief=wrap(line))) == [OVERLAY], line
    for line in ("No editing, cropping, captions or overlays allowed.", "Feel free to add text overlays.",
                 "Add a text hook over the first seconds."):
        assert req.unmet(camp(brief=wrap(line))) == [], line


def test_a_demanded_watermark_keeps_the_fixed_order_among_the_codes(req):
    brief = "Followers: 2,500. 60%+ Tier 1 audience. watermark is required. Post on a dedicated account."
    assert_follower_floor(
        req,
        camp(brief=brief),
        2500,
        expected_unmet=["dedicated_account", OVERLAY, "audience_requirement"],
        label="watermark-order-follower",
    )
    assert req.unmet(camp(brief=brief + " Account must be at least 30 days old.")) == [
        "dedicated_account", OVERLAY, "audience_requirement", ACCOUNT
    ]


# ================================================================================================================
# 4.3 ai_generated: a ban is not a demand
# ================================================================================================================
AI_BANS = [
    "AI-generated videos are not allowed",
    "AI-generated videos are not allowed.",
    "AI generated videos are not allowed.",
    "No AI content",
    "No AI content.",
    "Botting views, AI-generated content, or any attempt to game the system removes you from every campaign.",
    "Botting views, AI generated content, or any attempt to game the system removes you from every campaign",
]


@pytest.mark.parametrize("line", AI_BANS, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(AI_BANS)])
def test_a_ban_or_warning_about_ai_content_triggers_nothing_in_every_shape(req, line):
    assert_codes(req, line, [])


AI_DEMANDS = [
    "Creative AI videos where TapCap is the star of the story.",
    "Creative AI videos where Nova is the star of the story.",
    "creative ai videos where nova is the star of the story",
    "AI generated videos only.",
    "AI generated videos only",
    "AI-generated videos only.",   # ASSUMPTION: the hyphen does not change a demand
]


@pytest.mark.parametrize("line", AI_DEMANDS, ids=[f"{i:02d}-{s[:32]}" for i, s in enumerate(AI_DEMANDS)])
def test_a_demand_for_ai_made_videos_still_triggers_exactly_ai_generated_in_every_shape(req, line):
    assert_codes(req, line, [AI])


def test_a_ban_line_does_not_hide_a_demand_in_the_same_brief_and_the_ban_alone_stays_clean(req):
    ban = "Botting views, AI-generated content, or any attempt to game the system removes you from every campaign."
    assert req.unmet(camp(brief="Creative AI videos where Nova is the star of the story. " + ban)) == [AI]
    assert req.unmet(camp(brief=ban + " No AI content. AI-generated videos are not allowed.")) == []


def test_the_older_ai_near_misses_are_unchanged(req):
    for line in ("No AI voiceover needed.", "Clip the demo of an AI that makes games.",
                 "Show how the AI assistant answers questions."):
        assert req.unmet(camp(brief=wrap(line))) == [], line


def test_a_ban_on_ai_content_leaves_the_other_codes_alone(req):
    brief = "No AI content. Post on a dedicated account. Followers: 2,500."
    assert_follower_floor(req, camp(brief=brief), 2500, expected_unmet=["dedicated_account"], label="ai-ban-follower")
    assert req.unmet(camp(brief=brief + " Account must be at least 30 days old.")) == ["dedicated_account", ACCOUNT]


# ================================================================================================================
# the codes of the new wordings reach campaign_block, with the rule link and member text as extra text
# ================================================================================================================
@pytest.fixture
def env(make_env, monkeypatch, public):
    from loopkit import loop_accounts, neutralize_stages
    from test_join_gate_nospeech import use_settings

    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=10, clip_buffer=8)
    return e


def put(env, cid: str, brief: str, status: str = "picked"):
    from loopkit import pick_campaign

    c = make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=f"Podcast Show {cid}",
                      brief_text=brief, ends_at=FAR_END, platforms=["instagram", "youtube"],
                      cpm_by_platform={"instagram": 3.0, "youtube": 3.0})
    pick_campaign(env, c, status=status)
    return c


@pytest.mark.parametrize("line, code", [
    (LIVE_REFUSAL, ACCOUNT),
    ("Followers: 2,500", ACCOUNT),
    ("2.5K+ followers", ACCOUNT),
    ("ADD @lordkebun WATERMARK TO EVERY VIDEO", OVERLAY),
    ("watermark is required", OVERLAY),
])
def test_a_campaign_with_a_new_wording_in_its_brief_is_blocked_with_that_code(env, req, line, code):
    from autoclip import db, loop

    put(env, "cr-new", f"{CLEAN_BRIEF} {line}")
    put(env, "cr-clean", CLEAN_BRIEF)
    stored = db.get_campaign(env.conn, "cr-new")
    if code == ACCOUNT:
        assert loop.campaign_block(env.conn, stored, None) is None
        assert_follower_floor(req, stored, 2500, label=f"block-foll:{line}")
    else:
        assert loop.campaign_block(env.conn, stored, None) == f"requirements: {code}"
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-clean"), None) is None, "control"


@pytest.mark.parametrize("line", ["No TikTok watermark.", "Do not add a watermark.", "No AI content.",
                                  "AI-generated videos are not allowed.", "Followers: 0"])
def test_a_campaign_with_only_a_ban_or_a_zero_in_its_brief_is_not_blocked(env, req, line):
    from autoclip import db, loop

    put(env, "cr-ban", f"{CLEAN_BRIEF} {line}")
    put(env, "cr-demand", f"{CLEAN_BRIEF} Account must be at least 30 days old.")
    put(env, "cr-foll", f"{CLEAN_BRIEF} Followers: 2,500")
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-ban"), None) is None
    assert req.follower_floor(f"{CLEAN_BRIEF} {line}") == 0
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-demand"), None) == f"requirements: {ACCOUNT}", \
        "control: an account-age demand still blocks the campaign"
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-foll"), None) is None
    assert_follower_floor(req, db.get_campaign(env.conn, "cr-foll"), 2500, label="control-foll-2500")


def test_a_new_wording_found_only_on_a_linked_rule_page_blocks_the_campaign(env, req):
    from autoclip import db, loop, rulelinks
    from conftest import MIDDAY
    from test_rule_links import EMIRU, RULES_TEXT, ok_get, page

    put(env, "cr-link", f"{CLEAN_BRIEF} Rules: {EMIRU}")
    campaign = db.get_campaign(env.conn, "cr-link")
    rulelinks.refresh(env.conn, campaign, MIDDAY, get=ok_get(**{EMIRU: page(text=RULES_TEXT + " Followers: 2,500.")}))
    stored = db.get_campaign(env.conn, "cr-link")
    assert loop.campaign_block(env.conn, stored, MIDDAY) is None
    assert_follower_floor(req, stored, 2500, extra_text=rulelinks.text(env.conn, stored), label="linked-2500")
