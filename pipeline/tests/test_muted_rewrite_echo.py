"""Whole-stage spec tests for muted-check mid-sentence echo refusal (ROUND-SPEC.md).

Covers every rule and Expected line through full AutoclipStage runs with a fake LLM
judge whose replies are controlled and whose received prompts are captured:
- Rule 1: Judgement of "understandable" still uses hook text and first 2.0 s captions.
- Rule 2: Rewrite also receives opening lines (clip start through end of the first
  sentence finishing at or after 2.0 s of clip time, capped at MUTED_OPENING_MAX_S = 8.0),
  labeled separately from first 2 s captions, asking for 3 to 8 words as a complete phrase
  using only what the opening lines say.
- Rule 3: Mid-sentence echo detection (case-insensitive, ignoring punctuation; exact first
  N words of opening lines where the Nth word of opening lines has no sentence terminator
  ., !, ? ignoring trailing quotes or brackets).
- Rule 4: On echo refusal, planner hook stays on unit, unit is not rejected,
  muted_rewritten is False, muted_pass is True, and muted_note is
  "rewrite refused: mid_sentence_echo".
- Rule 5: Valid rewrites replace the hook; invalid rewrites (word count, reference hook
  conflict, missing) reject the unit as today; understandable verdicts change nothing.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import originality as originality_mod
from publikclip_pipeline.autoclip_profile import stage as stage_mod
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod

from tests.test_tighten_stage import (
    BRIEF_TEXT,
    CLEAN_FOLLOW,
    CLEAN_FOURTH,
    CLEAN_HOOK,
    CLEAN_THIRD,
    SECOND_FOLLOW,
    SECOND_FOURTH,
    SECOND_HOOK,
    SECOND_THIRD,
    _FakeSpokenClient,
    _score_clip,
    build_curves,
    make_sentence,
)
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


REFUSED_ECHO_NOTE = "rewrite refused: mid_sentence_echo"


# ---------------------------------------------------------------------------
# Fake LLM client with controllable muted-judge replies and prompt capture
# ---------------------------------------------------------------------------


class _MutedJudgeClient(_FakeSpokenClient):
    """Fake spoken-stage LLM client that captures muted-pass prompts and lets
    each test control the judge's reply per clip index."""

    def __init__(
        self,
        muted_replies: dict[int, dict] | None = None,
        *,
        hook_text_by_clip: dict[int, str] | None = None,
    ):
        super().__init__()
        self.muted_replies = copy.deepcopy(muted_replies or {})
        self.hook_text_by_clip = dict(hook_text_by_clip or {})
        self.muted_prompts: list[str] = []

    def _plan_entry(self, idx: int, payoff_sentence: int) -> dict:
        entry = super()._plan_entry(idx, payoff_sentence)
        custom = self.hook_text_by_clip.get(idx)
        if custom:
            entry["hook_variants"] = {k: custom for k in entry["hook_variants"]}
        return entry

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        props = (schema or {}).get("properties") or {}
        if "clips" in props:
            item_props = ((props["clips"].get("items") or {}).get("properties") or {})
            if "understandable" in item_props:
                self.calls.append((prompt, copy.deepcopy(schema or {})))
                self.muted_prompts.append(prompt)
                clip_ids = [
                    int(m.group(1))
                    for m in re.finditer(r"===\s*Clip\s+(\d+)\b", prompt)
                ]
                if not clip_ids:
                    clip_ids = [0]
                replies = []
                for cid in clip_ids:
                    reply = self.muted_replies.get(cid)
                    if reply is None:
                        replies.append(
                            {
                                "index": cid,
                                "understandable": True,
                                "reason": "clear",
                                "rewrite": "",
                            }
                        )
                    else:
                        replies.append({"index": cid, **reply})
                return {"clips": replies}
        return super().generate_json(prompt, schema, images=images)


# ---------------------------------------------------------------------------
# Timeline, prompt-parsing, and whole-stage runner helpers
# ---------------------------------------------------------------------------


def _place_tokens(
    tokens: list[str],
    start: float,
    end: float,
    *,
    gap: float = 0.04,
    seg: int = 0,
) -> list[dict]:
    """Place tokens evenly across [start, end] with small intra-sentence gaps."""
    assert tokens, "tokens must be non-empty"
    n = len(tokens)
    total_gap = gap * max(0, n - 1)
    dur = (end - start - total_gap) / n
    assert dur > 0.02, f"span [{start}, {end}] too tight for {n} tokens"
    out: list[dict] = []
    t = start
    for i, tok in enumerate(tokens):
        w_start = round(t, 4)
        w_end = round(end if i == n - 1 else t + dur, 4)
        out.append({"word": tok, "start": w_start, "end": w_end, "_seg": seg})
        t = w_end + gap
    return out


def _append_tail_sentences(
    words: list[dict],
    after: float,
    sentences: tuple[str, ...] = (CLEAN_FOLLOW, CLEAN_THIRD, CLEAN_FOURTH),
) -> tuple[list[dict], float]:
    out = list(words)
    t = round(after + 0.12, 4)
    for line in sentences:
        sw, t = make_sentence(line, t, word_dur=0.25, word_gap=0.05)
        out.extend(sw)
        t = round(t + 0.12, 4)
    return out, round(out[-1]["end"], 4)


