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


def _test_account():
    from pathlib import Path
    from autoclip.config import Account

    return Account(
        id="ig_min_test",
        platform="instagram",
        niche="podcasts",
        handle="ig_min_test",
        profile_dir=Path("/tmp/ig_min_test"),
    )


FOLLOWER_FLOORS: dict[str, int] = {
    "Minimum 1,000 followers.": 1000,
    "minimum 1,000 followers": 1000,
    "Minimum 1000 followers required.": 1000,
    "Minimum of 10,000 followers.": 10000,
    "Min 2k followers.": 2000,
    "min. 500 followers": 500,
    "Min. 500 Followers": 500,
    "1k+ followers": 1000,
    "5k+ subscribers": 5000,
    "10K+ followers needed.": 10000,
    "500+ subs": 500,
    "1M+ followers": 1000000,
    "1m+ followers": 1000000,
    "1,000+ followers on Instagram.": 1000,
    "accounts must have 10K+ followers": 10000,
    "Accounts must have 1,000 followers.": 1000,
    "You must have 5,000 subscribers.": 5000,
    "must have at least 3k subscribers": 3000,
    "at least 500 subs": 500,
    "At least 1,000 followers.": 1000,
    "At least 5k subscribers to join.": 5000,
    "followers: 5,000 minimum": 5000,
    "Followers: 5,000 minimum.": 5000,
    "5,000 followers minimum": 5000,
    "5,000 followers or more": 5000,
    "1000 followers or more.": 1000,
    "over 10k followers": 10000,
    "Over 10,000 followers.": 10000,
    "more than 1,000 subscribers": 1000,
    "More than 500 followers required.": 500,
    "You need 1,000 followers to join.": 1000,
    "Need 2k subs.": 2000,
    "Required: 2,000 followers.": 2000,
    "2,000 followers required": 2000,
    "Minimum 5K followers on TikTok or Instagram.": 5000,
    "minimum 1k subs": 1000,
    "Minimum 100 subscribers on YouTube.": 100,
}


def assert_follower_floor(
    req,
    c,
    expected_floor: int,
    *,
    extra_text: str = "",
    expected_unmet: list[str] | None = None,
    label: str = "",
) -> None:
    """CR12 helper: verify exact follower floor, account below refused, account at/above allowed, campaign not refused."""
    from autoclip import compliance

    want_unmet = [] if expected_unmet is None else expected_unmet
    assert req.unmet(c, extra_text=extra_text) == want_unmet, f"{label}: unmet={req.unmet(c, extra_text=extra_text)!r}"
    combined = " ".join(part for part in (c.title or "", c.brief_text or "", extra_text or "") if part)
    assert req.follower_floor(combined) == expected_floor, f"{label}: floor={req.follower_floor(combined)!r} != {expected_floor}"
    acct = _test_account()
    below = expected_floor - 1
    refusal = compliance.check_campaign_for_account(c, acct, follower_count=below, rules_text=extra_text)
    assert f"min_followers_unmet:{below}<{expected_floor}" in refusal, f"{label}: below={below} got {refusal!r}"
    allowed = compliance.check_campaign_for_account(c, acct, follower_count=expected_floor, rules_text=extra_text)
    assert not any(r.startswith("min_followers_unmet:") for r in allowed), f"{label}: at={expected_floor} got {allowed!r}"
    above = expected_floor + 1
    allowed_above = compliance.check_campaign_for_account(c, acct, follower_count=above, rules_text=extra_text)
    assert not any(r.startswith("min_followers_unmet:") for r in allowed_above), f"{label}: above={above} got {allowed_above!r}"


def assert_no_follower_floor(req, text: str) -> None:
    """CR12 helper: non-minimum text refuses neither the campaign nor an account with 0 followers."""
    from autoclip import compliance

    c = camp(brief=text)
    assert req.unmet(c) == [], text
    assert req.follower_floor(text) == 0, text
    refusal = compliance.check_campaign_for_account(c, _test_account(), follower_count=0)
    assert not any(r.startswith("min_followers_unmet:") for r in refusal), f"{text!r}: got {refusal!r}"


# ================================================================================================================
# 1. the code, its place, its sentence
# ================================================================================================================
def test_account_minimum_is_the_last_code_after_audience_requirement(req):
    codes = list(req.CODES)
    assert len(codes) == len(set(codes))
    assert [c for c in codes if c in ORDER] == ORDER, (
        "the older eight codes keep their order relative to each other, account_minimum last of them"
    )
    idx = codes.index(CODE)
    assert codes[idx - 1] == "audience_requirement"
    assert [c for c in codes[:idx] if c not in ORDER] == ["required_logo"]
    assert codes.index("required_logo") == codes.index("required_overlay") + 1
    assert [c for c in codes[idx + 1:] if c in LATER] == LATER, "every reason added since comes after them"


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
    floor = FOLLOWER_FLOORS[line]
    assert_follower_floor(req, camp(brief=line), floor, label=f"bare line {line!r}")
    assert_follower_floor(req, camp(brief=wrap(line)), floor, label=f"wrapped {line!r}")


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
    variants = [line.upper(), line.lower(), wrap(line.upper()), spaced(line), wrap(spaced(line)), "  \n" + line + "\n\n  "]
    if line in FOLLOWER_FLOORS:
        floor = FOLLOWER_FLOORS[line]
        for text in variants:
            assert_follower_floor(req, camp(brief=text), floor, label=repr(text))
    else:
        for text in variants:
            assert req.unmet(camp(brief=text)) == [CODE], text


