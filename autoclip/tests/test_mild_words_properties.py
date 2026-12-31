"""Hypothesis property tests for mild-word masking rules MW1 to MW7 (bot).

Each applicable rule MW1..MW7 has a dedicated fixed-seed property test named with its id.
"""

from __future__ import annotations

import re

from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import clip as clip_mod, mild_words, post as post_mod
from conftest import make_campaign
from test_mild_words_examples import ALL_PLATFORMS, _hashtags, _load_engine_mild_words

SEED = 20261228

PROP = settings(
    max_examples=40,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)

SAFE_WORDS = [
    "stream", "clip", "buzzer", "crowd", "moment", "game", "camera", "studio",
    "damn", "hell", "crap", "Scunthorpe", "class", "assassin", "snigger", "niggle",
    "cocktail", "Essex", "raccoon", "shiitake", "Nigeria", "Niger",
]

NAME_SAFE_PHRASES = [
    "Dick Cheney",
    "Moby Dick",
    "Uncle Dick",
    "Dick Van Dyke",
    "magna cum laude",
]

SINGLE_SLURS = sorted(w for w in mild_words.SLURS if w.isalpha() and len(w) >= 3 and w not in {"dyke"})
SINGLE_SWEARS = sorted(
    w for w in mild_words.STRONG_SWEARS if w.isalpha() and len(w) >= 3 and w not in {"dick", "cum"}
)
SPLITTABLE_TARGETS = ["fuck", "fucking", "shit", "bitch", "nigga", "faggot", "bullshit"]

SAFE_WORD_ST = st.sampled_from(SAFE_WORDS)
SLUR_ST = st.sampled_from(SINGLE_SLURS)
SWEAR_ST = st.sampled_from(SINGLE_SWEARS)
CASE_MODE_ST = st.sampled_from(["lower", "upper", "title"])
OUTER_PUNCT_ST = st.sampled_from(["", "!", "?", ".", ","])
LEAD_PUNCT_ST = st.sampled_from(["", "(", '"'])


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
    case_mode=CASE_MODE_ST,
)
def test_property_mw1_slurs_always_masked_swears_gated(prefix, slur, mid, swear, case_mode):
    slur_tok = _apply_case(slur, case_mode)
    swear_tok = _apply_case(swear, case_mode)
    text = " ".join([*prefix, slur_tok, *mid, swear_tok])

    out_on = mild_words.mask_text(text, mask_swears=True).split(" ")
    out_off = mild_words.mask_text(text, mask_swears=False).split(" ")

    slur_i = len(prefix)
    swear_i = len(prefix) + 1 + len(mid)

    assert out_on[slur_i] != slur_tok and "*" in out_on[slur_i]
    assert out_off[slur_i] != slur_tok and "*" in out_off[slur_i]
    assert out_on[swear_i] != swear_tok and "*" in out_on[swear_i]
    assert out_off[swear_i] == swear_tok


