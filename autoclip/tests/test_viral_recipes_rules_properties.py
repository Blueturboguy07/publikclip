"""Pure example and fixed-seed property tests for VR2 to VR12 (autoclip.recipes.rules).

Written solely from docs/INVARIANTS.md (VR1 to VR17) and public signatures of
autoclip.recipes.rules, media.parse_json3, and engine_copy.
"""
from __future__ import annotations

import copy
import math
import statistics
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip.recipes import engine_copy, media, rules

PROP = settings(
    max_examples=120,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# ============================================================================
# VR2: Usual views
# ============================================================================
class TestVR2UsualViews:
    def test_vr2_fewer_than_five_known_returns_none_and_count(self):
        # Creator with only 2 videos -> 1 other short -> undefined usual views
        assert rules.usual_views([1200]) == (None, 1)
        assert rules.usual_views([1000, None, 2000, None, 3000, 4000]) == (None, 4)
        assert rules.usual_views([]) == (None, 0)
        assert rules.usual_views([None, None, None, None, None, None]) == (None, 0)

    def test_vr2_exactly_five_known_and_zero_views_are_known(self):
        # Unknown (None) is never 0, whereas 0 IS a known reading.
        assert rules.usual_views([0, 0, 100, 200, 300]) == (100.0, 5)
        assert rules.usual_views([None, 500, 1000, None, 2000, 3000, 4000]) == (2000.0, 5)

    def test_vr2_even_count_uses_statistical_median(self):
        assert rules.usual_views([100, 200, 300, 400, 500, 600]) == (350.0, 6)

    @seed(2026122902)
    @PROP
    @given(
        others=st.lists(
            st.one_of(st.none(), st.integers(min_value=0, max_value=10_000_000)),
            max_size=40,
        )
    )
    def test_vr2_property_usual_views_exact_median_and_threshold(self, others):
        known = [v for v in others if v is not None]
        u, n = rules.usual_views(others)
        assert n == len(known)
        if len(known) < 5:
            assert u is None
        else:
            assert u == pytest.approx(float(statistics.median(known)))
        # Order invariance
        assert rules.usual_views(list(reversed(others))) == (u, n)


# ============================================================================
# VR3: Ratio
# ============================================================================
class TestVR3BreakoutRatio:
    def test_vr3_examples(self):
        assert rules.breakout_ratio(3000, 1000.0) == pytest.approx(3.0)
        assert rules.breakout_ratio(0, 1000.0) == pytest.approx(0.0)
        assert rules.breakout_ratio(5000, 0.0) is None
        assert rules.breakout_ratio(5000, -10.0) is None
        assert rules.breakout_ratio(None, 1000.0) is None
        assert rules.breakout_ratio(5000, None) is None

    @seed(2026122903)
    @PROP
    @given(
        views=st.one_of(st.none(), st.integers(min_value=0, max_value=10**8)),
        usual=st.one_of(
            st.none(),
            st.floats(min_value=-100.0, max_value=1e7, allow_nan=False, allow_infinity=False),
        ),
    )
    def test_vr3_property_breakout_ratio_definition(self, views, usual):
        res = rules.breakout_ratio(views, usual)
        if views is None or usual is None or usual <= 0:
            assert res is None
        else:
            assert res == pytest.approx(views / usual)


# ============================================================================
# VR4: Breakout
# ============================================================================
class TestVR4Breakout:
    def test_vr4_exact_boundaries(self):
        # Exact passing boundaries
        assert rules.is_breakout(1000, 3.0, 0.0) is True
        assert rules.is_breakout(1000, 3.0, 14.0) is True
        # Just outside each boundary
        assert rules.is_breakout(999, 10.0, 2.0) is False
        assert rules.is_breakout(50_000, 2.9999, 2.0) is False
        assert rules.is_breakout(50_000, 5.0, 14.0001) is False
        assert rules.is_breakout(50_000, 5.0, -0.001) is False
        # Missing values
        assert rules.is_breakout(None, 5.0, 2.0) is False
        assert rules.is_breakout(5000, None, 2.0) is False
        assert rules.is_breakout(5000, 5.0, None) is False

    @seed(2026122904)
    @PROP
    @given(
        views=st.one_of(st.none(), st.integers(min_value=-10, max_value=100_000)),
        ratio=st.one_of(
            st.none(),
            st.floats(min_value=-5.0, max_value=50.0, allow_nan=False, allow_infinity=False),
        ),
        age_days=st.one_of(
            st.none(),
            st.floats(min_value=-5.0, max_value=30.0, allow_nan=False, allow_infinity=False),
        ),
    )
    def test_vr4_property_is_breakout_iff_thresholds(self, views, ratio, age_days):
        expected = (
            views is not None
            and ratio is not None
            and age_days is not None
            and ratio >= 3.0
            and views >= 1000
            and 0.0 <= age_days <= 14.0
        )
        assert rules.is_breakout(views, ratio, age_days) is expected


# ============================================================================
# VR5: Order
# ============================================================================
class TestVR5Order:
    def test_vr5_rank_key_and_url_tiebreak(self):
        assert rules.rank_key(8.0, 1.0) == pytest.approx(3.0)
        assert rules.rank_key(8.0, 1.25) == pytest.approx(3.75)
        items = [
            ("https://www.youtube.com/watch?v=zzzzzzzzzzz", 8.0, 1.0),
            ("https://www.youtube.com/watch?v=aaaaaaaaaaa", 8.0, 1.0),
            ("https://www.youtube.com/watch?v=mmmmmmmmmmm", 16.0, 1.0),
        ]
        ordered = sorted(items, key=lambda x: (-rules.rank_key(x[1], x[2]), x[0]))
        assert [x[0] for x in ordered] == [
            "https://www.youtube.com/watch?v=mmmmmmmmmmm",
            "https://www.youtube.com/watch?v=aaaaaaaaaaa",
            "https://www.youtube.com/watch?v=zzzzzzzzzzz",
        ]

    @seed(2026122905)
    @PROP
    @given(
        r1=st.floats(min_value=1.01, max_value=1000.0, allow_nan=False, allow_infinity=False),
        r2=st.floats(min_value=1.01, max_value=1000.0, allow_nan=False, allow_infinity=False),
        w1=st.floats(min_value=0.5, max_value=1.5, allow_nan=False, allow_infinity=False),
        w2=st.floats(min_value=0.5, max_value=1.5, allow_nan=False, allow_infinity=False),
    )
    def test_vr5_property_rank_key_formula_and_monotonicity(self, r1, r2, w1, w2):
        assert rules.rank_key(r1, w1) == pytest.approx(math.log2(r1) * w1)
        if r2 > r1 + 1e-6:
            assert rules.rank_key(r2, w1) > rules.rank_key(r1, w1)
        if w2 > w1 + 1e-6:
            assert rules.rank_key(r1, w2) > rules.rank_key(r1, w1)


# ============================================================================
# VR6: Source time (match_words)
# ============================================================================
class TestVR6MatchWords:
    def test_vr6_exact_and_offset_match(self):
        long_words = [
            (w, 100.0 + i * 0.4)
            for i, w in enumerate(
                "intro filler words before the clip starts then wait until you see what happens right now on stage tonight".split()
            )
        ]
        # Short quotes from "wait" (index 8 -> t = 103.2s) starting at t = 1.2s => delta = 102.0s
        excerpt = "wait until you see what happens right now on stage tonight".split()
        short_words = [(w, 1.2 + i * 0.4) for i, w in enumerate(excerpt)]
        res = rules.match_words(short_words, long_words, duration_s=28.0)
        assert res is not None
        start_s, end_s, share = res
        assert start_s == pytest.approx(102.0, abs=0.2)
        assert end_s == pytest.approx(start_s + 28.0, abs=1e-6)
        assert share == pytest.approx(1.0)

    def test_vr6_negative_delta_clamps_start_to_zero(self):
        words = "alpha beta gamma delta epsilon zeta eta theta".split()
        long_w = [(w, 0.5 + i * 0.3) for i, w in enumerate(words)]
        short_w = [(w, 2.0 + i * 0.3) for i, w in enumerate(words)]
        res = rules.match_words(short_w, long_w, duration_s=15.0)
        assert res is not None
        start_s, end_s, share = res
        assert start_s == 0.0
        assert end_s == pytest.approx(15.0)
        assert share == pytest.approx(1.0)

    def test_vr6_ambiguous_repeated_passage_returns_none(self):
        # Same phrase occurs twice in long video 120s apart => |K2| == |K| => must return None
        phrase = "never give up on the crazy dream today alright".split()
        long_w = [(w, 10.0 + i * 0.4) for i, w in enumerate(phrase)] + [
            (w, 130.0 + i * 0.4) for i, w in enumerate(phrase)
        ]
        short_w = [(w, 0.0 + i * 0.4) for i, w in enumerate(phrase)]
        assert rules.match_words(short_w, long_w, duration_s=20.0) is None

    def test_vr6_too_few_grams_or_low_share_returns_none(self):
        # Only 6 words -> 2 five-grams (< 3 required) even at 100% share
        six = "one two three four five six".split()
        assert rules.match_words([(w, float(i)) for i, w in enumerate(six)], [(w, 50.0 + i) for i, w in enumerate(six)], 10.0) is None

        # 3 matching grams out of 15 grams -> share = 0.2 < 0.3 -> None
        shared = "red blue green yellow purple orange black".split()  # 7 words -> 3 5-grams
        tail = [f"noise{i}" for i in range(12)]  # total 19 words -> 15 5-grams
        short_w = [(w, i * 0.5) for i, w in enumerate(shared + tail)]
        long_w = [(w, 40.0 + i * 0.5) for i, w in enumerate(shared)]
        assert rules.match_words(short_w, long_w, duration_s=20.0) is None

    def test_vr6_foreign_language_captions_and_apostrophes(self):
        # Spanish accented characters and apostrophes
        long_text = "hoy vamos a ver cómo funciona el nuevo sistema sin ningún problema en vivo"
        short_text = "ver cómo funciona el nuevo sistema sin ningún problema"
        long_w = [(w, 200.0 + i * 0.4) for i, w in enumerate(long_text.split())]
        # "ver" is index 3 -> 201.2s in long, starts at 0.2s in short -> delta = 201.0s
        short_w = [(w, 0.2 + i * 0.4) for i, w in enumerate(short_text.split())]
        res = rules.match_words(short_w, long_w, duration_s=22.0)
        assert res is not None
        assert res[0] == pytest.approx(201.0, abs=0.2)
        assert res[1] == pytest.approx(res[0] + 22.0)

    @seed(2026122906)
    @PROP
    @given(
        shift=st.floats(min_value=0.0, max_value=3600.0, allow_nan=False, allow_infinity=False),
        duration_s=st.floats(min_value=5.0, max_value=180.0, allow_nan=False, allow_infinity=False),
        n_words=st.integers(min_value=8, max_value=20),
    )
    def test_vr6_property_unique_shifted_excerpt_recovers_start_and_end(self, shift, duration_s, n_words):
        # Distinct vocabulary guarantees unique 5-grams (no |K2| ambiguity)
        prefix = [f"pre{i}" for i in range(10)]
        body = [f"tok{i}" for i in range(n_words)]
        suffix = [f"suf{i}" for i in range(10)]
        long_w = [(w, round(shift + (i - 10) * 0.5, 4)) for i, w in enumerate(prefix + body + suffix) if shift + (i - 10) * 0.5 >= 0]
        # Ensure all body words are included with exact delta == shift
        long_w = [(w, round(shift + i * 0.5, 4)) for i, w in enumerate(body)]
        short_w = [(w, round(i * 0.5, 4)) for i, w in enumerate(body)]
        res = rules.match_words(short_w, long_w, duration_s=duration_s)
        assert res is not None
        start_s, end_s, share = res
        assert start_s == pytest.approx(shift, abs=1e-3)
        assert end_s == pytest.approx(start_s + duration_s, abs=1e-3)
        assert 0.3 <= share <= 1.0

    @seed(2026122960)
    @PROP
    @given(
        short_words=st.lists(
            st.tuples(
                st.sampled_from(["alpha", "beta", "gamma", "delta", "eps", "zeta"]),
                st.floats(min_value=0.0, max_value=60.0, allow_nan=False, allow_infinity=False),
            ),
            max_size=15,
        ),
        long_words=st.lists(
            st.tuples(
                st.sampled_from(["alpha", "beta", "gamma", "delta", "eps", "zeta"]),
                st.floats(min_value=0.0, max_value=600.0, allow_nan=False, allow_infinity=False),
            ),
            max_size=25,
        ),
        duration_s=st.floats(min_value=1.0, max_value=180.0, allow_nan=False, allow_infinity=False),
    )
    def test_vr6_property_match_words_postconditions(self, short_words, long_words, duration_s):
        res = rules.match_words(short_words, long_words, duration_s=duration_s)
        if len(short_words) < 7:
            # At most 2 five-grams exist when len < 7, so |K| >= 3 is impossible
            assert res is None
        if res is not None:
            start_s, end_s, share = res
            assert start_s >= 0.0
            assert end_s == pytest.approx(start_s + duration_s, abs=1e-6)
            assert 0.3 <= share <= 1.0 + 1e-9


# ============================================================================
# VR9: Rules win (apply_recipe)
# ============================================================================
_BOOL_GUARD_KEYS = ("keyword_callouts", "sfx", "hook_overlay", "visual_overlays", "progress_bar")
_ALLOWED_MODIFIED_KEYS = {
    "min_length_s",
    "max_length_s",
    *_BOOL_GUARD_KEYS,
    "caption_presets",
    "moment_hints",
    "reference_hooks",
    "brief_text",
    "hook_archetypes",
    "tighten",
}


class TestVR9ApplyRecipe:
    def test_vr9_none_recipe_and_empty_hints_returns_unchanged_copy(self):
        opts = {
            "min_length_s": 15.0,
            "max_length_s": 60.0,
            "sfx": False,
            "caption_presets": ["classic", "hormozi"],
            "brief_text": "Keep it sharp.",
            "reference_hooks": ["Existing hook"],
        }
        before = copy.deepcopy(opts)
        out = rules.apply_recipe(opts, None, [], ["Should not be added when R is None and H is empty"])
        assert out == before
        assert opts == before

    def test_vr9_music_video_and_finished_edit_never_change(self):
        recipe = {
            "duration_s": 30.0,
            "moment_kind": "reveal",
            "hook_type": "curiosity_gap",
            "caption_style": "word_by_word",
            "silence_ratio": 0.05,
            "sfx": True,
        }
        for flag in ("music_video", "finished_edit"):
            opts = {flag: True, "min_length_s": 12.0, "max_length_s": 90.0, "brief_text": "Original"}
            before = copy.deepcopy(opts)
            out = rules.apply_recipe(opts, recipe, [{"start_s": 10, "end_s": 40}], ["Some hook"])
            assert out == before
            assert opts == before

    def test_vr9_narrow_window_and_preserve_when_intersection_under_5s(self):
        # Intersection [22.5, 37.5] inside [15, 60] is 15s >= 5s -> narrows
        opts = {"min_length_s": 15.0, "max_length_s": 60.0}
        out = rules.apply_recipe(opts, {"duration_s": 30.0}, [], [])
        assert out["min_length_s"] == pytest.approx(22.5)
        assert out["max_length_s"] == pytest.approx(37.5)

        # Recipe duration 10s -> [7.5, 12.5] intersect [15, 60] is empty (<5s) -> unchanged
        out2 = rules.apply_recipe(opts, {"duration_s": 10.0}, [], [])
        assert out2["min_length_s"] == pytest.approx(15.0)
        assert out2["max_length_s"] == pytest.approx(60.0)

        # Intersection [15, 19.0] is 4s (<5s) -> unchanged
        out3 = rules.apply_recipe({"min_length_s": 15.0, "max_length_s": 60.0}, {"duration_s": 15.2}, [], [])
        assert out3["min_length_s"] == pytest.approx(15.0)
        assert out3["max_length_s"] == pytest.approx(60.0)

    def test_vr9_bounds_never_exceed_original_even_with_fractional_limits(self):
        # VR9(a): min(O) <= min(O') <= max(O') <= max(O) must hold for all float bounds
        opts_hi = {"min_length_s": 12.006, "max_length_s": 20.006}
        out_hi = rules.apply_recipe(opts_hi, {"duration_s": 18.0}, [], [])
        assert out_hi["min_length_s"] >= opts_hi["min_length_s"]
        assert out_hi["max_length_s"] <= opts_hi["max_length_s"]

        opts_lo = {"min_length_s": 12.004, "max_length_s": 25.0}
        out_lo = rules.apply_recipe(opts_lo, {"duration_s": 15.0}, [], [])
        assert out_lo["min_length_s"] >= opts_lo["min_length_s"]
        assert out_lo["max_length_s"] <= opts_lo["max_length_s"]

    def test_vr9_booleans_never_flip_false_to_true_and_presets_stay_permutation(self):
        opts = {
            "min_length_s": 12.0,
            "max_length_s": 90.0,
            "keyword_callouts": False,
            "sfx": False,
            "hook_overlay": False,
            "visual_overlays": False,
            "progress_bar": False,
            "caption_presets": ["classic", "viral_gold", "hormozi"],
            "brief_text": "Campaign rule: no profanity.",
            "moment_hints": [{"start_s": 5.0, "end_s": 25.0}],
            "reference_hooks": ["Hook A"],
            "custom_required_field": "untouched",
        }
        recipe = {
            "duration_s": 40.0,
            "moment_kind": "reaction",
            "hook_type": "bold_claim",
            "caption_style": "word_by_word",
            "silence_ratio": 0.04,
            "sfx": True,
        }
        hints = [{"start_s": 100.0, "end_s": 140.0}]
        theirs = ["Hook A", "Hook B"]
        out = rules.apply_recipe(opts, recipe, hints, theirs)

        for k in _BOOL_GUARD_KEYS:
            assert out[k] is False
        assert sorted(out["caption_presets"]) == sorted(opts["caption_presets"])
        assert out["moment_hints"] == opts["moment_hints"] + hints
        assert out["reference_hooks"] == ["Hook A", "Hook B"]
        assert out["brief_text"].startswith(opts["brief_text"])
        assert out["custom_required_field"] == "untouched"

    def test_vr9_unknown_moment_kind_not_injected_into_brief_text(self):
        opts = {"brief_text": "Stay on topic."}
        recipe = {"duration_s": 30.0, "moment_kind": "INJECTED_ARBITRARY_TEXT_XYZ"}
        out = rules.apply_recipe(opts, recipe, [], [])
        assert "INJECTED_ARBITRARY_TEXT_XYZ" not in out.get("brief_text", "")

    @seed(2026122909)
    @PROP
    @given(
        min_l=st.one_of(st.none(), st.floats(min_value=5.0, max_value=45.0, allow_nan=False, allow_infinity=False)),
        span=st.floats(min_value=6.0, max_value=60.0, allow_nan=False, allow_infinity=False),
        bools=st.fixed_dictionaries({k: st.one_of(st.none(), st.booleans()) for k in _BOOL_GUARD_KEYS}),
        presets=st.one_of(
            st.none(),
            st.lists(
                st.sampled_from(["hormozi", "beast", "viral_gold", "classic", "karaoke-pop", "gaming_punch"]),
                unique=True,
                max_size=5,
            ),
        ),
        music_video=st.booleans(),
        finished_edit=st.booleans(),
        brief=st.text(alphabet="abcdefghijklmnopqrstuvwxyz .", max_size=40),
        dur=st.one_of(st.none(), st.floats(min_value=3.0, max_value=180.0, allow_nan=False, allow_infinity=False)),
        moment_kind=st.one_of(st.none(), st.sampled_from([*rules.KINDS.keys(), "other", "bogus"])),
        hook_type=st.one_of(st.none(), st.sampled_from([*rules.HOOK_TYPES, "unknown"])),
        caption_style=st.one_of(
            st.none(),
            st.sampled_from(["word_by_word", "phrase_blocks", "full_sentences", "headline_only", "none"]),
        ),
        silence_ratio=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False)),
        recipe_sfx=st.one_of(st.none(), st.booleans()),
        hints=st.lists(
            st.fixed_dictionaries({"start_s": st.floats(0, 500, allow_nan=False), "end_s": st.floats(1, 600, allow_nan=False)}),
            max_size=3,
        ),
        theirs=st.lists(st.text(alphabet="abcdef ", min_size=1, max_size=20), max_size=4),
        use_recipe=st.booleans(),
    )
    def test_vr9_property_rules_win_all_clauses(
        self,
        min_l,
        span,
        bools,
        presets,
        music_video,
        finished_edit,
        brief,
        dur,
        moment_kind,
        hook_type,
        caption_style,
        silence_ratio,
        recipe_sfx,
        hints,
        theirs,
        use_recipe,
    ):
        opts: dict[str, Any] = {
            "brief_text": brief,
            "moment_hints": [{"start_s": 1.0, "end_s": 10.0}],
            "reference_hooks": ["seed hook"],
            "unchanged_marker": {"nested": 42},
        }
        if min_l is not None:
            opts["min_length_s"] = min_l
            opts["max_length_s"] = min_l + span
        for k, v in bools.items():
            if v is not None:
                opts[k] = v
        if presets is not None:
            opts["caption_presets"] = list(presets)
        if music_video:
            opts["music_video"] = True
        if finished_edit:
            opts["finished_edit"] = True

        recipe = (
            {
                "duration_s": dur,
                "moment_kind": moment_kind,
                "hook_type": hook_type,
                "caption_style": caption_style,
                "silence_ratio": silence_ratio,
                "sfx": recipe_sfx,
            }
            if use_recipe
            else None
        )

        snap = copy.deepcopy(opts)
        out = rules.apply_recipe(opts, recipe, hints, theirs)

        # Never mutates caller's dict
        assert opts == snap

        # Base / (f)
        if (recipe is None and not hints) or music_video or finished_edit:
            assert out == snap
            return

        # (a) Length bounds
        lo0 = float(snap.get("min_length_s", 12.0))
        hi0 = float(snap.get("max_length_s", 90.0))
        lo1 = float(out.get("min_length_s", 12.0))
        hi1 = float(out.get("max_length_s", 90.0))
        assert lo0 - 1e-9 <= lo1 <= hi1 <= hi0 + 1e-9
        if recipe is not None and dur is not None and dur > 0:
            cand_lo = max(lo0, 0.75 * dur)
            cand_hi = min(hi0, 1.25 * dur)
            if cand_hi - cand_lo >= 5.0:
                assert lo1 == pytest.approx(cand_lo, abs=1e-6)
                assert hi1 == pytest.approx(cand_hi, abs=1e-6)
            else:
                assert lo1 == pytest.approx(lo0, abs=1e-6)
                assert hi1 == pytest.approx(hi0, abs=1e-6)

        # (b) Booleans never change False -> True
        for k in _BOOL_GUARD_KEYS:
            if snap.get(k) is False:
                assert out.get(k) is False

        # (c) caption_presets permutation; absent stays absent
        if "caption_presets" not in snap:
            assert "caption_presets" not in out
        else:
            assert sorted(out["caption_presets"]) == sorted(snap["caption_presets"])

        # (d) moment_hints and reference_hooks prefixes
        assert out["moment_hints"][: len(snap["moment_hints"])] == snap["moment_hints"]
        assert out["moment_hints"][len(snap["moment_hints"]) :] == hints
        assert out["reference_hooks"][: len(snap["reference_hooks"])] == snap["reference_hooks"]
        expected_added = []
        seen = set(snap["reference_hooks"])
        for t in theirs:
            if t and t not in seen:
                seen.add(t)
                expected_added.append(t)
        # Every member of theirs (non-empty) not already present is appended in order
        for item in expected_added:
            assert item in out["reference_hooks"]

        # (e) Other keys unchanged; brief_text prefix preserved
        assert out["unchanged_marker"] == snap["unchanged_marker"]
        assert out["brief_text"].startswith(snap["brief_text"])
        if moment_kind == "bogus":
            assert "bogus" not in out["brief_text"][len(snap["brief_text"]) :]


