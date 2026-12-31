"""Campaigns whose rules the bot cannot satisfy are scored out, never worked and never posted (spec only).

Spec: spec-req.md (campaign requirements check). Written from the spec and the public contract only
(autoclip.requirements.unmet / describe, autoclip.scout.score, autoclip.loop.campaign_block / pick_heavy_job /
clip_allowed / heavy_job / post_stage / run, autoclip.remote status and format_status). Nothing here reads the
implementation.

Groups:
  1. the checker: every quoted brief of the spec, its wording variations, near misses, order, purity, describe
  2. the scoring gate: scout.score gates a campaign with unmet requirements like any other hard gate
  3. campaign_block: reasons and precedence
  4. the heavy picker never joins, fetches or clips a blocked campaign (any status)
  5. nothing of a blocked campaign is posted, not even when it is the only clip ready
  6. the clip buffer ignores the ready clips of blocked campaigns
  7. nothing is deleted or re-statused, and the one-time owner notice and warn event
  8. remote status: the "blocked" field, the format_status line, the post plan

Assumptions made where the spec is open (each is marked ASSUMPTION where it is used):
  * an owner notice is a log record carrying `notify_owner` or a line of logs/needs-you.md (the way the existing
    suites count them); the warn event is the separate plain record of Clarification 1: level warn, no
    `notify_owner`, msg exactly "joined campaign blocked", with campaign_id and reason (the campaign_block reason);
  * the notice for a campaign blocked by requirements contains `requirements.describe(code)` for every code;
  * the notice and the warn event are produced by a normal loop pass (`loop.run(cfg, once=True)`).
"""
from __future__ import annotations

import dataclasses
import importlib
import json
import re
from datetime import timedelta

import pytest

from conftest import iso, make_campaign
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,
                     seed_ready_clip, utcnow)
from test_join_gate_nospeech import (add_sources, install_clip, install_fetch, install_join, job_cid,  # noqa: F401
                                     kv_set, use_settings)

# the fixtures of the remote visibility suite (a real fleet, a real remote.tick)
from test_remote_visibility import fmt, lines_of, overlay, plan_of, world  # noqa: F401
from test_remote_visibility import NOW as REMOTE_NOW

ORDER = ["required_sound", "music_campaign", "dedicated_account", "required_overlay", "caption_text", "ai_generated",
         "audience_requirement"]
CLEAN_TITLE = "Clip the Daily Podcast"
CLEAN_BRIEF = "Clip the best moments of the podcast episode and add captions."
BOTH = ["instagram", "youtube"]


class _Lazy:
    """Imports the module when a test uses it, so a missing module fails the test, not the fixture setup."""

    def __getattr__(self, name):
        return getattr(importlib.import_module("autoclip.requirements"), name)


@pytest.fixture
def req():
    return _Lazy()


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def now():
    return utcnow()


def camp(title: str = CLEAN_TITLE, brief: str | None = CLEAN_BRIEF, kind: str = "clipping", **over):
    return make_campaign(title=title, brief_text=brief, kind=kind, **over)


def wrap(line: str) -> str:
    """A realistic brief around one line (the surrounding sentences must trigger nothing)."""
    return f"Earn $2 per 1,000 views clipping the podcast. {line} Post on Reels or Shorts."


def spaced(text: str) -> str:
    """Every space becomes a line break with extra blanks around it."""
    return text.replace(" ", " \n  ")


def curly(text: str) -> str:
    """Straight quotes become curly ones (double quotes alternate open and close, singles too)."""
    out, d, s = [], 0, 0
    for ch in text:
        if ch == '"':
            out.append("“" if d % 2 == 0 else "”")
            d += 1
        elif ch == "'":
            out.append("‘" if s % 2 == 0 else "’")
            s += 1
        else:
            out.append(ch)
    return "".join(out)


# ================================================================================================================
# 1. the checker: quoted briefs of the spec
# ================================================================================================================
# (line, expected codes) of the lines quoted in the spec, placed in the brief of a plain clipping campaign
BRIEF_LINES = [
    ("Official sound at 100% volume.", ["required_sound"]),
    ('Take clips from the folder, mute them, add the "And Again" sound', ["required_sound"]),
    ("Official song as main audio.", ["required_sound"]),
    ("Mute all movie audio.", ["required_sound"]),
    ("Start the sound after 0:09 and mute all original audio.", ["required_sound"]),
    ("Official sound, text hook, no talking.", ["required_sound"]),
    ("Live clips: official sound at 1%, video audio at 100%.", ["required_sound"]),
    ("Post on a dedicated account.", ["dedicated_account"]),
    ("Twitch.tv/skiimasktimmy overlay on every clip.", ["required_overlay"]),
    ('Description must say " T BIRD movie streaming now "', ["caption_text"]),
    ('"Lola Lee by Rare Americans" in every caption.', ["caption_text"]),
    ('"Follow @ufbots on Instagram #UltimateBots" in every caption.', ["caption_text"]),
    ("Creative AI videos where TapCap is the star of the story.", ["ai_generated"]),
    ("60%+ Tier 1 audience.", ["audience_requirement"]),
]
LINE_IDS = [line[:28] for line, _ in BRIEF_LINES]


@pytest.mark.parametrize("line, expected", BRIEF_LINES, ids=LINE_IDS)
def test_every_quoted_brief_line_triggers_exactly_its_code(req, line, expected):
    assert req.unmet(camp(brief=line)) == expected, f"bare line {line!r}"
    assert req.unmet(camp(brief=wrap(line))) == expected, f"line inside a longer brief {line!r}"


def test_the_song_clip_must_be_overlayed_line_triggers_required_sound(req):
    # ASSUMPTION: the line is listed under required_sound by the spec, but it also says "overlayed on every clip", so
    # required_overlay may fire as well. Only the two codes of the spec's list are allowed, required_sound must be there.
    got = req.unmet(camp(brief="Song clip MUST be overlayed on every clip."))
    assert "required_sound" in got and set(got) <= {"required_sound", "required_overlay"}, got
    got = req.unmet(camp(brief=wrap("Song clip MUST be overlayed on every clip.")))
    assert "required_sound" in got and set(got) <= {"required_sound", "required_overlay"}, got


@pytest.mark.parametrize("line, expected", BRIEF_LINES, ids=LINE_IDS)
def test_matching_ignores_letter_case(req, line, expected):
    assert req.unmet(camp(brief=line.upper())) == expected
    assert req.unmet(camp(brief=line.lower())) == expected
    assert req.unmet(camp(brief=wrap(line.upper()))) == expected


@pytest.mark.parametrize("line, expected", BRIEF_LINES, ids=LINE_IDS)
def test_matching_ignores_extra_whitespace_and_line_breaks(req, line, expected):
    assert req.unmet(camp(brief=spaced(line))) == expected
    assert req.unmet(camp(brief=wrap(spaced(line)))) == expected
    assert req.unmet(camp(brief="  \n" + line + "\n\n  ")) == expected


@pytest.mark.parametrize("line, expected", [(l, e) for l, e in BRIEF_LINES if '"' in l], ids=lambda v: str(v)[:24])
def test_matching_accepts_curly_quotes_for_the_quoted_lines(req, line, expected):
    assert req.unmet(camp(brief=curly(line))) == expected
    assert req.unmet(camp(brief=wrap(curly(line)))) == expected


def test_the_sound_campaign_title_or_brief_triggers_required_sound(req):
    assert req.unmet(camp(title="PBInvesting Sound Campaign", brief=CLEAN_BRIEF)) == ["required_sound"]
    assert req.unmet(camp(title="PBInvesting SOUND CAMPAIGN", brief=CLEAN_BRIEF)) == ["required_sound"]
    assert req.unmet(camp(title="pbinvesting sound   campaign", brief=CLEAN_BRIEF)) == ["required_sound"]
    assert req.unmet(camp(title="Podcast Clips | Sound\nCampaign", brief=CLEAN_BRIEF)) == ["required_sound"]
    assert req.unmet(camp(brief="This is a Sound Campaign. Clip the podcast.")) == ["required_sound"]
    assert req.unmet(camp(brief="this is a sound campaign, clip the podcast.")) == ["required_sound"]


