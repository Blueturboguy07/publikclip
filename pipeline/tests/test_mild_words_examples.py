"""Example tests for mild-word masking (MW1 to MW8) in the clipping engine.

Derived strictly from rules MW1 to MW8 in docs/INVARIANTS.md and public APIs.
"""

from __future__ import annotations

import importlib.util
import json
import re
import struct
import subprocess
import wave
from pathlib import Path
import sys
import types
from typing import Any

import numpy as np
import pytest

try:
    import cv2  # noqa: F401
except ModuleNotFoundError:
    sys.modules.setdefault("cv2", types.ModuleType("cv2"))

from publikclip_pipeline import mild_words
from publikclip_pipeline.autoclip_profile import (
    cards,
    headline,
    originality,
    render as ac_render,
    retention,
    screen_plan,
    speech_captions,
    stage as ac_stage,
)
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile import accents
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.config import Settings
from publikclip_pipeline.edits import auto_replay, render_clip, store as edit_store, timeline as tl
from publikclip_pipeline.render import ffmpeg_bin

ENG_ROOT = Path(__file__).resolve().parents[2]
SHIP_ROOT = Path(__file__).resolve().parents[3]
BUNDLED_FONTS = ("Anton-Regular.ttf", "ArchivoBlack-Regular.ttf", "Inter-Bold.ttf")


