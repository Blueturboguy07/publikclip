"""Titles and first caption lines (ROUND-SPEC rules TL1 to TL9, amendments A1 to A8), example tests on real posts.

Written from the spec and the public contract only:
  * autoclip.post.lines: DANGLING, complete_line, drop_repeat, tidy_line, clause_cut (pure, no I/O)
  * autoclip.clip.music_line(label, overlay, campaign)
  * autoclip.clip.caption_for_entry(entry, clip_score, campaign, platform, niche) (speech and music clips)
  * autoclip.post.captions.youtube_title(caption)
  * autoclip.post.captions.build_caption(caption, hashtags, *, limit=None, max_len=2200) -> str (spec amendment A5)
    and its clip-time twin autoclip.clip.build_caption used by test_caption.py

The live posts that motivated the round (yt_gaming channel):
  "Tyr Gameplay did not have to go this hard. Tyr Gameplay"
  "A speaker reflects that collecting cards is never complete because"
  "The host opens with a Mean Girls 'Wednesdays we wear pink' riff and"
No test here imports the new module at file level, so the tests that pin unchanged behaviour keep
running (and passing) while the new module does not exist yet.
"""
from __future__ import annotations

import importlib
import re

import pytest

from conftest import make_campaign
from test_caption import GOOD_TAGS, HOOK, build as build_clip_side
from test_caption_music import NOVA_LABEL, NOVA_LINE, NOVA_OVERLAY, clip_stage, first_line, music_entry, music_score, nova

# The spec's DANGLING list, written out here so the contract itself is pinned.
SPEC_DANGLING = [
    "and", "or", "but", "nor", "because", "that", "which", "who", "whose", "when", "while", "if", "so",
    "as", "than", "the", "a", "an", "to", "of", "with", "for", "in", "on", "at", "by", "from", "into",
    "about", "is", "are", "was", "were", "be", "his", "her", "their", "its", "my", "your", "our",
]

TYR = "Tyr Gameplay did not have to go this hard. Tyr Gameplay"
TYR_CLEAN = "Tyr Gameplay did not have to go this hard."
BECAUSE = "A speaker reflects that collecting cards is never complete because"
BECAUSE_CLEAN = "A speaker reflects that collecting cards is never complete"
RIFF = "The host opens with a Mean Girls 'Wednesdays we wear pink' riff and"
RIFF_CLEAN = "The host opens with a Mean Girls 'Wednesdays we wear pink' riff"
BASS = "Wait until the bass hits. Nova Wolf"

HEADS = [
    "He quit a six figure job",
    "Nobody expected this drop",
    "Wait",
    "Go home.",
    "Why does everyone replay this part?",
    "A speaker reflects on cards",
    "It was 2024",
]


def lines():
    return importlib.import_module("autoclip.post.lines")


def collapse(s: str) -> str:
    return " ".join(s.split())


# ======================================================================== contract
def test_TL1_the_dangling_list_is_exactly_the_specified_words():
    assert lines().DANGLING == frozenset(SPEC_DANGLING)


def test_TL1_the_dangling_words_are_all_lower_case():
    assert all(w == w.lower() for w in lines().DANGLING)


# ======================================================================== TL1 complete_line
@pytest.mark.parametrize("text, expected", [
    (BECAUSE, BECAUSE_CLEAN),
    (RIFF, RIFF_CLEAN),
    ("He did it so", "He did it"),
    ("He left because of the", "He left"),
    ("He left and, ", "He left"),
    ("He left, because;", "He left"),
    ("He said 'and'", "He said"),
    ('He said "the"', "He said"),
    ("  He   left \n here  ", "He left here"),
    ("Nobody expected this drop AND", "Nobody expected this drop"),
    ("Nobody expected this drop And", "Nobody expected this drop"),
    ("Nobody expected this drop - and -", "Nobody expected this drop"),
    # A1: sentence marks and wordless tokens do not protect a dangling word
    ("x because.", "x"),
    ("He left because!", "He left"),
    ("He left and?", "He left"),
    ("He left because of the.", "He left"),
    ("He left because,.", "He left"),
    ("He left and .", "He left"),
    ("Go home .", "Go home"),
    (BECAUSE + ".", BECAUSE_CLEAN),
    (RIFF + "!", RIFF_CLEAN),
])
def test_TL1_complete_line_drops_dangling_endings(text, expected):
    assert lines().complete_line(text) == expected


@pytest.mark.parametrize("text", [
    "Why does everyone replay this part?",
    "He quit a six figure job for this one idea",
    "That was the best drop ever!",
    "He found it.",
    "Wait for another",
    "I like cats and dogs",
    "The end of the road",
    "Hear the bass drop",
    TYR,
    BASS,
])
def test_TL1_a_complete_line_is_returned_unchanged(text):
    assert lines().complete_line(text) == text


def test_TL1_a_question_mark_on_a_complete_line_is_kept():
    out = lines().complete_line("Why does everyone replay this part?")
    assert out.endswith("?")


@pytest.mark.parametrize("text", ["and the", "The", "of a", "and", "because of the", "  the   and  "])
def test_TL1_a_line_that_is_only_dangling_words_comes_back_collapsed_and_whole(text):
    assert lines().complete_line(text) == collapse(text)


@pytest.mark.parametrize("text", ["- the", ", and", "the ;"])
def test_TL1_dangling_words_with_only_punctuation_around_them_come_back_whole(text):
    # nothing with a letter or digit is left once the trailing tokens go, so the original returns
    assert lines().complete_line(text) == collapse(text)


