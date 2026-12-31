"""Independent tests for VR18 (About the subject).

Written strictly from docs/INVARIANTS.md (VR1 to VR18) and the public contract
of autoclip.recipes and autoclip.recipes.rules. No real network or model calls.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appdata, db, recipes
from autoclip.recipes import rules, store
from autoclip.types import Source
from recipeskit import (
    NOW,
    FakeMedia,
    FakeModel,
    FakeRecipeExtractor,
    VirtualClock,
    build_realistic_channel,
    chan_id,
    channel_shorts_tab,
    iso,
    make_caption_words,
    make_video_entry,
    save_live_campaign,
    seed_recipe_ref,
    set_recipe_settings,
    valid_measured,
    valid_opinion,
    vid_id,
    watch_url,
)

PROP = settings(
    max_examples=120,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_FORMAT_WORDS = frozenset(
    {
        "1v1",
        "2v2",
        "3v3",
        "4v4",
        "clip",
        "clips",
        "highlights",
        "moments",
        "funny",
        "shorts",
        "gameplay",
        "montage",
        "tournament",
    }
)


def _spec_norm(text: str) -> list[str]:
    """Independent reference implementation of norm(text) from INVARIANTS.md."""
    cleaned = text.replace("'", "").replace("\u2019", "")
    return re.findall(r"[a-z0-9]+", cleaned.lower())


def _spec_words(text: str) -> list[str]:
    """Independent reference implementation of words(x) from VR18."""
    without_hashtags = re.sub(r"#[A-Za-z0-9_]+", " ", text)
    without_possessive = re.sub(r"['\u2019]s\b", "", without_hashtags, flags=re.IGNORECASE)
    return _spec_norm(without_possessive)


def _spec_subject_forms(aliases: list[str]) -> list[str]:
    """Independent reference implementation of F from VR18."""
    forms: list[str] = []
    seen: set[str] = set()
    for alias in aliases:
        toks = _spec_norm(alias)
        if not toks:
            continue
        full = " ".join(toks)
        if full not in seen:
            seen.add(full)
            forms.append(full)
        trimmed = list(toks)
        while trimmed and trimmed[-1] in _FORMAT_WORDS:
            trimmed.pop()
        if trimmed:
            short = " ".join(trimmed)
            if short not in seen:
                seen.add(short)
                forms.append(short)
    return forms


def _spec_names(text: str, forms: list[list[str]]) -> bool:
    w = _spec_words(text)
    if not w:
        return False
    for f in forms:
        n = len(f)
        if n == 0 or n > len(w):
            continue
        for i in range(len(w) - n + 1):
            if w[i : i + n] == f:
                return True
    return False


def _spec_about_subject(
    title: str,
    channel: str,
    aliases: list[str],
    own: bool,
    recent_titles: list[str],
) -> bool:
    if own:
        return True
    forms = [f.split() for f in _spec_subject_forms(aliases)]
    if not forms:
        return False
    if _spec_names(title, forms) or _spec_names(channel, forms):
        return True
    p = recent_titles[:20]
    if len(p) >= 5:
        hits = sum(1 for t in p if _spec_names(t, forms))
        if hits > len(p) / 2:
            return True
    return False


# ============================================================================
# VR18: subject_forms
# ============================================================================
class TestVR18SubjectForms:
    def test_vr18_subject_forms_strips_trailing_format_words_in_order_without_repeats(self):
        assert rules.subject_forms(["Fortnite 1v1"]) == ["fortnite 1v1", "fortnite"]
        assert rules.subject_forms(["Valorant funny clips"]) == [
            "valorant funny clips",
            "valorant",
        ]
        assert rules.subject_forms(
            ["Fortnite 1v1", "fortnite 1v1", "Fortnite", "FORTNITE", "@EpicGames"]
        ) == ["fortnite 1v1", "fortnite", "epicgames"]

    @pytest.mark.parametrize(
        "suffix",
        [
            "1v1",
            "2v2",
            "3v3",
            "4v4",
            "clip",
            "clips",
            "highlights",
            "moments",
            "funny",
            "shorts",
            "gameplay",
            "montage",
            "tournament",
        ],
    )
    def test_vr18_subject_forms_every_documented_trailing_format_word(self, suffix):
        assert rules.subject_forms([f"Rocket League {suffix}"]) == [
            f"rocket league {suffix}",
            "rocket league",
        ]

    def test_vr18_subject_forms_empty_format_only_and_middle_format_words(self):
        # Empty and punctuation-only aliases produce no forms.
        assert rules.subject_forms([]) == []
        assert rules.subject_forms(["", "   ", "###", "!!!"]) == []
        # Format-only alias keeps its full form and drops the empty stripped form.
        assert rules.subject_forms(["funny clips"]) == ["funny clips"]
        # Format word at start/middle is not stripped.
        assert rules.subject_forms(["Funny Games"]) == ["funny games"]


# ============================================================================
# VR18: about_subject example tests
# ============================================================================
class TestVR18AboutSubjectExamples:
    def test_vr18_cat_video_linked_only_by_hashtag_is_false(self):
        cat_recent = [
            "Orange kitten chases laser pointer #MrBeast",
            "Sleepy tabby naps in laundry basket #MrBeast #KaiCenat",
            "Cat knocks water glass off counter #MrBeast",
            "Rescue kitten first day home #MrBeast",
            "Fluffy cat stares at pigeons #MrBeast",
            "Tabby steals tuna sandwich #MrBeast",
        ]
        assert (
            rules.about_subject(
                "Orange tabby cat falls off the couch #MrBeast #KaiCenat #Fortnite",
                "Cozy Whiskers Daily",
                ["MrBeast", "Kai Cenat", "Fortnite 1v1"],
                False,
                cat_recent,
            )
            is False
        )
        # Hashtag in channel name never counts either.
        assert (
            rules.about_subject(
                "Morning cat stretch",
                "Cozy Cats #MrBeast",
                ["MrBeast"],
                False,
                [],
            )
            is False
        )
        # A real non-hashtag mention alongside a hashtag DOES count.
        assert (
            rules.about_subject(
                "MrBeast adopts 100 stray kittens #MrBeast",
                "Cozy Whiskers Daily",
                ["MrBeast"],
                False,
                [],
            )
            is True
        )

    def test_vr18_name_inside_longer_word_never_matches(self):
        # Single-word alias inside longer words in title, channel, and recent titles.
        assert (
            rules.about_subject(
                "Kaitlyn bakes sourdough bread from scratch",
                "SuperKaiTV Baking",
                ["Kai"],
                False,
                [
                    "Kaiserschmarrn street food in Vienna",
                    "Makai fishing trip at dawn",
                    "BanzaiKai drift compilation",
                    "Kaitlyn tries French pastry",
                    "Kaiserslautern stadium tour",
                    "Kaitlin's kitchen setup",
                ],
            )
            is False
        )
        assert (
            rules.about_subject(
                "Canada road trip through Banff",
                "Adam Travels",
                ["Ada"],
                False,
                [],
            )
            is False
        )
        # Multi-word alias inside longer words or non-consecutive words must not match.
        assert (
            rules.about_subject(
                "Bred Bulldog learns a new trick",
                "Dog Park Daily",
                ["Red Bull"],
                False,
                [],
            )
            is False
        )
        assert (
            rules.about_subject(
                "Red sports car meets a Bull on the road",
                "Roadside Stories",
                ["Red Bull"],
                False,
                [],
            )
            is False
        )
        # Whole-word consecutive match succeeds.
        assert (
            rules.about_subject(
                "Red Bull cliff diving finals in Italy",
                "Extreme Sports",
                ["Red Bull"],
                False,
                [],
            )
            is True
        )

    def test_vr18_recent_titles_exactly_half_is_false_and_over_half_is_true(self):
        # 6 titles: 3 matching (exact half) -> False; 4 matching -> True.
        half_6 = ["Jynxzi clutch round"] * 3 + ["Random cooking tip"] * 3
        over_6 = ["Jynxzi clutch round"] * 4 + ["Random cooking tip"] * 2
        assert rules.about_subject("No way this worked", "Daily Shorts", ["Jynxzi"], False, half_6) is False
        assert rules.about_subject("No way this worked", "Daily Shorts", ["Jynxzi"], False, over_6) is True

        # 10 titles: 5 matching (exact half) -> False; 6 matching -> True.
        half_10 = ["Jynxzi reaction"] * 5 + ["Morning coffee vlog"] * 5
        over_10 = ["Jynxzi reaction"] * 6 + ["Morning coffee vlog"] * 4
        assert rules.about_subject("Wait for it", "Daily Shorts", ["Jynxzi"], False, half_10) is False
        assert rules.about_subject("Wait for it", "Daily Shorts", ["Jynxzi"], False, over_10) is True

        # 20 titles: 10 matching (exact half) -> False; 11 matching -> True.
        half_20 = ["Jynxzi ranked ace"] * 10 + ["Street interview"] * 10
        over_20 = ["Jynxzi ranked ace"] * 11 + ["Street interview"] * 9
        assert rules.about_subject("Wait for it", "Daily Shorts", ["Jynxzi"], False, half_20) is False
        assert rules.about_subject("Wait for it", "Daily Shorts", ["Jynxzi"], False, over_20) is True

    def test_vr18_recent_titles_four_vs_five_listed_threshold(self):
        # 4 titles, all 4 matching (100%, but |P| = 4 < 5) -> False.
        four_all = [
            "Speed races a sprinter",
            "Speed visits Tokyo arcade",
            "Speed backflip on stream",
            "Speed meets football legend",
        ]
        assert rules.about_subject("Watch till the end", "Clip Vault", ["Speed"], False, four_all) is False

        # 5 titles, 3 matching (3 > 2.5 and |P| = 5 >= 5) -> True.
        five_three = [
            "Speed races a sprinter",
            "Speed visits Tokyo arcade",
            "Speed backflip on stream",
            "Pasta recipe in 30 seconds",
            "City skyline timelapse",
        ]
        assert rules.about_subject("Watch till the end", "Clip Vault", ["Speed"], False, five_three) is True

        # 5 titles, 2 matching (2 <= 2.5) -> False.
        five_two = [
            "Speed races a sprinter",
            "Speed visits Tokyo arcade",
            "Pasta recipe in 30 seconds",
            "City skyline timelapse",
            "Weekend hike in Oregon",
        ]
        assert rules.about_subject("Watch till the end", "Clip Vault", ["Speed"], False, five_two) is False

    def test_vr18_recent_titles_only_first_20_newest_are_counted(self):
        # First 20 have 10 hits (exact half -> False), older 10 all match (20/30 overall).
        # Because P is the first 20 newest titles, result MUST be False.
        first_20_half = (["Fortnite endgame"] * 10) + (["Cat video"] * 10) + (["Fortnite endgame"] * 10)
        assert (
            rules.about_subject("Unrelated title", "Variety Hub", ["Fortnite 1v1"], False, first_20_half)
            is False
        )

        # First 20 have 11 hits (> 10 -> True), older 20 are unrelated (11/40 overall).
        # Because P is the first 20 newest titles, result MUST be True.
        first_20_majority = (["Fortnite endgame"] * 11) + (["Cat video"] * 29)
        assert (
            rules.about_subject("Unrelated title", "Variety Hub", ["Fortnite 1v1"], False, first_20_majority)
            is True
        )

    def test_vr18_case_insensitivity_across_aliases_title_channel_and_recent(self):
        assert rules.about_subject("MRBEAST BUYS A MALL", "Random Hub", ["mrbeast"], False, []) is True
        assert rules.about_subject("mrbeast buys a mall", "Random Hub", ["MRBEAST"], False, []) is True
        assert rules.about_subject("mRbEaSt challenge", "Random Hub", ["MrBeast"], False, []) is True
        assert rules.about_subject("Insane endgame", "FORTNITE DAILY", ["fortnite 1v1"], False, []) is True
        recent_mixed = [
            "KAI CENAT laughs on stream",
            "kai cenat room tour",
            "Kai Cenat guest surprise",
            "Random vlog 1",
            "Random vlog 2",
        ]
        assert rules.about_subject("Watch this", "Clip Hub", ["KAI CENAT"], False, recent_mixed) is True

    def test_vr18_emoji_punctuation_and_possessive_next_to_name(self):
        assert rules.about_subject("🔥MrBeast🔥 builds a giant vault!", "Clip Hub", ["MrBeast"], False, []) is True
        assert rules.about_subject("(MrBeast) reacted: [no way]!", "Clip Hub", ["MrBeast"], False, []) is True
        assert rules.about_subject('Wait: "Fortnite" is back?!', "Clip Hub", ["Fortnite 1v1"], False, []) is True
        assert rules.about_subject("🚀Kai✨ goes live in Paris", "Clip Hub", ["Kai"], False, []) is True
        assert rules.about_subject("Jynxzi's funniest round ever", "Clip Hub", ["Jynxzi"], False, []) is True
        assert rules.about_subject("JYNXZI'S FUNNIEST ROUND EVER", "Clip Hub", ["Jynxzi"], False, []) is True
        assert rules.about_subject("Jynxzi’s funniest round ever", "Clip Hub", ["Jynxzi"], False, []) is True
        assert rules.about_subject("Wild reaction", "MrBeast's Vault", ["MrBeast"], False, []) is True
        # Hashtag with adjacent emoji/punctuation still must not count.
        assert rules.about_subject("Cute cat 🐱 #MrBeast!", "Pet Hub", ["MrBeast"], False, []) is False

    def test_vr18_empty_aliases_and_own_account(self):
        # Empty aliases with own=False must always be False.
        assert (
            rules.about_subject(
                "MrBeast gives away a house",
                "MrBeast",
                [],
                False,
                ["MrBeast"] * 10,
            )
            is False
        )
        assert (
            rules.about_subject(
                "MrBeast gives away a house",
                "MrBeast",
                ["", "   ", "###"],
                False,
                ["MrBeast"] * 10,
            )
            is False
        )
        # own=True is always True even with empty aliases and unrelated title/channel.
        assert rules.about_subject("", "", [], True, []) is True
        assert (
            rules.about_subject(
                "Behind the scenes lunch break",
                "Personal Vlog",
                ["Fortnite 1v1"],
                True,
                [],
            )
            is True
        )

    def test_vr18_channel_name_and_format_stripped_alias_match(self):
        assert (
            rules.about_subject(
                "Unbelievable 1 HP clutch",
                "Jynxzi Highlights",
                ["Jynxzi"],
                False,
                [],
            )
            is True
        )
        assert (
            rules.about_subject(
                "Zero build Fortnite victory royale",
                "Random Gamer",
                ["Fortnite 1v1"],
                False,
                [],
            )
            is True
        )
        # Only trailing format words are stripped: "Rocket" alone must not match "Rocket League clips".
        assert (
            rules.about_subject(
                "Rocket launch from Cape Canaveral",
                "Space News",
                ["Rocket League clips"],
                False,
                [],
            )
            is False
        )


# ============================================================================
# VR18: Fixed-seed property test
# ============================================================================
_BASE_NAMES = ["kai", "mrbeast", "fortnite", "jynxzi", "red bull", "ada"]
_DISTRACTORS = ["cat", "kitten", "recipe", "vlog", "pasta", "travel", "music", "couch", "morning", "street"]
_SUPERSTRINGS = {
    "kai": ["kaitlyn", "superkai", "makai"],
    "mrbeast": ["mrbeastly", "supermrbeast"],
    "fortnite": ["fortniter", "prefortnite"],
    "jynxzi": ["jynxzitv", "mejynxzi"],
    "red bull": ["bred bulldog", "redbulls"],
    "ada": ["canada", "adam"],
}
_WRAPPERS = [("", ""), ("🔥", "🔥"), ("(", ")"), ('"', '"'), ("", "!"), ("", "?"), ("", "'s"), ("[", "]")]
_SUFFIXES = ["", " 1v1", " clips", " funny highlights", " shorts", " gameplay", " montage"]


def _vary_case(word: str, mode: int) -> str:
    if mode == 0:
        return word.lower()
    if mode == 1:
        return word.upper()
    return word.title()


def _draw_text(draw: st.DrawFn, active_bases: list[str]) -> str:
    n_parts = draw(st.integers(min_value=0, max_value=4))
    pool = active_bases or _BASE_NAMES
    parts: list[str] = []
    for _ in range(n_parts):
        kind = draw(st.integers(min_value=0, max_value=4))
        case_mode = draw(st.integers(min_value=0, max_value=2))
        if kind == 0:
            tok = _vary_case(draw(st.sampled_from(_DISTRACTORS)), case_mode)
        elif kind == 1:
            base = draw(st.sampled_from(pool))
            tok = _vary_case(draw(st.sampled_from(_SUPERSTRINGS[base])), case_mode)
        elif kind == 2:
            base = _vary_case(draw(st.sampled_from(pool)), case_mode)
            left, right = draw(st.sampled_from(_WRAPPERS))
            tok = f"{left}{base}{right}"
        elif kind == 3:
            # Hashtag of an active subject name (must never count)
            base = draw(st.sampled_from(pool)).replace(" ", "")
            tok = f"#{_vary_case(base, case_mode)}"
        else:
            tok = draw(st.sampled_from(["#viral", "#shorts", "2026", "ep1", "live"]))
        parts.append(tok)
    return " ".join(parts)


@st.composite
def _vr18_case(draw: st.DrawFn):
    n_aliases = draw(st.integers(min_value=0, max_value=3))
    aliases: list[str] = []
    active_bases: list[str] = []
    for _ in range(n_aliases):
        kind = draw(st.integers(min_value=0, max_value=3))
        if kind == 0:
            aliases.append("")
        elif kind == 1:
            base = draw(st.sampled_from(_BASE_NAMES))
            active_bases.append(base)
            suf = draw(st.sampled_from(_SUFFIXES))
            mode = draw(st.integers(min_value=0, max_value=2))
            aliases.append(_vary_case(base + suf, mode))
        elif kind == 2:
            base = draw(st.sampled_from(_BASE_NAMES))
            active_bases.append(base)
            aliases.append(f"@{base.replace(' ', '')}")
        else:
            aliases.append(draw(st.sampled_from(["funny clips", "1v1", "highlights"])))
    title = _draw_text(draw, active_bases)
    channel = _draw_text(draw, active_bases)
    own = draw(st.booleans())
    n_recent = draw(st.integers(min_value=0, max_value=25))
    recent_titles = [_draw_text(draw, active_bases) for _ in range(n_recent)]
    return title, channel, aliases, own, recent_titles


class TestVR18Properties:
    @seed(2026122918)
    @PROP
    @given(case=_vr18_case())
    def test_vr18_property_about_subject_and_subject_forms_match_rule(self, case):
        title, channel, aliases, own, recent_titles = case
        assert rules.subject_forms(aliases) == _spec_subject_forms(aliases)
        expected = _spec_about_subject(title, channel, aliases, own, recent_titles)
        assert rules.about_subject(title, channel, aliases, own, recent_titles) is expected


# ============================================================================
# VR18: Flow tests (storage, listing, clip_options, VR6 match, model gating)
# ============================================================================
def _setup_off_subject_search_campaign(
    env,
    *,
    camp_id: str = "camp-vr18-fn",
    breakout_title: str = "Orange tabby cat falls off couch #Fortnite",
    breakout_description: str = "",
):
    """Build a live Fortnite 1v1 campaign with an official channel hosting a long video
    and a search-discovered breakout on an unrelated channel whose transcript matches
    the long video (so VR6 would match if and only if VR18 admits it).
    """
    ext = FakeRecipeExtractor()
    med = FakeMedia()
    clk = VirtualClock()

    long_vid = vid_id(f"{camp_id}-long")
    long_url = watch_url(long_vid)
    long_ch_id = chan_id(f"{camp_id}-official")
    long_entry = make_video_entry(
        long_vid,
        channel_id=long_ch_id,
        channel_name="Official Fortnite Cup",
        handle="@officialfortnitecup",
        title="Fortnite 1v1 Championship Full Match",
        views=250_000,
        duration_s=3600.0,
        age_days=3.0,
        url=long_url,
        now=NOW,
    )
    ext.add_channel(
        long_ch_id,
        handle="@officialfortnitecup",
        name="Official Fortnite Cup",
        shorts=[],
        uploads=[long_entry],
        videos=[long_entry],
    )

    camp = save_live_campaign(
        env,
        camp_id,
        title="Fortnite 1v1 Clips",
        source_footage_urls=["https://www.youtube.com/@officialfortnitecup", long_url],
    )

    ch, breakouts = build_realistic_channel(
        ext,
        key=f"{camp_id}_whiskers",
        name="Whiskers Daily",
        usual_view_list=[1000, 1100, 1000, 950, 1050, 1000],
        breakout_specs=[
            {
                "title": breakout_title,
                "description": breakout_description,
                "views": 40_000,
                "duration_s": 28.0,
                "age_days": 2.0,
            }
        ],
        now=NOW,
    )
    short_entry = breakouts[0]
    short_url = short_entry["webpage_url"]

    # Search returns this unrelated channel's short (own=False for the campaign).
    ext.add_search_results("fortnite 1v1", [short_entry])

    # Shared transcript so VR6 would definitely match if VR18 did not gate it.
    shared_text = (
        "nobody expected the sudden turn right before the final countdown ended "
        "everybody jumped out of their seats cheering loud"
    )
    long_text = "welcome back everyone to the show today " + shared_text + " thanks for watching tonight"
    med.set_words(long_url, make_caption_words(long_text, start_s=300.0, step_s=0.4))
    med.set_words(short_url, make_caption_words(shared_text, start_s=0.5, step_s=0.4))
    med.set_measured(short_url, valid_measured(duration_s=28.0))

    set_recipe_settings(
        env,
        {
            "enabled": True,
            "queries": {camp.id: ["Fortnite 1v1"]},
        },
    )
    return camp, long_url, ch, short_url, ext, med, clk


class TestVR18FlowAndStorage:
    def test_vr18_about_zero_and_null_rows_never_listed_or_used_for_recipes_or_hints(self, make_env):
        env = make_env()
        camp = save_live_campaign(env, "camp-vr18-seed", title="Fortnite 1v1 Show")
        set_recipe_settings(env, {"enabled": True})
        subj_key = recipes.subjects(env.conn, env.cfg, NOW)[0]["key"]

        long_url = "https://www.youtube.com/watch?v=VR18LONGVID1"
        sha = "sha-vr18-seed"
        env.conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, camp.id, "/tmp/vr18_src.mp4", iso(NOW)),
        )
        env.conn.execute(
            "INSERT INTO source_origin(sha256, campaign_id, video_url, created_at) VALUES (?,?,?,?)",
            (sha, camp.id, long_url, iso(NOW)),
        )
        env.conn.commit()

        seed_recipe_ref(
            env.conn,
            ref_id="ref-about-null",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=ABOUTNULL01",
            title="Null row title must stay hidden",
            views=120_000,
            usual_views=4_000.0,
            ratio=30.0,
            measured=valid_measured(duration_s=25.0, hook_words="Null measured hook"),
            opinion=valid_opinion(moment_kind="reveal", on_screen_hook="Null row hook must stay hidden"),
            match_video=long_url,
            match_start_s=120.0,
            match_end_s=145.0,
            match_share=0.85,
            screened=1,
            about=None,
        )
        seed_recipe_ref(
            env.conn,
            ref_id="ref-about-zero",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=ABOUTZERO02",
            title="Zero row title must stay hidden",
            views=100_000,
            usual_views=4_000.0,
            ratio=25.0,
            measured=valid_measured(duration_s=27.0, hook_words="Zero measured hook"),
            opinion=valid_opinion(moment_kind="joke", on_screen_hook="Zero row hook must stay hidden"),
            match_video=long_url,
            match_start_s=220.0,
            match_end_s=247.0,
            match_share=0.85,
            screened=1,
            about=0,
        )

        # Neither about=NULL nor about=0 may appear in listing or app status.
        assert recipes.listing(env.conn, now=NOW) == []
        status_empty: dict[str, Any] = {}
        appdata.add(status_empty, env.conn, env.cfg, NOW, [camp])
        assert "recipes" not in status_empty.get("research", {})

        # Neither may be chosen as a recipe or leak hints/hooks into clip_options.
        src = Source(campaign_id=camp.id, path="/tmp/vr18_src.mp4", sha256=sha)
        base_opts = {
            "min_length_s": 12.0,
            "max_length_s": 90.0,
            "brief_text": "Original brief.",
            "moment_hints": [],
            "reference_hooks": [],
        }
        out_opts, rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert rid is None
        assert out_opts == base_opts

        # Now add an about=1 row with a lower ratio: only it must be listed, selected, and give hints.
        seed_recipe_ref(
            env.conn,
            ref_id="ref-about-one",
            subject=subj_key,
            campaign_id=camp.id,
            url="https://www.youtube.com/watch?v=ABOUTONE003",
            views=32_000,
            usual_views=4_000.0,
            ratio=8.0,
            measured=valid_measured(duration_s=34.0),
            opinion=valid_opinion(moment_kind="clutch", on_screen_hook="Approved Fortnite hook"),
            match_video=long_url,
            match_start_s=500.0,
            match_end_s=534.0,
            match_share=0.80,
            screened=1,
            about=1,
        )

        cards = recipes.listing(env.conn, now=NOW)
        assert [c["id"] for c in cards] == ["ref-about-one"]

        out_opts2, rid2 = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert rid2 == "ref-about-one"
        hooks = out_opts2["reference_hooks"]
        assert "Approved Fortnite hook" in hooks
        for forbidden in (
            "Null row hook must stay hidden",
            "Null row title must stay hidden",
            "Null measured hook",
            "Zero row hook must stay hidden",
            "Zero row title must stay hidden",
            "Zero measured hook",
        ):
            assert forbidden not in hooks
        assert len(out_opts2["moment_hints"]) == 1
        assert out_opts2["moment_hints"][0]["start_s"] == pytest.approx(500.0)

    def test_vr18_model_answer_no_sets_about_zero_and_blocks_listing_and_vr6_match(self, make_env):
        env = make_env()
        camp, long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env, camp_id="camp-vr18-no"
        )
        ans = valid_opinion(betting=False, on_screen_hook="Cat video hook")
        ans["about_subject"] = False
        mod = FakeModel(default_answer=ans)

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        assert len(mod.calls) == 1
        assert "about_subject" in json.dumps(mod.calls[0]["schema"])

        by_url = {r["url"]: r for r in store.refs(env.conn)}
        assert short_url in by_url
        row = by_url[short_url]
        assert row["about"] == 0
        # VR18: only references with about = 1 are matched (VR6), listed, or used.
        assert row["match_video"] is None
        assert row["match_start_s"] is None
        assert row["match_end_s"] is None
        assert row["match_share"] is None
        assert long_url not in med.words_calls
        assert recipes.listing(env.conn, now=NOW) == []

        src = Source(campaign_id=camp.id, path="/tmp/s.mp4", sha256="sha-no")
        base_opts = {"min_length_s": 12.0, "max_length_s": 90.0, "brief_text": "Keep"}
        out_opts, rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert rid is None
        assert out_opts == base_opts

    def test_vr18_no_model_answer_keeps_about_null_and_blocks_listing_and_vr6_match(self, make_env):
        env = make_env()
        camp, long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env, camp_id="camp-vr18-err"
        )
        mod = FakeModel()
        mod.fail_all = RuntimeError("vision model unavailable")

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        assert len(mod.calls) == 1

        by_url = {r["url"]: r for r in store.refs(env.conn)}
        assert short_url in by_url
        row = by_url[short_url]
        assert row["about"] is None
        assert row["match_video"] is None
        assert row["match_start_s"] is None
        assert long_url not in med.words_calls
        assert recipes.listing(env.conn, now=NOW) == []

        src = Source(campaign_id=camp.id, path="/tmp/s.mp4", sha256="sha-err")
        base_opts = {"min_length_s": 12.0, "max_length_s": 90.0, "brief_text": "Keep"}
        out_opts, rid = recipes.clip_options(env.conn, env.cfg, camp, src, dict(base_opts), now=NOW)
        assert rid is None
        assert out_opts == base_opts

    def test_vr18_model_omitting_about_subject_field_keeps_reference_out(self, make_env):
        env = make_env()
        camp, long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env, camp_id="camp-vr18-omit"
        )
        # Valid opinion dict without about_subject -> not True -> about must be 0.
        mod = FakeModel(default_answer=valid_opinion(betting=False))

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        assert len(mod.calls) == 1

        by_url = {r["url"]: r for r in store.refs(env.conn)}
        row = by_url[short_url]
        assert row["about"] == 0
        assert row["match_video"] is None
        assert long_url not in med.words_calls
        assert recipes.listing(env.conn, now=NOW) == []

    def test_vr18_model_answer_yes_in_same_single_call_admits_lists_and_matches(self, make_env):
        env = make_env()
        camp, long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env, camp_id="camp-vr18-yes"
        )
        ans = valid_opinion(betting=False, on_screen_hook="Wait for this clutch")
        ans["about_subject"] = True
        mod = FakeModel(default_answer=ans)

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        # VR18: screening (VR17) and about_subject happen in the same single model call.
        assert len(mod.calls) == 1

        by_url = {r["url"]: r for r in store.refs(env.conn)}
        row = by_url[short_url]
        assert row["about"] == 1
        assert row["screened"] == 1
        assert row["match_video"] == long_url
        assert row["match_start_s"] is not None

        cards = recipes.listing(env.conn, now=NOW)
        assert [c["link"] for c in cards] == [short_url]
        assert cards[0]["moment"] is not None
        assert cards[0]["moment"]["video"] == long_url

    def test_vr18_stored_zero_or_one_kept_by_later_read_with_no_evidence(self, make_env):
        env = make_env()
        camp, _long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env, camp_id="camp-vr18-keep"
        )
        ans_no = valid_opinion(betting=False)
        ans_no["about_subject"] = False
        mod = FakeModel(default_answer=ans_no)

        # First run: model says no -> stored about = 0.
        r1 = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert r1["status"] == "ok"
        by_url = {r["url"]: r for r in store.refs(env.conn)}
        assert by_url[short_url]["about"] == 0

        # Second run much later (past cache) with no model calls allowed: stored 0 must stay 0, not NULL.
        set_recipe_settings(
            env,
            {
                "enabled": True,
                "queries": {camp.id: ["Fortnite 1v1"]},
                "max_model_calls": 0,
            },
        )
        r2 = recipes.run(
            env.conn,
            env.cfg,
            now=NOW + timedelta(hours=30),
            extractor=ext,
            media=med,
            model=mod,
            sleep=clk.sleep,
            clock=clk,
        )
        assert r2["status"] == "ok"
        by_url2 = {r["url"]: r for r in store.refs(env.conn)}
        assert by_url2[short_url]["about"] == 0

        # Now flip stored value to 1 (as if model had previously confirmed it) and re-read with no evidence:
        # stored 1 must stay 1.
        env.conn.execute("UPDATE recipe_refs SET about = 1 WHERE url = ?", (short_url,))
        env.conn.commit()
        r3 = recipes.run(
            env.conn,
            env.cfg,
            now=NOW + timedelta(hours=60),
            extractor=ext,
            media=med,
            model=mod,
            sleep=clk.sleep,
            clock=clk,
        )
        assert r3["status"] == "ok"
        by_url3 = {r["url"]: r for r in store.refs(env.conn)}
        assert by_url3[short_url]["about"] == 1

    def test_vr18_rule_true_stores_about_one_lists_and_matches_without_model_about_answer(self, make_env):
        env = make_env()
        _camp, long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env,
            camp_id="camp-vr18-rule-ok",
            breakout_title="Insane Fortnite final circle clutch",
        )
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        assert len(mod.calls) == 1
        row = {r["url"]: r for r in store.refs(env.conn)}[short_url]
        assert row["about"] == 1
        assert row["screened"] == 1
        assert row["match_video"] == long_url
        assert [c["link"] for c in recipes.listing(env.conn, now=NOW)] == [short_url]

    def test_vr18_rule_true_keeps_about_one_even_when_model_fails(self, make_env):
        env = make_env()
        _camp, _long, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env,
            camp_id="camp-vr18-rule-err",
            breakout_title="Insane Fortnite final circle clutch",
        )
        mod = FakeModel()
        mod.fail_all = RuntimeError("model down")
        res = recipes.run(
            env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk
        )
        assert res["status"] == "ok"
        row = {r["url"]: r for r in store.refs(env.conn)}[short_url]
        assert row["about"] == 1
        assert row["screened"] is None
        assert recipes.listing(env.conn, now=NOW) == []

    def test_vr18_own_channel_short_with_generic_title_stores_about_one(self, make_env):
        env = make_env()
        ext = FakeRecipeExtractor()
        med = FakeMedia()
        mod = FakeModel(default_answer=valid_opinion(betting=False))
        clk = VirtualClock()

        ch, breakouts = build_realistic_channel(
            ext,
            key="owncreator",
            name="Studio Main",
            usual_view_list=[1000, 1000, 1000, 1000, 1000, 1000],
            breakout_specs=[
                {"title": "Watch until the very end", "views": 30_000, "duration_s": 25.0, "age_days": 1.0}
            ],
            now=NOW,
        )
        short_url = breakouts[0]["webpage_url"]
        set_recipe_settings(
            env,
            {
                "enabled": True,
                "creators": [{"name": "Zelda Speedruns", "url": channel_shorts_tab(ch.handle)}],
            },
        )

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        row = {r["url"]: r for r in store.refs(env.conn)}[short_url]
        assert row["about"] == 1
        assert row["screened"] == 1
        assert [c["link"] for c in recipes.listing(env.conn, now=NOW)] == [short_url]

    def test_vr18_description_mention_is_never_evidence(self, make_env):
        env = make_env()
        _camp, long_url, _ch, short_url, ext, med, clk = _setup_off_subject_search_campaign(
            env,
            camp_id="camp-vr18-desc",
            breakout_title="Sleepy kitten naps on keyboard",
            breakout_description="Inspired by Fortnite 1v1 and Fortnite clips! Watch Fortnite daily.",
        )
        ans = valid_opinion(betting=False)
        ans["about_subject"] = False
        mod = FakeModel(default_answer=ans)

        res = recipes.run(env.conn, env.cfg, now=NOW, extractor=ext, media=med, model=mod, sleep=clk.sleep, clock=clk)
        assert res["status"] == "ok"
        # Description alone must NOT satisfy about_subject, so model must be asked and its "no" keeps it out.
        assert len(mod.calls) == 1
        row = {r["url"]: r for r in store.refs(env.conn)}[short_url]
        assert row["about"] == 0
        assert row["match_video"] is None
        assert long_url not in med.words_calls
        assert recipes.listing(env.conn, now=NOW) == []