def _anchor_clip(start: float = 60.0) -> tuple[list[dict], dict]:
    """A clean second clip that always passes, so target rejections inspect out['rejected']."""
    w: list[dict] = []
    t = start
    for line in (SECOND_HOOK, SECOND_FOLLOW, SECOND_THIRD, SECOND_FOURTH):
        sw, t = make_sentence(line, t, word_dur=0.25, word_gap=0.05)
        w.extend(sw)
        t = round(t + 0.12, 4)
    return w, _score_clip(start, round(w[-1]["end"] + 0.2, 4), score=0.75, summary="anchor clip")


def _left_turn_lane_clip(start: float = 2.0) -> tuple[list[dict], dict]:
    """Expected #1/#2 clip:
    - First 2.0 s captions: "It's not possible, but I" (0.00..1.80 s)
    - Opening lines (end of sentence in progress at 2.0 s):
      "It's not possible, but I wasn't playing before, but I'm in the left turn lane." (0.00..4.80 s)
    - Sentence 2 (4.95..7.20 s, still < 8.0 s): excluded from opening lines.
    """
    head = _place_tokens(["It's", "not", "possible,", "but", "I"], start + 0.0, start + 1.80)
    rest = _place_tokens(
        ["wasn't", "playing", "before,", "but", "I'm", "in", "the", "left", "turn", "lane."],
        start + 2.15,
        start + 4.80,
    )
    sent2 = _place_tokens(
        ["Every", "driver", "behind", "me", "started", "honking", "at", "the", "light."],
        start + 4.95,
        start + 7.20,
    )
    words, end_t = _append_tail_sentences(head + rest + sent2, start + 7.20)
    return words, _score_clip(start, round(end_t + 0.2, 4), score=0.92, summary="left turn lane")


def _redraw_clip(
    start: float = 2.0,
    *,
    second_sentence: str = "I think so.",
) -> tuple[list[dict], dict]:
    """Expected #3 clip:
    - Sentence 1 finishes before 2.0 s: "Should we try the redraw?" (0.00..1.45 s)
    - Sentence 2 is in progress at 2.0 s and finishes after 2.0 s (1.65..2.90 s)
    - Sentence 3 starts at 3.10 s (< 8.0 s) and must be excluded from opening lines.
    """
    s1 = _place_tokens(["Should", "we", "try", "the", "redraw?"], start + 0.0, start + 1.45)
    s2_tokens = second_sentence.split()
    # Keep first word of sentence 2 inside 2.0 s and remaining words past 2.0 s.
    s2_first = _place_tokens(s2_tokens[:1], start + 1.65, start + 1.88)
    s2_end = start + 2.55 + 0.25 * max(0, len(s2_tokens) - 3)
    s2_rest = _place_tokens(s2_tokens[1:], start + 2.08, s2_end)
    s3 = _place_tokens(
        ["Deal", "the", "next", "three", "cards", "before", "the", "buzzer", "rings."],
        s2_end + 0.15,
        s2_end + 2.40,
    )
    words, end_t = _append_tail_sentences(s1 + s2_first + s2_rest + s3, s2_end + 2.40)
    return words, _score_clip(start, round(end_t + 0.2, 4), score=0.91, summary="redraw gamble")


def _showdown_500_clip(start: float = 2.0) -> tuple[list[dict], dict]:
    """Expected #4 clip:
    - First 2.0 s captions: "Showdown round, 500" (0.00..1.75 s)
    - Opening lines: "Showdown round, 500 points on the line." (0.00..3.60 s)
    - Sentence 2 (3.75..6.20 s, still < 8.0 s): excluded from opening lines.
    """
    head = _place_tokens(["Showdown", "round,", "500"], start + 0.0, start + 1.75)
    rest = _place_tokens(["points", "on", "the", "line."], start + 2.12, start + 3.60)
    sent2 = _place_tokens(
        ["One", "wrong", "guess", "sends", "the", "champion", "straight", "home."],
        start + 3.75,
        start + 6.20,
    )
    words, end_t = _append_tail_sentences(head + rest + sent2, start + 6.20)
    return words, _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="showdown 500")


def _two_sentence_clip(
    sent1_text: str,
    sent2_text: str,
    start: float = 2.0,
    *,
    sent1_end_offset: float = 1.45,
    sent2_end_offset: float = 3.20,
) -> tuple[list[dict], dict]:
    """Clip with two controlled opening sentences followed by a third sentence and tail."""
    s1 = _place_tokens(sent1_text.split(), start + 0.0, start + sent1_end_offset)
    s2_tokens = sent2_text.split()
    if sent1_end_offset < 2.0 and len(s2_tokens) >= 2:
        s2_head = _place_tokens(s2_tokens[:1], start + sent1_end_offset + 0.15, start + 1.85)
        s2_tail = _place_tokens(s2_tokens[1:], start + 2.10, start + sent2_end_offset)
        s2 = s2_head + s2_tail
    else:
        s2 = _place_tokens(s2_tokens, start + sent1_end_offset + 0.15, start + sent2_end_offset)
    s3 = _place_tokens(
        ["THIRD_SENTENCE_MARKER", "never", "belongs", "inside", "the", "opening", "lines."],
        start + sent2_end_offset + 0.15,
        start + sent2_end_offset + 2.30,
    )
    words, end_t = _append_tail_sentences(s1 + s2 + s3, start + sent2_end_offset + 2.30)
    return words, _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="two sentence clip")