def _git_common_parent(repo_root: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            common = Path(res.stdout.strip())
            if not common.is_absolute():
                common = (repo_root / common).resolve()
            else:
                common = common.resolve()
            return common.parent.parent
    except Exception:
        pass
    return None


def _load_bot_mild_words():
    """Load the sibling bot mild_words module for MW7 agreement checks."""
    import os

    rel = Path("autoclip") / "src" / "autoclip" / "mild_words.py"
    env_override = os.environ.get("PUBLIKCLIP_BOT_MILD_WORDS", "").strip()
    candidates: list[Path] = []
    if env_override:
        ep = Path(env_override)
        candidates.append(ep if ep.is_file() else ep / rel)

    roots: list[Path] = []
    for r in (SHIP_ROOT, ENG_ROOT.parent, _git_common_parent(ENG_ROOT), Path.home()):
        if r is not None and r.is_dir() and r not in roots:
            roots.append(r)

    preferred = ("bot-1228", "mild-tests-bot", "bot-all", "bot-mkts", "publikclip-ops-main", "publikclip-ops")
    for root in roots:
        for name in preferred:
            candidates.append(root / name / rel)
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and child.name not in preferred:
                    candidates.append(child / rel)
        except OSError:
            pass

    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("_bot_mild_words_mw7", path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    pytest.skip("sibling bot mild_words.py not present alongside engine checkout")


def _dialogue_lines(ass_text: str) -> list[str]:
    return [line for line in ass_text.splitlines() if line.startswith("Dialogue:")]


def _dialogue_plain_text(line: str) -> str:
    parts = line.split(",", 8)
    raw = parts[8] if len(parts) >= 9 else ""
    if "\\p1" in raw:
        return ""
    no_tags = re.sub(r"\{[^}]*\}", "", raw)
    return no_tags.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ").strip()


def _dialogue_times(ass_text: str, layer: str | None = None) -> list[tuple[str, str]]:
    out = []
    for line in _dialogue_lines(ass_text):
        parts = line.split(",", 9)
        if layer is not None and parts[0].strip() != f"Dialogue: {layer}":
            continue
        out.append((parts[1], parts[2]))
    return out


def _ttf_has_codepoint(ttf_path: Path, codepoint: int) -> bool:
    """Parse TrueType/OpenType cmap table directly and check glyph ID > 0 for codepoint."""
    data = ttf_path.read_bytes()
    num_tables = struct.unpack_from(">H", data, 4)[0]
    cmap_offset = None
    for i in range(num_tables):
        off = 12 + i * 16
        tag = data[off : off + 4]
        if tag == b"cmap":
            cmap_offset = struct.unpack_from(">I", data, off + 8)[0]
            break
    if cmap_offset is None:
        return False
    num_subtables = struct.unpack_from(">H", data, cmap_offset + 2)[0]
    for i in range(num_subtables):
        sub_rec = cmap_offset + 4 + i * 8
        sub_off = cmap_offset + struct.unpack_from(">I", data, sub_rec + 4)[0]
        fmt = struct.unpack_from(">H", data, sub_off)[0]
        if fmt == 4:
            seg_count = struct.unpack_from(">H", data, sub_off + 6)[0] // 2
            end_codes_off = sub_off + 14
            start_codes_off = end_codes_off + 2 * seg_count + 2
            id_delta_off = start_codes_off + 2 * seg_count
            id_range_off = id_delta_off + 2 * seg_count
            for s in range(seg_count):
                end_c = struct.unpack_from(">H", data, end_codes_off + 2 * s)[0]
                start_c = struct.unpack_from(">H", data, start_codes_off + 2 * s)[0]
                if start_c <= codepoint <= end_c:
                    delta = struct.unpack_from(">h", data, id_delta_off + 2 * s)[0]
                    rng_pos = id_range_off + 2 * s
                    rng = struct.unpack_from(">H", data, rng_pos)[0]
                    if rng == 0:
                        gid = (codepoint + delta) & 0xFFFF
                    else:
                        g_off = rng_pos + rng + 2 * (codepoint - start_c)
                        gid = struct.unpack_from(">H", data, g_off)[0]
                        if gid != 0:
                            gid = (gid + delta) & 0xFFFF
                    if gid != 0:
                        return True
        elif fmt == 12:
            n_groups = struct.unpack_from(">I", data, sub_off + 12)[0]
            for g in range(n_groups):
                g_off = sub_off + 16 + g * 12
                start_c, end_c, start_gid = struct.unpack_from(">III", data, g_off)
                if start_c <= codepoint <= end_c:
                    if start_gid + (codepoint - start_c) != 0:
                        return True
    return False


# ---------------------------------------------------------------------------
# MW1: Defaults, slur-always masking, swear gating by mask_swears
# ---------------------------------------------------------------------------

def test_mw1_autoclip_options_default_and_json_roundtrip():
    opts = AutoclipOptions()
    assert opts.mask_swears is True
    assert AutoclipOptions.from_json(opts.to_json()).mask_swears is True

    opts_off = AutoclipOptions(mask_swears=False)
    assert opts_off.mask_swears is False
    assert AutoclipOptions.from_json(opts_off.to_json()).mask_swears is False


def test_mw1_settings_default_and_json_roundtrip():
    cfg = Settings()
    assert cfg.mask_swears is True
    assert Settings.from_json(cfg.to_json()).mask_swears is True

    cfg_off = Settings(mask_swears=False)
    assert cfg_off.mask_swears is False
    assert cfg_off.to_json().get("mask_swears") is False
    assert Settings.from_json(cfg_off.to_json()).mask_swears is False
    assert Settings.from_json({"mask_swears": False}).mask_swears is False


def test_mw1_mask_turned_off_still_masks_slurs_and_keeps_swears():
    sentence = "Bro that fucking nigga really hit the craziest shit on stream"
    masked_on = mild_words.mask_text(sentence, mask_swears=True)
    masked_off = mild_words.mask_text(sentence, mask_swears=False)

    assert "fucking" not in masked_on.lower()
    assert "nigga" not in masked_on.lower()
    assert "shit" not in masked_on.lower()
    assert "f**king" in masked_on.lower()
    assert "sh*t" in masked_on.lower()

    # mask_swears=False: slurs MUST still be masked, strong swears stay verbatim.
    assert "nigga" not in masked_off.lower()
    assert "n***a" in masked_off.lower() or "n****" in masked_off.lower()
    assert "fucking" in masked_off
    assert "shit" in masked_off


def test_mw1_hashtags_mask_swears_off_keeps_swears_masks_slurs():
    """MW1 inside hashtags: strong swears stay untouched when mask_swears=False (whole, underscore, camel), slurs stay masked; all masked when True."""
    swear_tags = [
        ("#fucking", "fucking"),
        ("#shit", "shit"),
        ("#bitch", "bitch"),
        ("#so_fucking_wild", "fucking"),
        ("#no_shit_bro", "shit"),
        ("#wild_bitch_energy", "bitch"),
        ("#SoFuckingWild", "fucking"),
        ("#NoShitBro", "shit"),
        ("#TotalBitchMove", "bitch"),
    ]
    slur_tags = [
        ("#nigga", "nigga"),
        ("#niggas", "niggas"),
        ("#faggot", "faggot"),
        ("#retard", "retard"),
        ("#so_nigga_wild", "nigga"),
        ("#no_faggot_zone", "faggot"),
        ("#real_retard_take", "retard"),
        ("#SoNiggaWild", "nigga"),
        ("#NoFaggotZone", "faggot"),
        ("#BigRetardTake", "retard"),
    ]

    # mask_swears=False: every strong-swear hashtag form stays completely untouched.
    for tag, raw in swear_tags:
        assert mild_words.mask_text(tag, mask_swears=False) == tag
        assert mild_words.mask_text(f"Watch {tag} now", mask_swears=False) == f"Watch {tag} now"
        assert mild_words.has_masked_word(tag, mask_swears=False) is False
        w_out = mild_words.mask_words([ass_mod.Word(tag, 0.0, 0.4)], mask_swears=False)
        assert w_out[0].text == tag

    # mask_swears=False: every slur hashtag form is STILL masked.
    for tag, raw in slur_tags:
        got = mild_words.mask_text(tag, mask_swears=False)
        assert got.startswith("#") and "*" in got and raw not in got.lower(), f"unmasked slur tag: {tag} -> {got!r}"
        got_line = mild_words.mask_text(f"Watch {tag} now", mask_swears=False)
        assert raw not in got_line.lower() and "*" in got_line
        assert mild_words.has_masked_word(tag, mask_swears=False) is True
        w_out = mild_words.mask_words([ass_mod.Word(tag, 0.0, 0.4)], mask_swears=False)
        assert w_out[0].text == got

    # Mixed hashtag with both strong swear and slur: mask_swears=False keeps swear and masks slur; True masks both.
    for mixed_tag, swear_part, slur_part in [
        ("#so_fucking_nigga_wild", "fucking", "nigga"),
        ("#SoFuckingNiggaWild", "fucking", "nigga"),
    ]:
        off = mild_words.mask_text(mixed_tag, mask_swears=False)
        assert off.startswith("#") and "*" in off
        assert swear_part in off.lower(), f"swear should stay untouched with mask_swears=False: {off!r}"
        assert slur_part not in off.lower(), f"slur must be masked with mask_swears=False: {off!r}"
        on = mild_words.mask_text(mixed_tag, mask_swears=True)
        assert on.startswith("#") and "*" in on
        assert swear_part not in on.lower() and slur_part not in on.lower()

    # mask_swears=True: ALL strong-swear and slur hashtags in all 3 forms are masked.
    for tag, raw in swear_tags + slur_tags:
        got = mild_words.mask_text(tag, mask_swears=True)
        assert got.startswith("#") and "*" in got and raw not in got.lower(), f"unmasked tag with mu=True: {tag} -> {got!r}"
        assert mild_words.has_masked_word(tag, mask_swears=True) is True
        w_out = mild_words.mask_words([ass_mod.Word(tag, 0.0, 0.4)], mask_swears=True)
        assert w_out[0].text == got

    # Finished ASS captions honor mask_swears=False vs True on all 3 hashtag forms.
    cap_words = [
        ass_mod.Word("#fucking", 0.0, 0.3),
        ass_mod.Word("#so_fucking_wild", 0.3, 0.6),
        ass_mod.Word("#SoFuckingWild", 0.6, 0.9),
        ass_mod.Word("#SoNiggaWild", 0.9, 1.2),
    ]
    ass_off = ass_mod.build_ass(cap_words, [], preset_name="classic", mask=True, mask_swears=False)
    plain_off = " ".join(_dialogue_plain_text(l) for l in _dialogue_lines(ass_off))
    assert "#fucking" in plain_off and "#so_fucking_wild" in plain_off and "#SoFuckingWild" in plain_off
    assert "nigga" not in plain_off.lower()

    ass_on = ass_mod.build_ass(cap_words, [], preset_name="classic", mask=True, mask_swears=True)
    plain_on = " ".join(_dialogue_plain_text(l) for l in _dialogue_lines(ass_on))
    assert "fucking" not in plain_on.lower() and "nigga" not in plain_on.lower()


# ---------------------------------------------------------------------------
# MW2: Real streamer sentence as word-timed speech in finished ASS subtitle file
# ---------------------------------------------------------------------------

def test_mw2_and_mw6_streamer_sentence_in_finished_ass_and_unchanged_timings():
    raw_tokens = [
        ("Chat,", 0.10, 0.35),
        ("no", 0.36, 0.52),
        ("fucking", 0.53, 0.89),
        ("way", 0.90, 1.12),
        ("these", 1.14, 1.38),
        ("niggas", 1.40, 1.78),
        ("just", 1.80, 2.02),
        ("pulled", 2.04, 2.34),
        ("that", 2.35, 2.55),
        ("shit", 2.56, 2.88),
        ("off!", 2.90, 3.22),
    ]
    words = [ass_mod.Word(t, s, e, emphasized=(t == "fucking")) for t, s, e in raw_tokens]

    # Direct mask_words check: exact count, exact timestamps, exact mask shape.
    masked_words = mild_words.mask_words(words, mask_swears=True)
    assert len(masked_words) == len(words)
    for orig, m in zip(words, masked_words):
        assert m.start == orig.start
        assert m.end == orig.end
        assert m.emphasized == orig.emphasized
    assert masked_words[2].text == "f**king"
    assert masked_words[5].text == "n****s"
    assert masked_words[9].text == "sh*t"

    # Finished ASS file via build_ass: masked text, identical timestamps, intact ASS tags.
    ass_masked = ass_mod.build_ass(words, [], preset_name="classic", mask=True, mask_swears=True)
    ass_raw = ass_mod.build_ass(words, [], preset_name="classic", mask=False)
    assert _dialogue_times(ass_masked) == _dialogue_times(ass_raw)

    plain_all = " ".join(_dialogue_plain_text(line) for line in _dialogue_lines(ass_masked))
    assert "fucking" not in plain_all.lower()
    assert "niggas" not in plain_all.lower()
    assert "shit" not in plain_all.lower()
    assert "f**king" in plain_all.lower()
    assert "n****s" in plain_all.lower()
    assert "sh*t" in plain_all.lower()

    # With mask_swears=False in build_ass: slurs still masked, swears kept, timings unchanged.
    ass_slur_only = ass_mod.build_ass(words, [], preset_name="classic", mask=True, mask_swears=False)
    assert _dialogue_times(ass_slur_only) == _dialogue_times(ass_raw)
    plain_slur_only = " ".join(_dialogue_plain_text(line) for line in _dialogue_lines(ass_slur_only))
    assert "niggas" not in plain_slur_only.lower()
    assert "n****s" in plain_slur_only.lower()
    assert "fucking" in plain_slur_only.lower()
    assert "shit" in plain_slur_only.lower()


def test_mw2_creator_mask_shape_casing_punctuation_and_idempotence():
    cases = [
        ("niggas", "n****s"),
        ("fuck", "f**k"),
        ("shit", "sh*t"),
        ("fuuuck", "f****k"),
        ("FUCK!", "F**K!"),
        ("Shit's", "Sh*t's"),
        ("(fuck),", "(f**k),"),
        ("fucking", "f**king"),
    ]
    for raw, expected in cases:
        got = mild_words.mask_text(raw, mask_swears=True)
        assert got == expected, f"input={raw!r} expected={expected!r} actual={got!r}"
        assert len(got) == len(raw)
        assert mild_words.mask_text(got, mask_swears=True) == got


def test_mw1_mw2_leetspeak_and_stretched_spellings():
    must_mask = [
        "fuuuck",
        "fuuuuucking",
        "shiiit",
        "sh1t",
        "b1tch",
        "n1gga",
        "f4ggot",
        "a$$hole",
        "f@ggot",
        "c0cksucker",
    ]
    for tok in must_mask:
        got = mild_words.mask_text(tok, mask_swears=True)
        assert got != tok and "*" in got, f"expected leet/stretched token to mask: input={tok!r} actual={got!r}"
        assert len(got) == len(tok)
        assert got[0] == tok[0]
        assert mild_words.mask_text(got, mask_swears=True) == got

    # Shorter ordinary words must NOT match under run-length dominance.
    for short_safe in ("as", "con", "niger", "nigeria", "bit", "sit"):
        got = mild_words.mask_text(short_safe, mask_swears=True)
        assert got == short_safe, f"short safe word wrongly masked: input={short_safe!r} actual={got!r}"


# ---------------------------------------------------------------------------
# MW3: Zero false positives on safe words, names, and protected spans
# ---------------------------------------------------------------------------

def test_mw3_safe_names_ordinary_words_and_mild_words():
    safe_inputs = [
        "damn",
        "hell",
        "crap",
        "Scunthorpe",
        "class",
        "assassin",
        "snigger",
        "niggle",
        "cocktail",
        "Essex",
        "raccoon",
        "shiitake",
        "Nigeria",
        "Niger",
        "Dick Cheney spoke at the summit",
        "We read Moby Dick in English class",
        "Uncle Dick brought shiitake mushrooms from Scunthorpe",
        "Dick Van Dyke starred in the classic film",
        "She graduated magna cum laude from Essex",
        "Damn, what the hell is this crap in class?",
    ]
    for s in safe_inputs:
        for mu in (True, False):
            got = mild_words.mask_text(s, mask_swears=mu)
            assert got == s, f"false positive for input={s!r} mu={mu}: actual={got!r}"


def test_mw3_protected_spans_ass_html_urls_emails_handles_and_keep_exact():
    text = (
        r"{\an8\fnAnton\c&H00FFFFFF&}Check https://fuck.example.com/shit "
        r"email bitch@example.org or @fuckingshow <span data-id='shit'>safe</span>\NNext line\h"
        r"and exact campaign phrase #FuckTheNoise plus Official Shit Show."
    )
    keep = ("#FuckTheNoise", "Official Shit Show")
    got = mild_words.mask_text(text, mask_swears=True, keep_exact=keep)
    assert got == text, f"protected span modified: expected={text!r} actual={got!r}"

    # An unprotected swear outside those spans in the same string MUST still be masked.
    mixed = text + " totally fucking wild"
    got_mixed = mild_words.mask_text(mixed, mask_swears=True, keep_exact=keep)
    assert got_mixed.startswith(text)
    assert "fucking" not in got_mixed[len(text):]
    assert "f**king" in got_mixed[len(text):]


def test_mw3_keep_exact_hashtag_immediately_after_ass_newline():
    """MW3: both \\N and k in K are protected spans in P(t, K), even when adjacent."""
    raw = r"Line one\N#FuckTheNoise"
    got = mild_words.mask_text(raw, mask_swears=True, keep_exact=("#FuckTheNoise",))
    assert got == raw, f"input={raw!r} expected={raw!r} actual={got!r}"


def test_mw3_exact_campaign_phrase_multiple_occurrences_in_captions():
    """Rule 1 (MW3): multi-word exact campaign phrase stays verbatim on 2nd and 3rd occurrences in captions."""
    phrase = "Official Shit Show"
    keep = (phrase,)

    # Two occurrences spread over caption words with other swears and slurs in between.
    two_tokens = [
        "Welcome", "to", "Official", "Shit", "Show", "bro", "fucking",
        "crazy", "niggas", "watch", "Official", "Shit", "Show", "now!",
    ]
    two_words = [
        ass_mod.Word(tok, round(i * 0.25, 2), round(i * 0.25 + 0.20, 2))
        for i, tok in enumerate(two_tokens)
    ]
    out_two = mild_words.mask_words(two_words, mask_swears=True, keep_exact=keep)
    assert [w.text for w in out_two] == [
        "Welcome", "to", "Official", "Shit", "Show", "bro", "f**king",
        "crazy", "n****s", "watch", "Official", "Shit", "Show", "now!",
    ]
    assert [(w.start, w.end) for w in out_two] == [(w.start, w.end) for w in two_words]

    # Three occurrences spread over caption words, including case variation and trailing punctuation.
    three_tokens = [
        "Yo", "Official", "Shit", "Show", "is", "fucking", "live,",
        "official", "shit", "show", "for", "these", "niggas,",
        "Official", "Shit", "Show!", "bullshit",
    ]
    three_words = [
        ass_mod.Word(tok, round(i * 0.25, 2), round(i * 0.25 + 0.20, 2))
        for i, tok in enumerate(three_tokens)
    ]
    out_three = mild_words.mask_words(three_words, mask_swears=True, keep_exact=keep)
    assert [w.text for w in out_three] == [
        "Yo", "Official", "Shit", "Show", "is", "f**king", "live,",
        "official", "shit", "show", "for", "these", "n****s,",
        "Official", "Shit", "Show!", "bullsh*t",
    ]
    assert [(w.start, w.end) for w in out_three] == [(w.start, w.end) for w in three_words]

    # Check in finished ASS subtitle file (build_ass) AND in speech_captions.chunk.
    ass_doc = ass_mod.build_ass(three_words, [], preset_name="classic", mask=True, mask_swears=True, keep_exact=keep)
    ass_raw = ass_mod.build_ass(three_words, [], preset_name="classic", mask=False)
    assert _dialogue_times(ass_doc) == _dialogue_times(ass_raw)
    chunk_texts: list[str] = []
    for line in _dialogue_lines(ass_doc):
        txt = _dialogue_plain_text(line)
        if not chunk_texts or chunk_texts[-1] != txt:
            chunk_texts.append(txt)
    plain = " ".join(chunk_texts)
    assert len(re.findall(r"official shit show", plain, flags=re.IGNORECASE)) == 3, plain
    assert "fucking" not in plain.lower() and "f**king" in plain.lower()
    assert "niggas" not in plain.lower() and "n****s" in plain.lower()
    assert "bullshit" not in plain.lower() and "bullsh*t" in plain.lower()

    dict_words = [{"text": w.text, "start": w.start, "end": w.end, "speaker": 0} for w in three_words]
    caps = speech_captions.chunk(dict_words, total=5.0, mask=True, mask_swears=True, keep_exact=keep)
    flat = [w for c in caps for w in c.words]
    assert [w["text"] for w in flat] == [w.text for w in out_three]
    assert [(w["start"], w["end"]) for w in flat] == [(w.start, w.end) for w in three_words]

    # Slur-bearing multi-word exact phrase also stays verbatim across 3 occurrences for both mu=True and mu=False.
    slur_phrase = "Real Nigga Hours"
    slur_tokens = [
        "Real", "Nigga", "Hours", "that", "nigga", "went",
        "Real", "Nigga", "Hours", "and", "faggot", "lost",
        "Real", "Nigga", "Hours",
    ]
    slur_words = [ass_mod.Word(tok, round(i * 0.2, 2), round(i * 0.2 + 0.15, 2)) for i, tok in enumerate(slur_tokens)]
    for mu in (True, False):
        got_s = mild_words.mask_words(slur_words, mask_swears=mu, keep_exact=(slur_phrase,))
        assert [w.text for w in got_s] == [
            "Real", "Nigga", "Hours", "that", "n****", "went",
            "Real", "Nigga", "Hours", "and", "f****t", "lost",
            "Real", "Nigga", "Hours",
        ]


def test_mw3_keep_exact_nested_song_title_and_inner_phrase_both_orders_once_and_repeated():
    """keep_exact (1a): real song title with swear + shorter inner phrase, in both orders, once and repeated."""
    song = "I Don't Give A Fuck"
    inner = "Give A Fuck"
    song2 = "Fuck Tha Police"
    inner2 = "Tha Police"

    for keep in ((song, inner), (inner, song)):
        # Once in the text, with unprotected strong swears and slurs outside.
        once = f"Now playing {song}, that fucking beat is crazy shit bro nigga"
        got_once = mild_words.mask_text(once, mask_swears=True, keep_exact=keep)
        assert song in got_once, f"nested song title corrupted with keep={keep}: {got_once!r}"
        assert "fucking" not in got_once.lower() and "f**king" in got_once.lower()
        assert "shit" not in got_once.lower() and "sh*t" in got_once.lower()
        assert "nigga" not in got_once.lower() and "n****" in got_once.lower()

        # Repeated in the text (both full title repeated and standalone inner phrase too).
        rep = (
            f"Track one: {song}! Fucking fire. "
            f"Chorus says {inner}, bullshit haters, then {song} again, bitch!"
        )
        got_rep = mild_words.mask_text(rep, mask_swears=True, keep_exact=keep)
        assert got_rep.count(song) == 2, f"expected 2 full song titles with keep={keep}: {got_rep!r}"
        assert got_rep.count(inner) == 3, f"expected 3 inner phrase occurrences with keep={keep}: {got_rep!r}"
        assert "fucking" not in got_rep.lower() and "f**king" in got_rep.lower()
        assert "bullshit" not in got_rep.lower() and "bullsh*t" in got_rep.lower()
        assert "bitch" not in got_rep.lower() and "b***h" in got_rep.lower()

    # Inner prefix ending strictly BEFORE the outer title's trailing swear (both orders).
    inner_prefix = "Don't Give"
    for keep in ((song, inner_prefix), (inner_prefix, song)):
        text = f"Queue {song} now, fucking wild, repeat {inner_prefix} and {song}, shit!"
        got = mild_words.mask_text(text, mask_swears=True, keep_exact=keep)
        assert got.count(song) == 2, f"inner prefix shrunk outer span with keep={keep}: {got!r}"
        assert "fucking" not in got.lower() and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    # Second song title where the swear is in the outer prefix and the inner phrase is a suffix.
    for keep in ((song2, inner2), (inner2, song2)):
        text = f"Classic {song2}, fucking loud, replay {song2} and {inner2} now, shit!"
        got = mild_words.mask_text(text, mask_swears=True, keep_exact=keep)
        assert got.count(song2) == 2, f"outer prefix swear masked with keep={keep}: {got!r}"
        assert "fucking" not in got.lower() and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    # Multi-word exact song title wrapped across ASS \\N line break stays untouched while outside swears are masked.
    wrapped = r"Now playing I Don't\NGive A Fuck and fucking shit"
    got_wrap = mild_words.mask_text(wrapped, mask_swears=True, keep_exact=(song, inner_prefix))
    assert r"I Don't\NGive A Fuck" in got_wrap, f"ASS \\N wrapped exact title broken: {got_wrap!r}"
    assert "fucking" not in got_wrap.lower() and "shit" not in got_wrap.lower()

    # Single-word exact keep_exact still respects word boundaries (does not un-mask outside inflections/compounds).
    got_wb = mild_words.mask_text("Say fuck here, not fucking or motherfucker!", mask_swears=True, keep_exact=("fuck",))
    assert "Say fuck here," in got_wb
    assert "fucking" not in got_wb.lower() and "motherfucker" not in got_wb.lower()


def test_mw3_keep_exact_partial_overlap_touching_and_inside_handle_link_hashtag():
    """keep_exact (1b): partly overlapping, touching, and phrases inside handle, link, or hashtag."""
    # Partly overlapping phrases (in both orders), once and repeated.
    p1, p2 = "Official Fucking Show", "Fucking Show Tonight"
    q1, q2 = "Fuck The Crowd", "The Crowd Bitch"
    for keep_p in ((p1, p2), (p2, p1)):
        line = "Watch Official Fucking Show Tonight, fucking wild, Official Fucking Show Tonight, shit!"
        got = mild_words.mask_text(line, mask_swears=True, keep_exact=keep_p)
        assert got.count("Official Fucking Show Tonight") == 2, f"partial overlap broken for {keep_p}: {got!r}"
        assert got.lower().count("fucking") == 2 and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    for keep_q in ((q1, q2), (q2, q1)):
        line = "Chant Fuck The Crowd Bitch while fucking haters talk shit!"
        got = mild_words.mask_text(line, mask_swears=True, keep_exact=keep_q)
        assert "Fuck The Crowd Bitch" in got, f"two-sided partial overlap broken for {keep_q}: {got!r}"
        assert "fucking" not in got.lower() and "f**king" in got.lower()
        assert "shit" not in got.lower() and "sh*t" in got.lower()

    # Touching phrases (zero gap and single-space gap), both orders.
    for keep_t in (("FuckOne", "ShitTwo"), ("ShitTwo", "FuckOne")):
        got = mild_words.mask_text("Drop FuckOneShitTwo right now, fucking bitch!", mask_swears=True, keep_exact=keep_t)
        assert "FuckOneShitTwo" in got, f"zero-gap touching phrases broken: {got!r}"
        assert "fucking" not in got.lower() and "bitch" not in got.lower()

    for keep_ts in (("Fuck One", "Shit Two"), ("Shit Two", "Fuck One")):
        got = mild_words.mask_text("Say Fuck One Shit Two then fucking bitch!", mask_swears=True, keep_exact=keep_ts)
        assert "Fuck One Shit Two" in got, f"space-touching phrases broken: {got!r}"
        assert "fucking" not in got.lower() and "bitch" not in got.lower()

    # Phrases sitting inside a handle, link, or hashtag (with nested phrase too), outside swears still masked.
    nested_keep = ("FuckThaPolice", "ThaPolice")
    for keep_h in (nested_keep, tuple(reversed(nested_keep))):
        # Inside handle
        got_handle = mild_words.mask_text(
            "Follow @FuckThaPoliceOfficial and @bitch_dj and fucking watch shit",
            mask_swears=True,
            keep_exact=keep_h,
        )
        assert "@FuckThaPoliceOfficial" in got_handle and "@bitch_dj" in got_handle, f"phrase inside handle broken: {got_handle!r}"
        assert "fucking" not in got_handle.lower() and "shit" not in got_handle.lower()

        # Inside link
        got_link = mild_words.mask_text(
            "Open https://music.example.com/fuck/FuckThaPolice/live and fucking play shit",
            mask_swears=True,
            keep_exact=keep_h,
        )
        assert "https://music.example.com/fuck/FuckThaPolice/live" in got_link, f"phrase inside link broken: {got_link!r}"
        assert "fucking" not in got_link.lower() and "shit" not in got_link.lower()

        # Whole exact hashtag (with or without leading # in keep_exact) stays untouched while outside #shit is masked.
        got_tag = mild_words.mask_text(
            "Post #FuckThaPolice and #fuckthapolice and fucking #shit",
            mask_swears=True,
            keep_exact=(*keep_h, "#FuckThaPolice"),
        )
        assert "#FuckThaPolice" in got_tag and "#fuckthapolice" in got_tag, f"whole hashtag broken: {got_tag!r}"
        assert "fucking" not in got_tag.lower() and "#shit" not in got_tag.lower()


def test_mw3_keep_exact_overlaps_through_mask_words_and_ass_captions():
    """keep_exact (3): nested, partial, touching, repeated, and handle/link/hashtag phrases split across caption words and ASS."""
    keep_orders = [
        (
            "I Don't Give A Fuck",
            "Give A Fuck",
            "Don't Give",
            "Official Fucking Show",
            "Fucking Show Tonight",
            "Fuck One",
            "Shit Two",
            "FuckThaPolice",
            "ThaPolice",
        ),
        (
            "Give A Fuck",
            "Don't Give",
            "I Don't Give A Fuck",
            "Fucking Show Tonight",
            "Official Fucking Show",
            "Shit Two",
            "Fuck One",
            "ThaPolice",
            "FuckThaPolice",
        ),
    ]
    raw_tokens = [
        "Play", "I", "Don't", "Give", "A", "Fuck",
        "bro", "fucking", "crazy",
        "I", "Don't", "Give", "A", "Fuck",
        "live", "shit",
        "Official", "Fucking", "Show", "Tonight",
        "with", "nigga",
        "Fuck", "One", "Shit", "Two",
        "@FuckThaPoliceOfficial", "#FuckThaPolice",
        "bitch",
    ]
    expected_tokens = [
        "Play", "I", "Don't", "Give", "A", "Fuck",
        "bro", "f**king", "crazy",
        "I", "Don't", "Give", "A", "Fuck",
        "live", "sh*t",
        "Official", "Fucking", "Show", "Tonight",
        "with", "n****",
        "Fuck", "One", "Shit", "Two",
        "@FuckThaPoliceOfficial", "#FuckThaPolice",
        "b***h",
    ]
    words = [
        ass_mod.Word(tok, round(i * 0.25, 2), round(i * 0.25 + 0.20, 2))
        for i, tok in enumerate(raw_tokens)
    ]

    for keep in keep_orders:
        got_words = mild_words.mask_words(words, mask_swears=True, keep_exact=keep)
        assert [w.text for w in got_words] == expected_tokens
        assert [(w.start, w.end) for w in got_words] == [(w.start, w.end) for w in words]

        # Finished ASS captions via build_ass preserve all required phrases and timings, masking outside swears/slurs.
        ass_doc = ass_mod.build_ass(words, [], preset_name="classic", mask=True, mask_swears=True, keep_exact=keep)
        ass_raw = ass_mod.build_ass(words, [], preset_name="classic", mask=False)
        assert _dialogue_times(ass_doc) == _dialogue_times(ass_raw)
        chunk_texts: list[str] = []
        for line in _dialogue_lines(ass_doc):
            txt = _dialogue_plain_text(line)
            if not chunk_texts or chunk_texts[-1] != txt:
                chunk_texts.append(txt)
        plain = " ".join(chunk_texts)
        assert plain.count("I Don't Give A Fuck") == 2, plain
        assert "Official Fucking Show Tonight" in plain, plain
        assert "Fuck One Shit Two" in plain, plain
        assert "@FuckThaPoliceOfficial" in plain and "#FuckThaPolice" in plain, plain
        assert "f**king" in plain.lower() and "sh*t" in plain.lower()
        assert "n****" in plain.lower() and "b***h" in plain.lower()

        # speech_captions.chunk agrees on dict word items.
        dict_words = [{"text": w.text, "start": w.start, "end": w.end, "speaker": 0} for w in words]
        caps = speech_captions.chunk(dict_words, total=10.0, mask=True, mask_swears=True, keep_exact=keep)
        flat = [w for c in caps for w in c.words]
        assert [w["text"] for w in flat] == expected_tokens
        assert [(w["start"], w["end"]) for w in flat] == [(w.start, w.end) for w in words]


def test_mw3_keep_exact_whole_tag_stays_while_longer_containing_tag_is_masked():
    """keep_exact protects whole words, handles, and tags: exact #FuckThaPolice stays while longer #FuckThaPoliceLive is masked."""
    keep = ("FuckThaPolice", "ThaPolice", "fuck_tha_police")
    got = mild_words.mask_text(
        "Post #FuckThaPolice #fuck_tha_police #FuckThaPoliceLive #so_fuck_tha_police_live and fucking #shit",
        mask_swears=True,
        keep_exact=keep,
    )
    assert "#FuckThaPolice " in got
    assert "#fuck_tha_police " in got
    assert "#FuckThaPoliceLive" not in got and "#F**kThaPoliceLive" in got
    assert "#so_fuck_tha_police_live" not in got and "#so_f**k_tha_police_live" in got
    assert "fucking" not in got.lower() and "#shit" not in got.lower()

    words = [
        ass_mod.Word("#FuckThaPolice", 0.0, 0.2),
        ass_mod.Word("#FuckThaPoliceLive", 0.2, 0.4),
        ass_mod.Word("#so_fuck_tha_police_live", 0.4, 0.6),
        ass_mod.Word("fucking", 0.6, 0.8),
    ]
    out_w = mild_words.mask_words(words, mask_swears=True, keep_exact=keep)
    assert [w.text for w in out_w] == [
        "#FuckThaPolice",
        "#F**kThaPoliceLive",
        "#so_f**k_tha_police_live",
        "f**king",
    ]


# ---------------------------------------------------------------------------
# MW4: Words split across two caption chunks or line breaks
# ---------------------------------------------------------------------------

def test_mw4_word_split_across_two_caption_chunks_and_timing_unchanged():
    # Build a 5-word sequence where CHUNK_MAX_WORDS=4 puts "fu" at the end of chunk 1
    # and "ck" at the start of chunk 2 (gap = 0.05s <= 0.35s).
    words = [
        ass_mod.Word("Wait", 0.00, 0.25),
        ass_mod.Word("what", 0.26, 0.50),
        ass_mod.Word("the", 0.51, 0.75),
        ass_mod.Word("fu", 0.76, 0.95),
        ass_mod.Word("ck", 1.00, 1.25),
    ]
    chunks_raw = ass_mod.chunk_words(words, max_words=4)
    assert len(chunks_raw) == 2
    assert chunks_raw[0].words[-1].text == "fu"
    assert chunks_raw[1].words[0].text == "ck"

    masked_words = mild_words.mask_words(words, mask_swears=True)
    assert len(masked_words) == len(words)
    for orig, m in zip(words, masked_words):
        assert m.start == orig.start and m.end == orig.end
    assert masked_words[3].text == "f*"
    assert masked_words[4].text == "*k"

    # Check in finished ASS file (build_ass) AND in speech_captions.chunk/dialogues.
    ass_doc = ass_mod.build_ass(words, [], preset_name="classic", mask=True, mask_swears=True)
    ass_raw = ass_mod.build_ass(words, [], preset_name="classic", mask=False)
    assert _dialogue_times(ass_doc) == _dialogue_times(ass_raw)
    plain = " ".join(_dialogue_plain_text(l) for l in _dialogue_lines(ass_doc))
    assert "f*" in plain and "*k" in plain
    assert "fu ck" not in plain.lower()

    # Also test dict words through speech_captions.chunk + dialogues.
    dict_words = [{"text": w.text, "start": w.start, "end": w.end, "speaker": 0} for w in words]
    caps = speech_captions.chunk(dict_words, total=2.0, mask=True, mask_swears=True)
    flat_masked = [w for c in caps for w in c.words]
    assert [w["text"] for w in flat_masked] == ["Wait", "what", "the", "f*", "*k"]
    assert [(w["start"], w["end"]) for w in flat_masked] == [(w.start, w.end) for w in words]


def test_mw4_split_boundaries_gap_punctuation_and_hyphen_linebreaks():
    # Gap > 0.35s should NOT merge.
    far_gap = [ass_mod.Word("fu", 0.0, 0.2), ass_mod.Word("ck", 0.65, 0.9)]
    out_far = mild_words.mask_words(far_gap, mask_swears=True)
    assert [w.text for w in out_far] == ["fu", "ck"]

    # Intervening sentence/clause punctuation should NOT merge.
    punct_split = [ass_mod.Word("fu.", 0.0, 0.2), ass_mod.Word("ck", 0.25, 0.5)]
    out_punct = mild_words.mask_words(punct_split, mask_swears=True)
    assert [w.text for w in out_punct] == ["fu.", "ck"]

    # Explicit hyphen split across \N or \n is masked identically unless in keep_exact.
    assert mild_words.mask_text(r"fu-\Nck", mask_swears=True) == r"f*-\N*k"
    assert mild_words.mask_text("fu-\nck", mask_swears=True) == "f*-\n*k"
    assert mild_words.mask_text(r"fu-\Nck", mask_swears=True, keep_exact=(r"fu-\Nck",)) == r"fu-\Nck"

    # Explicit hyphen token split even with common standalone pieces (e.g. "as-" + "s" or "sh-" + "it").
    hyphen_words = [ass_mod.Word("sh-", 0.0, 0.2), ass_mod.Word("it", 0.25, 0.45)]
    out_h = mild_words.mask_words(hyphen_words, mask_swears=True)
    assert [w.text for w in out_h] == ["sh-", "*t"]
    assert [(w.start, w.end) for w in out_h] == [(0.0, 0.2), (0.25, 0.45)]


# ---------------------------------------------------------------------------
# MW5: Mostly-masked headline replacement
# ---------------------------------------------------------------------------

def test_mw5_mostly_masked_threshold_and_pick_clean_variant():
    assert mild_words.mostly_masked("Fucking shit", mask_swears=True) is True
    assert mild_words.mostly_masked("He said fuck right before the buzzer sounded", mask_swears=True) is False
    assert mild_words.mostly_masked("Clean headline about a game", mask_swears=True) is False

    candidates = [
        {"text": "Fucking shit", "score": 99},
        {"text": "Wild finish at the buzzer", "score": 82},
        {"text": "Crowd goes silent after the shot", "score": 88},
    ]
    chosen = mild_words.pick_clean_variant(
        candidates,
        text_of=lambda c: c["text"],
        best=candidates[0],
        rank=lambda c: c["score"],
        mask_swears=True,
    )
    assert chosen["text"] == "Crowd goes silent after the shot"

    # When best is NOT mostly masked, keep best even though clean alternatives exist.
    lightly_masked = {"text": "He said fuck on live stream in overtime", "score": 99}
    kept = mild_words.pick_clean_variant(
        [lightly_masked, candidates[1], candidates[2]],
        text_of=lambda c: c["text"],
        best=lightly_masked,
        rank=lambda c: c["score"],
        mask_swears=True,
    )
    assert kept is lightly_masked


def test_mw5_and_mw6_headline_settle_masks_generated_headlines():
    words = [
        {"word": "Kai", "start": 0.0, "end": 0.25},
        {"word": "yelled", "start": 0.25, "end": 0.50},
        {"word": "fucking", "start": 0.50, "end": 0.80},
        {"word": "shit", "start": 0.80, "end": 1.05},
        {"word": "after", "start": 1.05, "end": 1.30},
        {"word": "winning", "start": 1.30, "end": 1.60},
        {"word": "the", "start": 1.60, "end": 1.75},
        {"word": "buzzer", "start": 1.75, "end": 2.10},
    ]
    facts = headline.Facts(
        said="Kai yelled fucking shit after winning the buzzer",
        title="Kai Overtime Stream",
        brief="Highlight Kai winning at the buzzer",
        names=("Kai",),
    )

    def _make_check(pull_fn):
        def fake_check(texts):
            lines = []
            for idx, txt in enumerate(texts):
                lines.append({
                    "index": idx,
                    "claim": "Kai won at the buzzer",
                    "proof": ["Kai yelled fucking shit after winning the buzzer"],
                    "key": "Kai yelled fucking shit after winning the buzzer",
                    "against": [],
                    "misheard": "",
                    "named": "Kai",
                    "named_right": True,
                    "verdict": "true",
                    "clear": True,
                    "complete": True,
                    "odd": False,
                    "pull": pull_fn(txt),
                })
            raw_ans = {"person": "Kai", "frames": [], "lines": lines, "about": ["Kai winning"]}
            v = headline.verdicts(raw_ans, len(texts), facts.said, "", 0, lines=texts, facts=facts)
            return (v, ["Kai winning"], "Kai")
        return fake_check

    # Case A (MW5): highest-ranked headline is mostly masked -> replaced by clean passing variant.
    settled_a = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": "Kai fucking shit bitch", "who": "Kai", "basis": facts.said},
            "bold_claim": {"text": "Kai reacts right after winning the buzzer", "who": "Kai", "basis": facts.said},
            "quotes": [],
        },
        _make_check(lambda txt: 9 if "fuck" in txt.lower() else 7),
        ("curiosity_gap", "bold_claim"),
        words,
        facts,
        mask_swears=True,
    )
    assert settled_a.records, f"expected settled records, why={settled_a.why}"
    assert "curiosity_gap" not in settled_a.records
    assert "bold_claim" in settled_a.records

    # Case B (MW6): lightly-masked headline is kept and masked before returning.
    settled_b = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": "Kai yells fucking loudly after winning", "who": "Kai", "basis": facts.said},
            "quotes": [],
        },
        _make_check(lambda _txt: 8),
        ("curiosity_gap",),
        words,
        facts,
        mask_swears=True,
    )
    assert "curiosity_gap" in settled_b.records
    text_b = settled_b.records["curiosity_gap"]["text"]
    assert "fucking" not in text_b.lower()
    assert "f**king" in text_b.lower()