# ---------------------------------------------------------------------------
# MW2: Mask shape, word timings, and idempotence
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    target=st.one_of(SLUR_ST, SWEAR_ST),
    case_mode=CASE_MODE_ST,
    lead=LEAD_PUNCT_ST,
    trail=OUTER_PUNCT_ST,
    stretch_idx=st.integers(min_value=0, max_value=10),
    stretch_extra=st.integers(min_value=0, max_value=3),
    durations=st.lists(st.floats(min_value=0.05, max_value=0.8, allow_nan=False, allow_infinity=False), min_size=3, max_size=5),
    mu=st.booleans(),
)
def test_property_mw2_mask_shape_timing_and_idempotence(
    target, case_mode, lead, trail, stretch_idx, stretch_extra, durations, mu
):
    stretched = _apply_case(_stretch(target, stretch_idx, stretch_extra), case_mode)
    raw_tok = f"{lead}{stretched}{trail}"
    masked = mild_words.mask_text(raw_tok, mask_swears=mu)

    assert len(masked) == len(raw_tok)
    if lead:
        assert masked.startswith(lead)
    if trail:
        assert masked.endswith(trail)
    core_out = masked[len(lead) : len(masked) - len(trail) if trail else len(masked)]
    assert core_out[0] == stretched[0]
    if mu or target in mild_words.SLURS:
        assert "*" in core_out and masked != raw_tok
    assert mild_words.mask_text(masked, mask_swears=mu) == masked

    t = 0.0
    words = []
    for i, dur in enumerate(durations):
        txt = raw_tok if i == 1 else SAFE_WORDS[i % len(SAFE_WORDS)]
        words.append({"word": txt, "start": round(t, 4), "end": round(t + dur, 4)})
        t += dur + 0.05

    out = mild_words.mask_words(words, mask_swears=mu)
    assert len(out) == len(words)
    for orig, m in zip(words, out):
        assert m["start"] == orig["start"]
        assert m["end"] == orig["end"]
        assert len(m["word"]) == len(orig["word"])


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
        [{"word": swear_tag, "start": 0.0, "end": 0.3}, {"word": slur_tag, "start": 0.3, "end": 0.6}],
        mask_swears=mu,
    )

    # Slur hashtag is ALWAYS masked regardless of mu.
    assert out_slur.startswith("#") and "*" in out_slur and slur not in out_slur.lower()
    assert slur not in out_line.lower()
    assert mild_words.has_masked_word(slur_tag, mask_swears=mu) is True
    assert out_words[1]["word"] == out_slur

    if not mu:
        # Strong-swear hashtag stays untouched in every form when mask_swears=False.
        assert out_swear == swear_tag
        assert swear_tag in out_line
        assert mild_words.has_masked_word(swear_tag, mask_swears=False) is False
        assert out_words[0]["word"] == swear_tag
    else:
        # With masking on, strong-swear hashtag is masked in every form.
        assert out_swear.startswith("#") and "*" in out_swear and swear not in out_swear.lower()
        assert swear not in out_line.lower()
        assert mild_words.has_masked_word(swear_tag, mask_swears=True) is True
        assert out_words[0]["word"] == out_swear


# ---------------------------------------------------------------------------
# MW3: Zero false positives on safe words, names, and protected spans
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    safe_seq=st.lists(SAFE_WORD_ST, min_size=1, max_size=4),
    name_phrase=st.sampled_from(NAME_SAFE_PHRASES),
    bad_inside=st.one_of(SLUR_ST, SWEAR_ST),
    mu=st.booleans(),
)
def test_property_mw3_safe_words_and_protected_spans_untouched(safe_seq, name_phrase, bad_inside, mu):
    ass_tag = r"{\an8" + bad_inside + "}"
    html_tag = f"<a data-id='{bad_inside}'>"
    url = f"https://{bad_inside}.example.com/{bad_inside}"
    email = f"{bad_inside}@example.org"
    handle = f"@{bad_inside}show"
    exact_tag = f"#{bad_inside.capitalize()}Campaign"

    text = f"{ass_tag} {' '.join(safe_seq)} {name_phrase} {url} {email} {handle} {html_tag}\\N {exact_tag}\\h"
    got = mild_words.mask_text(text, mask_swears=mu, keep_exact=(exact_tag.lower(),))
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
        {"word": tok, "start": round(i * 0.2, 3), "end": round(i * 0.2 + 0.15, 3)}
        for i, tok in enumerate(tokens)
    ]
    masked_words = mild_words.mask_words(words, mask_swears=mu, keep_exact=(phrase_str,))
    assert len(masked_words) == len(words)
    for orig, got in zip(words, masked_words):
        assert (got["start"], got["end"]) == (orig["start"], orig["end"])

    for idx, expected_tok in phrase_positions:
        assert masked_words[idx]["word"] == expected_tok

    for idx, bw in bad_positions:
        if mu or bw in mild_words.SLURS:
            assert masked_words[idx]["word"] != bw and "*" in masked_words[idx]["word"]
        else:
            assert masked_words[idx]["word"] == bw

    # mask_text agrees with mask_words on the joined caption text.
    joined = " ".join(tokens)
    assert mild_words.mask_text(joined, mask_swears=mu, keep_exact=(phrase_str,)) == " ".join(
        w["word"] for w in masked_words
    )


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
def test_property_mw3_keep_exact_overlaps_in_mask_words(
    reverse_order, repeats, outside_words, case_mode, mu
):
    """keep_exact (3) property: nested, partial, touching, repeated phrases split across caption words."""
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
        {"word": tok, "start": round(i * 0.2, 3), "end": round(i * 0.2 + 0.15, 3)}
        for i, tok in enumerate(tokens)
    ]
    masked = mild_words.mask_words(words, mask_swears=mu, keep_exact=keep_exact)
    assert len(masked) == len(words)
    for orig, got in zip(words, masked):
        assert (got["start"], got["end"]) == (orig["start"], orig["end"])

    for idx in protected_idxs:
        assert masked[idx]["word"] == words[idx]["word"]
    for idx, ow in outside_indices:
        if mu or ow in mild_words.SLURS:
            assert masked[idx]["word"] != ow and "*" in masked[idx]["word"]
        else:
            assert masked[idx]["word"] == ow