@pytest.mark.parametrize("title", [
    "$2,300 Abbie Gamboa 'Love Is' Music Campaign",
    "Nova Wolf Music Clipping | Music Video | $2.5 CPM",
    "$2,300 Abbie Gamboa ‘Love Is’ Music Campaign",
    "ABBIE GAMBOA MUSIC CAMPAIGN",
    "abbie gamboa music campaign",
    "Abbie Gamboa Music   Campaign",
    "Abbie Gamboa Music\nCampaign",
    "nova wolf music clipping",
    "NOVA WOLF MUSIC CLIPPING",
])
def test_a_title_calling_itself_a_music_campaign_or_music_clipping_triggers_music_campaign(req, title):
    assert req.unmet(camp(title=title, brief=CLEAN_BRIEF)) == ["music_campaign"], title


@pytest.mark.parametrize("brief", [CLEAN_BRIEF, "", None, "Clip the artist's live sets for Reels."])
def test_kind_music_triggers_music_campaign_whatever_the_text_says(req, brief):
    assert req.unmet(camp(title="Live Nights Clips", brief=brief, kind="music")) == ["music_campaign"]


def test_kind_music_comes_after_required_sound_and_before_the_later_codes(req):
    got = req.unmet(camp(brief="Official sound at 100% volume. Post on a dedicated account.", kind="music"))
    assert got == ["required_sound", "music_campaign", "dedicated_account"]


def test_a_dedicated_account_in_the_title_triggers_it(req):
    assert req.unmet(camp(title="PBInvesting Dedicated Account", brief=CLEAN_BRIEF)) == ["dedicated_account"]
    assert req.unmet(camp(title="PBINVESTING DEDICATED ACCOUNT", brief=CLEAN_BRIEF)) == ["dedicated_account"]
    assert req.unmet(camp(title="PBInvesting dedicated\n account", brief=CLEAN_BRIEF)) == ["dedicated_account"]


@pytest.mark.parametrize("brief, expected", [
    ("Official sound at 80% volume.", ["required_sound"]),
    ("Use the official sound on every clip.", ["required_sound"]),
    ("Mute all original audio.", ["required_sound"]),
    ("Mute all game audio and add the official sound.", ["required_sound"]),
    ("You must use the official song.", ["required_sound"]),
    ("Post on a dedicated account for this campaign.", ["dedicated_account"]),
    ("You need to post these on a dedicated account.", ["dedicated_account"]),
    ("Our logo overlay must be on every clip.", ["required_logo"]),
    ("Twitch.tv/someone overlay on every video.", ["required_overlay"]),
    ('Caption must say "Watch the premiere now".', ["caption_text"]),
    ('Description must include “New episode out now”.', ["caption_text"]),
    ('"Stream it everywhere" in every caption.', ["caption_text"]),
    ("Creative AI videos where Nova is the star of the story.", ["ai_generated"]),
    ("AI generated videos only.", ["ai_generated"]),
    ("80%+ Tier 1 audience.", ["audience_requirement"]),
    ("Minimum 70%+ tier 1 audience required.", ["audience_requirement"]),
])
def test_other_wordings_of_the_same_kind_of_demand_trigger_the_same_code(req, brief, expected):
    assert req.unmet(camp(brief=wrap(brief))) == expected, brief


def test_every_code_at_once_comes_back_in_the_fixed_order_each_once(req):
    brief = " ".join([
        "60%+ Tier 1 audience.",
        "Creative AI videos where TapCap is the star of the story.",
        '"Lola Lee by Rare Americans" in every caption.',
        "Twitch.tv/skiimasktimmy overlay on every clip.",
        "Post on a dedicated account.",
        "Official sound at 100% volume.",
    ])  # written in the reverse of the fixed order
    assert req.unmet(camp(brief=brief, kind="music")) == ORDER


def test_codes_are_never_repeated_however_often_the_wording_appears(req):
    brief = " ".join(["Official sound at 100% volume. Mute all movie audio. Post on a dedicated account."] * 3)
    got = req.unmet(camp(title="Foo Sound Campaign | Dedicated Account", brief=brief))
    assert got == ["required_sound", "dedicated_account"]
    got = req.unmet(camp(title="Foo Music Campaign", brief="Official sound.", kind="music"))
    assert got == ["required_sound", "music_campaign"]


def test_the_result_is_a_list_of_known_code_strings(req):
    got = req.unmet(camp(brief="Official sound at 100% volume. 60%+ Tier 1 audience.", kind="music"))
    assert isinstance(got, list) and all(isinstance(c, str) for c in got)
    assert set(got) <= set(ORDER)
    assert got == [c for c in ORDER if c in got]


# ---- must not trigger anything
CLEAN_BRIEFS = [
    ("Earn $1.80 per 1,000 verified views clipping official Bungie footage for Marathon: Symbiosis. Build hype for "
     "the December 8 update and free week by featuring Expedition PvE, Bishop, new gear, 3v3 Deathmatch, developer "
     "insights, and squad gameplay."),
    ("Clip official Marathon footage from Bungie's Symbiosis update into your own short videos and earn $2 per 1,000 "
     "views. Footage and approved music are linked below. Read the rules before you post."),
    ("Edit short-form videos from our supplied pack-opening footage and send viewers to ene.ba/bro to discover "
     "BroPacks on Eneba. See every item and the odds upfront. 18+. Post on TikTok, Reels or Shorts with #Ad. Read "
     "the full brief and rules before posting."),
    ("Get paid to turn Jamieson's podcast into viral clips! Create engaging, controversial and relatable content for "
     "TikTok and Instagram reels. Earn $2 per 1,000 eligible views."),
    ("Content must be sourced from Lacy or Stableronaldo's new Fortnite Chapter 8 streams on Dec 6th (stream links "
     "under resources). Rules & Requirements: https://reachclipping.com/GAMINGCORE"),
    "Get paid to clip ThreadGuy's content! https://www.youtube.com/@notthreadguy",
    ("Earn easy money posting GLP-1 weight loss content. Edit our source footage, create your own content, or mix "
     "our b-roll into your edits."),
    "Tag @diemarchive and point viewers to the official YouTube channel for more.",
    "Turn the sound on and watch the whole thing.",
    "Clip the podcast. No AI voiceover needed.",
    "Clip the stream and help the host grow your account.",
    "Clip the best moments and add captions.",
    "Clip the demo of an AI that makes games.",
    "Clip the debate and win over a new audience.",
    "Clip the podcast. Music is optional. Sound design is a plus. Overlays are allowed. Captions are welcome.",
]


@pytest.mark.parametrize("brief", CLEAN_BRIEFS, ids=[f"clean{i}" for i in range(len(CLEAN_BRIEFS))])
def test_a_brief_the_bot_can_do_triggers_nothing(req, brief):
    assert req.unmet(camp(brief=brief)) == []
    assert req.unmet(camp(brief=brief.upper())) == []
    assert req.unmet(camp(brief=spaced(brief))) == []


@pytest.mark.parametrize("brief", [
    "Turn the sound on for the best effect.",
    "Great sound design is a plus, but not required.",
    "Keep the original audio of the stream clear.",
    "You may add music if you like.",
    "Use trending sounds if you want.",
    "Footage and approved music are linked below.",
    "No copyrighted music. Keep it family friendly. Add captions.",
    "Sounds like a great deal for a first campaign.",
])
def test_near_misses_of_required_sound_trigger_nothing(req, brief):
    assert req.unmet(camp(brief=brief)) == []
    assert req.unmet(camp(brief=wrap(brief))) == []


@pytest.mark.parametrize("title", [
    "Music Festival Highlights Clips",
    "Live Music and Podcast Clips",
    "It's Personal Podcast Clipping Campaign",
    "Podcast Clipping Campaign",
    "Gaming Campaign",
    "Clip the Daily Podcast",
])
def test_near_misses_of_music_campaign_trigger_nothing(req, title):
    assert req.unmet(camp(title=title)) == []
    assert req.unmet(camp(title=title, brief="Clip Nova's live music sets and the new songs.")) == []


@pytest.mark.parametrize("brief", [
    "Grow your account with every post.",
    "Create an account on Eneba to see the odds.",
    "Our dedicated team reads every submission.",
    "Show the app and tell viewers to open an account.",
])
def test_near_misses_of_dedicated_account_trigger_nothing(req, brief):
    assert req.unmet(camp(brief=wrap(brief))) == []