NUMBER_VALUES = {
    "1,000": 1000, "1000": 1000, "10,000": 10000, "10000": 10000,
    "2k": 2000, "2K": 2000, "10k": 10000, "1m": 1000000, "1M": 1000000, "3,500": 3500,
}


@pytest.mark.parametrize("number", list(NUMBER_VALUES))
def test_every_number_shape_counts_in_either_word_order(req, number):
    floor = NUMBER_VALUES[number]
    for noun in ("followers", "subscribers", "subs"):
        for text in (
            f"Minimum {number} {noun}.",
            f"{noun.capitalize()}: {number} minimum.",
            f"At least {number} {noun}.",
            f"{number}+ {noun}.",
            f"{number} {noun} or more.",
        ):
            assert_follower_floor(req, camp(brief=text), floor, label=f"{number}/{noun}: {text}")


@pytest.mark.parametrize("word", ["minimum", "min", "min.", "at least", "over", "more than", "must have", "need",
                                  "required"])
def test_every_demand_word_of_the_spec_counts(req, word):
    line = f"Accounts: {word} 2,500 followers."
    assert_follower_floor(req, camp(brief=line), 2500, label=line)


def test_the_demand_may_name_the_follower_count_after_or_before_the_word(req):
    assert_follower_floor(req, camp(brief="Followers: 5,000 minimum"), 5000, label="after")
    assert_follower_floor(req, camp(brief="minimum 1,000 followers"), 1000, label="before")


def test_the_realistic_briefs_of_the_spec_trigger_it(req):
    assert_follower_floor(
        req,
        camp(brief="Earn $1 per 1,000 views. Requirements: minimum 1,000 followers on Instagram. Post 3 clips a week."),
        1000,
        label="realistic-1k",
    )
    assert_follower_floor(
        req,
        camp(brief="Open to creators on TikTok and Reels. Accounts must have 10K+ followers. Payouts every Friday."),
        10000,
        label="realistic-10k",
    )
    age_and_subs = "Clip our streams! Your account must be at least 30 days old and have at least 500 subs."
    assert_follower_floor(req, camp(brief=age_and_subs), 500, expected_unmet=[CODE], label="realistic-age-and-500")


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
    for text in (line, wrap(line), line.upper()):
        assert_no_follower_floor(req, text)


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
    for text in (line, wrap(line), spaced(line)):
        assert_no_follower_floor(req, text)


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
    for text in (line, wrap(line), line.upper()):
        assert_no_follower_floor(req, text)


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
    for text in (line, wrap(line)):
        assert_no_follower_floor(req, text)


def test_a_minimum_of_zero_is_not_confused_with_numbers_that_merely_contain_a_zero(req):
    for line, floor in (("Minimum 10 followers.", 10), ("Minimum 100 followers.", 100), ("Minimum 1,000 followers.", 1000)):
        assert_follower_floor(req, camp(brief=line), floor, label=line)
    assert req.unmet(camp(brief="Minimum 0 followers.")) == []
    assert req.follower_floor("Minimum 0 followers.") == 0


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
    for text in (line, wrap(line)):
        assert_no_follower_floor(req, text)


def test_a_clean_campaign_and_a_campaign_with_a_view_minimum_field_trigger_nothing(req):
    assert req.unmet(camp()) == []
    assert req.follower_floor(CLEAN_BRIEF) == 0
    assert req.unmet(camp(min_views=10000)) == [], "the structured min_views field is not an account minimum"
    assert req.unmet(camp(brief="")) == [] and req.unmet(camp(brief=None)) == []
    assert req.follower_floor("") == 0


def test_a_view_minimum_next_to_a_follower_demand_does_not_hide_it_and_does_not_cause_it(req):
    both = "Min Views 10,000 and minimum 1,000 followers."
    assert_follower_floor(req, camp(brief=both), 1000, label="views+followers")
    only_views = "Min Views 10,000. Grow your followers."
    assert req.unmet(camp(brief=only_views)) == []
    assert req.follower_floor(only_views) == 0


def test_a_demand_for_followers_inside_a_negation_of_another_sentence_still_counts(req):
    brief = "No AI voiceover needed. Minimum 1,000 followers."
    assert_follower_floor(req, camp(brief=brief), 1000, label="negated-other-sentence")


# ================================================================================================================
# 3. title, brief, extra_text, order, uniqueness
# ================================================================================================================
def test_the_code_is_found_in_the_title_the_brief_and_the_extra_text(req):
    assert req.unmet(camp(title="Podcast Clips: account must be at least 30 days old", brief=CLEAN_BRIEF)) == [CODE]
    assert req.follower_floor("Podcast Clips: minimum 1,000 followers") == 1000
    assert req.follower_floor("PODCAST CLIPS | MIN. 500 FOLLOWERS") == 500
    assert_follower_floor(req, camp(brief="Minimum 1,000 followers."), 1000, label="brief")
    assert_follower_floor(req, camp(), 1000, extra_text="Minimum 1,000 followers.", label="extra_text")
    assert req.unmet(camp(), extra_text="Your account must be at least 30 days old.") == [CODE]


