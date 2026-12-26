"""Hypothesis properties for the title and first-line rules TL1, TL2, TL3 and TL7 (ROUND-SPEC.md).

Written from the spec and the public contract only. Derandomized, modest example counts. Where the
input space is small the check is exhaustive instead of sampled (TL1 head times dangling word, TL2
every head, tail slice and separator).

Inputs are built from word lists that include the DANGLING words and punctuation, because those are
the words the rules are about.
"""
from __future__ import annotations

import importlib
import itertools
import re

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

SPEC_DANGLING = [
    "and", "or", "but", "nor", "because", "that", "which", "who", "whose", "when", "while", "if", "so",
    "as", "than", "the", "a", "an", "to", "of", "with", "for", "in", "on", "at", "by", "from", "into",
    "about", "is", "are", "was", "were", "be", "his", "her", "their", "its", "my", "your", "our",
]
DANGLING_SET = frozenset(SPEC_DANGLING)
CUT_SET = frozenset("could would should might must may will can shall then also just very really not has have had "
                    "does did do am been being says said".split())

PROP = settings(derandomize=True, max_examples=120, deadline=None, suppress_health_check=list(HealthCheck))


def lines():
    return importlib.import_module("autoclip.post.lines")


def collapse(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def norm(tok: str) -> str:
    # A1: sentence marks are stripped as well as , ; : - ' "
    return tok.lower().strip(",;:-'\".!?")


def has_alnum(s: str) -> bool:
    return re.search(r"[A-Za-z0-9]", s) is not None


# ------------------------------------------------------------------ strategies
PLAIN = ["storm", "bass", "drop", "Tyr", "Gameplay", "hard", "pink", "Nova", "Wolf", "left", "home", "go",
         "it", "did", "not", "have", "this", "123", "riff", "Mean", "Girls"]
DANGLE = st.sampled_from(SPEC_DANGLING).flatmap(
    lambda w: st.sampled_from([w, w.capitalize(), w.upper()]))
SUFFIX = st.sampled_from(["", "", "", ",", ";", ":", "-", ".", "!", "?", "'", '"'])
ALONE = st.sampled_from(["-", ",", ";", ":", "'", '"', ".", "|", "!", "?"])
WORD = st.one_of(st.sampled_from(PLAIN), DANGLE)
TOKEN = st.one_of(st.tuples(WORD, SUFFIX).map(lambda t: t[0] + t[1]), ALONE)
GAP = st.sampled_from([" ", " ", "  ", "\t", "\n", " \n "])


@st.composite
def messy_text(draw, min_tokens=1, max_tokens=14):
    toks = draw(st.lists(TOKEN, min_size=min_tokens, max_size=max_tokens))
    out = draw(st.sampled_from(["", " ", "\n"]))
    for i, t in enumerate(toks):
        out += t
        if i < len(toks) - 1:
            out += draw(GAP)
    return out + draw(st.sampled_from(["", " ", "  \n"]))


# ======================================================================== TL1
@PROP
@given(messy_text())
def test_TL1_complete_line_is_idempotent(text):
    once = lines().complete_line(text)
    assert lines().complete_line(once) == once


@PROP
@given(messy_text())
def test_TL1_complete_line_returns_a_prefix_of_the_collapsed_input(text):
    out = lines().complete_line(text)
    assert collapse(text).startswith(out)


@PROP
@given(messy_text())
def test_TL1_complete_line_never_ends_in_a_dangling_or_wordless_token_when_a_solid_word_exists(text):
    # A4: unless no token has a non-dangling word, the last token is neither dangling nor without a letter or digit
    solid = [t for t in text.split() if has_alnum(t) and norm(t) not in DANGLING_SET]
    out = lines().complete_line(text)
    if solid:
        last = out.split()[-1]
        assert has_alnum(last) and norm(last) not in DANGLING_SET, (text, out)


@PROP
@given(st.lists(st.one_of(DANGLE, st.sampled_from(["-", ",", ";", ":"])), min_size=1, max_size=8)
       .filter(lambda toks: any(has_alnum(t) for t in toks)), st.sampled_from([" ", "  ", "\n"]))
def test_TL1_a_text_of_only_dangling_words_comes_back_whole(tokens, gap):
    text = gap.join(tokens)
    assert lines().complete_line(text) == collapse(text)


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=8), st.lists(DANGLE, min_size=1, max_size=4),
       st.sampled_from(["", ",", ";", " -", ":"]))
