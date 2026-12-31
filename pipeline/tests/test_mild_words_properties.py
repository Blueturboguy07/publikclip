"""Hypothesis property tests for mild-word masking rules MW1 to MW8 (engine).

Each rule MW1..MW8 has a dedicated fixed-seed property test named with its id.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from publikclip_pipeline import mild_words
from publikclip_pipeline.autoclip_profile import cards, speech_captions, stage as ac_stage
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.edits import timeline as tl

from test_mild_words_examples import (
    BUNDLED_FONTS,
    _dialogue_lines,
    _dialogue_plain_text, _dialogue_times,
    _load_bot_mild_words,
    _ttf_has_codepoint,
)

SEED = 20261228
_BUNDLED_HAS_ASTERISK = {f: _ttf_has_codepoint(ass_mod.FONTS_DIR / f, 0x002A) for f in BUNDLED_FONTS}

PROP = settings(
    max_examples=40,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)

SAFE_WORDS = [
    "stream", "clip", "buzzer", "crowd", "moment", "game", "camera", "studio",
    "table", "river", "planet", "rocket", "coffee", "jacket", "window", "garden",
    "damn", "hell", "crap", "Scunthorpe", "class", "assassin", "snigger", "niggle",
    "cocktail", "Essex", "raccoon", "shiitake", "Nigeria", "Niger",
]

NAME_SAFE_PHRASES = [
    "Dick Cheney",
    "Moby Dick",
    "Uncle Dick",
    "Dick Van Dyke",
    "magna cum laude",
    "summa cum laude",
]

# Unambiguous single-word lowercase stems (avoiding context-gated proper-name words like dyke/dick/cum
# unless explicitly tested in safe/unsafe contexts).
SINGLE_SLURS = sorted(w for w in mild_words.SLURS if w.isalpha() and len(w) >= 3 and w not in {"dyke"})
SINGLE_SWEARS = sorted(
    w for w in mild_words.STRONG_SWEARS if w.isalpha() and len(w) >= 3 and w not in {"dick", "cum"}
)

# Concrete strong swears with unambiguous split-word test shapes (no common standalone halves).
SPLITTABLE_TARGETS = ["fuck", "fucking", "shit", "bitch", "nigga", "faggot", "bullshit"]

SAFE_WORD_ST = st.sampled_from(SAFE_WORDS)
SLUR_ST = st.sampled_from(SINGLE_SLURS)
SWEAR_ST = st.sampled_from(SINGLE_SWEARS)
CASE_MODE_ST = st.sampled_from(["lower", "upper", "title"])
OUTER_PUNCT_ST = st.sampled_from(["", "!", "?", ".", ",", "...", "?!", ")"])
LEAD_PUNCT_ST = st.sampled_from(["", "(", '"', "'"])


def _apply_case(word: str, mode: str) -> str:
    if mode == "upper":
        return word.upper()
    if mode == "title":
        return word.capitalize()
    return word.lower()


def _stretch(word: str, idx: int, extra: int) -> str:
    pos = idx % len(word)
    return word[:pos] + word[pos] * (1 + extra) + word[pos + 1 :]


# ---------------------------------------------------------------------------
# MW1: Slurs always masked, strong swears gated by mask_swears
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    prefix=st.lists(SAFE_WORD_ST, min_size=1, max_size=3),
    slur=SLUR_ST,
    mid=st.lists(SAFE_WORD_ST, min_size=1, max_size=2),
    swear=SWEAR_ST,
    suffix=st.lists(SAFE_WORD_ST, min_size=0, max_size=2),
    case_mode=CASE_MODE_ST,
)
def test_property_mw1_slurs_always_masked_swears_gated(prefix, slur, mid, swear, suffix, case_mode):
    slur_tok = _apply_case(slur, case_mode)
    swear_tok = _apply_case(swear, case_mode)
    tokens = [*prefix, slur_tok, *mid, swear_tok, *suffix]
    text = " ".join(tokens)

    out_on = mild_words.mask_text(text, mask_swears=True).split(" ")
    out_off = mild_words.mask_text(text, mask_swears=False).split(" ")

    slur_i = len(prefix)
    swear_i = len(prefix) + 1 + len(mid)

    # Slur MUST be masked for both mu=True and mu=False.
    assert out_on[slur_i] != slur_tok and "*" in out_on[slur_i]
    assert out_off[slur_i] != slur_tok and "*" in out_off[slur_i]

    # Strong swear MUST be masked iff mu=True.
    assert out_on[swear_i] != swear_tok and "*" in out_on[swear_i]
    assert out_off[swear_i] == swear_tok


@seed(SEED)
@PROP
@given(
    form=st.sampled_from(["whole", "underscore", "camel"]),
    swear=st.sampled_from(["fucking", "fuck", "shit", "bitch", "bullshit", "asshole", "motherfucker", "cunt", "whore", "slut"]),
    slur=st.sampled_from(["nigga", "niggas", "nigger", "faggot", "fag", "retard", "retarded", "kike", "spic", "chink", "tranny"]),
    prefix=st.sampled_from(["so", "no", "big", "real", "live", "top", "clip"]),
    suffix=st.sampled_from(["wild", "shot", "game", "vibe", "drop", "heat", "mode"]),
    mu=st.booleans(),
)
def test_property_mw1_hashtags_mask_swears_off_vs_on(form, swear, slur, prefix, suffix, mu):
    """MW1 hashtag property: strong swears stay untouched in whole/underscore/camel hashtags when mask_swears=False; slurs always masked; all masked when True."""
    def _build_tag(target: str) -> str:
        if form == "whole":
            return f"#{target}"
        if form == "underscore":
            return f"#{prefix}_{target}_{suffix}"
        return f"#{prefix.capitalize()}{target.capitalize()}{suffix.capitalize()}"

    swear_tag = _build_tag(swear)
    slur_tag = _build_tag(slur)

    out_swear = mild_words.mask_text(swear_tag, mask_swears=mu)
    out_slur = mild_words.mask_text(slur_tag, mask_swears=mu)
    out_line = mild_words.mask_text(f"Watch {swear_tag} and {slur_tag} live", mask_swears=mu)
    out_words = mild_words.mask_words(
        [ass_mod.Word(swear_tag, 0.0, 0.3), ass_mod.Word(slur_tag, 0.3, 0.6)],
        mask_swears=mu,
    )

    # Slur hashtag is ALWAYS masked regardless of mu.
    assert out_slur.startswith("#") and "*" in out_slur and slur not in out_slur.lower()
    assert slur not in out_line.lower()
    assert mild_words.has_masked_word(slur_tag, mask_swears=mu) is True
    assert out_words[1].text == out_slur

    if not mu:
        # Strong-swear hashtag stays untouched in every form when mask_swears=False.
        assert out_swear == swear_tag
        assert swear_tag in out_line
        assert mild_words.has_masked_word(swear_tag, mask_swears=False) is False
        assert out_words[0].text == swear_tag
    else:
        # With masking on, strong-swear hashtag is masked in every form.
        assert out_swear.startswith("#") and "*" in out_swear and swear not in out_swear.lower()
        assert swear not in out_line.lower()
        assert mild_words.has_masked_word(swear_tag, mask_swears=True) is True
        assert out_words[0].text == out_swear


# ---------------------------------------------------------------------------
# MW2: Creator mask shape, timing preservation, and idempotence
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    target=st.one_of(SLUR_ST, SWEAR_ST),
    case_mode=CASE_MODE_ST,
    lead=LEAD_PUNCT_ST,
    trail=OUTER_PUNCT_ST,
    stretch_idx=st.integers(min_value=0, max_value=12),
    stretch_extra=st.integers(min_value=0, max_value=3),
    durations=st.lists(st.floats(min_value=0.05, max_value=0.8, allow_nan=False, allow_infinity=False), min_size=3, max_size=6),
    mu=st.booleans(),
)
def test_property_mw2_mask_shape_timing_and_idempotence(
    target, case_mode, lead, trail, stretch_idx, stretch_extra, durations, mu
):
    stretched = _apply_case(_stretch(target, stretch_idx, stretch_extra), case_mode)
    raw_tok = f"{lead}{stretched}{trail}"
    masked = mild_words.mask_text(raw_tok, mask_swears=mu)

    # Length, outer punctuation, and first stem char (with case) preserved.
    assert len(masked) == len(raw_tok)
    if lead:
        assert masked.startswith(lead)
    if trail:
        assert masked.endswith(trail)
    core_in = stretched
    core_out = masked[len(lead) : len(masked) - len(trail) if trail else len(masked)]
    assert core_out[0] == core_in[0]

    # Idempotence on arbitrary text.
    if mu or target in mild_words.SLURS:
        assert "*" in core_out and masked != raw_tok
    assert mild_words.mask_text(masked, mask_swears=mu) == masked

    # Word list timing and length preservation.
    t = 0.0
    words = []
    for i, dur in enumerate(durations):
        txt = raw_tok if i == 1 else SAFE_WORDS[i % len(SAFE_WORDS)]
        words.append(ass_mod.Word(txt, round(t, 4), round(t + dur, 4)))
        t += dur + 0.05

    out_words = mild_words.mask_words(words, mask_swears=mu)
    assert len(out_words) == len(words)
    for orig, m in zip(words, out_words):
        assert m.start == orig.start
        assert m.end == orig.end
        assert len(m.text) == len(orig.text)
    # Idempotence on mask_words as well.
    out_words_2 = mild_words.mask_words(out_words, mask_swears=mu)
    assert [(w.text, w.start, w.end) for w in out_words_2] == [(w.text, w.start, w.end) for w in out_words]


# ---------------------------------------------------------------------------
# MW3: Zero false positives on safe words, names, and protected spans
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    safe_seq=st.lists(SAFE_WORD_ST, min_size=1, max_size=5),
    name_phrase=st.sampled_from(NAME_SAFE_PHRASES),
    bad_inside=st.one_of(SLUR_ST, SWEAR_ST),
    mu=st.booleans(),
)
def test_property_mw3_safe_words_and_protected_spans_untouched(safe_seq, name_phrase, bad_inside, mu):
    ass_tag = r"{\an8\fnAnton" + bad_inside + "}"
    html_tag = f"<span data-x='{bad_inside}'>"
    url = f"https://{bad_inside}.example.com/{bad_inside}"
    email = f"{bad_inside}@example.org"
    handle = f"@{bad_inside}tv"
    exact_line = f"Campaign {bad_inside.capitalize()} Official"

    text = f"{ass_tag} {' '.join(safe_seq)} {name_phrase} {url} {email} {handle} {html_tag}\\N{exact_line}\\h"
    got = mild_words.mask_text(text, mask_swears=mu, keep_exact=(exact_line.lower(),))
    assert got == text


@seed(SEED)
@PROP
@given(
    phrase_tokens=st.sampled_from([
        ("Official", "Shit", "Show"),
        ("Fuck", "The", "Noise"),
        ("Real", "Nigga", "Hours"),
        ("No", "Fucking", "Limits", "Now"),
    ]),
    occurrences=st.integers(min_value=2, max_value=5),
    between_bad=st.lists(
        st.sampled_from(["fucking", "shit", "bitch", "nigga", "faggot"]),
        min_size=1,
        max_size=2,
    ),
    between_safe=st.lists(
        st.sampled_from(["stream", "crowd", "moment", "game", "camera", "buzzer"]),
        min_size=1,
        max_size=2,
    ),
    case_modes=st.lists(CASE_MODE_ST, min_size=5, max_size=5),
    mu=st.booleans(),
)
def test_property_mw3_exact_campaign_phrase_any_occurrences_in_captions(
    phrase_tokens, occurrences, between_bad, between_safe, case_modes, mu
):
    """Rule 1 (MW3) property: every occurrence (2..N) of a multi-word exact phrase in captions stays verbatim while other targets in between are masked."""
    phrase_str = " ".join(phrase_tokens)
    tokens: list[str] = []
    phrase_positions: list[tuple[int, str]] = []
    bad_positions: list[tuple[int, str]] = []

    for occ in range(occurrences):
        mode = case_modes[occ % len(case_modes)]
        for pt in phrase_tokens:
            cased = _apply_case(pt, mode)
            phrase_positions.append((len(tokens), cased))
            tokens.append(cased)
        if occ < occurrences - 1:
            for sw in between_safe:
                tokens.append(sw)
            for bw in between_bad:
                bad_positions.append((len(tokens), bw))
                tokens.append(bw)

    words = [
        ass_mod.Word(tok, round(i * 0.2, 3), round(i * 0.2 + 0.15, 3))
        for i, tok in enumerate(tokens)
    ]
    masked_words = mild_words.mask_words(words, mask_swears=mu, keep_exact=(phrase_str,))
    assert len(masked_words) == len(words)
    for orig, got in zip(words, masked_words):
        assert (got.start, got.end) == (orig.start, orig.end)

    # Every occurrence of the multi-word exact campaign phrase stays verbatim.
    for idx, expected_tok in phrase_positions:
        assert masked_words[idx].text == expected_tok

    # Every other target word in between is still masked according to mu (slurs always, swears when mu=True).
    for idx, bw in bad_positions:
        if mu or bw in mild_words.SLURS:
            assert masked_words[idx].text != bw and "*" in masked_words[idx].text
        else:
            assert masked_words[idx].text == bw

    # Dict-form words agree identically.
    dict_words = [{"word": w.text, "start": w.start, "end": w.end} for w in words]
    masked_dicts = mild_words.mask_words(dict_words, mask_swears=mu, keep_exact=(phrase_str,))
    assert [d["word"] for d in masked_dicts] == [w.text for w in masked_words]


def _independent_protected_positions(text: str, keep_exact: Sequence[str]) -> tuple[set[int], list[tuple[int, int]]]:
    """Compute exact protected character positions purely in test code (no product code)."""
    low = text.lower()
    protected: set[int] = set()
    spans: list[tuple[int, int]] = []
    for phrase in keep_exact:
        needle = phrase.strip().lower()
        if not needle:
            continue
        start = 0
        while True:
            idx = low.find(needle, start)
            if idx < 0:
                break
            end = idx + len(needle)
            spans.append((idx, end))
            protected.update(range(idx, end))
            start = idx + 1
    return protected, spans


def _independent_protected_word_indices(tokens: Sequence[str], keep_exact: Sequence[str]) -> set[int]:
    """Compute exact protected word-token indices purely in test code (no product code)."""
    low_tokens = [t.lower() for t in tokens]
    protected: set[int] = set()
    for phrase in keep_exact:
        needle = phrase.strip().lower()
        if not needle:
            continue
        parts = needle.split()
        m = len(parts)
        if m == 1:
            for i, tok in enumerate(low_tokens):
                if needle in tok:
                    protected.add(i)
        else:
            for i in range(0, len(low_tokens) - m + 1):
                if low_tokens[i : i + m] == parts:
                    protected.update(range(i, i + m))
    return protected


@seed(SEED)
@PROP
@given(
    nested_pair=st.sampled_from([
        ("I Don't Give A Fuck", "Give A Fuck"),
        ("I Don't Give A Fuck", "Don't Give"),
        ("Fuck Tha Police", "Tha Police"),
        ("Official Fucking Shit Show", "Fucking Shit"),
    ]),
    partial_pair=st.sampled_from([
        ("Official Fucking Show", "Fucking Show Tonight", "Official Fucking Show Tonight"),
        ("Fuck The Crowd", "The Crowd Bitch", "Fuck The Crowd Bitch"),
    ]),
    touch_gap=st.sampled_from(["", " "]),
    reverse_order=st.booleans(),
    repeats=st.integers(min_value=1, max_value=3),
    wrapper=st.sampled_from(["plain", "handle", "link", "hashtag"]),
    outside_words=st.lists(
        st.sampled_from(["fucking", "shit", "bitch", "bullshit", "nigga", "faggot"]),
        min_size=2,
        max_size=4,
    ),
    case_mode=CASE_MODE_ST,
    mu=st.booleans(),
)
def test_property_mw3_keep_exact_nested_partial_touching_overlaps_independent_oracle(
    nested_pair, partial_pair, touch_gap, reverse_order, repeats, wrapper, outside_words, case_mode, mu
):
    """keep_exact (2) property: nested, partial, touching, repeated, and wrapped phrases vs outside swears checked against test-computed positions."""
    long_song, short_inner = nested_pair
    part_a, part_b, part_merged = partial_pair
    touch_a, touch_b = ("FuckOne", "ShitTwo") if touch_gap == "" else ("Fuck One", "Shit Two")
    touch_merged = f"{touch_a}{touch_gap}{touch_b}"
    wrapped_core = "FuckThaPolice"
    wrapped_inner = "ThaPolice"
    if wrapper == "handle":
        wrapped_block = f"@{wrapped_core}Official"
    elif wrapper == "link":
        wrapped_block = f"https://example.com/tracks/{wrapped_core}/live"
    elif wrapper == "hashtag":
        wrapped_block = f"#{wrapped_core}"
    else:
        wrapped_block = wrapped_core

    keep_list = [long_song, short_inner, part_a, part_b, touch_a, touch_b, wrapped_core, wrapped_inner]
    if reverse_order:
        keep_list.reverse()
    keep_exact = tuple(keep_list)

    blocks = [
        _apply_case(long_song, case_mode),
        _apply_case(part_merged, case_mode),
        _apply_case(touch_merged, case_mode),
        wrapped_block,
    ]
    pieces: list[str] = []
    outside_spans: list[tuple[int, int, str]] = []
    cursor = 0

    def _append(s: str) -> tuple[int, int]:
        nonlocal cursor
        if pieces:
            pieces.append(" ")
            cursor += 1
        start = cursor
        pieces.append(s)
        cursor += len(s)
        return start, cursor

    for r in range(repeats):
        for blk in blocks:
            _append(blk)
            _append("crowd")
            ow = outside_words[(r + len(outside_spans)) % len(outside_words)]
            s, e = _append(ow)
            outside_spans.append((s, e, ow))
            _append("moment")

    text = "".join(pieces)
    protected, spans = _independent_protected_positions(text, keep_exact)
    assert spans, "expected at least one protected span"
    for s, e, _ in outside_spans:
        assert not (protected & set(range(s, e))), "test bug: outside swear overlapped protected span"

    out = mild_words.mask_text(text, mask_swears=mu, keep_exact=keep_exact)
    assert len(out) == len(text)

    # Half 1: every character of every required phrase stays completely unchanged.
    for idx in protected:
        assert out[idx] == text[idx], f"protected char at {idx} changed: {text[max(0,idx-10):idx+10]!r} -> {out[max(0,idx-10):idx+10]!r}"
    for s, e in spans:
        assert out[s:e] == text[s:e]

    # Half 2: every strong swear or slur outside all required phrases is masked according to mu.
    for s, e, raw_w in outside_spans:
        got_w = out[s:e]
        if mu or raw_w in mild_words.SLURS:
            assert got_w != raw_w and "*" in got_w, f"outside word {raw_w!r} not masked: {got_w!r}"
        else:
            assert got_w == raw_w


@seed(SEED)
@PROP
@given(
    reverse_order=st.booleans(),
    repeats=st.integers(min_value=1, max_value=3),
    outside_words=st.lists(
        st.sampled_from(["fucking", "shit", "bitch", "nigga", "faggot"]),
        min_size=2,
        max_size=3,
    ),
    case_mode=CASE_MODE_ST,
    mu=st.booleans(),
)
def test_property_mw3_keep_exact_overlaps_in_mask_words_and_ass(
    reverse_order, repeats, outside_words, case_mode, mu
):
    """keep_exact (3) property: nested, partial, touching, repeated phrases split across caption words and finished ASS captions."""
    keep_list = [
        "I Don't Give A Fuck",
        "Give A Fuck",
        "Don't Give",
        "Official Fucking Show",
        "Fucking Show Tonight",
        "Fuck One",
        "Shit Two",
        "FuckThaPolice",
        "ThaPolice",
    ]
    if reverse_order:
        keep_list.reverse()
    keep_exact = tuple(keep_list)

    phrase_token_groups = [
        ["I", "Don't", "Give", "A", "Fuck"],
        ["Official", "Fucking", "Show", "Tonight"],
        ["Fuck", "One", "Shit", "Two"],
        ["@FuckThaPoliceOfficial", "#FuckThaPolice"],
    ]
    tokens: list[str] = []
    outside_indices: list[tuple[int, str]] = []
    for r in range(repeats):
        for grp in phrase_token_groups:
            for tok in grp:
                tokens.append(tok if tok.startswith(("@", "#")) else _apply_case(tok, case_mode))
            tokens.append("live")
            ow = outside_words[(r + len(outside_indices)) % len(outside_words)]
            outside_indices.append((len(tokens), ow))
            tokens.append(ow)

    protected_idxs = _independent_protected_word_indices(tokens, keep_exact)
    for idx, _ in outside_indices:
        assert idx not in protected_idxs

    words = [
        ass_mod.Word(tok, round(i * 0.2, 3), round(i * 0.2 + 0.15, 3))
        for i, tok in enumerate(tokens)
    ]
    masked = mild_words.mask_words(words, mask_swears=mu, keep_exact=keep_exact)
    assert len(masked) == len(words)
    for orig, got in zip(words, masked):
        assert (got.start, got.end) == (orig.start, orig.end)

    for idx in protected_idxs:
        assert masked[idx].text == words[idx].text
    for idx, ow in outside_indices:
        if mu or ow in mild_words.SLURS:
            assert masked[idx].text != ow and "*" in masked[idx].text
        else:
            assert masked[idx].text == ow

    # Finished ASS captions agree with mask_words and preserve all timestamps.
    ass_doc = ass_mod.build_ass(words, [], preset_name="classic", mask=True, mask_swears=mu, keep_exact=keep_exact)
    ass_raw = ass_mod.build_ass(words, [], preset_name="classic", mask=False)
    assert _dialogue_times(ass_doc) == _dialogue_times(ass_raw)
    chunks: list[str] = []
    for line in _dialogue_lines(ass_doc):
        txt = _dialogue_plain_text(line)
        if not chunks or chunks[-1] != txt:
            chunks.append(txt)
    plain = " ".join(chunks)
    assert plain == " ".join(w.text for w in masked)


# ---------------------------------------------------------------------------
# MW4: Words split across two caption chunks or line breaks
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    target=st.sampled_from(SPLITTABLE_TARGETS),
    split_seed=st.integers(min_value=0, max_value=20),
    gap=st.floats(min_value=0.0, max_value=0.34, allow_nan=False, allow_infinity=False),
    sep=st.sampled_from([r"\N", "\n"]),
    keep_it=st.booleans(),
)
def test_property_mw4_split_words_across_tokens_and_line_breaks(target, split_seed, gap, sep, keep_it):
    k = 1 + (split_seed % (len(target) - 1))
    left, right = target[:k], target[k:]
    expected_full = mild_words.mask_text(target, mask_swears=True)
    assert "*" in expected_full

    # Explicit hyphen split across adjacent tokens within <= 0.35s preserves timestamps and masks both parts.
    w1 = ass_mod.Word(f"{left}-", 1.0, 1.25)
    w2 = ass_mod.Word(right, round(1.25 + gap, 4), round(1.55 + gap, 4))
    out = mild_words.mask_words([w1, w2], mask_swears=True)
    assert len(out) == 2
    assert (out[0].start, out[0].end) == (w1.start, w1.end)
    assert (out[1].start, out[1].end) == (w2.start, w2.end)
    assert out[0].text == f"{expected_full[:k]}-"
    assert out[1].text == expected_full[k:]

    # Explicit hyphen split across \N or \n.
    broken = f"{left}-{sep}{right}"
    keep = (broken,) if keep_it else ()
    got_broken = mild_words.mask_text(broken, mask_swears=True, keep_exact=keep)
    if keep_it:
        assert got_broken == broken
    else:
        assert got_broken == f"{expected_full[:k]}-{sep}{expected_full[k:]}"


# ---------------------------------------------------------------------------
# MW5: Mostly-masked headline replacement
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    bad_words=st.lists(st.sampled_from(["fuck", "shit", "bitch", "nigga"]), min_size=1, max_size=3),
    safe_words=st.lists(st.sampled_from(["stream", "clip", "buzzer", "crowd", "moment", "game"]), min_size=0, max_size=4),
    clean_ranks=st.lists(st.integers(min_value=1, max_value=100), min_size=1, max_size=4, unique=True),
)
def test_property_mw5_mostly_masked_headline_replacement(bad_words, safe_words, clean_ranks):
    # Check exact MW5 threshold formula directly on the generated headline.
    tokens = bad_words + safe_words
    headline_text = " ".join(tokens)
    masked_text = mild_words.mask_text(headline_text, mask_swears=True)
    masked_tokens = masked_text.split(" ")

    alpha_words = len(tokens)
    changed_alpha_words = sum(1 for a, b in zip(tokens, masked_tokens) if a != b)
    assert changed_alpha_words >= len(bad_words)
    total_core_chars = sum(len(a) for a in tokens)
    added_asterisks = sum(max(0, b.count("*") - a.count("*")) for a, b in zip(tokens, masked_tokens))
    expected_mostly = (changed_alpha_words / alpha_words >= 0.5) or (added_asterisks / total_core_chars >= 0.4)

    assert mild_words.mostly_masked(headline_text, mask_swears=True) is expected_mostly

    top_candidate = {"text": headline_text, "rank": 1000}
    clean_candidates = [
        {"text": f"Clean headline variant {i} at the buzzer", "rank": r}
        for i, r in enumerate(clean_ranks)
    ]
    all_candidates = [top_candidate, *clean_candidates]
    chosen = mild_words.pick_clean_variant(
        all_candidates,
        text_of=lambda c: c["text"],
        best=top_candidate,
        rank=lambda c: c["rank"],
        mask_swears=True,
    )
    if expected_mostly:
        expected_clean = max(clean_candidates, key=lambda c: c["rank"])
        assert chosen == expected_clean
    else:
        assert chosen == top_candidate


@seed(SEED)
@PROP
@given(
    mu=st.booleans(),
    best_kind=st.sampled_from(["mostly_slur", "mostly_swear", "lightly_masked"]),
    has_clean=st.booleans(),
    decoy_count=st.integers(min_value=1, max_value=3),
    clean_count=st.integers(min_value=1, max_value=3),
    clean_uses_swear_when_off=st.booleans(),
    slur=st.sampled_from(["nigga", "faggot", "retard"]),
    swear=st.sampled_from(["fucking", "shit", "bitch"]),
    safe_pool=st.lists(
        st.sampled_from(["Kai", "wins", "buzzer", "crowd", "moment", "game", "overtime", "reacts", "stream"]),
        min_size=6,
        max_size=8,
    ),
)
def test_property_mw5_strict_c_clean_replacement(
    mu, best_kind, has_clean, decoy_count, clean_count, clean_uses_swear_when_off, slur, swear, safe_pool
):
    """MW5 property: replacement must come strictly from C_clean = {c : f(c, mu, K) == c}."""
    active_bad = swear if mu else slur
    if best_kind == "mostly_slur":
        best_text = f"{slur} {slur} {slur}"
    elif best_kind == "mostly_swear":
        best_text = f"{swear} {swear} {swear}"
    else:
        best_text = f"{safe_pool[0]} {safe_pool[1]} {active_bad} {' '.join(safe_pool[2:6])}"

    best = {"id": "best", "text": best_text, "rank": 1000}

    # Higher-ranked decoys: each has ONE masked word under mu among many clean words
    # (so NOT mostly masked, yet NOT in C_clean!).
    decoys = [
        {
            "id": f"decoy_{i}",
            "text": f"{safe_pool[0]} {active_bad} {' '.join(safe_pool[1:6])} {i}",
            "rank": 900 - i * 10,
        }
        for i in range(decoy_count)
    ]

    # Lower-ranked fully clean candidates under mu (when mu=False, strong swears are clean!).
    cleans = []
    if has_clean:
        for i in range(clean_count):
            extra = swear if (not mu and clean_uses_swear_when_off) else safe_pool[0]
            cleans.append({
                "id": f"clean_{i}",
                "text": f"{extra} {' '.join(safe_pool[1:5])} {i}",
                "rank": 100 + i * 17,
            })

    candidates = [best, *decoys, *cleans]
    chosen = mild_words.pick_clean_variant(
        candidates,
        text_of=lambda c: c["text"],
        best=best,
        rank=lambda c: c["rank"],
        mask_swears=mu,
    )

    c_clean = [c for c in candidates if mild_words.mask_text(c["text"], mask_swears=mu) == c["text"]]
    # Every decoy MUST be outside C_clean.
    for d in decoys:
        assert d not in c_clean

    if mild_words.mostly_masked(best["text"], mask_swears=mu) and c_clean:
        expected = max(c_clean, key=lambda c: c["rank"])
        assert chosen == expected
        assert mild_words.mask_text(chosen["text"], mask_swears=mu) == chosen["text"]
        assert chosen not in decoys
    else:
        assert chosen == best


@seed(SEED)
@PROP
@given(
    mu=st.booleans(),
    swear_pos=st.integers(min_value=0, max_value=2),
    include_slur=st.booleans(),
    swear_line=st.sampled_from([
        "Kai fucking shit bitch",
        "Kai yells fucking bullshit now",
        "Kai said shit after winning",
    ]),
    slur_line=st.sampled_from([
        "Kai nigga faggot",
        "Kai yells nigga loudly after winning",
    ]),
)
def test_property_mw1_mw5_engine_hook_wording_choice_respects_mask_swears(
    mu, swear_pos, include_slur, swear_line, slur_line
):
    """Rule 2 property: AutoclipStage._hook_texts keeps strong-swear wordings in their own order when mask_swears=False, while always masking slurs."""
    clean_lines = [
        "Kai reacts right after winning the buzzer",
        "Kai wins overtime right at the final buzzer",
    ]
    lines = list(clean_lines)
    lines.insert(swear_pos, swear_line)
    if include_slur:
        lines.append(slur_line)

    keys = ["curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt"][: len(lines)]
    variants = dict(zip(keys, lines))

    chosen = ac_stage.AutoclipStage._hook_texts({"hook_variants": variants}, AutoclipOptions(mask_swears=mu))
    assert chosen

    if not mu and not include_slur:
        # With masking off and no slurs, strong-swear wording is a normal wording kept with the others in its own order.
        assert list(chosen.keys()) == keys
        assert chosen == variants
    elif not mu and include_slur:
        # Slurs are masked even when mask_swears=False, while strong-swear wordings remain unmasked in order.
        for txt in chosen.values():
            assert "nigga" not in txt.lower() and "faggot" not in txt.lower()
        swear_key = keys[swear_pos]
        assert swear_key in chosen and chosen[swear_key] == swear_line
    else:
        # With masking on, no raw strong swear or slur survives, and mostly-masked first wording gives way to C_clean.
        for txt in chosen.values():
            assert "fucking" not in txt.lower()
            assert "shit" not in txt.lower()
            assert "bitch" not in txt.lower()
            assert "nigga" not in txt.lower()
            assert "faggot" not in txt.lower()
        first_orig = lines[0]
        if mild_words.mostly_masked(first_orig, mask_swears=True):
            first_out = next(iter(chosen.values()))
            assert mild_words.mask_text(first_out, mask_swears=True) == first_out


# ---------------------------------------------------------------------------
# MW6: Last-step masking of generated text; owner-typed and exact text verbatim
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    swear=st.sampled_from(["fuck", "shit", "bitch"]),
    slur=st.sampled_from(["nigga", "faggot"]),
    safe=st.lists(st.sampled_from(["Watch", "this", "wild", "stream", "moment"]), min_size=2, max_size=4),
    mu=st.booleans(),
)
def test_property_mw6_generated_masked_and_owner_or_exact_verbatim(swear, slur, safe, mu):
    exact_phrase = f"Brand {swear.capitalize()} Drop"
    speech_tokens = [*safe, slur, swear]
    words = [ass_mod.Word(tok, round(i * 0.3, 2), round(i * 0.3 + 0.25, 2)) for i, tok in enumerate(speech_tokens)]
    owner_hl = tl.Headline(text=f"Owner {swear} {slur} edit", enabled=True, start=0.0, end=2.0)

    # Owner-typed headline (mask_headline=False) stays verbatim while generated captions are masked.
    ass_doc = ass_mod.build_ass(
        words,
        [],
        preset_name="classic",
        headline=owner_hl,
        clip_duration=2.5,
        mask=True,
        mask_swears=mu,
        mask_headline=False,
        keep_exact=(exact_phrase,),
    )
    lines = _dialogue_lines(ass_doc)
    plain = " ".join(_dialogue_plain_text(l) for l in lines)
    assert owner_hl.text in plain

    # Generated card with exact campaign line keeps exact_phrase verbatim while masking outside text.
    card_lines, _ = cards.card_dialogue(
        f"{exact_phrase} with {slur} {swear}",
        "editorial_card",
        0.0,
        3.0,
        mask=True,
        mask_swears=mu,
        keep_exact=(exact_phrase,),
    )
    card_plain = " ".join(_dialogue_plain_text(l) for l in card_lines)
    assert exact_phrase in card_plain
    rest = card_plain.replace(exact_phrase, "")
    assert slur not in rest.lower()
    if mu:
        assert swear not in rest.lower()
    else:
        assert swear in rest.lower()


# ---------------------------------------------------------------------------
# MW7: Engine and bot word lists and masking outputs agree
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    words_in=st.lists(
        st.one_of(
            SAFE_WORD_ST,
            SLUR_ST,
            SWEAR_ST,
            st.sampled_from(["fuuuck", "sh1t", "b1tch", "n1gga", "Dick Cheney", "Van Dyke", "@fucktv", "https://shit.test"]),
        ),
        min_size=1,
        max_size=6,
    ),
    mu=st.booleans(),
    keep_first=st.booleans(),
)
def test_property_mw7_engine_and_bot_agree(words_in, mu, keep_first):
    bot_mw = _load_bot_mild_words()
    assert mild_words.WORD_LISTS == bot_mw.WORD_LISTS
    text = " ".join(words_in)
    keep = (words_in[0],) if keep_first else ()
    assert mild_words.mask_text(text, mask_swears=mu, keep_exact=keep) == bot_mw.mask_text(
        text, mask_swears=mu, keep_exact=keep
    )
    assert mild_words.has_masked_word(text, mask_swears=mu, keep_exact=keep) == bot_mw.has_masked_word(
        text, mask_swears=mu, keep_exact=keep
    )
    assert mild_words.mostly_masked(text, mask_swears=mu, keep_exact=keep) == bot_mw.mostly_masked(
        text, mask_swears=mu, keep_exact=keep
    )


# ---------------------------------------------------------------------------
# MW8: Bundled fonts contain '*' and masked headlines/hooks/captions fit bounds
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    safe=st.lists(st.sampled_from(["Wild", "crowd", "buzzer", "finish", "stream", "game", "moment"]), min_size=2, max_size=6),
    bad=st.lists(st.sampled_from(["fucking", "shit", "niggas", "bitch"]), min_size=1, max_size=2),
    preset_name=st.sampled_from(sorted(ass_mod.PRESETS.keys())),
)
def test_property_mw8_bundled_fonts_and_line_fit(safe, bad, preset_name):
    for fname in BUNDLED_FONTS:
        assert _BUNDLED_HAS_ASTERISK[fname], f"{fname} missing U+002A"

    raw_text = " ".join([*safe[:2], *bad, *safe[2:]])
    masked = mild_words.mask_text(raw_text, mask_swears=True)

    lines, size = ass_mod.layout_headline(masked)
    assert lines
    assert ass_mod.HEADLINE_MIN_SIZE <= size <= ass_mod.HEADLINE_BASE_SIZE

    hook_lay = cards.hook_layout(masked)
    assert hook_lay["size"] >= cards.HOOK_SMALLEST
    assert hook_lay["w"] <= cards.HOOK_MAX_W + 1e-6

    hook_lines = cards.hook_dialogue(raw_text, "curiosity_gap", 0.0, 2.5, mask=True, mask_swears=True)
    hook_plain = " ".join(_dialogue_plain_text(l) for l in hook_lines)
    for b in bad:
        assert b not in hook_plain.lower()
    assert "*" in hook_plain

    # Speech captions chunking respects MAX_W after masking.
    look = speech_captions.look_of(preset_name, pinned=True)
    word_dicts = [
        {"text": tok, "start": round(i * 0.25, 2), "end": round(i * 0.25 + 0.2, 2), "speaker": 0}
        for i, tok in enumerate(raw_text.split(" "))
    ]
    caps = speech_captions.chunk(word_dicts, look=look, total=3.0, mask=True, mask_swears=True)
    assert caps
    for cap in caps:
        assert cap.half_w * 2 <= speech_captions.MAX_W + 2.0
