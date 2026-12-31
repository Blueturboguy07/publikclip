"""Focused and property-based tests for engine mutation gaps (Ranks 1 to 9 of ROUND-SPEC.md).

Covers Ranks 1 through 9 only (skipping contract-edge Ranks 10 through 14), driving
public entry points and full AutoclipStage runs offline with complete restoration of
environment variables, monkeypatches, and module caches after every test.
"""

from __future__ import annotations

import copy
import json
import string
from pathlib import Path
from typing import Any

from hypothesis import configuration as hyp_config, given, settings, strategies as st
import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import (
    frame1,
    guard,
    lengths,
    originality,
    phash,
    tighten,
    voice,
)
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, renderer
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_muted_rewrite_echo import (
    REFUSED_ECHO_NOTE,
    _MutedJudgeClient,
    _anchor_clip,
    _append_tail_sentences,
    _place_tokens,
)
from tests.test_tighten_fourth_pass import _curve_with_arousal
from tests.test_tighten_partial import _make_curve, _make_words, _pf
from tests.test_tighten_stage import (
    _FakeSpokenClient,
    _score_clip,
    build_curves,
)
from tests.test_wordless_gate import AMP_MINUS_25
from tests.test_wordless_gate_extend_neighbours import (
    CANDIDATE_SENT_END,
    DEFAULT_STAGE_OPTS,
    EXPECTED_EXTENDED_END,
    SURVIVING_LATE_START,
    TARGET_END,
    TARGET_START,
    _NeighbourStageClient,
    _build_real_footage_timeline,
    _fill_calm_speech,
    _span_sentence,
)