def _run_muted_stage(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    clips: list[dict],
    *,
    muted_replies: dict[int, dict] | None = None,
    hook_text_by_clip: dict[int, str] | None = None,
    autoclip_opts: dict | None = None,
    run_tag: str = "run",
) -> tuple[dict, _MutedJudgeClient]:
    """Run AutoclipStage end-to-end with offline stubs restored by monkeypatch."""
    sub = tmp_path / run_tag
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(sub / "home"))
    client = _MutedJudgeClient(
        muted_replies=muted_replies,
        hook_text_by_clip=hook_text_by_clip,
    )
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: client)
    monkeypatch.setattr(
        registry,
        "ensure",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(ffmpeg_bin, "ensure_capable", lambda progress=None: False)

    media = sub / "game_show.mp4"
    media.write_bytes(b"")
    word_end = float(words[-1]["end"]) if words else 0.0
    clip_end = max(float(c["end"]) for c in clips)
    duration = max(word_end, clip_end, 45.0) + 10.0

    curves = sub / "curves.json"
    curves.write_text(json.dumps(build_curves(words, duration)), encoding="utf-8")

    opts = {
        "min_length_s": 8.0,
        "max_clips": 6,
        "two_layer_share": 0.0,
        "tighten": False,
        "brief_text": BRIEF_TEXT,
        "info_card": True,  # HS1/HS2: separate muted-rewrite pass runs when info_card is on.
        **(autoclip_opts or {}),
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))

    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Game Show Live",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": words}],
            "word_count": len(words),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]
        },
        "events": {"timeline": [], "curves_path": str(curves)},
        "candidates": {
            "candidates": [
                {
                    "start": c["start"],
                    "end": c["end"],
                    "curve_score": 0.8,
                    "channel_scores": {},
                }
                for c in clips
            ]
        },
        "score": {"clips": clips},
    }
    ctx = queue._StageScopedContext(  # noqa: SLF001
        job=job,
        settings=settings,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    out = AutoclipStage().run(ctx)
    return out, client


def _parse_muted_prompt(prompt: str) -> tuple[str, dict[int, list[tuple[str, str]]]]:
    """Split a muted-pass prompt into (preamble, {clip_id: [(label, value), ...]})."""
    parts = re.split(r"===\s*Clip\s+(\d+)\b[^=]*===", prompt)
    preamble = parts[0].strip()
    blocks: dict[int, list[tuple[str, str]]] = {}
    for i in range(1, len(parts) - 1, 2):
        cid = int(parts[i])
        fields: list[tuple[str, str]] = []
        for raw_line in parts[i + 1].splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("return one entry"):
                continue
            if ":" in line:
                label, val = line.split(":", 1)
                fields.append((label.strip(), val.strip()))
        blocks[cid] = fields
    return preamble, blocks


def _find_labeled_field(
    fields: list[tuple[str, str]],
    *required_substrings: str,
) -> tuple[str, str] | None:
    for label, val in fields:
        low = label.lower()
        if all(sub in low for sub in required_substrings):
            return label, val
    return None


def _hook_texts_on_unit(unit: dict) -> tuple[str, list[str]]:
    overlay_text = (unit.get("hook_overlay") or {}).get("text", "")
    layer_texts = [
        str(l.get("text", ""))
        for l in (unit.get("layers") or [])
        if l.get("role") == "hook_overlay"
    ]
    return overlay_text, layer_texts


def _assert_echo_refused(unit: dict, out: dict, uid: str, expected_planner_hook: str) -> None:
    assert uid in out["units"]
    assert uid not in out["rejected"]
    assert int(uid) in out["order"]

    overlay_text, layer_texts = _hook_texts_on_unit(unit)
    assert overlay_text == expected_planner_hook
    assert layer_texts == [expected_planner_hook]

    assert unit["muted_pass"] is True
    assert "muted_rewritten" in unit
    assert unit["muted_rewritten"] is False
    assert unit["muted_note"] == REFUSED_ECHO_NOTE


def _assert_rewrite_accepted(unit: dict, out: dict, uid: str, expected_rewrite: str) -> None:
    assert uid in out["units"]
    assert uid not in out["rejected"]
    assert int(uid) in out["order"]

    overlay_text, layer_texts = _hook_texts_on_unit(unit)
    assert overlay_text == expected_rewrite
    assert layer_texts == [expected_rewrite]

    assert unit["muted_pass"] is True
    assert unit["muted_rewritten"] is True
    assert unit["muted_note"] != REFUSED_ECHO_NOTE


# ---------------------------------------------------------------------------
# Rule 1 & Rule 2: Constant, prompt instructions, separate labels, boundaries
# (new behaviour: expected to fail on current code)
# ---------------------------------------------------------------------------


def test_muted_opening_max_s_constant():
    val = getattr(
        stage_mod,
        "MUTED_OPENING_MAX_S",
        getattr(originality_mod, "MUTED_OPENING_MAX_S", None),
    )
    assert val == pytest.approx(8.0)


def test_prompt_labels_2s_captions_and_opening_lines_and_updates_rewrite_instruction(
    tmp_path, monkeypatch
):
    words, clip = _left_turn_lane_clip(2.0)
    out, client = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={0: {"understandable": True, "reason": "clear", "rewrite": ""}},
        run_tag="prompt_labels",
    )
    assert "0" in out["units"]
    assert len(client.muted_prompts) == 1
    preamble, blocks = _parse_muted_prompt(client.muted_prompts[0])
    low_pre = preamble.lower()

    # Rule 1: judgement still uses hook text and first 2 seconds captions.
    assert "2 second" in low_pre or "2.0 second" in low_pre
    # Rule 2: rewrite asks for 3 to 8 words, complete phrase, using only opening lines.
    assert re.search(r"3\s*(?:to|-)\s*8\s*words", low_pre)
    assert "complete" in low_pre
    assert "opening lines" in low_pre
    assert "using only what the captions say" not in low_pre

    # Rule 2 & Expected #5: separate labeled lines for 2s captions and opening lines.
    fields = blocks[0]
    cap_entry = _find_labeled_field(fields, "caption", "2")
    open_entry = _find_labeled_field(fields, "opening", "line")
    assert cap_entry is not None, f"missing 2s captions label in {fields!r}"
    assert open_entry is not None, f"missing opening lines label in {fields!r}"
    assert cap_entry[0] != open_entry[0], "first 2s captions and opening lines must be labeled separately"

    assert cap_entry[1] == "It's not possible, but I"
    assert open_entry[1] == (
        "It's not possible, but I wasn't playing before, but I'm in the left turn lane."
    )
    assert "Every driver" not in open_entry[1]


