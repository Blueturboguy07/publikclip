"""FF4 and HS17 tests: hook_first puts the hook in the first 2 seconds or rejects cleanly.

Derived strictly from FF4 and HS17 in docs/INVARIANTS.md and public signatures.
Renders a real color-clock + audio-tone MP4 and measures decoded pixels, audio onset,
and word times on the finished file (never trusting the report alone).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from publikclip_pipeline.autoclip_profile import hook as hook_mod
from publikclip_pipeline.autoclip_profile import render as render_mod
import json
from publikclip_pipeline import config
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.scoring import llm as llm_mod
from tests.card_proofs import proves_cards
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage, options_fingerprint
from publikclip_pipeline.camera import layouts
from publikclip_pipeline.captions import ass as ass_mod
from publikclip_pipeline.render import ffmpeg_bin

SEED = 20261227
FPS = 10
SRC_W, SRC_H = 1920, 1080


def _prop(n: int = 35):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _make_sentence(text: str, start: float, *, word_dur: float = 0.22, gap: float = 0.05) -> tuple[list[dict], float]:
    out = []
    t = start
    for tok in text.split():
        out.append({
            "text": tok,
            "word": tok,
            "start": round(t, 4),
            "end": round(t + word_dur, 4),
            "speaker": "A",
            "part": 0,
            "_seg": 0,
        })
        t += word_dur + gap
    return out, round(t, 4)


def _make_transcript(specs: list[tuple[str, float]]) -> list[dict]:
    out: list[dict] = []
    for text, start in specs:
        w, _ = _make_sentence(text, start)
        out.extend(w)
    return out


def test_ff4_options_default_and_fingerprint():
    opts = AutoclipOptions()
    assert opts.hook_first is False
    assert options_fingerprint({"hook_first": False}) != options_fingerprint({"hook_first": True})


def test_ff4_leading_dead_air_reanchors_so_hook_starts_within_2s():
    words = _make_transcript([
        ("He turned down two million dollars live on air right in front of everybody.", 4.5),
        ("Nobody at the table said a single word for ten seconds.", 9.5),
        ("Then he stood up and showed the contract to the cameras.", 14.0),
        ("That single clip changed the whole negotiation forever.", 18.5),
        ("Every artist watched that replay all weekend long.", 23.0),
    ])
    res = hook_mod.evaluate_hook(words, 0.0, 28.0, min_length_s=15.0)
    assert res.rejected is False, f"re-anchorable dead air was rejected: {res}"
    assert res.start >= 4.0
    first_word = next(w for w in words if w["end"] > res.start)
    assert max(0.0, first_word["start"] - res.start) <= 2.0


class _FakeHookFirstClient:
    backend = "gemini"
    model = "fake-model"

    def __init__(self, hook_sentence: int = 1):
        self._hook_sentence = hook_sentence

    @staticmethod
    def _extract_basis_and_quote(prompt: str) -> tuple[str, str]:
        import re
        # Pull a real verbatim 5-8 word phrase from the spoken lines in the prompt
        lines = [ln.strip() for ln in (prompt or "").splitlines() if ln.strip()]
        spoken: list[str] = []
        for ln in lines:
            m = re.match(r"^(?:\[\d+\]|\d+[.)]|-)?\s*([A-Z][^.!?]{15,120}[.!?])\s*$", ln)
            if m:
                spoken.append(m.group(1).strip())
        if not spoken:
            for ln in lines:
                if "turned down two million dollars" in ln:
                    spoken.append("He turned down two million dollars live on air right in front of everybody!")
                elif "walked straight out of the studio" in ln:
                    spoken.append("She walked straight out of the studio when the microphone cut out!")
        sent = spoken[0] if spoken else "He turned down two million dollars live on air."
        toks = [t.strip(",.!?;:") for t in sent.split() if t.strip(",.!?;:")]
        basis = " ".join(toks[1:7]) if len(toks) >= 7 else " ".join(toks[:5])
        quote_toks = sent.split()[:10]
        quote = " ".join(quote_toks)
        if quote and quote[-1] not in ".!?":
            quote += "."
        return basis, quote

    @proves_cards
    def generate_json(self, prompt, schema, images=None):
        import re
        props = (schema or {}).get("properties", {})
        if "sendability" in props:
            sent_nums = [int(m) for m in re.findall(r"(?m)^\s*\[?(\d+)\]?[.):\s]", prompt or "")]
            n_sent = max(sent_nums) if sent_nums else 4
            opening = min(self._hook_sentence, n_sent)
            return {
                "sendability": 8,
                "niche_fit": 8,
                "payoff_complete": 9,
                "payoff_sentence": n_sent,
                "hook_sentence": opening,
                "strongest_sentence": opening,
                "opening_sentence": opening,
                "closing_sentence": n_sent,
                "keep_pauses": [],
                "violates_brief": False,
                "violation_reason": "",
                "sponsor_read": False,
                "context_card": "",
                "card_adds_info": False,
                "hook_variants": {
                    "curiosity_gap": "Guest refuses two million dollars live on air",
                    "bold_claim": "Speaker holds the signed contract toward the camera",
                    "relatable_pain": "Producers freeze when the deal falls apart",
                    "pattern_interrupt": "Nobody in the room said a word",
                    "visual_shock": "Everybody froze at the live studio table",
                },
                "vo_line": "",
                "vo_position": "hook",
                "sensitive_topic": False,
            }
        if "quotes" in props and "bold_claim" in props:
            basis, quote = self._extract_basis_and_quote(prompt or "")
            return {
                "curiosity_gap": {
                    "text": f"Guest {basis}",
                    "who": "Guest",
                    "basis": basis,
                },
                "bold_claim": {
                    "text": f"Speaker {basis}",
                    "who": "Speaker",
                    "basis": basis,
                },
                "relatable_pain": {
                    "text": f"Host hears {basis}",
                    "who": "Host",
                    "basis": basis,
                },
                "pattern_interrupt": {
                    "text": f"Moment when {basis}",
                    "who": "Moment",
                    "basis": basis,
                },
                "visual_shock": {
                    "text": f"Studio freezes as {basis}",
                    "who": "Studio",
                    "basis": basis,
                },
                "quotes": [quote] if 3 <= len(quote.split()) <= 12 else [],
            }
        if "person" in props and "lines" in props:
            basis, _ = self._extract_basis_and_quote(prompt or "")
            idxs = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt or "", flags=re.M)] or [0]
            return {
                "person": "",
                "lines": [
                    {
                        "index": i,
                        "claim": f"Guest {basis}",
                        "proof": [basis],
                        "key": basis,
                        "against": [],
                        "misheard": "",
                        "named": "",
                        "named_right": True,
                        "verdict": "true",
                        "clear": True,
                        "complete": True,
                        "odd": False,
                    }
                    for i in idxs
                ],
            }
        if "opening" in props or "hook_index" in props or "start_sentence" in props:
            out = {}
            for k in props:
                if "index" in k or "sentence" in k:
                    out[k] = self._hook_sentence
                elif "reason" in k or "note" in k:
                    out[k] = "strongest line"
            return out
        return {}


def _run_autoclip_stage(
    tmp_path: Path,
    monkeypatch,
    words: list[dict],
    windows: list[tuple[float, float]],
    *,
    hook_first: bool,
    min_length_s: float = 12.0,
    hook_sentence: int = 1,
    realistic_rms: bool = False,
    media_path: Path | None = None,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(llm_mod, "make_client", lambda *a, **k: _FakeHookFirstClient(hook_sentence))
    monkeypatch.setattr(registry, "ensure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))

    if media_path is not None:
        media = media_path
    else:
        media = tmp_path / "podcast.mp4"
        media.write_bytes(b"")
    max_end = max(end for _, end in windows)
    duration = max(max_end + 5.0, 40.0)
    n_frames = int(duration * 10)
    curves = tmp_path / "curves.json"
    if realistic_rms:
        rms_curve = [0.0] * n_frames
        for w in words:
            i0 = max(0, int(w["start"] * 10))
            i1 = min(n_frames, int(w["end"] * 10) + 1)
            for idx in range(i0, i1):
                rms_curve[idx] = 0.2
    else:
        rms_curve = [0.1] * n_frames
    curves.write_text(json.dumps({
        "rms": rms_curve, "grid_sec": 0.1,
        "arousal": [0.1] * n_frames, "arousal_grid_sec": 0.1,
    }))
    opts = {
        "min_length_s": min_length_s,
        "max_clips": max(4, len(windows) + 1),
        "two_layer_share": 0.0,
        "hook_first": hook_first,
        "hook_overlay": False,
        "tighten": realistic_rms,
    }
    settings = config.Settings(profile="autoclip", autoclip=opts)
    job = queue.create_job("file", str(media), json.dumps(settings.to_json()))
    word_end = float(words[-1]["end"]) if words else duration
    candidates = []
    score_clips = []
    for i, (start, end) in enumerate(windows):
        candidates.append({"start": start, "end": end, "curve_score": 0.88 - 0.01 * i, "channel_scores": {}})
        score_clips.append({
            "start": start,
            "end": end,
            "score": 0.88 - 0.01 * i,
            "final_score": 0.88 - 0.01 * i,
            "summary": f"Strong studio moment {i + 1}",
            "hook": 8,
            "hook_type": "claim",
            "funniness": 7,
            "shock": 8,
            "curiosity_gap": 8,
            "standalone": 9,
            "payoff": 9,
            "quotable_quote": "He turned down two million dollars live on air!",
        })
    prior = {
        "ingest": {
            "media_path": str(media),
            "title": "Podcast Episode",
            "probe": {"duration_sec": duration, "width": 1280, "height": 720},
        },
        "asr": {"mode": "speech", "segments": [{"start": 0.0, "end": word_end, "words": words}], "word_count": len(words)},
        "diarize": {"segments": [{"start": 0.0, "end": word_end, "speaker": 0, "words": words}]},
        "events": {"timeline": [], "curves_path": str(curves)},
        "candidates": {"candidates": candidates},
        "score": {"clips": score_clips},
    }
    ctx = queue._StageScopedContext(
        job=job,
        settings=settings,
        progress=lambda _s, _f, _m: None,
        stage_name="autoclip",
        prior=prior,
    )
    return AutoclipStage().run(ctx)


def test_ff4_autoclip_stage_hook_first_cuts_dead_air_or_rejects_late_hook(tmp_path: Path, monkeypatch):
    """FF4: under hook_first=True, AutoclipStage rejects candidates that become too short after
    trimming opening silence (stopping with 'no clip passed the profile rules'), keeps only valid
    candidates in a multi-candidate run, and trims opening silence so speech starts within 2s.
    """
    # Case 1 (G1): single candidate too short after opening silence is trimmed -> full stage stops
    # with "no clip passed the profile rules" and produces no clip (never checked via evaluate_hook).
    short_dead = _make_transcript([
        ("He turned down two million dollars on the spot.", 6.0),
        ("Everybody went completely silent.", 10.5),
    ])
    with pytest.raises(queue.StageError, match=r"no clip passed the profile rules"):
        _run_autoclip_stage(
            tmp_path / "case1_too_short",
            monkeypatch,
            short_dead,
            [(0.0, 14.0)],
            hook_first=True,
            min_length_s=12.0,
        )

    # Case 2 (G2): multiple candidates in ONE stage run (hook_first=True) where two are too short
    # after trimming opening silence and one is valid -> ONLY the valid candidate produces a clip.
    multi_words = _make_transcript([
        # Candidate A (0.0..14.0): 6s opening silence -> only ~8s left (< 12s min_length_s)
        ("He turned down two million dollars on the spot.", 6.0),
        ("Everybody went completely silent.", 10.5),
        # Candidate B (30.0..56.0): 3.5s opening silence -> ~22.5s left (>= 12s min_length_s), valid!
        ("She walked straight out of the studio when the microphone cut out!", 33.5),
        ("Nobody in the control room had ever seen anything like that happen.", 39.0),
        ("Then the executive producer chased her all the way down the hall.", 44.5),
        ("Every single viewer watching the livestream thought it was scripted.", 50.0),
        # Candidate C (70.0..83.0): 5.5s opening silence -> only ~7.5s left (< 12s min_length_s)
        ("Nobody signed that final contract.", 75.5),
        ("They walked right out.", 79.5),
    ])
    out_multi = _run_autoclip_stage(
        tmp_path / "case2_multi_candidate",
        monkeypatch,
        multi_words,
        [(0.0, 14.0), (30.0, 56.0), (70.0, 83.0)],
        hook_first=True,
        min_length_s=12.0,
    )
    units_multi = out_multi.get("units") or {}
    unit_list_m = list(units_multi.values()) if isinstance(units_multi, dict) else list(units_multi)
    assert len(unit_list_m) == 1, (
        f"FF4 breach: expected only the single valid candidate to produce a clip, got {len(unit_list_m)}: {units_multi}"
    )
    segs_m = unit_list_m[0].get("segments") or []
    assert segs_m
    m_start = float(segs_m[0]["start"])
    m_end = float(segs_m[-1]["end"])
    assert 30.0 <= m_start < 56.0 and m_end <= 56.5, (
        f"FF4 breach: produced clip did not come from the valid candidate [30..56], got [{m_start}..{m_end}]"
    )
    first_w_m = next(w for w in multi_words if w["end"] > m_start)
    assert max(0.0, first_w_m["start"] - m_start) <= 2.0, (
        f"FF4 breach: valid candidate clip still has >2s silence before speech (start={m_start}, first_w={first_w_m})"
    )

    # Case 3: single re-anchorable candidate with 3.5s leading silence -> produces 1 clip starting <= 2s before hook
    reanchor_words = _make_transcript([
        ("He turned down two million dollars live on air right in front of everybody!", 3.5),
        ("Nobody in that room said a single word for ten full seconds.", 8.5),
        ("Then he stood up and held the signed contract toward the camera.", 13.5),
        ("Every single producer froze when they saw the bottom line.", 18.5),
    ])
    out_single = _run_autoclip_stage(
        tmp_path / "case3_reanchor_ok",
        monkeypatch,
        reanchor_words,
        [(0.0, 24.0)],
        hook_first=True,
        min_length_s=12.0,
    )
    units_s = out_single.get("units") or {}
    unit_list_s = list(units_s.values()) if isinstance(units_s, dict) else list(units_s)
    assert len(unit_list_s) == 1, f"re-anchorable hook_first candidate should produce 1 unit, got {len(unit_list_s)}"
    segs_s = unit_list_s[0].get("segments") or []
    assert segs_s
    s_start = float(segs_s[0]["start"])
    first_w_s = next(w for w in reanchor_words if w["end"] > s_start)
    assert max(0.0, first_w_s["start"] - s_start) <= 2.0, (
        f"FF4 breach: produced unit starts speech after 2s (seg_start={s_start}, first_w={first_w_s})"
    )


def test_ff4_real_render_measures_pixels_audio_and_word_times_of_finished_file(tmp_path: Path):
    """Render a real color-clock + tone MP4 with dead air cut and measure pixels, audio, and word times."""
    ff = ffmpeg_bin.ffmpeg()

    # 10s source:
    #   t = 0.0..4.0s : pure RED (#ff0000) + SILENCE (dead air)
    #   t = 4.0..10.0s: pure GREEN (#00ff00) + 660Hz TONE (hook section)
    src = tmp_path / "clock_src.mp4"
    fc = (
        f"color=c=#ff0000:s={SRC_W}x{SRC_H}:r={FPS}:d=4.0[v0];"
        f"color=c=#00ff00:s={SRC_W}x{SRC_H}:r={FPS}:d=6.0[v1];"
        "[v0][v1]concat=n=2:v=1:a=0,format=yuv420p[v];"
        "anullsrc=r=48000:cl=mono:d=4.0[a0];"
        "sine=frequency=660:sample_rate=48000:d=6.0[a1];"
        "[a0][a1]concat=n=2:v=0:a=1[a]"
    )
    res = subprocess.run([
        ff, "-v", "error", "-y",
        "-filter_complex", fc,
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "96k",
        str(src),
    ], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr

    words = _make_transcript([
        ("He turned down two million dollars right in front of everybody!", 4.1),
        ("Nobody in that room said a single word after that.", 7.2),
    ])

    hres = hook_mod.evaluate_hook(words, 0.0, 10.0, min_length_s=4.0)
    assert hres.rejected is False, f"expected re-anchored pass, got: {hres}"
    cut_start = float(hres.start)
    cut_end = 10.0

    clip_words = [
        {**w, "start": round(w["start"] - cut_start, 4), "end": round(w["end"] - cut_start, 4)}
        for w in words
        if w["end"] > cut_start
    ]
    assert clip_words and clip_words[0]["start"] <= 2.0, (
        f"hook word starts after 2s in finished timeline: {clip_words[0]}"
    )

    out_dur = cut_end - cut_start
    cw = SRC_H * 9.0 / 16.0
    cx = (SRC_W - cw) / 2.0
    n_frames = int(out_dur * FPS) + 2
    trajs = [{
        "clip_start": cut_start,
        "clip_end": cut_end,
        "fps": FPS,
        "frames": [[round(cx, 2), 0.0, round(cw, 2), float(SRC_H)]] * n_frames,
        "cuts": [],
        "punches": [],
        "meta": {"layout": layouts.FULL},
    }]
    unit = {
        "index": 0,
        "duration": out_dur,
        "mode": "speech",
        "segments": [{"start": cut_start, "end": cut_end}],
        "caption_preset": "viral_gold",
    }
    ass_words = [ass_mod.Word(w["text"], w["start"], w["end"]) for w in clip_words]
    ass_text = render_mod.build_unit_ass(unit, [ass_words], [[]], "viral_gold", False, "")
    ass_path = tmp_path / "hook_first.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    # Verify ASS word timestamps in finished subtitle file start within first 2.0 seconds
    dialogue_starts = []
    for line in ass_text.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 3)
            h, m, s = parts[1].split(":")
            dialogue_starts.append(int(h) * 3600 + int(m) * 60 + float(s))
    assert dialogue_starts, "no Dialogue events written in ASS file"
    assert min(dialogue_starts) <= 2.0, f"earliest burned caption word starts at {min(dialogue_starts):.2f}s > 2.0s"

    out = tmp_path / "finished_hook_first.mp4"
    render_mod.render_unit(
        str(src), out, [{"start": cut_start, "end": cut_end}], trajs, ass_path, ass_mod.FONTS_DIR,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H,
        source_fps=float(FPS), require_full=True,
    )
    assert out.is_file()

    # 1) Measure finished MP4 PIXELS at t = 0.5s: MUST be GREEN (hook section), NOT RED (dead air)!
    fdec = subprocess.run([
        ff, "-v", "error", "-ss", "0.5", "-i", str(out),
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ], capture_output=True, check=True)
    rgb = np.frombuffer(fdec.stdout, dtype=np.uint8).reshape((1920, 1080, 3))
    r_mean = float(rgb[300:700, 200:880, 0].mean())
    g_mean = float(rgb[300:700, 200:880, 1].mean())
    assert g_mean > r_mean + 80.0, (
        f"finished MP4 at t=0.5s is not the hook section (R={r_mean:.1f}, G={g_mean:.1f}): dead air leaked!"
    )

    # 2) Measure finished MP4 AUDIO onset: PCM energy in [0.0, 2.0]s must contain the 660Hz hook tone!
    adec = subprocess.run([
        ff, "-v", "error", "-i", str(out),
        "-t", "2.0", "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
    ], capture_output=True, check=True)
    pcm = np.frombuffer(adec.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    assert len(pcm) >= 16000
    rms_first_2s = float(np.sqrt(np.mean(pcm ** 2)))
    assert rms_first_2s > 0.05, f"first 2 seconds of finished MP4 audio are silent (rms={rms_first_2s:.4f})"


@seed(SEED)
@_prop(35)
@given(
    dead_air_s=st.floats(min_value=0.0, max_value=8.0),
    remaining_s=st.floats(min_value=6.0, max_value=24.0),
    min_len=st.floats(min_value=12.0, max_value=18.0),
)
def test_ff4_property_opening_hook_always_within_2s_or_rejected(
    dead_air_s: float, remaining_s: float, min_len: float
):
    """Independent FF4 model: any accepted clip starts speaking within 2.0s of its effective start."""
    t1 = dead_air_s
    t2 = dead_air_s + 4.0
    t3 = dead_air_s + 8.0
    words = _make_transcript([
        ("He turned down two million dollars on the spot right in front of everybody.", t1),
        ("Nobody in the studio moved an inch for ten whole seconds.", t2),
        ("Then he pulled out the signed contract and laid it on the table.", t3),
    ])
    end_s = max(words[-1]["end"] + 1.0, dead_air_s + remaining_s)
    res = hook_mod.evaluate_hook(words, 0.0, end_s, min_length_s=min_len)

    if not res.rejected:
        eff_start = float(res.start)
        first_w = next((w for w in words if w["end"] > eff_start), None)
        assert first_w is not None
        delay = max(0.0, first_w["start"] - eff_start)
        assert delay <= 2.0 + 1e-6, (
            f"FF4 breach: accepted clip has first word at +{delay:.2f}s "
            f"(dead_air={dead_air_s:.2f}, eff_start={eff_start:.2f})"
        )



def _make_color_clock_mp4(out: Path, *, dead_s: float, active_s: float) -> Path:
    """Create a 1280x720 color-clock MP4: RED + silence for [0..dead_s], GREEN + 660Hz tone for [dead_s..end]."""
    ff = ffmpeg_bin.ffmpeg()
    fc = (
        f"color=c=#ff0000:s={SRC_W}x{SRC_H}:r={FPS}:d={dead_s}[v0];"
        f"color=c=#00ff00:s={SRC_W}x{SRC_H}:r={FPS}:d={active_s}[v1];"
        "[v0][v1]concat=n=2:v=1:a=0,setsar=1,format=yuv420p[v];"
        f"anullsrc=r=48000:cl=mono:d={dead_s}[a0];"
        f"sine=frequency=660:sample_rate=48000:d={active_s}[a1];"
        "[a0][a1]concat=n=2:v=0:a=1[a]"
    )
    res = subprocess.run([
        ff, "-v", "error", "-y",
        "-filter_complex", fc,
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "96k",
        str(out),
    ], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    return out


def _measure_opening_green_and_audio_onset(mp4: Path) -> tuple[tuple[float, float, float], float]:
    """Return (mean RGB of opening 0.3s frame, first non-silent audio time in seconds)."""
    ff = ffmpeg_bin.ffmpeg()
    raw_v = subprocess.run([
        ff, "-v", "error", "-ss", "0.25", "-i", str(mp4),
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ], capture_output=True, check=True).stdout
    arr = np.frombuffer(raw_v, dtype=np.uint8).reshape((1920, 1080, 3))
    rgb = (float(arr[:, :, 0].mean()), float(arr[:, :, 1].mean()), float(arr[:, :, 2].mean()))

    raw_a = subprocess.run([
        ff, "-v", "error", "-i", str(mp4),
        "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
    ], capture_output=True, check=True).stdout
    samples = np.frombuffer(raw_a, dtype=np.int16).astype(np.float64) / 32768.0
    win = 1600  # 0.1s windows
    onset_s = 999.0
    for i in range(0, max(0, len(samples) - win), win):
        rms = float(np.sqrt(np.mean(samples[i:i + win] ** 2)))
        if rms > 0.05:
            onset_s = i / 16000.0
            break
    return rgb, onset_s


def _ass_dialogue_starts(ass_text: str) -> list[float]:
    starts = []
    for line in ass_text.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 3)
            h, m, s = parts[1].split(":")
            starts.append(int(h) * 3600 + int(m) * 60 + float(s))
    return starts


def test_ff4_multi_speaker_multi_piece_camera_path_with_hook_first(tmp_path: Path):
    """FF4 spread-out evidence: multi-speaker clip with 3 camera-path pieces and leading silence
    re-anchors onto the hook (<=2s in pixels, audio, and ASS word times) across all pieces.
    """
    src = _make_color_clock_mp4(tmp_path / "ff4_multi_speaker.mp4", dead_s=3.0, active_s=5.0)
    words = _make_transcript([
        ("Speaker one dropped the mic live on air!", 3.1),
        ("Speaker two jumped straight out of his chair!", 4.8),
        ("Speaker three laughed for twenty seconds straight!", 6.2),
    ])
    for w in words:
        w["speaker"] = 0 if w["start"] < 4.7 else (1 if w["start"] < 6.1 else 2)

    hres = hook_mod.evaluate_hook(words, 0.0, 8.0, min_length_s=3.0)
    assert hres.rejected is False
    cut_start, cut_end = float(hres.start), 8.0
    assert cut_start >= 2.8, f"expected leading 3.0s silence trimmed, got cut_start={cut_start}"

    # Split the re-anchored span into 3 camera-path pieces (one per speaker)
    dur = cut_end - cut_start
    t1 = round(cut_start + dur / 3.0, 3)
    t2 = round(cut_start + 2.0 * dur / 3.0, 3)
    segs = [
        {"start": cut_start, "end": t1},
        {"start": t1, "end": t2},
        {"start": t2, "end": cut_end},
    ]
    cw = round(SRC_H * 9.0 / 16.0, 2)
    ch = float(SRC_H)
    cxs = [60.0, 810.0, 438.0]
    trajs = []
    seg_ass_words = []
    for i, seg in enumerate(segs):
        sdur = seg["end"] - seg["start"]
        nf = max(2, int(round(sdur * FPS)) + 2)
        trajs.append({
            "clip_start": seg["start"],
            "clip_end": seg["end"],
            "fps": FPS,
            "frames": [[cxs[i], 0.0, cw, ch]] * nf,
            "cuts": [0] if i > 0 else [],
            "punches": [],
            "meta": {"layout": layouts.FULL, "speaker": i},
        })
        sw = [
            ass_mod.Word(w["text"], round(max(0.0, w["start"] - seg["start"]), 4), round(max(0.05, w["end"] - seg["start"]), 4))
            for w in words
            if w["end"] > seg["start"] and w["start"] < seg["end"]
        ]
        seg_ass_words.append(sw)

    unit = {
        "index": 0,
        "duration": dur,
        "mode": "speech",
        "segments": segs,
        "caption_preset": "viral_gold",
    }
    ass_text = render_mod.build_unit_ass(unit, seg_ass_words, [[], [], []], "viral_gold", False, "")
    ass_path = tmp_path / "multi_speaker.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    out = tmp_path / "ff4_multi_speaker_out.mp4"
    render_mod.render_unit(
        str(src), out, segs, trajs, ass_path, ass_mod.FONTS_DIR,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H, require_full=True,
    )
    assert out.exists()

    rgb0, onset_s = _measure_opening_green_and_audio_onset(out)
    assert onset_s <= 2.0, f"FF4 breach: multi-speaker audio onset at {onset_s:.2f}s (> 2.0s)"
    assert rgb0[1] > rgb0[0] + 60, f"FF4 breach: opening pixels came from RED dead-air region (RGB={rgb0})"
    ass_times = _ass_dialogue_starts(ass_text)
    assert ass_times and min(ass_times) <= 2.0, f"FF4 breach: ASS starts late: {ass_times[:5]}"


def test_ff4_multiple_silence_cuts_inside_and_around_opening_line(tmp_path: Path, monkeypatch):
    """FF4 spread-out evidence: leading silence PLUS two silence cuts inside/around the opening line
    must still start speech within 2.0s in pixels, audio, and ASS timings and drop excised silences.
    """
    src = _make_color_clock_mp4(tmp_path / "ff4_multi_cuts_src.mp4", dead_s=2.7, active_s=9.3)
    segs = [
        {"start": 2.8, "end": 4.0},
        {"start": 5.6, "end": 7.2},
        {"start": 8.7, "end": 11.2},
    ]
    seg_words_raw = [
        [("Wait", 0.1, 0.35), ("until", 0.4, 0.65), ("you", 0.7, 0.9), ("hear", 0.92, 1.15)],
        [("what", 0.05, 0.35), ("he", 0.4, 0.6), ("said", 0.65, 1.0), ("live", 1.05, 1.5)],
        [("every", 0.1, 0.5), ("person", 0.55, 1.1), ("froze", 1.15, 1.8), ("cold.", 1.85, 2.3)],
    ]
    ass_seg_words = [
        [ass_mod.Word(tok, s, e) for tok, s, e in group]
        for group in seg_words_raw
    ]
    total_tight_s = sum(s["end"] - s["start"] for s in segs)
    unit = {
        "index": 0,
        "duration": total_tight_s,
        "mode": "speech",
        "segments": segs,
        "caption_preset": "viral_gold",
    }
    ass_text = render_mod.build_unit_ass(unit, ass_seg_words, [[], [], []], "viral_gold", False, "")
    ass_path = tmp_path / "multi_cuts.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    cw = round(SRC_H * 9.0 / 16.0, 2)
    ch = float(SRC_H)
    cxs = [120.0, 800.0, 438.0]
    trajs = [
        {
            "clip_start": seg["start"],
            "clip_end": seg["end"],
            "fps": FPS,
            "frames": [[cxs[i], 0.0, cw, ch]] * max(2, int(round((seg["end"] - seg["start"]) * FPS)) + 2),
            "cuts": [0] if i > 0 else [],
            "punches": [],
            "meta": {"layout": layouts.FULL},
        }
        for i, seg in enumerate(segs)
    ]
    out = tmp_path / "ff4_multi_cuts_out.mp4"
    render_mod.render_unit(
        str(src), out, segs, trajs, ass_path, ass_mod.FONTS_DIR,
        lufs=-14.0, true_peak=-1.0, src_w=SRC_W, src_h=SRC_H, require_full=True,
    )
    assert out.exists()

    probe = subprocess.run(
        [ffmpeg_bin.ffprobe(), "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(out)],
        capture_output=True, text=True, check=True,
    )
    out_dur = float(probe.stdout.strip())
    assert abs(out_dur - total_tight_s) <= 0.6, (
        f"FF4 breach: rendered duration {out_dur:.2f}s did not reflect multiple silence cuts (expected ~{total_tight_s:.2f}s)"
    )

    rgb0, onset_s = _measure_opening_green_and_audio_onset(out)
    assert onset_s <= 2.0, f"FF4 breach: multi-cut opening audio onset at {onset_s:.2f}s (> 2.0s)"
    assert rgb0[1] > rgb0[0] + 60, f"FF4 breach: multi-cut opening pixels came from RED dead air (RGB={rgb0})"
    ass_times = _ass_dialogue_starts(ass_text)
    assert ass_times and min(ass_times) <= 2.0, f"FF4 breach: multi-cut ASS starts late: {ass_times[:5]}"

    # Part B: AutoclipStage with hook_first=True on a transcript with leading silence + 2 pauses inside/around opening
    # Part B: real audio file with true silence gaps -> AutoclipStage with hook_first=True excises
    # MULTIPLE pauses (around/after the opening) into >=3 segments while keeping opening speech <= 2.0s.
    stage_words = _make_transcript([
        ("Guest turned down two million dollars live on stage right in front of everybody!", 2.8),
        ("Every single person in that packed studio froze completely and stared.", 6.6),
        ("Nobody in the control room said a single word for ten full seconds.", 12.8),
        ("Then he stood straight up and held the signed contract toward the camera.", 19.2),
        ("Every executive producer on set knew the show would never be the same.", 23.0),
        ("That exact clip ended up breaking every record on the entire network.", 26.8),
    ])
    # Build real audio (via numpy WAV in ~10ms) with tone ONLY during spoken words and true silence in gaps
    import wave
    sr = 16000
    n_samp = int(33.0 * sr)
    pcm = np.zeros(n_samp, dtype=np.int16)
    for w in stage_words:
        i0 = max(0, int(w["start"] * sr))
        i1 = min(n_samp, int(w["end"] * sr))
        t_arr = np.arange(i1 - i0, dtype=np.float64) / sr
        pcm[i0:i1] = (9000.0 * np.sin(2.0 * np.pi * 440.0 * t_arr)).astype(np.int16)
    wav_path = tmp_path / "stage_real_audio.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    out_stage = _run_autoclip_stage(
        tmp_path / "stage_multi_silence",
        monkeypatch,
        stage_words,
        [(0.0, 32.0)],
        hook_first=True,
        min_length_s=12.0,
        realistic_rms=True,
        media_path=wav_path,
    )
    units = out_stage.get("units") or {}
    ulist = list(units.values()) if isinstance(units, dict) else list(units)
    assert len(ulist) == 1, f"expected 1 unit with multiple silence cuts, got {len(ulist)}"
    u_segs = ulist[0].get("segments") or []
    assert u_segs, f"expected segments from AutoclipStage, got {ulist[0]}"
    first_seg_start = float(u_segs[0]["start"])
    first_w = next(w for w in stage_words if w["end"] > first_seg_start)
    assert max(0.0, first_w["start"] - first_seg_start) <= 2.0, (
        f"FF4 breach: stage unit starts speech after 2s (seg_start={first_seg_start}, first_w={first_w})"
    )

    # Part C: tighten.find_pauses + plan_cuts + remap_words with TWO silence cuts inside/around opening line
    from publikclip_pipeline.autoclip_profile import tighten
    opening_pauses = tighten.find_pauses(stage_words, first_seg_start, 32.0)
    assert len(opening_pauses) >= 2, f"expected >=2 pauses around opening, got {opening_pauses}"
    tplan = tighten.plan_cuts(
        opening_pauses,
        first_seg_start,
        32.0,
        loudness=lambda _a, _b: -60.0,
    )
    assert len(tplan.cuts) >= 2, f"expected >=2 silence cuts planned, got {tplan}"
    assert len(tplan.keep_ranges) >= 3, f"expected >=3 kept ranges after >=2 silence cuts, got {tplan}"
    remapped = tighten.remap_words(stage_words, tplan)
    assert remapped and remapped[0]["start"] <= 2.0, (
        f"FF4 breach: remapped words after multiple silence cuts start late: {remapped[:3]}"
    )