def test_TL1_dangling_words_after_a_solid_head_are_all_removed(head, tail, end):
    head_text = " ".join(head)
    text = head_text + " " + " ".join(tail) + end
    assert lines().complete_line(text) == head_text


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=8), st.sampled_from([".", "!", "?"]))
def test_TL1_a_complete_sentence_with_closing_punctuation_is_untouched(words, mark):
    text = " ".join(words) + mark
    assert lines().complete_line(text) == text


# exhaustive: every short head times every dangling word, one and two deep, in three cases
HEAD_GRID = ["He left", "Go", "Nova Wolf did it", "It was 2024", "Why does it matter?"]


def test_TL1_exhaustive_head_by_dangling_word_grid():
    cl = lines().complete_line
    for head in HEAD_GRID:
        base = head.rstrip("?")
        for w in SPEC_DANGLING:
            for v in (w, w.capitalize(), w.upper()):
                assert cl(f"{base} {v}") == base, (head, v)
                for mark in (".", "!", "?", ",", ".."):
                    assert cl(f"{base} {v}{mark}") == base, (head, v, mark)
    for w1, w2 in itertools.product(SPEC_DANGLING, repeat=2):
        assert cl(f"He left {w1} {w2}") == "He left", (w1, w2)


# ======================================================================== TL2
HEAD_VOCAB = ["go", "drop", "storm", "bass", "hard", "pink", "wolf"]       # no letter z
FOREIGN = ["zzq", "zzy", "zzx", "zzw", "zzv", "zzu", "zzt"]                # every word has z
SEPS = [". ", "! ", "? ", " | ", " - "]
MARK = {". ": ".", "! ": "!", "? ": "?", " | ": "", " - ": ""}


def casefold_variants(words):
    return st.sampled_from([" ".join(words), " ".join(words).upper(), " ".join(words).capitalize()])


@st.composite
def head_tail(draw):
    head = draw(st.lists(st.sampled_from(HEAD_VOCAB), min_size=2, max_size=10))
    sep = draw(st.sampled_from(SEPS))
    return head, sep


@PROP
@given(head_tail(), st.data())
def test_TL2_a_repeated_tail_of_one_to_six_words_is_dropped_and_the_head_keeps_its_mark(ht, data):
    head, sep = ht
    n = data.draw(st.integers(1, min(6, len(head))))
    start = data.draw(st.integers(0, len(head) - n))
    tail = data.draw(casefold_variants(head[start:start + n]))
    text = " ".join(head) + sep + tail
    assert lines().drop_repeat(text) == " ".join(head) + MARK[sep]


@PROP
@given(head_tail(), st.integers(1, 6), st.data())
def test_TL2_a_tail_that_is_not_in_the_head_changes_nothing(ht, n, data):
    head, sep = ht
    tail = " ".join(data.draw(st.lists(st.sampled_from(FOREIGN), min_size=n, max_size=n)))
    text = " ".join(head) + sep + tail
    assert lines().drop_repeat(text) == text


@PROP
@given(st.lists(st.sampled_from(HEAD_VOCAB), min_size=7, max_size=14), st.sampled_from(SEPS), st.data())
def test_TL2_a_tail_of_more_than_six_words_changes_nothing_even_when_it_repeats_the_head(head, sep, data):
    n = data.draw(st.integers(7, len(head)))
    start = data.draw(st.integers(0, len(head) - n))
    text = " ".join(head) + sep + " ".join(head[start:start + n])
    assert lines().drop_repeat(text) == text


@PROP
@given(head_tail(), st.data())
def test_TL2_drop_repeat_is_idempotent_on_one_separator_texts(ht, data):
    head, sep = ht
    n = data.draw(st.integers(1, 6))
    if data.draw(st.booleans()):
        n = min(n, len(head))
        start = data.draw(st.integers(0, len(head) - n))
        tail = " ".join(head[start:start + n])
    else:
        tail = " ".join(data.draw(st.lists(st.sampled_from(FOREIGN), min_size=n, max_size=n)))
    text = " ".join(head) + sep + tail
    once = lines().drop_repeat(text)
    assert lines().drop_repeat(once) == once


@PROP
@given(messy_text(min_tokens=1, max_tokens=16))
def test_TL2_drop_repeat_is_idempotent_on_arbitrary_text(text):
    # A2: drop_repeat applies its rule until the text stops changing
    once = lines().drop_repeat(text)
    assert lines().drop_repeat(once) == once


