"""Originality layer (SPEC 3c): storyline edit, context card, TTS line.

This module holds the LLM prompts, their JSON schemas and the validation of
what comes back. Nothing here calls a model: stage.py does, through the stock
scoring/llm.py client. Every LLM answer is validated before use and a bad
answer costs the element, never the run.

Elements recorded per clip (render.json `originality`):
  storyline_edit  2 or more moments joined, with an LLM-chosen reason
  context_card    on-screen card for a new viewer, true to the clip (docs/INVARIANTS.md, CARD6 to CARD12)
  vo              commentary voiceover (local Kokoro, off by default), 3 to 8 s
Layers that do NOT count (faceless.md R9): subtitles, borders, speed changes,
credits, the hook text overlay.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from . import card_facts
from .frame1 import contains_meta_leak
from .text import Sentence, content_tokens, norm_token

STORYLINE = "storyline_edit"
CONTEXT_CARD = "context_card"
VO = "vo"
LAYER_TYPES_THAT_COUNT = {"vo", "card", "storyline", "broll"}

RELATIONS = ["setup_payoff", "claim_evidence", "question_answer", "contrast", "escalation"]

CARD_MIN_WORDS, CARD_MAX_WORDS = 3, 22
HOOK_MIN_WORDS, HOOK_MAX_WORDS = 3, 8
MUTED_OPENING_MAX_S = 8.0
VO_MIN_WORDS, VO_MAX_WORDS = 8, 26   # about 3 to 8 s of speech at a calm pace
VO_MAX_OVERLAP = 0.4                 # share of the line's content words found in the clip transcript
HOOK_ARCHETYPES = ["curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock"]
STORY_SEG_MIN_S, STORY_SEG_MAX_S = 2.5, 30.0
STORY_MAX_GAP_S = 300.0           # 5-minute max gap between consecutive spliced segments
STORY_CALLBACK_MAX_GAP_S = 600.0  # 10-minute hard ceiling when relation == "callback"

# ---------------------------------------------------------------------------
# Schemas

STORYLINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "relation": {"type": "string", "enum": RELATIONS},
                    "reason": {"type": "string", "description": "one sentence: why these moments belong together in this order"},
                    "segments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "moment": {"type": "integer"},
                                "first_sentence": {"type": "integer"},
                                "last_sentence": {"type": "integer"},
                            },
                            "required": ["moment", "first_sentence", "last_sentence"],
                        },
                    },
                },
                "required": ["relation", "reason", "segments"],
            },
        }
    },
    "required": ["edits"],
}

PLAN_ENTRY_PROPS: dict[str, Any] = {
    "sendability": {"type": "integer", "description": "0-10: would a viewer DM this to a friend (strong claim, relatable, funny, useful, tribal)?"},
    "niche_fit": {"type": "integer", "description": "0-10: fit with the account niche and the campaign audience"},
    "payoff_complete": {"type": "integer", "description": "0-10: setup and payoff both inside the clip, no outside context needed"},
    "payoff_sentence": {"type": "integer", "description": "index of the sentence that delivers the payoff (the clip should end there), or -1"},
    "violates_brief": {"type": "boolean", "description": "true if the clip contains anything the campaign brief forbids"},
    "violation_reason": {"type": "string"},
    "sponsor_read": {"type": "boolean", "description": "true if the clip is an ad or sponsor read"},
    "context_card": {"type": "string", "description": "6-16 words for a new viewer: who, which game or show, what is going on; only what the clip says or shows, or empty"},
    "card_proof": {"type": "string", "description": "the words that carry the card, copied exactly from the clip (or the text or thing visible in the attached frames), or empty"},
    "card_adds_info": {"type": "boolean"},
    "hook_variants": {
        "type": "object",
        "description": "the on-screen hook text for frame 0, 3 to 8 words each, one per archetype",
        "properties": {a: {"type": "string"} for a in HOOK_ARCHETYPES},
        "required": list(HOOK_ARCHETYPES),
    },
    "vo_line": {"type": "string", "description": "one spoken commentary line of 10 to 24 words (a fact or opinion NOT said in the clip), or empty"},
    "vo_position": {"type": "string", "enum": ["hook", "payoff"]},
    "sensitive_topic": {"type": "boolean", "description": "true if the clip is about health, legal, finance or politics"},
    "keep_pauses": {
        "type": "array",
        "items": {"type": "string"},
        "description": "optional list of pause ids (such as p3) from [pause ...] markers to keep as deliberate comedic or dramatic beats",
    },
}
PLAN_REQUIRED = [
    "sendability", "niche_fit", "payoff_complete", "payoff_sentence", "violates_brief", "sponsor_read",
    "context_card", "card_adds_info", "hook_variants", "vo_line", "vo_position", "sensitive_topic",
]

# Asked of the model; an answer without it is still used, only its card is not (CARD7).
PLAN_ASKED = [*PLAN_REQUIRED, "card_proof"]

MUTED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "understandable": {"type": "boolean"},
                    "reason": {"type": "string"},
                    "rewrite": {"type": "string", "description": "better 3 to 8 word hook text if not understandable, else empty"},
                },
                "required": ["index", "understandable", "reason", "rewrite"],
            },
        }
    },
    "required": ["clips"],
}

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"index": {"type": "integer"}, **PLAN_ENTRY_PROPS},
                "required": ["index", *PLAN_ASKED],
            },
        }
    },
    "required": ["clips"],
}

SINGLE_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": dict(PLAN_ENTRY_PROPS),
    "required": list(PLAN_ASKED),
}

CARDS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "context_card": {"type": "string", "description": "6 to 16 words, or empty"},
                    "card_proof": {"type": "string", "description": "3 to 12 words copied exactly from the clip, or empty"},
                },
                "required": ["index", "context_card", "card_proof"],
            },
        }
    },
    "required": ["clips"],
}

# ---------------------------------------------------------------------------
# Prompts

CARD_RULES = (
    "context_card is ONE short sentence (one sentence only, never two), 6 to 16 words, that helps a new viewer: who is talking, which game or show this is, "
    "or what is going on. Use ONLY what the clip sentences themselves say; saying it again in plain words is fine. From "
    "the video title and the brief you may take names (person, game, show, artist) and nothing else: no event, no claim, "
    "no number. Never mention the campaign, clipping, its pay or its brief, and do not repeat the hook text. card_proof is "
    "3 to 12 words copied exactly and in one piece from the clip sentences, the ones that carry the card. If the clip gives "
    "nothing true and helpful for a card, return an empty context_card and card_proof"
)


def cards_prompt(items: list[dict], title: str, brief: str) -> str:
    """items: dicts with index, text (every word of the finished cut) and hooks (the hook texts)."""
    blocks = [f"=== Clip {it['index']} ===\nHook text: {'; '.join(it['hooks']) or '(none)'}\nEvery word of the clip:\n{it['text']}"
              for it in items]
    return (
        "Each short clip below is finished. Write its info card, for a viewer who sees only this clip.\n"
        f"Video title: {title or 'unknown'}\nCampaign brief: {brief or 'none'}\n\n" + "\n\n".join(blocks)
        + f"\n\nRules. {CARD_RULES}. Every part of the card must be true of the words above, not only the part the proof covers. "
        "Return one entry per clip with its index copied exactly."
    )


def numbered(sentences: list[Sentence], pauses: Sequence[Any] | None = None) -> str:
    if not pauses:
        return "\n".join(f"[{s.index}] {s.text}" for s in sentences)
    lines: list[str] = []
    for s in sentences:
        tokens: list[str] = []
        for w in s.words:
            tokens.append(str(w["word"]).strip())
            we = float(w["end"])
            for p in pauses:
                pa = float(p.start if hasattr(p, "start") else p["start"])
                if abs(we - pa) < 1e-6:
                    pid = p.id if hasattr(p, "id") else p["id"]
                    pdur = float(p.dur if hasattr(p, "dur") else p["dur"])
                    tokens.append(f"[pause {pid}: {pdur:.1f}s]")
        lines.append(f"[{s.index}] {' '.join(tokens)}")
    return "\n".join(lines)


def storyline_prompt(moments: list[tuple[int, list[Sentence], str]], target: str, cap_s: float, max_edits: int, title: str, brief: str) -> str:
    """moments: (moment id, sentences, one-line summary)."""
    blocks = []
    for mid, sents, summary in moments:
        span = f"{sents[0].start:.0f}s to {sents[-1].end:.0f}s of the source"
        lines = "\n".join(
            f"[{s.index}] ({s.start:.1f}s to {s.end:.1f}s, {max(0.0, s.end - s.start):.1f}s) {s.text}"
            for s in sents
        )
        blocks.append(f"=== Moment {mid} ({span}) ===\nSummary: {summary}\n{lines}")
    return (
        "You edit short vertical clips from one long video. Below are candidate moments, each with numbered sentences.\n"
        f"Video title: {title or 'unknown'}\nCampaign brief: {brief or 'none'}\n\n"
        + "\n\n".join(blocks)
        + f"\n\nPropose up to {max_edits} STORYLINE edits. Each joins 2 or 3 DIFFERENT moments in an order that tells one "
        "small story (setup then payoff, claim then evidence, question then answer, contrast, or escalation). "
        f"For each moment choose the first and last sentence to keep (a contiguous segment; each segment must be {STORY_SEG_MIN_S:g} to "
        f"{STORY_SEG_MAX_S:.0f} seconds from first_sentence start to last_sentence end, and any segment longer than {STORY_SEG_MAX_S:.0f} seconds is discarded). "
        f"Keep the joined total near {target} seconds and never above {cap_s:.0f}. Use each moment at most once across all edits. "
        "Only propose an edit when the moments really belong together; an empty list is a good answer. "
        "The reason must say what the viewer gains from seeing them in this order, in one plain sentence."
    )


def plan_prompt(items: list[dict], title: str, brief: str, niche: str, want_vo: bool,
                reference_hooks: list[str] | None = None) -> str:
    """items: dicts with index, sentences (numbered, list[Sentence]), before (earlier context text), duration, kind.
    reference_hooks (research, optional): titles of short clips that worked, shown as examples only."""
    examples = ""
    if reference_hooks:
        examples = ("Examples of titles that worked for other short clips of this creator (inspiration only: never copy, "
                    "quote or paraphrase them): " + "; ".join(f'"{h}"' for h in reference_hooks[:3]) + ".\n")
    has_pause_field = any("pauses" in it for it in items)
    blocks = []
    for it in items:
        blocks.append(
            f"=== Clip {it['index']} ({it['kind']}, about {it['duration']:.0f} seconds) ===\n"
            f"Earlier context (spoken before the clip, NOT in the clip):\n{it['before'] or '(none)'}\n\n"
            f"Clip sentences:\n{numbered(it['sentences'], it.get('pauses'))}"
        )
    pause_rule = (
        "keep_pauses lists the ids from [pause ...] markers (such as p3) that are deliberate comedic or dramatic beats "
        "worth keeping; return an empty list when none need keeping. "
        if has_pause_field
        else ""
    )
    return (
        "You are preparing short vertical clips for a clipping campaign. For each clip below answer the schema.\n"
        f"Video title: {title or 'unknown'}\nCampaign brief: {brief or 'none'}\nAccount niche: {niche or 'general'}\n"
        + examples + "\n"
        + "\n\n".join(blocks)
        + "\n\nRules. Score honestly; most clips are mediocre. payoff_sentence is the index of the sentence where the "
        "payoff lands (the punchline, the answer, the reveal), -1 if there is none. "
        + CARD_RULES + " and card_adds_info false. Never use the earlier context for the card. "
        + "hook_variants: write the text that appears on screen at frame 0, 3 to 8 words, one per archetype. "
        "curiosity_gap opens a question the clip answers; bold_claim states the strongest claim; relatable_pain names a "
        "problem the viewer feels; pattern_interrupt is an odd, unexpected statement that stops the scroll; visual_shock "
        "points at the most startling moment ('Watch what he does next'). It must make sense with the sound off, use only "
        "facts from the clip, title or brief, and contain no hashtags or emoji. "
        + (
            "vo_line is ONE spoken commentary line of 10 to 24 words: an opinion, joke or fact from the title, brief or earlier "
            "context that is NOT said in the clip. Never read the speaker's words and never describe what is on screen. "
            "vo_position hook plays it at the start, payoff plays it at the end. "
            if want_vo
            else "Leave vo_line empty and vo_position hook. "
        )
        + pause_rule
        + "sensitive_topic is true when the clip is about health, legal, finance or politics. "
        + "violates_brief is true only if the clip contains something the brief explicitly forbids. "
        "Return one entry per clip with its index copied exactly."
    )


# ---------------------------------------------------------------------------
# Validation helpers


def clean_overlay_text(text: Any) -> str:
    """Single line, no markup, no dashes the house style forbids, no hashtags or links."""
    text = text if isinstance(text, str) else ""  # a list or a number is no text and never drawn (CARD14)
    t = re.sub(r"\s*" + chr(0x2014) + r"\s*", ", ", text).replace(chr(0x2013), "-").replace("\n", " ").strip()
    t = re.sub(r"https?://\S+|#\w+|@\w+", "", t)
    t = re.sub(r"[{}\\]", "", t)
    return re.sub(r"\s+", " ", t).strip(" \"'")


def validate_card(text: Any, clip_text: str, *, proof: Any = "", seen: bool = False, names: str = "",
                  hooks: Sequence[str] = ()) -> tuple[bool, str, str]:
    """(ok, cleaned text, reason). A card must be 3 to 22 words, free of prompt meta-leakage, and say only what the clip
    says or shows (`card_facts`)."""
    t = clean_overlay_text(text)
    if contains_meta_leak(t):
        return False, t, "meta_leak"
    n = len(t.split())
    if n < CARD_MIN_WORDS:
        return False, t, "too_short"
    if n > CARD_MAX_WORDS:
        return False, t, "too_long"
    why = card_facts.refusal(t, clip_text, proof=proof, seen=seen, names=names, hooks=hooks)
    return not why, t, why


def validate_hook_text(text: Any) -> tuple[bool, str]:
    """3 to 8 words, one line, no emoji, markup, or prompt meta-leakage."""
    t = clean_overlay_text(text)
    # one accent encoding and one apostrophe, or the filter below drops them and equal texts differ (CARD11)
    t = unicodedata.normalize("NFC", t).replace("\u2019", "'").replace("\u2018", "'")
    t = re.sub(r"[^\w\s'?!.,$%&:-]", "", t).strip()
    if contains_meta_leak(t):
        return False, t
    n = len(t.split())
    return (HOOK_MIN_WORDS <= n <= HOOK_MAX_WORDS), t


_SENTENCE_END_RE = re.compile(r"""[.!?]["'\u2018\u2019\u201c\u201d)\]}]*$""")


