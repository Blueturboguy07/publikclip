"""Complete-thought checks for titles and first caption lines (pure, no I/O).

A line that ends on a dangling word ("... never complete because") or repeats its own end ("... this hard. Tyr
Gameplay") reads as cut off. `tidy_line` trims such a line; it never invents words.
"""

from __future__ import annotations

import re

DANGLING = frozenset(
    "and or but nor because that which who whose when while if so as than the a an to of with for in on at by from "
    "into about is are was were be his her their its my your our".split()
)

# Words that only dangle after a cut: a title shortened from a longer line must not end on them, but an intact line
# ("Nobody thought he would.") keeps its ending.
CUT_DANGLING = frozenset(
    "could would should might must may will can shall then also just very really not has have had does did do am been "
    "being says said".split()
)

# Prepositions/adverbs that cannot cleanly finish a pre-truncated LLM title or hook (e.g. "... ability against an").
TRUNCATED_TAIL_DANGLING = frozenset(
    "against without through throughout during between among toward towards across beneath beside beyond despite "
    "except inside onto per regarding underneath unlike until upon via within".split()
)

_TRUNCATED_VERB_TAIL_RE = re.compile(
    r"(?:\s+(?:and|but|then|while|before|after))?"
    r"\s+(?:immediately|instantly|suddenly|accidentally|quickly)\s+"
    r"(?:regrets?|forgets?|realizes?|discovers?|finds?|gets?|makes?|tries?|compares?|guesses?|loses?|wins?)\s*[.,;:-]*$",
    re.I,
)

_WS = re.compile(r"\s+")
_TOKEN_EDGE = ",;:-'\".!?"  # stripped from a token before the dangling test (sentence marks included)
_LINE_TAIL = " ,;:-"
_SEPARATORS = (". ", "! ", "? ", " | ", " - ")
_MAX_TAIL_WORDS = 6


def _collapse(text: str) -> str:
    return _WS.sub(" ", str(text or "")).strip()


