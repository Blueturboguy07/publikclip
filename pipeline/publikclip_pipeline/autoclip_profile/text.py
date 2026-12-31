"""Word flattening and sentence splitting shared by the autoclip modules.

Words are the diarize stage's dicts: {"word", "start", "end", ...}. A sentence
ends after terminal punctuation, at an ASR segment boundary, or at a pause
longer than SENTENCE_GAP_S.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SENTENCE_GAP_S = 1.0
_TERMINAL = re.compile(r"[.!?…][\"')\]]*$")


@dataclass
class Sentence:
    index: int
    words: list[dict] = field(default_factory=list)

    @property
    def start(self) -> float:
        return float(self.words[0]["start"])

    @property
    def end(self) -> float:
        return float(self.words[-1]["end"])

    @property
    def text(self) -> str:
        return " ".join(str(w["word"]).strip() for w in self.words)


def flatten_words(segments: list[dict]) -> list[dict]:
    """All words of all ASR segments in time order, each tagged with its segment id."""
    out: list[dict] = []
    for seg_id, seg in enumerate(segments):
        for w in seg.get("words", []) or []:
            if "start" not in w or "end" not in w:
                continue
            item = dict(w)
            item["_seg"] = seg_id
            out.append(item)
    out.sort(key=lambda w: (float(w["start"]), float(w["end"])))
    return out


def words_between(words: list[dict], start: float, end: float) -> list[dict]:
    """Words that START inside [start, end)."""
    return [w for w in words if start <= float(w["start"]) < end]


def sentences_of(words: list[dict]) -> list[Sentence]:
    """Split a time-ordered word list into sentences."""
    out: list[Sentence] = []
    current: list[dict] = []
    for i, w in enumerate(words):
        current.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        brk = (
            nxt is None
            or _TERMINAL.search(str(w["word"]).strip()) is not None
            or nxt.get("_seg") != w.get("_seg")
            or float(nxt["start"]) - float(w["end"]) > SENTENCE_GAP_S
        )
        if brk:
            out.append(Sentence(index=len(out), words=current))
            current = []
    return out


def is_sentence_start(words: list[dict], i: int) -> bool:
    """True when words[i] opens a sentence (first word, after terminal
    punctuation, after an ASR segment boundary, or after a long pause)."""
    if i <= 0:
        return True
    prev, cur = words[i - 1], words[i]
    return (
        _TERMINAL.search(str(prev["word"]).strip()) is not None
        or prev.get("_seg") != cur.get("_seg")
        or float(cur["start"]) - float(prev["end"]) > SENTENCE_GAP_S
    )


def norm_token(word: str) -> str:
    """Lowercase, punctuation stripped; keeps apostrophes inside words."""
    return re.sub(r"^[^\w$%]+|[^\w$%]+$", "", str(word).lower())


def plain_text(words: list[dict]) -> str:
    return " ".join(str(w["word"]).strip() for w in words)


def content_tokens(text: str) -> set[str]:
    """Lowercase words of 4+ letters, for crude restatement checks."""
    return {t for t in re.findall(r"[a-z0-9']+", text.lower()) if len(t) >= 4}