# ============================================================================
# VR10: One source moment once (same_moment)
# ============================================================================
class TestVR10SameMoment:
    def test_vr10_boundary_examples(self):
        # Touching endpoints -> overlap 0 -> False
        assert rules.same_moment((0.0, 10.0), (10.0, 20.0)) is False
        # Long clips: 3.0s overlap -> True, 2.9s overlap -> False
        assert rules.same_moment((0.0, 30.0), (27.0, 60.0)) is True
        assert rules.same_moment((0.0, 30.0), (27.1, 60.0)) is False
        # Short clips: 2.0s overlap on 4.0s clip -> 0.5 share -> True
        assert rules.same_moment((0.0, 4.0), (2.0, 6.0)) is True
        assert rules.same_moment((0.0, 4.0), (2.1, 6.0)) is False

    @seed(2026122910)
    @PROP
    @given(
        a=st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False),
        la=st.floats(min_value=0.5, max_value=120.0, allow_nan=False, allow_infinity=False),
        c=st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False),
        lc=st.floats(min_value=0.5, max_value=120.0, allow_nan=False, allow_infinity=False),
    )
    def test_vr10_property_same_moment_formula_and_symmetry(self, a, la, c, lc):
        b = a + la
        d = c + lc
        o = max(0.0, min(b, d) - max(a, c))
        expected = o > 0 and (o >= 3.0 or o >= 0.5 * min(la, lc))
        assert rules.same_moment((a, b), (c, d)) is expected
        assert rules.same_moment((c, d), (a, b)) is expected
        assert rules.same_moment((a, b), (a, b)) is True