def _has_alnum(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def complete_line(text: str, *, extra: frozenset[str] | set[str] = frozenset()) -> str:
    """Drop trailing dangling words (and the punctuation that followed them), then trailing " ,;:-".
    `extra`: lower-case words treated as dangling too for this call."""
    dangling = DANGLING | frozenset(extra)
    original = _collapse(text)
    tokens = original.split(" ") if original else []
    while tokens:
        core = tokens[-1].lower().strip(_TOKEN_EDGE)
        if _has_alnum(tokens[-1]) and core not in dangling:
            break
        tokens.pop()
    out = " ".join(tokens).rstrip(_LINE_TAIL)
    return out if _has_alnum(out) else original


def _words(text: str) -> list[str]:
    """Lower-cased words of letters and digits only."""
    return "".join(ch if ch.isalnum() else " " for ch in str(text).lower()).split()


def contains_text(haystack: str, needle: str) -> bool:
    """True when the words of `needle` (letters and digits, case-insensitive) occur as a contiguous run of whole words
    in `haystack`; a needle with no word never occurs."""
    h, n = _words(haystack), _words(needle)
    return bool(n) and any(h[i:i + len(n)] == n for i in range(len(h) - len(n) + 1))


def _drop_repeat_once(text: str) -> str:
    best = -1
    sep = ""
    for s in _SEPARATORS:
        i = text.rfind(s)
        if i > best:
            best, sep = i, s
    if best < 0:
        return text
    head, tail = text[:best], text[best + len(sep):]
    words = tail.split()
    if not 1 <= len(words) <= _MAX_TAIL_WORDS or not _has_alnum(tail) or not _has_alnum(head) or not contains_text(head, tail):
        return text
    mark = sep[0] if sep in (". ", "! ", "? ") else ""
    return (head + mark).rstrip()


def drop_repeat(text: str) -> str:
    """Cut a short tail (1 to 6 words after the last ". ", "! ", "? ", " | " or " - ") that the head already says."""
    cur = _collapse(text)
    while True:
        nxt = _drop_repeat_once(cur)
        if nxt == cur:
            return cur
        cur = nxt


_SENTENCE_ENDS = (". ", "! ", "? ")
_CLAUSE_BOUNDS = (", ", "; ", " - ", ": ")


def clause_cut(text: str, limit: int = 69, min_words: int = 4) -> str:
    """Cut `text` (already collapsed) to at most `limit` characters, preferably at a sentence end, else at a clause
    boundary, else at a word boundary. A cut must leave at least `min_words` words. Always a prefix of `text`;
    the identity when the text already fits."""
    if len(text) <= limit:
        return text
    cut = text[: limit + 1]
    prefix = cut[: cut.rfind(" ")] if " " in cut else text[:limit]
    prefix = prefix.rstrip()
    ends = [i + 1 for s in _SENTENCE_ENDS if (i := prefix.rfind(s)) >= 0]
    if prefix and prefix[-1] in ".!?":
        ends.append(len(prefix))
    if ends:
        kept = prefix[: max(ends)]
        if len(kept.split()) >= min_words:
            return kept
    bounds = [i for s in _CLAUSE_BOUNDS if (i := prefix.rfind(s)) >= 0]
    if bounds:
        kept = prefix[: max(bounds)].rstrip()
        if len(kept.split()) >= min_words:
            return kept
    return prefix.strip(" ,.;:-") or text[:limit]


def tidy_line(text: str, *, extra: frozenset[str] | set[str] = frozenset()) -> str:
    """The fixed point of drop_repeat then complete_line (each pass returns a prefix, so it terminates)."""
    cur = _collapse(text)
    while True:
        nxt = complete_line(drop_repeat(cur), extra=extra)
        if nxt == cur:
            return cur
        cur = nxt


_ACRONYMS = frozenset({
    "AI", "API", "AWS", "CEO", "CFO", "CTO", "GPU", "IOS", "LLM", "LLMS",
    "NBA", "NFL", "PR", "ROI", "SAAS", "SDK", "UFC", "UI", "UK", "US", "USA", "UX", "VC", "YC",
})

def strip_truncated_tail(text: str) -> str:
    """Trim obviously mid-sentence truncated trailing clauses (e.g. '... and immediately regrets') without inventing words."""
    cur = _collapse(text)
    if not cur or not _TRUNCATED_VERB_TAIL_RE.search(cur):
        return cur
    stripped = _TRUNCATED_VERB_TAIL_RE.sub("", cur).rstrip(" ,;:-").strip()
    if stripped and _has_alnum(stripped) and len(stripped.split()) >= 2:
        return stripped
    return cur


_THIRD_PERSON_ASK_RE = re.compile(
    r"^\s*(?:in this (?:clip|video|segment|moment),?\s+)?"
    r"(?:(?:(?:one|a|an|the|another|two|these|those)\s+)?"
    r"(?:speaker|host|co-?host|guest|interviewer|interviewee|panelist|presenter|narrator|commentator|"
    r"creator|founder|streamer|player|group|gamer|crew|squad|friend|panel|cast|man|woman|guy|person)s?"
    r"|they)\s+"
    r"(?:asks?|questions?|wonders?)\s+(?P<conj>whether|if|why|how|what|when|where|who)\s+(?P<rest>.+)$",
    re.I,
)

_CLINICAL_VERBS = (
    r"explains?|argues?|lays?\s+out|breaks?\s+down|describes?|discuss(?:es)?|shares?|reveals?|points?\s+out|"
    r"notes?|talks?\s+about|claims?|states?|says?|warns?|outlines?|highlights?|debates?|announces?|"
    r"push(?:es)?\s+back(?:\s+(?:against|on))?|challenges?|responds?(?:\s+to)?|reacts?(?:\s+to)?|"
    r"admits?|predicts?|calls?\s+out|confronts?|exposes?|"
    r"demonstrates?|blurts?\s+out|piles?\s+on(?:\s+to)?|jokes?(?:\s+about)?|checks?|roasts?|"
    r"tries?(?:\s+to)?|plays?|shows?(?:\s+off)?|gets?|makes?|finds?|wins?|loses?|builds?|discovers?|"
    r"compares?|guesses?|celebrates?|rages?(?:\s+(?:at|over|about))?|screams?(?:\s+(?:at|about))?|"
    r"laughs?(?:\s+(?:at|about))?|"
    r"sets?\s+up|recaps?|(?:continues?|keeps?|starts?)\s+(?:to\s+)?(?:describ(?:e|ing)|explain(?:ing)?|talk(?:ing)?\s+about|call(?:ing)?)"
)

_THIRD_PERSON_LEAD_RE = re.compile(
    r"^\s*(?:in this (?:clip|video|segment|moment),?\s+)?"
    r"(?:"
    r"(?:(?:one|a|an|the|another|two|these|those)\s+)?"
    r"(?:speakers?|guests?|interviewers?|interviewees?|panelists?|presenters?|narrators?|commentators?|"
    r"(?:sports?\s?|game\s+)?(?:announcers?|casters?|broadcasters?)|"
    r"streamers?|players?|groups?|gamers?|creators?|crews?|squads?|friends|panels?|casts?|"
    r"men|women|guys|persons?|people|they)\s+"
    r"(?P<verb1>" + _CLINICAL_VERBS + r")"
    r"|(?:one|a|an|the|another|two)\s+(?:man|woman|guy|person|founder|clip|video)\s+"
    r"(?P<verb2>" + _CLINICAL_VERBS + r")"
    r"|(?:one|a|an|the|this)\s+(?:(?:podcast|radio|show|talk[ -]show)\s+)?(?:host|co-?host|podcaster|interviewer|guest|speaker|comedian)\s+"
    r"(?P<verb4>asks?\s+about|reacts?\s+to|talks?\s+about|recalls?|tells?\s+(?:the|a)\s+story\s+(?:of|about))"
    r"|(?:one|a|an|the)\s+(?:host|co-?host)s?\s+"
    r"(?P<verb3>lays?\s+out|explains?\s+that|argues?(?:\s+that)?|"
    r"claims?(?:\s+that)?|states?(?:\s+that)?|warns?(?:\s+(?:that|about|against))?|announces?(?:\s+that)?|"
    r"reveals?(?:\s+that)?|shares?(?:\s+that)?|points?\s+out(?:\s+that)?|breaks?\s+down|"
    r"push(?:es)?\s+back(?:\s+(?:against|on))?|challenges?|admits?(?:\s+that)?|predicts?(?:\s+that)?|"
    r"demonstrates?|blurts?\s+out|piles?\s+on(?:\s+to)?|jokes?(?:\s+about)?|roasts?|reacts?(?:\s+to)?)"
    r")"
    r"(?:\s+that\b)?\s+(?P<rest>.+)$",
    re.I,
)

# Imperative base verbs that can lead a punchy active hook when followed by a coordinated verb phrase
# (e.g. "Players check the scoreboard and try to guess..." -> "Check the scoreboard and try to guess...").
_COORDINATED_IMPERATIVE_VERBS = frozenset(
    "check roast try play show get make find win lose build discover compare guess celebrate".split()
)
_COORDINATED_VERB_CLAUSE_RE = re.compile(
    r"\band\s+(?:try|tries|guess|compare|roast|check|play|build|find|make|get|win|lose|celebrate|rage|scream|laugh|react|debate|argue)\b",
    re.I,
)

_META_PREFIX_RE = re.compile(
    r"^\s*(?:according to the (?:video title|transcript|provided brief),?\s*|"
    r"from the source (?:show|footage|video) for this campaign[:,]?\s*|"
    r"this (?:clip|video) is intended for [^.?!]+[.?!]\s*)",
    re.I,
)

_AUX_QUESTION_RE = re.compile(
    r"""^(?P<subj>(?:[A-Za-z0-9'"$-]+\s+){0,5}[A-Za-z0-9'"$-]+)\s+"""
    r"(?P<aux>is|are|was|were|will|would|can|could|should|has|have|had|does|do|did)\s+(?P<tail>.+)$",
    re.I,
)

_MUSIC_OVERLAY_NOISE_RE = re.compile(
    r"\b(?:wait until the bass hits|part of the song|everyone replays|turn (?:your |up the )?volume|"
    r"did not have to go this hard|on replay)\b",
    re.I,
)


def is_third_person_summary(text: str) -> bool:
    """True when `text` starts with robotic observer/meta-prompt narration ('One speaker asks...', 'A host lays out...')."""
    s = _collapse(text)
    if not s:
        return False
    return bool(_META_PREFIX_RE.match(s) or _THIRD_PERSON_ASK_RE.match(s) or _THIRD_PERSON_LEAD_RE.match(s))


def _smart_sentence_case(text: str) -> str:
    s = _collapse(text)
    if not s:
        return ""
    if s.isupper():
        words = []
        for idx, tok in enumerate(s.split(" ")):
            bare = tok.strip(_TOKEN_EDGE)
            if bare in _ACRONYMS:
                words.append(tok)
            elif idx == 0:
                words.append(tok.lower().capitalize())
            else:
                words.append(tok.lower())
        return " ".join(words)
    return s[0].upper() + s[1:]


def _usable_overlay_hook(overlay: str) -> str:
    s = _collapse(overlay)
    if not s or _MUSIC_OVERLAY_NOISE_RE.search(s) or is_third_person_summary(s):
        return ""
    words = [w for w in s.split(" ") if _has_alnum(w)]
    if len(words) < 3:
        return ""
    cased = _smart_sentence_case(s)
    tidied = tidy_line(cased)
    if len(tidied.split()) < len(cased.rstrip(" ,;:-").split()):
        return ""
    return tidied


def rewrite_third_person_summary(text: str, overlay: str = "") -> str:
    """Strip/rewrite robotic third-person summary prefixes, preferring a clean punchy `overlay` when present."""
    s = _collapse(text)
    if not s or not is_third_person_summary(s):
        return s

    ov = _usable_overlay_hook(overlay)
    if ov:
        return ov

    s = _META_PREFIX_RE.sub("", s).strip()
    m_ask = _THIRD_PERSON_ASK_RE.match(s)
    if m_ask:
        conj = m_ask.group("conj").lower()
        rest = tidy_line(m_ask.group("rest").rstrip(".?! "))
        if conj in ("whether", "if"):
            rest_clean = re.sub(r"\s+or\s+not$", "", rest, flags=re.I).strip()
            m_aux = _AUX_QUESTION_RE.match(rest_clean)
            if m_aux:
                aux = m_aux.group("aux")
                subj = m_aux.group("subj")
                if subj.isupper():
                    subj_fmt = subj
                elif subj[0].isupper() and not subj.lower().startswith((
                    "the ", "a ", "an ", "most ", "every ", "all ", "many ", "some ",
                    "your ", "our ", "their ", "this ", "that ", "these ", "those ",
                )):
                    subj_fmt = subj
                else:
                    subj_fmt = subj[0].lower() + subj[1:]
                q = f"{aux.capitalize()} {subj_fmt} {m_aux.group('tail')}".rstrip(".?! ") + "?"
                return tidy_line(q)
            base = (rest_clean[0].upper() + rest_clean[1:]) if rest_clean else s
            return tidy_line(base.rstrip(".?! ") + "?")
        q = f"{conj.capitalize()} {rest}".rstrip(".?! ") + "?"
        return tidy_line(q)

    m_lead = _THIRD_PERSON_LEAD_RE.match(s)
    if m_lead:
        verb = (m_lead.group("verb1") or m_lead.group("verb2") or m_lead.group("verb3") or m_lead.group("verb4") or "").strip().lower()
        rest = m_lead.group("rest").strip()
        # Strip leading filler like "the idea that ..." / "claims that ..." when rewriting push-back leads
        rest_inner = re.sub(r"^(?:the\s+(?:idea|claim|myth|narrative|notion)\s+that)\s+", "", rest, flags=re.I).strip()
        if rest_inner and len(rest_inner.split()) >= 3:
            rest = rest_inner
        # Preserve an imperative base verb when stripping it would strand a coordinated verb clause
        # (e.g. "Players check the scoreboard and try to guess..." -> "Check the scoreboard and try to guess...").
        if verb in _COORDINATED_IMPERATIVE_VERBS and _COORDINATED_VERB_CLAUSE_RE.search(rest):
            rest = f"{verb} {rest}"
        if rest:
            direct = rest[0].upper() + rest[1:]
            cleaned = tidy_line(strip_truncated_tail(direct), extra=TRUNCATED_TAIL_DANGLING)
            if _has_alnum(cleaned) and len(cleaned.split()) >= 2:
                return cleaned
    return tidy_line(strip_truncated_tail(s), extra=TRUNCATED_TAIL_DANGLING)


# The scoring summary is written for the bot: it may judge the cut itself or watch the people from outside.
_CUT_WORDS = r"(?:clip|segment|video|excerpt|snippet|recording|transcript|audio|footage)"
_CUT_COMPLAINT_RE = re.compile(
    rf"\b{_CUT_WORDS}\s+(?:\w+\s+){{0,2}}?(?:cuts?\s+(?:off|out|short)|breaks?\s+off|(?:ends?|stops?|starts?|begins?)\s+"
    r"(?:abruptly|too\s+(?:early|soon)|mid[\s-]?\w+|in\s+the\s+middle\s+of)|(?:ends?|stops?)\s+(?:early|before\s+(?:the|he|she|they|we|it|any|an?|his|her|their|you(?!\s+know))))\b"
    r"|\b(?:cuts|cutting)\s+(?:off|out)\s+(?:abruptly|mid[\s-]?(?:sentence|word|thought|answer|question))\b"
    rf"|\b(?:according\s+to|quot(?:es?|ing)|as\s+stated\s+in)\s+the\s+{_CUT_WORDS}\b"
    r"|\bthe\s+transcript\s+(?:reads?|shows?|says?|states?|contains?|quotes?|does|is|has|only)\b",
    re.I,
)
_ABOUT_CUT_RE = re.compile(rf"\b(?:the|this)\s+{_CUT_WORDS}\b", re.I)
_WATCHED_RE = re.compile(
    r"^\s*(?:an?|two|three|several)\s+(?:[\w'\u2019-]+\s+){1,5}?"
    r"(?:asks?|explains?|describes?|discuss(?:es)?|talks?\s+about|tells?|recounts?|recalls?|argues?|claims?|says?|shares?|"
    r"reveals?|reacts?\s+to|responds?\s+to|admits?|debates?|jokes?\s+about|warns?|advises?|answers?)\s+\S",
    re.I,
)


def complains_about_cut(text: str) -> bool:
    """True when `text` says that the clip itself is cut off, or quotes its transcript (rule SC2)."""
    return bool(_CUT_COMPLAINT_RE.search(_collapse(text)))


def is_outside_view(text: str) -> bool:
    """True when `text` reports on the clip or watches the people in it, instead of speaking to a viewer."""
    s = _collapse(text)
    return bool(s) and bool(
        is_third_person_summary(s) or _CUT_COMPLAINT_RE.search(s) or _ABOUT_CUT_RE.search(s) or _WATCHED_RE.match(s))


def viewer_line(text: str, overlay: str = "") -> str:
    """`text` as a line for viewers: the clip's own hook when `text` is an outside view, else `text` without the
    part that complains about the cut. "" when nothing is left."""
    s = _collapse(text)
    if not is_outside_view(s):
        return s
    own = _usable_overlay_hook(overlay)
    if own:
        return own
    if _CUT_COMPLAINT_RE.search(s):
        kept = []
        for sentence in re.split(r"(?<=[.!?])\s+", s):
            if _CUT_COMPLAINT_RE.search(sentence):
                parts = re.split(r"\s*(?:[,;]\s*|\b)(?:before|but|until|when|and|as|while|though|although)\b", sentence, flags=re.I)
                keep = parts[0].rstrip(" ,;:-")
                if len(parts) < 2 or len(keep.split()) < 4 or _CUT_COMPLAINT_RE.search(keep):
                    continue
                sentence = tidy_line(strip_truncated_tail(keep), extra=TRUNCATED_TAIL_DANGLING)
            if sentence:
                kept.append(sentence)
        s = " ".join(kept)
    return rewrite_third_person_summary(s) if s else ""


def is_truncated_summary(text: str) -> bool:
    """True when a third-person observer summary was already cut off mid-thought."""
    if not is_third_person_summary(text):
        return False
    s = _collapse(text).strip(" \"'\u201c\u201d\u2018\u2019")
    if not s or s.endswith(("\u2026", "...")):
        return True
    naked = s.rstrip(".!?")
    return tidy_line(strip_truncated_tail(naked), extra=TRUNCATED_TAIL_DANGLING) != naked


def whole_title(text: str, limit: int) -> str:
    """Use an intact short line or a complete sentence ending inside the limit."""
    if is_third_person_summary(text):
        return ""
    text = _collapse(text)
    for end in [len(text), *(m.end() for m in re.finditer(r'[.!?](?:["”’])?(?=\s|$)', text))]:
        line = text[:end].strip()
        naked = line.strip(" \"'“”‘’")
        if not naked or len(line) > limit or not _has_alnum(naked) or naked.endswith(("\u2026", "...")):
            continue
        if tidy_line(naked, extra=TRUNCATED_TAIL_DANGLING) != naked:
            continue
        return line
    return ""
