"""Hash distance when one or both equal-length arguments are malformed.

Spec: hamming(a, b) is an int in [0, 64] for all strings and never raises. Empty input,
unequal lengths, or any character outside 0-9 a-f A-F in EITHER argument gives exactly 64.
Two valid equal-length hex strings give the number of differing bits. is_duplicate skips
malformed known hashes and returns the first real match (the matching known string), else None.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from publikclip_pipeline.autoclip_profile import phash

VALID16 = "0123456789abcdef"
VALID16_UPPER = "FEDCBA9876543210"
ARABIC_INDIC_3 = "٣"
FULLWIDTH_3 = "３"

MALFORMED16 = [
    pytest.param("0123456789abcd:f", id="colon"),
    pytest.param("0123456789ab cdf", id="space"),
    pytest.param("0123456789abcdeg", id="letter-g"),
    pytest.param("0123456789ab_def", id="underscore"),
    pytest.param("0x23456789abcdef", id="0x-prefix"),
    pytest.param("+123456789abcdef", id="plus-sign"),
    pytest.param("-123456789abcdef", id="minus-sign"),
    pytest.param("0123456789abcde" + ARABIC_INDIC_3, id="arabic-indic-digit"),
    pytest.param("0123456789abcde" + FULLWIDTH_3, id="fullwidth-digit"),
    pytest.param(" 123456789abcdef", id="leading-space"),
    pytest.param("0123456789abcde\n", id="trailing-newline"),
    pytest.param("0123456789abcde\t", id="trailing-tab"),
]

MALFORMED_SHORT = [
    pytest.param("0", "g", id="1-g"),
    pytest.param("0", ":", id="1-colon"),
    pytest.param("0", " ", id="1-space"),
    pytest.param("0", "_", id="1-underscore"),
    pytest.param("0", "+", id="1-plus"),
    pytest.param("0", "-", id="1-minus"),
    pytest.param("0", ARABIC_INDIC_3, id="1-arabic-indic"),
    pytest.param("0", FULLWIDTH_3, id="1-fullwidth"),
    pytest.param("00", "0x", id="2-0x"),
    pytest.param("00", "+1", id="2-plus"),
    pytest.param("00", "-1", id="2-minus"),
    pytest.param("00", "1_", id="2-underscore"),
    pytest.param("00", "1 ", id="2-trailing-space"),
    pytest.param("00", "1" + ARABIC_INDIC_3, id="2-arabic-indic"),
    pytest.param("00", "1" + FULLWIDTH_3, id="2-fullwidth"),
    pytest.param("00000000", "0x123456", id="8-0x"),
    pytest.param("00000000", "1234 678", id="8-space"),
    pytest.param("00000000", "1_000000", id="8-underscore"),
    pytest.param("00000000", "+1234567", id="8-plus"),
    pytest.param("00000000", "-1234567", id="8-minus"),
    pytest.param("00000000", "1234567g", id="8-g"),
    pytest.param("00000000", "1234567" + ARABIC_INDIC_3, id="8-arabic-indic"),
    pytest.param("00000000", "1234567" + FULLWIDTH_3, id="8-fullwidth"),
]


# ---------------------------------------------------------------- 1. 16-char examples


@pytest.mark.parametrize("bad", MALFORMED16)
def test_valid_first_malformed_second_is_64(bad: str) -> None:
    assert len(bad) == 16
    for good in (VALID16, VALID16_UPPER, "0" * 16, "f" * 16):
        assert phash.hamming(good, bad) == 64


@pytest.mark.parametrize("bad", MALFORMED16)
def test_malformed_first_valid_second_is_64(bad: str) -> None:
    assert len(bad) == 16
    for good in (VALID16, VALID16_UPPER, "0" * 16, "f" * 16):
        assert phash.hamming(bad, good) == 64


@pytest.mark.parametrize("bad", MALFORMED16)
def test_both_malformed_is_64(bad: str) -> None:
    assert phash.hamming(bad, bad) == 64
    other = "ZZZZZZZZZZZZZZZZ"
    assert phash.hamming(bad, other) == 64
    assert phash.hamming(other, bad) == 64


@pytest.mark.parametrize("bad", MALFORMED16)
def test_malformed_identical_to_itself_is_not_a_zero_distance(bad: str) -> None:
    # A malformed string must never look like a perfect match of itself.
    assert phash.hamming(bad, bad) != 0


# ---------------------------------------------------------------- 2. short equal lengths


@pytest.mark.parametrize(("good", "bad"), MALFORMED_SHORT)
def test_short_valid_first_malformed_second_is_64(good: str, bad: str) -> None:
    assert len(good) == len(bad)
    assert phash.hamming(good, bad) == 64


@pytest.mark.parametrize(("good", "bad"), MALFORMED_SHORT)
def test_short_malformed_first_valid_second_is_64(good: str, bad: str) -> None:
    assert phash.hamming(bad, good) == 64


@pytest.mark.parametrize(("good", "bad"), MALFORMED_SHORT)
def test_short_both_malformed_is_64(good: str, bad: str) -> None:
    assert phash.hamming(bad, bad) == 64


def test_short_valid_pairs_still_count_bits() -> None:
    assert phash.hamming("0", "f") == 4
    assert phash.hamming("a", "A") == 0
    assert phash.hamming("00", "ff") == 8
    assert phash.hamming("00000000", "ffffffff") == 32


# ---------------------------------------------------------------- 3. is_duplicate


EXACT = VALID16
NEAR = "0123456789abcdee"  # last nibble f -> e: one bit away from EXACT
BAD = "0123456789abcd:f"
BAD_PLUS = "+123456789abcdef"
BAD_ARABIC = "0123456789abcde" + ARABIC_INDIC_3


@pytest.mark.parametrize("bad", [BAD, BAD_PLUS, BAD_ARABIC, "0x23456789abcdef", FULLWIDTH_3 * 16])
def test_is_duplicate_only_malformed_returns_none(bad: str) -> None:
    assert phash.is_duplicate(EXACT, [bad], 10) is None
    assert phash.is_duplicate(EXACT, [bad, bad], 63) is None


@pytest.mark.parametrize("bad", [BAD, BAD_PLUS, BAD_ARABIC, "0x23456789abcdef", FULLWIDTH_3 * 16])
def test_is_duplicate_malformed_then_exact_match(bad: str) -> None:
    assert phash.is_duplicate(EXACT, [bad, EXACT], 10) == EXACT
    assert phash.is_duplicate(EXACT, [bad, EXACT], 0) == EXACT


@pytest.mark.parametrize("bad", [BAD, BAD_PLUS, BAD_ARABIC, "0x23456789abcdef", FULLWIDTH_3 * 16])
def test_is_duplicate_exact_match_then_malformed(bad: str) -> None:
    assert phash.is_duplicate(EXACT, [EXACT, bad], 10) == EXACT
    assert phash.is_duplicate(EXACT, [EXACT, bad], 0) == EXACT


@pytest.mark.parametrize("bad", [BAD, BAD_PLUS, BAD_ARABIC, "0x23456789abcdef", FULLWIDTH_3 * 16])
def test_is_duplicate_malformed_then_near_match(bad: str) -> None:
    assert phash.hamming(EXACT, NEAR) == 1
    assert phash.is_duplicate(EXACT, [bad, NEAR], 10) == NEAR
    assert phash.is_duplicate(EXACT, [bad, NEAR], 1) == NEAR
    # Near match beyond the allowed distance is not a match, and malformed does not rescue it.
    assert phash.is_duplicate(EXACT, [bad, NEAR], 0) is None


def test_is_duplicate_malformed_surrounding_a_match_returns_the_match() -> None:
    assert phash.is_duplicate(EXACT, [BAD, BAD_PLUS, NEAR, BAD_ARABIC], 5) == NEAR


def test_is_duplicate_malformed_known_never_wins_below_max_distance() -> None:
    # Malformed counts as distance 64, so it can only match when max_distance is 64; below that
    # it must be skipped even when it is the only entry.
    for d in (0, 1, 10, 32, 63):
        assert phash.is_duplicate(EXACT, [BAD], d) is None


def test_is_duplicate_malformed_h_matches_nothing_below_64() -> None:
    assert phash.is_duplicate(BAD, [EXACT, NEAR, BAD], 63) is None


# ---------------------------------------------------------------- 4. properties

HEX_ALPHABET = "0123456789abcdefABCDEF"
NON_HEX_ALPHABET = list(
    "ghijklmnopqrstuvwxyzGHIJKLMNOPQRSTUVWXYZ"
    " \t\n\r\x0b\x0c_+-.,:;!@#$%^&*()[]{}<>/\\|~`'\"=?"
    "٣۳३３²é  ​\u0000\U0001d7d1"
)
assert not set(NON_HEX_ALPHABET) & set(HEX_ALPHABET)

hex_strings = st.text(alphabet=HEX_ALPHABET, min_size=1, max_size=32)
mixed_chars = st.sampled_from(list(HEX_ALPHABET) + NON_HEX_ALPHABET)


@st.composite
def _valid_and_one_bad(draw: st.DrawFn) -> tuple[str, str]:
    n = draw(st.integers(min_value=1, max_value=32))
    v = draw(st.text(alphabet=HEX_ALPHABET, min_size=n, max_size=n))
    base = draw(st.text(alphabet=HEX_ALPHABET, min_size=n, max_size=n))
    pos = draw(st.integers(min_value=0, max_value=n - 1))
    ch = draw(st.sampled_from(NON_HEX_ALPHABET))
    m = base[:pos] + ch + base[pos + 1 :]
    assert len(m) == n == len(v)
    return v, m


@st.composite
def _equal_length_mixed_pair(draw: st.DrawFn) -> tuple[str, str]:
    n = draw(st.integers(min_value=0, max_value=24))
    a = draw(st.lists(mixed_chars, min_size=n, max_size=n))
    b = draw(st.lists(mixed_chars, min_size=n, max_size=n))
    return "".join(a), "".join(b)


@st.composite
def _valid_equal_pair(draw: st.DrawFn) -> tuple[str, str]:
    n = draw(st.integers(min_value=1, max_value=16))
    a = draw(st.text(alphabet=HEX_ALPHABET, min_size=n, max_size=n))
    b = draw(st.text(alphabet=HEX_ALPHABET, min_size=n, max_size=n))
    return a, b


@settings(derandomize=True, deadline=None, max_examples=300)
@given(_valid_and_one_bad())
def test_property_one_malformed_argument_is_64_in_both_positions(pair: tuple[str, str]) -> None:
    v, m = pair
    assert phash.hamming(v, m) == 64
    assert phash.hamming(m, v) == 64


@settings(derandomize=True, deadline=None, max_examples=300)
@given(_equal_length_mixed_pair())
def test_property_symmetric_and_bounded_on_mixed_alphabet(pair: tuple[str, str]) -> None:
    a, b = pair
    d1 = phash.hamming(a, b)
    d2 = phash.hamming(b, a)
    assert d1 == d2
    assert isinstance(d1, int)
    assert 0 <= d1 <= 64
    both_valid = all(c in HEX_ALPHABET for c in a + b) and len(a) > 0
    if not both_valid:
        assert d1 == 64


@settings(derandomize=True, deadline=None, max_examples=300)
@given(_valid_equal_pair())
def test_property_valid_equal_length_is_xor_bit_count(pair: tuple[str, str]) -> None:
    a, b = pair
    expected = bin(int(a, 16) ^ int(b, 16)).count("1")
    assert phash.hamming(a, b) == expected
    assert phash.hamming(b, a) == expected