# ============================================================================
# VR11: Own words (norm, copies_words)
# ============================================================================
class TestVR11CopiesWords:
    def test_vr11_norm_and_copy_examples(self):
        assert rules.norm("Don't stop! Wait 42 seconds...") == ["dont", "stop", "wait", "42", "seconds"]
        # 5 consecutive shared words
        assert rules.copies_words(
            "Whoa, you won't believe what happened next in the studio",
            ["You won't believe what happened next on stage"],
        ) is True
        # Only 4 consecutive shared words from a 6-word reference -> False
        assert rules.copies_words(
            "you wont believe what came later",
            ["you wont believe what happened yesterday"],
        ) is False
        # 3-word and 4-word reference contained in ours -> True
        assert rules.copies_words("Wait for the end please", ["Wait for the"]) is True
        assert rules.copies_words("This is why it broke down", ["why it broke down"]) is True
        # 1-word or 2-word reference -> False
        assert rules.copies_words("Wait for the twist", ["Wait for", "twist"]) is False
        # Empty inputs
        assert rules.copies_words("", ["anything here at all"]) is False
        assert rules.copies_words("some text", []) is False
        # Foreign-language words (Spanish)
        assert rules.copies_words(
            "mira lo que pasó al final del partido",
            ["lo que pasó al final"],
        ) is True

    @seed(2026122911)
    @PROP
    @given(
        ours_tokens=st.lists(st.sampled_from(["w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8"]), max_size=14),
        ref_list=st.lists(
            st.lists(st.sampled_from(["w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8"]), max_size=10),
            max_size=5,
        ),
    )
    def test_vr11_property_copies_words_exact_spec(self, ours_tokens, ref_list):
        ours = " ".join(ours_tokens)
        theirs = [" ".join(r) for r in ref_list]

        def ref_expected(o: list[str], t: list[str]) -> bool:
            if len(t) in (3, 4):
                for i in range(len(o) - len(t) + 1):
                    if o[i : i + len(t)] == t:
                        return True
            if len(t) >= 5 and len(o) >= 5:
                o5 = {tuple(o[i : i + 5]) for i in range(len(o) - 4)}
                for i in range(len(t) - 4):
                    if tuple(t[i : i + 5]) in o5:
                        return True
            return False

        expected = any(ref_expected(ours_tokens, r) for r in ref_list)
        assert rules.copies_words(ours, theirs) is expected
        # Case and punctuation invariance
        punctuated_ours = " !! ".join(tok.upper() for tok in ours_tokens)
        assert rules.copies_words(punctuated_ours, theirs) is expected