def test_the_title_near_misses_trigger_nothing(req):
    for title in ("Min Views 10,000 Podcast Clips", "Grow Your Followers Challenge", "No Minimum Followers Clip Contest",
                  "Podcast Clips 2M Followers Creator"):
        assert req.unmet(camp(title=title)) == [], title
        assert req.follower_floor(title) == 0, title


def test_extra_text_is_judged_by_the_same_rules_as_the_brief(req):
    for line in FOLLOWER_DEMANDS[:10]:
        assert_follower_floor(req, camp(), FOLLOWER_FLOORS[line], extra_text=line, label=f"extra:{line}")
    for line in AGE_DEMANDS[:3]:
        assert req.unmet(camp(), extra_text=line) == [CODE], line
    for line in NEGATED[:4] + BARE_COUNTS[:3] + VIEW_MINIMUMS[:3] + ZERO_MINIMUMS[:3] + OTHER_MINIMUMS[:3]:
        assert req.unmet(camp(), extra_text=line) == [], line
        assert req.follower_floor(line) == 0, line


def test_an_empty_extra_text_gives_exactly_the_old_result(req):
    for brief in (CLEAN_BRIEF, "Minimum 1,000 followers.", "Account must be at least 30 days old.",
                  "Official sound at 100% volume. Min Views 10,000.", None):
        c = camp(brief=brief)
        assert req.unmet(c, extra_text="") == req.unmet(c)
    assert req.unmet(camp(brief="Account must be at least 30 days old."), extra_text="") == [CODE]
    assert_follower_floor(req, camp(brief="Minimum 1,000 followers."), 1000, extra_text="", label="empty-extra")


def test_the_code_comes_after_every_other_code_whatever_the_text_order(req):
    brief = " ".join([
        "Account must be at least 30 days old.",
        "Minimum 1,000 followers.",
        "60%+ Tier 1 audience.",
        "Creative AI videos where TapCap is the star of the story.",
        '"Lola Lee by Rare Americans" in every caption.',
        "Twitch.tv/skiimasktimmy overlay on every clip.",
        "Post on a dedicated account.",
        "Official sound at 100% volume.",
    ])  # written in the reverse of the fixed order
    assert req.unmet(camp(brief=brief, kind="music")) == ORDER
    assert req.follower_floor(brief) == 1000


def test_it_follows_audience_requirement_and_comes_alone_with_a_clean_rest(req):
    assert req.unmet(camp(brief="Account must be at least 30 days old. 60%+ Tier 1 audience.")) == ["audience_requirement", CODE]
    assert req.unmet(camp(brief="Official sound at 100% volume. Account must be at least 30 days old.")) == ["required_sound", CODE]
    assert req.unmet(camp(brief="Account must be at least 30 days old. Post on a dedicated account.")) == ["dedicated_account", CODE]
    assert req.unmet(camp(brief="Account must be at least 30 days old.", kind="music")) == ["music_campaign", CODE]
    assert_follower_floor(req, camp(brief="Minimum 1,000 followers. 60%+ Tier 1 audience."), 1000,
                          expected_unmet=["audience_requirement"], label="foll+aud")


def test_the_code_is_never_repeated_however_often_the_wording_appears(req):
    brief = " ".join(["Minimum 1,000 followers. Accounts must be at least 30 days old. At least 500 subs."] * 3)
    assert req.unmet(camp(title="Min. 500 Followers Clips", brief=brief), extra_text=brief) == [CODE]
    assert req.follower_floor(brief) == 1000


def test_extra_text_and_brief_codes_merge_in_the_fixed_order(req):
    c = camp(brief="Account must be at least 30 days old.")
    assert req.unmet(c, extra_text="Official sound at 100% volume.") == ["required_sound", CODE]
    assert req.unmet(camp(brief="Official sound at 100% volume."), extra_text="Account must be at least 30 days old.") == \
        ["required_sound", CODE]
    assert_follower_floor(
        req,
        camp(brief="Official sound at 100% volume."),
        1000,
        extra_text="Minimum 1,000 followers.",
        expected_unmet=["required_sound"],
        label="extra-follower-merge",
    )


def test_the_checker_stays_pure_for_the_new_code(req, guards):
    c = camp(brief="Account must be at least 30 days old. Minimum 1,000 followers.")
    first = req.unmet(c)
    first.append("tampered")
    assert req.unmet(c) == [CODE]
    assert req.follower_floor(c.brief_text) == 1000
    assert guards.net == [] and guards.proc == []