def test_prompt_opening_lines_continues_through_sentence_in_progress_at_2s(
    tmp_path, monkeypatch
):
    # Sentence 1 finishes at 1.45 s (< 2.0 s); Sentence 2 ("I think so.") finishes at 2.55 s (>= 2.0 s);
    # Sentence 3 ("Deal the next three cards...") starts at 2.70 s (< 8.0 s) and must be excluded.
    words, clip = _redraw_clip(2.0)
    out, client = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={0: {"understandable": True, "reason": "clear", "rewrite": ""}},
        run_tag="prompt_redraw_s2",
    )
    assert "0" in out["units"]
    _, blocks = _parse_muted_prompt(client.muted_prompts[0])
    fields = blocks[0]
    cap_entry = _find_labeled_field(fields, "caption", "2")
    open_entry = _find_labeled_field(fields, "opening", "line")
    assert cap_entry is not None
    assert open_entry is not None
    assert cap_entry[1] == "Should we try the redraw? I"
    assert open_entry[1] == "Should we try the redraw? I think so."
    assert "Deal" not in open_entry[1]


def test_prompt_opening_lines_stops_when_first_sentence_finishes_at_2s(
    tmp_path, monkeypatch
):
    # Sentence 1 ends at exactly 2.00 s of clip time (>= 2.0 s).
    # Sentence 2 starts at 2.15 s and must NOT be included in opening lines.
    words, clip = _two_sentence_clip(
        "Nobody guessed the hidden prize box!",
        "SECOND_SENTENCE_MARKER stays outside opening lines.",
        start=2.0,
        sent1_end_offset=2.00,
        sent2_end_offset=4.20,
    )
    out, client = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={0: {"understandable": True, "reason": "clear", "rewrite": ""}},
        run_tag="prompt_exact_2s",
    )
    assert "0" in out["units"]
    _, blocks = _parse_muted_prompt(client.muted_prompts[0])
    open_entry = _find_labeled_field(blocks[0], "opening", "line")
    assert open_entry is not None
    assert open_entry[1] == "Nobody guessed the hidden prize box!"
    assert "SECOND_SENTENCE_MARKER" not in open_entry[1]


def test_prompt_opening_lines_capped_at_8s_for_long_unterminated_sentence(
    tmp_path, monkeypatch
):
    # One continuous sentence from 0.0 s to 10.6 s with no sentence terminator until 10.6 s.
    start = 2.0
    part_2s = _place_tokens(["Nobody", "believed", "this", "wild", "bet"], start + 0.0, start + 1.80)
    part_mid = _place_tokens(
        ["would", "keep", "climbing", "higher", "every", "single", "round", "until", "the", "BEFORE_EIGHT"],
        start + 2.15,
        start + 7.60,
    )
    part_after = _place_tokens(
        ["AFTER_EIGHT", "buzzer", "finally", "dropped", "the", "jackpot."],
        start + 8.35,
        start + 10.60,
    )
    words, end_t = _append_tail_sentences(part_2s + part_mid + part_after, start + 10.60)
    clip = _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="long run-on")

    out, client = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={0: {"understandable": True, "reason": "clear", "rewrite": ""}},
        run_tag="prompt_cap_8s",
    )
    assert "0" in out["units"]
    _, blocks = _parse_muted_prompt(client.muted_prompts[0])
    cap_entry = _find_labeled_field(blocks[0], "caption", "2")
    open_entry = _find_labeled_field(blocks[0], "opening", "line")
    assert cap_entry is not None
    assert open_entry is not None

    assert cap_entry[1] == "Nobody believed this wild bet"
    assert "BEFORE_EIGHT" not in cap_entry[1]
    assert "BEFORE_EIGHT" in open_entry[1]
    assert "AFTER_EIGHT" not in open_entry[1]


