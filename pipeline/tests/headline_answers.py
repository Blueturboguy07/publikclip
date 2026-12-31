"""Shared fake-model answers for HS2 headline writer and checker calls (docs/INVARIANTS.md, HS2).

The engine asks the model for JSON using a prompt, a JSON schema, and optional frame images.
This helper tells every known engine question apart by its schema properties, builds believable
writer and checker answers grounded in the clip's own transcript (or frames), and raises
`UnknownQuestionError` on any unknown or changed schema so schema drift is never silently hidden.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import functools
import hashlib
import re
from typing import Any

ANGLES: tuple[str, ...] = (
    "curiosity_gap",
    "bold_claim",
    "relatable_pain",
    "pattern_interrupt",
    "visual_shock",
)

_WRITER_TOP_KEYS = frozenset((*ANGLES, "quotes"))
_WRITER_ENTRY_KEYS = frozenset(("text", "who", "basis"))

_CHECK_TOP_KEYS = frozenset(("person", "frames", "lines", "about"))
_CHECK_LINE_KEYS = frozenset((
    "index",
    "claim",
    "proof",
    "key",
    "against",
    "misheard",
    "named",
    "named_right",
    "shown_in",
    "wrong_in",
    "never_seen",
    "verdict",
    "clear",
    "complete",
    "odd",
    "pull",
))

_PLAN_ENTRY_KEYS = frozenset((
    "index",
    "sendability",
    "niche_fit",
    "payoff_complete",
    "payoff_sentence",
    "violates_brief",
    "violation_reason",
    "sponsor_read",
    "context_card",
    "card_proof",
    "card_adds_info",
    "hook_variants",
    "vo_line",
    "vo_position",
    "sensitive_topic",
    "keep_pauses",
))

_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?")
_QUESTION_OPEN_RE = re.compile(
    r"^(?:(?:oh|wait|so|but|and|well|okay|ok|like|yo|bro|dude|man|hey|um|uh|or|then|now)\s+)*"
    r"(?:(?:do|does|did|is|are|am|was|were|can|could|will|would|should|shall|has|have|had|may|"
    r"isn't|aren't|wasn't|weren't|don't|doesn't|didn't|can't|couldn't|won't|wouldn't|shouldn't|"
    r"haven't|hasn't)\s+"
    r"(?:i|you|he|she|it|we|they|this|that|there|these|those|the|a|an|my|your|his|her|our|their|"
    r"anyone|anybody|someone|somebody|everyone)\b|"
    r"(?:why|how|what|where|who|when|which)(?:\s+\w+)?\s+"
    r"(?:do|does|did|is|are|am|was|were|can|could|will|would|should|shall|has|have|had)\b|"
    r"how\s+come\b)",
    re.I,
)
_UNSURE_RE = re.compile(
    r"\b(?:maybe|perhaps|probably|possibly|might|supposedly|hopefully|"
    r"(?:i|we)\s+(?:just\s+|really\s+|kind\s+of\s+|always\s+|still\s+)?"
    r"(?:think|guess|bet|assume|suppose|hope|wish|want\s+to|wanna)|"
    r"i\s+would\s+(?:love|like)\s+to|i'd\s+(?:love|like)\s+to|"
    r"i'm\s+(?:guessing|hoping|assuming|not\s+sure)|not\s+sure\s+(?:if|whether))\b",
    re.I,
)
_ACCUSATION_HINT_RE = re.compile(
    r"\b(?:steal\w*|stole|stolen|thief|thieves|theft|rob\w*|scam\w*|cheat\w*|"
    r"lie|lies|lied|lying|liar\w*|abus\w*|fraud\w*|corrupt\w*|criminal\w*|crook\w*|faked|fakes)\b",
    re.I,
)
_DEFAULT_FRAME_BASIS = "what the attached frames show on screen"


class UnknownQuestionError(AssertionError):
    """Raised when the engine asks the stand-in a JSON schema it does not recognize."""


def _schema_props(schema: Any) -> tuple[dict[str, Any], dict[str, Any], set[str], set[str]]:
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        raise UnknownQuestionError(f"LLM schema missing properties dict: {schema!r}")
    props = schema["properties"]
    req = set(schema.get("required") or ())
    clips_items = ((props.get("clips") or {}).get("items") or {})
    item_props = clips_items.get("properties") if isinstance(clips_items, dict) else None
    item_props = item_props if isinstance(item_props, dict) else {}
    item_req = set(clips_items.get("required") or ()) if isinstance(clips_items, dict) else set()
    return props, item_props, req, item_req


def question_kind(schema: Any) -> str:
    """Identify the engine's JSON question by schema; fail loudly on unknown or changed schemas."""
    props, item_props, req, item_req = _schema_props(schema)

    if "quotes" in props and all(a in props for a in ANGLES):
        unknown_top = req - _WRITER_TOP_KEYS
        if unknown_top:
            raise UnknownQuestionError(f"Writer schema has unknown required keys: {sorted(unknown_top)}")
        for angle in ANGLES:
            aprops = (props.get(angle) or {}).get("properties") or {}
            areq = set((props.get(angle) or {}).get("required") or ())
            if not _WRITER_ENTRY_KEYS.issubset(aprops):
                raise UnknownQuestionError(f"Writer angle {angle!r} missing required fields: {sorted(aprops)}")
            if areq - _WRITER_ENTRY_KEYS:
                raise UnknownQuestionError(f"Writer angle {angle!r} has unknown required keys: {sorted(areq - _WRITER_ENTRY_KEYS)}")
        return "writer"

    if "person" in props and "lines" in props:
        unknown_top = req - _CHECK_TOP_KEYS
        if unknown_top:
            raise UnknownQuestionError(f"Checker schema has unknown required keys: {sorted(unknown_top)}")
        line_items = ((props.get("lines") or {}).get("items") or {})
        lprops = line_items.get("properties") or {}
        lreq = set(line_items.get("required") or ())
        if not {"index", "verdict", "proof", "key", "pull"}.issubset(lprops):
            raise UnknownQuestionError(f"Checker line schema missing core keys: {sorted(lprops)}")
        if lreq - _CHECK_LINE_KEYS:
            raise UnknownQuestionError(f"Checker line schema has unknown required keys: {sorted(lreq - _CHECK_LINE_KEYS)}")
        return "check"

    if "sendability" in props:
        if req - _PLAN_ENTRY_KEYS:
            raise UnknownQuestionError(f"Single plan schema has unknown required keys: {sorted(req - _PLAN_ENTRY_KEYS)}")
        return "plan_single"

    if "sendability" in item_props:
        if item_req - _PLAN_ENTRY_KEYS:
            raise UnknownQuestionError(f"Batch plan schema has unknown required keys: {sorted(item_req - _PLAN_ENTRY_KEYS)}")
        return "plan_batch"

    if "context_card" in item_props and "sendability" not in item_props:
        return "cards_reask"

    if "understandable" in item_props and "rewrite" in item_props:
        return "muted"

    if "edits" in props:
        return "storyline"

    raise UnknownQuestionError(
        f"Unknown LLM question schema: top={sorted(props)}, items={sorted(item_props)}"
    )