def test_mw5_pick_clean_variant_strict_c_clean_cases():
    """MW5: C_clean = {c : f(c, mu, K) == c}; even one masked word disqualifies a candidate."""
    # 1. Best is mostly masked; higher-ranked candidate has 1 masked word among many clean words;
    #    lower-ranked candidate is fully clean -> MUST pick the lower-ranked fully clean candidate.
    best_mostly = {"text": "Fucking shit bitch", "score": 100}
    lightly_masked_high = {
        "text": "Kai yelled fucking loudly right after winning the buzzer in overtime",
        "score": 95,
    }
    fully_clean_low = {"text": "Kai celebrates right after winning the buzzer", "score": 50}
    fully_clean_mid = {"text": "Crowd erupts right after Kai wins the buzzer", "score": 70}

    assert mild_words.mostly_masked(best_mostly["text"], mask_swears=True) is True
    assert mild_words.mostly_masked(lightly_masked_high["text"], mask_swears=True) is False
    assert mild_words.mask_text(lightly_masked_high["text"], mask_swears=True) != lightly_masked_high["text"]

    picked = mild_words.pick_clean_variant(
        [best_mostly, lightly_masked_high, fully_clean_low, fully_clean_mid],
        text_of=lambda c: c["text"],
        best=best_mostly,
        rank=lambda c: c["score"],
        mask_swears=True,
    )
    assert picked is fully_clean_mid

    # 2. No candidate is fully clean (every alternative has at least one masked word) -> best stays.
    slur_one = {"text": "That nigga stunned the whole crowd right at the final buzzer", "score": 90}
    no_clean_picked = mild_words.pick_clean_variant(
        [best_mostly, lightly_masked_high, slur_one],
        text_of=lambda c: c["text"],
        best=best_mostly,
        rank=lambda c: c["score"],
        mask_swears=True,
    )
    assert no_clean_picked is best_mostly

    # 3. Best is only lightly masked (1 masked word among many clean ones) -> best stays.
    kept_light = mild_words.pick_clean_variant(
        [lightly_masked_high, fully_clean_mid, fully_clean_low],
        text_of=lambda c: c["text"],
        best=lightly_masked_high,
        rank=lambda c: c["score"],
        mask_swears=True,
    )
    assert kept_light is lightly_masked_high

    # 4a. mask_swears=False: only slurs count; a candidate with one slur is NOT clean,
    #     while a higher-ranked candidate with only a strong swear IS clean (f(c, False, K) == c).
    slur_best = {"text": "Nigga faggot retard", "score": 100}
    one_slur_high = {"text": "That nigga stunned the whole crowd right after winning the buzzer", "score": 95}
    one_swear_mid = {"text": "Kai yelled fucking loudly right after winning the final buzzer", "score": 85}
    plain_low = {"text": "Kai celebrates right after winning the final buzzer", "score": 60}

    assert mild_words.mostly_masked(slur_best["text"], mask_swears=False) is True
    assert mild_words.mask_text(one_slur_high["text"], mask_swears=False) != one_slur_high["text"]
    assert mild_words.mask_text(one_swear_mid["text"], mask_swears=False) == one_swear_mid["text"]

    picked_off = mild_words.pick_clean_variant(
        [slur_best, one_slur_high, one_swear_mid, plain_low],
        text_of=lambda c: c["text"],
        best=slur_best,
        rank=lambda c: c["score"],
        mask_swears=False,
    )
    assert picked_off is one_swear_mid

    # 4b. mask_swears=False: a best line with only strong swears is NOT mostly masked -> best stays.
    kept_swears_off = mild_words.pick_clean_variant(
        [best_mostly, plain_low],
        text_of=lambda c: c["text"],
        best=best_mostly,
        rank=lambda c: c["score"],
        mask_swears=False,
    )
    assert kept_swears_off is best_mostly