def test_prompt_opening_lines_uses_clip_output_time_when_tightened(tmp_path, monkeypatch):
    # Pause [10.30, 11.80] (1.50 s) is tightened by removing 1.26 s (cut [10.42, 11.68]).
    # Long opening sentence spans past 8.0 s source time:
    # - IN_CLIP_8S sits at source 8.55..8.95 -> clip output time 7.29..7.69 s (< 8.0 s) -> INCLUDED.
    # - PAST_CLIP_8S sits at source 9.75..10.15 -> clip output time 8.49..8.89 s (> 8.0 s) -> EXCLUDED.
    start = 10.0
    w_first = [{"word": "Nobody", "start": 10.00, "end": 10.30, "_seg": 0}]
    # Silent pause 10.30..11.80 (1.50 s -> 1.26 s removed by tighten)
    w_after_pause = _place_tokens(
        [
            "expected",
            "the",
            "hidden",
            "prize",
            "box",
            "inside",
            "this",
            "studio",
            "vault",
            "to",
            "hold",
            "ten",
            "thousand",
            "IN_CLIP_8S",
        ],
        11.80,
        18.95,
    )
    # Keep gap < 0.55 s so tighten does not cut a second pause
    w_bridge = _place_tokens(["extra", "gold"], 19.15, 19.65)
    w_past = _place_tokens(
        ["PAST_CLIP_8S", "coins", "before", "the", "final", "buzzer!"],
        19.75,
        21.60,
    )
    words, end_t = _append_tail_sentences(w_first + w_after_pause + w_bridge + w_past, 21.60)
    clip = _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="tightened cap")

    out, client = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={0: {"understandable": True, "reason": "clear", "rewrite": ""}},
        autoclip_opts={"tighten": True},
        run_tag="prompt_tightened_8s",
    )
    unit = out["units"]["0"]
    assert unit["tightening"]["cuts_n"] == 1
    assert unit["tightening"]["removed_s"] == pytest.approx(1.26, abs=0.02)

    _, blocks = _parse_muted_prompt(client.muted_prompts[0])
    open_entry = _find_labeled_field(blocks[0], "opening", "line")
    assert open_entry is not None
    assert "IN_CLIP_8S" in open_entry[1]
    assert "PAST_CLIP_8S" not in open_entry[1]


# ---------------------------------------------------------------------------
# Rule 3 & Rule 4: Mid-sentence echo refusal (Expected #1, #4, and edge cases)
# (new behaviour: expected to fail on current code)
# ---------------------------------------------------------------------------


def test_expected1_left_turn_lane_echo_refused_keeps_planner_hook(tmp_path, monkeypatch):
    words, clip = _left_turn_lane_clip(2.0)
    planner_hook = "Trapped in the wrong highway lane"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "cut off mid thought",
                "rewrite": "It's not possible, but I",
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag="expected1_echo",
    )
    _assert_echo_refused(out["units"]["0"], out, "0", planner_hook)


def test_expected4_showdown_round_500_echo_refused_keeps_planner_hook(tmp_path, monkeypatch):
    words, clip = _showdown_500_clip(2.0)
    planner_hook = "Five hundred points ride on one call"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "unclear stakes",
                "rewrite": "Showdown round, 500",
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag="expected4_echo",
    )
    _assert_echo_refused(out["units"]["0"], out, "0", planner_hook)


@pytest.mark.parametrize(
    ("case_id", "builder", "rewrite"),
    [
        ("lower_no_comma_left_turn", _left_turn_lane_clip, "it's not possible but i"),
        ("upper_no_comma_showdown", _showdown_500_clip, "SHOWDOWN ROUND 500"),
        ("judge_added_bang_on_rewrite", _showdown_500_clip, "Showdown round 500!"),
        ("judge_added_period_on_rewrite", _showdown_500_clip, "showdown round, 500."),
    ],
)
def test_echo_refusal_is_case_insensitive_and_ignores_punctuation(
    tmp_path, monkeypatch, case_id, builder, rewrite
):
    words, clip = builder(2.0)
    planner_hook = "Why this final round changed everything"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "fragment",
                "rewrite": rewrite,
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag=f"echo_norm_{case_id}",
    )
    _assert_echo_refused(out["units"]["0"], out, "0", planner_hook)