def test_TL1_a_dangling_word_in_the_middle_is_kept():
    assert lines().complete_line("Go to the store and buy it") == "Go to the store and buy it"


def test_TL1_a_dangling_word_is_matched_as_a_whole_word_only():
    # "another" starts with "a" and "island" ends with "and": neither is dangling
    assert lines().complete_line("Wait for another") == "Wait for another"
    assert lines().complete_line("He lives on an island") == "He lives on an island"
    # "its" is dangling, "it" is not
    assert lines().complete_line("He lost its") == "He lost"
    assert lines().complete_line("He lost it") == "He lost it"


def test_TL1_a_hashtag_after_the_words_is_just_a_token_and_protects_them():
    # callers pass the first line only; the function itself knows nothing about hashtags
    assert lines().complete_line("Wait for the drop and #music") == "Wait for the drop and #music"


@pytest.mark.parametrize("head", HEADS)
@pytest.mark.parametrize("word", SPEC_DANGLING)
def test_TL1_every_head_plus_each_dangling_word_comes_back_as_the_head(head, word):
    # exhaustive grid: every short head times every word of the list, in three letter cases
    head_text = head.rstrip(".?")
    for variant in (word, word.capitalize(), word.upper()):
        assert lines().complete_line(f"{head_text} {variant}") == head_text, variant


@pytest.mark.parametrize("w1", SPEC_DANGLING)
def test_TL1_every_pair_of_dangling_words_is_removed_together(w1):
    for w2 in SPEC_DANGLING:
        assert lines().complete_line(f"He left {w1} {w2}") == "He left", (w1, w2)


@pytest.mark.parametrize("word", SPEC_DANGLING)
def test_TL1_a_dangling_word_followed_by_a_comma_is_still_dangling(word):
    assert lines().complete_line(f"He left {word},") == "He left"
    assert lines().complete_line(f"He left {word};") == "He left"
    assert lines().complete_line(f"He left {word}:") == "He left"


@pytest.mark.parametrize("text", [BECAUSE, RIFF, "He left because of the", "Nobody expected this drop and", TYR,
                                  "x because.", "He left and ."])
def test_TL1_complete_line_is_idempotent_on_the_live_lines(text):
    once = lines().complete_line(text)
    assert lines().complete_line(once) == once


@pytest.mark.parametrize("text", [BECAUSE, RIFF, "He left because of the", "  He   left  and  "])
def test_TL1_the_result_is_a_prefix_of_the_collapsed_input(text):
    assert collapse(text).startswith(lines().complete_line(text))


# ======================================================================== TL2 drop_repeat
def test_TL2_tyr_gameplay_loses_its_repeated_label_but_keeps_its_full_stop():
    assert lines().drop_repeat(TYR) == TYR_CLEAN


def test_TL2_a_tail_that_is_not_in_the_head_changes_nothing():
    assert lines().drop_repeat(BASS) == BASS


@pytest.mark.parametrize("text, expected", [
    ("Big drop! Big drop", "Big drop!"),
    ("Is this the best drop? The best drop", "Is this the best drop?"),
    ("Big drop | Big drop", "Big drop"),
    ("Big drop - Big drop", "Big drop"),
    ("Big drop. BIG DROP", "Big drop."),
    ("Big drop. big, drop!", "Big drop."),
    ("Nova Wolf did it again. Nova Wolf", "Nova Wolf did it again."),
])
def test_TL2_each_separator_and_case_folding(text, expected):
    assert lines().drop_repeat(text) == expected


def test_TL2_the_pipe_and_dash_separators_add_no_mark():
    out = lines().drop_repeat("Big drop | Big drop")
    assert out == "Big drop" and not out.endswith(("|", "-", "."))
    out = lines().drop_repeat("Big drop - Big drop")
    assert out == "Big drop" and not out.endswith(("|", "-", "."))


def test_TL2_the_last_separator_is_the_one_that_splits():
    # the first separator would leave a 5 word tail that is not in the head; the last one finds the repeat
    assert lines().drop_repeat("Is it? Yes it is. Is it") == "Is it? Yes it is."


def test_TL2_a_tail_of_six_words_is_dropped_and_a_tail_of_seven_is_kept():
    six = "one two three four five six"
    seven = "one two three four five six seven"
    head = "Look at this: one two three four five six seven eight nine"
    assert lines().drop_repeat(f"{head}. {six}") == f"{head}."
    kept = f"{head}. {seven}"
    assert lines().drop_repeat(kept) == kept


def test_TL2_a_text_without_a_separator_is_returned_collapsed():
    assert lines().drop_repeat("  Big   drop  ") == "Big drop"
    assert lines().drop_repeat("Big drop") == "Big drop"


@pytest.mark.parametrize("text", [
    "Going home. Go",                      # A2: "go" is not a whole word of "going home"
    "Big drop incoming. Big drops",
    "Go home now. Go now",                 # not a contiguous run of the head's words
    "Go home now. now Go",
    "Big drop. !!",                        # A2: a tail with no letter or digit is never dropped
    "storm - .",
    "Big drop | ...",
    "Wait until the bass hits. Nova Wolf",
])
def test_TL2_whole_word_and_wordless_tails_change_nothing(text):
    assert lines().drop_repeat(text) == text