@pytest.mark.parametrize("brief", [
    "No editing, cropping, captions or overlays allowed.",
    "Feel free to add text overlays.",
    "Add a text hook over the first seconds.",
])
def test_near_misses_of_required_overlay_trigger_nothing(req, brief):
    assert req.unmet(camp(brief=wrap(brief))) == []


@pytest.mark.parametrize("brief", [
    "Add captions to every clip.",
    "Tag @diemarchive in every caption.",
    "Include #Ad in every caption.",
    "Write your own caption for each post.",
    "Put the hashtag #ad and the mention @brand in the description.",
])
def test_near_misses_of_caption_text_trigger_nothing(req, brief):
    assert req.unmet(camp(brief=wrap(brief))) == []


@pytest.mark.parametrize("brief", [
    "No AI voiceover needed.",
    "Clip the demo of an AI that makes games.",
    "Show how the AI assistant answers questions.",
])
def test_near_misses_of_ai_generated_trigger_nothing(req, brief):
    assert req.unmet(camp(brief=wrap(brief))) == []


@pytest.mark.parametrize("brief", [
    "Grow your audience on Reels.",
    "Make content your audience will love.",
    "Show the app to an audience of gamers.",
])
def test_near_misses_of_audience_requirement_trigger_nothing(req, brief):
    assert req.unmet(camp(brief=wrap(brief))) == []


def test_an_empty_or_missing_brief_and_a_plain_kind_trigger_nothing(req):
    assert req.unmet(camp(brief="")) == []
    assert req.unmet(camp(brief=None)) == []
    assert req.unmet(camp(title="", brief="")) == []
    for kind in ("clipping", "app_promo", "ugc"):
        assert req.unmet(camp(kind=kind)) == []


# ---- purity
def test_only_title_brief_and_kind_matter(req):
    noisy = dict(
        id="official-sound-campaign", url="https://example.com/official-sound-dedicated-account",
        source_footage_urls=["https://example.com/official-sound-mute-all-audio"],
        required_tags=["#officialsound", "#dedicatedaccount"], required_mentions=["@soundcampaign"],
        platforms=["instagram", "youtube", "tiktok"], cpm_by_platform={"instagram": 9.0}, score=99.0,
        score_factors={"gated": True, "gate_reasons": ["requirements_unmet:required_sound"],
                       "note": "Official sound at 100% volume. Music Campaign. 60%+ Tier 1 audience."},
        requires_application=True, budget_total=1.0, fetched_at="2020-01-01T00:00:00+00:00")
    assert req.unmet(camp(**noisy)) == []
    assert req.unmet(camp(brief="Official sound at 100% volume.", **noisy)) == ["required_sound"]


def test_unmet_is_deterministic_never_changes_the_campaign_and_returns_a_fresh_list(req, guards):
    c = camp(brief="Official sound at 100% volume. Post on a dedicated account.", kind="music")
    before = dataclasses.asdict(c)
    first = req.unmet(c)
    assert first == ["required_sound", "music_campaign", "dedicated_account"]
    first.append("tampered")
    again = req.unmet(c)
    assert again == ["required_sound", "music_campaign", "dedicated_account"], "the caller's list must not leak back"
    assert dataclasses.asdict(c) == before
    assert guards.net == [] and guards.proc == []


def test_unmet_needs_no_database_no_config_and_no_clock(req, monkeypatch):
    # called before any env fixture exists and with the clock broken: pure
    import time

    def boom(*a, **k):
        raise AssertionError("the checker must not look at the clock")

    monkeypatch.setattr(time, "time", boom)
    assert req.unmet(camp(brief="Official sound at 100% volume.")) == ["required_sound"]
    assert req.unmet(camp()) == []


def test_describe_gives_a_plain_sentence_for_every_code(req):
    seen = {}
    for code in ORDER:
        text = req.describe(code)
        assert isinstance(text, str) and text.strip() == text and len(text) >= 15, (code, text)
        assert "\n" not in text and "_" not in text, f"{code}: {text!r} reads like a code, not a sentence"
        assert code not in text, (code, text)
        assert chr(0x2014) not in text, "no em dash"
        assert re.search(r"[A-Za-z]{3,}\s+[A-Za-z]{2,}\s+[A-Za-z]{2,}", text), (code, text)
        seen[code] = text
    assert len(set(seen.values())) == len(ORDER), f"every code has its own sentence: {seen}"
    assert req.describe("required_sound") != req.describe("music_campaign")


def test_describe_mentions_what_each_code_is_about(req):
    topic = {"required_sound": "sound", "music_campaign": "music", "dedicated_account": "account",
             "required_overlay": "overlay", "caption_text": "caption", "ai_generated": "AI",
             "audience_requirement": "audience"}
    for code, word in topic.items():
        assert word.lower() in req.describe(code).lower(), (code, req.describe(code))


# ================================================================================================================
# 2. the scoring gate
# ================================================================================================================
@pytest.fixture
def frozen(monkeypatch):
    from datetime import datetime, timezone

    from loopclock import FakeClock

    FakeClock(datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)).install(monkeypatch)


@pytest.fixture
def cfg(make_env, frozen):
    return make_env().cfg


def scored(cfg, **over):
    from autoclip import scout

    return scout.score(make_campaign(**over), cfg)


def req_reasons(c) -> list[str]:
    return [g for g in c.score_factors.get("gate_reasons", []) if str(g).startswith("requirements_unmet:")]


def test_a_clean_campaign_scores_and_is_not_gated_by_requirements(cfg):
    c = scored(cfg)
    assert c.score > 0, "control: the default campaign scores"
    assert not c.score_factors.get("gated")
    assert req_reasons(c) == []


# the audience rule is a warning only (ROUND-SPEC.md 1.6): it is not a scoring gate any more
GATING_LINES = [(l, e) for l, e in BRIEF_LINES if e != ["audience_requirement"]]
GATING_IDS = [line[:28] for line, _ in GATING_LINES]


@pytest.mark.parametrize("line, expected", GATING_LINES, ids=GATING_IDS)
def test_a_campaign_with_unmet_requirements_scores_zero_and_is_gated_with_one_reason_per_code(cfg, line, expected):
    assert scored(cfg).score > 0, "control: the same campaign without the line scores"
    c = scored(cfg, brief_text=wrap(line))
    assert c.score == 0.0, c.score_factors
    assert c.score_factors["gated"] is True
    assert req_reasons(c) == [f"requirements_unmet:{code}" for code in expected]


def test_a_music_kind_campaign_is_gated_with_music_campaign(cfg):
    c = scored(cfg, kind="music")
    assert c.score == 0.0 and c.score_factors["gated"] is True
    assert req_reasons(c) == ["requirements_unmet:music_campaign"]
    assert scored(cfg, kind="clipping").score > 0, "control: only the kind differs"


def test_each_code_gets_its_own_entry_without_duplicates(cfg):
    brief = "Official sound at 100% volume. Post on a dedicated account. 60%+ Tier 1 audience."
    c = scored(cfg, brief_text=brief, kind="music")
    assert c.score == 0.0 and c.score_factors["gated"] is True
    assert req_reasons(c) == ["requirements_unmet:required_sound", "requirements_unmet:music_campaign",
                              "requirements_unmet:dedicated_account"], "no gate for the audience rule (a warning only)"
    reasons = list(c.score_factors["gate_reasons"])
    assert len(reasons) == len(set(reasons)), "no duplicate reason"


def test_requirements_join_the_other_hard_gates_instead_of_replacing_them(cfg):
    c = scored(cfg, brief_text="Official sound at 100% volume.", cpm_by_platform={})
    assert c.score == 0.0 and c.score_factors["gated"] is True
    reasons = c.score_factors["gate_reasons"]
    assert "no_payout_rate" in reasons, reasons
    assert "requirements_unmet:required_sound" in reasons, reasons