def test_mw5_headline_settle_strict_c_clean_cases():
    """MW5 through real headline.settle: C_clean excludes even single-masked-word candidates."""
    words = [
        {"word": "Kai", "start": 0.0, "end": 0.25},
        {"word": "yelled", "start": 0.25, "end": 0.50},
        {"word": "fucking", "start": 0.50, "end": 0.80},
        {"word": "shit", "start": 0.80, "end": 1.05},
        {"word": "nigga", "start": 1.05, "end": 1.30},
        {"word": "faggot", "start": 1.30, "end": 1.55},
        {"word": "after", "start": 1.55, "end": 1.75},
        {"word": "winning", "start": 1.75, "end": 2.00},
        {"word": "the", "start": 2.00, "end": 2.15},
        {"word": "buzzer", "start": 2.15, "end": 2.45},
    ]
    said = "Kai yelled fucking shit nigga faggot after winning the buzzer"
    facts = headline.Facts(
        said=said,
        title="Kai Overtime Stream",
        brief="Highlight Kai winning at the buzzer",
        names=("Kai",),
    )

    def _make_check(pull_map):
        def fake_check(texts):
            lines = []
            for idx, txt in enumerate(texts):
                lines.append({
                    "index": idx,
                    "claim": "Kai won at the buzzer",
                    "proof": [said],
                    "key": said,
                    "against": [],
                    "misheard": "",
                    "named": "Kai",
                    "named_right": True,
                    "verdict": "true",
                    "clear": True,
                    "complete": True,
                    "odd": False,
                    "pull": pull_map[txt],
                })
            raw_ans = {"person": "Kai", "frames": [], "lines": lines, "about": ["Kai winning"]}
            v = headline.verdicts(raw_ans, len(texts), said, "", 0, lines=texts, facts=facts)
            return (v, ["Kai winning"], "Kai")
        return fake_check

    mostly_txt = "Kai fucking shit bitch"
    light_txt = "Kai yells fucking loudly after winning the buzzer"
    light_txt_2 = "Kai yells shit loudly after winning the buzzer"
    clean_txt = "Kai reacts right after winning the buzzer"
    slur_mostly = "Kai nigga faggot"
    slur_light = "Kai yells nigga loudly after winning the buzzer"

    # A. Best is mostly masked, higher-pull candidate has 1 masked word, lower-pull is fully clean.
    #    Selection MUST skip the 1-masked-word candidate and choose the fully clean one.
    settled_a = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": mostly_txt, "who": "Kai", "basis": said},
            "bold_claim": {"text": light_txt, "who": "Kai", "basis": said},
            "relatable_pain": {"text": clean_txt, "who": "Kai", "basis": said},
            "quotes": [],
        },
        _make_check({mostly_txt: 10, light_txt: 9, clean_txt: 6}),
        ("curiosity_gap", "bold_claim", "relatable_pain"),
        words,
        facts,
        mask_swears=True,
    )
    assert list(settled_a.records.keys()) == ["relatable_pain"]
    assert settled_a.records["relatable_pain"]["text"] == clean_txt

    # B. No candidate is clean -> mostly-masked best stays (masked).
    settled_no_clean = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": mostly_txt, "who": "Kai", "basis": said},
            "bold_claim": {"text": light_txt, "who": "Kai", "basis": said},
            "relatable_pain": {"text": light_txt_2, "who": "Kai", "basis": said},
            "quotes": [],
        },
        _make_check({mostly_txt: 10, light_txt: 9, light_txt_2: 7}),
        ("curiosity_gap", "bold_claim", "relatable_pain"),
        words,
        facts,
        mask_swears=True,
    )
    assert "curiosity_gap" in settled_no_clean.records
    assert "fuck" not in settled_no_clean.records["curiosity_gap"]["text"].lower()
    assert "*" in settled_no_clean.records["curiosity_gap"]["text"]

    # C. Best is only lightly masked -> best stays (masked).
    settled_light_best = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": light_txt, "who": "Kai", "basis": said},
            "relatable_pain": {"text": clean_txt, "who": "Kai", "basis": said},
            "quotes": [],
        },
        _make_check({light_txt: 10, clean_txt: 7}),
        ("curiosity_gap", "relatable_pain"),
        words,
        facts,
        mask_swears=True,
    )
    assert "curiosity_gap" in settled_light_best.records
    assert "f**king" in settled_light_best.records["curiosity_gap"]["text"].lower()

    # D. mask_swears=False: only slurs count. Higher-pull 1-slur candidate is NOT clean,
    #    while lower-pull strong-swear candidate IS clean (f(c, False, K) == c).
    settled_off = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": slur_mostly, "who": "Kai", "basis": said},
            "bold_claim": {"text": slur_light, "who": "Kai", "basis": said},
            "relatable_pain": {"text": light_txt, "who": "Kai", "basis": said},
            "quotes": [],
        },
        _make_check({slur_mostly: 10, slur_light: 9, light_txt: 6}),
        ("curiosity_gap", "bold_claim", "relatable_pain"),
        words,
        facts,
        mask_swears=False,
    )
    assert list(settled_off.records.keys()) == ["relatable_pain"]
    assert settled_off.records["relatable_pain"]["text"] == light_txt

    # E. mask_swears=False when best has only strong swears -> best stays unmasked.
    settled_swears_off = headline.settle(
        lambda _ref: {
            "curiosity_gap": {"text": mostly_txt, "who": "Kai", "basis": said},
            "relatable_pain": {"text": clean_txt, "who": "Kai", "basis": said},
            "quotes": [],
        },
        _make_check({mostly_txt: 10, clean_txt: 7}),
        ("curiosity_gap", "relatable_pain"),
        words,
        facts,
        mask_swears=False,
    )
    assert "curiosity_gap" in settled_swears_off.records
    assert settled_swears_off.records["curiosity_gap"]["text"] == mostly_txt