@pytest.mark.parametrize("text, expected", [
    ("Go home now. Go", "Go home now."),
    ("Go home now. home now", "Go home now."),
    ("Go home now. Go home", "Go home now."),
    ("Going home. going", "Going home."),
    ("Go home now | GO", "Go home now"),
    ("Go. Stop. Go. Stop", "Go. Stop."),      # A2: the rule repeats until the text stops changing
])
def test_TL2_whole_word_runs_are_dropped(text, expected):
    assert lines().drop_repeat(text) == expected


@pytest.mark.parametrize("text", [TYR, BASS, "Big drop | Big drop", "Is it? Yes it is. Is it"])
def test_TL2_the_result_is_a_prefix_of_the_collapsed_input(text):
    assert collapse(text).startswith(lines().drop_repeat(text))


@pytest.mark.parametrize("text", [TYR, BASS, "Big drop | Big drop", "Is it? Yes it is. Is it", "Big drop! Big drop"])
def test_TL2_drop_repeat_is_idempotent_on_the_live_lines(text):
    once = lines().drop_repeat(text)
    assert lines().drop_repeat(once) == once


# ======================================================================== TL3 tidy_line
@pytest.mark.parametrize("text, expected", [
    (TYR, TYR_CLEAN),
    (BECAUSE, BECAUSE_CLEAN),
    (RIFF, RIFF_CLEAN),
    (BASS, BASS),
    ("Why does everyone replay this part?", "Why does everyone replay this part?"),
    ("Go to the | Go to the", "Go"),
    ("Nobody expected this drop and", "Nobody expected this drop"),
])
def test_TL3_tidy_line_is_drop_repeat_then_complete_line(text, expected):
    assert lines().tidy_line(text) == expected


def test_TL3_the_riff_line_ends_in_riff():
    assert lines().tidy_line(RIFF).endswith("riff")


@pytest.mark.parametrize("text", ["the", "and the", "A", "- the", "123", "of 7"])
def test_TL3_tidy_line_is_never_empty_when_the_text_has_a_letter_or_digit(text):
    assert lines().tidy_line(text).strip() != ""


@pytest.mark.parametrize("text", [TYR, BECAUSE, RIFF, BASS, "Big drop! Big drop", "Go to the | Go to the"])
def test_TL3_tidy_line_is_idempotent_on_the_live_lines(text):
    once = lines().tidy_line(text)
    assert lines().tidy_line(once) == once


# Amendments A2 and A3: both are real rules now.
def test_TL3_idempotent_when_a_dangling_ending_hides_a_repeat():
    text = "Tyr Gameplay went hard. Tyr Gameplay and"
    once = lines().tidy_line(text)
    assert once == "Tyr Gameplay went hard."
    assert lines().tidy_line(once) == once


def test_TL3_the_bare_dash_case_settles_to_the_word():
    once = lines().tidy_line("storm - . storm")
    assert once == "storm"
    assert lines().tidy_line(once) == once


def test_TL2_idempotent_when_the_text_repeats_a_sentence_twice():
    text = "Go. Stop. Go. Stop"
    once = lines().drop_repeat(text)
    assert once == "Go. Stop."
    assert lines().drop_repeat(once) == once


@pytest.mark.parametrize("text, expected", [
    ("Tyr Gameplay went hard. Tyr Gameplay and", "Tyr Gameplay went hard."),
    ("Go. Stop. Go. Stop and", "Go. Stop."),
    ("Big drop | Big drop and", "Big drop"),
    ("x because.", "x"),
])
def test_TL3_tidy_line_runs_to_a_fixed_point(text, expected):
    assert lines().tidy_line(text) == expected


# ======================================================================== TL5 music_line
def _music_line(label, overlay, campaign):
    import autoclip.clip as clipmod

    return clipmod.music_line(label, overlay, campaign)


def test_TL5_the_live_tyr_gameplay_overlay_that_names_the_label_gets_no_label_appended():
    c = nova(title="Tyr Gameplay Music Clipping | $2.5 CPM", brief_text="Clip Tyr Gameplay videos.")
    out = clip_stage(music_entry("Tyr Gameplay", "TYR GAMEPLAY DID NOT HAVE TO GO THIS HARD"), music_score(), c)
    line = first_line(out["caption"])
    assert line.lower().rstrip(".") == "tyr gameplay did not have to go this hard", line
    assert line.lower().count("tyr gameplay") == 1


def test_TL5_the_same_clip_on_youtube_gets_a_title_without_the_repeat():
    c = nova(title="Tyr Gameplay Music Clipping | $2.5 CPM", brief_text="Clip Tyr Gameplay videos.",
             platforms=["youtube"], cpm_by_platform={"youtube": 2.5})
    out = clip_stage(music_entry("Tyr Gameplay", "TYR GAMEPLAY DID NOT HAVE TO GO THIS HARD"), music_score(), c,
                     "youtube")
    assert out["title"].lower().rstrip(".") == "tyr gameplay did not have to go this hard", out["title"]


def test_TL5_a_label_with_a_song_that_sits_whole_inside_the_overlay_is_not_appended():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, "NOVA WOLF SET ME FREE HITS DIFFERENT"), music_score(), c)
    line = first_line(out["caption"])
    assert line.lower().rstrip(".") == "nova wolf set me free hits different", line
    assert "·" not in line


def test_TL5_the_label_match_ignores_case_and_punctuation():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, "nova wolf, set me free: what a hit"), music_score(), c)
    line = first_line(out["caption"])
    assert "·" not in line, line
    assert line.lower().count("nova wolf") == 1