@pytest.fixture(autouse=True)
def _isolated_offline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate PUBLIKCLIP_HOME, disable all network/model/binary fetches, and restore caches."""
    orig_kokoro = voice._kokoro  # noqa: SLF001
    orig_vt_checked = renderer._vt_checked  # noqa: SLF001
    ffmpeg_bin.resolve.cache_clear()
    hyp_config.set_hypothesis_home_dir(tmp_path / "hyp_home")

    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "isolated_home"))
    monkeypatch.setattr(
        registry,
        "ensure",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: False)
    monkeypatch.setattr(
        ffmpeg_bin,
        "ffmpeg",
        lambda: (_ for _ in ()).throw(FileNotFoundError("offline")),
    )
    monkeypatch.setattr(voice, "kokoro_ready", lambda *a, **k: False)
    monkeypatch.setattr(voice, "available", lambda *a, **k: False)
    monkeypatch.setattr(frame1, "load_face_detector", lambda *a, **k: None)

    try:
        yield
    finally:
        voice._kokoro = orig_kokoro  # noqa: SLF001
        renderer._vt_checked = orig_vt_checked  # noqa: SLF001
        ffmpeg_bin.resolve.cache_clear()
        hyp_config.set_hypothesis_home_dir(None)


def _run_spoken_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    *,
    curve: dict[str, Any] | None = None,
    client: _FakeSpokenClient | None = None,
    autoclip_opts: dict[str, Any] | None = None,
    run_tag: str = "stage_run",
) -> dict[str, Any]:
    """Run AutoclipStage.run offline against synthetic transcript words, clips, and curves."""
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    active_client = client if client is not None else _NeighbourStageClient()
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: active_client)

    media = sub / "source.mp4"
    media.write_bytes(b"")

    word_end = float(words[-1]["end"]) if words else 0.0
    clip_end = max((float(c["end"]) for c in clips), default=0.0)
    duration = max(word_end, clip_end, 45.0) + 15.0

    curves_path = sub / "curves.json"
    if curve is None:
        curves_payload = build_curves(words, duration)
    else:
        curves_payload = _curve_with_arousal(curve)
    curves_path.write_text(json.dumps(curves_payload), encoding="utf-8")

    opts = {**DEFAULT_STAGE_OPTS, **(autoclip_opts or {})}
    settings_obj = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings_obj.to_json()))

    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Mutation Gap Stage Test",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": copy.deepcopy(words)}],
            "word_count": len(words),
        },
        "diarize": {
            "segments": [
                {"start": 0.0, "end": word_end, "speaker": 0, "words": copy.deepcopy(words)}
            ],
        },
        "events": {"timeline": [], "curves_path": str(curves_path)},
        "candidates": {
            "candidates": [
                {
                    "start": c["start"],
                    "end": c["end"],
                    "curve_score": c["score"],
                    "channel_scores": {},
                }
                for c in clips
            ]
        },
        "score": {"clips": copy.deepcopy(clips)},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings_obj,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    return AutoclipStage().run(ctx)


def _unit_dict(
    index: int,
    start: float,
    end: float,
    hook_text: str | None,
    *,
    include_overlay_key: bool = True,
) -> dict[str, Any]:
    unit: dict[str, Any] = {
        "index": index,
        "start": start,
        "end": end,
        "segments": [{"start": start, "end": end}],
    }
    if include_overlay_key:
        unit["hook_overlay"] = None if hook_text is None else {"text": hook_text}
    return unit


# ===========================================================================
# Rank 1: Muted-viewer hook echo check with standalone punctuation and
# punctuation-only rewrites
# ===========================================================================


@pytest.mark.parametrize(
    ("opening_lines", "complete_rewrite", "incomplete_rewrite"),
    [
        ("Wait for this ? Keep watching now.", "Wait for this", "Wait for"),
        ("Wait for this . Keep watching now.", "Wait for this", "Wait for"),
        ("Wait for this ! Keep watching now.", "Wait for this", "Wait for"),
        ('Wait for this ?" Keep watching now.', "Wait for this", "Wait for"),
        ("Wait for this ! ) Keep watching now.", "Wait for this", "Wait"),
    ],
)
def test_rank1_1_space_separated_terminal_punctuation_unit(
    opening_lines: str,
    complete_rewrite: str,
    incomplete_rewrite: str,
) -> None:
    assert originality.is_mid_sentence_echo(complete_rewrite, opening_lines) is False
    assert originality.is_mid_sentence_echo(incomplete_rewrite, opening_lines) is True


def test_rank1_1_space_separated_terminal_punctuation_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor_words, anchor_clip = _anchor_clip(60.0)

    # Complete first sentence before standalone "?" -> accepted rewrite (not refused).
    s1_ok = _place_tokens(["Wait", "for", "this", "?"], 2.0, 3.45)
    s2_ok = _place_tokens(["Keep"], 3.65, 3.88) + _place_tokens(
        ["watching", "right", "now."], 4.10, 5.10
    )
    words_ok, end_ok = _append_tail_sentences(s1_ok + s2_ok, 5.10)
    clip_ok = _score_clip(2.0, round(end_ok + 0.2, 4), score=0.92)

    client_ok = _MutedJudgeClient(
        muted_replies={0: {"understandable": False, "reason": "unclear", "rewrite": "Wait for this"}}
    )
    out_ok = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_ok + anchor_words,
        [clip_ok, anchor_clip],
        client=client_ok,
        # HS1: separate muted-rewrite pass runs when info_card is switched on.
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "info_card": True},
        run_tag="r1_1_stage_accept",
    )
    u0_ok = out_ok["units"]["0"]
    assert u0_ok["muted_pass"] is True
    assert u0_ok["muted_rewritten"] is True
    assert u0_ok["hook_overlay"]["text"] == "Wait for this"
    assert u0_ok.get("muted_note") != REFUSED_ECHO_NOTE

    # Incomplete prefix before standalone "?" -> refused as mid_sentence_echo.
    s1_mid = _place_tokens(["Wait", "right", "here", "for", "this", "?"], 2.0, 3.55)
    words_mid, end_mid = _append_tail_sentences(s1_mid + s2_ok, 5.10)
    clip_mid = _score_clip(2.0, round(end_mid + 0.2, 4), score=0.92)

    client_mid = _MutedJudgeClient(
        muted_replies={
            0: {"understandable": False, "reason": "unclear", "rewrite": "Wait right here"}
        }
    )
    out_mid = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_mid + anchor_words,
        [clip_mid, anchor_clip],
        client=client_mid,
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "info_card": True},
        run_tag="r1_1_stage_refuse",
    )
    u0_mid = out_mid["units"]["0"]
    assert u0_mid["muted_pass"] is True
    assert u0_mid["muted_rewritten"] is False
    assert u0_mid["muted_note"] == REFUSED_ECHO_NOTE


@pytest.mark.parametrize(
    "opening_lines",
    [
        "? Wait for this now.",
        "! Wait for this now.",
        ". Wait for this now.",
        "-- Wait for this now.",
        ", Wait for this now.",
        "... Wait for this now.",
    ],
)
def test_rank1_2_leading_standalone_punctuation_unit(opening_lines: str) -> None:
    assert originality.is_mid_sentence_echo("Wait for", opening_lines) is True
    assert originality.is_mid_sentence_echo("Wait for this", opening_lines) is True
    assert originality.is_mid_sentence_echo("Wait for this now", opening_lines) is False
    assert originality.is_mid_sentence_echo("Different hook line", opening_lines) is False


@pytest.mark.parametrize("lead_punct", ["?", "--"])
def test_rank1_2_leading_standalone_punctuation_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_punct: str,
) -> None:
    anchor_words, anchor_clip = _anchor_clip(60.0)
    s1 = _place_tokens([lead_punct, "Wait", "for", "this", "now."], 2.0, 3.60)
    s2 = _place_tokens(["Keep"], 3.75, 3.92) + _place_tokens(
        ["watching", "the", "final", "box."], 4.10, 5.20
    )
    words, end_t = _append_tail_sentences(s1 + s2, 5.20)
    clip = _score_clip(2.0, round(end_t + 0.2, 4), score=0.92)

    # Complete sentence rewrite aligns cleanly with actual words -> accepted.
    out_accept = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words + anchor_words,
        [clip, anchor_clip],
        client=_MutedJudgeClient(
            muted_replies={
                0: {"understandable": False, "reason": "unclear", "rewrite": "Wait for this now"}
            }
        ),
        # HS1: separate muted-rewrite pass runs when info_card is switched on.
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "info_card": True},
        run_tag=f"r1_2_accept_{lead_punct.encode().hex()}",
    )
    assert out_accept["units"]["0"]["muted_rewritten"] is True
    assert out_accept["units"]["0"]["hook_overlay"]["text"] == "Wait for this now"

    # Incomplete 3-word prefix aligns with first 3 words -> refused as mid_sentence_echo.
    out_refuse = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words + anchor_words,
        [clip, anchor_clip],
        client=_MutedJudgeClient(
            muted_replies={
                0: {"understandable": False, "reason": "unclear", "rewrite": "Wait for this"}
            }
        ),
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "info_card": True},
        run_tag=f"r1_2_refuse_{lead_punct.encode().hex()}",
    )
    assert out_refuse["units"]["0"]["muted_rewritten"] is False
    assert out_refuse["units"]["0"]["muted_note"] == REFUSED_ECHO_NOTE


@pytest.mark.parametrize(
    "opening_lines",
    [
        "Wait -- for this moment.",
        "Wait , for this moment.",
        "Wait ; for this moment.",
        "Wait : for this moment.",
    ],
)
def test_rank1_3_standalone_nonterminal_punctuation_between_words(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    opening_lines: str,
) -> None:
    assert originality.is_mid_sentence_echo("Wait", opening_lines) is True
    assert originality.is_mid_sentence_echo("Wait for", opening_lines) is True
    assert originality.is_mid_sentence_echo("Wait for this moment", opening_lines) is False

    if "--" in opening_lines:
        anchor_words, anchor_clip = _anchor_clip(60.0)
        s1 = _place_tokens(
            ["Wait", "right", "here", "--", "for", "this", "moment."], 2.0, 4.40
        )
        words, end_t = _append_tail_sentences(s1, 4.40)
        clip = _score_clip(2.0, round(end_t + 0.2, 4), score=0.92)
        out = _run_spoken_stage(
            tmp_path,
            monkeypatch,
            words + anchor_words,
            [clip, anchor_clip],
            client=_MutedJudgeClient(
                muted_replies={
                    0: {"understandable": False, "reason": "unclear", "rewrite": "Wait right here"}
                }
            ),
            # HS1: separate muted-rewrite pass runs when info_card is switched on.
            autoclip_opts={"tighten": False, "min_length_s": 8.0, "info_card": True},
            run_tag="r1_3_stage_dash",
        )
        assert out["units"]["0"]["muted_rewritten"] is False
        assert out["units"]["0"]["muted_note"] == REFUSED_ECHO_NOTE


@pytest.mark.parametrize(
    "rewrite",
    [
        "",
        "   ",
        "... ... ...",
        "?",
        "--",
        "! ? .",
    ],
)
@pytest.mark.parametrize(
    "opening_lines",
    [
        "",
        "Wait for this moment",
        "Wait for this moment.",
        "? -- !",
    ],
)
def test_rank1_4_zero_word_character_rewrites_return_false(
    rewrite: str,
    opening_lines: str,
) -> None:
    assert originality.is_mid_sentence_echo(rewrite, opening_lines) is False


_R1_WORDS = ("wait", "for", "this", "keep", "watching", "now", "moment", "alpha", "bravo", "500")
_R1_LEAD_QUOTES = ("", '"', "'", "(", "[")
_R1_FIRST_STANDALONES = ("", "?", "!", ".", "--", ",")
_R1_MID_PUNCTS = ("", ",", ";", ":", "--")
_R1_END_PUNCTS = ("", ".", "!", "?", "...", '."', "?'", "!)", "?]")


@st.composite
def _r1_punct_separation_st(draw: st.DrawFn) -> tuple[str, str, str, str]:
    n_sents = draw(st.integers(min_value=1, max_value=3))
    first_lead = draw(st.sampled_from(_R1_FIRST_STANDALONES))
    attached_toks: list[str] = [first_lead] if first_lead else []
    spaced_toks: list[str] = [first_lead] if first_lead else []
    plain_words: list[str] = []

    for _si in range(n_sents):
        nw = draw(st.integers(min_value=1, max_value=6))
        for wi in range(nw):
            w = draw(st.sampled_from(_R1_WORDS))
            if draw(st.booleans()):
                w = w.capitalize()
            plain_words.append(w)
            lq = draw(st.sampled_from(_R1_LEAD_QUOTES))
            tp = draw(st.sampled_from(_R1_END_PUNCTS if wi == nw - 1 else _R1_MID_PUNCTS))
            attached_toks.append(f"{lq}{w}{tp}")
            if lq:
                spaced_toks.append(lq)
            spaced_toks.append(w)
            if tp:
                if draw(st.booleans()):
                    spaced_toks.extend(list(tp))
                else:
                    spaced_toks.append(tp)

    mode = draw(st.sampled_from(["prefix", "decorated_prefix", "punct_only", "non_echo"]))
    if mode == "prefix":
        k = draw(st.integers(min_value=1, max_value=len(plain_words)))
        rw_att = " ".join(plain_words[:k])
        rw_spc = rw_att
    elif mode == "decorated_prefix":
        k = draw(st.integers(min_value=1, max_value=len(plain_words)))
        rw_att = " ".join(f"{w}?" if i == k - 1 else f"{w}," for i, w in enumerate(plain_words[:k]))
        rw_spc = " ".join(
            f"{w} ?" if i == k - 1 else f"{w} ," for i, w in enumerate(plain_words[:k])
        )
    elif mode == "punct_only":
        rw_att = "... ? !"
        rw_spc = ". . . ? !"
    else:
        rw_att = "unmatched phrase!"
        rw_spc = "unmatched phrase !"

    return rw_att, rw_spc, " ".join(attached_toks), " ".join(spaced_toks)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(rewrite=st.text(), opening_lines=st.text())
def test_rank1_prop_echo_never_raises_for_any_strings(
    rewrite: str,
    opening_lines: str,
) -> None:
    res = originality.is_mid_sentence_echo(rewrite, opening_lines)
    assert isinstance(res, bool)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=_r1_punct_separation_st())
def test_rank1_prop_echo_unchanged_when_punctuation_separated_by_spaces(
    bundle: tuple[str, str, str, str],
) -> None:
    rw_att, rw_spc, op_att, op_spc = bundle
    expected = originality.is_mid_sentence_echo(rw_att, op_att)
    assert originality.is_mid_sentence_echo(rw_att, op_spc) is expected
    assert originality.is_mid_sentence_echo(rw_spc, op_spc) is expected
    assert originality.is_mid_sentence_echo(rw_spc, op_att) is expected


# ===========================================================================
# Rank 2: Hook-text normalization and duplicate-hook rejection across
# non-overlapping clips
# ===========================================================================


def _two_clean_nonoverlapping_windows() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    words = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 13.0)
        + _span_sentence("Everyone watched the monitor beside the desk.", 13.2, 16.2)
        + _span_sentence("The producer checked the clipboard near the track.", 16.4, 19.65)
        + _span_sentence("Every contestant cheered beside the big wheel today.", 19.8, 23.0)
        + _span_sentence("She drove straight off stage with every single prize.", 23.2, 26.65)
        + _span_sentence("Ten thousand dollars hides inside box seven now!", 50.0, 53.0)
        + _span_sentence("They waited for the stage lights across the studio.", 53.2, 56.3)
        + _span_sentence("Everyone watched the monitor beside the curtain now.", 56.5, 59.8)
        + _span_sentence("The crowd applauded loudly beside the bonus wheel.", 60.0, 63.65)
    )
    return words, _score_clip(10.0, 27.0, score=0.90), _score_clip(50.0, 64.0, score=0.85)


@pytest.mark.parametrize(
    ("hook_a", "hook_b"),
    [
        ("! Watch This Now", "watch this now?"),
        ("...Watch This Now!!!", "  WATCH THIS NOW  "),
        ('"Watch, This: Now!"', "watch this now"),
    ],
)
@pytest.mark.parametrize("winner_idx", [0, 1])
def test_rank2_1_duplicate_hook_normalized_match_unit_and_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_a: str,
    hook_b: str,
    winner_idx: int,
) -> None:
    ua = _unit_dict(7, 0.0, 20.0, hook_a)
    ub = _unit_dict(9, 30.0, 50.0, hook_b)
    assert guard.duplicate_of(ub, [ua]) == (7, "duplicate_hook")
    assert guard.duplicate_of(_unit_dict(9, 30.0, 50.0, "watch that now?"), [ua]) is None

    words_pair, c0_base, c1_base = _two_clean_nonoverlapping_windows()
    loser_idx = 1 - winner_idx
    scores = {winner_idx: 0.95, loser_idx: 0.72}
    trips = {winner_idx: (10, 10, 10), loser_idx: (5, 5, 5)}

    c0 = {**c0_base, "score": scores[0], "final_score": scores[0]}
    c1 = {**c1_base, "score": scores[1], "final_score": scores[1]}

    def _variants(txt: str) -> dict[str, str]:
        return {
            k: txt
            for k in (
                "curiosity_gap",
                "bold_claim",
                "relatable_pain",
                "pattern_interrupt",
                "visual_shock",
            )
        }

    client = _NeighbourStageClient(
        plan_overrides={
            0: {
                "sendability": trips[0][0],
                "niche_fit": trips[0][1],
                "payoff_complete": trips[0][2],
                "hook_variants": _variants(hook_a),
            },
            1: {
                "sendability": trips[1][0],
                "niche_fit": trips[1][1],
                "payoff_complete": trips[1][2],
                "hook_variants": _variants(hook_b),
            },
        }
    )
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_pair,
        [c0, c1],
        curve=_make_curve(80.0, grid_sec=0.1, default_rms=0.1),
        client=client,
        # HS1: info_card=True uses plan hook_variants directly to test normalized duplicate_hook.
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "info_card": True},
        run_tag=f"r2_1_w{winner_idx}_{abs(hash((hook_a, hook_b))) % 10000}",
    )

    assert str(winner_idx) in out["units"]
    assert str(loser_idx) not in out["units"]
    rej = out["rejected"][str(loser_idx)]
    assert "duplicate_hook" in rej["reasons"]
    assert rej["duplicate_of"] == winner_idx


def test_rank2_2_uppercase_letters_lowercased_not_stripped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert guard.norm_text("BIG SHOCK") == "big shock"
    assert guard.norm_text("ABCDEFGHIJKLMNOPQRSTUVWXYZ") == "abcdefghijklmnopqrstuvwxyz"
    assert guard.norm_text("NBA Finals Moment") == "nba finals moment"
    assert guard.norm_text("NHL Finals Moment") == "nhl finals moment"

    u_nba = _unit_dict(0, 0.0, 20.0, "NBA Finals Moment")
    u_nhl = _unit_dict(1, 30.0, 50.0, "NHL Finals Moment")
    assert guard.duplicate_of(u_nhl, [u_nba]) is None

    words_pair, c0, c1 = _two_clean_nonoverlapping_windows()
    client = _NeighbourStageClient(
        plan_overrides={
            0: {
                "hook_variants": {
                    k: "NBA Finals Moment"
                    for k in (
                        "curiosity_gap",
                        "bold_claim",
                        "relatable_pain",
                        "pattern_interrupt",
                        "visual_shock",
                    )
                }
            },
            1: {
                "hook_variants": {
                    k: "NHL Finals Moment"
                    for k in (
                        "curiosity_gap",
                        "bold_claim",
                        "relatable_pain",
                        "pattern_interrupt",
                        "visual_shock",
                    )
                }
            },
        }
    )
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_pair,
        [c0, c1],
        curve=_make_curve(80.0, grid_sec=0.1, default_rms=0.1),
        client=client,
        autoclip_opts={"tighten": False, "min_length_s": 8.0},
        run_tag="r2_2_nba_nhl",
    )
    assert set(out["units"].keys()) == {"0", "1"}
    assert out["rejected"] == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("...Wait for it!", "wait for it"),
        ("! Watch This Now", "watch this now"),
        ("watch this now?", "watch this now"),
        ("!!!   Wait for it   ???", "wait for it"),
        ("---Wait for it---", "wait for it"),
    ],
)
def test_rank2_3_leading_and_trailing_spaces_stripped_after_punctuation_removal(
    raw: str,
    expected: str,
) -> None:
    assert guard.norm_text(raw) == expected


@pytest.mark.parametrize(
    ("hook_a", "hook_b", "include_key_a", "include_key_b"),
    [
        ("", "", True, True),
        (None, None, True, True),
        ("!!!", "???", True, True),
        ("... ...", "... ...", True, True),
        ("", None, True, True),
        (None, "...", True, True),
        (None, None, False, False),
    ],
)
def test_rank2_4_empty_none_or_punctuation_only_hooks_never_duplicate(
    hook_a: str | None,
    hook_b: str | None,
    include_key_a: bool,
    include_key_b: bool,
) -> None:
    assert guard.norm_text(hook_a) == ""
    assert guard.norm_text(hook_b) == ""
    ua = _unit_dict(0, 0.0, 20.0, hook_a, include_overlay_key=include_key_a)
    ub = _unit_dict(1, 30.0, 50.0, hook_b, include_overlay_key=include_key_b)
    assert guard.duplicate_of(ub, [ua]) is None


def test_rank2_4_stage_clips_without_hook_overlay_both_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words_pair, c0, c1 = _two_clean_nonoverlapping_windows()
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_pair,
        [c0, c1],
        curve=_make_curve(80.0, grid_sec=0.1, default_rms=0.1),
        # HS1: info_card=True provides the card layer when hook_overlay is off.
        autoclip_opts={"tighten": False, "min_length_s": 8.0, "hook_overlay": False, "info_card": True},
        run_tag="r2_4_no_overlay",
    )
    assert set(out["units"].keys()) == {"0", "1"}
    assert out["units"]["0"]["hook_overlay"] is None
    assert out["units"]["1"]["hook_overlay"] is None
    assert out["rejected"] == {}


_ASCII_ALNUM = string.ascii_letters + string.digits
_ASCII_PRINTABLE = string.ascii_letters + string.digits + string.punctuation + " 	"


@st.composite
def _r2_distinct_word_texts_st(draw: st.DrawFn) -> tuple[str, str, str, str]:
    any_text = draw(st.text(max_size=60))
    raw_ascii = draw(st.text(alphabet=_ASCII_PRINTABLE, max_size=60))
    words_a = draw(
        st.lists(
            st.text(alphabet=_ASCII_ALNUM, min_size=1, max_size=8),
            min_size=1,
            max_size=6,
        )
    )
    words_b = draw(
        st.lists(
            st.text(alphabet=_ASCII_ALNUM, min_size=1, max_size=8),
            min_size=1,
            max_size=6,
        )
    )
    if [w.lower() for w in words_a] == [w.lower() for w in words_b]:
        words_b = list(words_b) + ["extra9"]

    def _decorate(words: list[str]) -> str:
        parts: list[str] = []
        for w in words:
            lp = draw(st.text(alphabet=string.punctuation, max_size=3))
            tp = draw(st.text(alphabet=string.punctuation, max_size=3))
            parts.append(f"{lp}{w}{tp}")
        lead_ws = draw(st.sampled_from(["", " ", "  ", "! "]))
        trail_ws = draw(st.sampled_from(["", " ", "  ", " ?"]))
        return f"{lead_ws}{' '.join(parts)}{trail_ws}"

    return any_text, raw_ascii, _decorate(words_a), _decorate(words_b)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(bundle=_r2_distinct_word_texts_st())
def test_rank2_prop_norm_text_idempotent_case_insensitive_and_distinct_words(
    bundle: tuple[str, str, str, str],
) -> None:
    any_text, raw_ascii, text_a, text_b = bundle
    norm_any = guard.norm_text(any_text)
    assert guard.norm_text(norm_any) == norm_any

    norm_raw = guard.norm_text(raw_ascii)
    assert guard.norm_text(norm_raw) == norm_raw
    assert guard.norm_text(raw_ascii.lower()) == norm_raw
    assert guard.norm_text(raw_ascii.upper()) == norm_raw
    assert guard.norm_text(raw_ascii.swapcase()) == norm_raw

    norm_a = guard.norm_text(text_a)
    norm_b = guard.norm_text(text_b)
    assert guard.norm_text(norm_a) == norm_a
    assert guard.norm_text(text_a.upper()) == norm_a
    assert guard.norm_text(text_a.lower()) == norm_a
    assert guard.norm_text(text_a.swapcase()) == norm_a
    assert norm_a != norm_b


# ===========================================================================
# Rank 3: Neighbour conflict resolution when wordless-gate sentence extension
# meets or crosses a downstream clip
# ===========================================================================


def _shared_hook_variants(text_val: str) -> dict[str, str]:
    return {
        k: text_val
        for k in (
            "curiosity_gap",
            "bold_claim",
            "relatable_pain",
            "pattern_interrupt",
            "visual_shock",
        )
    }


def _build_rank3_downstream_timeline(
    *,
    b_first_word_start: float = 1058.793,
    b_end_word_end: float = 1067.65,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    words, curve = _build_real_footage_timeline()
    prefix = [w for w in words if w["end"] <= 1058.393 + 1e-4]
    w_cand = _span_sentence(
        "Nobody guessed box seven and ten thousand waits!",
        b_first_word_start,
        CANDIDATE_SENT_END,
    )
    if b_end_word_end > 1070.0:
        close_start = round(b_end_word_end - 3.45, 3)
        w_b_tail = _fill_calm_speech(1064.20, round(close_start - 0.15, 3)) + _span_sentence(
            "Every contestant watched the monitor right beside the desk.",
            close_start,
            b_end_word_end,
        )
    else:
        w_b_tail = _span_sentence(
            "Every contestant watched the monitor right beside the desk.",
            1064.20,
            b_end_word_end,
        )
    w_rest = _fill_calm_speech(round(b_end_word_end + 0.55, 3), 1092.50)
    w_late = [w for w in words if w["start"] >= SURVIVING_LATE_START - 1e-4]
    return prefix + w_cand + w_b_tail + w_rest + w_late, curve


@pytest.mark.parametrize(
    ("mode", "b_start", "b_end", "share_hook"),
    [
        ("over_half_after_orig_end", 1058.793, 1068.0, False),
        ("over_half_at_exact_orig_end", TARGET_END, 1068.0, False),
        ("shared_hook_under_half", 1058.793, 1088.0, True),
        ("shared_hook_at_exact_orig_end", TARGET_END, 1088.0, True),
    ],
)
def test_rank3_1_higher_scoring_upstream_extends_into_downstream_rejected_as_wordless_mid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    b_start: float,
    b_end: float,
    share_hook: bool,
) -> None:
    words, curve = _build_rank3_downstream_timeline(
        b_first_word_start=1058.793,
        b_end_word_end=1067.65 if b_end <= 1070.0 else 1087.65,
    )
    overrides: dict[int, dict[str, Any]] = {
        0: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
        1: {"sendability": 5, "niche_fit": 5, "payoff_complete": 5},
    }
    if share_hook:
        same = _shared_hook_variants("Identical Championship Jackpot Reveal")
        overrides[0]["hook_variants"] = dict(same)
        overrides[1]["hook_variants"] = dict(same)

    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [
            _score_clip(TARGET_START, TARGET_END, score=0.96, summary="higher upstream A"),
            _score_clip(b_start, b_end, score=0.68, summary="lower downstream B"),
        ],
        curve=curve,
        client=_NeighbourStageClient(plan_overrides=overrides),
        autoclip_opts={"min_length_s": 8.0},
        run_tag=f"r3_1_{mode}",
    )

    assert "0" not in out["units"]
    assert "0" in out["rejected"]
    assert out["rejected"]["0"]["reasons"] == ["wordless_mid"]
    assert "1" in out["units"]
    assert "1" not in out["rejected"]


@pytest.mark.parametrize(
    ("mode", "b_start", "b_end", "share_hook"),
    [
        ("over_half_after_orig_end", 1058.793, 1068.0, False),
        ("over_half_at_exact_orig_end", TARGET_END, 1068.0, False),
        ("shared_hook_after_orig_end", 1058.793, 1088.0, True),
        ("shared_hook_at_exact_orig_end", TARGET_END, 1088.0, True),
    ],
)
def test_rank3_2_lower_scoring_upstream_extends_into_downstream_rejected_as_wordless_mid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    b_start: float,
    b_end: float,
    share_hook: bool,
) -> None:
    words, curve = _build_rank3_downstream_timeline(
        b_first_word_start=1058.793,
        b_end_word_end=1067.65 if b_end <= 1070.0 else 1087.65,
    )
    overrides: dict[int, dict[str, Any]] = {
        0: {"sendability": 5, "niche_fit": 5, "payoff_complete": 5},
        1: {"sendability": 10, "niche_fit": 10, "payoff_complete": 10},
    }
    if share_hook:
        same = _shared_hook_variants("Identical Championship Jackpot Reveal")
        overrides[0]["hook_variants"] = dict(same)
        overrides[1]["hook_variants"] = dict(same)

    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [
            _score_clip(TARGET_START, TARGET_END, score=0.68, summary="lower upstream A"),
            _score_clip(b_start, b_end, score=0.96, summary="higher downstream B"),
        ],
        curve=curve,
        client=_NeighbourStageClient(plan_overrides=overrides),
        autoclip_opts={"min_length_s": 8.0},
        run_tag=f"r3_2_{mode}",
    )

    assert "0" not in out["units"]
    assert "0" in out["rejected"]
    rej0 = out["rejected"]["0"]
    assert rej0["reasons"] == ["wordless_mid"]
    assert "duplicate_moment" not in rej0["reasons"]
    assert "duplicate_hook" not in rej0["reasons"]
    assert "1" in out["units"]


def test_rank3_3_exact_abutment_keeps_both_vs_1ms_overlap_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words, curve = _build_real_footage_timeline()
    # First word of B at 1064.126 -> min(1063.726 + 0.35, 1064.126 - 0.05) == 1064.076 exact.
    words_abut = [w for w in words if w["end"] <= CANDIDATE_SENT_END + 1e-4]
    words_abut += _span_sentence(
        "Nobody guessed box seven and ten thousand waits!", 1064.126, 1067.20
    )
    words_abut += _fill_calm_speech(1067.35, 1088.00)
    words_abut += [w for w in words if w["start"] >= SURVIVING_LATE_START - 1e-4]

    # Exact abutment: clip B starts at exact EXPECTED_EXTENDED_END == 1064.076 -> both kept.
    out_abut = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_abut,
        [
            _score_clip(TARGET_START, TARGET_END, score=0.90),
            _score_clip(EXPECTED_EXTENDED_END, 1088.35, score=0.82),
        ],
        curve=curve,
        client=_NeighbourStageClient(),
        run_tag="r3_3_exact_abut",
    )
    assert set(out_abut["units"].keys()) == {"0", "1"}
    assert out_abut["units"]["0"]["end"] == pytest.approx(EXPECTED_EXTENDED_END, abs=1e-6)
    assert out_abut["units"]["1"]["start"] == pytest.approx(EXPECTED_EXTENDED_END, abs=1e-6)
    assert out_abut["units"]["0"]["end"] == out_abut["units"]["1"]["start"]
    assert out_abut["rejected"] == {}

    # 1 ms overlap across boundary: clip B starts at 1064.075 < 1064.076 -> A blocked as wordless_mid.
    out_cross = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_abut,
        [
            _score_clip(TARGET_START, TARGET_END, score=0.90),
            _score_clip(round(EXPECTED_EXTENDED_END - 0.001, 3), 1088.35, score=0.82),
        ],
        curve=curve,
        client=_NeighbourStageClient(),
        run_tag="r3_3_1ms_cross",
    )
    assert "0" not in out_cross["units"]
    assert out_cross["rejected"]["0"]["reasons"] == ["wordless_mid"]
    assert "1" in out_cross["units"]


@pytest.mark.parametrize(
    ("b_start", "b_first_word"),
    [
        (EXPECTED_EXTENDED_END, 1064.126),  # exact abutment (zero overlap)
        (1065.000, 1065.050),  # clean gap after extended end (zero overlap)
    ],
)
@pytest.mark.parametrize("winner_idx", [0, 1])
def test_rank3_3_zero_overlap_after_extension_still_checks_duplicate_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    b_start: float,
    b_first_word: float,
    winner_idx: int,
) -> None:
    words, curve = _build_real_footage_timeline()
    words_zero = [w for w in words if w["end"] <= CANDIDATE_SENT_END + 1e-4]
    words_zero += _span_sentence(
        "Nobody guessed box seven and ten thousand waits!",
        b_first_word,
        round(b_first_word + 3.10, 3),
    )
    words_zero += _fill_calm_speech(round(b_first_word + 3.25, 3), 1088.00)
    words_zero += [w for w in words if w["start"] >= SURVIVING_LATE_START - 1e-4]

    loser_idx = 1 - winner_idx
    scores = {winner_idx: 0.96, loser_idx: 0.70}
    trips = {winner_idx: (10, 10, 10), loser_idx: (5, 5, 5)}
    same = _shared_hook_variants("Identical Championship Jackpot Reveal")

    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_zero,
        [
            _score_clip(TARGET_START, TARGET_END, score=scores[0]),
            _score_clip(b_start, 1088.35, score=scores[1]),
        ],
        curve=curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {
                    "sendability": trips[0][0],
                    "niche_fit": trips[0][1],
                    "payoff_complete": trips[0][2],
                    "hook_variants": dict(same),
                },
                1: {
                    "sendability": trips[1][0],
                    "niche_fit": trips[1][1],
                    "payoff_complete": trips[1][2],
                    "hook_variants": dict(same),
                },
            }
        ),
        autoclip_opts={"info_card": True},  # HS1: uses plan hook_variants to test duplicate_hook.
        run_tag=f"r3_3_duphook_{b_start}_{winner_idx}",
    )

    assert str(winner_idx) in out["units"]
    assert str(loser_idx) not in out["units"]
    rej = out["rejected"][str(loser_idx)]
    assert rej["reasons"] == ["duplicate_hook"]
    assert rej["duplicate_of"] == winner_idx


@pytest.mark.parametrize("a_higher", [True, False])
def test_rank3_4_downstream_starting_at_exact_original_end_blocks_vs_before_original_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    a_higher: bool,
) -> None:
    words, curve = _build_rank3_downstream_timeline(
        b_first_word_start=1058.793,
        b_end_word_end=1087.65,
    )
    score_a, score_b = (0.95, 0.75) if a_higher else (0.75, 0.95)
    trip_a, trip_b = ((10, 10, 10), (6, 6, 6)) if a_higher else ((6, 6, 6), (10, 10, 10))

    # B starts at exact TARGET_END (1058.743) with distinct hook and <50% overlap -> blocks A.
    out_at = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [
            _score_clip(TARGET_START, TARGET_END, score=score_a),
            _score_clip(TARGET_END, 1088.0, score=score_b),
        ],
        curve=curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"sendability": trip_a[0], "niche_fit": trip_a[1], "payoff_complete": trip_a[2]},
                1: {"sendability": trip_b[0], "niche_fit": trip_b[1], "payoff_complete": trip_b[2]},
            }
        ),
        run_tag=f"r3_4_at_orig_{a_higher}",
    )
    assert "0" not in out_at["units"]
    assert out_at["rejected"]["0"]["reasons"] == ["wordless_mid"]
    assert "1" in out_at["units"]
    assert out_at["units"]["1"]["start"] == pytest.approx(TARGET_END, abs=1e-6)

    # Other side of exact boundary: B starts 1 ms before TARGET_END (1058.742 < 1058.743)
    # with <=50% overlap and distinct hook -> does NOT block A's extension; both kept.
    just_before = round(TARGET_END - 0.001, 3)
    out_before = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [
            _score_clip(TARGET_START, TARGET_END, score=score_a),
            _score_clip(just_before, 1088.0, score=score_b),
        ],
        curve=curve,
        client=_NeighbourStageClient(
            plan_overrides={
                0: {"sendability": trip_a[0], "niche_fit": trip_a[1], "payoff_complete": trip_a[2]},
                1: {"sendability": trip_b[0], "niche_fit": trip_b[1], "payoff_complete": trip_b[2]},
            }
        ),
        run_tag=f"r3_4_before_orig_{a_higher}",
    )
    # Rule 1 + HS2 (Shared footage: at most 5.0 s, guard.SHARED_MAX_S): B at 1058.742 (< 1058.743)
    # does NOT block A from extending to 1064.076, so A never gets wordless_mid; then because
    # 1064.076 - 1058.742 = 5.334 s > 5.0 s, the lower-ranked clip is dropped as duplicate_moment.
    if a_higher:
        assert set(out_before["units"].keys()) == {"0"}
        assert out_before["units"]["0"]["wordless_extended_end"] == pytest.approx(
            EXPECTED_EXTENDED_END, abs=1e-3
        )
        assert out_before["rejected"]["1"]["reasons"] == ["duplicate_moment"]
    else:
        assert set(out_before["units"].keys()) == {"1"}
        assert out_before["units"]["1"]["start"] == pytest.approx(just_before, abs=1e-6)
        rej0 = out_before["rejected"]["0"]
        assert rej0["reasons"] == ["duplicate_moment"]
        assert rej0["wordless_extended_end"] == pytest.approx(EXPECTED_EXTENDED_END, abs=1e-3)


# ===========================================================================
# Rank 4: Escalating a multi-cut planned pause to a wordless trim
# ===========================================================================


def _assert_valid_keep_ranges_and_cuts(
    plan: tighten.TightenPlan,
    start: float,
    end: float,
) -> None:
    for c_start, c_end in plan.cuts:
        assert start <= c_start < c_end <= end
    for idx in range(len(plan.cuts) - 1):
        assert plan.cuts[idx][1] < plan.cuts[idx + 1][0]

    assert len(plan.keep_ranges) >= 1
    for kr_start, kr_end in plan.keep_ranges:
        assert start <= kr_start < kr_end <= end
    for idx in range(len(plan.keep_ranges) - 1):
        assert plan.keep_ranges[idx][1] < plan.keep_ranges[idx + 1][0]

    kept_sum = sum(kr_end - kr_start for kr_start, kr_end in plan.keep_ranges)
    removed_sum = sum(c_end - c_start for c_start, c_end in plan.cuts)
    assert plan.removed_s == pytest.approx(removed_sum, abs=1e-6)
    assert plan.duration == pytest.approx((end - start) - plan.removed_s, abs=1e-6)
    assert kept_sum == pytest.approx(plan.duration, abs=1e-6)


@pytest.mark.parametrize(
    ("pause_end", "silent_spans", "expect_escalated", "expected_sub_cuts_n"),
    [
        # Exact 3.000s remaining after two 0.9s partial cuts (4.8 - 1.8 == 3.0) -> stays planned_trimmed.
        (7.800, [(3.3, 5.0, 0.0), (5.8, 7.5, 0.0)], False, 2),
        # Just above 3.0s remaining (4.801 - 1.8 == 3.001 > 3.0) -> escalates to single wordless_trimmed cut.
        (7.801, [(3.3, 5.0, 0.0), (5.8, 7.5, 0.0)], True, 1),
        # Clearly above 3.0s remaining with 2 sub-cuts (7.0 - 2.1 == 4.9 > 3.0) -> single centered cut.
        (10.000, [(3.3, 5.0, 0.0), (6.5, 8.5, 0.0)], True, 1),
        # Three separate silent runs (3 partial sub-cuts) with > 3.0s remaining -> all 3 replaced by 1 cut.
        (12.000, [(3.2, 4.9, 0.0), (5.6, 7.3, 0.0), (8.0, 9.7, 0.0)], True, 1),
    ],
)
def test_rank4_multi_cut_planned_pause_escalates_to_single_wordless_trim_unit(
    pause_end: float,
    silent_spans: list[tuple[float, float, float]],
    expect_escalated: bool,
    expected_sub_cuts_n: int,
) -> None:
    win_end = 32.0
    words = _make_words([("before", 0.0, 3.0), ("after", pause_end, win_end)])
    curve = _make_curve(win_end + 3.0, grid_sec=0.1, default_rms=0.1, spans=silent_spans)
    pauses = tighten.find_pauses(words, 0.0, win_end)
    plan = tighten.plan_cuts(pauses, 0.0, win_end, keep_ids=("p1",), curve=curve)

    _assert_valid_keep_ranges_and_cuts(plan, 0.0, win_end)
    p0 = plan.pauses[0]
    assert len(plan.cuts) == expected_sub_cuts_n

    if expect_escalated:
        assert _pf(p0, "kept") is False
        assert _pf(p0, "why") == "wordless_trimmed"
        assert list(plan.cuts[0]) == pytest.approx([3.5, round(pause_end - 0.5, 6)])
        assert p0.to_json()["cuts"] == [[3.5, round(pause_end - 0.5, 3)]]
        assert [list(r) for r in plan.keep_ranges] == [
            pytest.approx([0.0, 3.5]),
            pytest.approx([round(pause_end - 0.5, 6), win_end]),
        ]
    else:
        assert _pf(p0, "kept") is True
        assert _pf(p0, "why") == "planned_trimmed"
        assert len(p0.to_json()["cuts"]) == 2


def test_rank4_multi_cut_planned_pause_among_neighbor_cuts_and_in_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Multi-pause unit check: p1 regular cut + p2 (in keep_ids, 2 sub-cuts, >3s left) + p3 regular cut.
    words_mp = _make_words(
        [
            ("w0", 0.0, 3.0),  # p1 [3.0, 4.0] silent (1.0s -> regular cut)
            ("w1", 4.0, 6.0),  # p2 [6.0, 13.0] planned with 2 silent runs -> escalated to [6.5, 12.5]
            ("w2", 13.0, 16.0),  # p3 [16.0, 17.0] silent (1.0s -> regular cut)
            ("w3", 17.0, 36.0),
        ]
    )
    curve_mp = _make_curve(
        38.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (3.0, 4.0, 0.0),
            (6.3, 8.0, 0.0),
            (9.5, 11.5, 0.0),
            (16.0, 17.0, 0.0),
        ],
    )
    pauses_mp = tighten.find_pauses(words_mp, 0.0, 36.0)
    plan_mp = tighten.plan_cuts(pauses_mp, 0.0, 36.0, keep_ids=("p2",), curve=curve_mp)
    _assert_valid_keep_ranges_and_cuts(plan_mp, 0.0, 36.0)
    assert [_pf(p, "why") for p in plan_mp.pauses] == ["cut", "wordless_trimmed", "cut"]
    assert len(plan_mp.cuts) == 3
    assert list(plan_mp.cuts[1]) == pytest.approx([6.5, 12.5])

    # Full AutoclipStage.run integration with keep_pauses=["p1"] on a 2-sub-cut planned pause.
    w_open = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 13.0)
        + _span_sentence("Every single contestant watched the studio clock closely.", 13.1, 16.0)
    )
    # Planned pause p1 [16.0, 23.0] (7.0s) has two silent stretches [16.3, 18.0] and [19.5, 21.5]
    # separated by loud speech-level sound [18.0, 19.5]; remaining 7.0 - 2.1 = 4.9 > 3.0s.
    w_tail = (
        _span_sentence("The producer checked the clipboard near the track.", 23.0, 26.2)
        + _span_sentence("Everyone cheered beside the main bonus wheel today.", 26.3, 29.6)
        + _span_sentence("She drove straight off stage with every single prize.", 29.7, 33.65)
    )
    curve_stage = _make_curve(
        50.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(16.3, 18.0, 0.0), (19.5, 21.5, 0.0)],
    )
    client = _FakeSpokenClient(keep_pauses=["p1"])
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        w_open + w_tail,
        [_score_clip(10.0, 34.0, score=0.92)],
        curve=curve_stage,
        client=client,
        autoclip_opts={"tighten": True, "min_length_s": 10.0, "length_bucket": "15-25"},
        run_tag="r4_stage",
    )
    u0 = out["units"]["0"]
    tight = u0["tightening"]
    p1_entries = [p for p in tight["pauses"] if p["id"] == "p1"]
    assert len(p1_entries) == 1
    assert p1_entries[0]["kept"] is False
    assert p1_entries[0]["why"] == "wordless_trimmed"
    assert p1_entries[0]["cuts"] == [[16.5, 22.5]]
    assert tight["cuts_n"] == 1
    kr = tight["keep_ranges"]
    assert len(kr) == 2
    assert kr[0][1] == pytest.approx(16.5, abs=1e-3)
    assert kr[1][0] == pytest.approx(22.5, abs=1e-3)
    assert kr[0][1] < kr[1][0]
    assert u0["duration"] == pytest.approx((u0["end"] - u0["start"]) - tight["removed_s"], abs=1e-3)


# ===========================================================================
# Rank 5: Perceptual-hash Hamming distance on empty and mismatched-length
# hex strings
# ===========================================================================


def test_rank5_1_hamming_both_empty_returns_64() -> None:
    assert phash.hamming("", "") == 64
    # Control on non-empty equal-length hex strings (other side of empty boundary).
    assert phash.hamming("0", "0") == 0
    assert phash.hamming("0", "f") == 4
    assert phash.hamming("0000000000000000", "0000000000000000") == 0
    assert phash.hamming("0000000000000000", "ffffffffffffffff") == 64


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("0000000000000000", "00000000"),
        ("00000000", "0000000000000000"),
        ("0000000000000000", ""),
        ("", "0000000000000000"),
        ("0000000000000001", "00000001"),
        ("ffffffffffffffff", "ffffffff"),
        ("abcdef0123456789", "abcdef012345678"),
    ],
)
def test_rank5_2_hamming_mismatched_lengths_returns_exact_64(a: str, b: str) -> None:
    dist = phash.hamming(a, b)
    assert dist == 64


def test_rank5_2_is_duplicate_ignores_empty_and_mismatched_entries() -> None:
    target = "0000000000000000"
    assert phash.is_duplicate(target, ["", "00000000"], 10) is None
    assert phash.is_duplicate(target, ["", "00000000", "000000000000000"], 63) is None
    # Other side of boundaries: distance 64 matches when max_distance=64, and valid 16-char
    # hash within distance 10 matches even when preceded by malformed entries.
    assert phash.is_duplicate(target, ["", "00000000"], 64) == ""
    assert phash.is_duplicate(target, ["", "00000000", "00000000000003ff"], 10) == "00000000000003ff"


@st.composite
def _r5_unequal_or_empty_pair_st(draw: st.DrawFn) -> tuple[str, str]:
    kind = draw(st.sampled_from(["both_empty", "left_empty", "right_empty", "unequal_len"]))
    if kind == "both_empty":
        return "", ""
    if kind == "left_empty":
        return "", draw(st.text(min_size=1, max_size=24))
    if kind == "right_empty":
        return draw(st.text(min_size=1, max_size=24)), ""
    a = draw(st.text(min_size=1, max_size=24))
    b = draw(st.text(min_size=1, max_size=24).filter(lambda s: len(s) != len(a)))
    return a, b


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(pair=_r5_unequal_or_empty_pair_st())
def test_rank5_prop_unequal_or_empty_inputs_never_match(pair: tuple[str, str]) -> None:
    a, b = pair
    assert phash.hamming(a, b) == 64
    assert phash.is_duplicate(a, [b], 63) is None


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(a=st.text(), b=st.text())
def test_rank5_prop_hamming_never_raises_for_any_two_strings(a: str, b: str) -> None:
    dist = phash.hamming(a, b)
    assert isinstance(dist, int)
    assert 0 <= dist <= 64
    if not a or not b or len(a) != len(b):
        assert dist == 64
        assert phash.is_duplicate(a, [b], 63) is None


# ===========================================================================
# Rank 6: Wordless-gate sentence extension for clips under and at 20.0 seconds
# ===========================================================================


def _build_rank6_timeline(
    cand_sent_end: float,
    *,
    next_word_start: float = 60.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build a clip starting at 10.0s with:
    - p1 [15.2, 20.7] = 5.5s loud pause (cut 4.5s)
    - pre-gap question ending at 27.5 ("really?") -> shortened [10.0, 27.62] = 13.12s >= 12.0s
    - p2 [27.5, 32.5] = 5.0s loud pause (wants 4.0s cut; undone by share_cap on [10.0, 34.0])
    - candidate sentence [34.5, cand_sent_end]; total cuts after extending = 8.5s.
    With +0.35s standard pad, tightened duration = (cand_sent_end + 0.35 - 10.0) - 8.5
    = cand_sent_end - 18.15.
    """
    w = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 12.6)
        + _span_sentence("Every single contestant watched the studio clock closely.", 12.7, 15.2)
        + _span_sentence("The producer checked the clipboard near the main camera track.", 20.7, 24.1)
        + _span_sentence("Can you please wait right here for me really?", 24.2, 27.5)
        + _span_sentence("Everyone watched closely.", 32.5, 33.65)
        + _span_sentence(
            "I am finally waiting right here inside the downtown left turn lane.",
            34.5,
            cand_sent_end,
        )
        + _span_sentence(
            "Ten thousand dollars is still on stage!",
            next_word_start,
            round(next_word_start + 2.5, 3),
        )
        + _fill_calm_speech(round(next_word_start + 2.7, 3), round(next_word_start + 16.0, 3))
    )
    curve = _make_curve(
        next_word_start + 30.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(15.2, 20.7, AMP_MINUS_25), (27.5, 32.5, AMP_MINUS_25)],
    )
    return w, curve