# ================================================================================================================
# 4. the scoring gate, campaign_block, the status text
# ================================================================================================================
def test_the_scoring_gate_zeroes_the_campaign_with_the_new_reason(cfg, req):
    assert scored(cfg).score > 0, "control: the same campaign without the line scores"
    c_age = scored(cfg, brief_text=wrap("Account must be at least 30 days old."))
    assert c_age.score == 0.0, c_age.score_factors
    assert c_age.score_factors["gated"] is True
    assert req_reasons(c_age) == ["requirements_unmet:account_minimum"]
    assert "requirements_unmet:account_minimum" in c_age.score_factors["gate_reasons"]

    c_foll = scored(cfg, brief_text=wrap("Minimum 1,000 followers."))
    assert c_foll.score > 0.0 and not c_foll.score_factors.get("gated") and req_reasons(c_foll) == []
    assert_follower_floor(req, c_foll, 1000, label="scored-follower-floor")


@pytest.mark.parametrize("line", [FOLLOWER_DEMANDS[0], FOLLOWER_DEMANDS[7], FOLLOWER_DEMANDS[17], AGE_DEMANDS[0],
                                  AGE_DEMANDS[4]], ids=lambda s: s[:26])
def test_each_wording_gates_the_score(cfg, req, line):
    c = scored(cfg, brief_text=wrap(line))
    if line in FOLLOWER_FLOORS:
        assert c.score > 0.0 and not c.score_factors.get("gated") and req_reasons(c) == []
        assert_follower_floor(req, c, FOLLOWER_FLOORS[line], label=line)
    else:
        assert c.score == 0.0 and req_reasons(c) == ["requirements_unmet:account_minimum"]


@pytest.mark.parametrize("line", [NEGATED[0], NEGATED[3], BARE_COUNTS[0], VIEW_MINIMUMS[0], VIEW_MINIMUMS[2],
                                  ZERO_MINIMUMS[0]], ids=lambda s: s[:26])
def test_a_near_miss_does_not_gate_the_score(cfg, req, line):
    c = scored(cfg, brief_text=wrap(line))
    assert c.score > 0 and not c.score_factors.get("gated") and req_reasons(c) == []
    assert req.follower_floor(wrap(line)) == 0


def test_the_gate_lists_the_new_reason_after_the_other_requirement_reasons(cfg):
    c = scored(cfg, brief_text="Account must be at least 30 days old. 60%+ Tier 1 audience. Official sound at 100% volume.")
    assert req_reasons(c) == ["requirements_unmet:required_sound", "requirements_unmet:account_minimum"], \
        "the audience rule is a warning only and has no gate"
    assert len(c.score_factors["gate_reasons"]) == len(set(c.score_factors["gate_reasons"]))


def test_the_gate_joins_the_other_hard_gates(cfg):
    c = scored(cfg, brief_text="Account must be at least 30 days old.", cpm_by_platform={})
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


def test_campaign_block_names_the_code(world, loop, req):
    put(world, "Clip the podcast. Minimum 1,000 followers.")
    assert block(world, loop) is None
    assert_follower_floor(req, stored_campaign(world), 1000, label="block-follower")
    put(world, "Clip the podcast. Accounts must be at least 30 days old.", cid="cr-age")
    assert block(world, loop, "cr-age") == "requirements: account_minimum"


@pytest.mark.parametrize("line", [NEGATED[0], BARE_COUNTS[0], VIEW_MINIMUMS[0], VIEW_MINIMUMS[2], ZERO_MINIMUMS[0],
                                  OTHER_MINIMUMS[0]], ids=lambda s: s[:26])
def test_campaign_block_stays_open_for_the_near_misses(world, loop, req, line):
    put(world, f"Clip the podcast. {line}")
    assert block(world, loop) is None
    assert req.follower_floor(f"Clip the podcast. {line}") == 0


def test_campaign_block_lists_it_after_the_other_codes(world, loop):
    put(world, "Account must be at least 30 days old. Official sound at 100% volume. Post on a dedicated account.")
    assert block(world, loop) == "requirements: required_sound, dedicated_account, account_minimum"


@pytest.mark.parametrize("status", ["new", "open", "picked", "joined"])
def test_the_block_does_not_depend_on_the_status(world, loop, status):
    put(world, "Clip the podcast. Account must be at least 30 days old.", status=status)
    assert block(world, loop) == "requirements: account_minimum"


def test_the_requirement_comes_before_the_live_sound_flag(world, loop):
    from autoclip import db
    from conftest import iso

    put(world, "Clip the podcast. Account must be at least 30 days old.")
    db.kv_set(world.env.conn, f"requires_sound:{CID}", iso(NOW - timedelta(hours=2)))
    assert block(world, loop) == "requirements: account_minimum"


def test_the_status_report_shows_the_block_text(world, req):
    put(world, "Clip the podcast. Minimum 1,000 followers.", cid="cr-a")
    put(world, "Clip the podcast. Accounts must be at least 30 days old. Official sound at 100% volume.", cid="cr-b")
    put(world, "Clip the podcast. Min Views 10,000. The creator has 2M followers.", cid="cr-c")
    got = {e["id"]: e["blocked"] for e in world.tick()["campaigns"]}
    assert got == {"cr-a": "", "cr-b": "requirements: required_sound, account_minimum", "cr-c": ""}
    assert_follower_floor(req, stored_campaign(world, "cr-a"), 1000, label="status-follower")