# ============================================================================
# VR12: Learning (outcome_score, weight)
# ============================================================================
class TestVR12OutcomeAndWeight:
    def test_vr12_outcome_score_examples(self):
        assert rules.outcome_score(0.0) == pytest.approx(-1.0)
        assert rules.outcome_score(1 / 8) == pytest.approx(-1.0)
        assert rules.outcome_score(0.01) == pytest.approx(-1.0)
        assert rules.outcome_score(1.0) == pytest.approx(0.0)
        assert rules.outcome_score(2.0) == pytest.approx(1 / 3)
        assert rules.outcome_score(8.0) == pytest.approx(1.0)
        assert rules.outcome_score(500.0) == pytest.approx(1.0)

    def test_vr12_weight_examples_and_cutoff(self):
        assert rules.weight([]) == pytest.approx(1.0)
        # 5 worst scores: 1 + 0.5 * (-5) / 10 = 0.75 (still usable)
        assert rules.weight([-1.0] * 5) == pytest.approx(0.75)
        # 6 worst scores: 1 + 0.5 * (-6) / 11 = 0.7272... (< 0.75, dropped)
        assert rules.weight([-1.0] * 6) < 0.75

    @seed(2026122912)
    @PROP
    @given(
        r1=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        r2=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    )
    def test_vr12_property_outcome_score_bounds_and_monotone(self, r1, r2):
        s1 = rules.outcome_score(r1)
        s2 = rules.outcome_score(r2)
        assert -1.0 <= s1 <= 1.0
        clamped = min(8.0, max(1 / 8, r1))
        assert s1 == pytest.approx(math.log2(clamped) / 3.0)
        if r2 >= r1:
            assert s2 >= s1 - 1e-12

    @seed(2026122913)
    @PROP
    @given(
        scores=st.lists(
            st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False),
            max_size=60,
        ),
        extra=st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    )
    def test_vr12_property_weight_bounds_and_single_step_cap(self, scores, extra):
        w0 = rules.weight(scores)
        w1 = rules.weight(scores + [extra])
        assert 0.5 < w0 < 1.5
        assert 0.5 < w1 < 1.5
        assert w0 == pytest.approx(1.0 + 0.5 * sum(scores) / (len(scores) + 5))
        # VR12: one result moves w by at most 1/12
        assert abs(w1 - w0) <= (1.0 / 12.0) + 1e-9


