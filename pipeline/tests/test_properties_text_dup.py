"""Hypothesis property tests for sentences/ends, duplicate handling, phash, and hook echo
(S1-S3, D1-D4, P1-P2, E1-E3).

Written against ROUND-SPEC.md and earlier round specifications only.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import string
import tempfile
from pathlib import Path
from typing import Any, Iterator

import pytest
from hypothesis import given, settings, strategies as st

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import (
    frame1,
    guard,
    lengths,
    originality,
    phash,
    text,
    voice,
)
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers_b import answer_headline


EPS = 1e-6
AMP_LOUD = 10.0 ** (-24.0 / 20.0)

BRIEF_TEXT = (
    "Live studio finals in Los Angeles, round five bonus prize. "
    "Chicago regional qualifier jackpot stage."
)

VOCAB_WORDS = (
    "alpha",
    "bravo",
    "charlie",
    "delta",
    "echo",
    "foxtrot",
    "left-turn",
    "lane",
    "seconds",
    "possible",
    "showdown",
    "points",
    "it's",
    "wasn't",
    "500",
)


# ---------------------------------------------------------------------------
# Sentences and ends (S1, S2, S3)
# ---------------------------------------------------------------------------


@st.composite
def transcript_words_st(
    draw: st.DrawFn, *, min_words: int = 0, max_words: int = 22
) -> list[dict[str, Any]]:
    n = draw(st.integers(min_value=min_words, max_value=max_words))
    cur = round(
        draw(st.floats(min_value=0.0, max_value=200.0, allow_nan=False, allow_infinity=False)),
        4,
    )
    out: list[dict[str, Any]] = []
    puncts = ["", "", "", ",", ";", ":", ".", "!", "?", '?"', "?'", "?)", '."']

    for i in range(n):
        dur = round(
            draw(
                st.one_of(
                    st.sampled_from([0.05, 0.15, 0.30, 0.80, 1.50, 3.20]),
                    st.floats(min_value=0.05, max_value=2.5, allow_nan=False, allow_infinity=False),
                )
            ),
            4,
        )
        base = VOCAB_WORDS[i % len(VOCAB_WORDS)]
        suffix = draw(st.sampled_from(puncts))
        w_end = round(cur + dur, 4)
        out.append({"word": base + suffix, "start": cur, "end": w_end})
        cur = w_end
        if i + 1 < n:
            gap = round(
                draw(
                    st.one_of(
                        st.just(0.0),
                        st.sampled_from(
                            [0.0, 0.01, 0.05, 0.06, 0.12, 0.35, 0.99, 1.00, 1.01, 2.50]
                        ),
                        st.floats(
                            min_value=0.0, max_value=3.0, allow_nan=False, allow_infinity=False
                        ),
                    )
                ),
                4,
            )
            cur = round(cur + gap, 4)
    return out


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(words=transcript_words_st(min_words=0))
def test_S1_partition_of_words(words: list[dict[str, Any]]) -> None:
    sents = text.sentences_of(words)
    assert all(len(s.words) > 0 for s in sents)
    flattened = [w for s in sents for w in s.words]
    assert flattened == words


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(words=transcript_words_st(min_words=0))
def test_S2_sentence_times(words: list[dict[str, Any]]) -> None:
    sents = text.sentences_of(words)
    for s in sents:
        assert s.start == s.words[0]["start"]
        assert s.end == s.words[-1]["end"]
    for i in range(len(sents) - 1):
        assert sents[i].end <= sents[i + 1].start + EPS


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(words=transcript_words_st(min_words=1), short=st.booleans())
def test_S3_end_time_for_bounds(words: list[dict[str, Any]], short: bool) -> None:
    sents = text.sentences_of(words)
    tail_pad = lengths.SHORT_TAIL_PAD_S if short else lengths.TAIL_PAD_S
    for i, s in enumerate(sents):
        et = lengths.end_time_for(sents, i, short=short)
        assert et >= s.end - EPS
        assert et <= s.end + tail_pad + EPS
        if i + 1 < len(sents):
            next_start = sents[i + 1].start
            assert et <= next_start
            if next_start - s.end > 0.05 + EPS:
                assert et < next_start


# ---------------------------------------------------------------------------
# Duplicate handling: shared_s and stage duplicate_moment (D1-D4)
# ---------------------------------------------------------------------------


@st.composite
def window_pair_st(draw: st.DrawFn) -> tuple[tuple[float, float], tuple[float, float]]:
    mode = draw(
        st.sampled_from(
            ["random", "disjoint", "touching", "a_contains_b", "b_contains_a", "equal"]
        )
    )
    a0 = round(
        draw(st.floats(min_value=0.0, max_value=300.0, allow_nan=False, allow_infinity=False)), 3
    )
    d1 = round(
        draw(st.floats(min_value=5.0, max_value=90.0, allow_nan=False, allow_infinity=False)), 3
    )
    a1 = round(a0 + d1, 3)

    if mode == "equal":
        return (a0, a1), (a0, a1)
    if mode == "touching":
        d2 = round(
            draw(st.floats(min_value=5.0, max_value=90.0, allow_nan=False, allow_infinity=False)),
            3,
        )
        return (a0, a1), (a1, round(a1 + d2, 3))
    if mode == "disjoint":
        sep = round(
            draw(st.floats(min_value=0.01, max_value=50.0, allow_nan=False, allow_infinity=False)),
            3,
        )
        d2 = round(
            draw(st.floats(min_value=5.0, max_value=90.0, allow_nan=False, allow_infinity=False)),
            3,
        )
        b0 = round(a1 + sep, 3)
        return (a0, a1), (b0, round(b0 + d2, 3))
    if mode in ("a_contains_b", "b_contains_a"):
        f0 = draw(st.floats(min_value=0.0, max_value=0.4, allow_nan=False, allow_infinity=False))
        f1 = draw(st.floats(min_value=0.6, max_value=1.0, allow_nan=False, allow_infinity=False))
        inner = (round(a0 + f0 * d1, 3), round(a0 + f1 * d1, 3))
        if inner[1] <= inner[0]:
            inner = (a0, a1)
        return ((a0, a1), inner) if mode == "a_contains_b" else (inner, (a0, a1))

    b0 = round(
        draw(st.floats(min_value=0.0, max_value=300.0, allow_nan=False, allow_infinity=False)), 3
    )
    d2 = round(
        draw(st.floats(min_value=5.0, max_value=90.0, allow_nan=False, allow_infinity=False)), 3
    )
    return (a0, a1), (b0, round(b0 + d2, 3))


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(pair=window_pair_st())
def test_D1_shared_footage_properties(
    pair: tuple[tuple[float, float], tuple[float, float]],
) -> None:
    # HS2: shared footage is measured in source seconds.
    (a0, a1), (b0, b1) = pair
    w1 = {"segments": [{"start": a0, "end": a1}]}
    w2 = {"segments": [{"start": b0, "end": b1}]}
    s12 = guard.shared_s(w1, w2)
    s21 = guard.shared_s(w2, w1)

    assert s12 == pytest.approx(s21, abs=EPS)
    assert s12 == pytest.approx(max(0.0, min(a1, b1) - max(a0, b0)), abs=EPS)
    assert 0.0 <= s12 <= min(a1 - a0, b1 - b0) + EPS

    if a1 <= b0 or b1 <= a0:
        assert s12 == 0.0

    if (a0 <= b0 and b1 <= a1) or (b0 <= a0 and a1 <= b1):
        assert s12 == pytest.approx(min(a1 - a0, b1 - b0), abs=EPS)


DUP_SENT_TAGS = tuple(f"tag{i:02d}marker" for i in range(24))
# Spaced by 10 weighted LLM points per tier so loop/pacing differences (< 5 pts)
# never cause prepublish_score ties or rank inversions across clip lengths.
DUP_SCORE_TIERS = (
    (10, 10, 10),
    (8, 8, 8),
    (6, 6, 6),
    (4, 4, 4),
    (2, 2, 2),
)


def _span_sentence_dup(line: str, start: float, end: float) -> list[dict[str, Any]]:
    tokens = line.split()
    n = len(tokens)
    total = end - start
    gap = min(0.03, (total * 0.12) / max(1, n - 1)) if n > 1 else 0.0
    word_dur = (total - gap * (n - 1)) / n
    out: list[dict[str, Any]] = []
    cur = start
    for i, tok in enumerate(tokens):
        w_start = round(cur, 4)
        w_end = round(end, 4) if i == n - 1 else round(cur + word_dur, 4)
        out.append({"word": tok, "start": w_start, "end": w_end, "_seg": 0})
        cur = w_end + gap
    return out


def _build_dup_transcript() -> tuple[list[dict[str, Any]], list[tuple[float, float]]]:
    words: list[dict[str, Any]] = []
    cur = 2.0
    for tag in DUP_SENT_TAGS:
        line = f"Nobody guessed box {tag} yet and ten thousand dollars is still on the table!"
        s_start = round(cur, 3)
        s_end = round(cur + 3.6, 3)
        words.extend(_span_sentence_dup(line, s_start, s_end))
        cur = round(s_end + 0.45, 3)
    sents = text.sentences_of(words)
    bounds = [(s.start, round(lengths.end_time_for(sents, i), 3)) for i, s in enumerate(sents)]
    return words, bounds


DUP_WORDS, DUP_BOUNDS = _build_dup_transcript()


class _DupStageClient:
    backend = "gemini"
    model = "fake-model"

    def __init__(self, clist: list[dict[str, Any]]):
        self.clist = clist

    def _entry_for(self, cid: int, block: str) -> dict[str, Any]:
        spec = self.clist[cid]
        end_word = spec["_end_tag"]
        s_val = n_val = p_val = spec["hook"]
        lines = re.findall(r"(?m)^\[(\d+)\]\s+(.*)$", block)
        p_idx = next(
            (int(k) for k, txt in lines if end_word in txt.lower()),
            int(lines[-1][0]) if lines else 0,
        )
        return {
            "sendability": s_val,
            "niche_fit": n_val,
            "payoff_complete": p_val,
            "payoff_sentence": p_idx,
            "violates_brief": False,
            "violation_reason": "",
            "sponsor_read": False,
            "context_card": "Live studio finals tonight, a big bonus prize round",
            "card_adds_info": True,
            "vo_line": "",
            "vo_position": "hook",
            "sensitive_topic": False,
        }

    @proves_cards
    def generate_json(self, prompt: str, schema: dict[str, Any], images: Any = None) -> dict[str, Any]:
        props = (schema or {}).get("properties", {})
        if "edits" in props:
            return {"edits": []}
        if "sendability" in props:
            m = re.search(r"===\s*Clip\s+(\d+)\b", prompt)
            cid = int(m.group(1)) if m else len(self.clist) - 1
            return self._entry_for(cid, prompt)
        if "clips" in props:
            item_props = ((props["clips"].get("items") or {}).get("properties") or {})
            if "sendability" in item_props:
                headers = list(re.finditer(r"===\s*Clip\s+(\d+)\b[^=]*===", prompt))
                out = []
                for hi, m in enumerate(headers):
                    cid = int(m.group(1))
                    next_pos = headers[hi + 1].start() if hi + 1 < len(headers) else len(prompt)
                    out.append({"index": cid, **self._entry_for(cid, prompt[m.end() : next_pos])})
                return {"clips": out}
            if "understandable" in item_props:
                mids = [int(m.group(1)) for m in re.finditer(r"Clip\s+(\d+):", prompt)] or [0]
                return {
                    "clips": [
                        {"index": c, "understandable": True, "reason": "ok", "rewrite": ""}
                        for c in mids
                    ]
                }
        return answer_headline(prompt, schema, self._line_for)

    def _line_for(self, speech):
        matches = list(re.finditer(r"guessed box (tag(\d+)marker) yet", speech))
        assert matches, speech
        proof = matches[-1][0]
        tag, number = matches[-1].groups()
        # HS2: checker pull is independent of the planner's score.
        return f"Contestants fail to guess box {tag}", "Contestants", proof, 6 + int(number) / 6


@contextmanager
def _offline_dup_workspace() -> Iterator[dict[str, Any]]:
    old_home = os.environ.get("PUBLIKCLIP_HOME")
    old_make_client = llm_mod.make_client
    old_ensure = registry.ensure
    old_ffmpeg = ffmpeg_bin.ffmpeg
    old_kokoro_ready = voice.kokoro_ready
    old_voice_avail = voice.available
    old_kokoro_obj = voice._kokoro
    old_face_loader = frame1.load_face_detector

    ffmpeg_bin.resolve.cache_clear()
    try:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            os.environ["PUBLIKCLIP_HOME"] = str(root / "home")
            registry.ensure = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
            ffmpeg_bin.ffmpeg = lambda: (_ for _ in ()).throw(FileNotFoundError("offline"))
            voice.kokoro_ready = lambda *a, **k: False
            voice.available = lambda *a, **k: False
            frame1.load_face_detector = lambda *a, **k: None

            media = root / "media.mp4"
            media.write_bytes(b"")
            n_frames = int(130.0 / 0.1) + 15
            curve = {
                "grid_sec": 0.1,
                "rms": [AMP_LOUD] * n_frames,
                "arousal": [AMP_LOUD] * n_frames,
                "arousal_grid_sec": 0.1,
            }
            curves_path = root / "curves.json"
            curves_path.write_text(json.dumps(curve))

            settings = config.Settings(
                profile="autoclip",
                autoclip={
                    "tighten": False,
                    "min_length_s": 5.0,
                    "max_length_s": 90.0,
                    "length_bucket": "45-75",
                    "max_clips": 20,
                    "two_layer_share": 0.0,
                    "brief_text": BRIEF_TEXT,
                    "paid_campaign": False,  # HS2: background for the planner only.
                },
            )
            job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
            yield {
                "job": job,
                "media": media,
                "curves_path": curves_path,
                "settings": settings,
                "stage": AutoclipStage(),
            }
    finally:
        if old_home is None:
            os.environ.pop("PUBLIKCLIP_HOME", None)
        else:
            os.environ["PUBLIKCLIP_HOME"] = old_home
        llm_mod.make_client = old_make_client
        registry.ensure = old_ensure
        ffmpeg_bin.ffmpeg = old_ffmpeg
        ffmpeg_bin.resolve.cache_clear()
        voice.kokoro_ready = old_kokoro_ready
        voice.available = old_voice_avail
        voice._kokoro = old_kokoro_obj
        frame1.load_face_detector = old_face_loader


def _run_dup_clips(ws: dict[str, Any], clist: list[dict[str, Any]]) -> dict[str, Any]:
    llm_mod.make_client = lambda *a, _cl=clist, **k: _DupStageClient(_cl)
    word_end = float(DUP_WORDS[-1]["end"])
    prior = {
        "ingest": {
            "media_path": str(ws["media"]),
            "title": "Duplicate Property Test",
            "probe": {"duration_sec": 130.0, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": DUP_WORDS}],
            "word_count": len(DUP_WORDS),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": DUP_WORDS}],
        },
        "events": {"timeline": [], "curves_path": str(ws["curves_path"])},
        "candidates": {
            "candidates": [
                {
                    "start": c["start"],
                    "end": c["end"],
                    "curve_score": c["score"],
                    "channel_scores": {},
                }
                for c in clist
            ]
        },
        "score": {"clips": clist},
    }
    ctx = queue._StageScopedContext(
        job=ws["job"],
        settings=ws["settings"],
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    return ws["stage"].run(ctx)


@st.composite
def dup_units_st(draw: st.DrawFn) -> tuple[list[dict[str, Any]], list[int]]:
    n_units = draw(st.integers(min_value=1, max_value=len(DUP_SCORE_TIERS)))
    chosen_ij: list[tuple[int, int]] = []
    for _ in range(n_units):
        i = draw(st.integers(min_value=0, max_value=21))
        j = draw(st.integers(min_value=i + 1, max_value=min(23, i + 17)))
        chosen_ij.append((i, j))

    tier_indices = draw(
        st.lists(
            st.integers(min_value=0, max_value=len(DUP_SCORE_TIERS) - 1),
            min_size=n_units,
            max_size=n_units,
            unique=True,
        )
    )

    clips = [_dup_clip(i, j, tier, idx) for idx, ((i, j), tier) in enumerate(zip(chosen_ij, tier_indices))]
    perm = draw(st.permutations(list(range(n_units))))
    return clips, perm


def _dup_clip(first: int, last: int, tier: int, index: int) -> dict[str, Any]:
    hook, _, _ = DUP_SCORE_TIERS[tier]
    score = hook / 10.0
    return {
        "start": DUP_BOUNDS[first][0],
        "end": DUP_BOUNDS[last][1],
        "score": score,
        "final_score": score,
        "summary": f"unit_{index}",
        "hook": hook,
        "hook_type": "claim",
        "funniness": 5,
        "shock": 7,
        "curiosity_gap": hook,
        "value": 6,
        "_end_tag": DUP_SENT_TAGS[last],
    }


def _source_window(unit: dict[str, Any]) -> tuple[float, float]:
    return unit["start"], unit["end"]


def test_D2_kept_units_overlap_bound() -> None:
    with _offline_dup_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(item=dup_units_st())
        def _prop(item: tuple[list[dict[str, Any]], list[int]]) -> None:
            clips, _ = item
            out = _run_dup_clips(ws, clips)
            kept = list(out["units"].values())
            for x in range(len(kept)):
                for y in range(x + 1, len(kept)):
                    # HS2: use an independent oracle on the untrimmed source ranges.
                    a, b = _source_window(kept[x])
                    c, d = _source_window(kept[y])
                    assert min(b, d) - max(a, c) <= 5.0 + EPS

        _prop()


def test_D3_order_independence() -> None:
    with _offline_dup_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(item=dup_units_st())
        def _prop(item: tuple[list[dict[str, Any]], list[int]]) -> None:
            clips, perm = item
            shuffled = [clips[k] for k in perm]
            out1 = _run_dup_clips(ws, clips)
            out2 = _run_dup_clips(ws, shuffled)
            windows_1 = {_source_window(u) for u in out1["units"].values()}
            windows_2 = {_source_window(u) for u in out2["units"].values()}
            assert windows_1 == windows_2

        _prop()


def test_D4_highest_headline_pull_kept() -> None:
    with _offline_dup_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(first=st.integers(0, 17), scenes=st.integers(3, 5), flipped=st.booleans())
        def _prop(first: int, scenes: int, flipped: bool) -> None:
            # HS2: the two windows share at least two full sentences, over 5 seconds.
            # The later one has the stronger headline and the weaker planning score.
            early = _dup_clip(first, first + scenes - 1, 0, 0)
            late = _dup_clip(first + 1, first + scenes, 2, 1)
            clips = [late, early] if flipped else [early, late]
            out = _run_dup_clips(ws, clips)
            kept, = out["units"].values()
            assert kept["headline"]["pull"] == pytest.approx(6 + (first + scenes) / 6)
            assert late["_end_tag"] in kept["headline"]["text"]
            rejected, = out["rejected"].values()
            assert "duplicate_moment" in rejected["reasons"]

        _prop()

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(item=dup_units_st())
        def _prop_general(item: tuple[list[dict[str, Any]], list[int]]) -> None:
            # HS2: across any overlapping set, the strongest headline pull is never dropped.
            clips, _perm = item
            out = _run_dup_clips(ws, clips)
            kept = list(out["units"].values())
            assert kept
            best_pull = max(6 + int(re.search(r"tag(\d+)marker", c["_end_tag"]).group(1)) / 6 for c in clips)
            assert max(u["headline"]["pull"] for u in kept) == pytest.approx(best_pull)

        _prop_general()


# ---------------------------------------------------------------------------
# Perceptual hashes (P1, P2)
# ---------------------------------------------------------------------------


hash64_st = st.one_of(
    st.integers(min_value=0, max_value=(1 << 64) - 1).map(lambda x: f"{x:016x}"),
    st.binary(min_size=72, max_size=72).map(phash.dhash_from_luma),
)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(a=hash64_st, b=hash64_st, c=hash64_st)
def test_P1_hamming_metric(a: str, b: str, c: str) -> None:
    dab = phash.hamming(a, b)
    dba = phash.hamming(b, a)
    dbc = phash.hamming(b, c)
    dac = phash.hamming(a, c)

    assert dab == dba
    assert phash.hamming(a, a) == 0
    assert 0 <= dab <= 64
    assert dac <= dab + dbc


@st.composite
def phash_dup_bundle_st(draw: st.DrawFn) -> tuple[str, list[str], list[str], int, int]:
    base_int = draw(st.integers(min_value=0, max_value=(1 << 64) - 1))
    h = f"{base_int:016x}"
    n_known = draw(st.integers(min_value=0, max_value=6))
    known: list[str] = []
    for _ in range(n_known):
        if draw(st.booleans()):
            flips = draw(st.sets(st.integers(min_value=0, max_value=63), max_size=20))
            mask = 0
            for bit in flips:
                mask |= 1 << bit
            known.append(f"{base_int ^ mask:016x}")
        else:
            known.append(draw(hash64_st))
    extra = draw(st.lists(hash64_st, min_size=0, max_size=4))
    d1 = draw(st.integers(min_value=0, max_value=64))
    d2 = draw(st.integers(min_value=d1, max_value=64))
    return h, known, extra, d1, d2


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=phash_dup_bundle_st())
def test_P2_is_duplicate_monotone(bundle: tuple[str, list[str], list[str], int, int]) -> None:
    h, known, extra, d1, d2 = bundle
    assert phash.is_duplicate(h, [], d1) is None

    matched = phash.is_duplicate(h, known, d1)
    if matched is not None:
        assert phash.is_duplicate(h, known, d2) is not None
        assert phash.is_duplicate(h, known + extra, d1) is not None
        assert phash.is_duplicate(h, extra + known, d1) is not None


# ---------------------------------------------------------------------------
# Hook echo (E1, E2, E3)
# ---------------------------------------------------------------------------


MID_PUNCTS = ("", "", ",", ";", ":")
END_PUNCTS = (".", "!", "?", '."', "?'", "!)", "?]")


@st.composite
def opening_sentences_st(
    draw: st.DrawFn, *, min_first_words: int = 2
) -> tuple[list[list[str]], str]:
    n_sents = draw(st.integers(min_value=1, max_value=4))
    sents_tokens: list[list[str]] = []
    for s_i in range(n_sents):
        lo = min_first_words if s_i == 0 else 1
        n_w = draw(st.integers(min_value=lo, max_value=9))
        toks: list[str] = []
        for w_i in range(n_w):
            base = draw(st.sampled_from(VOCAB_WORDS))
            if draw(st.booleans()):
                base = base.capitalize()
            if w_i == n_w - 1:
                end_p = draw(st.sampled_from(END_PUNCTS))
                toks.append(base + end_p)
            else:
                mid_p = draw(st.sampled_from(MID_PUNCTS))
                toks.append(base + mid_p)
        sents_tokens.append(toks)
    opening_lines = " ".join(" ".join(s) for s in sents_tokens)
    return sents_tokens, opening_lines


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(
    data=opening_sentences_st(min_first_words=2),
    frac=st.floats(min_value=0.0, max_value=0.999),
)
def test_E1_opening_prefix_echo(data: tuple[list[list[str]], str], frac: float) -> None:
    sents_tokens, opening_lines = data
    first_sent = sents_tokens[0]
    m = len(first_sent)
    n = max(1, min(m - 1, int(frac * (m - 1)) + 1))

    inside_rewrite = " ".join(first_sent[:n])
    whole_first_rewrite = " ".join(first_sent[:m])

    assert originality.is_mid_sentence_echo(inside_rewrite, opening_lines) is True
    assert originality.is_mid_sentence_echo(whole_first_rewrite, opening_lines) is False


@st.composite
def echo_case_punct_st(draw: st.DrawFn) -> tuple[str, str, list[bool]]:
    sents_tokens, opening_lines = draw(opening_sentences_st(min_first_words=2))
    flat = [tok for s in sents_tokens for tok in s]
    kind = draw(st.sampled_from(["prefix_inside", "whole_first", "mutated", "decorated_prefix"]))

    if kind == "prefix_inside":
        n = draw(st.integers(min_value=1, max_value=len(sents_tokens[0]) - 1))
        chosen = list(sents_tokens[0][:n])
    elif kind == "whole_first":
        chosen = list(sents_tokens[0])
    elif kind == "decorated_prefix":
        n = draw(st.integers(min_value=1, max_value=len(flat)))
        chosen = []
        for w in flat[:n]:
            lead = draw(st.sampled_from(["", '"', "(", "'"]))
            trail = draw(st.sampled_from(["", ",", "!", "?", ".", '"', ")"]))
            chosen.append(f"{lead}{w}{trail}")
    else:
        n = draw(st.integers(min_value=1, max_value=min(8, len(flat))))
        chosen = list(flat[:n])
        pos = draw(st.integers(min_value=0, max_value=n - 1))
        chosen[pos] = "unrelatedword"

    rewrite = " ".join(chosen)
    case_mask = draw(st.lists(st.booleans(), min_size=len(rewrite), max_size=len(rewrite)))
    return rewrite, opening_lines, case_mask


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(item=echo_case_punct_st())
def test_E2_case_and_punctuation_invariance(item: tuple[str, str, list[bool]]) -> None:
    rewrite, opening_lines, case_mask = item
    expected = originality.is_mid_sentence_echo(rewrite, opening_lines)

    mixed_case = "".join(
        ch.upper() if flag else ch.lower() for ch, flag in zip(rewrite, case_mask)
    )
    stripped_punct = rewrite.translate(str.maketrans("", "", string.punctuation))

    assert originality.is_mid_sentence_echo(rewrite.lower(), opening_lines) is expected
    assert originality.is_mid_sentence_echo(rewrite.upper(), opening_lines) is expected
    assert originality.is_mid_sentence_echo(mixed_case, opening_lines) is expected
    assert originality.is_mid_sentence_echo(stripped_punct, opening_lines) is expected


@st.composite
def non_echo_bundle_st(draw: st.DrawFn) -> tuple[str, str, str]:
    sents_tokens, opening_lines = draw(opening_sentences_st(min_first_words=2))
    flat = [tok for s in sents_tokens for tok in s]

    n = draw(st.integers(min_value=1, max_value=len(flat)))
    diff_words = [re.sub(r"[^\w]", "", w) for w in flat[:n]]
    pos = draw(st.integers(min_value=0, max_value=n - 1))
    replacement = next(
        cand for cand in ("zephyr", "quartz", "vortex") if cand != diff_words[pos].lower()
    )
    diff_words[pos] = replacement
    diff_rewrite = " ".join(diff_words)

    extra_n = draw(st.integers(min_value=1, max_value=4))
    longer_rewrite = " ".join(flat + ["extra"] * extra_n)
    return opening_lines, diff_rewrite, longer_rewrite


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=non_echo_bundle_st())
def test_E3_non_prefix_empty_or_longer_not_echo(bundle: tuple[str, str, str]) -> None:
    opening_lines, diff_rewrite, longer_rewrite = bundle
    assert originality.is_mid_sentence_echo("", opening_lines) is False
    assert originality.is_mid_sentence_echo("   ", opening_lines) is False
    assert originality.is_mid_sentence_echo(longer_rewrite, opening_lines) is False
    assert originality.is_mid_sentence_echo(diff_rewrite, opening_lines) is False
