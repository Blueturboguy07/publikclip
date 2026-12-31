"""Hypothesis property tests for the single-unit wordless gate (G1-G6).

Driven through AutoclipStage.run (the stage's public contract) with offline fakes
and full restoration of environment variables, monkeypatches, and module caches.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterator

from hypothesis import given, settings, strategies as st

from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import (
    frame1,
    lengths,
    loop as loop_mod,
    text,
    tighten,
    voice,
)
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from tests.headline_answers import answers_headlines


EPS = 1e-6
AMP_LOUD = 10.0 ** (-24.0 / 20.0)
TRAIL_QUOTE_BRACKETS = "'’”)]}" + '"'

BRIEF_TEXT = (
    "Live studio finals in Los Angeles, round five bonus prize. "
    "Chicago regional qualifier jackpot stage."
)

STRONG_HOOK = (
    "Nobody guessed the final box yet and ten thousand dollars is still on the table!"
)

CALM_STATEMENTS = (
    "Every camera on the street stayed steady while the crew checked the signal",
    "Drivers near the corner kept watching the crosswalk until the lane opened",
    "The producer logged every timestamp cleanly before closing the studio desk",
    "Everyone waited beside the center counter while the lights dimmed slowly",
)

HOOK_TAGS = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot")


def _span_sentence(line: str, start: float, end: float) -> list[dict[str, Any]]:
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


def _build_survivor_clip(min_length_s: float, max_length_s: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    target_dur = max(min_length_s + 1.5, min(max_length_s - 1.5, 22.0))
    if target_dur > max_length_s - 0.5:
        target_dur = 0.5 * (min_length_s + max_length_s)
    words: list[dict[str, Any]] = []
    cur = 2.0
    hook_end = round(cur + min(4.5, max(2.2, target_dur * 0.35)), 3)
    words.extend(_span_sentence(STRONG_HOOK, cur, hook_end))
    cur = round(hook_end + 0.08, 3)

    idx = 0
    end_goal = round(2.0 + target_dur - 0.35, 3)
    while cur < end_goal - 0.5:
        rem = end_goal - cur
        seg_dur = rem if rem <= 6.5 else min(5.2, rem - 2.0)
        s_end = round(cur + seg_dur, 3)
        line = CALM_STATEMENTS[idx % len(CALM_STATEMENTS)] + "."
        words.extend(_span_sentence(line, cur, s_end))
        cur = round(s_end + 0.08, 3)
        idx += 1

    sents = text.sentences_of(words)
    short = loop_mod.wants_loop(float(words[-1]["end"]) - 2.0)
    clip_end = round(lengths.end_time_for(sents, len(sents) - 1, short=short), 3)
    return words, _score_clip(2.0, clip_end, score=0.75)


def _score_clip(start: float, end: float, score: float = 0.90) -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "score": score,
        "final_score": score,
        "summary": "gate property test clip",
        "hook": 8,
        "hook_type": "claim",
        "funniness": 5,
        "shock": 7,
        "curiosity_gap": 8,
        "value": 6,
    }


def _make_curve(
    duration: float,
    *,
    default_rms: float = AMP_LOUD,
    spans: list[tuple[float, float, float]] = (),
    grid_sec: float = 0.1,
) -> dict[str, Any]:
    n = int(round(duration / grid_sec)) + 15
    rms = [default_rms] * n
    for s, e, val in spans:
        lo = max(0, int(s / grid_sec) - 1)
        hi = min(n, int(e / grid_sec) + 2)
        for i in range(lo, hi):
            mid = (i + 0.5) * grid_sec
            if s <= mid < e:
                rms[i] = val
    return {
        "grid_sec": grid_sec,
        "rms": rms,
        "arousal": list(rms),
        "arousal_grid_sec": grid_sec,
    }


class _GateFakeClient:
    backend = "gemini"
    model = "fake-model"

    def __init__(
        self,
        payoff_by_clip: dict[int, int] | None = None,
        drop_card_clips: set[int] | None = None,
    ):
        self.payoff_by_clip = dict(payoff_by_clip or {})
        self.drop_card_clips = set(drop_card_clips or ())

    def _entry(self, cid: int, block: str) -> dict[str, Any]:
        nums = [int(m.group(1)) for m in re.finditer(r"(?m)^\[(\d+)\]\s+", block)]
        last_idx = max(nums) if nums else 0
        payoff = self.payoff_by_clip.get(cid, last_idx)
        tag = HOOK_TAGS[cid % len(HOOK_TAGS)]
        has_card = cid not in self.drop_card_clips
        return {
            "sendability": 9 if cid == 0 else 7,
            "niche_fit": 9 if cid == 0 else 7,
            "payoff_complete": 9 if cid == 0 else 7,
            "payoff_sentence": payoff,
            "violates_brief": False,
            "violation_reason": "",
            "sponsor_read": False,
            "context_card": (
                "Live studio finals tonight, a big bonus prize round" if has_card else ""
            ),
            "card_adds_info": has_card,
            "hook_variants": {
                "curiosity_gap": f"Why {tag} opened box seven",
                "bold_claim": f"Ten thousand {tag} dollars inside",
                "relatable_pain": f"Passing up {tag} prize money",
                "pattern_interrupt": f"Stop {tag} before the buzzer",
                "visual_shock": f"The {tag} studio went silent",
            },
            "vo_line": "",
            "vo_position": "hook",
            "sensitive_topic": False,
        }

    @answers_headlines
    @proves_cards
    def generate_json(self, prompt: str, schema: dict[str, Any], images: Any = None) -> dict[str, Any]:
        props = (schema or {}).get("properties", {})
        if "edits" in props:
            return {"edits": []}
        if "sendability" in props:
            m = re.search(r"===\s*Clip\s+(\d+)\b", prompt)
            cid = int(m.group(1)) if m else 0
            return self._entry(cid, prompt)
        if "clips" in props:
            item_props = ((props["clips"].get("items") or {}).get("properties") or {})
            if "sendability" in item_props:
                headers = list(re.finditer(r"===\s*Clip\s+(\d+)\b[^=]*===", prompt))
                out = []
                for hi, m in enumerate(headers):
                    cid = int(m.group(1))
                    next_pos = headers[hi + 1].start() if hi + 1 < len(headers) else len(prompt)
                    out.append({"index": cid, **self._entry(cid, prompt[m.end() : next_pos])})
                return {"clips": out}
            if "understandable" in item_props:
                mids = [int(m.group(1)) for m in re.finditer(r"Clip\s+(\d+):", prompt)] or [0]
                return {
                    "clips": [
                        {"index": c, "understandable": True, "reason": "ok", "rewrite": ""}
                        for c in mids
                    ]
                }
        return {}


@contextmanager
def _offline_stage_workspace() -> Iterator[dict[str, Any]]:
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
            curves_path = root / "curves.json"
            curves_path.write_text(json.dumps(_make_curve(40.0)))

            base_settings = config.Settings(profile="autoclip", autoclip={"tighten": True})
            job = queue.create_job("file", str(media), json.dumps(base_settings.to_json()))
            yield {
                "job": job,
                "media": media,
                "curves_path": curves_path,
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


@st.composite
def gate_params_st(draw: st.DrawFn, *, mode: str = "any") -> dict[str, Any]:
    u_start = draw(
        st.one_of(
            st.just(100.0),
            st.floats(min_value=90.0, max_value=350.0, allow_nan=False, allow_infinity=False).map(
                lambda x: round(x, 3)
            ),
        )
    )
    extra_pre_durs = draw(
        st.lists(
            st.floats(min_value=3.2, max_value=5.6, allow_nan=False, allow_infinity=False).map(
                lambda x: round(x, 3)
            ),
            min_size=1 if mode in ("shortened", "extended") else 0,
            max_size=3,
        )
    )

    if mode == "shortened":
        pre_punct = draw(st.sampled_from([".", "!", '."', "!)", ".'"]))
    elif mode == "extended":
        pre_punct = draw(st.sampled_from(["?", '?"', "?'", "?)", "."]))
    else:
        pre_punct = draw(st.sampled_from([".", "!", '."', "?", '?"', "?'", "?)", "?]"]))

    pre_dur = round(
        draw(st.floats(min_value=2.4, max_value=4.2, allow_nan=False, allow_infinity=False)), 3
    )

    if mode == "within_cap":
        gap1_kind = draw(st.sampled_from(["short", "trimmed_loud", "event_excused"]))
    elif mode == "any":
        gap1_kind = draw(
            st.sampled_from(["over_cap", "over_cap", "over_cap", "short", "trimmed_loud", "event_excused"])
        )
    else:
        gap1_kind = "over_cap"

    if gap1_kind == "short":
        gap1_dur = round(
            draw(
                st.one_of(
                    st.sampled_from([0.1, 0.8, 1.8, 2.95, 3.0]),
                    st.floats(min_value=0.05, max_value=3.0, allow_nan=False, allow_infinity=False),
                )
            ),
            4,
        )
    elif gap1_kind == "trimmed_loud":
        gap1_dur = round(
            draw(st.floats(min_value=4.0, max_value=8.0, allow_nan=False, allow_infinity=False)),
            4,
        )
    elif gap1_kind == "event_excused":
        gap1_dur = round(
            draw(st.floats(min_value=4.0, max_value=9.0, allow_nan=False, allow_infinity=False)),
            4,
        )
    else:
        gap1_dur = round(
            draw(
                st.one_of(
                    st.sampled_from([3.0004, 3.005, 3.05, 3.4, 3.811, 5.2, 7.94]),
                    st.floats(
                        min_value=3.0002,
                        max_value=8.5,
                        allow_nan=False,
                        allow_infinity=False,
                    ),
                )
            ),
            4,
        )

    mid_dur = round(
        draw(st.floats(min_value=1.8, max_value=3.2, allow_nan=False, allow_infinity=False)), 3
    )
    silent_gap1 = draw(st.booleans())
    ev_type = draw(st.sampled_from(["laugh", "applause", "music"]))

    n_cands = (
        draw(st.integers(min_value=2, max_value=4))
        if mode == "extended"
        else draw(st.integers(min_value=0, max_value=5))
    )
    cands: list[tuple[float, str, float]] = []
    for c_i in range(n_cands):
        if mode == "extended":
            c_dur = round(
                draw(st.floats(min_value=2.8, max_value=3.8, allow_nan=False, allow_infinity=False)),
                3,
            )
            c_punct = "." if c_i == n_cands - 1 else draw(st.sampled_from(["?", ".", "!"]))
            step_gap = 0.45
        elif mode == "rejected":
            c_dur = round(
                draw(st.floats(min_value=1.8, max_value=4.5, allow_nan=False, allow_infinity=False)),
                3,
            )
            c_punct = draw(st.sampled_from(["?", '?"', "?'", "?)"]))
            step_gap = draw(st.sampled_from([0.45, 0.8, 3.5]))
        else:
            c_dur = round(
                draw(st.floats(min_value=2.0, max_value=4.5, allow_nan=False, allow_infinity=False)),
                3,
            )
            c_punct = draw(st.sampled_from([".", "!", "?", '?"']))
            step_gap = 0.45
        cands.append((c_dur, c_punct, step_gap))

    if mode == "shortened":
        payoff_mode = "none"
        reject_cause = "none"
    elif mode == "extended":
        payoff_mode = "last" if pre_punct == "." else draw(st.sampled_from(["none", "last"]))
        reject_cause = "none"
    elif mode == "rejected":
        reject_cause = draw(
            st.sampled_from(["too_short", "question_no_ext", "payoff_no_ext", "max_len_cap"])
        )
        payoff_mode = "last" if reject_cause in ("payoff_no_ext", "max_len_cap") else "none"
    else:
        payoff_mode = draw(st.sampled_from(["none", "last"]))
        reject_cause = "none"

    min_len_hint = round(
        draw(st.floats(min_value=6.0, max_value=18.0, allow_nan=False, allow_infinity=False)), 2
    )
    max_len_hint = round(
        draw(st.floats(min_value=55.0, max_value=90.0, allow_nan=False, allow_infinity=False)), 2
    )

    return {
        "mode": mode,
        "u_start": u_start,
        "extra_pre_durs": extra_pre_durs,
        "pre_punct": pre_punct,
        "pre_dur": pre_dur,
        "gap1_kind": gap1_kind,
        "gap1_dur": gap1_dur,
        "mid_dur": mid_dur,
        "silent_gap1": silent_gap1,
        "ev_type": ev_type,
        "cands": cands,
        "payoff_mode": payoff_mode,
        "reject_cause": reject_cause,
        "min_len_hint": min_len_hint,
        "max_len_hint": max_len_hint,
    }


def _materialize_and_run(ws: dict[str, Any], params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    mode = params["mode"]
    u_start = params["u_start"]
    target_words: list[dict[str, Any]] = []

    cur = u_start
    target_words.extend(_span_sentence(STRONG_HOOK, cur, round(cur + 4.6, 3)))
    cur = round(cur + 4.7, 3)

    for s_i, s_dur in enumerate(params["extra_pre_durs"]):
        line = CALM_STATEMENTS[(s_i + 1) % len(CALM_STATEMENTS)] + "."
        target_words.extend(_span_sentence(line, cur, round(cur + s_dur, 3)))
        cur = round(cur + s_dur + 0.1, 3)

    pre_line = "Then the contestant waited twenty seconds" + params["pre_punct"]
    target_words.extend(_span_sentence(pre_line, cur, round(cur + params["pre_dur"], 3)))
    gap1_start = round(cur + params["pre_dur"], 4)

    gap1_dur = params["gap1_dur"]
    mid_start = round(gap1_start + gap1_dur, 4)
    mid_end = round(mid_start + params["mid_dur"], 4)
    target_words.extend(
        _span_sentence("Then they checked the corner signal.", mid_start, mid_end)
    )

    curve_spans: list[tuple[float, float, float]] = []
    timeline: list[dict[str, Any]] = []

    if params["gap1_kind"] != "over_cap":
        close_start = round(mid_end + 0.12, 3)
        close_end = round(close_start + 3.6, 3)
        target_words.extend(
            _span_sentence("Finally the host closed the bonus round.", close_start, close_end)
        )
        if params["gap1_kind"] == "event_excused":
            timeline.append(
                {
                    "type": params["ev_type"],
                    "start": gap1_start,
                    "end": round(gap1_start + gap1_dur, 4),
                }
            )
    else:
        close_dur = 2.4
        raw_fixed = (mid_end - u_start) + close_dur + 0.35
        rhs = 0.35 * raw_fixed + 1.0 - 0.35 * (gap1_dur - 1.0)
        gap2_dur = round(max(gap1_dur + 1.5, rhs / 0.65), 3)
        close_start = round(mid_end + gap2_dur, 3)
        close_end = round(close_start + close_dur, 3)
        target_words.extend(
            _span_sentence("Finally the host closed the bonus round.", close_start, close_end)
        )
        if params["silent_gap1"]:
            curve_spans.append((round(gap1_start + 0.2, 3), round(mid_start - 0.2, 3), 0.0))

    target_last_word_end = float(target_words[-1]["end"])
    cand_words: list[dict[str, Any]] = []
    cand_cur = round(target_last_word_end + 0.55, 3)
    for c_i, (c_dur, c_punct, step_gap) in enumerate(params["cands"]):
        cand_line = f"Candidate line {c_i} reached the left turn lane" + c_punct
        cand_words.extend(_span_sentence(cand_line, cand_cur, round(cand_cur + c_dur, 3)))
        cand_cur = round(cand_cur + c_dur + step_gap, 3)

    # Compute exact pre-gate end (accounting for loop short-tail padding when duration < 20s).
    max_t_est = float((cand_words or target_words)[-1]["end"]) + 60.0
    curve = _make_curve(max_t_est, default_rms=AMP_LOUD, spans=curve_spans)
    clamped_target = tighten.clamp_long_words(target_words + cand_words, curve)
    sents_tc = text.sentences_of(clamped_target)
    t_idx_tc = next(
        idx for idx, s in enumerate(sents_tc) if abs(s.end - target_last_word_end) <= 1e-3
    )
    end_long = round(lengths.end_time_for(sents_tc, t_idx_tc, short=False), 3)
    plan_long = tighten.plan_cuts(
        tighten.find_pauses(clamped_target, u_start, end_long),
        u_start,
        end_long,
        events=timeline,
        curve=curve,
    )
    use_short_pad = loop_mod.wants_loop(plan_long.duration)
    old_end = round(lengths.end_time_for(sents_tc, t_idx_tc, short=use_short_pad), 3)
    pre_plan = tighten.plan_cuts(
        tighten.find_pauses(clamped_target, u_start, old_end),
        u_start,
        old_end,
        events=timeline,
        curve=curve,
    )

    unit_sents_local = text.sentences_of(text.words_between(clamped_target, u_start, old_end))
    last_local_idx = len(unit_sents_local) - 1
    payoff_choice = last_local_idx if params["payoff_mode"] == "last" else -1

    pre_gap_dur = gap1_start - u_start
    if mode == "shortened":
        min_length_s = round(max(5.0, min(15.0, pre_gap_dur - 1.5)), 2)
        max_length_s = 85.0
    elif mode == "extended":
        min_length_s = round(min(12.0, max(5.0, pre_plan.duration - 2.0)), 2)
        max_length_s = 85.0
    elif mode == "rejected":
        rc = params["reject_cause"]
        if rc == "too_short":
            min_length_s = round(min(pre_plan.duration - 0.5, pre_gap_dur + 2.5), 2)
            max_length_s = 85.0
        elif rc == "max_len_cap":
            min_length_s = 6.0
            max_length_s = round(max(min_length_s + 6.0, pre_plan.duration + 0.5), 2)
        else:
            min_length_s = round(min(10.0, max(5.0, pre_plan.duration - 1.0)), 2)
            max_length_s = 85.0
    else:
        min_length_s = min(params["min_len_hint"], max(5.0, round(pre_plan.duration - 1.0, 2)))
        max_length_s = max(params["max_len_hint"], round(pre_plan.duration + 2.0, 2))

    min_length_s = max(5.0, min(min_length_s, round(pre_plan.duration - 0.5, 2)))
    max_length_s = max(max_length_s, round(pre_plan.duration + 0.5, 2), min_length_s + 5.0)
    length_bucket = lengths.bucket_of(pre_plan.duration)

    surv_words, surv_clip = _build_survivor_clip(min_length_s, max_length_s)
    all_words = surv_words + target_words + cand_words
    clamped_all = tighten.clamp_long_words(all_words, curve)

    clips = [_score_clip(u_start, old_end, score=0.92), surv_clip]
    client = _GateFakeClient(payoff_by_clip={0: payoff_choice})

    llm_mod.make_client = lambda *a, **k: client
    ws["curves_path"].write_text(json.dumps(curve))
    opts = {
        "tighten": True,
        "min_length_s": min_length_s,
        "max_length_s": max_length_s,
        "length_bucket": length_bucket,
        "max_clips": 6,
        "two_layer_share": 0.0,
        "brief_text": BRIEF_TEXT,
            "paid_campaign": False,  # HS2: non-empty brief_text implies paid_campaign unless False.
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    word_end = float(all_words[-1]["end"])
    duration = max(word_end, max(float(c["end"]) for c in clips), 60.0) + 20.0
    prior = {
        "ingest": {
            "media_path": str(ws["media"]),
            "title": "Gate Property Test",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {
            "mode": "speech",
            "segments": [{"start": 0.0, "end": word_end, "words": all_words}],
            "word_count": len(all_words),
        },
        "diarize": {
            "segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": all_words}],
        },
        "events": {"timeline": timeline, "curves_path": str(ws["curves_path"])},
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
        "score": {"clips": clips},
    }
    ctx = queue._StageScopedContext(
        job=ws["job"],
        settings=settings,
        progress=lambda *_a: None,
        stage_name="autoclip",
        prior=prior,
    )
    out = ws["stage"].run(ctx)
    meta = {
        "u_start": u_start,
        "old_end": old_end,
        "clamped": clamped_all,
        "timeline": timeline,
        "min_length_s": min_length_s,
        "pre_plan": pre_plan,
    }
    return out, meta


def _classify_outcome(out: dict[str, Any]) -> tuple[bool, bool, bool, bool]:
    in_units = "0" in out["units"]
    in_rej = "0" in out["rejected"] and "wordless_mid" in out["rejected"]["0"].get("reasons", [])
    unit = out["units"].get("0") or {}
    has_cut = "wordless_cut_end" in unit and unit["wordless_cut_end"] is not None
    has_ext = "wordless_extended_end" in unit and unit["wordless_extended_end"] is not None

    is_untouched = in_units and not in_rej and not has_cut and not has_ext
    is_shortened = in_units and not in_rej and has_cut and not has_ext
    is_extended = in_units and not in_rej and has_ext and not has_cut
    is_rejected = in_rej and not in_units and not has_cut and not has_ext
    return is_untouched, is_shortened, is_extended, is_rejected


def test_G1_single_outcome() -> None:
    with _offline_stage_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(params=gate_params_st(mode="any"))
        def _prop(params: dict[str, Any]) -> None:
            out, _ = _materialize_and_run(ws, params)
            outcomes = _classify_outcome(out)
            assert sum(outcomes) == 1

        _prop()


def test_G2_safety_wordless_cap() -> None:
    with _offline_stage_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(
            params=st.one_of(
                gate_params_st(mode="any"),
                gate_params_st(mode="shortened"),
                gate_params_st(mode="extended"),
            )
        )
        def _prop(params: dict[str, Any]) -> None:
            out, meta = _materialize_and_run(ws, params)
            if "0" not in out["units"]:
                return
            unit = out["units"]["0"]
            final_plan = tighten.plan_from_keep_ranges(unit["keep_ranges"])
            unit_words = text.words_between(
                meta["clamped"], float(unit["start"]), float(unit["end"])
            )
            lw, _ = tighten.longest_wordless(unit_words, final_plan, events=meta["timeline"])
            assert round(lw, 3) <= tighten.MID_WORDLESS_MAX_S

        _prop()


def test_G3_shortened_properties() -> None:
    with _offline_stage_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(params=gate_params_st(mode="shortened"))
        def _prop(params: dict[str, Any]) -> None:
            out, meta = _materialize_and_run(ws, params)
            if "0" not in out["units"] or "wordless_cut_end" not in out["units"]["0"]:
                return
            unit = out["units"]["0"]
            new_end = float(unit["end"])
            old_end = meta["old_end"]
            assert abs(new_end - float(unit["wordless_cut_end"])) <= 1e-3
            assert new_end < old_end - EPS

            final_plan = tighten.plan_from_keep_ranges(unit["keep_ranges"])
            kept_words = tighten.remap_words(meta["clamped"], final_plan)
            assert kept_words
            last_word = str(kept_words[-1]["word"]).rstrip(TRAIL_QUOTE_BRACKETS)
            assert not last_word.endswith("?")

            assert float(unit["duration"]) >= meta["min_length_s"] - 1e-3
            assert final_plan.duration >= meta["min_length_s"] - EPS

        _prop()


def test_G4_extended_properties() -> None:
    with _offline_stage_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(params=gate_params_st(mode="extended"))
        def _prop(params: dict[str, Any]) -> None:
            out, meta = _materialize_and_run(ws, params)
            if "0" not in out["units"] or "wordless_extended_end" not in out["units"]["0"]:
                return
            unit = out["units"]["0"]
            new_end = float(unit["end"])
            old_end = meta["old_end"]
            assert abs(new_end - float(unit["wordless_extended_end"])) <= 1e-3
            assert old_end + EPS < new_end
            assert new_end <= old_end + tighten.WORDLESS_EXTEND_MAX_S + lengths.TAIL_PAD_S + 1e-3

            unit_words = text.words_between(meta["clamped"], float(unit["start"]), new_end)
            assert unit_words
            last_word = str(unit_words[-1]["word"]).rstrip(TRAIL_QUOTE_BRACKETS)
            assert not last_word.endswith("?")

            all_sents = text.sentences_of(meta["clamped"])
            padded_ends = {
                round(lengths.end_time_for(all_sents, idx, short=False), 3)
                for idx in range(len(all_sents))
            } | {
                round(lengths.end_time_for(all_sents, idx, short=True), 3)
                for idx in range(len(all_sents))
            }
            assert any(abs(new_end - pe) <= 1e-3 for pe in padded_ends)

        _prop()


def test_G5_rejected_properties() -> None:
    with _offline_stage_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(params=gate_params_st(mode="rejected"))
        def _prop(params: dict[str, Any]) -> None:
            out, meta = _materialize_and_run(ws, params)
            if "0" not in out["rejected"]:
                return
            rec = out["rejected"]["0"]
            if "wordless_mid" not in rec.get("reasons", []):
                return

            assert float(rec["wordless_s"]) > tighten.MID_WORDLESS_MAX_S

            extend_tried = rec.get("extend_tried", 0)
            assert isinstance(extend_tried, int) and not isinstance(extend_tried, bool)
            assert 0 <= extend_tried <= tighten.WORDLESS_EXTEND_TRIES

            if "extend_candidates" in rec:
                assert len(rec["extend_candidates"]) == rec["extend_tried"]

            assert abs(float(rec["end"]) - round(meta["old_end"], 3)) <= 1e-3

        _prop()


def test_G6_already_within_cap_untouched() -> None:
    with _offline_stage_workspace() as ws:

        @settings(max_examples=200, deadline=None, derandomize=True, database=None)
        @given(params=gate_params_st(mode="within_cap"))
        def _prop(params: dict[str, Any]) -> None:
            out, meta = _materialize_and_run(ws, params)
            pre_words = text.words_between(meta["clamped"], meta["u_start"], meta["old_end"])
            lw, _ = tighten.longest_wordless(pre_words, meta["pre_plan"], events=meta["timeline"])
            assert round(lw, 3) <= tighten.MID_WORDLESS_MAX_S

            assert "0" in out["units"]
            assert "0" not in out["rejected"]
            unit = out["units"]["0"]
            assert "wordless_cut_end" not in unit
            assert "wordless_extended_end" not in unit
            assert abs(float(unit["end"]) - round(meta["old_end"], 3)) <= 1e-3

        _prop()