def is_writer_schema(schema: Any) -> bool:
    try:
        return question_kind(schema) == "writer"
    except UnknownQuestionError:
        return False


def is_check_schema(schema: Any) -> bool:
    try:
        return question_kind(schema) == "check"
    except UnknownQuestionError:
        return False


def plan_expects_headline_objects(schema: Any) -> bool:
    """True when a plan schema asks for `{text, who, basis}` objects inside `hook_variants` (HS1/HS2 frame plan)."""
    props, item_props, _, _ = _schema_props(schema)
    hv = props.get("hook_variants") or item_props.get("hook_variants")
    if not isinstance(hv, dict):
        return False
    hv_props = hv.get("properties") or {}
    sample = next(iter(hv_props.values()), None)
    return isinstance(sample, dict) and sample.get("type") == "object" and "basis" in (sample.get("properties") or {})


def clip_text_from_prompt(prompt: str) -> str:
    """Extract the clip's transcript block from a writer, checker, or plan prompt."""
    if not isinstance(prompt, str):
        return ""
    marker = "=== The clip, every word ==="
    if marker in prompt:
        body = prompt.split(marker, 1)[1]
        for end in ("\n\n=== After the clip", "\n=== After the clip", "\n\nThe transcript", "\n\n=== Lines ==="):
            if end in body:
                body = body.split(end, 1)[0]
                break
        text = body.strip()
        return "" if text in ("(no speech)", "(nothing)") else text
    if "Every word of the clip:" in prompt:
        return prompt.split("Every word of the clip:", 1)[1].strip().split("\n")[0].strip()
    numbered = re.findall(r"^\[\d+\]\s+(.+)$", prompt.split("\n\nRules.")[0], re.M)
    if numbered:
        return "\n".join(re.sub(r"\[pause [^\]]*\]", "", line).strip() for line in numbered if line.strip())
    return ""