def test_a_gated_requirement_campaign_stays_zero_however_good_the_payout_is(cfg):
    best = dict(cpm_by_platform={"instagram": 40.0}, max_payout_per_clip=5000.0, budget_total=1e6, budget_spent=0.0)
    assert scored(cfg, **best).score > 0, "control"
    c = scored(cfg, brief_text="Mute all movie audio.", **best)
    assert c.score == 0.0 and c.score_factors["gated"] is True


def test_scoring_a_gated_campaign_does_not_change_the_campaign_it_was_given(cfg):
    from autoclip import scout

    c = make_campaign(brief_text="Official sound at 100% volume.")
    before = dataclasses.asdict(c)
    out = scout.score(c, cfg)
    assert out.score == 0.0
    assert dataclasses.asdict(c) == before


# ================================================================================================================
# the world of the loop tests
# ================================================================================================================
GOOD, BLOCKED, OTHER = "cr-good", "cr-blocked", "cr-other"
BASE_BRIEF = "Clip the best moments of the podcast episode and add captions."
FAR_END = "2027-06-30T00:00:00+00:00"  # make_campaign ends on 2026-12-06, which tests that move time past would hit

# how a campaign gets blocked: (extra brief text, kind, expected campaign_block reason)
BLOCKS = {
    "required_sound": ("Official sound at 100% volume.", "clipping", "requirements: required_sound"),
    "music_kind": ("", "music", "requirements: music_campaign"),
    "dedicated_account": ("Post on a dedicated account.", "clipping", "requirements: dedicated_account"),
    "flag": ("", "clipping", "required sound"),
}
BLOCK_IDS = list(BLOCKS)


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=10, clip_buffer=8)
    return e


def title_of(cid: str) -> str:
    return f"Podcast Show {cid}"


def put(env, cid: str, score: float, status: str = "joined", block: str | None = None, **over):
    """A campaign every account of the fleet can work on (instagram and youtube, a podcast brief), optionally blocked."""
    extra, kind, _reason = BLOCKS[block] if block else ("", "clipping", None)
    c = make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}", title=title_of(cid), kind=kind,
                      brief_text=(BASE_BRIEF + " " + extra).strip(), platforms=list(BOTH),
                      cpm_by_platform={p: 3.0 for p in BOTH}, score=float(score),
                      ends_at=FAR_END, **over)  # live well past every moment a test moves the clock to
    pick_campaign(env, c, status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
    env.conn.commit()
    if block == "flag":
        flag(env, cid)
    return c


def flag(env, cid: str, age: timedelta = timedelta(hours=2)) -> None:
    kv_set(env, f"requires_sound:{cid}", iso(utcnow() - age))


def lift(env, cid: str, block: str) -> None:
    """Take the block away again: the flag is removed, or the campaign's text becomes plain."""
    if block == "flag":
        env.conn.execute("DELETE FROM kv WHERE key=?", (f"requires_sound:{cid}",))
    else:
        raw = env.rows("SELECT json FROM campaigns WHERE id=?", (cid,))[0][0]
        payload = json.loads(raw)
        payload.update(kind="clipping", brief_text=BASE_BRIEF, title=title_of(cid))
        env.conn.execute("UPDATE campaigns SET json=? WHERE id=?", (json.dumps(payload), cid))
    env.conn.commit()


def clip(env, tmp_path, cid: str, name: str, score: float, platform: str = "instagram") -> int:
    path = tmp_path / f"{cid}-{name}-{platform}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    clip_id = seed_ready_clip(env, campaign_id=cid, path=path, platform=platform)
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload.update(score=float(score), phash=f"ph-{cid}-{name}-{platform}")
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
    env.conn.commit()
    return clip_id


def stored(env, cid: str):
    from autoclip import db

    c = db.get_campaign(env.conn, cid)
    assert c is not None, cid
    return c


# ================================================================================================================
# 3. campaign_block
# ================================================================================================================
def test_setup_a_flag_is_a_kv_row_the_existing_loop_reads(env, loop, now):
    put(env, GOOD, 50.0)
    assert loop.sound_blocked(env.conn, GOOD, now=now) is False
    flag(env, GOOD)
    assert loop.sound_blocked(env.conn, GOOD, now=now) is True, "setup: the flag key of the existing suites is live"


def test_a_plain_campaign_has_no_block(env, loop, now):
    put(env, GOOD, 50.0)
    assert loop.campaign_block(env.conn, stored(env, GOOD), now) is None
    assert loop.campaign_block(env.conn, stored(env, GOOD)) is None
    assert loop.campaign_block(env.conn, make_campaign()) is None, "a campaign that is not even stored"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_each_block_has_its_reason(env, loop, now, block):
    put(env, BLOCKED, 50.0, block=block)
    reason = loop.campaign_block(env.conn, stored(env, BLOCKED), now)
    assert reason == BLOCKS[block][2]
    assert isinstance(reason, str)


@pytest.mark.parametrize("status", ["new", "open", "picked", "joined", "gated", "done"])
def test_the_block_does_not_depend_on_the_campaign_status(env, loop, now, status):
    put(env, BLOCKED, 50.0, status=status, block="required_sound")
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now) == "requirements: required_sound"
    put(env, OTHER, 50.0, status=status, block="flag")
    assert loop.campaign_block(env.conn, stored(env, OTHER), now) == "required sound"


def test_several_unmet_requirements_are_listed_in_order_with_a_comma_and_a_space(env, loop, now):
    c = make_campaign(brief_text="Official sound at 100% volume. Post on a dedicated account.", kind="music")
    assert loop.campaign_block(env.conn, c, now) == "requirements: required_sound, music_campaign, dedicated_account"
    assert loop.campaign_block(env.conn, make_campaign(brief_text="60%+ Tier 1 audience. Mute all movie audio."),
                               now) == "requirements: required_sound"


def test_requirements_come_first_when_a_live_flag_is_there_too(env, loop, now):
    put(env, BLOCKED, 50.0, block="required_sound")
    flag(env, BLOCKED)
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now) == "requirements: required_sound"
    put(env, OTHER, 50.0, block="music_kind")
    flag(env, OTHER)
    assert loop.campaign_block(env.conn, stored(env, OTHER), now) == "requirements: music_campaign"


def test_the_flag_blocks_only_while_it_is_live(env, loop, now):
    put(env, BLOCKED, 50.0)
    flag(env, BLOCKED, age=timedelta(days=6))
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now) == "required sound"
    flag(env, BLOCKED, age=timedelta(days=8))
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now) is None, "an expired flag no longer blocks"
    flag(env, BLOCKED, age=timedelta(days=30))
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now) is None


def test_the_flag_is_judged_at_the_given_time(env, loop, now):
    put(env, BLOCKED, 50.0)
    flag(env, BLOCKED, age=timedelta(0))
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now + timedelta(days=6, hours=23)) == "required sound"
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now + timedelta(days=7, hours=1)) is None


def test_the_flag_of_one_campaign_blocks_only_that_campaign(env, loop, now):
    put(env, BLOCKED, 50.0)
    put(env, GOOD, 50.0)
    flag(env, BLOCKED)
    assert loop.campaign_block(env.conn, stored(env, BLOCKED), now) == "required sound"
    assert loop.campaign_block(env.conn, stored(env, GOOD), now) is None


def test_campaign_block_changes_nothing(env, loop, now):
    put(env, BLOCKED, 50.0, block="required_sound")
    flag(env, BLOCKED)
    put(env, GOOD, 40.0)
    before = (env.rows("SELECT * FROM kv ORDER BY key"), env.rows("SELECT * FROM campaigns ORDER BY id"),
              env.rows("SELECT * FROM clips ORDER BY id"))
    for cid in (BLOCKED, GOOD):
        loop.campaign_block(env.conn, stored(env, cid), now)
    after = (env.rows("SELECT * FROM kv ORDER BY key"), env.rows("SELECT * FROM campaigns ORDER BY id"),
             env.rows("SELECT * FROM clips ORDER BY id"))
    assert after == before