# ---------------------------------------------------------------------------
# MW4: Split words across adjacent tokens and hyphen line breaks
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    target=st.sampled_from(SPLITTABLE_TARGETS),
    split_seed=st.integers(min_value=0, max_value=20),
    gap=st.floats(min_value=0.0, max_value=0.34, allow_nan=False, allow_infinity=False),
    sep=st.sampled_from([r"\N", "\n"]),
)
def test_property_mw4_split_words_across_tokens_and_line_breaks(target, split_seed, gap, sep):
    k = 1 + (split_seed % (len(target) - 1))
    left, right = target[:k], target[k:]
    expected_full = mild_words.mask_text(target, mask_swears=True)
    assert "*" in expected_full

    w1 = {"word": f"{left}-", "start": 0.5, "end": 0.75}
    w2 = {"word": right, "start": round(0.75 + gap, 4), "end": round(1.0 + gap, 4)}
    out = mild_words.mask_words([w1, w2], mask_swears=True)
    assert out[0]["word"] == f"{expected_full[:k]}-"
    assert out[1]["word"] == expected_full[k:]
    assert (out[0]["start"], out[0]["end"]) == (w1["start"], w1["end"])
    assert (out[1]["start"], out[1]["end"]) == (w2["start"], w2["end"])

    assert mild_words.mask_text(f"{left}-{sep}{right}", mask_swears=True) == f"{expected_full[:k]}-{sep}{expected_full[k:]}"


# ---------------------------------------------------------------------------
# MW5: Mostly-masked threshold and clean variant selection
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    bad_words=st.lists(st.sampled_from(["fuck", "shit", "bitch", "nigga"]), min_size=1, max_size=3),
    safe_words=st.lists(st.sampled_from(["stream", "clip", "buzzer", "crowd", "moment", "game"]), min_size=0, max_size=4),
    clean_ranks=st.lists(st.integers(min_value=1, max_value=100), min_size=1, max_size=4, unique=True),
)
def test_property_mw5_mostly_masked_and_pick_clean_variant(bad_words, safe_words, clean_ranks):
    tokens = bad_words + safe_words
    text = " ".join(tokens)
    masked_tokens = mild_words.mask_text(text, mask_swears=True).split(" ")
    changed = sum(1 for a, b in zip(tokens, masked_tokens) if a != b)
    assert changed >= len(bad_words)
    stars = sum(max(0, b.count("*") - a.count("*")) for a, b in zip(tokens, masked_tokens))
    expected_mostly = (changed / len(tokens) >= 0.5) or (stars / sum(len(a) for a in tokens) >= 0.4)
    assert mild_words.mostly_masked(text, mask_swears=True) is expected_mostly

    top = {"text": text, "rank": 999}
    cleans = [{"text": f"Clean variant {i} on stream", "rank": r} for i, r in enumerate(clean_ranks)]
    chosen = mild_words.pick_clean_variant(
        [top, *cleans], text_of=lambda c: c["text"], best=top, rank=lambda c: c["rank"], mask_swears=True
    )
    if expected_mostly:
        assert chosen == max(cleans, key=lambda c: c["rank"])
    else:
        assert chosen == top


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