# ================================================================================================================
# 5. the post stage and the heavy picker leave a blocked campaign alone
# ================================================================================================================
def test_a_ready_clip_of_a_campaign_with_an_account_minimum_is_never_posted(world):
    from autoclip import db

    # Account-age minimum blocks the whole campaign regardless of follower count.
    put(world, "Clip the podcast. Accounts must be at least 30 days old.", cid="cr-age")
    world.clip("cr-age", "age")
    assert world.stage("ig1")["action"] == "skip"

    # Follower minimum refuses ig1 while below 1,000, and allows ig1 once at 1,000.
    put(world, "Clip the podcast. Minimum 1,000 followers.", cid="cr-min")
    fclip = world.clip("cr-min", "a")
    db.kv_set(world.env.conn, "account_followers:ig1", "999")
    assert world.stage("ig1")["action"] == "skip"
    db.kv_set(world.env.conn, "account_followers:ig1", "1000")
    res_f = world.stage("ig1")
    assert res_f["action"] == "would_post" and int(res_f["clip"]) == fclip

    # Control: a view minimum never blocks even with 0 followers.
    db.kv_set(world.env.conn, "account_followers:ig1", "0")
    put(world, "Clip the podcast. Minimum 1,000 views per clip.", cid="cr-ok")
    ok = world.clip("cr-ok", "b")
    res = world.stage("ig1")
    assert res["action"] == "would_post" and int(res["clip"]) == ok, "control: a view minimum is not a block"