# ================================================================================================================
# 4. the heavy picker
# ================================================================================================================
def test_setup_the_picker_takes_the_higher_ranked_campaign_for_each_kind_of_job(env, loop, now):
    # control, holds today: with nothing blocked the best score wins a join, a fetch and a clip
    put(env, BLOCKED, 90.0, status="open")
    put(env, GOOD, 40.0, status="open")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job[0] == "join" and job_cid(job) == BLOCKED


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_campaign_is_not_joined_while_another_one_is(env, loop, now, block):
    put(env, BLOCKED, 90.0, status="open", block=block)
    put(env, GOOD, 40.0, status="open")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == GOOD, f"a blocked campaign must not be joined: {job}"
    lift(env, BLOCKED, block)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job[0] == "join" and job_cid(job) == BLOCKED, "control: without the block the higher ranked one is joined"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_campaign_alone_is_never_joined(env, loop, now, block):
    put(env, BLOCKED, 90.0, status="open", block=block)
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    lift(env, BLOCKED, block)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == BLOCKED, "control"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_joined_campaign_is_not_fetched(env, loop, now, block):
    put(env, BLOCKED, 90.0, block=block)
    put(env, GOOD, 40.0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == GOOD, job
    lift(env, BLOCKED, block)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job[0] == "fetch" and job_cid(job) == BLOCKED, "control: the higher ranked campaign is fetched"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_joined_campaign_alone_is_not_fetched(env, loop, now, block):
    put(env, BLOCKED, 90.0, block=block)
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    lift(env, BLOCKED, block)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == BLOCKED, "control"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_campaigns_footage_is_not_clipped_while_other_footage_is(env, loop, now, block):
    put(env, BLOCKED, 90.0, block=block)
    put(env, GOOD, 40.0)
    add_sources(env, BLOCKED, 2)
    add_sources(env, GOOD, 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip", job
    source, campaign = job[1]
    assert campaign.id == GOOD and source.sha256 == f"{GOOD}-src0", (campaign.id, source.sha256)
    lift(env, BLOCKED, block)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job[0] == "clip" and job[1][1].id == BLOCKED, "control: the higher ranked campaign is clipped"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_campaigns_footage_alone_is_not_clipped(env, loop, now, block):
    put(env, BLOCKED, 90.0, block=block)
    add_sources(env, BLOCKED, 3)
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    lift(env, BLOCKED, block)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and job[1][1].id == BLOCKED, "control"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_the_heavy_job_never_runs_fetch_clip_or_join_for_a_blocked_campaign(env, loop, tmp_path, monkeypatch, block):
    put(env, BLOCKED, 90.0, status="open", block=block)
    put(env, "cr-blocked-joined", 80.0, block=block)
    put(env, "cr-blocked-footage", 70.0, block=block)
    add_sources(env, "cr-blocked-footage", 2)
    joins = install_join(monkeypatch)
    fetches = install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    clips = install_clip(monkeypatch, default="ok")
    for _ in range(5):
        loop.heavy_job(env.cfg)
    assert joins["ids"] == [] and fetches["ids"] == [] and clips["shas"] == [], (joins, fetches, clips)
    for cid in (BLOCKED, "cr-blocked-joined", "cr-blocked-footage"):
        lift(env, cid, block)
    for _ in range(5):
        loop.heavy_job(env.cfg)
    assert joins["ids"] or fetches["ids"] or clips["shas"], "control: the same world does work once the block is gone"


@pytest.mark.parametrize("block", ["required_sound", "flag"])
def test_when_the_best_ranked_campaigns_are_all_blocked_the_picker_goes_down_the_ranking(env, loop, now, block):
    for i, score in enumerate((95.0, 90.0, 85.0)):
        put(env, f"cr-b{i}", score, block=block)
        add_sources(env, f"cr-b{i}", 1)
    put(env, GOOD, 10.0)
    add_sources(env, GOOD, 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and job[1][1].id == GOOD


def test_an_expired_flag_unblocks_the_campaign_for_the_picker(env, loop, now):
    put(env, BLOCKED, 90.0)
    put(env, GOOD, 40.0)
    add_sources(env, BLOCKED, 1)
    add_sources(env, GOOD, 1)
    flag(env, BLOCKED, age=timedelta(days=6))
    assert loop.pick_heavy_job(env.conn, env.cfg, now)[1][1].id == GOOD
    assert loop.pick_heavy_job(env.conn, env.cfg, now + timedelta(days=2))[1][1].id == BLOCKED, \
        "eight days after it was seen the flag has lapsed"


def test_a_flag_that_is_already_old_does_not_block(env, loop, now):
    put(env, BLOCKED, 90.0)
    put(env, GOOD, 40.0)
    add_sources(env, BLOCKED, 1)
    add_sources(env, GOOD, 1)
    flag(env, BLOCKED, age=timedelta(days=8))
    assert loop.pick_heavy_job(env.conn, env.cfg, now)[1][1].id == BLOCKED


# ================================================================================================================
# 5. nothing of a blocked campaign is posted
# ================================================================================================================
def asked(env, loop, now, account: str):
    out = loop.post_stage(env.conn, env.cfg, now=now, account_id=account, dry_run=True)
    assert out, f"post_stage gave nothing for {account}"
    return out[0]


def order(env, loop, now, account: str = "ig1", limit: int = 8) -> list[int]:
    got: list[int] = []
    for _ in range(limit):
        out = asked(env, loop, now, account)
        if out.get("action") != "would_post":
            break
        chosen = int(out["clip"])
        got.append(chosen)
        env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (chosen,))
        env.conn.commit()
    return got


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_blocked_campaigns_clip_is_not_chosen_even_when_it_scores_higher(env, loop, now, tmp_path, block):
    put(env, BLOCKED, 90.0, block=block)
    put(env, GOOD, 40.0)
    high = clip(env, tmp_path, BLOCKED, "a", 95.0)
    low = clip(env, tmp_path, GOOD, "a", 60.0)
    assert order(env, loop, now) == [low], "only the clip of the campaign that is not blocked is ever chosen"
    env.conn.execute("UPDATE clips SET status='ready' WHERE id IN (?, ?)", (high, low))
    env.conn.commit()
    lift(env, BLOCKED, block)
    assert order(env, loop, now) == [high, low], "control: without the block the higher scored clip goes first"


@pytest.mark.parametrize("block", BLOCK_IDS)
@pytest.mark.parametrize("account, platform", [("ig1", "instagram"), ("yt1", "youtube")])
def test_a_blocked_campaigns_only_ready_clip_is_never_chosen_by_any_account(env, loop, now, tmp_path, block, account,
                                                                            platform):
    put(env, BLOCKED, 90.0, block=block)
    only = clip(env, tmp_path, BLOCKED, "a", 95.0, platform=platform)
    res = asked(env, loop, now, account)
    assert res["action"] == "skip" and "no eligible clip" in res["reason"], res
    lift(env, BLOCKED, block)
    res = asked(env, loop, now, account)
    assert res["action"] == "would_post" and res["clip"] == only, f"control: without the block it posts: {res}"


def test_every_clip_of_a_blocked_campaign_is_set_aside_not_just_the_best(env, loop, now, tmp_path):
    put(env, BLOCKED, 90.0, block="required_sound")
    put(env, GOOD, 40.0)
    for i in range(4):
        clip(env, tmp_path, BLOCKED, f"b{i}", 99.0 - i)
    good = [clip(env, tmp_path, GOOD, f"g{i}", 60.0 - i) for i in range(2)]
    assert order(env, loop, now) == good


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_loop_pass_never_posts_the_clip_of_a_blocked_campaign_and_leaves_it_ready(env, loop, now, tmp_path,
                                                                                    monkeypatch, block):
    put(env, BLOCKED, 90.0, block=block)
    only = clip(env, tmp_path, BLOCKED, "a", 95.0)
    spy = install_post_spy(monkeypatch)
    for _ in range(3):
        run_loop_once(env)
    assert spy.calls == [], f"posted: {[c['video_path'] for c in spy.calls]}"
    assert env.rows("SELECT status FROM clips WHERE id=?", (only,)) == [("ready",)]
    assert env.rows("SELECT COUNT(*) FROM posts") == [(0,)]
    lift(env, BLOCKED, block)
    run_loop_once(env)
    assert len(spy.calls) == 1 and str(spy.calls[0]["video_path"]).endswith(f"{BLOCKED}-a-instagram.mp4"), \
        "control: with the block gone the same clip is posted by the same pass"


def test_a_loop_pass_posts_the_good_clip_and_not_the_blocked_one(env, loop, now, tmp_path, monkeypatch):
    put(env, BLOCKED, 90.0, block="required_sound")
    put(env, GOOD, 40.0)
    clip(env, tmp_path, BLOCKED, "a", 95.0)
    clip(env, tmp_path, GOOD, "a", 60.0)
    spy = install_post_spy(monkeypatch)
    for _ in range(3):
        run_loop_once(env)
    posted = [str(c["video_path"]) for c in spy.calls]
    assert posted and all(f"{GOOD}-a" in p for p in posted), posted


# ================================================================================================================
# 6. the clip buffer
# ================================================================================================================
def fill(env, tmp_path, cid: str, per_lane: int, tag: str = "f") -> list[int]:
    """`per_lane` ready clips for each platform lane of the fleet (ig1 and yt1)."""
    ids = []
    for platform in BOTH:
        for i in range(per_lane):
            ids.append(clip(env, tmp_path, cid, f"{tag}{i}", 70.0 - i, platform=platform))
    return ids


def buffer_world(env, tmp_path, block: str, blocked_ready: int = 4, work_ready: int = 0):
    use_settings(env, top_n_campaigns=10, clip_buffer=3)
    put(env, BLOCKED, 90.0, block=block)
    add_sources(env, BLOCKED, 1)
    fill(env, tmp_path, BLOCKED, blocked_ready, tag="b")
    put(env, GOOD, 40.0)
    add_sources(env, GOOD, 1)
    if work_ready:
        fill(env, tmp_path, GOOD, work_ready, tag="g")


def test_setup_without_a_block_the_ready_clips_of_the_other_campaign_fill_the_lanes(env, loop, tmp_path):
    use_settings(env, top_n_campaigns=10, clip_buffer=3)
    put(env, BLOCKED, 90.0)
    put(env, GOOD, 40.0)
    add_sources(env, GOOD, 1)
    fill(env, tmp_path, BLOCKED, 4, tag="b")
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD)) is False, "control: 4 ready clips in each lane, buffer 3"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_ready_clips_of_a_blocked_campaign_do_not_fill_the_buffer(env, loop, now, tmp_path, block):
    buffer_world(env, tmp_path, block)
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD)) is True, "the buffer holds nothing that can be posted"
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and job[1][1].id == GOOD and job[1][0].sha256 == f"{GOOD}-src0", job
    lift(env, BLOCKED, block)
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD)) is False, "control: unblocked, the lanes are full"


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_the_heavy_job_clips_the_workable_footage_although_blocked_clips_fill_the_buffer(env, loop, tmp_path, monkeypatch,
                                                                                        block):
    buffer_world(env, tmp_path, block)
    clips = install_clip(monkeypatch, default="ok")
    out = loop.heavy_job(env.cfg)
    assert out.startswith("clipped"), out
    assert clips["shas"] == [f"{GOOD}-src0"]