def test_TL5_music_line_called_directly_does_not_append_a_label_the_overlay_names():
    c = nova()
    line = _music_line(NOVA_LABEL, "NOVA WOLF SET ME FREE HITS DIFFERENT", c)
    assert "·" not in line
    assert line.lower().rstrip(".") == "nova wolf set me free hits different"


def test_TL5_music_line_called_directly_still_appends_a_label_the_overlay_does_not_name():
    c = nova()
    line = _music_line(NOVA_LABEL, NOVA_OVERLAY, c)
    assert line.lower().rstrip(".") == NOVA_LINE.lower().rstrip(".")


def test_TL5_a_label_not_inside_the_overlay_keeps_todays_overlay_dot_label_line():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    assert first_line(out["caption"]) == NOVA_LINE


def test_TL5_an_overlay_that_names_only_the_artist_still_gets_the_whole_label():
    # the label is "Nova Wolf Set Me Free" as one unit; the artist alone is not the label
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, "EVERYONE WAITS FOR NOVA WOLF TO HIT THAT NOTE"), music_score(), c)
    assert first_line(out["caption"]) == "Everyone waits for Nova Wolf to hit that note. Nova Wolf · Set Me Free"


def test_TL5_the_live_wait_until_the_bass_hits_line_keeps_its_artist_tail():
    c = nova(title="Nova Wolf Music Clipping | $2.5 CPM")
    out = clip_stage(music_entry("Nova Wolf", "WAIT UNTIL THE BASS HITS"), music_score(), c)
    assert first_line(out["caption"]).lower().rstrip(".") == "wait until the bass hits. nova wolf"