@pytest.mark.parametrize(
    ("label", "cand_sent_end", "next_word_start", "expected_pad_s"),
    [
        # Clearly under 20.0s (18.35s with 0.35 pad -> switches to 0.25s pad -> 18.25s).
        ("under_20_mid", 36.50, 60.0, lengths.SHORT_TAIL_PAD_S),
        # Immediate lower side of 20.0s boundary (19.99s with 0.35 pad -> switches to 0.25s pad -> 19.89s).
        ("under_20_edge_1999", 38.14, 60.0, lengths.SHORT_TAIL_PAD_S),
        # Next word clamps short tail pad to next_word_start - 0.05 = 36.65 (+0.15s < 0.25s).
        ("under_20_clamped_by_next_word", 36.50, 36.70, 0.15),
    ],
)
def test_rank6_1_extended_clip_under_20s_uses_short_tail_pad_and_consistent_ranges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    cand_sent_end: float,
    next_word_start: float,
    expected_pad_s: float,
) -> None:
    words, curve = _build_rank6_timeline(cand_sent_end, next_word_start=next_word_start)
    anchor_end = round(next_word_start + 16.35, 3)
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, 34.0, score=0.90), _score_clip(next_word_start, anchor_end, score=0.80)],
        curve=curve,
        autoclip_opts={"min_length_s": 12.0, "length_bucket": "15-25"},
        run_tag=f"r6_1_{label}",
    )

    u0 = out["units"]["0"]
    expected_end = round(cand_sent_end + expected_pad_s, 3)
    expected_dur = round((expected_end - 10.0) - 8.5, 3)
    assert expected_dur < 20.0

    assert u0["end"] == pytest.approx(expected_end, abs=1e-6)
    assert u0["wordless_extended_end"] == pytest.approx(expected_end, abs=1e-6)
    assert u0["segments"][0]["end"] == pytest.approx(expected_end, abs=1e-6)
    assert u0["tightening"]["keep_ranges"][-1][1] == pytest.approx(expected_end, abs=1e-6)
    if "keep_ranges" in u0:
        assert u0["keep_ranges"][-1][1] == pytest.approx(expected_end, abs=1e-6)
    assert u0["duration"] == pytest.approx(expected_dur, abs=1e-6)