def test_mw5_stage_hook_texts_strict_c_clean_cases():
    """MW5 through real AutoclipStage._hook_texts: replacement must come from C_clean, not 1-masked-word variants."""
    mostly_txt = "Kai fucking shit bitch"
    light_txt = "Kai yells fucking loudly after winning the buzzer"
    light_txt_2 = "Kai yells shit loudly after winning the buzzer"
    clean_txt = "Kai reacts right after winning the buzzer"
    slur_mostly = "Kai nigga faggot"
    slur_light = "Kai yells nigga loudly after winning the buzzer"

    # A. Top variant mostly masked, next variant has 1 masked word, third is fully clean:
    #    selected/first hook must be the fully clean variant (not the 1-masked-word variant).
    plan_a = {
        "hook_variants": {
            "curiosity_gap": mostly_txt,
            "bold_claim": light_txt,
            "relatable_pain": clean_txt,
        }
    }
    hooks_a = ac_stage.AutoclipStage._hook_texts(plan_a, AutoclipOptions(mask_swears=True))
    first_val_a = next(iter(hooks_a.values()))
    assert first_val_a == clean_txt, f"expected clean replacement {clean_txt!r} first, got {hooks_a!r}"

    # B. No clean variant -> mostly-masked top variant stays (masked).
    plan_no_clean = {
        "hook_variants": {
            "curiosity_gap": mostly_txt,
            "bold_claim": light_txt,
            "relatable_pain": light_txt_2,
        }
    }
    hooks_no_clean = ac_stage.AutoclipStage._hook_texts(plan_no_clean, AutoclipOptions(mask_swears=True))
    assert hooks_no_clean.get("curiosity_gap") == mild_words.mask_text(mostly_txt, mask_swears=True)

    # C. Top variant only lightly masked -> stays first (masked).
    plan_light_best = {
        "hook_variants": {
            "curiosity_gap": light_txt,
            "relatable_pain": clean_txt,
        }
    }
    hooks_light = ac_stage.AutoclipStage._hook_texts(plan_light_best, AutoclipOptions(mask_swears=True))
    assert next(iter(hooks_light.values())) == mild_words.mask_text(light_txt, mask_swears=True)

    # D. mask_swears=False: mostly-slur top variant must skip 1-slur variant and select swear-only clean variant.
    plan_off = {
        "hook_variants": {
            "curiosity_gap": slur_mostly,
            "bold_claim": slur_light,
            "relatable_pain": light_txt,
        }
    }
    hooks_off = ac_stage.AutoclipStage._hook_texts(plan_off, AutoclipOptions(mask_swears=False))
    first_val_off = next(iter(hooks_off.values()))
    assert first_val_off == light_txt, f"expected clean replacement {light_txt!r} first under mu=False, got {hooks_off!r}"

    # E. mask_swears=False and top variant has only strong swears -> stays verbatim.
    plan_swears_off = {
        "hook_variants": {
            "curiosity_gap": mostly_txt,
            "relatable_pain": clean_txt,
        }
    }
    hooks_swears_off = ac_stage.AutoclipStage._hook_texts(plan_swears_off, AutoclipOptions(mask_swears=False))
    assert hooks_swears_off.get("curiosity_gap") == mostly_txt