@pytest.mark.parametrize("label, overlay, expected", [
    (NOVA_LABEL, None, NOVA_LABEL),
    (None, NOVA_OVERLAY, "The part of set me free everyone replays"),
    (None, None, "Nova Wolf Music"),
])
def test_TL5_track_only_overlay_only_and_title_fallbacks_keep_todays_values(label, overlay, expected):
    c = nova()
    out = clip_stage(music_entry(label, overlay), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == expected


def test_TL5_an_overlay_that_ends_on_a_dangling_word_is_tidied_when_it_is_the_whole_line():
    c = nova()
    out = clip_stage(music_entry(None, "NOBODY EXPECTED THIS DROP AND"), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "Nobody expected this drop"


def test_TL5_a_music_clip_with_a_complete_overlay_and_no_label_is_not_changed_by_the_tidy():
    c = nova()
    out = clip_stage(music_entry(None, "NOBODY EXPECTED THIS DROP"), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "Nobody expected this drop"


# ======================================================================== TL6 (withdrawn, A7)
# A7 withdrew the "overlay is the line" rule. A speech clip keeps its order: summary, else context card text,
# else campaign title; the chosen line passes through tidy_line. The overlay is never the line. These tests pin
# the opposite of the withdrawn rule, including the real fragment overlays that made the rule worse than the summary.
SUMMARY = "He explains why most startups fail in year one"
CARD = "Why most startups fail"


def speech_campaign(**over):
    base = dict(title="Clip the Daily Podcast", platforms=["instagram", "youtube"],
                required_tags=[], required_mentions=[])
    base.update(over)
    return make_campaign(**base)


def speech_entry(overlay=None, card=None, overlay_key=True):
    # the context card of a speech clip sits in entry["context_card"]["text"] (found by probing the public seam)
    entry = {"layers": []}
    if card is not None:
        entry["context_card"] = {"text": card}
    if overlay_key:
        entry["hook_overlay"] = ({"text": overlay, "archetype": "curiosity_gap"} if overlay is not None else None)
    return entry


def speech(entry, score, platform="instagram", campaign=None):
    return clip_stage(entry, score, campaign or speech_campaign(), platform, "podcast")


def line_of(out):
    return first_line(out["caption"]).rstrip(".").lower()


OVERLAYS = [
    "Nobody saw this",                       # 3 words
    "Watch this",                            # 2 words
    "The real reason startups fail",         # long
    "Wow",                                   # 1 word
    "",                                      # empty
    "   ",                                   # blank
    None,                                    # missing
    "When you felt like you",                # real fragment overlays from the check on 34 clips
    "Markets, which is $20",
    "From the age of seven to 12",
]


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_TL6_the_summary_is_the_line_whatever_the_overlay(overlay):
    out = speech(speech_entry(overlay), {"summary": SUMMARY})
    assert first_line(out["caption"]) == SUMMARY
    if overlay and overlay.strip():
        assert overlay.strip().lower() not in first_line(out["caption"]).lower()


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_TL6_the_youtube_title_is_the_summary_whatever_the_overlay(overlay):
    out = speech(speech_entry(overlay), {"summary": SUMMARY}, platform="youtube")
    assert out["title"].rstrip(".") == SUMMARY


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_TL6_with_no_summary_the_context_card_text_is_the_line_whatever_the_overlay(overlay):
    out = speech(speech_entry(overlay, card=CARD), {"summary": ""})
    assert CARD.lower() in line_of(out)
    if overlay and overlay.strip():
        assert overlay.strip().lower() not in first_line(out["caption"]).lower()


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_TL6_with_no_summary_and_no_card_the_campaign_title_is_the_line_whatever_the_overlay(overlay):
    out = speech(speech_entry(overlay), {"summary": ""})
    assert "daily podcast" in line_of(out)
    if overlay and overlay.strip():
        assert overlay.strip().lower() not in first_line(out["caption"]).lower()


def test_TL6_a_missing_summary_key_behaves_like_an_empty_summary():
    out = speech(speech_entry("Nobody saw this", card=CARD), {})
    assert CARD.lower() in line_of(out)


def test_TL6_an_entry_without_any_overlay_key_uses_the_summary():
    out = speech(speech_entry(overlay_key=False), {"summary": SUMMARY})
    assert first_line(out["caption"]) == SUMMARY


def test_TL6_a_summary_beats_the_context_card():
    out = speech(speech_entry(None, card=CARD), {"summary": SUMMARY})
    assert first_line(out["caption"]) == SUMMARY


def test_TL6_the_hashtags_still_follow_the_summary_line_on_a_clip_with_an_overlay():
    out = speech(speech_entry("Nobody saw this"), {"summary": SUMMARY})
    assert out["hashtags"]
    assert "#" not in first_line(out["caption"])


# ---- the chosen line goes through tidy_line
@pytest.mark.parametrize("overlay", [None, "Nobody saw this", "When you felt like you"])
def test_TL6_a_summary_cut_mid_sentence_by_the_engine_ends_on_a_complete_thought(overlay):
    out = speech(speech_entry(overlay), {"summary": BECAUSE})
    assert first_line(out["caption"]).rstrip(".") == BECAUSE_CLEAN


@pytest.mark.parametrize("overlay", [None, "Nobody saw this"])
def test_TL6_the_live_mean_girls_summary_ends_in_riff(overlay):
    out = speech(speech_entry(overlay), {"summary": RIFF})
    assert first_line(out["caption"]).rstrip(".").endswith("riff")
    assert first_line(out["caption"]).rstrip(".") == RIFF_CLEAN


def test_TL6_the_live_cut_summaries_make_clean_youtube_titles_too():
    out = speech(speech_entry("Nobody saw this"), {"summary": BECAUSE}, platform="youtube")
    assert out["title"].rstrip(".") == BECAUSE_CLEAN
    assert len(out["title"]) < 70


def test_TL6_a_context_card_that_ends_on_a_dangling_word_is_tidied():
    out = speech(speech_entry("Nobody saw this", card="Why most startups fail because"), {"summary": ""})
    assert "why most startups fail because" not in line_of(out)
    assert "why most startups fail" in line_of(out)


def test_TL6_a_complete_summary_is_not_touched():
    out = speech(speech_entry(None), {"summary": SUMMARY})
    assert first_line(out["caption"]) == SUMMARY
    assert out["title"] == SUMMARY or out["title"].rstrip(".") == SUMMARY


# ======================================================================== TL7 youtube_title
def yt(caption: str) -> str:
    return importlib.import_module("autoclip.post.captions").youtube_title(caption)


def test_TL7_a_complete_short_first_line_comes_back_as_it_was():
    cap = "He quit a six figure job for this one idea\n\n#podcast #startup #founder"
    assert yt(cap).rstrip(".") == "He quit a six figure job for this one idea"


def test_TL7_a_title_never_carries_hashtags_or_angle_brackets():
    for cap in ("Nobody expected this drop\n\n#music #newmusic", "Hello <b>world</b> of bass #music",
                "Watch this <script> now"):
        out = yt(cap)
        assert not any(ch in out for ch in "#<>"), out


def test_TL7_a_dangling_first_line_with_a_hashtag_line_under_it_loses_its_dangling_word():
    out = yt("Nobody expected this drop and\n\n#music #newmusic")
    assert out.rstrip(".") == "Nobody expected this drop"
    assert "#" not in out


def test_TL7_the_live_tyr_gameplay_line_loses_its_repeat():
    out = yt(TYR + "\n\n#gaming #yt")
    assert out.rstrip(".") == TYR_CLEAN.rstrip(".")


def test_TL7_the_live_cut_summaries_come_out_complete():
    assert yt(BECAUSE).rstrip(".") == BECAUSE_CLEAN
    assert yt(RIFF).rstrip(".") == RIFF_CLEAN


def test_TL7_a_hook_of_90_characters_whose_cut_would_end_on_the_is_tidied():
    # the first 68 characters end exactly on "the", so a cut under 70 leaves a dangling title
    cut = "Nobody could have predicted the sudden storms of noises that hit the"
    hook = cut + " crowd and broke it up"
    assert len(cut) == 68 and len(hook) == 90
    out = yt(hook)
    assert 0 < len(out) <= 69
    last = out.rstrip(".").split()[-1].lower().strip(",;:-'\"")
    assert last not in SPEC_DANGLING, out
    assert out.startswith("Nobody could have predicted the sudden storms of noises")
    assert hook.startswith(out.rstrip("."))


def test_TL7_a_long_caption_never_gives_a_title_over_69_characters():
    for words in (30, 60, 120):
        cap = " ".join(["Nobody", "expected", "this", "to", "go", "the"] * words) + "\n\n#music"
        out = yt(cap)
        assert 0 < len(out) <= 69, len(out)


def test_TL7_a_title_is_a_fixed_point_of_tidy_line():
    for cap in (BECAUSE, RIFF, TYR, "Nobody expected this drop and\n\n#music", "x " * 80):
        out = yt(cap)
        assert lines().tidy_line(out) == out, out


# ======================================================================== TL9 clause_cut and long youtube titles (A8)
def cc(text, **kw):
    return lines().clause_cut(text, **kw)


HOST = "The host explains horizontal products, then asks which of them could ever win against a giant"
QUIT = "He quit. Then everything changed for the whole team in ways nobody at the company expected"
NOPUNCT = "Nobody could have predicted how loud the whole crowd would get when the lights went out then"


def test_TL9_the_clause_example_cuts_before_the_comma():
    assert len(HOST) > 69
    assert cc(HOST) == "The host explains horizontal products"
    assert yt(HOST) == "The host explains horizontal products"


def test_TL9_the_two_word_sentence_end_is_refused_and_the_word_cut_stays():
    # the sentence-end cut would leave 2 words and the clause step finds no boundary, so the word cut stays;
    # the longest word-boundary prefix of 69 characters ends on "at", which tidy_line then removes
    assert len(QUIT) > 69
    assert cc(QUIT) == "He quit. Then everything changed for the whole team in ways nobody at"
    assert yt(QUIT) == "He quit. Then everything changed for the whole team in ways nobody"


def test_TL9_a_long_line_with_no_punctuation_keeps_the_word_cut():
    assert 85 <= len(NOPUNCT) <= 95
    assert cc(NOPUNCT) == "Nobody could have predicted how loud the whole crowd would get when"
    assert yt(NOPUNCT) == "Nobody could have predicted how loud the whole crowd would get"


@pytest.mark.parametrize("text, expected", [
    # a sentence end with 4 or more words before it wins
    ("Nobody saw it coming. Then the whole crowd started singing along with every word of it",
     "Nobody saw it coming."),
    # the last sentence end inside the cut is the one used
    ("He quit. We stayed on the team for ten more years. Then it all fell apart for every one of us today",
     "He quit. We stayed on the team for ten more years."),
    # a question mark and an exclamation mark end a sentence too
    ("Who knew the crowd would sing every word of it back? Nobody did, and the band was stunned to hear it",
     "Who knew the crowd would sing every word of it back?"),
    ("What a night it was for the whole crew! Then everybody went home and slept for two full days",
     "What a night it was for the whole crew!"),
    # a sentence end late in the cut, where the prefix itself ends on the mark
    ("The host explains why horizontal products are so hard to beat. Then he asks which of them could ever win",
     "The host explains why horizontal products are so hard to beat."),
    # a sentence end wins over a later comma
    ("He quit the team last year. Then, after a long time, the whole crew came back to the stage again",
     "He quit the team last year."),
])
def test_TL9_the_cut_goes_back_to_the_last_sentence_end(text, expected):
    assert len(text) > 69
    assert cc(text) == expected
    assert yt(text) == expected


@pytest.mark.parametrize("sep", [", ", "; ", " - ", ": "])
def test_TL9_each_clause_boundary_cuts_before_itself(sep):
    text = f"The host explains horizontal products{sep}then asks which of them could ever win against a giant"
    assert len(text) > 69
    assert cc(text) == "The host explains horizontal products"
    assert yt(text) == "The host explains horizontal products"


def test_TL9_the_last_clause_boundary_inside_the_cut_is_used():
    text = "One two three four, five six seven eight, nine ten eleven twelve thirteen fourteen fifteen"
    assert len(text) > 69
    assert cc(text) == "One two three four, five six seven eight"


def test_TL9_mixed_clause_boundaries_use_the_last_one_of_any_kind():
    text = "One two three four; five six seven eight: nine ten eleven twelve thirteen fourteen fifteen"
    assert cc(text) == "One two three four; five six seven eight"


def test_TL9_a_sentence_end_that_leaves_too_few_words_falls_through_to_the_clause_step():
    text = "Go now. Then everything changed for the whole team, and nobody at the company expected it"
    assert len(text) > 69
    assert cc(text) == "Go now. Then everything changed for the whole team"


def test_TL9_a_comma_that_would_leave_fewer_than_four_words_is_ignored():
    text = "Then, everything changed for the whole team in ways nobody at the company expected"
    assert len(text) > 69
    assert cc(text) == "Then, everything changed for the whole team in ways nobody at the"
    assert yt(text) == "Then, everything changed for the whole team in ways nobody"


def test_TL9_exactly_four_words_before_the_boundary_is_enough():
    text = "One two three four, five six seven eight nine ten eleven twelve thirteen fourteen fifteen"
    assert cc(text) == "One two three four"


def test_TL9_min_words_is_a_parameter():
    text = "Then, everything changed for the whole team in ways nobody at the company expected"
    assert cc(text, min_words=1) == "Then"


def test_TL9_the_limit_is_a_parameter():
    text = "One two three four, five six seven eight, nine ten"
    assert cc(text, limit=30) == "One two three four"
    assert cc(text, limit=48) == "One two three four, five six seven eight"
    assert cc(text, limit=50) == text


def test_TL9_a_line_of_exactly_69_characters_is_not_cut():
    line = "The host explains horizontal products, then asks which of them should"
    assert len(line) == 69
    assert cc(line) == line
    assert yt(line) == line


def test_TL9_a_line_of_exactly_70_characters_is_cut_at_the_clause():
    line = "The host explains horizontal products, then asks which of them thought"
    assert len(line) == 70
    assert cc(line) == "The host explains horizontal products"
    assert yt(line) == "The host explains horizontal products"


def test_TL9_a_70_character_line_without_punctuation_loses_its_last_word():
    line = "Nobody could have predicted how loud the whole crowd would get tonight"
    assert len(line) == 70
    assert cc(line) == "Nobody could have predicted how loud the whole crowd would get"
    assert yt(line) == "Nobody could have predicted how loud the whole crowd would get"


@pytest.mark.parametrize("text", [
    "x", "He quit. Then", "The host explains horizontal products, then asks which of them should",
    "Nobody saw it coming. Then", "",
])
def test_TL9_short_text_is_returned_unchanged(text):
    assert len(text) <= 69
    assert cc(text) == text


def test_TL9_the_hashtag_line_under_a_long_first_line_does_not_change_the_cut():
    assert yt(HOST + "\n\n#podcast #startup") == "The host explains horizontal products"


@pytest.mark.parametrize("text", [HOST, QUIT, NOPUNCT])
def test_TL9_a_cut_title_is_never_over_69_characters_and_is_its_own_tidy_line(text):
    out = yt(text)
    assert 0 < len(out) <= 69
    assert lines().tidy_line(out) == out


# ---- A9: CUT_DANGLING, applied only to a title that was cut
SPEC_CUT_DANGLING = [
    "could", "would", "should", "might", "must", "may", "will", "can", "shall", "then", "also", "just", "very",
    "really", "not", "has", "have", "had", "does", "did", "do", "am", "been", "being", "says", "said",
]
MARKET = "The host explains how horizontal products win in every market"


def test_TL9_cut_dangling_is_exactly_the_specified_words():
    assert lines().CUT_DANGLING == frozenset(SPEC_CUT_DANGLING)


def test_TL9_dangling_itself_is_unchanged_by_the_cut_words():
    assert lines().DANGLING == frozenset(SPEC_DANGLING)
    assert not (lines().DANGLING & lines().CUT_DANGLING)


def test_TL9_an_intact_line_ending_in_would_keeps_it_under_the_default_set():
    assert lines().complete_line("Nobody thought he would.") == "Nobody thought he would."
    assert lines().tidy_line("Nobody thought he would.") == "Nobody thought he would."
    assert lines().tidy_line("Nobody thought he would.", extra=frozenset()) == "Nobody thought he would."


@pytest.mark.parametrize("word", SPEC_CUT_DANGLING)
def test_TL9_the_default_set_keeps_every_cut_word_at_the_end(word):
    assert lines().complete_line(f"He left {word}") == f"He left {word}"


@pytest.mark.parametrize("word", SPEC_CUT_DANGLING)
def test_TL9_the_extra_keyword_removes_each_cut_word_in_any_case_and_with_marks(word):
    extra = lines().CUT_DANGLING
    for variant in (word, word.capitalize(), word.upper(), word + ".", word + ",", word + "!"):
        assert lines().complete_line(f"He left {variant}", extra=extra) == "He left", variant
        assert lines().tidy_line(f"He left {variant}", extra=extra) == "He left", variant


def test_TL9_the_extra_set_joins_dangling_for_that_call_only():
    extra = frozenset({"could"})
    assert lines().complete_line("He left the could", extra=extra) == "He left"
    assert lines().complete_line("He left could") == "He left could"            # next call: default again
    assert lines().complete_line("He left would", extra=extra) == "He left would"  # only the given words


def test_TL9_the_extra_set_does_not_change_dangling_words_in_the_middle():
    assert lines().complete_line("He would go home", extra=lines().CUT_DANGLING) == "He would go home"


def test_TL9_a_line_of_only_extra_words_comes_back_whole():
    assert lines().complete_line("could then", extra=lines().CUT_DANGLING) == "could then"
    assert lines().tidy_line("would", extra=lines().CUT_DANGLING) == "would"


def test_TL9_a_long_line_cut_on_could_loses_that_word():
    text = MARKET + " could ever reach the end of the road"
    assert cc(text) == MARKET + " could"
    assert yt(text) == MARKET


def test_TL9_a_long_line_cut_on_then_loses_that_word_and_the_default_dangling_word_before_it():
    text = MARKET + " so then they reach the end of the road"
    assert cc(text) == MARKET + " so then"
    assert yt(text) == MARKET


def test_TL9_a_long_line_cut_on_then_alone_loses_it():
    text = MARKET + " then they reach the end of the road"
    assert cc(text) == MARKET + " then"
    assert yt(text) == MARKET


def test_TL9_a_clause_cut_that_ends_on_a_cut_word_loses_it():
    base = "The host explains how products win in every market they could"
    text = base + ", then asks which of them ever win against a giant"
    assert len(base) <= 69 < len(text)
    assert cc(text) == base
    assert yt(text) == "The host explains how products win in every market they"


def test_TL9_a_short_line_ending_on_could_or_then_is_not_cut_and_keeps_the_word():
    for text in (MARKET + " could", MARKET + " so then", MARKET + " then"):
        assert len(text) <= 69
        assert yt(text) == text, text


def test_TL9_a_line_of_exactly_69_characters_ending_in_a_cut_word_keeps_it():
    text = MARKET + " so then"
    assert len(text) == 69
    assert yt(text) == text


def test_TL9_a_short_line_ending_in_would_keeps_it_through_youtube_title():
    assert yt("Nobody thought he would.").rstrip(".") == "Nobody thought he would"
    assert yt("Nobody thought he would.\n\n#podcast").rstrip(".") == "Nobody thought he would"


@pytest.mark.parametrize("text", [
    MARKET + " could ever reach the end of the road",
    MARKET + " so then they reach the end of the road",
    "The host explains how products win in every market they could, then asks which of them ever win against a giant",
])
def test_TL9_a_title_that_lost_a_cut_word_is_still_a_fixed_point_of_the_default_tidy_line(text):
    out = yt(text)
    assert lines().tidy_line(out) == out
    assert len(out) <= 69


# ======================================================================== TL8 Instagram caption first line
def _post_build_caption():
    return importlib.import_module("autoclip.post.captions").build_caption


def build_post_side(campaign, hook, topical, platform="instagram"):
    """Adapter onto A5: build_caption(caption: str, hashtags: list[str], *, limit=None, max_len=2200) -> str.
    The first line of `caption` is the hook line; a mention line and a hashtag line sit under it."""
    from test_caption import Out

    caption = hook + "\n\n@acmepod\n#acme " + " ".join(topical)
    text = _post_build_caption()(caption, ["#acme"] + list(topical))
    assert isinstance(text, str)
    return Out(text, re.findall(r"#\w+", text), "")


BUILDERS = {"clip_side": build_clip_side, "post_side": build_post_side}


@pytest.fixture(params=sorted(BUILDERS))
def builder(request):
    return BUILDERS[request.param]


def ig_campaign():
    return make_campaign(required_tags=["#acme"], required_mentions=["@acmepod"])


def caption_hook(builder, caption):
    return first_line(caption) if builder is build_clip_side else caption.split("\n", 1)[0]


def test_TL8_a_hook_ending_on_a_dangling_word_loses_it_in_the_first_line(builder):
    c = ig_campaign()
    out = builder(c, HOOK + " and", GOOD_TAGS[:5])
    ref = builder(c, HOOK, GOOD_TAGS[:5])
    assert out.caption_text.split("\n")[0].rstrip(".") == ref.caption_text.split("\n")[0].rstrip(".")


def test_TL8_every_line_after_the_first_is_unchanged_by_the_tidy(builder):
    c = ig_campaign()
    out = builder(c, HOOK + " because", GOOD_TAGS[:5])
    ref = builder(c, HOOK, GOOD_TAGS[:5])
    assert out.caption_text.split("\n")[1:] == ref.caption_text.split("\n")[1:]
    assert out.hashtags == ref.hashtags


def test_TL8_a_hook_with_a_repeated_label_loses_the_repeat(builder):
    c = ig_campaign()
    out = builder(c, TYR, GOOD_TAGS[:4])
    assert caption_hook(builder, out.caption_text).rstrip(".") == TYR_CLEAN.rstrip(".")


def test_TL8_the_live_cut_summaries_make_complete_first_lines(builder):
    c = ig_campaign()
    assert caption_hook(builder, builder(c, BECAUSE, GOOD_TAGS[:4]).caption_text).rstrip(".") == BECAUSE_CLEAN
    assert caption_hook(builder, builder(c, RIFF, GOOD_TAGS[:4]).caption_text).rstrip(".") == RIFF_CLEAN


def test_TL8_a_complete_hook_keeps_its_first_line_and_the_hashtag_line_under_it(builder):
    c = ig_campaign()
    out = builder(c, HOOK, GOOD_TAGS[:5])
    assert caption_hook(builder, out.caption_text).rstrip(".") == HOOK
    assert any(line.lstrip().startswith("#") for line in out.caption_text.split("\n")[1:])


def test_TL8_a_question_mark_hook_keeps_its_mark(builder):
    c = ig_campaign()
    out = builder(c, "Why does everyone replay this part?", GOOD_TAGS[:4])
    assert caption_hook(builder, out.caption_text) == "Why does everyone replay this part?"


def test_TL8_required_mentions_and_tags_are_unchanged_by_the_tidy(builder):
    c = ig_campaign()
    out = builder(c, HOOK + " and", GOOD_TAGS[:5])
    ref = builder(c, HOOK, GOOD_TAGS[:5])
    assert "@acmepod" in out.caption_text.lower() and "acme" in out.tags
    assert out.tags == ref.tags


# ---- direct post-side calls (A5 signature)
def test_TL8_post_side_direct_a_dangling_first_line_loses_its_dangling_word():
    out = _post_build_caption()("Nobody expected this drop and\n\n#music #newmusic", ["#music", "#newmusic"])
    lines_out = out.split("\n")
    assert lines_out[0].rstrip(".") == "Nobody expected this drop"
    assert "#music" in out and "#newmusic" in out


def test_TL8_post_side_direct_a_complete_question_hook_keeps_its_mark_and_the_hashtags():
    out = _post_build_caption()("Why does everyone replay this part?\n\n#music #newmusic", ["#music", "#newmusic"])
    assert out.split("\n")[0] == "Why does everyone replay this part?"
    assert "#music" in out and "#newmusic" in out


def test_TL8_post_side_direct_only_the_first_line_differs_from_the_clean_hook():
    fn = _post_build_caption()
    tags = ["#music", "#newmusic"]
    dirty = fn(f"{HOOK} and\n\n@acmepod\n#music #newmusic", tags).split("\n")
    clean = fn(f"{HOOK}\n\n@acmepod\n#music #newmusic", tags).split("\n")
    assert dirty[1:] == clean[1:]
    assert dirty[0].rstrip(".") == clean[0].rstrip(".")


def test_TL8_post_side_direct_the_live_tyr_line_loses_its_repeat():
    out = _post_build_caption()(TYR + "\n\n#gaming", ["#gaming"])
    assert out.split("\n")[0].rstrip(".") == TYR_CLEAN.rstrip(".")