@PROP
@given(st.lists(st.sampled_from(["Go", "Stop", "Hit", "go", "STOP"]), min_size=2, max_size=8),
       st.lists(st.sampled_from([". ", "! ", "? ", " | ", " - "]), min_size=8, max_size=8))
def test_TL2_drop_repeat_is_idempotent_on_texts_that_repeat_whole_sentences(words, seps):
    text = "".join(w + seps[i] for i, w in enumerate(words[:-1])) + words[-1]
    once = lines().drop_repeat(text)
    assert lines().drop_repeat(once) == once


@PROP
@given(head_tail(), st.sampled_from(["!!", "...", "?!", "-", "--", "(", "%"]))
def test_TL2_a_tail_without_a_letter_or_digit_is_never_dropped(ht, tail):
    head, sep = ht
    text = " ".join(head) + sep + tail
    assert lines().drop_repeat(text) == text


@PROP
@given(messy_text(min_tokens=1, max_tokens=14))
def test_TL2_the_result_is_always_a_prefix_of_the_collapsed_input(text):
    assert collapse(text).startswith(lines().drop_repeat(text))


@PROP
@given(messy_text(min_tokens=1, max_tokens=14))
def test_TL2_a_text_with_no_separator_is_returned_collapsed(text):
    flat = collapse(text)
    if not any(s in flat for s in SEPS):
        assert lines().drop_repeat(text) == flat


def test_TL2_exhaustive_every_head_tail_slice_and_separator():
    dr = lines().drop_repeat
    vocab = ["go", "drop", "storm"]
    for head in itertools.product(vocab, repeat=3):
        for i in range(3):
            for j in range(i + 1, 4):
                tail = " ".join(head[i:j])
                for sep in SEPS:
                    text = " ".join(head) + sep + tail
                    assert dr(text) == " ".join(head) + MARK[sep], text


def test_TL2_exhaustive_a_foreign_tail_is_never_dropped():
    dr = lines().drop_repeat
    for head in itertools.product(["go", "drop", "storm"], repeat=3):
        for tail in FOREIGN[:3]:
            for sep in SEPS:
                text = " ".join(head) + sep + tail
                assert dr(text) == text


def test_TL2_exhaustive_whole_word_contiguous_match_decides_the_drop():
    dr = lines().drop_repeat
    vocab = ["go", "going", "home"]
    for head in itertools.product(vocab, repeat=3):
        for n in (1, 2, 3):
            for tail in itertools.product(vocab, repeat=n):
                contiguous = any(list(head[i:i + n]) == list(tail) for i in range(0, 3 - n + 1))
                for sep in SEPS:
                    text = " ".join(head) + sep + " ".join(tail)
                    want = " ".join(head) + MARK[sep] if contiguous else text
                    assert dr(text) == want, text


# ======================================================================== TL3
@st.composite
def one_separator_text(draw):
    """A head, optionally one separator and a tail, optionally ending in dangling words, where the tail
    is either a repeat of the head or foreign. At most one separator occurs."""
    head = draw(st.lists(st.sampled_from(HEAD_VOCAB), min_size=2, max_size=9))
    text = " ".join(head)
    if draw(st.booleans()):
        sep = draw(st.sampled_from(SEPS))
        n = draw(st.integers(1, min(6, len(head))))
        if draw(st.booleans()):
            start = draw(st.integers(0, len(head) - n))
            tail = " ".join(head[start:start + n])
        else:
            tail = " ".join(draw(st.lists(st.sampled_from(FOREIGN), min_size=n, max_size=n)))
        text += sep + tail
    return text


@PROP
@given(one_separator_text())
def test_TL3_tidy_line_is_idempotent_on_one_separator_texts(text):
    once = lines().tidy_line(text)
    assert lines().tidy_line(once) == once


@PROP
@given(messy_text())
def test_TL3_tidy_line_is_never_empty_when_the_text_has_a_letter_or_digit(text):
    if has_alnum(text):
        assert lines().tidy_line(text).strip() != ""


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=8), st.lists(DANGLE, min_size=0, max_size=3))
def test_TL3_tidy_line_removes_dangling_endings_from_texts_without_a_separator(head, tail):
    text = " ".join(head + tail)
    out = lines().tidy_line(text)
    assert out == " ".join(head)


