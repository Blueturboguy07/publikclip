"""Caption and title building (SPEC section 4: Caption).

Plain-language hook line first, campaign tags and mentions kept, 3 to 5 topical hashtags at the end,
never #fyp, #reels, #explore and similar. YouTube title under 70 characters.
"""

from __future__ import annotations

import re

from autoclip.config import BANNED_HASHTAGS  # the one list; config.py owns it
from autoclip.post.lines import (
    CUT_DANGLING,
    TRUNCATED_TAIL_DANGLING,
    clause_cut,
    rewrite_third_person_summary,
    strip_truncated_tail,
    tidy_line,
)

MAX_HASHTAGS = 5  # Instagram reportedly caps at 5 per Reel (SECONDARY, research/posting.md 3.3); the loop applies it
# through clip.build_caption, which also keeps every campaign-required tag even when that goes over the cap.
# Nothing here truncates: post() cannot tell a required tag from a topical one, so it must never drop one.
IG_CAPTION_MAX = 2200
YT_TITLE_MAX = 69  # "under 70 characters"
YT_DESC_MAX = 5000


def clean_tags(hashtags: list[str], *, limit: int | None = None) -> list[str]:
    """Normalise to "#tag", drop banned and repeated tags. `limit` is opt-in; the default keeps every tag."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in hashtags or []:
        t = (raw or "").strip().lstrip("#").strip()
        t = re.sub(r"\s+", "", t)
        if not t:
            continue
        tag = "#" + t
        if tag.lower() in BANNED_HASHTAGS or tag.lower() in seen:
            continue
        seen.add(tag.lower())
        out.append(tag)
    return out if limit is None else out[:limit]


def build_caption(caption: str, hashtags: list[str], *, limit: int | None = None, max_len: int = IG_CAPTION_MAX) -> str:
    """Hook line and mentions, blank line, hashtags. Tags already present in the caption are not repeated.
    Every hashtag handed in is kept (banned ones removed): the caller decides how many, required tags included."""
    body = (caption or "").replace("\r\n", "\n").strip()
    if body:  # the first line is the hook: strip robotic third-person leads and end on a complete thought
        head, sep, rest = body.partition("\n")
        rewritten = rewrite_third_person_summary(head)
        cleaned = strip_truncated_tail(rewritten)
        extra = TRUNCATED_TAIL_DANGLING | (CUT_DANGLING if (rewritten != head or cleaned != rewritten) else frozenset())
        body = tidy_line(cleaned, extra=extra) + sep + rest
    present = {m.lower() for m in re.findall(r"#\w+", body)}
    tags = [t for t in clean_tags(hashtags, limit=limit) if t.lower() not in present]
    text = body + ("\n\n" + " ".join(tags) if tags else "")
    return text[:max_len].rstrip()


def shows(shown: str, wanted: str) -> bool:
    """Whether the text a page shows for a post is `wanted`, white space made even (EC7). A page that cuts the text ends
    it in an ellipsis: then all of it before the cut must be how `wanted` starts."""
    shown, wanted = (re.sub(r"\s+", " ", t or "").strip() for t in (shown, wanted))
    if not wanted:
        return False
    cut = re.fullmatch(r"(.*?)\s*(?:\u2026|\.{3})", shown)
    return shown == wanted or bool(cut and cut.group(1) and wanted.startswith(cut.group(1)))


def youtube_title(caption: str) -> str:
    """First line of the caption, no hashtags or angle brackets, cut at a word boundary under 70 chars."""
    first = (caption or "").strip().split("\n", 1)[0]
    first = re.sub(r"#\w+", "", first)
    first = re.sub(r"[<>]", "", first)
    raw = re.sub(r"\s+", " ", first).strip()
    rewritten = rewrite_third_person_summary(raw)
    trimmed = strip_truncated_tail(rewritten)
    was_cut_or_rewritten = len(trimmed) > YT_TITLE_MAX or rewritten != raw or trimmed != rewritten
    cut = clause_cut(trimmed, YT_TITLE_MAX)
    extra = (CUT_DANGLING | TRUNCATED_TAIL_DANGLING) if was_cut_or_rewritten else TRUNCATED_TAIL_DANGLING
    return tidy_line(cut, extra=extra)


def youtube_description(caption: str, hashtags: list[str]) -> str:
    return build_caption(caption, hashtags, max_len=YT_DESC_MAX).replace("<", "").replace(">", "")