# ============================================================================
# Media json3 parser & engine_copy compact helper
# ============================================================================
class TestMediaJson3AndSignals:
    def test_parse_json3_extracts_words_and_seconds(self):
        payload = {
            "events": [
                {
                    "tStartMs": 1000,
                    "segs": [
                        {"utf8": "Wait"},
                        {"utf8": " for ", "tOffsetMs": 400},
                        {"utf8": "this\n", "tOffsetMs": 900},
                    ],
                },
                {"tStartMs": 2500, "segs": [{"utf8": "   "}]},
                {"tStartMs": 3200, "segs": [{"utf8": "moment", "tOffsetMs": 100}]},
            ]
        }
        words = media.parse_json3(payload)
        assert [w for w, _ in words] == ["Wait", "for", "this", "moment"]
        assert [t for _, t in words] == pytest.approx([1.0, 1.4, 1.9, 3.3])

    def test_engine_copy_compact_and_pace_band(self):
        sig = {
            "duration_seconds": 30.0,
            "is_vertical": True,
            "has_audio": True,
            "cut_times": [1.8, 4.5, 9.2],
            "cut_count": 3,
            "cuts_per_10s": 1.0,
            "cuts_in_first_3s": 1,
            "avg_shot_seconds": 7.5,
            "loudness_lufs": -14.0,
            "lra_lu": 5.0,
            "silence_ratio": 0.1,
            "unrelated_junk": "drop_me",
        }
        c = engine_copy.compact(sig)
        assert "unrelated_junk" not in c
        assert c["duration_seconds"] == 30.0
        # Docstring states compact keeps measured fields plus time of first cut (key name unspecified)
        assert any(isinstance(v, (int, float)) and abs(v - 1.8) < 1e-6 for v in c.values())
        assert engine_copy.pace_band(1.0) == "rapid"
        assert engine_copy.pace_band(2.5) == "brisk"
        assert engine_copy.pace_band(5.0) == "steady"
        assert engine_copy.pace_band(10.0) == "long_take"