def test_echo_sentence1_plus_mid_sentence2_prefix_is_refused(tmp_path, monkeypatch):
    # Opening lines: "Should we try the redraw? I think so right now."
    # Rewrite echoes all of Sentence 1 plus a mid-sentence prefix of Sentence 2 ("I think").
    # The 7th word of opening lines is "think" (no sentence terminator) -> mid-sentence echo.
    words, clip = _redraw_clip(2.0, second_sentence="I think so right now.")
    planner_hook = "Should they gamble on the redraw"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "missing context",
                "rewrite": "Should we try the redraw? I think",
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag="echo_s1_plus_mid_s2",
    )
    _assert_echo_refused(out["units"]["0"], out, "0", planner_hook)


def test_echo_of_opening_lines_word_with_trailing_quote_and_no_terminator_is_refused(
    tmp_path, monkeypatch
):
    # Opening lines: 'He yelled "Showdown round, 500" before the buzzer rang.'
    # 5th word of opening lines is '500"' -> trailing quote ignored -> '500' has no ., !, ? -> echo.
    start = 2.0
    head = _place_tokens(["He", "yelled", '"Showdown', "round,", '500"'], start + 0.0, start + 1.80)
    rest = _place_tokens(["before", "the", "buzzer", "rang."], start + 2.15, start + 3.80)
    words, end_t = _append_tail_sentences(head + rest, start + 3.80)
    clip = _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="quoted fragment")

    planner_hook = "One call decided five hundred points"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "unclear quote",
                "rewrite": "He yelled Showdown round 500",
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag="echo_trailing_quote_no_term",
    )
    _assert_echo_refused(out["units"]["0"], out, "0", planner_hook)


def test_echo_of_entire_8s_capped_opening_lines_without_terminator_is_refused(
    tmp_path, monkeypatch
):
    # Opening lines capped at 8.0 s mid-sentence with 6 slow words ending in "the" (no terminator).
    start = 2.0
    w_head = _place_tokens(["Showdown", "round,", "500"], start + 0.0, start + 1.75)
    # Keep gaps < 0.55 s while stretching the 6-word prefix to ~7.5 s, and sentence end past 8.0 s.
    w_mid = [
        {"word": "points", "start": round(start + 2.15, 4), "end": round(start + 3.80, 4), "_seg": 0},
        {"word": "on", "start": round(start + 4.10, 4), "end": round(start + 5.60, 4), "_seg": 0},
        {"word": "the", "start": round(start + 5.90, 4), "end": round(start + 7.50, 4), "_seg": 0},
    ]
    w_past = _place_tokens(["final", "bonus", "line."], start + 8.30, start + 9.40)
    words, end_t = _append_tail_sentences(w_head + w_mid + w_past, start + 9.40)
    clip = _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="slow capped echo")

    planner_hook = "Five hundred points hang in balance"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "cut off",
                "rewrite": "Showdown round, 500 points on the",
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag="echo_full_8s_capped",
    )
    _assert_echo_refused(out["units"]["0"], out, "0", planner_hook)


# ---------------------------------------------------------------------------
# Rule 3 & Rule 5: Non-echo valid rewrites accepted (Expected #2, #3, edge cases)
# (unchanged behaviour: must pass on current code and after fix)
# ---------------------------------------------------------------------------


def test_expected2_left_turn_lane_non_echo_rewrite_accepted(tmp_path, monkeypatch):
    words, clip = _left_turn_lane_clip(2.0)
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "vague hook",
                "rewrite": "Stuck in the left turn lane",
            }
        },
        run_tag="expected2_accept",
    )
    _assert_rewrite_accepted(out["units"]["0"], out, "0", "Stuck in the left turn lane")


def test_expected3_whole_first_sentence_question_rewrite_accepted(tmp_path, monkeypatch):
    words, clip = _redraw_clip(2.0)
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "too abstract",
                "rewrite": "Should we try the redraw?",
            }
        },
        run_tag="expected3_whole_q",
    )
    _assert_rewrite_accepted(out["units"]["0"], out, "0", "Should we try the redraw?")


@pytest.mark.parametrize(
    ("case_id", "sent1", "sent2", "rewrite"),
    [
        (
            "period_exact",
            "We lost the final round.",
            "Everyone froze right there.",
            "We lost the final round.",
        ),
        (
            "period_omitted_in_rewrite",
            "We lost the final round.",
            "Everyone froze right there.",
            "We lost the final round",
        ),
        (
            "exclamation_exact",
            "Nobody beat this secret level!",
            "Watch what happens next.",
            "Nobody beat this secret level!",
        ),
        (
            "whole_opening_sentence",
            "Showdown round, 500 points on the line.",
            "One wrong guess ends it.",
            "Showdown round, 500 points on the line.",
        ),
    ],
)
def test_whole_sentence_rewrites_with_terminal_punctuation_accepted(
    tmp_path, monkeypatch, case_id, sent1, sent2, rewrite
):
    words, clip = _two_sentence_clip(sent1, sent2, start=2.0)
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "needs clarity",
                "rewrite": rewrite,
            }
        },
        run_tag=f"whole_sent_{case_id}",
    )
    _assert_rewrite_accepted(out["units"]["0"], out, "0", rewrite)