def lines_from_check_prompt(prompt: str) -> list[tuple[int, str]]:
    """Parse `[k] headline text` entries from the `=== Lines ===` block of a checker prompt."""
    if not isinstance(prompt, str) or "=== Lines ===" not in prompt:
        return []
    body = prompt.split("=== Lines ===", 1)[1]
    if "\n\nperson:" in body:
        body = body.split("\n\nperson:", 1)[0]
    out: list[tuple[int, str]] = []
    for m in re.finditer(r"^\[(\d+)\]\s*(.+)$", body, re.M):
        out.append((int(m.group(1)), m.group(2).strip()))
    return out


def _prompt_title(prompt: str) -> str:
    m = re.search(r"^Video title:\s*(.+)$", prompt or "", re.M)
    if not m:
        return ""
    title = re.sub(r"\(footage:[^)]*\)", "", m.group(1)).strip()
    return "" if title.lower() == "unknown" else title


def _prompt_must_phrases(prompt: str) -> list[str]:
    m = re.search(r"Every headline must hold each of these phrases, word for word:\s*([^\n]+)", prompt or "")
    if not m:
        return []
    return re.findall(r'"([^"]+)"', m.group(1))


def _prompt_never_phrases(prompt: str) -> list[str]:
    m = re.search(r"No headline may hold any of these phrases:\s*([^\n]+)", prompt or "")
    if not m:
        return []
    return re.findall(r'"([^"]+)"', m.group(1))


def _word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _is_question_or_unsure(sentence: str) -> bool:
    s = sentence.strip()
    if not s:
        return True
    if s.rstrip("\"' )!").endswith("?"):
        return True
    if _QUESTION_OPEN_RE.search(s):
        return True
    return bool(_UNSURE_RE.search(s))


def _split_sentences(clip_text: str) -> list[str]:
    out: list[str] = []
    for line in clip_text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"(?<=[.!?])\s+", line)
        for p in parts:
            p = p.strip()
            if p:
                out.append(p)
    return out


_SCALE_WORDS = frozenset(("hundred", "thousand", "million", "billion", "trillion", "percent"))


def _contiguous_span(sentence: str, min_words: int = 3, max_words: int = 6) -> str:
    """Return a verbatim contiguous token slice from `sentence` containing between `min_words` and `max_words` word tokens.

    Never cuts right before a scale word like "thousand" or "million" so numbers like "ten thousand" stay intact (HS2).
    """
    tokens = sentence.split()
    if not tokens:
        return ""
    word_idx = [i for i, tok in enumerate(tokens) if _WORD_RE.search(tok)]
    if len(word_idx) < min_words:
        return ""
    take = min(len(word_idx), max_words)
    while take < len(word_idx):
        nxt = _WORD_RE.findall(tokens[word_idx[take]])
        if nxt and nxt[0].lower() in _SCALE_WORDS:
            take += 1
        else:
            break
    start, end = word_idx[0], word_idx[take - 1] + 1
    return " ".join(tokens[start:end])


def _best_spans(clip_text: str, never: Sequence[str] = ()) -> tuple[list[tuple[str, bool]], list[str]]:
    """Return (candidate (span, is_asked) pairs, whole-sentence quotes) copied verbatim from `clip_text`."""
    sentences = _split_sentences(clip_text)
    never_low = [n.lower() for n in never if n.strip()]

    def allowed(s: str) -> bool:
        low = s.lower()
        return not any(n in low for n in never_low)

    declarative: list[str] = []
    questions: list[str] = []
    quotes: list[str] = []

    for s in sentences:
        wc = _word_count(s)
        if wc < 3 or not allowed(s):
            continue
        asked = _is_question_or_unsure(s)
        if not asked and not _ACCUSATION_HINT_RE.search(s):
            declarative.append(s)
            if 3 <= wc <= 12:
                quotes.append(s)
        elif not asked:
            declarative.append(s)
        else:
            questions.append(s)

    spans: list[tuple[str, bool]] = []
    for s in declarative:
        sp = _contiguous_span(s, min_words=3, max_words=6)
        if sp:
            spans.append((sp, False))
    if not spans:
        for s in questions:
            sp = _contiguous_span(s, min_words=3, max_words=6)
            if sp:
                spans.append((sp, True))
    if not spans:
        flat = " ".join(clip_text.split())
        sp = _contiguous_span(flat, min_words=3, max_words=6)
        if sp:
            spans.append((sp, _is_question_or_unsure(flat)))
    return spans, quotes[:3]