def test_rank6_2_extended_clip_at_exact_20s_retains_standard_035_tail_pad(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # cand_sent_end = 38.15 -> with standard +0.35s pad, end = 38.50 and tightened duration = 20.000s exact.
    words_20, curve_20 = _build_rank6_timeline(38.15, next_word_start=60.0)
    out_20 = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_20,
        [_score_clip(10.0, 34.0, score=0.90), _score_clip(60.0, 76.35, score=0.80)],
        curve=curve_20,
        autoclip_opts={"min_length_s": 12.0, "length_bucket": "15-25"},
        run_tag="r6_2_exact_20",
    )

    u0 = out_20["units"]["0"]
    expected_end = round(38.15 + lengths.TAIL_PAD_S, 3)
    assert expected_end == 38.50
    assert u0["end"] == pytest.approx(38.50, abs=1e-6)
    assert u0["wordless_extended_end"] == pytest.approx(38.50, abs=1e-6)
    assert u0["segments"][0]["end"] == pytest.approx(38.50, abs=1e-6)
    assert u0["tightening"]["keep_ranges"][-1][1] == pytest.approx(38.50, abs=1e-6)
    assert u0["duration"] == pytest.approx(20.0, abs=1e-6)


# ===========================================================================
# Rank 7: Exact 50.0 percent source-window overlap boundary
# ===========================================================================