@pytest.mark.parametrize(
    ("case_id", "sent1", "rewrite"),
    [
        (
            "trailing_double_quote",
            'He asked "Should we try the redraw?"',
            "He asked Should we try the redraw",
        ),
        (
            "trailing_paren",
            "(Wait for the final drop!)",
            "Wait for the final drop",
        ),
        (
            "trailing_square_bracket",
            "[We lost the final round.]",
            "We lost the final round",
        ),
        (
            "trailing_single_quote",
            "She yelled 'Nobody beat this level!'",
            "She yelled Nobody beat this level",
        ),
    ],
)
def test_whole_sentence_with_trailing_quotes_or_brackets_accepted(
    tmp_path, monkeypatch, case_id, sent1, rewrite
):
    # Sentence 1 finishes before 2.0 s; Sentence 2 finishes after 2.0 s so both are in opening lines.
    words, clip = _two_sentence_clip(
        sent1,
        "Everyone stared at the screen.",
        start=2.0,
        sent1_end_offset=1.45,
        sent2_end_offset=3.10,
    )
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "needs context",
                "rewrite": rewrite,
            }
        },
        run_tag=f"trailing_punct_{case_id}",
    )
    _assert_rewrite_accepted(out["units"]["0"], out, "0", rewrite)


@pytest.mark.parametrize(
    ("case_id", "rewrite"),
    [
        ("suffix_not_prefix", "500 points on the line"),
        ("paraphrase_diverges", "Showdown round with 500 points"),
        ("reordered_words", "500 showdown round points"),
    ],
)
def test_non_prefix_rewrites_accepted(tmp_path, monkeypatch, case_id, rewrite):
    words, clip = _showdown_500_clip(2.0)
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "vague",
                "rewrite": rewrite,
            }
        },
        run_tag=f"non_prefix_{case_id}",
    )
    _assert_rewrite_accepted(out["units"]["0"], out, "0", rewrite)


def test_rewrite_longer_than_8s_capped_opening_lines_accepted(tmp_path, monkeypatch):
    # Opening lines capped at 8.0 s has only 4 words ("Showdown round, 500 points");
    # a 6-word rewrite extending past those 4 words is not a prefix of opening lines.
    start = 2.0
    w_head = _place_tokens(["Showdown", "round,", "500"], start + 0.0, start + 1.75)
    w_fourth = [
        {"word": "points", "start": round(start + 2.15, 4), "end": round(start + 7.60, 4), "_seg": 0}
    ]
    w_past = _place_tokens(["on", "the", "final", "line."], start + 8.30, start + 9.80)
    words, end_t = _append_tail_sentences(w_head + w_fourth + w_past, start + 9.80)
    clip = _score_clip(start, round(end_t + 0.2, 4), score=0.90, summary="short capped opening")

    rewrite = "Showdown round, 500 points at stake"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "unclear stakes",
                "rewrite": rewrite,
            }
        },
        run_tag="longer_than_opening",
    )
    _assert_rewrite_accepted(out["units"]["0"], out, "0", rewrite)


# ---------------------------------------------------------------------------
# Rule 5: Unchanged rejection and understandable outcomes (Expected #6)
# (unchanged behaviour: must pass on current code and after fix)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_id", "rewrite"),
    [
        ("two_words_non_prefix", "Left turn"),
        ("two_words_prefix", "Showdown round"),
    ],
)
def test_expected6_two_word_rewrite_rejects_unit(tmp_path, monkeypatch, case_id, rewrite):
    w0, c0 = _showdown_500_clip(2.0)
    w_anchor, c_anchor = _anchor_clip(60.0)
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        w0 + w_anchor,
        [c0, c_anchor],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "too vague without audio",
                "rewrite": rewrite,
            },
            1: {"understandable": True, "reason": "clear", "rewrite": ""},
        },
        run_tag=f"expected6_{case_id}",
    )
    assert "0" not in out["units"]
    assert "0" in out["rejected"]
    assert "muted_pass_failed" in out["rejected"]["0"]["reasons"]
    assert "1" in out["units"]


@pytest.mark.parametrize(
    ("case_id", "rewrite", "extra_opts"),
    [
        (
            "nine_words_too_long",
            "Stuck in the left turn lane during rush hour",
            None,
        ),
        (
            "missing_empty_rewrite",
            "",
            None,
        ),
        (
            "reference_hook_conflict",
            "Stuck in the left turn lane",
            {"reference_hooks": ["Stuck in the left turn lane"]},
        ),
        (
            "reference_hook_conflict_even_on_prefix",
            "It's not possible, but I",
            {"reference_hooks": ["It's not possible, but I"]},
        ),
    ],
)
def test_invalid_rewrites_reject_unit_as_today(
    tmp_path, monkeypatch, case_id, rewrite, extra_opts
):
    w0, c0 = _left_turn_lane_clip(2.0)
    w_anchor, c_anchor = _anchor_clip(60.0)
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        w0 + w_anchor,
        [c0, c_anchor],
        muted_replies={
            0: {
                "understandable": False,
                "reason": "unclear muted",
                "rewrite": rewrite,
            },
            1: {"understandable": True, "reason": "clear", "rewrite": ""},
        },
        autoclip_opts=extra_opts,
        run_tag=f"invalid_{case_id}",
    )
    assert "0" not in out["units"]
    assert "0" in out["rejected"]
    assert "muted_pass_failed" in out["rejected"]["0"]["reasons"]
    assert "1" in out["units"]