def test_such_a_campaign_is_not_joined_while_another_one_is(world, loop):
    from test_join_gate_nospeech import job_cid, use_settings

    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    for cid, brief, score in (("cr-min", "Clip the podcast. Account must be at least 30 days old.", 90.0),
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


def test_a_minimum_stated_only_on_the_linked_page_blocks_like_one_in_the_brief(world, loop, req):
    rulelinks = importlib.import_module("autoclip.rulelinks")

    put(world, f"Clip the podcast. Rules & Requirements: {LINK}")
    read_page(world, html_page("<p>Accounts must have at least 1,000 followers to join.</p>"))
    assert block(world, loop) is None
    c = stored_campaign(world)
    text = rulelinks.text(world.env.conn, c)
    assert_follower_floor(req, c, 1000, extra_text=text, label="linked-page-1k")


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
    assert req.follower_floor(c.brief_text) == 0
    assert_follower_floor(req, c, 500, extra_text=text, label="linked-page-500")


def test_a_clean_page_a_view_minimum_or_a_bare_count_on_the_page_do_not_block(world, loop, req):
    rulelinks = importlib.import_module("autoclip.rulelinks")

    put(world, f"Clip the podcast. Rules: {LINK}")
    read_page(world, html_page("<p>Min Views 10,000 to get paid. The creator has 2M followers. No minimum followers.</p>"))
    assert block(world, loop) is None
    assert req.follower_floor(rulelinks.text(world.env.conn, stored_campaign(world))) == 0


def test_a_minimum_only_inside_a_script_or_style_block_of_the_page_does_not_block(world, loop, req):
    rulelinks = importlib.import_module("autoclip.rulelinks")

    put(world, f"Clip the podcast. Rules: {LINK}")
    hidden = ("<script>var rule = 'Minimum 1,000 followers';</script>"
              "<style>.r:after{content:'Accounts must be at least 30 days old'}</style>")
    read_page(world, html_page(head_extra=hidden))
    assert block(world, loop) is None
    assert req.follower_floor(rulelinks.text(world.env.conn, stored_campaign(world))) == 0


def test_the_page_minimum_shows_in_the_status_blocked_text(world, req):
    rulelinks = importlib.import_module("autoclip.rulelinks")

    put(world, f"Clip the podcast. Rules: {LINK}", cid="cr-foll-page")
    read_page(world, html_page("<p>Minimum 2k subscribers.</p>"), cid="cr-foll-page")
    put(world, f"Clip the podcast. Rules: {LINK}", cid="cr-age-page")
    read_page(world, html_page("<p>Your account must be at least 30 days old.</p>"), cid="cr-age-page")
    by_id = {e["id"]: e for e in world.tick()["campaigns"]}
    assert by_id["cr-age-page"]["blocked"] == "requirements: account_minimum"
    assert by_id["cr-age-page"]["rule_links"] == [{"url": LINK, "status": "ok"}]
    assert by_id["cr-foll-page"]["blocked"] == ""
    assert by_id["cr-foll-page"]["rule_links"] == [{"url": LINK, "status": "ok"}]
    cf = stored_campaign(world, "cr-foll-page")
    assert_follower_floor(req, cf, 2000, extra_text=rulelinks.text(world.env.conn, cf), label="page-2k")


def test_an_unread_page_blocks_with_the_link_reason_not_this_code(world, loop):
    put(world, f"Clip the podcast. Rules: {LINK}")
    assert block(world, loop) == f"rules link not read: {LINK}"


def test_a_page_minimum_comes_after_a_brief_code_in_the_reason(world, loop, req):
    rulelinks = importlib.import_module("autoclip.rulelinks")

    put(world, f"Official sound at 100% volume. Rules: {LINK}")
    read_page(world, html_page("<p>Your account must be at least 30 days old. Minimum 1,000 followers.</p>"))
    assert block(world, loop) == "requirements: required_sound, account_minimum"
    c = stored_campaign(world)
    assert req.follower_floor(rulelinks.text(world.env.conn, c)) == 1000


# ================================================================================================================
# 7. CR12 known(a) boundary (including f=1), loop outcomes (slots, join, post), and fixed-seed property test
# ================================================================================================================
def test_cr12_unknown_follower_count_and_floor_one_border(make_env):
    """CR12: known(a) checks account_followers:<id> and cr_followers:<platform>:<lower_handle_without_at>."""
    from autoclip import compliance, db, requirements

    env = make_env([
        {
            "id": "ig_unk",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@Pod.MixedCase",
            "created_at": "2026-09-01T00:00:00+00:00",
        },
        {
            "id": "yt_unk",
            "platform": "youtube",
            "niche": "podcasts",
            "handle": "@Pod.MixedCase",
            "created_at": "2026-09-01T00:00:00+00:00",
        },
    ])
    acct = env.cfg.accounts[0]
    yt_acct = env.cfg.accounts[1]
    acct_key = f"account_followers:{acct.id}"
    ig_cr_key = "cr_followers:instagram:pod.mixedcase"
    yt_cr_key = "cr_followers:youtube:pod.mixedcase"

    def clear_counts():
        env.conn.execute(
            "DELETE FROM kv WHERE key LIKE 'account_followers:%' OR key LIKE 'cr_followers:%'"
        )
        env.conn.commit()

    def check(floor: int, *, account=None, via_prose: bool = False):
        target = acct if account is None else account
        if via_prose:
            c = camp(brief=f"Clip the podcast. Minimum {floor:,} followers.", min_followers=0)
        else:
            c = camp(brief=CLEAN_BRIEF, min_followers=floor)
        assert requirements.unmet(c) == []
        n = compliance.get_account_followers(env.conn, target)
        return compliance.check_campaign_for_account(c, target, follower_count=n, conn=env.conn)

    # 1. Neither key stored -> known(a) is False, n(a) == 0.
    clear_counts()
    assert compliance.follower_count_known(env.conn, acct) is False
    assert compliance.get_account_followers(env.conn, acct) == 0
    assert not any(r.startswith("min_followers_unmet:") for r in check(0))
    assert not any(r.startswith("min_followers_unmet:") for r in check(1)), "CR12 border f=1 must not refuse unread count"
    assert not any(r.startswith("min_followers_unmet:") for r in check(1, via_prose=True))
    assert "min_followers_unmet:0<2" in check(2)
    assert "min_followers_unmet:0<2" in check(2, via_prose=True)
    assert "min_followers_unmet:0<1000" in check(1000)

    # 2. Stored "0" ONLY in account_followers:<id> -> known(a) is True, floor 1 is refused.
    clear_counts()
    db.kv_set(env.conn, acct_key, "0")
    assert compliance.follower_count_known(env.conn, acct) is True
    assert compliance.get_account_followers(env.conn, acct) == 0
    assert not any(r.startswith("min_followers_unmet:") for r in check(0))
    assert "min_followers_unmet:0<1" in check(1), "CR12: stored 0 in account_followers counts as known(a)"
    assert "min_followers_unmet:0<1" in check(1, via_prose=True)
    assert "min_followers_unmet:0<2" in check(2)

    # 3. Stored "1" ONLY in account_followers:<id> -> floor 1 passes, floor 2 refuses.
    db.kv_set(env.conn, acct_key, "1")
    assert compliance.get_account_followers(env.conn, acct) == 1
    assert not any(r.startswith("min_followers_unmet:") for r in check(1))
    assert "min_followers_unmet:1<2" in check(2)

    # 4. Stored "0" ONLY in cr_followers:<platform>:<lower_handle_without_at> (handle has @ and capitals)
    # -> known(a) is True for Instagram, floor 1 is refused, while same handle on YouTube stays unread.
    clear_counts()
    db.kv_set(env.conn, ig_cr_key, "0")
    assert compliance.follower_count_known(env.conn, acct) is True
    assert compliance.get_account_followers(env.conn, acct) == 0
    assert not any(r.startswith("min_followers_unmet:") for r in check(0))
    assert "min_followers_unmet:0<1" in check(1), "CR12: stored 0 in cr_followers counts as known(a)"
    assert "min_followers_unmet:0<1" in check(1, via_prose=True)
    assert "min_followers_unmet:0<2" in check(2)
    # Same handle on YouTube must NOT see Instagram's cr_followers entry.
    assert compliance.follower_count_known(env.conn, yt_acct) is False
    assert not any(r.startswith("min_followers_unmet:") for r in check(1, account=yt_acct))
    assert "min_followers_unmet:0<2" in check(2, account=yt_acct)

    # 5. Stored "1" ONLY in cr_followers:instagram:pod.mixedcase -> floor 1 passes, floor 2 refuses.
    db.kv_set(env.conn, ig_cr_key, "1")
    assert compliance.follower_count_known(env.conn, acct) is True
    assert compliance.get_account_followers(env.conn, acct) == 1
    assert not any(r.startswith("min_followers_unmet:") for r in check(1))
    assert "min_followers_unmet:1<2" in check(2)

    # 6. Count stored ONLY for the same handle on ANOTHER platform (youtube) must NOT count for instagram.
    clear_counts()
    db.kv_set(env.conn, yt_cr_key, "0")
    assert compliance.follower_count_known(env.conn, acct) is False
    assert compliance.get_account_followers(env.conn, acct) == 0
    assert not any(r.startswith("min_followers_unmet:") for r in check(1)), (
        "CR12: cr_followers stored for another platform must not make instagram known"
    )
    assert "min_followers_unmet:0<2" in check(2)

    db.kv_set(env.conn, yt_cr_key, "50000")
    assert compliance.follower_count_known(env.conn, acct) is False
    assert compliance.get_account_followers(env.conn, acct) == 0
    assert not any(r.startswith("min_followers_unmet:") for r in check(1))
    assert "min_followers_unmet:0<2" in check(2)
    assert "min_followers_unmet:0<1000" in check(1000)

    # Standalone k/m rule in CR12: "5,000 minimum" is 5,000, not 5,000,000,000.
    c_min = camp(brief="Clip the podcast. Followers: 5,000 minimum.")
    assert requirements.follower_floor(c_min.brief_text) == 5000
    assert "min_followers_unmet:4999<5000" in compliance.check_campaign_for_account(c_min, acct, follower_count=4999)
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c_min, acct, follower_count=5000)
    )