@PROP
@given(messy_text(min_tokens=1, max_tokens=16))
def test_TL3_tidy_line_is_idempotent_on_arbitrary_text(text):
    # A3: tidy_line is the fixed point of drop_repeat then complete_line
    once = lines().tidy_line(text)
    assert lines().tidy_line(once) == once


@PROP
@given(st.lists(st.sampled_from(HEAD_VOCAB), min_size=2, max_size=8), st.integers(1, 3),
       st.lists(DANGLE, min_size=1, max_size=2), st.sampled_from([". ", "! ", "? ", " | ", " - "]))
def test_TL3_a_dangling_word_hiding_a_repeat_is_removed_and_then_the_repeat_goes(head, n, dangling, sep):
    n = min(n, len(head))
    text = " ".join(head) + sep + " ".join(head[:n] + dangling)
    once = lines().tidy_line(text)
    assert once == " ".join(head) + MARK[sep]
    assert lines().tidy_line(once) == once


# ======================================================================== TL7
def yt(caption: str) -> str:
    return importlib.import_module("autoclip.post.captions").youtube_title(caption)


HASHTAGS = st.lists(st.sampled_from(["#music", "#newmusic", "#podcast", "#gaming", "#yt"]), min_size=0,
                    max_size=4).map(lambda t: " ".join(t))
LINE_TOKEN = st.one_of(st.tuples(WORD, SUFFIX).map(lambda t: t[0] + t[1]), st.sampled_from(["-", ",", "."]))


SAFE_TOKEN = st.tuples(WORD, st.sampled_from(["", "", "", ","])).map(lambda t: t[0] + t[1])


@st.composite
def caption_text(draw, max_tokens=40, safe=False):
    """A first line plus an optional hashtag line. safe=True keeps sentence marks and bare dashes out, so
    drop_repeat has no separator to find."""
    toks = draw(st.lists(SAFE_TOKEN if safe else LINE_TOKEN, min_size=1, max_size=max_tokens))
    first = " ".join(toks)
    tags = draw(HASHTAGS)
    return first + (("\n\n" + tags) if tags else "")


@PROP
@given(caption_text())
def test_TL7_a_title_is_never_longer_than_69_characters(caption):
    assert len(yt(caption)) <= 69


@PROP
@given(caption_text(max_tokens=70))
def test_TL7_a_long_caption_still_gives_a_title_of_at_most_69_characters(caption):
    assert len(yt(caption)) <= 69


@PROP
@given(caption_text(max_tokens=60))
def test_TL7_a_title_is_a_fixed_point_of_tidy_line(caption):
    out = yt(caption)
    assert lines().tidy_line(out) == out


@PROP
@given(caption_text(safe=True, max_tokens=60))
def test_TL7_a_title_is_a_fixed_point_of_tidy_line_without_sentence_marks(caption):
    out = yt(caption)
    assert lines().tidy_line(out) == out


@PROP
@given(caption_text(max_tokens=60))
def test_TL7_a_title_never_ends_in_a_dangling_or_wordless_token_when_the_line_has_a_solid_word(caption):
    first = caption.split("\n")[0]
    # only tokens that end well inside the cut count, so the cut cannot land before the solid word
    seen = first.split() if len(first) <= 58 else first[:58].split()[:-1]
    # a clause cut keeps at least 4 words, so only a solid word among the first 4 tokens is certain to survive it
    seen = seen[:4]
    # A9: a line longer than 69 characters is tidied with CUT_DANGLING as well, a shorter one with DANGLING alone
    bad = DANGLING_SET | CUT_SET if len(collapse(first)) > 69 else DANGLING_SET
    if any(has_alnum(t) and norm(t) not in bad for t in seen):
        out = yt(caption)
        last = out.split()[-1]
        assert has_alnum(last) and norm(last) not in bad, (caption, out)


@PROP
@given(caption_text())
def test_TL7_a_title_has_no_hashtags_or_angle_brackets(caption):
    out = yt(caption)
    assert not any(ch in out for ch in "#<>")


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=9), HASHTAGS)
def test_TL7_a_complete_short_first_line_without_a_repeat_comes_back_as_it_was(words, tags):
    first = " ".join(words)
    # PLAIN holds no dangling word and no punctuation, so the line is always complete with no separator;
    # texts of 70 characters or more are cut, so they are out of this property
    if len(first) >= 70:
        return
    caption = first + (("\n\n" + tags) if tags else "")
    assert yt(caption).rstrip(".").casefold() == first.casefold()