def _echo_words(text: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in str(text or "").split():
        norm = re.sub(r"[^\w]|_", "", raw.casefold())
        if norm:
            out.append((norm, raw))
        elif out and _SENTENCE_END_RE.search(raw):
            out[-1] = (out[-1][0], out[-1][1] + raw)
    return out


def is_mid_sentence_echo(rewrite: Any, opening_lines: str) -> bool:
    """True when `rewrite` echoes the first N words of `opening_lines` and word N does not end a sentence."""
    rw = [w for w, _ in _echo_words(rewrite)]
    op = _echo_words(opening_lines)
    n = len(rw)
    if n == 0 or n > len(op):
        return False
    if rw != [w for w, _ in op[:n]]:
        return False
    return _SENTENCE_END_RE.search(op[n - 1][1]) is None


def vo_overlap(text: str, clip_text: str) -> float:
    """Share of the line's content words that also occur in the clip transcript."""
    vo_tokens = content_tokens(text)
    if not vo_tokens:
        return 1.0
    return len(vo_tokens & content_tokens(clip_text)) / len(vo_tokens)


def validate_vo(text: Any, clip_text: str) -> tuple[bool, str, float, str]:
    """(ok, cleaned line, overlap ratio, reason). Fails on length, on reading the
    speaker's words (overlap 0.4 or more), or on an empty line."""
    t = clean_overlay_text(text)
    n = len(t.split())
    if n < VO_MIN_WORDS:
        return False, t, 0.0, "too_short"
    if n > VO_MAX_WORDS:
        return False, t, 0.0, "too_long"
    ratio = vo_overlap(t, clip_text)
    if ratio >= VO_MAX_OVERLAP:
        return False, t, ratio, "overlaps_transcript"
    return True, t, ratio, ""


def plan_entry_ok(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if not all(k in entry for k in PLAN_REQUIRED):
        return False
    try:
        int(entry.get("index", 0))
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def clamp10(v: Any) -> float:
    try:
        return min(10.0, max(0.0, float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0.0


@dataclass
class StorySegment:
    moment: int
    first_sentence: int
    last_sentence: int
    start: float = 0.0
    end: float = 0.0


@dataclass
class StorylineEdit:
    relation: str
    reason: str
    segments: list[StorySegment] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return sum(s.end - s.start for s in self.segments)


def _as_seg_int(value: Any) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise TypeError("not an int")
    return int(value)


def validate_storyline_edit(
    raw: Any,
    sentences_by_moment: Mapping[int, list[Sentence]],
    cap_s: float,
    end_time,
    used: set[int] | Mapping[int, Any] = (),
    *,
    max_gap_s: float | None = None,
) -> tuple[StorylineEdit | None, dict[str, Any], str]:
    """Validate one planner storyline edit and return `(edit_or_none, record, why)`."""
    if not isinstance(raw, Mapping):
        return None, {"relation": "", "reason": "", "segments": []}, "invalid"
    raw_rel = raw.get("relation")
    rel_str = str(raw_rel) if isinstance(raw_rel, str) else ""
    raw_reason = raw.get("reason")
    reason = clean_overlay_text(raw_reason) if isinstance(raw_reason, str) else ""
    segs_raw = raw.get("segments")
    if not isinstance(segs_raw, list):
        return None, {"relation": rel_str, "reason": reason, "segments": []}, "invalid"
    recorded_segs: list[dict[str, int]] = []
    for sr in segs_raw:
        if not isinstance(sr, Mapping):
            return None, {"relation": rel_str, "reason": reason, "segments": []}, "invalid"
        try:
            m = _as_seg_int(sr["moment"])
            a = _as_seg_int(sr["first_sentence"])
            b = _as_seg_int(sr["last_sentence"])
        except (KeyError, TypeError, ValueError):
            return None, {"relation": rel_str, "reason": reason, "segments": []}, "invalid"
        recorded_segs.append({"moment": m, "first_sentence": a, "last_sentence": b})
    record: dict[str, Any] = {"relation": rel_str, "reason": reason, "segments": recorded_segs}
    if not (2 <= len(recorded_segs) <= 3):
        return None, record, "invalid"
    if any(not sentences_by_moment.get(sr["moment"]) for sr in recorded_segs):
        return None, record, "unusable_moment"
    segs: list[StorySegment] = []
    for sr in recorded_segs:
        m, a, b = sr["moment"], sr["first_sentence"], sr["last_sentence"]
        sents = sentences_by_moment[m]
        if m in used or any(s.moment == m for s in segs) or not (0 <= a <= b < len(sents)):
            return None, record, "invalid"
        seg = StorySegment(m, a, b, sents[a].start, end_time(sents, b))
        seg_dur = seg.end - seg.start
        if seg_dur > STORY_SEG_MAX_S:
            return None, record, "segment_too_long"
        if seg_dur < STORY_SEG_MIN_S:
            return None, record, "invalid"
        segs.append(seg)
    if len(reason.split()) < 3:
        return None, record, "invalid"
    relation = str(raw_rel or "setup_payoff") if isinstance(raw_rel, str) else "setup_payoff"
    record["relation"] = relation
    if max_gap_s is not None:
        gap_limit = max(1.0, min(float(max_gap_s), STORY_CALLBACK_MAX_GAP_S))
    elif relation.strip().lower() == "callback":
        gap_limit = STORY_CALLBACK_MAX_GAP_S
    else:
        gap_limit = STORY_MAX_GAP_S
    for prev_seg, next_seg in zip(segs, segs[1:]):
        gap = max(next_seg.start - prev_seg.end, prev_seg.start - next_seg.end, 0.0)
        if gap > gap_limit:
            return None, record, "segment_gap_too_large"
    edit = StorylineEdit(relation, reason, segs)
    if edit.duration > cap_s:
        return None, record, "invalid"
    return edit, record, ""


def parse_storylines(
    answer: Any,
    sentences_by_moment: dict[int, list[Sentence]],
    cap_s: float,
    max_edits: int,
    end_time,
    *,
    max_gap_s: float | None = None,
) -> list[StorylineEdit]:
    """Validated storyline edits from the LLM answer.

    Kept only when: 2 or 3 segments from distinct, known moments; each moment
    used once across all edits; each range inside its moment and 2.5 to 30 s;
    consecutive segment gap within max_gap_s (default 300 s, or 600 s for
    callback); total at most `cap_s`; a reason of 3 or more words.
    `end_time(sents, idx)` is lengths.end_time_for (so segment ends carry the
    same tail pad as solo clips).
    """
    out: list[StorylineEdit] = []
    used: set[int] = set()
    edits = (answer or {}).get("edits") if isinstance(answer, dict) else None
    if not isinstance(edits, list):
        return out
    for raw in edits:
        if len(out) >= max_edits:
            break
        edit, _, _ = validate_storyline_edit(
            raw, sentences_by_moment, cap_s, end_time, used, max_gap_s=max_gap_s
        )
        if edit is None:
            continue
        used.update(s.moment for s in edit.segments)
        out.append(edit)
    return out


def question_start(words: list[dict]) -> bool:
    """Used by tests and the planner: does the first sentence open with a wh-word."""
    return bool(words) and norm_token(words[0]["word"]) in {"who", "what", "why", "how", "when", "where"}


def select_two_layer(
    ranked: Sequence[Any],
    has_two: Mapping[Any, bool],
    share: float,
    floor_keep: int = 1,
) -> tuple[list, list, bool]:
    """Select units in `ranked` order so at least `share` carry two layers, keeping up to `floor_keep` on fallback."""
    items = list(ranked)
    n = len(items)
    if not n:
        return [], [], False
    kept_idx = list(range(n))
    dropped_idx: list[int] = []
    while kept_idx:
        two_count = sum(1 for k in kept_idx if has_two.get(items[k], False))
        if two_count / len(kept_idx) >= share:
            break
        pos = next((p for p in range(len(kept_idx) - 1, -1, -1) if not has_two.get(items[kept_idx[p]], False)), None)
        if pos is None:
            break
        dropped_idx.append(kept_idx.pop(pos))
    target = min(int(floor_keep), n) if floor_keep > 0 else 0
    floor_used = False
    while len(kept_idx) < target and dropped_idx:
        kept_idx.append(dropped_idx.pop())
        floor_used = True
    if floor_used:
        kept_idx.sort()
    return [items[k] for k in kept_idx], [items[k] for k in dropped_idx], floor_used