def test_mw1_mw5_engine_headline_choice_mask_swears_off_keeps_swears_in_order_and_masks_slurs(tmp_path: Path):
    """Rule 2: engine headline selection (AutoclipStage._layers/_desk and _hook_texts) with mask_swears=False vs True."""
    said = "Kai yelled fucking shit bitch nigga faggot after winning the buzzer"
    words = [{"word": w, "start": round(i * 0.25, 2), "end": round((i + 1) * 0.25, 2)} for i, w in enumerate(said.split())]

    clean_1 = "Kai reacts right after winning the buzzer"
    swear_line = "Kai fucking shit bitch"
    clean_2 = "Kai wins overtime right at the final buzzer"
    slur_mostly = "Kai nigga faggot"
    slur_light = "Kai yells nigga loudly after winning the buzzer"

    def _run_stage_layers(hooks_map: dict[str, str], pull_map: dict[str, int], *, mask_swears: bool) -> dict[str, dict]:
        class _FakeLlm:
            def sees_images(self) -> bool:
                return False

            def json(self, prompt: str, schema: dict, images=None):
                props = schema.get("properties") or {}
                if "curiosity_gap" in props:
                    return {
                        **{k: {"text": v, "who": "Kai", "basis": said} for k, v in hooks_map.items()},
                        "quotes": [],
                    }
                if "lines" in props:
                    found = re.findall(r"^\s*\[(\d+)\]\s*(.+?)\s*$", prompt, flags=re.M)
                    lines = []
                    for num_s, txt in found:
                        clean_t = txt.strip().strip('"')
                        if clean_t in pull_map:
                            lines.append({
                                "index": int(num_s),
                                "claim": "Kai won at the buzzer",
                                "proof": [said],
                                "key": said,
                                "against": [],
                                "misheard": "",
                                "named": "Kai",
                                "named_right": True,
                                "verdict": "true",
                                "clear": True,
                                "complete": True,
                                "odd": False,
                                "pull": pull_map[clean_t],
                            })
                    return {"person": "Kai", "lines": lines, "about": ["Kai"]}
                return {}

        unit = {
            "start": 0.0,
            "end": 12.0,
            "duration": 12.0,
            "segments": [{"start": 0.0, "end": 12.0}],
            "mode": "speech",
            "kind": "single",
            "text": said,
            "words": words,
            "_words": words,
            "caption_preset": "classic",
            "layer_types": [],
            "layers": [],
        }
        opts = AutoclipOptions(mask_swears=mask_swears, source_channel="Kai", brief_text="")
        desk = ac_stage.AutoclipStage._desk(_FakeLlm(), unit, words, "Kai Overtime Stream", opts)
        reason = ac_stage.AutoclipStage()._layers(
            unit,
            opts,
            vo_ready=False,
            vo_dir=tmp_path,
            i=0,
            title="Kai Overtime Stream",
            windows=((0.0, 4.0), (5.0, 9.0)),
            desk=desk,
        )
        assert reason == "", f"unexpected _layers refusal: {reason!r}"
        return dict(unit.get("_headlines") or {})

    # 1. Strong-swear wording in the middle among 3 wordings (clean_1, swear_line, clean_2).
    mid_hooks = {
        "curiosity_gap": clean_1,
        "bold_claim": swear_line,
        "relatable_pain": clean_2,
    }
    # In AutoclipStage._hook_texts with mask_swears=False: all 3 kept in exact original order, swear unmasked.
    ht_off_mid = ac_stage.AutoclipStage._hook_texts({"hook_variants": mid_hooks}, AutoclipOptions(mask_swears=False))
    assert list(ht_off_mid.keys()) == ["curiosity_gap", "bold_claim", "relatable_pain"]
    assert ht_off_mid == mid_hooks

    # In AutoclipStage._layers when the middle strong-swear wording has highest pull:
    # mask_swears=False keeps it unmasked as the chosen headline; mask_swears=True replaces it with clean_1.
    hl_off_mid = _run_stage_layers(mid_hooks, {clean_1: 7, swear_line: 10, clean_2: 6}, mask_swears=False)
    assert list(hl_off_mid.keys()) == ["bold_claim"]
    assert hl_off_mid["bold_claim"]["text"] == swear_line

    hl_on_mid = _run_stage_layers(mid_hooks, {clean_1: 7, swear_line: 10, clean_2: 6}, mask_swears=True)
    assert "bold_claim" not in hl_on_mid
    assert hl_on_mid["curiosity_gap"]["text"] == clean_1

    # 2. Strong-swear wording FIRST (highest pull and tie): kept first and unmasked when mask_swears=False,
    #    replaced by clean wording when mask_swears=True (today's rule stays).
    first_hooks = {
        "curiosity_gap": swear_line,
        "bold_claim": clean_1,
        "relatable_pain": clean_2,
    }
    ranked_pulls = {swear_line: 10, clean_1: 8, clean_2: 6}

    hl_off_first = _run_stage_layers(first_hooks, ranked_pulls, mask_swears=False)
    assert list(hl_off_first.keys()) == ["curiosity_gap"]
    assert hl_off_first["curiosity_gap"]["text"] == swear_line

    hl_on_first = _run_stage_layers(first_hooks, ranked_pulls, mask_swears=True)
    assert "curiosity_gap" not in hl_on_first
    assert hl_on_first["bold_claim"]["text"] == clean_1

    # Equal pulls with strong-swear wording FIRST in AutoclipStage._layers:
    # mask_swears=False keeps curiosity_gap first (unmasked); mask_swears=True picks clean bold_claim.
    hl_off_eq = _run_stage_layers(first_hooks, {swear_line: 8, clean_1: 8, clean_2: 8}, mask_swears=False)
    assert list(hl_off_eq.keys()) == ["curiosity_gap"]
    assert hl_off_eq["curiosity_gap"]["text"] == swear_line

    hl_on_eq = _run_stage_layers(first_hooks, {swear_line: 8, clean_1: 8, clean_2: 8}, mask_swears=True)
    assert list(hl_on_eq.keys()) == ["bold_claim"]
    assert hl_on_eq["bold_claim"]["text"] == clean_1

    # In AutoclipStage._hook_texts with strong-swear wording FIRST:
    # mask_swears=False keeps all 3 in exact order ["curiosity_gap", "bold_claim", "relatable_pain"], swear unmasked;
    # mask_swears=True puts clean_1 first and masks swears.
    ht_off_first = ac_stage.AutoclipStage._hook_texts({"hook_variants": first_hooks}, AutoclipOptions(mask_swears=False))
    assert list(ht_off_first.keys()) == ["curiosity_gap", "bold_claim", "relatable_pain"]
    assert ht_off_first == first_hooks

    ht_on_first = ac_stage.AutoclipStage._hook_texts({"hook_variants": first_hooks}, AutoclipOptions(mask_swears=True))
    assert next(iter(ht_on_first.values())) == clean_1
    for txt in ht_on_first.values():
        assert "fucking" not in txt.lower() and "shit" not in txt.lower()

    # 3. Slurs are masked in BOTH mask_swears=False and mask_swears=True (in _layers and _hook_texts).
    slur_first_hooks = {
        "curiosity_gap": slur_mostly,
        "bold_claim": slur_light,
        "relatable_pain": swear_line,
    }
    for mu in (False, True):
        ht_slur = ac_stage.AutoclipStage._hook_texts({"hook_variants": slur_first_hooks}, AutoclipOptions(mask_swears=mu))
        for txt in ht_slur.values():
            assert "nigga" not in txt.lower() and "faggot" not in txt.lower()
        if not mu:
            # Under mask_swears=False, swear_line is clean so it replaces the mostly-slur first wording.
            assert next(iter(ht_slur.values())) == swear_line

    # In AutoclipStage._layers: mostly-slur top wording gives way to swear_line when mask_swears=False,
    # and to clean_1 when mask_swears=True; lightly-slurred top wording masks the slur in both cases.
    slur_replace_hooks = {
        "curiosity_gap": slur_mostly,
        "bold_claim": swear_line,
        "relatable_pain": clean_1,
    }
    hl_slur_off = _run_stage_layers(
        slur_replace_hooks, {slur_mostly: 10, swear_line: 8, clean_1: 6}, mask_swears=False
    )
    assert list(hl_slur_off.keys()) == ["bold_claim"]
    assert hl_slur_off["bold_claim"]["text"] == swear_line

    hl_slur_on = _run_stage_layers(
        slur_replace_hooks, {slur_mostly: 10, swear_line: 8, clean_1: 6}, mask_swears=True
    )
    assert list(hl_slur_on.keys()) == ["relatable_pain"]
    assert hl_slur_on["relatable_pain"]["text"] == clean_1

    slur_light_hooks = {
        "curiosity_gap": slur_light,
        "bold_claim": clean_1,
    }
    for mu in (False, True):
        hl_light = _run_stage_layers(slur_light_hooks, {slur_light: 10, clean_1: 7}, mask_swears=mu)
        assert list(hl_light.keys()) == ["curiosity_gap"]
        assert hl_light["curiosity_gap"]["text"] == "Kai yells n**** loudly after winning the buzzer"