# ---------------------------------------------------------------------------
# MW6: Bot generated text masked, profane non-required tags dropped,
#      required tags/mentions and owner exact captions verbatim
# ---------------------------------------------------------------------------

@seed(SEED)
@PROP
@given(
    platform=st.sampled_from(ALL_PLATFORMS),
    swear=st.sampled_from(["fucking", "shit", "bitch"]),
    slur=st.sampled_from(["nigga", "faggot"]),
    safe=st.lists(st.sampled_from(["Wild", "finish", "crowd", "moment", "game"]), min_size=2, max_size=4),
)
def test_property_mw6_generated_masked_required_and_exact_verbatim(platform, swear, slur, safe):
    req_tag = f"#Keep{swear.capitalize()}Tag"
    req_mention = f"@{swear}tv"
    bad_topic_tag = f"#{swear}"
    good_topic_tag = "#highlights"

    camp = make_campaign(
        id="mw6-prop",
        platforms=[platform],
        required_tags=["#Ad", req_tag],
        required_mentions=[req_mention],
        brief_text="Use relevant hashtags.",
    )
    hook = f"{' '.join(safe)} {slur} {swear}"

    # 1. clip.build_caption
    built = clip_mod.build_caption(camp, hook, [bad_topic_tag, good_topic_tag], platform, "gaming")
    assert bad_topic_tag.casefold() not in [t.casefold() for t in built["hashtags"]]
    assert req_tag.casefold() in [t.casefold() for t in built["hashtags"]]
    assert slur not in built["title"].lower()
    assert swear not in built["title"].lower()

    # 2. post.paid_text for generated clip
    cap_out, title_out = post_mod.paid_text(
        platform, built["caption"], built["hashtags"], None, camp
    )
    assert req_tag.casefold() in cap_out.casefold()
    assert req_mention.casefold() in cap_out.casefold()
    assert bad_topic_tag.casefold() not in _hashtags(cap_out)
    scrubbed = re.sub(re.escape(req_tag), "", cap_out, flags=re.IGNORECASE)
    scrubbed = re.sub(re.escape(req_mention), "", scrubbed, flags=re.IGNORECASE)
    assert slur not in scrubbed.lower()
    assert swear not in scrubbed.lower()
    if title_out:
        assert slur not in title_out.lower()
        assert swear not in title_out.lower()

    # 3. post.paid_text with owner-typed exact tuple MUST stay 100% verbatim!
    owner_cap = f"#Ad Owner exact {slur} {swear} line {req_mention} {req_tag}"
    owner_title = f"Owner exact {slur} {swear} title"
    exact_cap, exact_title = post_mod.paid_text(
        platform, "ignored", [], (owner_cap, owner_title), camp
    )
    assert exact_cap == owner_cap
    assert exact_title == owner_title


# ---------------------------------------------------------------------------
# MW7: Bot and engine word lists and masking outputs agree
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
def test_property_mw7_bot_and_engine_agree(words_in, mu, keep_first):
    eng_mw = _load_engine_mild_words()
    assert mild_words.WORD_LISTS == eng_mw.WORD_LISTS
    text = " ".join(words_in)
    keep = (words_in[0],) if keep_first else ()
    assert mild_words.mask_text(text, mask_swears=mu, keep_exact=keep) == eng_mw.mask_text(
        text, mask_swears=mu, keep_exact=keep
    )
    assert mild_words.has_masked_word(text, mask_swears=mu, keep_exact=keep) == eng_mw.has_masked_word(
        text, mask_swears=mu, keep_exact=keep
    )
    assert mild_words.mostly_masked(text, mask_swears=mu, keep_exact=keep) == eng_mw.mostly_masked(
        text, mask_swears=mu, keep_exact=keep
    )
