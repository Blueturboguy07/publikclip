"""PD1 tests: campaign picture_fill and hook_first rule reading and clip.build_options.

Derived strictly from PD1 in autoclip/docs/INVARIANTS.md and public signatures.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import clip, db, memberrules, picture_rules, rulelinks
from conftest import make_campaign

SEED = 20261227
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def _prop(n: int = 40):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


# ---------------------------------------------------------------------------
# PD1 positive wordings: picture_fill
# ---------------------------------------------------------------------------

POSITIVE_PICTURE_FILL = [
    "Vertical 9:16 only, full screen, no borders and no blur fill",
    "Full-screen vertical video only.",
    "Clips must be full bleed 9:16 with no black bars.",
    "Edge-to-edge vertical video required for every submission.",
    "Submit borderless vertical clips only.",
    "Video must fill the entire screen with no letterboxing.",
    "Fill the whole frame vertically, no blurred background bands.",
    "No blurred bars or blur fill at the top or bottom.",
    "Do not use black bars or blurred bands on any clip.",
    "Never add letterbox or pillarbox bars.",
    "No borders and no split blur background.",
    "Clips must be 9:16 full-screen without borders.",
    "Crop tight so the footage fills the entire 9:16 frame.",
    "No background blur fill, keep the image full screen.",
]


@pytest.mark.parametrize("brief", POSITIVE_PICTURE_FILL)
def test_pd1_picture_fill_demands_recognized(brief: str):
    demands = picture_rules.read(brief)
    assert demands.picture_fill.strip(), f"expected picture_fill demand for: {brief!r}"
    assert demands.picture_fill.strip().lower() in brief.lower()


# ---------------------------------------------------------------------------
# PD1 near misses that MUST NOT demand picture_fill
# ---------------------------------------------------------------------------

NEAR_MISS_PICTURE_FILL = [
    # Optional settings
    "Full screen is optional.",
    "Full-screen (optional) if you want.",
    "Borderless layout is not required.",
    "Edge-to-edge framing is not necessary.",
    "Full bleed is optional for this campaign.",
    "No borders (optional).",
    "Full screen if desired, otherwise standard framing is fine.",
    # Negated demands
    "Do not require full screen on every clip.",
    "We do not need full-screen framing.",
    "Full screen is not needed for podcast clips.",
    # Bare 9:16 format
    "Vertical 9:16 only.",
    "Format: 9:16 vertical video.",
    "Export all clips in 1080x1920 9:16.",
    "Post 9:16 shorts and reels between 20 and 60 seconds.",
    # "no blur" about faces, profanity, logos, or people
    "No blur on faces.",
    "Do not blur the speaker's face.",
    "Never blur out faces or reactions.",
    "No blurring of profanity, gestures, or logos.",
    "Keep the clip raw with no face blur.",
    # "border" in unrelated senses
    "No cross-border spam accounts allowed.",
    "Do not cross the border of good taste.",
    "Keep subtitles inside the safe border of the app.",
    "No text outside the screen border.",
    "Clips from our border patrol documentary series.",
    "Keep the speaker within the frame border.",
    # Unrelated / blank
    "",
    "Clip the funniest moments from the show and post daily.",
]


@pytest.mark.parametrize("brief", NEAR_MISS_PICTURE_FILL)
def test_pd1_picture_fill_near_misses_stay_empty(brief: str):
    demands = picture_rules.read(brief)
    assert demands.picture_fill == "", (
        f"near miss unexpectedly matched picture_fill={demands.picture_fill!r} for {brief!r}"
    )


# ---------------------------------------------------------------------------
# PD1 positive and near-miss wordings: hook_first
# ---------------------------------------------------------------------------

POSITIVE_HOOK_FIRST = [
    "Start on the hook, the strongest line lands in the first 2 seconds, cut any dead air before it",
    "Open with the hook immediately.",
    "Lead with the strongest line in the first 2 seconds.",
    "Begin the clip on the hook with no slow intro.",
    "Start the video on the hook, no buildup.",
    "Hook must land in the first 2 seconds.",
    "The strongest line must hit in the first 2 seconds.",
    "Start with your best hook right away.",
]


@pytest.mark.parametrize("brief", POSITIVE_HOOK_FIRST)
def test_pd1_hook_first_demands_recognized(brief: str):
    demands = picture_rules.read(brief)
    assert demands.hook_first.strip(), f"expected hook_first demand for: {brief!r}"
    assert demands.hook_first.strip().lower() in brief.lower()


NEAR_MISS_HOOK_FIRST = [
    "Start on the hook (optional).",
    "Opening with a hook is not required.",
    "Starting on the strongest line is optional if you prefer context.",
    "Do not start with a loud hook.",
    "No need to open with a hook.",
    "Clip the funniest moments from the full episodes.",
    "Keep clips between 20 and 60 seconds.",
    "",
]


@pytest.mark.parametrize("brief", NEAR_MISS_HOOK_FIRST)
def test_pd1_hook_first_near_misses_stay_empty(brief: str):
    demands = picture_rules.read(brief)
    assert demands.hook_first == "", (
        f"near miss unexpectedly matched hook_first={demands.hook_first!r} for {brief!r}"
    )


# ---------------------------------------------------------------------------
# PD1 integration: clip.build_options reads brief, memberrules, rulelinks, rules_text
# ---------------------------------------------------------------------------

def test_pd1_build_options_passes_full_and_hook_first_from_brief(make_env):
    env = make_env()
    c = make_campaign(
        id="pd1-brief",
        title="Lick The Rapper Podcast",
        brief_text=(
            "Vertical 9:16 only, full screen, no borders and no blur fill.\n"
            "Start on the hook, the strongest line lands in the first 2 seconds."
        ),
    )
    db.save_campaign(env.conn, c, status="active")
    opts = clip.build_options(env.conn, env.cfg, c)
    assert opts["picture_layout"] == "full"
    assert opts["hook_first"] is True


def test_pd1_build_options_defaults_to_auto_and_false_on_near_misses(make_env):
    env = make_env()
    c = make_campaign(
        id="pd1-nearmiss",
        title="General Podcast",
        brief_text=(
            "Vertical 9:16 only. Keep the clip raw with no face blur. Full screen is optional. "
            "No cross-border spam. Opening with a hook is not required."
        ),
    )
    db.save_campaign(env.conn, c, status="active")
    opts = clip.build_options(env.conn, env.cfg, c)
    assert opts.get("picture_layout", "auto") == "auto"
    assert opts.get("hook_first", False) is False


def test_pd1_build_options_reads_stored_member_rules(make_env):
    env = make_env()
    c = make_campaign(
        id="pd1-member",
        title="Member Rules Show",
        brief_text="Clip funny moments and tag @showhost.",
    )
    db.save_campaign(env.conn, c, status="active")
    memberrules.store(
        env.conn,
        c.id,
        "Guidelines:\nFull screen only, no borders and no blur fill.\nStart on the hook.",
        NOW,
    )
    opts = clip.build_options(env.conn, env.cfg, c)
    assert opts["picture_layout"] == "full"
    assert opts["hook_first"] is True


def test_pd1_build_options_reads_stored_rule_links(make_env):
    env = make_env()
    rule_url = "https://docs.google.com/document/d/pd1-rules-doc/edit"
    c = make_campaign(
        id="pd1-rulelink",
        title="Linked Rules Show",
        brief_text=f"See the full rule sheet at {rule_url}",
    )
    db.save_campaign(env.conn, c, status="active")
    html = (
        "<html><body><p>Campaign Guidelines for Linked Rules Show: "
        "Every clip must be full screen with no borders and no blur fill. "
        "Start on the hook in the first 2 seconds with zero dead air before it.</p></body></html>"
    )
    rulelinks.refresh(env.conn, c, NOW, get=lambda _u: (200, html))
    opts = clip.build_options(env.conn, env.cfg, c)
    assert opts["picture_layout"] == "full"
    assert opts["hook_first"] is True


def test_pd1_build_options_only_one_demand_sets_only_that_knob(make_env):
    env = make_env()
    c_fill = make_campaign(
        id="pd1-only-fill",
        brief_text="Edge-to-edge full screen clips only, no blur fill.",
    )
    db.save_campaign(env.conn, c_fill, status="active")
    o_fill = clip.build_options(env.conn, env.cfg, c_fill)
    assert o_fill["picture_layout"] == "full"
    assert o_fill.get("hook_first", False) is False

    c_hook = make_campaign(
        id="pd1-only-hook",
        brief_text="Vertical 9:16. Start on the hook in the first 2 seconds.",
    )
    db.save_campaign(env.conn, c_hook, status="active")
    o_hook = clip.build_options(env.conn, env.cfg, c_hook)
    assert o_hook.get("picture_layout", "auto") == "auto"
    assert o_hook["hook_first"] is True


# ---------------------------------------------------------------------------
# Property / model test (fixed seed): independent PD1 reference model
# ---------------------------------------------------------------------------

_POS_FILL_SENTS = [
    "Full screen only, no borders and no blur fill.",
    "Clips must be edge-to-edge and borderless.",
    "No blurred bands or black bars on any video.",
    "Full-screen vertical framing with no letterboxing.",
]
_NEG_FILL_SENTS = [
    "Vertical 9:16 only.",
    "Full screen is optional.",
    "No blur on faces.",
    "Keep text inside the safe border.",
    "Borderless layout is not required.",
    "No cross-border spam.",
]
_POS_HOOK_SENTS = [
    "Start on the hook in the first 2 seconds.",
    "Open with the hook right away.",
    "Lead with the strongest line in the first 2 seconds.",
]
_NEG_HOOK_SENTS = [
    "Start on the hook (optional).",
    "Opening with a hook is not required.",
    "Keep clips between 20 and 60 seconds.",
    "Post daily on TikTok or Instagram.",
]
_FILLER_SENTS = [
    "Use bold captions on every clip.",
    "Keep the moment in context.",
    "No watermarks from other platforms.",
    "Fake views get the clip rejected.",
]


@seed(SEED)
@_prop(50)
@given(
    want_fill=st.booleans(),
    want_hook=st.booleans(),
    pos_fill=st.sampled_from(_POS_FILL_SENTS),
    pos_hook=st.sampled_from(_POS_HOOK_SENTS),
    neg_fills=st.lists(st.sampled_from(_NEG_FILL_SENTS), min_size=0, max_size=3),
    neg_hooks=st.lists(st.sampled_from(_NEG_HOOK_SENTS), min_size=0, max_size=2),
    fillers=st.lists(st.sampled_from(_FILLER_SENTS), min_size=0, max_size=3),
    perm_seed=st.integers(min_value=0, max_value=10_000),
)
def test_pd1_property_matches_independent_model(
    want_fill: bool,
    want_hook: bool,
    pos_fill: str,
    pos_hook: str,
    neg_fills: list[str],
    neg_hooks: list[str],
    fillers: list[str],
    perm_seed: int,
):
    import random

    parts = list(neg_fills) + list(neg_hooks) + list(fillers)
    if want_fill:
        parts.append(pos_fill)
    if want_hook:
        parts.append(pos_hook)
    rng = random.Random(perm_seed)
    rng.shuffle(parts)
    brief = "\n".join(parts)

    demands = picture_rules.read(brief)
    assert bool(demands.picture_fill) is want_fill, f"fill mismatch for brief:\n{brief}"
    assert bool(demands.hook_first) is want_hook, f"hook mismatch for brief:\n{brief}"
    if want_fill:
        assert demands.picture_fill.strip().lower() in brief.lower()
    if want_hook:
        assert demands.hook_first.strip().lower() in brief.lower()