@pytest.mark.parametrize(
    ("span_a", "span_b", "expect_dup"),
    [
        # HS2 (Shared footage: at most 5.0 s, guard.SHARED_MAX_S): exact 5.0 s -> NOT a duplicate.
        ((0.0, 20.0), (15.0, 35.0), False),
        # Asymmetric durations with exact 5.0 s shared -> NOT a duplicate.
        ((0.0, 30.0), (25.0, 40.0), False),
        # Strictly greater than 5.0 s (5.001 s > 5.0 s) -> duplicate_moment.
        ((0.0, 20.0), (14.999, 35.0), True),
    ],
)
def test_rank7_exact_50_percent_overlap_unit(
    span_a: tuple[float, float],
    span_b: tuple[float, float],
    expect_dup: bool,
) -> None:
    ua = _unit_dict(3, span_a[0], span_a[1], "Distinct Alpha Hook")
    ub = _unit_dict(4, span_b[0], span_b[1], "Distinct Bravo Hook")
    res = guard.duplicate_of(ub, [ua])
    if expect_dup:
        assert res == (3, "duplicate_moment")
    else:
        assert res is None


def test_rank7_exact_50_percent_overlap_stage_keeps_both_vs_over_50_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sentence ends at 29.65 (+0.35 -> 30.000) and 39.65 (+0.35 -> 40.000), next word after 30.0 at 30.10.
    words = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 13.0)
        + _span_sentence("Everyone watched the monitor beside the desk.", 13.2, 16.2)
        + _span_sentence("The producer checked the clipboard near the track.", 16.4, 19.5)
        + _span_sentence("Ten thousand dollars hides inside box seven now!", 20.0, 23.0)
        + _span_sentence("They waited for the stage lights across the studio.", 23.2, 26.3)
        + _span_sentence("Every contestant cheered beside the big wheel today.", 26.5, 29.65)
        + _span_sentence("Then the host walked over toward the center desk.", 30.10, 33.2)
        + _span_sentence("Everyone watched the monitor beside the curtain now.", 33.4, 36.4)
        + _span_sentence("The crowd applauded loudly beside the bonus wheel.", 36.6, 39.65)
    )
    curve = _make_curve(55.0, grid_sec=0.1, default_rms=0.1)

    # HS2 (Shared footage: at most 5.0 s, guard.SHARED_MAX_S): exact 5.0 s overlap
    # [10.0, 30.0] (20.0s) and [25.0, 45.0] (20.0s), shared 5.0 s -> both kept.
    words_5s = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 13.0)
        + _span_sentence("Everyone watched the monitor beside the desk.", 13.2, 16.2)
        + _span_sentence("The producer checked the clipboard near the track.", 16.4, 19.5)
        + _span_sentence("Ten thousand dollars hides inside box seven now!", 20.0, 23.0)
        + _span_sentence("They waited for the stage lights across the studio.", 23.2, 24.8)
        + _span_sentence("Every contestant cheered beside the big wheel today.", 25.0, 29.65)
        + _span_sentence("Then the host walked over toward the center desk.", 30.10, 33.2)
        + _span_sentence("Everyone watched the monitor beside the curtain now.", 33.4, 36.4)
        + _span_sentence("The crowd applauded loudly beside the bonus wheel.", 36.6, 39.65)
        + _span_sentence("Another camera turned straight toward the final box.", 40.0, 44.65)
    )
    out_eq = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_5s,
        [_score_clip(10.0, 30.0, score=0.92), _score_clip(25.0, 45.0, score=0.80)],
        curve=curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="r7_stage_exact_5s",
    )
    assert set(out_eq["units"].keys()) == {"0", "1"}
    assert out_eq["units"]["0"]["start"] == pytest.approx(10.0, abs=1e-6)
    assert out_eq["units"]["0"]["end"] == pytest.approx(30.0, abs=1e-6)
    assert out_eq["units"]["1"]["start"] == pytest.approx(25.0, abs=1e-6)
    assert out_eq["units"]["1"]["end"] == pytest.approx(45.0, abs=1e-6)
    assert out_eq["rejected"] == {}

    # Strictly above 5.0 s shared footage (HS2): [10.0, 30.0] and [24.99, 45.0] -> 5.01 s > 5.0 s
    # -> lower-scoring clip 1 rejected as duplicate_moment.
    out_gt = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words_5s,
        [_score_clip(10.0, 30.0, score=0.92), _score_clip(24.99, 45.0, score=0.80)],
        curve=curve,
        autoclip_opts={"tighten": False, "min_length_s": 10.0},
        run_tag="r7_stage_above_5s",
    )
    assert set(out_gt["units"].keys()) == {"0"}
    assert out_gt["rejected"]["1"]["reasons"] == ["duplicate_moment"]
    assert out_gt["rejected"]["1"]["duplicate_of"] == 0