def _clean_phrase(text: str) -> str:
    """Keep words clean for headline text while staying grounded in the source span."""
    cleaned = re.sub(r"[\"'`{}<>\\]", "", text)
    cleaned = re.sub(r"[?!.,;:]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _trim_words(text: str, max_words: int) -> str:
    out: list[str] = []
    count = 0
    for tok in text.split():
        w = _word_count(tok)
        if count + w > max_words and count >= 3:
            break
        out.append(tok)
        count += w
    return " ".join(out)


def headline_entry(
    text: str,
    *,
    who: str = "",
    basis: str = "",
    clip_text: str = "",
    frames: bool = False,
) -> dict[str, str]:
    """Build one HS2 `{text, who, basis}` headline entry."""
    clean_text = " ".join(str(text).split()).strip()
    if not who:
        words = clean_text.split()
        who = " ".join(words[:2]) if len(words) >= 2 else clean_text
    if not basis:
        if clip_text:
            spans, _ = _best_spans(clip_text)
            basis = spans[0][0] if spans else ""
        if not basis and frames:
            basis = _DEFAULT_FRAME_BASIS
    return {"text": clean_text, "who": who, "basis": basis}


def headline_variants(
    variants: Mapping[str, Any],
    *,
    clip_text: str = "",
    frames: bool = False,
) -> dict[str, dict[str, str]]:
    """Normalize a `{angle: str | dict}` mapping to HS2 `{angle: {text, who, basis}}` entries."""
    out: dict[str, dict[str, str]] = {}
    for angle, val in variants.items():
        if isinstance(val, dict) and {"text", "who", "basis"}.issubset(val):
            out[angle] = {
                "text": str(val["text"]),
                "who": str(val["who"]),
                "basis": str(val["basis"]),
            }
        elif isinstance(val, str) and val.strip():
            out[angle] = headline_entry(val, clip_text=clip_text, frames=frames)
    return out


_DECL_LEADS: tuple[tuple[str, str], ...] = (
    ("The speaker explains", "The speaker"),
    ("The speaker notes", "The speaker"),
    ("The speaker points out", "The speaker"),
    ("The speaker shares", "The speaker"),
    ("The speaker mentions", "The speaker"),
    ("The speaker describes", "The speaker"),
    ("The speaker reports", "The speaker"),
    ("The speaker states", "The speaker"),
    ("The speaker adds", "The speaker"),
    ("The speaker recalls", "The speaker"),
    ("When the speaker explains", "the speaker"),
    ("Why the speaker notes", "the speaker"),
    ("How the speaker explains", "the speaker"),
    ("The moment the speaker shares", "the speaker"),
)
_ASK_LEADS: tuple[tuple[str, str], ...] = (
    ("The speaker asks", "The speaker"),
    ("The speaker wonders", "The speaker"),
    ("Hear the speaker ask", "the speaker"),
    ("Why the speaker asks", "the speaker"),
    ("When the speaker asks", "the speaker"),
    ("The moment the speaker asks", "the speaker"),
)


def answer_writer(
    prompt: str,
    schema: Any,
    images: Any = None,
    *,
    quotes: Sequence[str] | None = None,
    slot: int = 0,
    avoid: set[str] | None = None,
) -> dict[str, Any]:
    """Answer an HS2 headline writer call (`WRITE_SCHEMA`) using the clip's own transcript or frames."""
    kind = question_kind(schema)
    if kind != "writer":
        raise UnknownQuestionError(f"answer_writer called with non-writer schema: {kind}")

    said = clip_text_from_prompt(prompt)
    must = _prompt_must_phrases(prompt)
    never = _prompt_never_phrases(prompt)
    spans, auto_quotes = _best_spans(said, never=never)
    has_frames = bool(images) or "attached frames" in (prompt or "").lower()

    if spans:
        seed = int(hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()[:8], 16) + slot
        span_a, asked_a = spans[seed % len(spans)]
        span_b, asked_b = spans[(seed + 1) % len(spans)]
        phrase_a = _clean_phrase(span_a)
        phrase_b = _clean_phrase(span_b)
        must_suffix = (" " + " ".join(must)) if must else ""
        max_core = max(3, 9 - _word_count(must_suffix))
        core_a = _trim_words(phrase_a, max_core)
        core_b = _trim_words(phrase_b, max_core)

        def _norm_key(t: str) -> str:
            return " ".join(re.findall(r"[a-z0-9]+", t.lower()))

        used = set(avoid) if avoid is not None else set()
        def make_line(angle_pos: int) -> dict[str, str]:
            for step in range(len(spans) * len(_DECL_LEADS) + 1):
                sp_text, sp_asked = spans[(seed + slot + angle_pos + step // len(_DECL_LEADS)) % len(spans)]
                sp_core = _trim_words(_clean_phrase(sp_text), max_core)
                leads = _ASK_LEADS if sp_asked else _DECL_LEADS
                lead, who = leads[(seed + slot * 3 + angle_pos + step) % len(leads)]
                text = _trim_words(f"{lead} {sp_core}{must_suffix}", 12)
                nk = _norm_key(text)
                if nk not in used:
                    used.add(nk)
                    if avoid is not None:
                        avoid.add(nk)
                    used_who = who if (who and who.lower() in text.lower()) else ""
                    return {"text": text, "who": used_who, "basis": sp_text}
            lead, who = (_ASK_LEADS if asked_a else _DECL_LEADS)[(seed + angle_pos) % len(_ASK_LEADS if asked_a else _DECL_LEADS)]
            text = _trim_words(f"{lead} {core_a}{must_suffix}", 12)
            used_who = who if (who and who.lower() in text.lower()) else ""
            return {"text": text, "who": used_who, "basis": span_a}

        result: dict[str, Any] = {
            "curiosity_gap": make_line(0),
            "bold_claim": make_line(1),
            "relatable_pain": make_line(2),
            "pattern_interrupt": make_line(3),
            "visual_shock": make_line(4),
            "quotes": list(quotes) if quotes is not None else auto_quotes,
        }
        return result

    if has_frames:
        title_words = _trim_words(_clean_phrase(_prompt_title(prompt)) or "the clip moment", 4)
        basis = _DEFAULT_FRAME_BASIS
        must_suffix = (" " + " ".join(must)) if must else ""
        return {
            "curiosity_gap": {
                "text": _trim_words(f"How the player handles {title_words}{must_suffix}", 12),
                "who": "the player",
                "basis": basis,
            },
            "bold_claim": {
                "text": _trim_words(f"The player pulls off {title_words}{must_suffix}", 12),
                "who": "The player",
                "basis": basis,
            },
            "relatable_pain": {
                "text": _trim_words(f"When the player faces {title_words}{must_suffix}", 12),
                "who": "the player",
                "basis": basis,
            },
            "pattern_interrupt": {
                "text": _trim_words(f"The player lands {title_words}{must_suffix}", 12),
                "who": "The player",
                "basis": basis,
            },
            "visual_shock": {
                "text": _trim_words(f"Watch the player during {title_words}{must_suffix}", 12),
                "who": "the player",
                "basis": basis,
            },
            "quotes": list(quotes) if quotes is not None else [],
        }

    # Fewer than 3 spoken words and no frames: return empty so HS2 refuses truthfully.
    empty = {"text": "", "who": "", "basis": ""}
    return {**{a: dict(empty) for a in ANGLES}, "quotes": []}


def _proof_for_line(line_text: str, clip_text: str) -> str:
    """Pick the best verbatim >=3-word proof from `clip_text` for `line_text`."""
    if not clip_text:
        return ""
    line_words = {w.lower() for w in _WORD_RE.findall(line_text)}
    sentences = _split_sentences(clip_text)

    best_score = -1
    best_span = ""
    for prefer_declarative in (True, False):
        for s in sentences:
            if prefer_declarative and _is_question_or_unsure(s):
                continue
            sp = _contiguous_span(s, min_words=3, max_words=8)
            if not sp:
                continue
            overlap = len(line_words & {w.lower() for w in _WORD_RE.findall(sp)})
            if overlap > best_score:
                best_score = overlap
                best_span = sp
        if best_span:
            return best_span
    return _contiguous_span(" ".join(clip_text.split()), min_words=3, max_words=8)


def answer_check(
    prompt: str,
    schema: Any,
    images: Any = None,
    *,
    person: str = "",
    pull: float = 8.0,
    verdict: str = "true",
    odd: bool = False,
    about: Sequence[str] = (),
) -> dict[str, Any]:
    """Answer an HS2 headline checker call (`check_schema`) using the clip's transcript or frames."""
    kind = question_kind(schema)
    if kind != "check":
        raise UnknownQuestionError(f"answer_check called with non-check schema: {kind}")

    props = schema["properties"]
    has_frames = "frames" in props
    said = clip_text_from_prompt(prompt)
    lines = lines_from_check_prompt(prompt)

    n_frames = 0
    if has_frames:
        m = re.search(r"The\s+(\d+)\s+attached\s+images", prompt or "")
        n_frames = int(m.group(1)) if m else (len(images) if images else 12)

    checked_lines: list[dict[str, Any]] = []
    for idx, line_text in lines:
        proof_span = _proof_for_line(line_text, said)
        entry: dict[str, Any] = {
            "index": idx,
            "claim": f"The clip shows: {line_text}",
            "proof": [proof_span] if proof_span else [],
            "key": proof_span,
            "against": [],
            "misheard": "",
            "named": "",
            "named_right": True,
            "verdict": verdict,
            "clear": True,
            "complete": True,
            "odd": odd,
            "pull": float(pull),
        }
        if has_frames:
            entry.update({
                "shown_in": [1] if n_frames >= 1 else [],
                "wrong_in": [],
                "never_seen": "",
            })
        checked_lines.append(entry)

    out: dict[str, Any] = {"person": person, "lines": checked_lines}
    if has_frames:
        out["frames"] = [f"frame {k} shows the clip scene" for k in range(1, n_frames + 1)]
    if "about" in props:
        out["about"] = list(about)
    return out


def _upgrade_plan_headlines(answer: Any, prompt: str, schema: Any) -> Any:
    """When a frame-plan schema expects `{text, who, basis}` in `hook_variants`, upgrade bare strings while preserving empty `{}`."""
    if not isinstance(answer, dict) or not plan_expects_headline_objects(schema):
        return answer
    said = clip_text_from_prompt(prompt)
    if "hook_variants" in answer and isinstance(answer["hook_variants"], dict) and answer["hook_variants"]:
        answer = dict(answer)
        answer["hook_variants"] = headline_variants(answer["hook_variants"], clip_text=said, frames=True)
    elif isinstance(answer.get("clips"), list):
        clips = []
        for entry in answer["clips"]:
            if isinstance(entry, dict) and isinstance(entry.get("hook_variants"), dict) and entry["hook_variants"]:
                entry = dict(entry)
                entry["hook_variants"] = headline_variants(entry["hook_variants"], clip_text=said, frames=True)
            clips.append(entry)
        answer = {**answer, "clips": clips}
    return answer


def answers_headlines(
    generate_json: Any = None,
    *,
    pull: float = 8.0,
    person: str = "",
    about: Sequence[str] = (),
):
    """Decorator for a test fake's `generate_json(self, prompt, schema, images=None)`.

    Answers HS2 headline writer and checker calls from the test's own transcript/frames, passes
    known plan/card/muted/storyline calls to the wrapped method, and raises `UnknownQuestionError`
    on any unrecognized or changed schema.
    """

    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(self, prompt, schema, images=None):
            kind = question_kind(schema)
            if kind == "writer":
                slot = getattr(self, "_headline_writer_slot", 0)
                setattr(self, "_headline_writer_slot", slot + 1)
                avoid = getattr(self, "_headline_seen_texts", None)
                if avoid is None:
                    avoid = set()
                    setattr(self, "_headline_seen_texts", avoid)
                return answer_writer(prompt, schema, images=images, slot=slot, avoid=avoid)
            if kind == "check":
                return answer_check(prompt, schema, images=images, person=person, pull=pull, about=about)
            answer = fn(self, prompt, schema, images)
            if kind in ("plan_single", "plan_batch"):
                return _upgrade_plan_headlines(answer, prompt, schema)
            return answer

        return wrapper

    return decorate(generate_json) if generate_json is not None else decorate