def test_cr12_outcome_all_below_takes_no_slot_never_joins_never_posts_and_one_above_posts_only_to_it(
    make_env, tmp_path, monkeypatch, loop
):
    """CR12 + SF6 outcome proof: all accounts below -> no slot (why=compliance), no join, no post; one above -> worked and posted only to it."""
    from autoclip import db
    from conftest import iso
    from loopkit import install_post_spy, neutralize_stages, pick_campaign, seed_ready_clip
    from test_join_gate_nospeech import job_cid, use_settings
    from test_work_order_frees_dead_slots import skip_events

    created = iso((NOW - timedelta(days=20)).replace(hour=0, minute=0, second=0, microsecond=0))
    env = make_env([
        {"id": "ig_low", "platform": "instagram", "niche": "podcasts", "created_at": created, "active_hours": [0, 23]},
        {"id": "ig_high", "platform": "instagram", "niche": "podcasts", "created_at": created, "active_hours": [0, 23]},
    ])
    neutralize_stages(monkeypatch)
    use_settings(env, top_n_campaigns=5, clip_buffer=8)
    spy = install_post_spy(monkeypatch)

    far_end = (NOW + timedelta(days=30)).isoformat()
    c_floor = make_campaign(
        id="cr-floor",
        source="contentrewards",
        url="https://www.contentrewards.example/c/cr-floor",
        title="Podcast Floor 5k",
        brief_text="Clip the podcast. Minimum 5,000 followers.",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        score=95.0,
        ends_at=far_end,
    )
    pick_campaign(env, c_floor, status="open")
    env.conn.execute("UPDATE campaigns SET score=95.0 WHERE id='cr-floor'")
    clean_ids = []
    for i in range(5):
        cid = f"cr-clean-{i}"
        c_ok = make_campaign(
            id=cid,
            source="contentrewards",
            url=f"https://www.contentrewards.example/c/{cid}",
            title=f"Podcast Clean {i}",
            brief_text=CLEAN_BRIEF,
            platforms=["instagram"],
            cpm_by_platform={"instagram": 3.0},
            score=60.0 - i,
            ends_at=far_end,
        )
        pick_campaign(env, c_ok, status="open")
        env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (60.0 - i, cid))
        clean_ids.append(cid)
    env.conn.commit()

    # Phase A: every active account is below 5,000.
    db.kv_set(env.conn, "account_followers:ig_low", "4999")
    db.kv_set(env.conn, "account_followers:ig_high", "100")

    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-floor"), NOW, env.cfg) is None
    ordered_a = [c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, NOW)]
    assert "cr-floor" not in ordered_a
    assert ordered_a == clean_ids, f"SF6: all 5 slots must go to viable earners, got {ordered_a}"
    assert [e["why"] for e in skip_events(env, "cr-floor")] == ["compliance"]

    job_a = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job_a is not None and job_a[0] == "join" and job_cid(job_a) == "cr-clean-0"

    # Even if a ready clip of cr-floor is present, post_stage skips every account and posts nothing.
    mp4 = tmp_path / "cr-floor-clip.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(env, campaign_id="cr-floor", path=mp4, platform="instagram")
    env.conn.execute("UPDATE campaigns SET status='joined' WHERE id='cr-floor'")
    env.conn.commit()
    res_a = loop.post_stage(env.conn, env.cfg, now=NOW, dry_run=False)
    assert spy.calls == [], f"no clip of cr-floor may post when all accounts are below floor: {spy.calls}"
    assert all(r["action"] == "skip" for r in res_a)

    # Phase B: one account rises above the 5,000 floor; ig_low stays at 4,999.
    db.kv_set(env.conn, "account_followers:ig_high", "6000")
    env.conn.execute("UPDATE campaigns SET status='open' WHERE id='cr-floor'")
    env.conn.commit()
    ordered_b = [c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, NOW)]
    assert ordered_b[0] == "cr-floor", f"cr-floor must take the top slot once an account qualifies: {ordered_b}"
    job_b = loop.pick_heavy_job(env.conn, env.cfg, NOW)
    assert job_b is not None and job_b[0] == "join" and job_cid(job_b) == "cr-floor"

    # Seed a second ready clip so ig_low still has an unposted clip available after ig_high posts.
    mp4_2 = tmp_path / "cr-floor-clip-2.mp4"
    mp4_2.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(env, campaign_id="cr-floor", path=mp4_2, platform="instagram")
    env.conn.execute("UPDATE campaigns SET status='joined' WHERE id='cr-floor'")
    env.conn.commit()
    loop.post_stage(env.conn, env.cfg, now=NOW, dry_run=False)
    assert [c["account_id"] for c in spy.calls] == ["ig_high"], f"posts must go only to ig_high: {spy.calls}"
    res_low = loop.post_stage(env.conn, env.cfg, now=NOW, account_id="ig_low", dry_run=False)
    assert len(res_low) == 1 and res_low[0]["action"] == "skip", f"ig_low must skip: {res_low}"
    assert [c["account_id"] for c in spy.calls] == ["ig_high"], f"ig_low must never post: {spy.calls}"