# ===========================================================================
# Rank 8: Question-ending word token with trailing whitespace before a
# wordless gap
# ===========================================================================


@pytest.mark.parametrize(
    "question_token",
    [
        "really? ",
        "what?' ",
        'seconds?" ',
        "now?) ",
        "huh?   ",
    ],
)
def test_rank8_question_token_with_trailing_whitespace_records_question_end_or_extends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    question_token: str,
) -> None:
    base_prefix = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 12.6)
        + _span_sentence("Every single contestant watched the studio clock closely.", 12.7, 15.2)
        + _span_sentence("The producer checked the clipboard near the main camera track.", 20.7, 24.1)
        + _span_sentence("Can you please wait right here for me", 24.2, 27.0)
        + [{"word": question_token, "start": 27.05, "end": 27.5, "_seg": 0}]
        + _span_sentence("Everyone watched closely.", 32.5, 33.65)
    )
    anchor = _span_sentence("Ten thousand dollars is still on stage!", 60.0, 62.5) + _fill_calm_speech(
        62.7, 76.0
    )
    curve = _make_curve(
        90.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(15.2, 20.7, AMP_MINUS_25), (27.5, 32.5, AMP_MINUS_25)],
    )
    slug = f"{len(question_token)}_{ord(question_token[0])}"

    # A) No sentence finishes within 12.0s after 34.0 -> refuses cut and records wordless_cut="question_end".
    out_rej = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        base_prefix + anchor,
        [_score_clip(10.0, 34.0, score=0.90), _score_clip(60.0, 76.35, score=0.80)],
        curve=curve,
        autoclip_opts={"min_length_s": 12.0, "length_bucket": "15-25"},
        run_tag=f"r8_rej_{slug}",
    )
    assert "0" not in out_rej["units"]
    rej0 = out_rej["rejected"]["0"]
    assert rej0["reasons"] == ["wordless_mid"]
    assert rej0["wordless_cut"] == "question_end"
    assert rej0["extend_tried"] == 0

    # B) Finished sentence within 12.0s -> refuses cut at question and extends to following sentence.
    cand = _span_sentence(
        "I am finally waiting right here inside the downtown left turn lane.",
        34.5,
        38.50,
    )
    out_ext = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        base_prefix + cand + anchor,
        [_score_clip(10.0, 34.0, score=0.90), _score_clip(60.0, 76.35, score=0.80)],
        curve=curve,
        autoclip_opts={"min_length_s": 12.0, "length_bucket": "15-25"},
        run_tag=f"r8_ext_{slug}",
    )
    u0 = out_ext["units"]["0"]
    assert "wordless_cut_end" not in u0
    assert u0["wordless_extended_end"] == pytest.approx(38.85, abs=1e-3)