def test_understandable_verdict_changes_nothing(tmp_path, monkeypatch):
    words, clip = _left_turn_lane_clip(2.0)
    planner_hook = "Trapped in the wrong highway lane"
    out, _ = _run_muted_stage(
        tmp_path,
        monkeypatch,
        words,
        [clip],
        muted_replies={
            0: {
                "understandable": True,
                "reason": "hook and captions fit together",
                "rewrite": "",
            }
        },
        hook_text_by_clip={0: planner_hook},
        run_tag="understandable_noop",
    )
    unit = out["units"]["0"]
    assert "0" not in out["rejected"]
    overlay_text, layer_texts = _hook_texts_on_unit(unit)
    assert overlay_text == planner_hook
    assert layer_texts == [planner_hook]
    assert unit["muted_pass"] is True
    assert "muted_rewritten" not in unit
    assert unit["muted_note"] == "hook and captions fit together"


# ---------------------------------------------------------------------------
# Multi-clip batch run exercising all outcomes together
# (new behaviour: expected to fail on current code)
# ---------------------------------------------------------------------------


def test_multi_clip_batch_handles_echo_valid_invalid_and_understandable(
    tmp_path, monkeypatch
):
    w0, c0 = _left_turn_lane_clip(2.0)
    w1, c1 = _showdown_500_clip(100.0)
    w2, c2 = _redraw_clip(200.0)
    w3, c3 = _anchor_clip(300.0)

    c0["score"] = 0.95
    c1["score"] = 0.90
    c2["score"] = 0.85
    c3["score"] = 0.80

    hook0 = "Trapped in the wrong highway lane"
    hook3 = "Champion gambles everything on vault key"

    out, client = _run_muted_stage(
        tmp_path,
        monkeypatch,
        w0 + w1 + w2 + w3,
        [c0, c1, c2, c3],
        muted_replies={
            # Clip 0: mid-sentence echo -> refused, planner hook kept, unit kept.
            0: {
                "understandable": False,
                "reason": "cut mid sentence",
                "rewrite": "It's not possible, but I",
            },
            # Clip 1: valid non-echo rewrite -> accepted, hook replaced.
            1: {
                "understandable": False,
                "reason": "vague hook",
                "rewrite": "500 points on the line",
            },
            # Clip 2: invalid 2-word rewrite -> rejected.
            2: {
                "understandable": False,
                "reason": "too short",
                "rewrite": "Try redraw",
            },
            # Clip 3: understandable -> unchanged.
            3: {
                "understandable": True,
                "reason": "clear",
                "rewrite": "",
            },
        },
        hook_text_by_clip={0: hook0, 3: hook3},
        autoclip_opts={"length_bucket": "punchy"},
        run_tag="multi_clip_batch",
    )

    assert len(client.muted_prompts) == 1
    _, blocks = _parse_muted_prompt(client.muted_prompts[0])
    assert set(blocks.keys()) == {0, 1, 2, 3}
    for cid in (0, 1, 2, 3):
        assert _find_labeled_field(blocks[cid], "caption", "2") is not None
        assert _find_labeled_field(blocks[cid], "opening", "line") is not None

    assert _find_labeled_field(blocks[0], "caption", "2")[1] == "It's not possible, but I"
    assert _find_labeled_field(blocks[0], "opening", "line")[1] == (
        "It's not possible, but I wasn't playing before, but I'm in the left turn lane."
    )
    assert _find_labeled_field(blocks[1], "caption", "2")[1] == "Showdown round, 500"
    assert _find_labeled_field(blocks[1], "opening", "line")[1] == (
        "Showdown round, 500 points on the line."
    )
    assert _find_labeled_field(blocks[2], "caption", "2")[1] == "Should we try the redraw? I"
    assert _find_labeled_field(blocks[2], "opening", "line")[1] == (
        "Should we try the redraw? I think so."
    )

    # Clip 0: echo refused
    _assert_echo_refused(out["units"]["0"], out, "0", hook0)

    # Clip 1: valid rewrite accepted
    _assert_rewrite_accepted(out["units"]["1"], out, "1", "500 points on the line")

    # Clip 2: rejected for 2-word rewrite
    assert "2" not in out["units"]
    assert "2" in out["rejected"]
    assert "muted_pass_failed" in out["rejected"]["2"]["reasons"]

    # Clip 3: understandable unchanged
    u3 = out["units"]["3"]
    assert "3" not in out["rejected"]
    overlay3, layers3 = _hook_texts_on_unit(u3)
    assert overlay3 == hook3
    assert layers3 == [hook3]
    assert u3["muted_pass"] is True
    assert "muted_rewritten" not in u3
    assert u3["muted_note"] == "clear"
