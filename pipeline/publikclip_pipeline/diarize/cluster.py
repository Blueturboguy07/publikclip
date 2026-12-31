"""Who speaks when: voice samples per spoken piece, grouped by how alike they are, then turns, then words (HS12).

A piece is what one person says in one go: it ends at the end of a sentence, at a pause or after a few seconds. Windows that
slide over the audio without regard to that mix two voices at every change of speaker, and the groups run into each other.

The word-assignment tie-breaking (largest total intersection with a speaker
turn, midpoint-nearest fallback) follows whisperX diarize.py's algorithm
(BSD-2-Clause) reimplemented over plain numpy interval arrays.
"""

from __future__ import annotations

from collections.abc import Sequence
import re

import numpy as np

PAUSE_S = 0.5              # a pause this long ends a piece, and a turn
PIECE_S = 4.0              # a longer stretch without either is split
SURE_S = 1.5               # a piece this long says by itself whose voice it is
SHORT_S = 0.75             # one shorter than this belongs to the words before it
APART = 0.42               # cosine distance between the averages of two voices
VOICE_S = 6.0              # who speaks less than this in the whole source is not a voice of its own (HS12)
MARGIN = 0.1               # so much closer to one voice than to the next must a short piece be
INSIDE = 0.7               # share of a window that must lie in the piece

_SENTENCE_END = re.compile(r"[.?!][\"')\]]*$")


def pieces_of(segments: Sequence[dict]) -> list[tuple[float, float]]:
    """(start, end) of everything that is said in one go."""
    out: list[tuple[float, float]] = []
    for seg in segments:
        spoken = [w for w in seg.get("words") or [] if "start" in w and "end" in w]
        if not spoken:
            out.append((float(seg["start"]), float(seg["end"])))
            continue
        piece: list[float] = []             # start, end
        for w in spoken:
            a, b = float(w["start"]), float(w["end"])
            if piece and (a - piece[1] >= PAUSE_S or b - piece[0] > PIECE_S):
                out.append((piece[0], piece[1]))
                piece = []
            piece = [piece[0] if piece else a, b]
            if _SENTENCE_END.search(str(w.get("word", "")).strip()):
                out.append((piece[0], piece[1]))
                piece = []
        if piece:
            out.append((piece[0], piece[1]))
    return [(a, b) for a, b in out if b > a]


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.where(n == 0, 1.0, n)


def _piece_voices(pieces: Sequence[tuple[float, float]], windows: Sequence[tuple[float, float]], embeddings: np.ndarray) -> np.ndarray:
    a, b = (np.array([w[k] for w in windows], dtype=float) for k in (0, 1))
    out = []
    for start, end in pieces:
        inside = np.minimum(b, end) - np.maximum(a, start) > INSIDE * (b - a)
        if not inside.any():
            inside = np.zeros(len(a), dtype=bool)
            inside[int(np.argmin(np.abs((a + b) / 2 - (start + end) / 2)))] = True
        out.append(embeddings[inside].mean(axis=0))
    return _unit(np.stack(out))


def voices(pieces: Sequence[tuple[float, float]], windows: Sequence[tuple[float, float]], embeddings: np.ndarray) -> np.ndarray:
    """The speaker of every piece, numbered in the order in which they are first heard."""
    if not pieces:
        return np.zeros(0, dtype=int)
    voice = _piece_voices(pieces, windows, embeddings)
    length = np.array([b - a for a, b in pieces])
    long = np.flatnonzero(length >= SURE_S)
    if len(long) < 2:
        return np.zeros(len(pieces), dtype=int)

    from scipy.cluster.hierarchy import fcluster, linkage

    group = fcluster(linkage(voice[long], "average", metric="cosine"), APART, "distance")
    total = {g: float(length[long][group == g].sum()) for g in np.unique(group)}
    people = [g for g, s in total.items() if s >= VOICE_S] or [max(total, key=lambda g: total[g])]
    centre = _unit(np.stack([voice[long][group == g].mean(axis=0) for g in people]))
    near = voice @ centre.T
    own = dict(zip(long.tolist(), group.tolist()))
    labels = np.full(len(pieces), -1, dtype=int)
    for k in range(len(pieces)):
        if own.get(k) in people:
            labels[k] = people.index(own[k])
        elif k in own or len(people) == 1:
            labels[k] = int(np.argmax(near[k]))
        elif length[k] >= SHORT_S:
            second, first = np.sort(near[k])[-2:]
            if first - second >= MARGIN:
                labels[k] = int(np.argmax(near[k]))
    for k in range(1, len(labels)):             # not sure: it goes with what was said before it
        if labels[k] < 0:
            labels[k] = labels[k - 1]
    for k in range(len(labels) - 2, -1, -1):
        if labels[k] < 0:
            labels[k] = labels[k + 1]
    order = {int(old): new for new, old in enumerate(dict.fromkeys(labels.tolist()))}
    return np.array([order[int(v)] for v in labels])


def turns_of(pieces: Sequence[tuple[float, float]], labels: Sequence[int]) -> list[dict]:
    """The pieces of one speaker without a pause between them are one turn."""
    out: list[dict] = []
    for (a, b), who in zip(pieces, labels):
        if out and out[-1]["speaker"] == int(who) and a - out[-1]["end"] < PAUSE_S:
            out[-1]["end"] = round(max(out[-1]["end"], b), 3)
        else:
            out.append({"speaker": int(who), "start": round(a, 3), "end": round(b, 3)})
    return out


def assign_words(segments: list[dict], turns: list[dict]) -> None:
    """Mutates segments: adds 'speaker' to each word and each segment.

    Largest-intersection rule per word; midpoint-nearest turn as fallback
    (whisperX assign_word_speakers algorithm)."""
    if not turns:
        return
    starts = np.array([t["start"] for t in turns])
    ends = np.array([t["end"] for t in turns])
    speakers = [t["speaker"] for t in turns]

    def _word_speaker(w_start: float, w_end: float) -> int:
        inter = np.minimum(ends, w_end) - np.maximum(starts, w_start)
        best = int(np.argmax(inter))
        if inter[best] > 0:
            return speakers[best]
        mid = (w_start + w_end) / 2
        centers = (starts + ends) / 2
        return speakers[int(np.argmin(np.abs(centers - mid)))]

    for seg in segments:
        votes: dict[int, float] = {}
        for word in seg.get("words", []):
            spk = _word_speaker(word["start"], word["end"])
            word["speaker"] = spk
            votes[spk] = votes.get(spk, 0.0) + (word["end"] - word["start"])
        if votes:
            seg["speaker"] = max(votes.items(), key=lambda kv: kv[1])[0]