@pytest.mark.parametrize("block", ["required_sound", "flag"])
@pytest.mark.parametrize("work_ready, allowed", [(0, True), (2, True), (3, False), (5, False)])
def test_only_the_clips_of_campaigns_that_can_be_posted_count_toward_the_buffer(env, loop, tmp_path, block, work_ready,
                                                                               allowed):
    buffer_world(env, tmp_path, block, blocked_ready=5, work_ready=work_ready)
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD)) is allowed, \
        f"{work_ready} postable clips per lane, buffer 3, plus 5 blocked ones per lane"


def test_a_lane_stays_open_when_only_blocked_clips_sit_in_it(env, loop, tmp_path):
    # ig1 holds three postable clips (full), yt1 holds only blocked ones: the campaign still has room on yt1
    use_settings(env, top_n_campaigns=10, clip_buffer=3)
    put(env, BLOCKED, 90.0, block="required_sound")
    put(env, GOOD, 40.0)
    add_sources(env, GOOD, 1)
    for i in range(3):
        clip(env, tmp_path, GOOD, f"g{i}", 60.0 - i, platform="instagram")
    for i in range(5):
        clip(env, tmp_path, BLOCKED, f"b{i}", 70.0 - i, platform="youtube")
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD)) is True
    for i in range(3):
        clip(env, tmp_path, GOOD, f"y{i}", 50.0 - i, platform="youtube")
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD)) is False, "both lanes hold three postable clips"


def test_the_buffer_counts_blocked_clips_again_when_the_flag_lapses(env, loop, tmp_path, now):
    buffer_world(env, tmp_path, "flag")
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD), now) is True
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD), now + timedelta(days=6)) is True
    assert loop.clip_allowed(env.conn, env.cfg, stored(env, GOOD), now + timedelta(days=8)) is False, \
        "after the flag lapsed those clips can be posted again, so they fill the buffer again"
    # control: at that later time the campaigns are still live, a ready clip of GOOD is postable
    assert stored(env, GOOD).ends_at > iso(now + timedelta(days=30))
    clip(env, tmp_path, GOOD, "live", 60.0)
    res = asked(env, loop, now + timedelta(days=8), "ig1")
    assert res["action"] == "would_post", f"the campaigns must be live at now + 8 days: {res}"


# ================================================================================================================
# 7. nothing is deleted or re-statused; the one-time owner notice and warn event
# ================================================================================================================
def snapshot(env):
    """Every clip of a blocked campaign (all columns) and the status of every blocked campaign."""
    return (env.rows("SELECT * FROM clips WHERE campaign_id LIKE 'cr-blocked%' ORDER BY id"),
            env.rows("SELECT id, status FROM campaigns WHERE id LIKE 'cr-blocked%' ORDER BY id"))


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_blocked_clips_and_campaign_statuses_are_left_exactly_as_they_were(env, loop, now, tmp_path, monkeypatch, block):
    put(env, BLOCKED, 90.0, status="joined", block=block)
    put(env, "cr-blocked-open", 80.0, status="open", block=block)
    put(env, "cr-blocked-picked", 70.0, status="picked", block=block)
    put(env, GOOD, 40.0, status="joined")
    fill(env, tmp_path, BLOCKED, 3, tag="b")
    clip(env, tmp_path, "cr-blocked-picked", "p", 80.0)
    add_sources(env, BLOCKED, 1)
    install_post_spy(monkeypatch)
    install_clip(monkeypatch, default="ok")
    install_fetch(monkeypatch, env, tmp_path, per_campaign=1)
    install_join(monkeypatch)
    before = snapshot(env)
    ready_before = env.rows("SELECT id FROM clips WHERE status='ready' AND campaign_id IN (?, ?) ORDER BY id",
                            (BLOCKED, "cr-blocked-picked"))
    assert len(ready_before) == 7
    for _ in range(3):
        run_loop_once(env)
        loop.heavy_job(env.cfg)
    after = snapshot(env)
    assert after == before, "a blocked campaign's clips and every campaign status must be untouched"
    assert env.rows("SELECT id FROM clips WHERE status='ready' AND campaign_id IN (?, ?) ORDER BY id",
                    (BLOCKED, "cr-blocked-picked")) == ready_before


def test_lifting_the_block_makes_the_same_clips_usable_again(env, loop, now, tmp_path):
    put(env, BLOCKED, 90.0, block="required_sound")
    ids = fill(env, tmp_path, BLOCKED, 1, tag="b")
    assert order(env, loop, now, "ig1") == [] and order(env, loop, now, "yt1") == []
    lift(env, BLOCKED, "required_sound")
    assert sorted(order(env, loop, now, "ig1") + order(env, loop, now, "yt1")) == sorted(ids)


# ---- the notice and the warn event
def log_records(env) -> list[dict]:
    out: list[dict] = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def notice_texts(env, needle: str) -> list[str]:
    """The owner notices that mention `needle`: the larger set of the notify_owner log events and the needs-you lines."""
    logged = [json.dumps(r, default=str, ensure_ascii=False) for r in log_records(env)
              if r.get("notify_owner") and needle in json.dumps(r, default=str, ensure_ascii=False)]
    path = env.cfg.logs_dir / "needs-you.md"
    lines = [ln for ln in (path.read_text(encoding="utf-8").splitlines() if path.exists() else []) if needle in ln]
    return logged if len(logged) >= len(lines) else lines


WARN_MSG = "joined campaign blocked"


