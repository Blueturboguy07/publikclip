"""Verified lyric transcription + strict anti-hallucination filter + beat-timed text cues.

General rules for music-video clips (TS9):
  - Transcribe music audio without Silero VAD dropping vocals over heavy percussion.
  - Keep ONLY verified, high-confidence words actually heard in the track (NEVER invent lyrics).
  - Reject Whisper music hallucinations (boilerplate intros/outros, bracketed tags, gibberish loops).
  - When no reliable lyrics exist for a gap >= 2.2s after the opening hook (or on an instrumental),
    emit short, punchy beat-timed house-look text cues aligned to detected musical beats.
"""

from __future__ import annotations

import re
from typing import Any, Sequence

import numpy as np

# Known Whisper hallucination boilerplate on music/instrumental audio.
_HALLUCINATION_RE = re.compile(
    r"(?i)\b(?:"
    r"thank\s+you\s+for\s+watching|thanks\s+for\s+watching|please\s+subscribe|"
    r"like\s+and\s+subscribe|subtitles?\s+by|captions?\s+by|amara\.org|"
    r"transcribed\s+by|www\.|https?://|copyright|all\s+rights\s+reserved|"
    r"mbc\s+news|sbs\s+news|applause|laughter|cheering|instrumental|music\s+playing"
    r")\b"
)
_BRACKET_RE = re.compile(r"^[\[\(\{<].*[\]\)\}>]$")
_NON_WORD_RE = re.compile(r"^[^A-Za-z0-9]+$")

# Positive, non-lyric visual/energy beat cues used ONLY when no reliable lyrics cover a beat gap.
_BEAT_CUES_POSITIVE: tuple[str, ...] = (
    "WAIT FOR IT",
    "PURE CINEMA",
    "FEEL THE ENERGY",
    "TURN IT UP",
    "NEXT LEVEL",
    "LOOK AT THIS SHOT",
    "NO MISSES",
    "LOCKED IN",
)