# ======================================================================== TL9 clause_cut and long titles (A8)
CLAUSE_PIECES = st.one_of(
    st.sampled_from(PLAIN + ["pink-ish", "3.5", "Mr."]),
    DANGLE,
    st.sampled_from(["storm,", "bass;", "drop:", "hard.", "go!", "home?", "-", "riff,"]),
)


@st.composite
def collapsed_text(draw, min_size=1, max_size=40):
    return " ".join(draw(st.lists(CLAUSE_PIECES, min_size=min_size, max_size=max_size)))


def cc(text, **kw):
    return lines().clause_cut(text, **kw)


LIMITS = st.sampled_from([20, 30, 45, 69, 80])
MINW = st.sampled_from([1, 2, 4, 5])


@PROP
@given(collapsed_text(), LIMITS, MINW)
def test_TL9_clause_cut_returns_a_prefix_of_its_input(text, limit, min_words):
    out = cc(text, limit=limit, min_words=min_words)
    assert text.startswith(out)


@PROP
@given(collapsed_text(), LIMITS, MINW)
def test_TL9_clause_cut_is_never_longer_than_the_limit(text, limit, min_words):
    assert len(cc(text, limit=limit, min_words=min_words)) <= limit


@PROP
@given(collapsed_text(), LIMITS, MINW)
def test_TL9_clause_cut_is_idempotent(text, limit, min_words):
    once = cc(text, limit=limit, min_words=min_words)
    assert cc(once, limit=limit, min_words=min_words) == once


@PROP
@given(collapsed_text(max_size=12), st.sampled_from([69, 80, 120]), MINW)
def test_TL9_clause_cut_is_the_identity_on_text_within_the_limit(text, limit, min_words):
    if len(text) <= limit:
        assert cc(text, limit=limit, min_words=min_words) == text


@PROP
@given(collapsed_text(min_size=14, max_size=40))
def test_TL9_clause_cut_is_never_empty_on_long_text(text):
    if len(text) > 69:
        assert cc(text) != ""


@PROP
@given(collapsed_text(), LIMITS)
def test_TL9_a_cut_back_to_a_boundary_keeps_at_least_min_words_or_is_the_word_cut(text, limit):
    out = cc(text, limit=limit, min_words=4)
    if len(text) > limit and len(out.split()) < 4:
        # fewer than 4 words can only come from the plain word-boundary prefix, which ends at a word boundary
        assert text[len(out):len(out) + 1] in ("", " ")


@PROP
@given(collapsed_text(min_size=10, max_size=40))
def test_TL9_the_word_cut_never_ends_inside_a_word(text):
    out = cc(text)
    # the output either ends where a word ends in the input, or just before a clause boundary mark
    rest = text[len(out):]
    assert rest == "" or rest[0] in " ,;:", (text, out)


@PROP
@given(caption_text(max_tokens=60))
def test_TL9_a_youtube_title_is_never_empty_when_the_line_has_a_letter_or_digit(caption):
    first = caption.split("\n")[0]
    if has_alnum(first):
        assert yt(caption).strip() != ""


@PROP
@given(caption_text(max_tokens=60))
def test_TL9_a_youtube_title_is_at_most_69_characters_and_its_own_tidy_line(caption):
    out = yt(caption)
    assert len(out) <= 69
    assert lines().tidy_line(out) == out


@PROP
@given(collapsed_text(min_size=14, max_size=40))
def test_TL9_a_long_clean_line_titles_as_the_tidied_clause_cut(text):
    # youtube_title uses clause_cut for lines over 69 characters and then tidy_line with CUT_DANGLING; this input has no hashtag,
    # angle bracket or double space, so the existing cleaning has nothing to change
    if len(text) > 69 and "-" not in text.split():
        assert yt(text) == lines().tidy_line(cc(text), extra=lines().CUT_DANGLING)


# ======================================================================== A9: TL1 to TL3 with an arbitrary extra set
EXTRA_WORDS = sorted(set(w.lower() for w in PLAIN if w.isalpha()) | CUT_SET | {"the", "and", "of"})
EXTRA = st.one_of(
    st.just(frozenset()),
    st.just(frozenset(CUT_SET)),
    st.frozensets(st.sampled_from(EXTRA_WORDS), max_size=8),
)