def _cr12_property_imports():
    from hypothesis import HealthCheck, given, seed, settings, strategies as st
    return HealthCheck, given, seed, settings, st


_HC, _given, _seed, _settings, _st = _cr12_property_imports()


@_seed(20261229)
@_settings(max_examples=100, deadline=None, suppress_health_check=[_HC.function_scoped_fixture])
@_given(
    floor=_st.one_of(_st.sampled_from([0, 1, 2, 10, 500, 1000, 5000]), _st.integers(min_value=0, max_value=200000)),
    count=_st.one_of(_st.sampled_from([0, 1, 2, 999, 1000]), _st.integers(min_value=0, max_value=200000)),
    store_in=_st.sampled_from(["none", "account_followers", "cr_followers", "both"]),
    platform=_st.sampled_from(["instagram", "youtube"]),
    raw_handle=_st.sampled_from(["@Pod.MixedCase", "@Creator_ONE", "UPPER.Handle"]),
    other_platform_count=_st.one_of(_st.none(), _st.sampled_from([0, 1, 50000])),
)
def test_CR12_property_follower_minimums_and_counts(
    make_env, tmp_path, floor, count, store_in, platform, raw_handle, other_platform_count
):
    """CR12 property (fixed seed): checks both account_followers and cr_followers, handle normalization, and platform isolation."""
    from tempfile import mkdtemp
    from pathlib import Path
    from autoclip import compliance, db, requirements

    home_name = Path(mkdtemp(prefix="cr12-prop-", dir=tmp_path)).name
    env = make_env(
        [{
            "id": "acct_prop",
            "platform": platform,
            "niche": "podcasts",
            "handle": raw_handle,
            "created_at": "2026-09-01T00:00:00+00:00",
        }],
        home_name=home_name,
    )
    try:
        acct = env.cfg.accounts[0]
        norm_handle = raw_handle.lstrip("@").lower()
        other_platform = "youtube" if platform == "instagram" else "instagram"

        if other_platform_count is not None:
            db.kv_set(env.conn, f"cr_followers:{other_platform}:{norm_handle}", str(other_platform_count))

        stored_known = store_in != "none"
        if store_in in ("account_followers", "both"):
            db.kv_set(env.conn, f"account_followers:{acct.id}", str(count))
        if store_in in ("cr_followers", "both"):
            db.kv_set(env.conn, f"cr_followers:{platform}:{norm_handle}", str(count))

        expected_n = count if stored_known else 0
        assert compliance.follower_count_known(env.conn, acct) is stored_known, (
            f"store_in={store_in}, platform={platform}, handle={raw_handle}, other={other_platform_count}"
        )
        got_n = compliance.get_account_followers(env.conn, acct)
        assert got_n == expected_n, f"got_n={got_n} != expected_n={expected_n} ({store_in=}, {other_platform_count=})"

        want_unmet = expected_n < floor and (stored_known or floor > 1)
        brief = f"Clip the podcast. Minimum {floor:,} followers." if floor > 0 else CLEAN_BRIEF
        for c in (
            camp(brief=CLEAN_BRIEF, min_followers=floor, platforms=[platform], cpm_by_platform={platform: 3.0}),
            camp(brief=brief, min_followers=0, platforms=[platform], cpm_by_platform={platform: 3.0}),
        ):
            assert CODE not in requirements.unmet(c), f"CR12: follower floor must never set account_minimum: {floor}"
            reasons = compliance.check_campaign_for_account(c, acct, follower_count=got_n, conn=env.conn)
            f_reasons = [r for r in reasons if r.startswith("min_followers_unmet:")]
            if want_unmet:
                assert f_reasons == [f"min_followers_unmet:{expected_n}<{floor}"], (
                    f"floor={floor}, n={expected_n}, store_in={store_in}, other={other_platform_count}, reasons={reasons!r}"
                )
            else:
                assert f_reasons == [], (
                    f"floor={floor}, n={expected_n}, store_in={store_in}, other={other_platform_count}, reasons={reasons!r}"
                )
    finally:
        env.conn.close()