# ---------------------------------------------------------------------------
# MW6: Last-step masking across cards, callouts, hooks, originality, unit ASS,
#      and owner-typed edits staying verbatim
# ---------------------------------------------------------------------------

def test_mw6_cards_hooks_credits_tracks_callouts_and_originality():
    card_lines, _ = cards.card_dialogue("The fucking ref missed that call", "editorial_card", 0.0, 3.0)
    card_text = " ".join(_dialogue_plain_text(l) for l in card_lines)
    assert "fucking" not in card_text.lower() and "f**king" in card_text.lower()

    hook_lines = cards.hook_dialogue("No fucking way he hit that", "curiosity_gap", 0.0, 2.5)
    hook_text = " ".join(_dialogue_plain_text(l) for l in hook_lines)
    assert "fucking" not in hook_text.lower() and "f**king" in hook_text.lower()

    credit_line = cards.credit_dialogue("Credit: Fucking Wild Podcast", 0.0, 5.0)
    assert "fucking" not in _dialogue_plain_text(credit_line).lower()
    assert "f**king" in _dialogue_plain_text(credit_line).lower()

    track_lines, _ = cards.track_dialogue("Track: Shit Goes Hard", 0.0, 5.0)
    track_text = " ".join(_dialogue_plain_text(l) for l in track_lines)
    assert "shit" not in track_text.lower() and "sh*t" in track_text.lower()

    callout_lines = retention.callout_dialogues([{"text": "BULLSHIT", "start": 1.0, "end": 2.0}])
    callout_text = " ".join(_dialogue_plain_text(l) for l in callout_lines)
    assert "bullshit" not in callout_text.lower() and "*" in callout_text

    # keep_exact preserves exact campaign text across cards/hooks/credits/callouts.
    exact = ("Official Shit Show",)
    kept_card, _ = cards.card_dialogue("Official Shit Show", "editorial_card", 0.0, 3.0, keep_exact=exact)
    assert "Official Shit Show" in " ".join(_dialogue_plain_text(l) for l in kept_card)

    # mask_swears=False still masks slurs in cards/hooks.
    slur_hook = cards.hook_dialogue("That nigga said fuck", "curiosity_gap", 0.0, 2.5, mask_swears=False)
    slur_hook_text = " ".join(_dialogue_plain_text(l) for l in slur_hook)
    assert "nigga" not in slur_hook_text.lower()
    assert "fuck" in slur_hook_text.lower()

    # originality.validate_hook_text and validate_card mask generated strings.
    ok_h, clean_h = originality.validate_hook_text("No fucking way he made that")
    assert ok_h is True
    assert "fucking" not in clean_h.lower() and "f**king" in clean_h.lower()


def test_mw6_build_ass_mask_headline_false_keeps_owner_headline():
    words = [ass_mod.Word("That", 0.0, 0.3), ass_mod.Word("shit", 0.3, 0.6), ass_mod.Word("worked", 0.6, 1.0)]
    owner_headline = tl.Headline(text="Owner typed fucking title", enabled=True, start=0.0, end=2.0)

    # build_ass with mask_headline=False keeps owner headline verbatim while still masking captions.
    ass_owner = ass_mod.build_ass(
        words,
        [],
        preset_name="classic",
        headline=owner_headline,
        clip_duration=2.0,
        mask=True,
        mask_swears=True,
        mask_headline=False,
    )
    plain_owner = " ".join(_dialogue_plain_text(l) for l in _dialogue_lines(ass_owner))
    assert "Owner typed fucking title" in plain_owner
    assert "sh*t" in plain_owner.lower()
    assert " shit " not in f" {plain_owner.lower()} "

    # Generated headline (default mask_headline=True) IS masked.
    ass_gen = ass_mod.build_ass(
        words,
        [],
        preset_name="classic",
        headline=owner_headline,
        clip_duration=2.0,
        mask=True,
        mask_swears=True,
        mask_headline=True,
    )
    plain_gen = " ".join(_dialogue_plain_text(l) for l in _dialogue_lines(ass_gen))
    assert "fucking" not in plain_gen.lower()
    assert "f**king" in plain_gen.lower()


def _write_common_job_files(job_dir: Path, *, settings_dict: dict[str, Any] | None = None) -> Path:
    clips_dir = job_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    clip_mp4 = clips_dir / "clip_00.mp4"
    clip_mp4.write_bytes(b"fake")

    (job_dir / "ingest.json").write_text(
        json.dumps({
            "data": {
                "probe": {"duration_sec": 10.0, "width": 1280, "height": 720, "fps": 25.0},
                "media_path": str(clip_mp4),
            }
        }),
        encoding="utf-8",
    )
    (job_dir / "diarize.json").write_text(
        json.dumps({
            "data": {
                "segments": [
                    {
                        "words": [
                            {"word": "That", "start": 1.0, "end": 1.25, "speaker": 0},
                            {"word": "fucking", "start": 1.30, "end": 1.65, "speaker": 0},
                            {"word": "nigga", "start": 1.70, "end": 2.05, "speaker": 0},
                            {"word": "shot", "start": 2.10, "end": 2.40, "speaker": 0},
                        ]
                    }
                ]
            }
        }),
        encoding="utf-8",
    )
    curves_path = job_dir / "curves.json"
    curves_path.write_text(json.dumps({"rms": [0.1] * 100, "grid_sec": 0.1}), encoding="utf-8")
    (job_dir / "events.json").write_text(
        json.dumps({"data": {"events": [], "timeline": [], "curves_path": str(curves_path)}}),
        encoding="utf-8",
    )
    (job_dir / "score.json").write_text(
        json.dumps({"data": {"clips": [{"start": 0.5, "end": 4.0, "score": 8.5}]}}),
        encoding="utf-8",
    )
    if settings_dict is not None:
        (job_dir / "settings.json").write_text(json.dumps(settings_dict), encoding="utf-8")
    return clip_mp4


def _make_stock_job(job_dir: Path, *, settings_dict: dict[str, Any] | None = None) -> Path:
    """Build a stock (default profile) job the way the engine writes one (no generated headline)."""
    clip_mp4 = _write_common_job_files(job_dir, settings_dict=settings_dict)
    (job_dir / "render.json").write_text(
        json.dumps({
            "data": {
                "profile": "default",
                "outputs": [
                    {
                        "clip": 0,
                        "path": str(clip_mp4),
                        "start": 0.5,
                        "end": 4.0,
                        "duration": 3.5,
                        "caption_preset": "classic",
                    }
                ],
            }
        }),
        encoding="utf-8",
    )
    return job_dir


