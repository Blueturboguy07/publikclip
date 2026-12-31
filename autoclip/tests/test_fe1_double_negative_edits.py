"""Specification tests for rule FE1 (forbidden-edit ban polarity).

Written from autoclip/docs/INVARIANTS.md (FE1) and public signatures of
autoclip.scout.scoring (forbidden_edit_hits, Priors, score) only.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip.config import Config
from autoclip.scout import scoring
from conftest import make_campaign

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
PATTERNS = scoring.Priors().forbidden_edit_patterns

PROP_SETTINGS = dict(
    max_examples=45,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def _cfg(tmp_path) -> Config:
    return Config(home=tmp_path / "home", data_dir=tmp_path / "data")


def _clean_campaign(**overrides):
    defaults = dict(
        id="fe1-camp",
        source="contentrewards",
        title="Creator Podcast Clipping",
        brief_text="Clip the funniest podcast moments and add dynamic captions and cuts.",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        budget_total=5000.0,
        budget_spent=500.0,
        ends_at=None,
        source_footage_urls=["https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQr"],
    )
    defaults.update(overrides)
    return make_campaign(**defaults)


@pytest.mark.parametrize(
    "text",
    [
        "DONT post WITHOUT EDITS",
        "Don't post without edits.",
        "do not post without edits!",
        "Never upload without edits.",
        "Avoid clipping without edits.",
        "Do not publish without edits or captions.",
        "Please don't clip without edits.",
        "Never submit without edits.",
        "Important rule: DONT post WITHOUT EDITS, add hooks and captions.",
        "You cannot submit without edits.",
        "Stop posting without edits on this campaign.",
        "NEVER POST WITH NO EDITS.",
        "Do not upload with no edits.",
        "Don't upload with no editing.",
        "Don\u2019t post without edits.",
        "Can\u2019t upload with no edits.",
        "We forbid posting unedited clips.",
        "We prohibit uploading raw footage only.",
        "Clips cannot be posted as-is.",
        "Do not upload clips without any editing.",
        "No uploading clips exactly as provided.",
        "We ban clips posted as-is on this campaign.",
    ],
)
def test_fe1_double_negative_means_edits_required_not_forbidden(text):
    assert scoring.forbidden_edit_hits(text, PATTERNS) == []


@pytest.mark.parametrize(
    "label",
    ["Don't:", "DONT:", "Do not:", "Never:", "Avoid:", "Forbidden:", "Not allowed:"],
)
@pytest.mark.parametrize(
    "unedited_phrase",
    [
        "upload without edits",
        "post clips with no edits",
        "submit unedited clips",
        "raw footage only",
        "clips posted as-is",
        "videos uploaded exactly as provided",
    ],
)
def test_fe1_ban_labelled_line_with_unedited_phrase_is_not_forbidden(label, unedited_phrase):
    brief = (
        "Campaign Overview:\n"
        "Clip the best moments from our weekly founder interview (20 to 45 seconds).\n"
        "Do:\n"
        "- Add bold readable mobile captions and clean jump cuts.\n"
        f"{label} {unedited_phrase}.\n"
        "Payouts are calculated weekly once views pass 1,500."
    )
    assert scoring.forbidden_edit_hits(brief, PATTERNS) == []


def test_fe1_realistic_whole_briefs_requiring_edits_pass_scoring(tmp_path):
    cfg = _cfg(tmp_path)
    briefs = [
        (
            "fe1-whole-1",
            "Creator Documentary Clipping Wave 4\n\n"
            "Goal: Cut 20 to 45 second vertical highlights from the official studio footage.\n"
            "Rules:\n"
            "1. You cannot submit without edits or captions; add tight pacing and hooks.\n"
            "2. Stop posting without edits on this campaign, and don\u2019t upload with no edits.\n"
            "3. Never: raw footage only or clips posted as-is.\n"
            "4. Tag @studiofounder and include #founderdoc on Instagram Reels and YouTube Shorts.\n"
            "No minimum followers required; new creator accounts are welcome.",
        ),
        (
            "fe1-whole-2",
            "Weekly Tech Breakdown Campaign\n\n"
            "We want energetic clips that feel native to Shorts and Reels.\n"
            "Not allowed: unedited clips uploaded exactly as given.\n"
            "Avoid posting without any editing; keep subtitles legible and inside safe areas.\n"
            "Minimum payout $2.00 per 1,000 views. Budget is active all month.",
        ),
    ]
    for cid, brief in briefs:
        assert scoring.forbidden_edit_hits(brief, PATTERNS) == [], cid
        res = scoring.score(_clean_campaign(id=cid, brief_text=brief), cfg, now=NOW)
        reasons = res.score_factors.get("gate_reasons", [])
        assert not any("brief_forbids_required_edits" in r for r in reasons), (cid, reasons)
        assert res.score > 0.0, (cid, res.score, reasons)


@pytest.mark.parametrize(
    "text",
    [
        "No edits allowed.",
        "Post raw clips with no edits.",
        "Do not edit the footage.",
        "Don't edit the clips before uploading.",
        "Never edit the video.",
        "Upload the clips without edits.",
        "Submit raw clips without edits.",
        "Strictly NO EDITS to the source video.",
        "Please do not edit or cut the clip.",
        "Do not add captions to these videos.",
        "No overlays on the clip.",
        "Upload raw footage only for this brand.",
        "Please post clips unedited.",
        "Clips must be posted as-is.",
        "Upload the clip exactly as provided.",
    ],
)
def test_fe1_plain_direct_prohibitions_and_positive_unedited_demands_remain_forbidden(text):
    hits = scoring.forbidden_edit_hits(text, PATTERNS)
    assert hits, f"Expected plain prohibition or positive unedited demand to be caught: {text!r}"


def test_fe1_ban_word_in_prior_sentence_does_not_excuse_next_sentence_unedited_demand():
    brief = (
        "Podcast Highlights Campaign.\n"
        "Never forget to tag @podcastofficial in your description. "
        "Post raw footage only."
    )
    hits = scoring.forbidden_edit_hits(brief, PATTERNS)
    assert hits, "Ban word in an earlier sentence must not negate a separate-clause unedited demand"


def test_fe1_mixed_brief_still_catches_unnegated_no_edits(tmp_path):
    cfg = _cfg(tmp_path)
    brief = (
        "Main Clips:\n"
        "DONT post WITHOUT EDITS on the main clips; add captions and jump cuts.\n"
        "Bonus Reels:\n"
        "For the bonus reel, upload clips with no edits and do not add captions."
    )
    hits = scoring.forbidden_edit_hits(brief, PATTERNS)
    assert hits, "An un-negated prohibition in a mixed brief must still be caught"
    res = scoring.score(_clean_campaign(id="fe1-mixed", brief_text=brief), cfg, now=NOW)
    assert res.score == 0.0
    assert any("brief_forbids_required_edits" in r for r in res.score_factors.get("gate_reasons", []))


def test_fe1_score_allows_double_negative_and_gates_plain_no_edits(tmp_path):
    cfg = _cfg(tmp_path)

    allowed = scoring.score(
        _clean_campaign(
            id="fe1-allow",
            brief_text=(
                "Clip the funniest moments. Don\u2019t post without edits and never upload with no edits. "
                "Add captions and jump cuts."
            ),
        ),
        cfg,
        now=NOW,
    )
    reasons_allow = allowed.score_factors.get("gate_reasons", [])
    assert not any("brief_forbids_required_edits" in r for r in reasons_allow), reasons_allow
    assert allowed.score > 0.0

    blocked = scoring.score(
        _clean_campaign(
            id="fe1-block",
            brief_text="Clip the stream moments. Post raw clips with no edits allowed.",
        ),
        cfg,
        now=NOW,
    )
    reasons_block = blocked.score_factors.get("gate_reasons", [])
    assert any("brief_forbids_required_edits" in r for r in reasons_block), reasons_block
    assert blocked.score == 0.0


@seed(202612281)
@settings(**PROP_SETTINGS)
@given(
    neg=st.sampled_from(
        [
            "don't",
            "don\u2019t",
            "dont",
            "DONT",
            "do not",
            "Do Not",
            "can't",
            "cannot",
            "stop",
            "never",
            "NEVER",
            "avoid",
            "AVOID",
            "forbid",
            "prohibit",
        ]
    ),
    verb=st.sampled_from(
        ["post", "posting", "upload", "uploading", "submit", "submitting", "clip", "clipping", "publish", "publishing"]
    ),
    phrase=st.sampled_from(
        [
            "without edits",
            "WITHOUT EDITS",
            "without any editing",
            "with no edits",
            "with no editing",
            "unedited",
        ]
    ),
    prefix=st.sampled_from(["", "Rule: ", "Reminder: ", "Clippers, "]),
    suffix=st.sampled_from(["", ".", "!", " or your submission will be rejected."]),
)
def test_fe1_property_double_negative_never_triggers_and_plain_phrase_always_triggers(
    neg, verb, phrase, prefix, suffix
):
    double_neg = f"{prefix}{neg} {verb} {phrase}{suffix}"
    assert scoring.forbidden_edit_hits(double_neg, PATTERNS) == [], (
        f"Double negative falsely flagged as forbidden edit: {double_neg!r}"
    )

    plain = f"{prefix}Please {verb} clips {phrase}{suffix}"
    assert scoring.forbidden_edit_hits(plain, PATTERNS), (
        f"Plain prohibition missed: {plain!r}"
    )


# ---------------------------------------------------------------------------
# Multi-part ordering law for FE1: refused iff >= 1 part genuinely forbids editing
# ---------------------------------------------------------------------------

_FE1_SAFE_PARTS = (
    "Do not upload unedited clips to Reels or Shorts.",
    "Never post raw footage without edits or captions.",
    "Avoid posting unedited videos.",
    "Forbidden: raw unedited clips.",
    "Not allowed: unedited uploads with no edits.",
    "Do not post without edits.",
)

_FE1_BAN_PARTS = (
    "No editing allowed on any clip.",
    "Submit raw footage only.",
    "Post unedited clips only.",
    "No edits permitted on the source video.",
)


def test_fe1_multi_part_ban_position_before_between_after_safe_lines(tmp_path):
    """A genuine editing ban is caught whether it stands before, between, or after safe double-negative lines."""
    cfg = _cfg(tmp_path)
    cases = [
        (
            "before",
            True,
            "No editing allowed on any clip. Do not upload unedited clips. Never post without edits.",
        ),
        (
            "between",
            True,
            "Do not upload unedited clips. Submit raw footage only. Forbidden: raw unedited clips.",
        ),
        (
            "after",
            True,
            "Never post raw footage without edits. Do not post without edits. No editing allowed.",
        ),
        (
            "safe-only",
            False,
            "Do not upload unedited clips. Never post without edits. Forbidden: raw unedited clips.",
        ),
    ]
    for tag, expect_ban, brief in cases:
        hits = scoring.forbidden_edit_hits(brief, PATTERNS)
        camp = make_campaign(id=f"fe1-pos-{tag}", title="Creator Podcast Wave", brief_text=brief, ends_at=None)
        scored = scoring.score(camp, cfg, now=NOW)
        if expect_ban:
            assert hits, f"{tag}: expected forbidden_edit_hits to catch genuine ban"
            assert scored.score == 0.0, f"{tag}: expected score 0.0"
        else:
            assert hits == [], f"{tag}: false positive hits={hits!r}"
            assert scored.score > 0.0, f"{tag}: false positive gate={scored.score_factors.get('gate_reasons')}"


def test_fe1_property_shuffled_safe_and_ban_parts_iff(tmp_path):
    """Fixed-seed property test: FE1 refuses iff >= 1 shuffled brief part genuinely forbids editing."""
    cfg = _cfg(tmp_path)
    counter = {"i": 0}

    @seed(202612286)
    @settings(**PROP_SETTINGS)
    @given(
        safe_parts=st.lists(st.sampled_from(_FE1_SAFE_PARTS), min_size=1, max_size=4),
        ban_parts=st.lists(st.sampled_from(_FE1_BAN_PARTS), min_size=0, max_size=2),
        perm_seed=st.integers(min_value=0, max_value=10_000),
        sep=st.sampled_from([" ", "\n"]),
    )
    def _prop(safe_parts: list[str], ban_parts: list[str], perm_seed: int, sep: str) -> None:
        import random

        counter["i"] += 1
        parts = list(safe_parts) + list(ban_parts)
        random.Random(perm_seed).shuffle(parts)
        brief = sep.join(parts)
        expect_ban = len(ban_parts) > 0

        hits = scoring.forbidden_edit_hits(brief, PATTERNS)
        camp = make_campaign(id=f"fe1-shuf-{counter['i']}", title="Creator Podcast Wave", brief_text=brief, ends_at=None)
        scored = scoring.score(camp, cfg, now=NOW)

        assert bool(hits) is expect_ban, f"hits mismatch: expected={expect_ban}, got={hits!r}, brief={brief!r}"
        assert (scored.score == 0.0) is expect_ban, (
            f"score mismatch: expected_zero={expect_ban}, score={scored.score}, brief={brief!r}"
        )

    _prop()