def warn_events(env, cid: str) -> list[dict]:
    """The plain warn event of Clarification 1: level warn, no notify_owner, msg exactly WARN_MSG, for this campaign id."""
    return [r for r in log_records(env)
            if str(r.get("level", "")).lower() in ("warn", "warning") and not r.get("notify_owner")
            and r.get("msg") == WARN_MSG and r.get("campaign_id") == cid]


def told(env, cid: str) -> int:
    return len(notice_texts(env, title_of(cid)))


def warned(env, cid: str) -> int:
    return len(warn_events(env, cid))


@pytest.mark.parametrize("block", BLOCK_IDS)
def test_a_joined_blocked_campaign_tells_the_owner_once_and_logs_one_warn(env, loop, block):
    put(env, BLOCKED, 90.0, status="joined", block=block)
    assert told(env, BLOCKED) == 0 and warned(env, BLOCKED) == 0
    run_loop_once(env)
    assert told(env, BLOCKED) == 1, notice_texts(env, title_of(BLOCKED))
    assert warned(env, BLOCKED) == 1, warn_events(env, BLOCKED)
    (event,) = warn_events(env, BLOCKED)
    assert event.get("reason") == BLOCKS[block][2], event
    assert event.get("reason") == loop.campaign_block(env.conn, stored(env, BLOCKED), utcnow()), event
    for _ in range(4):
        run_loop_once(env)
        loop.heavy_job(env.cfg)
    assert told(env, BLOCKED) == 1, "later passes are silent"
    assert warned(env, BLOCKED) == 1, "later passes log nothing more"


def test_the_notice_names_the_requirement_in_plain_words(env, req):
    # ASSUMPTION: "the reason in plain words" is requirements.describe(code) for every code of the block
    put(env, BLOCKED, 90.0, status="joined", block="dedicated_account")
    run_loop_once(env)
    (text,) = notice_texts(env, title_of(BLOCKED))
    assert req.describe("dedicated_account").lower() in text.lower(), text


def test_the_notice_for_a_campaign_with_two_codes_names_both(env, req):
    put(env, BLOCKED, 90.0, status="joined", block="required_sound")
    payload = json.loads(env.rows("SELECT json FROM campaigns WHERE id=?", (BLOCKED,))[0][0])
    payload["brief_text"] += " Post on a dedicated account."
    env.conn.execute("UPDATE campaigns SET json=? WHERE id=?", (json.dumps(payload), BLOCKED))
    env.conn.commit()
    run_loop_once(env)
    (text,) = notice_texts(env, title_of(BLOCKED))
    assert req.describe("required_sound").lower() in text.lower()
    assert req.describe("dedicated_account").lower() in text.lower()


def test_the_notice_for_a_live_flag_names_the_campaign_and_the_sound(env):
    put(env, BLOCKED, 90.0, status="joined", block="flag")
    run_loop_once(env)
    (text,) = notice_texts(env, title_of(BLOCKED))
    assert "sound" in text.lower(), text


def test_each_blocked_campaign_gets_its_own_notice_and_warn(env, loop):
    put(env, BLOCKED, 90.0, status="joined", block="required_sound")
    put(env, OTHER, 80.0, status="joined", block="flag")
    put(env, "cr-third", 70.0, status="joined", block="music_kind")
    run_loop_once(env)
    for cid in (BLOCKED, OTHER, "cr-third"):
        assert told(env, cid) == 1, (cid, notice_texts(env, title_of(cid)))
        assert warned(env, cid) == 1, (cid, warn_events(env, cid))
    for _ in range(3):
        run_loop_once(env)
    for cid in (BLOCKED, OTHER, "cr-third"):
        assert told(env, cid) == 1 and warned(env, cid) == 1, cid


def test_a_campaign_that_is_not_blocked_gets_no_notice_and_no_warn(env):
    put(env, GOOD, 90.0, status="joined")
    add_sources(env, GOOD, 1)
    for _ in range(3):
        run_loop_once(env)
    assert told(env, GOOD) == 0 and warned(env, GOOD) == 0


def test_a_campaign_that_becomes_blocked_later_is_noticed_then(env):
    put(env, BLOCKED, 90.0, status="joined")
    for _ in range(2):
        run_loop_once(env)
    assert told(env, BLOCKED) == 0
    flag(env, BLOCKED)
    run_loop_once(env)
    assert told(env, BLOCKED) == 1 and warned(env, BLOCKED) == 1
    run_loop_once(env)
    assert told(env, BLOCKED) == 1 and warned(env, BLOCKED) == 1


def test_an_expired_flag_gives_no_notice_and_the_campaign_is_worked(env, loop, now, tmp_path, monkeypatch):
    put(env, BLOCKED, 90.0, status="joined")
    flag(env, BLOCKED, age=timedelta(days=8))
    clip(env, tmp_path, BLOCKED, "a", 90.0)
    spy = install_post_spy(monkeypatch)
    run_loop_once(env)
    assert told(env, BLOCKED) == 0 and warned(env, BLOCKED) == 0
    assert len(spy.calls) == 1, "the campaign with an old flag posts its clip"


def test_a_lapsing_flag_unblocks_posting_with_the_clock(env, loop, now, tmp_path):
    put(env, BLOCKED, 90.0, status="joined")
    only = clip(env, tmp_path, BLOCKED, "a", 90.0)
    flag(env, BLOCKED, age=timedelta(days=6))
    assert asked(env, loop, now, "ig1")["action"] == "skip"
    res = asked(env, loop, now + timedelta(days=2), "ig1")
    assert res["action"] == "would_post" and res["clip"] == only, res


# ================================================================================================================
# 8. remote status
# ================================================================================================================
def by_id(status: dict) -> dict:
    return {e["id"]: e for e in status["campaigns"]}


def blocked_brief(extra: str) -> str:
    return f"{BASE_BRIEF} {extra}".strip()


def test_setup_a_blocked_looking_campaign_is_listed_with_the_old_fields(world):
    world.podcast("cr-b", "Podcast Blocked", brief=blocked_brief("Official sound at 100% volume."))
    (e,) = world.tick()["campaigns"]
    assert e["id"] == "cr-b" and e["requires_sound"] is False and e["status"] == "picked"


def test_every_campaign_entry_has_a_blocked_string_empty_when_not_blocked(world):
    world.podcast("cr-plain", "Podcast Plain")
    (e,) = world.tick()["campaigns"]
    assert "blocked" in e and e["blocked"] == "" and isinstance(e["blocked"], str)
    assert e["source"] == "contentrewards"
    assert set(e) == {"id", "title", "source", "niche", "status", "platforms", "requires_sound", "ready", "posted",
                      "posts", "requirements", "blocked", "warnings", "min_views", "cpm", "max_payout", "rule_links",
                      "member_rules", "rejects",
                      "key", "paused", "paused_why", "closed", "gated_why", "market_id", "need", "url",  # AD6, AD12
                      "budget_total", "budget_spent", "ends_at",  # AD12
                      "budget_read_at",  # AD23
                      "profit",  # AD29
                      "min_engagement_pct"}, sorted(e)
    assert e["profit"] is None


def test_campaign_entry_profit_field_matches_ad29_shape(world):
    """AD29: campaigns[].profit is null when no fresh number exists, else exact 10-key dict, never in money/earnings."""
    from autoclip import profit

    world.podcast("cr-plain", "Podcast Plain")
    snap_before = world.tick()
    assert snap_before["campaigns"][0]["profit"] is None

    profit.update(world.env.conn, world.env.cfg, REMOTE_NOW)
    snap = world.tick(now=REMOTE_NOW + timedelta(minutes=1))
    (e,) = snap["campaigns"]
    p = e["profit"]
    assert isinstance(p, dict)
    assert set(p) == {
        "rank", "state", "platform", "usd_per_clip", "p_paid",
        "typical_views", "need", "measured", "made", "reason",
    }
    assert isinstance(p["rank"], int) and p["rank"] >= 1
    assert p["state"] in {"keep", "test", "wait", "drop"}
    assert isinstance(p["platform"], str) and p["platform"]
    assert isinstance(p["usd_per_clip"], (int, float)) and p["usd_per_clip"] >= 0
    assert isinstance(p["p_paid"], (int, float)) and 0.0 <= p["p_paid"] <= 1.0
    assert isinstance(p["typical_views"], (int, float)) and p["typical_views"] >= 0
    assert isinstance(p["need"], (int, float)) and p["need"] >= 0
    assert isinstance(p["measured"], (int, float)) and p["measured"] >= 0
    assert isinstance(p["made"], (int, float)) and p["made"] >= 0
    assert isinstance(p["reason"], str)
    # Expectation before the clip exists is never money earned
    for section in ("money", "earnings"):
        if section in snap and isinstance(snap[section], dict):
            assert "usd_per_clip" not in snap[section]
            if isinstance(snap[section].get("total"), (int, float)):
                assert snap[section]["total"] == 0.0

    # Stale (> 48h, PR8) -> null again
    snap_stale = world.tick(now=REMOTE_NOW + timedelta(hours=49))
    assert snap_stale["campaigns"][0]["profit"] is None