@PROP
@given(messy_text(), EXTRA)
def test_A9_complete_line_is_idempotent_for_any_extra(text, extra):
    once = lines().complete_line(text, extra=extra)
    assert lines().complete_line(once, extra=extra) == once


@PROP
@given(messy_text(), EXTRA)
def test_A9_complete_line_returns_a_prefix_of_the_collapsed_input_for_any_extra(text, extra):
    assert collapse(text).startswith(lines().complete_line(text, extra=extra))


@PROP
@given(messy_text(), EXTRA)
def test_A9_complete_line_never_ends_in_a_dangling_extra_or_wordless_token_when_another_word_exists(text, extra):
    bad = DANGLING_SET | extra
    solid = [t for t in text.split() if has_alnum(t) and norm(t) not in bad]
    out = lines().complete_line(text, extra=extra)
    if solid:
        last = out.split()[-1]
        assert has_alnum(last) and norm(last) not in bad, (text, out)


@PROP
@given(messy_text())
def test_A9_an_empty_extra_is_the_default(text):
    assert lines().complete_line(text, extra=frozenset()) == lines().complete_line(text)
    assert lines().tidy_line(text, extra=frozenset()) == lines().tidy_line(text)


@PROP
@given(messy_text(), EXTRA)
def test_A9_a_larger_extra_never_gives_a_longer_complete_line(text, extra):
    base = lines().complete_line(text)
    more = lines().complete_line(text, extra=extra)
    # with extra words removable the result is a prefix of the default result, unless the fallback returned the original
    assert base.startswith(more) or more == collapse(text)


@PROP
@given(messy_text(min_tokens=1, max_tokens=16), EXTRA)
def test_A9_tidy_line_is_idempotent_for_any_extra(text, extra):
    once = lines().tidy_line(text, extra=extra)
    assert lines().tidy_line(once, extra=extra) == once


@PROP
@given(messy_text(), EXTRA)
def test_A9_tidy_line_is_never_empty_when_the_text_has_a_letter_or_digit_for_any_extra(text, extra):
    if has_alnum(text):
        assert lines().tidy_line(text, extra=extra).strip() != ""


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=8),
       st.lists(st.sampled_from(sorted(CUT_SET | DANGLING_SET)), min_size=1, max_size=4))
def test_A9_cut_words_and_dangling_words_after_a_solid_head_all_go_with_the_cut_set(head, tail):
    head = [w for w in head if w.lower() not in CUT_SET]
    if not head:
        return
    text = " ".join(head + tail)
    assert lines().tidy_line(text, extra=lines().CUT_DANGLING) == " ".join(head)


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=8), st.sampled_from(sorted(CUT_SET - DANGLING_SET)))
def test_A9_the_default_set_keeps_a_cut_word_at_the_end(head, word):
    head = [w for w in head if w.lower() not in CUT_SET and w.lower() not in DANGLING_SET]
    if not head:
        return
    text = " ".join(head + [word])
    assert lines().tidy_line(text) == text


@PROP
@given(st.lists(st.sampled_from(PLAIN), min_size=1, max_size=5), st.sampled_from(sorted(CUT_SET - DANGLING_SET)))
def test_A9_a_short_title_keeps_a_cut_word_at_the_end(head, word):
    head = [w for w in head if w.lower() not in CUT_SET and w.lower() not in DANGLING_SET]
    if not head:
        return
    text = " ".join(head + [word])
    if len(text) <= 69:
        assert yt(text).casefold() == text.casefold()


@PROP
@given(st.lists(st.sampled_from(["storm", "bass", "drop", "pink", "wolf", "riff", "home"]), min_size=9, max_size=14),
       st.sampled_from(sorted(CUT_SET - DANGLING_SET)))
def test_A9_a_cut_title_never_ends_on_a_cut_word_when_other_words_exist(words, word):
    # build a plain line whose word-boundary prefix ends exactly on the cut word, by placing it at the cut
    head = " ".join(words)
    pad = 69 - len(word) - 1
    head = head[:pad].rsplit(" ", 1)[0] if len(head) > pad else head
    line = head + " " + word + " storm bass drop pink wolf"
    if len(head) + 1 + len(word) <= 69 and len(line) > 69:
        out = yt(line)
        assert out.split()[-1].lower().strip(",.") not in CUT_SET | DANGLING_SET, (line, out)