def transcribe_music_lyrics(
    audio: np.ndarray,
    sr: int = 16000,
    *,
    language: str = "en",
    models_ladder: Sequence[str] = ("large-v3-turbo", "small", "base"),
) -> tuple[list[dict[str, Any]], str]:
    """Run faster-whisper on music audio with vad_filter=False so heavy beats do not drop vocals.

    Returns `(segments, model_name)`. Never raises on empty/instrumental tracks.
    """
    if audio is None or len(audio) == 0:
        return [], "none"
    try:
        from faster_whisper import WhisperModel
    except Exception:  # noqa: BLE001
        return [], "unavailable"

    wav = np.asarray(audio, dtype=np.float32)
    if wav.ndim > 1:
        wav = wav.mean(axis=1)
    if sr != 16000 and len(wav) > 0:
        try:
            import librosa

            wav = librosa.resample(wav, orig_sr=sr, target_sr=16000).astype(np.float32)
        except Exception:  # noqa: BLE001
            pass

    model = None
    used_model = "none"
    for name in models_ladder:
        try:
            model = WhisperModel(str(name), device="cpu", compute_type="int8")
            used_model = str(name)
            break
        except Exception:  # noqa: BLE001
            continue
    if model is None:
        return [], "none"

    try:
        segs_iter, _ = model.transcribe(
            wav,
            language=language or None,
            word_timestamps=True,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        raw_segs = list(segs_iter)
    except Exception:  # noqa: BLE001
        return [], used_model

    out: list[dict[str, Any]] = []
    for seg in raw_segs:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        words_out: list[dict[str, Any]] = []
        for w in getattr(seg, "words", None) or ():
            tok = str(getattr(w, "word", "") or "").strip()
            if not tok:
                continue
            ws = float(getattr(w, "start", seg.start))
            we = float(getattr(w, "end", seg.end))
            if we <= ws:
                we = ws + 0.06
            prob = float(getattr(w, "probability", 0.0) or 0.0)
            words_out.append({
                "word": tok,
                "start": round(ws, 3),
                "end": round(we, 3),
                "score": round(prob, 4),
            })
        out.append({
            "start": round(float(getattr(seg, "start", 0.0)), 3),
            "end": round(float(getattr(seg, "end", 0.0)), 3),
            "text": text,
            "avg_logprob": round(float(getattr(seg, "avg_logprob", -1.0) or -1.0), 4),
            "no_speech_prob": round(float(getattr(seg, "no_speech_prob", 1.0) or 1.0), 4),
            "words": words_out,
        })
    return out, used_model


def _is_loop_hallucination(tokens: list[str]) -> bool:
    """Detect degenerate Whisper loops like 'la la la la la la' or single-token stutters >= 5x."""
    if len(tokens) < 5:
        return False
    norm = [re.sub(r"[^a-z0-9]+", "", t.lower()) for t in tokens if re.sub(r"[^a-z0-9]+", "", t.lower())]
    if len(norm) < 5:
        return True
    uniq = set(norm)
    if len(uniq) == 1:
        return True
    # Single token repeated 5+ consecutive times
    run = 1
    for i in range(1, len(norm)):
        if norm[i] == norm[i - 1]:
            run += 1
            if run >= 5:
                return True
        else:
            run = 1
    return False


def filter_reliable_lyric_words(
    segments: Sequence[dict[str, Any]],
    *,
    clip_start: float = 0.0,
    clip_end: float | None = None,
    min_word_prob: float = 0.40,
    min_seg_mean_prob: float = 0.60,
    max_no_speech: float = 0.45,
    min_avg_logprob: float = -0.55,
) -> list[dict[str, Any]]:
    """Return ONLY verified, reliable synced lyric words inside [clip_start, clip_end].

    Never invents lyrics: segments failing acoustic confidence or hallucination checks are dropped.
    """
    out: list[dict[str, Any]] = []
    for seg in segments or ():
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text or _HALLUCINATION_RE.search(text) or _BRACKET_RE.match(text):
            continue
        avg_lp = seg.get("avg_logprob")
        nsp = seg.get("no_speech_prob")
        if avg_lp is not None and float(avg_lp) < min_avg_logprob:
            continue
        if nsp is not None and float(nsp) > max_no_speech:
            continue

        raw_words = [w for w in (seg.get("words") or ()) if isinstance(w, dict)]
        if not raw_words:
            continue
        tokens = [str(w.get("word") or "").strip() for w in raw_words if str(w.get("word") or "").strip()]
        if _is_loop_hallucination(tokens):
            continue

        # Check mean word confidence across the segment (when scores are present)
        probs = [float(w["score"]) for w in raw_words if w.get("score") is not None]
        if probs and (sum(probs) / len(probs)) < min_seg_mean_prob:
            continue

        for w in raw_words:
            tok = str(w.get("word") or "").strip()
            if not tok or _BRACKET_RE.match(tok) or _NON_WORD_RE.match(tok):
                continue
            ws = float(w.get("start", 0.0))
            we = float(w.get("end", ws + 0.08))
            if we <= clip_start:
                continue
            if clip_end is not None and ws >= clip_end:
                continue
            score = w.get("score")
            # Keep words in a high-confidence segment if score >= min_word_prob (or if high-prob neighbors frame a short function word)
            if score is not None and float(score) < min_word_prob:
                if len(re.sub(r"[^A-Za-z]", "", tok)) > 4 or (probs and (sum(probs) / len(probs)) < 0.78):
                    continue
            clamped_s = max(clip_start, ws)
            clamped_e = min(clip_end, we) if clip_end is not None else we
            if clamped_e <= clamped_s + 0.02:
                clamped_e = clamped_s + 0.08
            out.append({
                "word": tok,
                "start": round(clamped_s, 3),
                "end": round(clamped_e, 3),
                "score": round(float(score), 4) if score is not None else None,
            })

    out.sort(key=lambda x: (float(x["start"]), float(x["end"])))
    return out


def build_beat_text_words(
    clip_dur: float,
    beats_rel: Sequence[float],
    existing_words: Sequence[Any],
    *,
    hook_end_s: float = 3.6,
    artist: str = "",
    song: str = "",
    gap_threshold_s: float = 2.8,
) -> list[dict[str, Any]]:
    """Fill any dead screen gap >= `gap_threshold_s` after `hook_end_s` with beat-timed text words.

    NEVER invents lyrics: uses only verified artist/song metadata or short beat-synced visual cues.
    Returns word dicts on clip-relative time (`0..clip_dur`) suitable for the house caption engine.
    """
    if clip_dur <= hook_end_s + 0.6:
        return []

    # Collect occupied caption intervals (clip-relative)
    occ: list[tuple[float, float]] = [(0.0, max(0.0, float(hook_end_s)))]
    for w in existing_words or ():
        ws = float(w.start if hasattr(w, "start") else w["start"])
        we = float(w.end if hasattr(w, "end") else w["end"])
        if we > ws:
            occ.append((ws, we))
    occ.sort()

    # Merge overlapping intervals
    merged: list[tuple[float, float]] = []
    for a, b in occ:
        if merged and a <= merged[-1][1] + 0.35:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))

    # Find empty gaps >= gap_threshold_s inside [hook_end_s, clip_dur - 0.3]
    gaps: list[tuple[float, float]] = []
    cursor = float(hook_end_s)
    for a, b in merged:
        if a > cursor and (a - cursor) >= gap_threshold_s:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if clip_dur - 0.3 - cursor >= gap_threshold_s:
        gaps.append((cursor, clip_dur - 0.25))

    if not gaps:
        return []

    # Build clean standalone beat-timed cue pool (strictly verified metadata + positive beat cues; never invented lyrics)
    pool: list[str] = []
    if artist and artist.strip():
        pool.append(artist.strip().upper())
    pool.extend(_BEAT_CUES_POSITIVE)

    beats_sorted = sorted(float(b) for b in (beats_rel or ()) if 0.0 < float(b) < clip_dur)
    out_words: list[dict[str, Any]] = []
    cue_idx = 0

    for ga, gb in gaps:
        # Leave >= 0.70s clean breathing room on BOTH sides so caption chunker never glues beat cues to adjacent lyrics
        safe_end = gb - 0.70
        t = ga + 0.70
        while t < safe_end - 0.60:
            cands = [b for b in beats_sorted if max(ga + 0.70, t - 0.15) <= b <= min(safe_end - 0.55, t + 0.45)]
            cue_start = cands[0] if cands else t
            cue_end = min(safe_end, cue_start + 1.45)
            end_cands = [b for b in beats_sorted if cue_start + 0.80 <= b <= min(safe_end, cue_start + 1.85)]
            if end_cands:
                cue_end = end_cands[0]
            if cue_end - cue_start < 0.55:
                break
            line = pool[cue_idx % len(pool)]
            cue_idx += 1
            toks = line.split()
            step = (cue_end - cue_start) / max(1, len(toks))
            for idx_tok, tok in enumerate(toks):
                ws = cue_start + idx_tok * step
                we = min(cue_end, ws + step * 0.96)
                out_words.append({
                    "word": tok,
                    "start": round(ws, 3),
                    "end": round(max(ws + 0.08, we), 3),
                    "is_beat_cue": True,
                })
            t = cue_end + 0.45

    return out_words