def test_blocked_carries_the_campaign_block_reason(world):
    from autoclip import db

    world.podcast("cr-req", "Podcast Req", brief=blocked_brief("Official sound at 100% volume."))
    world.podcast("cr-multi", "Podcast Multi", brief=blocked_brief("Official sound at 100% volume. "
                                                                    "Post on a dedicated account."), kind="music")
    world.podcast("cr-flag", "Podcast Flag")
    world.podcast("cr-both", "Podcast Both", brief=blocked_brief("Mute all movie audio."))
    world.podcast("cr-plain", "Podcast Plain")
    world.podcast("cr-old", "Podcast Old Flag")
    now = REMOTE_NOW
    db.kv_set(world.env.conn, "requires_sound:cr-flag", iso(now - timedelta(hours=2)))
    db.kv_set(world.env.conn, "requires_sound:cr-both", iso(now - timedelta(hours=2)))
    db.kv_set(world.env.conn, "requires_sound:cr-old", iso(now - timedelta(days=8)))
    got = {cid: e["blocked"] for cid, e in by_id(world.tick()).items()}
    assert got == {
        "cr-req": "requirements: required_sound",
        "cr-multi": "requirements: required_sound, music_campaign, dedicated_account",
        "cr-flag": "required sound",
        "cr-both": "requirements: required_sound",
        "cr-plain": "",
        "cr-old": "",
    }
    flags = {cid: e["requires_sound"] for cid, e in by_id(world.tick()).items()}
    assert flags["cr-flag"] is True and flags["cr-both"] is True and flags["cr-old"] is False, \
        "requires_sound keeps meaning the live flag"


def test_the_blocked_field_follows_the_flag_over_time(world):
    from autoclip import db

    world.podcast("cr-t", "Podcast Toggle")
    assert world.tick()["campaigns"][0]["blocked"] == ""
    db.kv_set(world.env.conn, "requires_sound:cr-t", iso(REMOTE_NOW - timedelta(minutes=30)))
    assert world.tick(now=REMOTE_NOW + timedelta(minutes=1))["campaigns"][0]["blocked"] == "required sound"
    db.kv_set(world.env.conn, "requires_sound:cr-t", iso(REMOTE_NOW - timedelta(days=9)))
    assert world.tick(now=REMOTE_NOW + timedelta(minutes=2))["campaigns"][0]["blocked"] == ""


def test_a_blocked_campaigns_ready_clips_are_still_counted_as_ready(world):
    # ASSUMPTION: "ready" stays the number of rows with status ready (the clips are left as they are)
    world.podcast("cr-req", "Podcast Req", brief=blocked_brief("Official sound at 100% volume."))
    for i in range(3):
        world.clip("cr-req", f"r{i}", 60.0 + i)
    (e,) = world.tick()["campaigns"]
    assert (e["ready"], e["blocked"]) == (3, "requirements: required_sound")


def test_a_tick_does_not_touch_clips_or_statuses_of_blocked_campaigns(world):
    world.podcast("cr-req", "Podcast Req", brief=blocked_brief("Official sound at 100% volume."))
    world.clip("cr-req", "a", 80.0)
    before = world.snapshot()
    world.tick()
    world.tick()
    assert world.snapshot() == before


def test_format_status_appends_the_blocked_reason_to_the_campaign_line(world):
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=[
        {"id": "c1", "title": "Podcast Alpha", "niche": "", "status": "picked", "platforms": ["instagram"],
         "requires_sound": False, "ready": 3, "posted": 2, "posts": 5, "requirements": "x", "blocked": ""},
        {"id": "c2", "title": "Podcast Beta", "niche": "", "status": "joined", "platforms": ["youtube"],
         "requires_sound": False, "ready": 0, "posted": 11, "posts": 12, "requirements": "",
         "blocked": "requirements: required_sound, music_campaign"},
        {"id": "c3", "title": "Podcast Gamma", "niche": "", "status": "joined", "platforms": ["youtube"],
         "requires_sound": True, "ready": 1, "posted": 0, "posts": 0, "requirements": "", "blocked": "required sound"},
    ])
    out = lines_of(fmt(st))
    assert "  Podcast Alpha [picked] ready 3, posted 2" in out, "an empty blocked adds nothing"
    assert "  Podcast Beta [joined] ready 0, posted 11, blocked: requirements: required_sound, music_campaign" in out
    assert "  Podcast Gamma [joined] ready 1, posted 0, requires sound, blocked: required sound" in out


def test_format_status_of_a_real_tick_shows_the_blocked_reason(world):
    world.podcast("cr-req", "Podcast Req", brief=blocked_brief("Official sound at 100% volume."))
    world.clip("cr-req", "a", 80.0)
    world.podcast("cr-plain", "Podcast Plain")
    out = lines_of(fmt(world.tick()))
    assert "  Podcast Req [picked] (contentrewards) ready 1, posted 0, blocked: requirements: required_sound" in out
    assert "  Podcast Plain [picked] (contentrewards) ready 0, posted 0" in out
    assert not any(ln.startswith("  Podcast Plain") and "blocked" in ln for ln in out)


@pytest.mark.parametrize("account, platform", [("ig1", "instagram"), ("yt1", "youtube")])
def test_the_post_plan_skips_an_account_whose_only_ready_clips_are_blocked(world, account, platform):
    from autoclip import db

    world.podcast("cr-req", "Podcast Req", brief=blocked_brief("Official sound at 100% volume."))
    world.podcast("cr-flag", "Podcast Flag")
    world.clip("cr-req", "a", 90.0, platform=platform)
    world.clip("cr-flag", "a", 80.0, platform=platform)
    db.kv_set(world.env.conn, "requires_sound:cr-flag", iso(REMOTE_NOW - timedelta(hours=2)))
    e = plan_of(world.tick())[account]
    assert e["action"] == "skip" and "no eligible clip" in e["reason"], e
    assert e["clip"] == "" and e["campaign"] == ""
    assert e["reason"] == world.stage(account)["reason"], "the plan gives the reason the real post stage gives"
    assert world.stage(account)["action"] == "skip", "the real post stage agrees"


def test_the_post_plan_names_the_clip_of_the_campaign_that_is_not_blocked(world):
    world.podcast("cr-req", "Podcast Req", brief=blocked_brief("Official sound at 100% volume."), score=90.0)
    world.podcast("cr-free", "Podcast Free", score=40.0)
    world.clip("cr-req", "a", 99.0)
    free = world.clip("cr-free", "a", 60.0)
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(free) and e["campaign"] == "Podcast Free"
    assert str(e["clip"]) == str(world.stage("ig1")["clip"])


def test_the_post_plan_posts_the_blocked_clip_again_once_the_block_is_gone(world):
    from autoclip import db

    world.podcast("cr-flag", "Podcast Flag")
    only = world.clip("cr-flag", "a", 80.0)
    db.kv_set(world.env.conn, "requires_sound:cr-flag", iso(REMOTE_NOW - timedelta(hours=2)))
    assert plan_of(world.tick())["ig1"]["action"] == "skip"
    db.kv_set(world.env.conn, "requires_sound:cr-flag", iso(REMOTE_NOW - timedelta(days=9)))
    e = plan_of(world.tick(now=REMOTE_NOW + timedelta(minutes=1)))["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(only)