def _make_automatic_job(
    job_dir: Path,
    *,
    hook_text: str = "Fucking wild shot",
    settings_dict: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """Build an automatic (autoclip profile) job using auto_replay.save_source."""
    clip_mp4 = _write_common_job_files(job_dir, settings_dict=settings_dict)
    entry: dict[str, Any] = {
        "clip": 0,
        "path": str(clip_mp4),
        "segments": [{"start": 0.5, "end": 4.0}],
        "start": 0.5,
        "end": 4.0,
        "duration": 3.5,
        "caption_preset": "classic",
    }
    source_path = auto_replay.save_source(
        clip_mp4,
        entry,
        "",
        [{"fps": 25.0, "frames": [[0.0, 0.0, 1280.0, 720.0]] * 88}],
        {"graphics": [], "stickers": [], "caption_preset": "classic"},
        captions=[],
        shots=[],
        hook={"text": hook_text, "start": 0.0, "end": 3.5, "archetype": "curiosity_gap"},
        effects=[],
        generated=[],
    )
    entry["edit_source"] = str(source_path)
    render_data: dict[str, Any] = {"profile": "autoclip", "outputs": [entry]}
    (job_dir / "render.json").write_text(json.dumps({"data": render_data}), encoding="utf-8")
    return job_dir, render_data, entry


def test_mw6_edits_context_stock_job_masks_words_and_respects_settings(tmp_path: Path):
    """(a) Stock (default profile) job: words masked, no headline key, handles missing and mask_swears=false settings."""
    # 1. Default settings.json present -> both strong swears and slurs masked, no headline key.
    job_default = _make_stock_job(tmp_path / "stock_default", settings_dict=Settings().to_json())
    ctx_def = render_clip.context_for_clip(job_default, 0)
    assert "headline" not in ctx_def["edit"]
    words_def = [w["word"] for w in ctx_def["words"]]
    assert words_def == ["That", "f**king", "n****", "shot"]

    # 2. settings.json missing -> defaults to mask_swears=True, no headline key.
    job_missing = _make_stock_job(tmp_path / "stock_missing", settings_dict=None)
    assert not (job_missing / "settings.json").exists()
    ctx_miss = render_clip.context_for_clip(job_missing, 0)
    assert "headline" not in ctx_miss["edit"]
    words_miss = [w["word"] for w in ctx_miss["words"]]
    assert words_miss == ["That", "f**king", "n****", "shot"]

    # 3. settings.json has mask_swears=False -> strong swears stay, slurs still masked, no headline key.
    job_off = _make_stock_job(
        tmp_path / "stock_off",
        settings_dict=Settings(mask_swears=False).to_json(),
    )
    ctx_off = render_clip.context_for_clip(job_off, 0)
    assert "headline" not in ctx_off["edit"]
    words_off = [w["word"] for w in ctx_off["words"]]
    assert words_off == ["That", "fucking", "n****", "shot"]


def test_mw6_edits_context_automatic_job_chosen_headline_is_masked_and_matches_stored(tmp_path: Path):
    """(b1) Automatic job: headline chosen via AutoclipStage._hook_texts and stored via save_source shows masked and identical."""
    raw_hook = "No fucking way these niggas hit that shot"
    chosen = ac_stage.AutoclipStage._hook_texts(
        {"hook_variants": {"curiosity_gap": raw_hook}},
        AutoclipOptions(mask_swears=True),
    )
    stored_text = chosen["curiosity_gap"]

    job_dir, render_data, entry = _make_automatic_job(
        tmp_path / "auto_chosen",
        hook_text=stored_text,
        settings_dict=Settings().to_json(),
    )
    assert auto_replay.is_automatic(render_data, entry) is True

    ctx = render_clip.context_for_clip(job_dir, 0)
    assert "headline" in ctx["edit"]
    assert ctx["edit"]["headline"]["enabled"] is True
    shown = ctx["edit"]["headline"]["text"]
    assert shown == stored_text
    assert "fucking" not in shown.lower(), f"unmasked swear in chosen headline: {shown!r}"
    assert "niggas" not in shown.lower(), f"unmasked slur in chosen headline: {shown!r}"
    assert "f**king" in shown.lower() and "n****s" in shown.lower()
    assert [w["word"] for w in ctx["words"]] == ["That", "f**king", "n****", "shot"]


def test_mw6_edits_context_automatic_job_returns_stored_hook_unchanged(tmp_path: Path):
    """(b2) Automatic job: editor context returns the stored hook text verbatim so preview matches the video."""
    stored_text = "Drawn on video: fucking raw shot"
    job_dir, render_data, entry = _make_automatic_job(
        tmp_path / "auto_stored_verbatim",
        hook_text=stored_text,
        settings_dict=Settings().to_json(),
    )
    assert auto_replay.is_automatic(render_data, entry) is True

    ctx = render_clip.context_for_clip(job_dir, 0)
    assert "headline" in ctx["edit"]
    assert ctx["edit"]["headline"]["enabled"] is True
    assert ctx["edit"]["headline"]["text"] == stored_text


def test_mw6_edits_context_owner_headline_verbatim_in_stock_and_automatic_jobs(tmp_path: Path):
    """(c) Owner headline saved with edit_store comes back word for word in both stock and automatic jobs."""
    owner_text = "My custom fucking nigga headline"

    # 1. Stock (default profile) job.
    stock_dir = _make_stock_job(tmp_path / "owner_stock", settings_dict=Settings().to_json())
    edit_store.save_one(
        stock_dir,
        0,
        tl.ClipEdit(
            start=0.5,
            end=4.0,
            caption_preset="classic",
            headline=tl.Headline(text=owner_text, enabled=True, start=0.0, end=3.5),
        ),
    )
    ctx_stock = render_clip.context_for_clip(stock_dir, 0)
    assert ctx_stock["edit"]["headline"]["text"] == owner_text

    # 2. Automatic (autoclip profile) job.
    auto_dir, render_data, entry = _make_automatic_job(
        tmp_path / "owner_auto",
        hook_text="Original generated fucking headline",
        settings_dict=Settings().to_json(),
    )
    assert auto_replay.is_automatic(render_data, entry) is True
    edit_store.save_one(
        auto_dir,
        0,
        tl.ClipEdit(
            start=0.5,
            end=4.0,
            caption_preset="classic",
            automatic=True,
            headline=tl.Headline(text=owner_text, enabled=True, start=0.0, end=3.5),
        ),
    )
    ctx_auto = render_clip.context_for_clip(auto_dir, 0)
    assert ctx_auto["edit"]["headline"]["text"] == owner_text


# ---------------------------------------------------------------------------
# MW7: Engine and bot word lists and masking outputs agree
# ---------------------------------------------------------------------------

def test_mw7_engine_and_bot_word_lists_and_outputs_agree():
    bot_mw = _load_bot_mild_words()
    assert mild_words.WORD_LISTS == bot_mw.WORD_LISTS
    assert mild_words.SLURS == bot_mw.SLURS
    assert mild_words.STRONG_SWEARS == bot_mw.STRONG_SWEARS

    samples = [
        "No fucking way these niggas pulled that shit off",
        "fuuuck sh1t b1tch f@ggot",
        "Dick Cheney read Moby Dick in Scunthorpe class",
        "Dick Van Dyke graduated cum laude",
        r"{\an8}https://fuck.test/@shit #KeepFuck",
        r"fu-\Nck and sh-\nit",
    ]
    for s in samples:
        for mu in (True, False):
            assert mild_words.mask_text(s, mask_swears=mu, keep_exact=("#KeepFuck",)) == bot_mw.mask_text(
                s, mask_swears=mu, keep_exact=("#KeepFuck",)
            )
            assert mild_words.has_masked_word(s, mask_swears=mu) == bot_mw.has_masked_word(s, mask_swears=mu)
            assert mild_words.mostly_masked(s, mask_swears=mu) == bot_mw.mostly_masked(s, mask_swears=mu)


# ---------------------------------------------------------------------------
# MW8: Bundled fonts contain U+002A, line-fit bounds hold, and 1 short clip render
# ---------------------------------------------------------------------------

def test_mw8_bundled_fonts_contain_asterisk_and_line_fit_holds():
    for fname in BUNDLED_FONTS:
        fpath = ass_mod.FONTS_DIR / fname
        assert fpath.is_file(), f"missing bundled font {fpath}"
        assert _ttf_has_codepoint(fpath, 0x002A), f"font {fname} missing U+002A (*)"

    # Headline layout and hook layout fit within line-fit bounds after masking.
    raw_hl = "Chat said no fucking way these niggas pulled that shit off"
    masked_hl = mild_words.mask_text(raw_hl, mask_swears=True)
    lines, size = ass_mod.layout_headline(masked_hl)
    assert lines and ass_mod.HEADLINE_MIN_SIZE <= size <= ass_mod.HEADLINE_BASE_SIZE
    assert all("*" in " ".join(lines) for _ in (0,))

    hook_lay = cards.hook_layout(masked_hl)
    assert hook_lay["size"] >= cards.HOOK_SMALLEST
    assert hook_lay["w"] <= cards.HOOK_MAX_W + 1e-6


def test_mw8_mw1_mw6_short_clip_render_and_audio_untouched(tmp_path: Path):
    """Render one short (2.2s) synthetic clip with masked streamer speech and headline.

    Verifies:
    - Finished .ass masks streamer speech and headline while preserving word timings.
    - ffmpeg burns the masked subtitles cleanly with bundled FONTS_DIR (U+002A renders).
    - Drawn pixels appear in headline and caption bands.
    - MW1: spoken audio is never altered (decoded audio matches unmasked render).
    """
    try:
        ff = ffmpeg_bin.ffmpeg()
    except Exception:
        pytest.skip("no ffmpeg available")
    if not ffmpeg_bin.supports_captions():
        pytest.skip("ffmpeg lacks subtitles filter")

    duration = 2.2
    fps = 25
    src_w, src_h = 1280, 720
    out_w, out_h = 1080, 1920

    words = [
        {"text": "Chat,", "start": 0.10, "end": 0.40, "speaker": 0},
        {"text": "no", "start": 0.45, "end": 0.70, "speaker": 0},
        {"text": "fucking", "start": 0.75, "end": 1.20, "speaker": 0},
        {"text": "way", "start": 1.25, "end": 1.60, "speaker": 0},
        {"text": "shit!", "start": 1.65, "end": 2.05, "speaker": 0},
    ]
    ass_words = [ass_mod.Word(w["text"], w["start"], w["end"], speaker=0) for w in words]
    hook = {
        "text": "No fucking way he hit that",
        "archetype": "curiosity_gap",
        "start": 0.0,
        "end": duration,
        "start_s": 0.0,
        "end_s": duration,
    }
    unit = {
        "segments": [{"start": 0.0, "end": duration}],
        "duration": duration,
        "hook": hook,
        "layers": [
            {"type": "text_info", "role": "hook_overlay", "start_s": 0.0, "end_s": duration, "text": hook["text"]}
        ],
    }
    # Flat 16:9 crop trajectory in BANDS layout so headline and captions always place cleanly.
    n_frames = int(round(duration * fps))
    trajs = [{"fps": float(fps), "clip_start": 0.0, "clip_end": duration, "layout": layouts.BANDS, "frames": [[0.0, 0.0, float(src_w), float(src_h)]] * n_frames, "faces": [[] for _ in range(n_frames)]}]
    opts = AutoclipOptions(picture_layout="bands", info_card=False, graphics=False, mask_swears=True)
    pieces = [accents.Piece(src_a=0.0, src_b=duration, out_a=0.0, part=0)]

    scr = screen_plan.arrange(
        unit, words, trajs, pieces, opts, hook=hook, captions=True, layout=layouts.BANDS
    )
    assert scr is not None

    ass_masked = ac_render.build_unit_ass(
        unit, [ass_words], [[]], "viral_gold", False, "", screen=scr, mask_swears=True
    )
    plain = " ".join(_dialogue_plain_text(l) for l in _dialogue_lines(ass_masked))
    assert "fucking" not in plain.lower()
    assert "shit" not in plain.lower()
    assert "f**king" in plain.lower()
    assert "sh*t" in plain.lower()

    ass_path = tmp_path / "masked.ass"
    ass_path.write_text(ass_masked, encoding="utf-8")

    src = tmp_path / "src.mp4"
    res = subprocess.run(
        [
            ff, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=#102030:s={src_w}x{src_h}:r={fps}:d={duration:.2f}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={duration:.2f}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            str(src),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    out_masked = tmp_path / "out_masked.mp4"
    out_plain = tmp_path / "out_plain.mp4"
    ac_render.render_unit(
        str(src), out_masked, [{"start": 0.0, "end": duration}], trajs, ass_path, ass_mod.FONTS_DIR,
        lufs=-14.0, true_peak=-1.0, src_w=src_w, src_h=src_h, source_fps=float(fps),
    )
    ac_render.render_unit(
        str(src), out_plain, [{"start": 0.0, "end": duration}], trajs, None, ass_mod.FONTS_DIR,
        lufs=-14.0, true_peak=-1.0, src_w=src_w, src_h=src_h, source_fps=float(fps),
    )
    assert out_masked.is_file() and out_plain.is_file()

    # Verify captions/headline pixels were actually drawn on the frame at t=1.0s.
    dec_m = subprocess.run(
        [ff, "-v", "error", "-ss", "1.0", "-i", str(out_masked), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    )
    dec_p = subprocess.run(
        [ff, "-v", "error", "-ss", "1.0", "-i", str(out_plain), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    )
    frame_m = np.frombuffer(dec_m.stdout, dtype=np.uint8).reshape((out_h, out_w, 3))
    frame_p = np.frombuffer(dec_p.stdout, dtype=np.uint8).reshape((out_h, out_w, 3))
    diff = np.abs(frame_m.astype(np.int16) - frame_p.astype(np.int16)).max(axis=2)
    assert int((diff > 25).sum()) > 500, "expected visible rendered text pixels on the frame"

    # MW1: spoken audio is never altered by masking.
    def _decode_pcm(path: Path) -> np.ndarray:
        p = subprocess.run(
            [ff, "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
            capture_output=True, check=True,
        )
        return np.frombuffer(p.stdout, dtype=np.int16)

    pcm_m = _decode_pcm(out_masked)
    pcm_p = _decode_pcm(out_plain)
    assert len(pcm_m) == len(pcm_p) and len(pcm_m) > 1000
    assert np.array_equal(pcm_m, pcm_p), "MW1 breach: masking altered the rendered audio stream"
