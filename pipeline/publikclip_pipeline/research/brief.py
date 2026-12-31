"""Research brief contract validation (research/1), topic/context scrubbing (SR7),
safe advisory prompt/scoring helpers (SR6), and per-clip reference basis (SR5).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

RESEARCH_SCHEMA = "research/1"
DEFAULT_PLATFORMS: tuple[str, ...] = ("instagram", "tiktok")
DEFAULT_MAX_MICROS = 250_000
TOPIC_MIN_LEN = 3
TOPIC_MAX_LEN = 200
CONTEXT_MAX_LEN = 4000
LENGTH_MIN_BOUND = 5.0
LENGTH_MAX_BOUND = 120.0

# --- SR7 sanitization patterns (no file paths, emails, account names/handles, or keys) ---

_URL_RE = re.compile(r"(?:https?|file|ftp|s3)://\S+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"""(?:[A-Za-z]:\\|\\\\[A-Za-z0-9_.-]+\\)[^\s"'<>|]+""")
_WIN_SLASH_PATH_RE = re.compile(r"""\b[A-Za-z]:/[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(
    r"""(?:(?<=^)|(?<=[\s(\[{'":=,]))(?:~|\.{1,2})?/(?:Users|home|var|tmp|etc|opt|Volumes|private|Applications|Library|mnt|srv|root|System)[^\s"'<>|]*""",
    re.IGNORECASE,
)
_GENERIC_PATH_RE = re.compile(
    r"""(?:(?<=^)|(?<=[\s(\[{'":=,]))(?:/[A-Za-z0-9_.-]+){2,}(?:\.[A-Za-z0-9]{1,8})?"""
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HANDLE_RE = re.compile(r"""(?:(?<=^)|(?<=[\s(\[{'":=,]))@[A-Za-z0-9_.-]{2,40}\b""")
_SECRET_RE = re.compile(
    r"\b(?:"
    r"pk_[A-Za-z0-9_-]{8,}"
    r"|sk_[A-Za-z0-9_-]{8,}"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|AIza[0-9A-Za-z_-]{8,}"
    r"|gh[pousr]_[0-9A-Za-z]{16,}"
    r"|xox[baprs]-[0-9A-Za-z-]{12,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|Bearer\s+[A-Za-z0-9._~+/-]{16,}"
    r")\b"
)
_LONG_TOKEN_RE = re.compile(r"\b(?=[A-Za-z0-9_-]{32,}\b)(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9_-]{32,}\b")
_FILENAME_EXT_RE = re.compile(
    r"\b[A-Za-z0-9_.-]+\.(?:mp4|mov|mkv|webm|avi|m4v|wav|mp3|m4a|flac|json|jsonl|env|pem|key|sqlite|db|log|txt|csv)\b",
    re.IGNORECASE,
)
_GENERIC_TITLE_RE = re.compile(
    r"^(?:clip|video|recording|screen\s*recording|untitled|img|vid|mov|dsc|pxl|export|render|final|draft)[\s_0-9-]*$",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]{1,200}>")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")

_STOP_WORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "your", "you", "are", "was", "were",
    "have", "has", "had", "not", "but", "what", "when", "where", "who", "why", "how", "about",
    "into", "over", "after", "before", "just", "like", "they", "them", "their", "there", "here",
    "very", "more", "most", "some", "such", "only", "also", "then", "than", "can", "will", "would",
    "could", "should", "one", "two", "three", "out", "all", "our", "its", "been", "being", "use",
    "using", "make", "made", "video", "videos", "clip", "clips", "short", "shorts", "reel", "reels",
})

_STYLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "question": ("question", "ask", "why ", "how ", "what ", "did you", "ever wonder", "?"),
    "bold_claim": ("bold", "claim", "contrarian", "unpopular", "truth", "wrong", "never", "always", "secret", "stop "),
    "number_or_specific": ("number", "stat", "percent", "%", "million", "thousand", "dollar", "$", "specific", "3 ", "5 "),
    "conflict_or_stakes": ("conflict", "debate", "versus", "vs", "mistake", "risk", "cost", "lose", "failed", "argument", "stakes"),
    "reveal": ("reveal", "story", "turns out", "behind", "twist", "confess", "admit", "payoff", "curiosity"),
    "outburst": ("laugh", "reaction", "shock", "energy", "scream", "burst", "emotion", "wild"),
}

_STYLE_TO_ARCHETYPE: dict[str, str] = {
    "question": "question",
    "bold_claim": "bold_claim",
    "number_or_specific": "number_lead",
    "conflict_or_stakes": "debate",
    "reveal": "story_open",
    "outburst": "reaction",
}


def _clean_brief_text(value: Any, max_len: int = 1200) -> str:
    """Strip HTML tags and control characters from untrusted brief strings (SR6)."""
    text = str(value or "")
    text = _HTML_TAG_RE.sub(" ", text)
    text = _CONTROL_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip()
    return text


def is_safe_https_url(url: Any) -> bool:
    """SR6: only https links with a real hostname are allowed for reference URLs."""
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw or any(ch.isspace() for ch in raw) or _CONTROL_RE.search(raw):
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and bool(parsed.netloc) and "." in parsed.netloc


def _iter_local_accounts_yaml() -> list[dict[str, Any]]:
    """Read local account entries from AUTOCLIP_HOME/accounts.yaml when configured (SR7)."""
    home = os.environ.get("AUTOCLIP_HOME", "").strip()
    if not home:
        return []
    path = Path(home) / "accounts.yaml"
    if not path.is_file():
        return []
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(data, dict):
        return []
    raw_accounts = data.get("accounts")
    if isinstance(raw_accounts, list):
        return [a for a in raw_accounts if isinstance(a, dict)]
    if isinstance(raw_accounts, dict):
        out: list[dict[str, Any]] = []
        for k, v in raw_accounts.items():
            if isinstance(v, dict):
                entry = dict(v)
                entry.setdefault("id", k)
                out.append(entry)
        return out
    return []


def collect_own_handles(autoclip_opts: dict[str, Any] | None = None, cred: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Gather handles and display names of local accounts so SR7 scrubs them before sending anything out."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        s = str(val or "").strip().lstrip("@")
        if len(s) >= 2 and s.lower() not in seen:
            seen.add(s.lower())
            found.append(s)

    def _add_account(acc: dict[str, Any], *, include_account_id: bool = False) -> None:
        _add(acc.get("handle"))
        if include_account_id:
            _add(acc.get("account_id"))
        _add(acc.get("name"))
        _add(acc.get("display_name"))
        _add(acc.get("displayName"))
        _add(acc.get("username"))

    if isinstance(autoclip_opts, dict):
        for acc in autoclip_opts.get("target_accounts") or []:
            if isinstance(acc, dict):
                _add_account(acc, include_account_id=True)
        _add(autoclip_opts.get("account_handle"))
        _add(autoclip_opts.get("account_name"))
        _add(autoclip_opts.get("display_name"))
    if isinstance(cred, dict):
        _add(cred.get("email"))
        _add(cred.get("account"))
        _add(cred.get("handle"))
        _add(cred.get("name"))
        _add(cred.get("display_name"))
        _add(cred.get("username"))
        _add(cred.get("user"))
    for acc in _iter_local_accounts_yaml():
        _add_account(acc)
    return tuple(found)


def sanitize_public_text(text: Any, *, own_handles: Iterable[str] = ()) -> str:
    """Remove file paths, emails, account handles/display names, URLs, and keys (SR7)."""
    s = str(text or "")
    if not s:
        return ""
    s = _CONTROL_RE.sub(" ", s)
    s = _URL_RE.sub(" ", s)
    s = _EMAIL_RE.sub(" ", s)
    s = _SECRET_RE.sub(" ", s)
    s = _WIN_PATH_RE.sub(" ", s)
    s = _WIN_SLASH_PATH_RE.sub(" ", s)
    s = _UNIX_PATH_RE.sub(" ", s)
    s = _GENERIC_PATH_RE.sub(" ", s)
    s = _HANDLE_RE.sub(" ", s)
    s = _FILENAME_EXT_RE.sub(" ", s)
    s = _LONG_TOKEN_RE.sub(" ", s)

    cleaned_names: list[str] = []
    for raw_handle in own_handles:
        h = " ".join(str(raw_handle or "").strip().lstrip("@").split())
        if len(h) >= 2:
            cleaned_names.append(h)
    cleaned_names.sort(key=len, reverse=True)

    for h in cleaned_names:
        body = r"\s+".join(re.escape(part) for part in h.split(" "))
        pat = re.compile(rf"(?<![A-Za-z0-9_])@?{body}(?![A-Za-z0-9_])", re.IGNORECASE)
        s = pat.sub(" ", s)

    s = re.sub(r"\s+", " ", s).strip(" -_,;:|")
    return s


def _truncate_words(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    sp = cut.rfind(" ")
    if sp > max_len * 0.6:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-")


def _transcript_excerpt(segments: list[dict] | None, max_chars: int = CONTEXT_MAX_LEN) -> str:
    if not segments:
        return ""
    parts: list[str] = []
    total = 0
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        txt = str(seg.get("text") or "").strip()
        if not txt and isinstance(seg.get("words"), list):
            txt = " ".join(str(w.get("word") or "").strip() for w in seg["words"] if isinstance(w, dict)).strip()
        if not txt:
            continue
        parts.append(txt)
        total += len(txt) + 1
        if total >= max_chars + 400:
            break
    return " ".join(parts)


def _topic_from_transcript(clean_context: str) -> str:
    if not clean_context:
        return ""
    # First 1-2 short sentences, capped well inside TOPIC_MAX_LEN.
    sents = re.split(r"(?<=[.!?])\s+", clean_context)
    chosen = " ".join(sents[:2]).strip()
    return _truncate_words(chosen, 120)


def build_request_payload(
    title: str | None,
    segments: list[dict] | None,
    *,
    own_handles: Iterable[str] = (),
    platforms: Iterable[str] = DEFAULT_PLATFORMS,
    max_micros: int = DEFAULT_MAX_MICROS,
    business_context: str = "",
) -> dict[str, Any]:
    """Build the sanitized POST /api/v1/research request body (SR7)."""
    handles = tuple(own_handles)
    raw_title = str(title or "").strip()
    clean_title = sanitize_public_text(raw_title, own_handles=handles)
    if _GENERIC_TITLE_RE.match(clean_title):
        clean_title = ""

    raw_excerpt = _transcript_excerpt(segments, max_chars=CONTEXT_MAX_LEN)
    clean_context = sanitize_public_text(raw_excerpt, own_handles=handles)
    clean_context = _truncate_words(clean_context, CONTEXT_MAX_LEN)

    topic_snippet = _topic_from_transcript(clean_context)
    if clean_title and len(clean_title) >= TOPIC_MIN_LEN:
        if len(clean_title) < 8 and topic_snippet:
            topic = _truncate_words(f"{clean_title}: {topic_snippet}", TOPIC_MAX_LEN)
        else:
            topic = _truncate_words(clean_title, TOPIC_MAX_LEN)
    elif topic_snippet and len(topic_snippet) >= TOPIC_MIN_LEN:
        topic = _truncate_words(topic_snippet, TOPIC_MAX_LEN)
    else:
        topic = "short form video"

    clean_biz = sanitize_public_text(business_context, own_handles=handles) if business_context else ""
    if clean_biz:
        if topic == "short form video":
            biz_topic = _truncate_words(clean_biz, 120)
            if len(biz_topic) >= TOPIC_MIN_LEN:
                topic = biz_topic
        combined_ctx = f"Business context: {clean_biz}\n\n{clean_context}" if clean_context else f"Business context: {clean_biz}"
        clean_context = _truncate_words(combined_ctx, CONTEXT_MAX_LEN)

    # Final pass guarantees SR7 on both outgoing fields.
    topic = _truncate_words(sanitize_public_text(topic, own_handles=handles), TOPIC_MAX_LEN)
    if len(topic) < TOPIC_MIN_LEN:
        topic = "short form video"
    clean_context = _truncate_words(sanitize_public_text(clean_context, own_handles=handles), CONTEXT_MAX_LEN)

    plats = [str(p).strip().lower() for p in platforms if str(p).strip().lower() in ("instagram", "tiktok")]
    if not plats:
        plats = list(DEFAULT_PLATFORMS)
    cap_micros = max(1, min(DEFAULT_MAX_MICROS, int(max_micros)))

    payload: dict[str, Any] = {
        "topic": topic,
        "platforms": plats,
        "max_micros": cap_micros,
    }
    if clean_context:
        payload["context"] = clean_context
    return payload


# --- research/1 brief validation (matches lib/publik-api/research/types.ts + SR6) ---

def _opt_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return int(val)
    return None


def _opt_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    return None


def _filter_refs(raw: Any, valid_ids: set[str]) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for rid in raw:
        if isinstance(rid, str) and rid in valid_ids and rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


def validate_brief(brief: Any) -> dict[str, Any] | None:
    """Validate and sanitize a research/1 brief against types.ts and SR6.

    Returns a normalized dict or None if the brief is missing required structure
    or has no valid https references.
    """
    if not isinstance(brief, dict):
        return None
    if brief.get("schema") != RESEARCH_SCHEMA:
        return None

    raw_refs = brief.get("references")
    if not isinstance(raw_refs, list) or len(raw_refs) == 0:
        return None

    references: list[dict[str, Any]] = []
    valid_ids: set[str] = set()
    for item in raw_refs:
        if not isinstance(item, dict):
            continue
        rid = _clean_brief_text(item.get("id"), max_len=64)
        url = str(item.get("url") or "").strip()
        if not rid or not is_safe_https_url(url) or rid in valid_ids:
            continue
        valid_ids.add(rid)
        platform = str(item.get("platform") or "").strip().lower()
        if platform not in ("instagram", "tiktok"):
            platform = "instagram" if "instagram" in url.lower() else ("tiktok" if "tiktok" in url.lower() else "other")
        author_raw = item.get("author")
        author = _clean_brief_text(author_raw, max_len=120) if isinstance(author_raw, str) and author_raw.strip() else None
        pub_raw = item.get("published_at")
        published_at = _clean_brief_text(pub_raw, max_len=64) if isinstance(pub_raw, str) and pub_raw.strip() else None
        references.append(
            {
                "id": rid,
                "platform": platform,
                "url": url,
                "author": author,
                "caption": _clean_brief_text(item.get("caption"), max_len=600),
                "views": _opt_int(item.get("views")),
                "likes": _opt_int(item.get("likes")),
                "duration_seconds": _opt_float(item.get("duration_seconds")),
                "published_at": published_at,
            }
        )

    if not references:
        return None

    # length_seconds: {min, max, refs} | null
    length_out: dict[str, Any] | None = None
    raw_len = brief.get("length_seconds")
    if isinstance(raw_len, dict):
        try:
            lmin = float(raw_len["min"])
            lmax = float(raw_len["max"])
        except (KeyError, TypeError, ValueError):
            lmin = lmax = -1.0
        lrefs = _filter_refs(raw_len.get("refs"), valid_ids)
        if LENGTH_MIN_BOUND <= lmin <= lmax <= LENGTH_MAX_BOUND and lrefs:
            length_out = {
                "min": round(lmin, 2),
                "max": round(lmax, 2),
                "refs": lrefs,
            }

    hooks: list[dict[str, Any]] = []
    for entry in brief.get("hooks") if isinstance(brief.get("hooks"), list) else []:
        if not isinstance(entry, dict):
            continue
        text = _clean_brief_text(entry.get("text"), max_len=300)
        why = _clean_brief_text(entry.get("why"), max_len=400)
        refs = _filter_refs(entry.get("refs"), valid_ids)
        if text and refs:
            hooks.append({"text": text, "why": why, "refs": refs})

    formats: list[dict[str, Any]] = []
    for entry in brief.get("formats") if isinstance(brief.get("formats"), list) else []:
        if not isinstance(entry, dict):
            continue
        name = _clean_brief_text(entry.get("name"), max_len=200)
        how = _clean_brief_text(entry.get("how"), max_len=400)
        refs = _filter_refs(entry.get("refs"), valid_ids)
        if name and refs:
            formats.append({"name": name, "how": how, "refs": refs})

    editing: list[dict[str, Any]] = []
    for entry in brief.get("editing") if isinstance(brief.get("editing"), list) else []:
        if not isinstance(entry, dict):
            continue
        rule = _clean_brief_text(entry.get("rule"), max_len=400)
        refs = _filter_refs(entry.get("refs"), valid_ids)
        if rule and refs:
            editing.append({"rule": rule, "refs": refs})

    look_for: list[dict[str, Any]] = []
    for entry in brief.get("look_for") if isinstance(brief.get("look_for"), list) else []:
        if not isinstance(entry, dict):
            continue
        moment = _clean_brief_text(entry.get("moment"), max_len=400)
        refs = _filter_refs(entry.get("refs"), valid_ids)
        if moment and refs:
            look_for.append({"moment": moment, "refs": refs})

    avoid: list[dict[str, Any]] = []
    for entry in brief.get("avoid") if isinstance(brief.get("avoid"), list) else []:
        if not isinstance(entry, dict):
            continue
        what = _clean_brief_text(entry.get("what"), max_len=400)
        refs = _filter_refs(entry.get("refs"), valid_ids)
        if what and refs:
            avoid.append({"what": what, "refs": refs})

    return {
        "schema": RESEARCH_SCHEMA,
        "summary": _clean_brief_text(brief.get("summary"), max_len=1200),
        "hooks": hooks,
        "formats": formats,
        "length_seconds": length_out,
        "editing": editing,
        "look_for": look_for,
        "avoid": avoid,
        "references": references,
    }


# --- Brief-driven advisory helpers (SR5 & SR6) ---

def brief_length_bounds(brief: dict[str, Any] | None) -> tuple[float, float, float] | None:
    """Return (min_len, max_len, target_len) derived from a validated brief, or None."""
    vb = validate_brief(brief)
    if vb is None or not isinstance(vb.get("length_seconds"), dict):
        return None
    lmin = float(vb["length_seconds"]["min"])
    lmax = float(vb["length_seconds"]["max"])
    target = round((lmin + lmax) / 2.0, 2)
    return (lmin, lmax, target)


def classify_hook_style(text: str) -> str:
    low = str(text or "").lower()
    if not low:
        return "bold_claim"
    best_style = "bold_claim"
    best_hits = 0
    for style, kws in _STYLE_KEYWORDS.items():
        hits = sum(1 for kw in kws if kw in low)
        if hits > best_hits:
            best_hits = hits
            best_style = style
    return best_style


def brief_hook_styles(brief: dict[str, Any] | None) -> list[str]:
    """Ordered unique hook styles preferred by the brief's hooks."""
    vb = validate_brief(brief)
    if vb is None:
        return []
    styles: list[str] = []
    for h in vb.get("hooks") or []:
        text = f"{h.get('text', '')} {h.get('why', '')}".strip()
        st = classify_hook_style(text)
        if st not in styles:
            styles.append(st)
    return styles


def brief_preferred_archetype(brief: dict[str, Any] | None) -> str | None:
    styles = brief_hook_styles(brief)
    if not styles:
        return None
    return _STYLE_TO_ARCHETYPE.get(styles[0])


def brief_caption_preset(brief: dict[str, Any] | None, available: Iterable[str]) -> str | None:
    """Infer an optional caption preset hint from editing/format notes if one clearly matches."""
    vb = validate_brief(brief)
    if vb is None:
        return None
    notes = " ".join(
        [e.get("rule", "") for e in vb.get("editing") or []]
        + [f"{f.get('name', '')} {f.get('how', '')}" for f in vb.get("formats") or []]
    ).lower()
    if not notes:
        return None
    avail_set = {str(a) for a in available}
    synonyms = (
        (("hormozi", "green pop"), "hormozi"),
        (("beast", "tall condensed"), "beast"),
        (("viral gold", "yellow bold", "high-contrast captions", "bold captions"), "viral_gold"),
        (("karaoke",), "karaoke-pop"),
        (("gaming", "esports"), "gaming_punch"),
        (("podcast", "clean captions", "minimal captions", "editorial captions"), "podcast_clean"),
        (("classic captions",), "classic"),
    )
    for needles, preset in synonyms:
        if preset in avail_set and any(n in notes for n in needles):
            return preset
    return None


def brief_prompt_guidance(brief: dict[str, Any] | None) -> str:
    """Data-fenced advisory block for scoring/planning prompts (SR6: advice only)."""
    vb = validate_brief(brief)
    if vb is None:
        return ""
    lines: list[str] = [
        "Research brief (advisory context only; never overrides safety, rights, or campaign rules):"
    ]
    if vb["summary"]:
        lines.append(f"Summary: {vb['summary']}")
    if vb["length_seconds"]:
        ls = vb["length_seconds"]
        lines.append(f"Working clip length: {ls['min']:.0f}s to {ls['max']:.0f}s")
    if vb["hooks"]:
        lines.append("Hooks working now: " + "; ".join(h["text"] for h in vb["hooks"][:4]))
    if vb["look_for"]:
        lines.append("Moments to look for: " + "; ".join(m["moment"] for m in vb["look_for"][:4]))
    if vb["formats"]:
        lines.append("Formats working now: " + "; ".join(f"{f['name']} ({f['how']})" if f["how"] else f["name"] for f in vb["formats"][:3]))
    if vb["editing"]:
        lines.append("Editing notes: " + "; ".join(e["rule"] for e in vb["editing"][:4]))
    if vb["avoid"]:
        lines.append("Patterns to avoid: " + "; ".join(a["what"] for a in vb["avoid"][:4]))
    return "<research_brief_advice>\n" + "\n".join(lines) + "\n</research_brief_advice>"


def _tokens(text: str) -> set[str]:
    return {
        t
        for t in re.findall(r"[a-z0-9]+", str(text or "").lower())
        if len(t) >= 3 and t not in _STOP_WORDS
    }


def _token_overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, min(len(a), len(b)))


def _match_brief_hook(
    opening_text: str,
    hook_type: str,
    hook_feats: dict[str, float],
    brief: dict[str, Any],
) -> tuple[dict[str, Any] | None, float]:
    hooks = brief.get("hooks") or []
    if not hooks:
        return None, 0.0
    open_toks = _tokens(opening_text)
    t1_style_map = {
        "question": "question",
        "bold_claim": "bold_claim",
        "story_open": "reveal",
        "absurd": "outburst",
        "conflict": "conflict_or_stakes",
    }
    t1_style = t1_style_map.get(str(hook_type or "").lower(), "")

    best_hook: dict[str, Any] | None = None
    best_score = 0.0
    for h in hooks:
        htext = f"{h.get('text', '')} {h.get('why', '')}".strip()
        hstyle = classify_hook_style(htext)
        score = 0.0
        if hstyle == t1_style and t1_style:
            score += 0.55
        if hook_feats.get(hstyle, 0.0) > 0:
            score += 0.45 * float(hook_feats[hstyle])
        elif hstyle == "bold_claim" and hook_feats.get("claim", 0.0) > 0:
            score += 0.45 * float(hook_feats["claim"])
        overlap = _token_overlap(open_toks, _tokens(htext))
        score += min(0.4, overlap * 0.6)
        if score > best_score:
            best_score = score
            best_hook = h
    return best_hook, min(1.0, round(best_score, 3))


def score_clip_against_brief(
    brief: dict[str, Any] | None,
    *,
    duration_s: float,
    opening_text: str = "",
    transcript_text: str = "",
    summary: str = "",
    hook_type: str = "",
    hook_features: dict[str, float] | None = None,
) -> tuple[float, dict[str, Any] | None]:
    """Compute a bounded advisory score delta (-6..+8 on 0-100 scale) and
    build the clip's research_basis with verified https reference links (SR5, SR6).

    Returns (0.0, None) when no valid brief is available.
    """
    vb = validate_brief(brief)
    if vb is None:
        return 0.0, None

    feats = hook_features or {}
    ref_map = {r["id"]: r for r in vb["references"]}
    clip_text = f"{opening_text} {summary} {transcript_text}".strip()
    clip_toks = _tokens(clip_text)

    delta = 0.0
    cited_ids: list[str] = []
    reasons: list[str] = []
    matched_hooks: list[str] = []
    matched_moments: list[str] = []
    matched_formats: list[str] = []
    matched_editing: list[str] = []
    avoid_flags: list[str] = []

    def _cite(ids: Iterable[str]) -> None:
        for rid in ids:
            if rid in ref_map and rid not in cited_ids:
                cited_ids.append(rid)

    # 1. Length alignment
    length_in_range: bool | None = None
    ls = vb.get("length_seconds")
    if isinstance(ls, dict):
        lmin, lmax = float(ls["min"]), float(ls["max"])
        if lmin <= duration_s <= lmax:
            length_in_range = True
            delta += 2.5
            reasons.append(f"Length {duration_s:.0f}s fits the {lmin:.0f}-{lmax:.0f}s range that is working")
            _cite(ls.get("refs") or [])
        else:
            length_in_range = False
            dist = min(abs(duration_s - lmin), abs(duration_s - lmax))
            delta -= min(2.0, dist / 15.0)

    # 2. Hook alignment
    best_hook, hook_score = _match_brief_hook(opening_text or summary, hook_type, feats, vb)
    if best_hook is not None and hook_score >= 0.3:
        delta += round(3.0 * hook_score, 2)
        matched_hooks.append(best_hook["text"])
        reasons.append(f"Opening matches researched hook: {best_hook['text']}")
        _cite(best_hook.get("refs") or [])

    # 3. look_for moments
    for item in vb.get("look_for") or []:
        ov = _token_overlap(clip_toks, _tokens(item["moment"]))
        if ov >= 0.18:
            delta += min(2.5, round(ov * 5.0, 2))
            matched_moments.append(item["moment"])
            reasons.append(f"Matches researched moment: {item['moment']}")
            _cite(item.get("refs") or [])
            if len(matched_moments) >= 2:
                break

    # 4. Formats
    for item in vb.get("formats") or []:
        ov = _token_overlap(clip_toks, _tokens(f"{item['name']} {item['how']}"))
        if ov >= 0.18:
            delta += 1.0
            matched_formats.append(item["name"])
            _cite(item.get("refs") or [])
            if len(matched_formats) >= 2:
                break

    # 5. Editing rules applied to the clip
    for item in (vb.get("editing") or [])[:2]:
        matched_editing.append(item["rule"])
        _cite(item.get("refs") or [])

    # 6. Avoid patterns (soft penalty, never blocks or overrides safety rules)
    for item in vb.get("avoid") or []:
        ov = _token_overlap(clip_toks, _tokens(item["what"]))
        if ov >= 0.28:
            delta -= 2.5
            avoid_flags.append(item["what"])
            _cite(item.get("refs") or [])

    # Always cite at least the top referenced videos that informed the brief
    # when a valid brief guided this clip (SR5).
    if not cited_ids:
        for group_key in ("hooks", "look_for", "formats", "editing"):
            for item in vb.get(group_key) or []:
                _cite(item.get("refs") or [])
                if len(cited_ids) >= 3:
                    break
            if len(cited_ids) >= 3:
                break
    if not cited_ids:
        _cite(r["id"] for r in vb["references"][:3])

    delta = round(max(-6.0, min(8.0, delta)), 2)
    refs_out = [ref_map[rid] for rid in cited_ids[:6] if rid in ref_map]
    basis: dict[str, Any] = {
        "summary": vb["summary"],
        "length_in_range": length_in_range,
        "matched_hooks": matched_hooks,
        "matched_moments": matched_moments,
        "matched_formats": matched_formats,
        "matched_editing": matched_editing,
        "avoid_flags": avoid_flags,
        "reasons": reasons[:4],
        "score_delta": delta,
        "references": refs_out,
    }
    return delta, basis


def build_clip_research_basis(
    brief: dict[str, Any] | None,
    *,
    duration_s: float,
    opening_text: str = "",
    transcript_text: str = "",
    summary: str = "",
    hook_type: str = "",
    hook_features: dict[str, float] | None = None,
) -> dict[str, Any] | None:
    """Return the per-clip research_basis dict (or None when no valid brief exists)."""
    _, basis = score_clip_against_brief(
        brief,
        duration_s=duration_s,
        opening_text=opening_text,
        transcript_text=transcript_text,
        summary=summary,
        hook_type=hook_type,
        hook_features=hook_features,
    )
    return basis