def test_rank8_control_declarative_token_with_trailing_whitespace_cuts_before_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 12.6)
        + _span_sentence("Every single contestant watched the studio clock closely.", 12.7, 15.2)
        + _span_sentence("The producer checked the clipboard near the main camera track.", 20.7, 24.1)
        + _span_sentence("Please wait right here beside the desk", 24.2, 27.0)
        + [{"word": "really. ", "start": 27.05, "end": 27.5, "_seg": 0}]
        + _span_sentence("Everyone watched closely.", 32.5, 33.65)
        + _span_sentence("Ten thousand dollars is still on stage!", 60.0, 62.5)
        + _fill_calm_speech(62.7, 76.0)
    )
    curve = _make_curve(
        90.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[(15.2, 20.7, AMP_MINUS_25), (27.5, 32.5, AMP_MINUS_25)],
    )
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, 34.0, score=0.90), _score_clip(60.0, 76.35, score=0.80)],
        curve=curve,
        autoclip_opts={"min_length_s": 12.0, "length_bucket": "15-25"},
        run_tag="r8_ctrl_period",
    )
    assert "0" in out["units"]
    assert out["units"]["0"]["wordless_cut_end"] == pytest.approx(27.62, abs=1e-3)


# ===========================================================================
# Rank 9: Exact 3.000-second wordless gap boundary after shortening or
# extending
# ===========================================================================


