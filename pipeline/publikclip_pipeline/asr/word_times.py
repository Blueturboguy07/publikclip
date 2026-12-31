"""When each word is spoken (docs/INVARIANTS.md, HS18): words are placed only where a voice is, and what cannot be true is found.

The aligner of whisperX has two habits that put words where nobody speaks: its path may end at any frame, so in a long piece with
pauses it can pack all words at the front and skip the rest; and a full stop or comma fits every sound, so the word before it
swallows the pause. `align` takes both away. `doubts` then looks for words that still cannot be true; the caller has the piece
transcribed again in short parts, and what is in doubt after that is `unsure`: no clip is made of it."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import contextmanager
import re

PAD_S = 0.15             # a voice is found this much too late or too early
LONGEST_WORD_S = 2.0
LONGEST_GAP_S = 3.0      # between two words of a sentence
MISSED_VOICE_S = 2.0     # so much voice without a word: words are missing or stand elsewhere
HEARD = 0.30             # mean score of a sentence under which its words were not found in the sound
HEARD_WORDS = 3          # shorter ones ("Mm-hmm.") score low even where they are right
PART_GAP_S = 0.8         # voices closer than this are transcribed again together
PART_PAD_S = 0.2

NO_VOICE = "where nobody speaks"
TOO_LONG = "a word that is too long"
TORN = "a pause inside a sentence"
MISSED = "a voice without words"
NOT_HEARD = "not found in the sound"

_ENDS_SENTENCE = re.compile(r"[.?!\u2026\u3002\uff01\uff1f][\"')\]]*$")

Span = tuple[float, float]


def _shared(a: float, b: float, spans: Sequence[Span]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


def _wide(voice: Sequence[Span]) -> list[Span]:
    """The voices with their margin, those that then touch as one."""
    out: list[Span] = []
    for a, b in sorted((a - PAD_S, b + PAD_S) for a, b in voice):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def sentences(words: Sequence[dict]) -> list[tuple[int, int]]:
    """(index of the first word, of the last one) of every sentence."""
    out, first = [], 0
    for i, w in enumerate(words):
        if i == len(words) - 1 or _ENDS_SENTENCE.search(w["word"]):
            out.append((first, i))
            first = i + 1
    return out


def doubts(words: Sequence[dict], piece: Span, voice: Sequence[Span]) -> list[dict]:
    """The parts of a transcribed piece whose word times cannot be true: [{start, end, why}]. `words` = its words with `word`,
    `start`, `end` and `score`, in the order they are spoken; `voice` = where a voice is heard in the source."""
    if not words:
        return []
    wide = _wide(voice)
    out = []
    edges = [piece[0], *(x for w in words for x in (w["start"], w["end"])), piece[1]]
    if any(b > a and _shared(a, b, voice) > MISSED_VOICE_S for a, b in zip(edges[::2], edges[1::2])):
        out.append({"start": piece[0], "end": piece[1], "why": MISSED})       # any word may belong there
    for first, last in sentences(words):
        said = words[first : last + 1]
        if any(b["start"] - a["end"] > LONGEST_GAP_S for a, b in zip(said, said[1:])):
            out.append({"start": said[0]["start"], "end": said[-1]["end"], "why": TORN})
        if len(said) >= HEARD_WORDS and sum(w["score"] for w in said) / len(said) < HEARD:
            out.append({"start": said[0]["start"], "end": said[-1]["end"], "why": NOT_HEARD})
    for w in words:
        if w["end"] - w["start"] > LONGEST_WORD_S:
            out.append({"start": w["start"], "end": w["end"], "why": TOO_LONG})
        elif _shared(w["start"], w["end"], wide) < 0.5 * (w["end"] - w["start"]):
            out.append({"start": w["start"], "end": w["end"], "why": NO_VOICE})
    return out


def in_doubt(words: Sequence[dict], found: Sequence[dict]) -> int:
    """How many of the words lie in such a part."""
    return sum(any(w["start"] < d["end"] and d["start"] < w["end"] for d in found) for w in words)


def parts(piece: Span, voice: Sequence[Span]) -> list[Span]:
    """The voices in a piece, those close together as one: what is transcribed again, each by itself."""
    out: list[Span] = []
    for a, b in sorted(voice):
        a, b = max(a, piece[0]), min(b, piece[1])
        if b <= a:
            continue
        if out and a - out[-1][1] < PART_GAP_S:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return [(max(0.0, a - PART_PAD_S), b + PART_PAD_S) for a, b in out]


def unsure_in(segments: Sequence[dict], unsure: Sequence[dict]) -> dict | None:
    """The first part of the source with untrue word times that one of the segments of a clip holds."""
    return next((u for s in segments for u in unsure
                 if min(float(s["end"]), u["end"]) - max(float(s["start"]), u["start"]) > 0.05), None)


# -- with the models ------------------------------------------------------------------------------------------------------


def voices(audio, sample_rate: int, vad=None) -> list[Span]:
    """Where a voice is heard, found as whisperX finds it before it transcribes (bundled Silero, no torch.hub)."""
    import torch

    if vad is None:
        from .vad import bundled_vad

        vad = bundled_vad({"vad_onset": 0.5, "chunk_size": 30})
    waveform = torch.from_numpy(audio) if hasattr(torch, "from_numpy") else audio
    found = vad({"waveform": waveform, "sample_rate": sample_rate})
    return [(float(s.start), float(s.end)) for s in found]


@contextmanager
def _to_the_end():
    """The path of the aligner has to reach the last frame."""
    import whisperx.alignment as lib

    before = lib.backtrack

    def backtrack(trellis, emission, tokens, blank_id=0):
        whole = trellis.clone()
        whole[:-1, -1] = -float("inf")
        return before(whole, emission, tokens, blank_id)

    lib.backtrack = backtrack
    try:
        yield
    finally:
        lib.backtrack = before


class _VoiceOnly:
    """The alignment model for one piece, in which only silence is possible where no voice is."""

    def __init__(self, model, blank: int, start: float, voice: Sequence[Span], sample_rate: int) -> None:
        self.model, self.blank, self.start, self.voice, self.rate = model, blank, start, _wide(voice), sample_rate

    def __call__(self, wave, **more):
        import torch

        got = self.model(wave, **more)
        scores = (got.logits if hasattr(got, "logits") else got[0]).clone()
        n = scores.shape[1]
        at = self.start + (torch.arange(n) + 0.5) * wave.shape[-1] / self.rate / n
        spoken = torch.zeros(n, dtype=torch.bool)
        for a, b in self.voice:
            spoken |= (at >= a) & (at <= b)
        scores[0, ~spoken] = -30.0
        scores[0, ~spoken, self.blank] = 0.0
        if hasattr(got, "logits"):
            got.logits = scores
            return got
        return scores, *got[1:]


def _words(segment: dict, voice: Sequence[Span]) -> list[dict]:
    """The words of a sentence with the times of their letters alone, none longer than the voice in which its last letter starts."""
    chars = [c for c in segment.get("chars") or [] if str(c["char"]).strip()]
    out, i = [], 0
    for w in segment.get("words", []):
        text = str(w.get("word", "")).strip()
        size = len("".join(text.split()))
        own, i = chars[i : i + size], i + size
        letters = [c for c in own if str(c["char"]).isalnum() and "start" in c and "end" in c]
        if letters:
            start, end = float(letters[0]["start"]), float(letters[-1]["end"])
            last = float(letters[-1]["start"])
            end = next((max(last + 0.02, min(end, b)) for a, b in voice if a <= last <= b), end)
            score = sum(float(c.get("score", 0.0)) for c in letters) / len(letters)
        elif "start" in w and "end" in w:
            start, end, score = float(w["start"]), float(w["end"]), float(w.get("score", 0.0))
        else:
            continue
        out.append({"word": text, "start": round(start, 3), "end": round(end, 3), "score": round(score, 3)})
    return out


def align(segment: dict, model, meta: dict, audio, device: str, voice: Sequence[Span], sample_rate: int) -> list[dict]:
    """The sentences of one transcribed piece, each with the times of its words."""
    import whisperx

    blank = next((n for c, n in meta["dictionary"].items() if c in ("[pad]", "<pad>")), 0)
    with _to_the_end():
        got = whisperx.align([dict(segment)], _VoiceOnly(model, blank, float(segment["start"]), voice, sample_rate),
                             meta, audio, device, return_char_alignments=True)
    wide = _wide(voice)
    out = []
    for s in got["segments"]:
        words = _words(s, wide)
        a, b = (words[0]["start"], words[-1]["end"]) if words else (float(s["start"]), float(s["end"]))
        out.append({"start": round(a, 3), "end": round(b, 3), "text": str(s.get("text", "")).strip(), "words": words})
    return out


def place(pieces: Sequence[dict], align_piece: Callable[[dict], list[dict]], voice: Sequence[Span],
          again: Callable[[Sequence[Span]], list[str]]) -> tuple[list[dict], list[dict], dict]:
    """(sentences with their words, the parts whose word times stay unsure, what was done) for the transcribed pieces (HS18).
    `again` transcribes short parts of the source by themselves and returns their texts."""
    first = [(p, s, doubts([w for x in s for w in x["words"]], (float(p["start"]), float(p["end"])), voice))
             for p, s in ((p, align_piece(p)) for p in pieces)]
    asked = [(n, part) for n, (p, _, bad) in enumerate(first) if bad for part in parts((float(p["start"]), float(p["end"])), voice)]
    texts = again([part for _, part in asked]) if asked else []
    out: list[dict] = []
    unsure: list[dict] = []
    better = 0
    for n, (_, said, bad) in enumerate(first):
        if bad:
            new, new_bad = [], []
            for (m, part), text in zip(asked, texts):
                if m == n and text.strip():
                    got = align_piece({"start": part[0], "end": part[1], "text": text})
                    new += got
                    new_bad += doubts([w for x in got for w in x["words"]], part, voice)
            count = [in_doubt([w for x in s for w in x["words"]], b) for s, b in ((said, bad), (new, new_bad))]
            if any(x["words"] for x in new) and count[1] < count[0]:
                said, bad, better = new, new_bad, better + 1
        out += said
        unsure += bad
    unsure = [{"start": round(u["start"], 3), "end": round(u["end"], 3), "why": u["why"]} for u in unsure]
    return out, unsure, {"pieces": len(first), "in_doubt": sum(bool(b) for _, _, b in first), "corrected": better}