@pytest.mark.parametrize(
    ("remaining_gap_s", "expect_accepted"),
    [
        (3.0000, True),  # exact 3.000s -> accepted
        (3.0004, True),  # rounds to 3.000s -> accepted
        (3.0010, False),  # rounds to 3.001s (> 3.000s) -> rejected
    ],
)
def test_rank9_1_shortened_clip_exact_3_000s_wordless_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remaining_gap_s: float,
    expect_accepted: bool,
) -> None:
    p2_end = round(24.0 + remaining_gap_s, 4)
    words = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 10.0, 12.6)
        + _span_sentence("Every single contestant watched the studio clock closely.", 12.7, 15.2)
        + _span_sentence("The producer checked the clipboard near the track.", 21.5, 24.0)
        + _span_sentence("Everyone cheered beside the main bonus wheel today.", p2_end, 31.0)
        + _span_sentence("They closed the round.", 36.5, 37.65)
        + _span_sentence("Ten thousand dollars is still on stage!", 60.0, 62.5)
        + _fill_calm_speech(62.7, 76.0)
    )
    curve = _make_curve(
        90.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (15.2, 21.5, 0.0),
            (24.0, p2_end, AMP_MINUS_25),
            (31.0, 36.5, AMP_MINUS_25),
        ],
    )
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(10.0, 38.0, score=0.90), _score_clip(60.0, 76.35, score=0.80)],
        curve=curve,
        autoclip_opts={"min_length_s": 10.0, "length_bucket": "15-25"},
        run_tag=f"r9_1_{remaining_gap_s}",
    )

    if expect_accepted:
        assert "0" in out["units"]
        assert "0" not in out["rejected"]
        assert out["units"]["0"]["wordless_cut_end"] == pytest.approx(31.12, abs=1e-3)
    else:
        assert "0" not in out["units"]
        assert out["rejected"]["0"]["reasons"] == ["wordless_mid"]


@pytest.mark.parametrize(
    ("internal_gap_s", "expect_accepted"),
    [
        (3.0000, True),  # exact 3.000s -> accepted
        (3.0004, True),  # rounds to 3.000s -> accepted
        (3.0010, False),  # rounds to 3.001s (> 3.000s) -> skipped/rejected
    ],
)
def test_rank9_2_extended_clip_exact_3_000s_wordless_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    internal_gap_s: float,
    expect_accepted: bool,
) -> None:
    cand_start = round(33.65 + internal_gap_s, 4)
    cand_end = round(cand_start + 3.0, 4)
    words = (
        _span_sentence("Nobody guessed box seven and ten thousand waits!", 8.0, 11.5)
        + _span_sentence("Every single contestant watched the studio clock closely.", 11.6, 15.2)
        + _span_sentence("The producer checked the clipboard near the track.", 22.7, 25.2)
        + _span_sentence("Can you wait right here really?", 25.3, 27.5)
        + _span_sentence("Everyone watched closely.", 32.5, 33.65)
        + _span_sentence("I am in the left turn lane.", cand_start, cand_end)
        + _span_sentence("Ten thousand dollars is still on stage!", 60.0, 62.5)
        + _fill_calm_speech(62.7, 76.0)
    )
    curve = _make_curve(
        90.0,
        grid_sec=0.1,
        default_rms=0.1,
        spans=[
            (15.2, 22.7, AMP_MINUS_25),
            (27.5, 32.5, AMP_MINUS_25),
            (33.65, cand_start, AMP_MINUS_25),
        ],
    )
    out = _run_spoken_stage(
        tmp_path,
        monkeypatch,
        words,
        [_score_clip(8.0, 34.0, score=0.90), _score_clip(60.0, 76.35, score=0.80)],
        curve=curve,
        autoclip_opts={"min_length_s": 10.0, "length_bucket": "15-25"},
        run_tag=f"r9_2_{internal_gap_s}",
    )

    if expect_accepted:
        assert "0" in out["units"]
        assert "0" not in out["rejected"]
        assert out["units"]["0"]["wordless_extended_end"] == pytest.approx(
            round(cand_end + lengths.TAIL_PAD_S, 3), abs=1e-3
        )
    else:
        assert "0" not in out["units"]
        rej0 = out["rejected"]["0"]
        assert rej0["reasons"] == ["wordless_mid"]
        assert rej0["wordless_cut"] == "question_end"
        assert rej0["extend_tried"] == 1
