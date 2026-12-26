"""clip stage (SPEC section 3): run the publikclip pipeline headless and record the clips.

`run(conn, cfg, source, campaign)` calls, inside the publikclip checkout that has the
`autoclip` profile (the `~/publikclip-addon` worktree, branch `autoclip`):

    uv run publikclip --jsonl run <source.path> --profile autoclip --llm <mode>
        --autoclip-config <options.json>

then reads `<job_dir>/render.json` and `score.json`, applies the campaign caption
rules (`build_caption`) and inserts one `clips` row per rendered clip. Idempotent:
a source that already has clip rows is not clipped again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from . import db, niche as nichemod
from .config import BANNED_HASHTAGS, DISCLOSURE_TAGS, Config, log_event
from .post.lines import contains_text, is_third_person_summary, rewrite_third_person_summary, tidy_line
from .types import SOURCE_VERDICT_MARKERS, Campaign, ClipRecord, Source

STAGE = "clip"
PROFILE_MARKER = Path("pipeline") / "publikclip_pipeline" / "autoclip_profile"
TITLE_MAX = 69  # SPEC section 4: YouTube title under 70 characters
TOPICAL_MIN, TOPICAL_MAX = 3, 5
IG_HASHTAG_CAP = 5  # Instagram caption cap (research/virality.md 4.3)
NEVER_TAGS = BANNED_HASHTAGS  # alias of the single list in config.py
EM, EN = chr(0x2014), chr(0x2013)


# ---------------------------------------------------------------------------
# Captions (pure)

def _clean_sentence(text: Any) -> str:
    t = re.sub(rf"\s*{EM}\s*", ", ", str(text or "")).replace(EN, "-")
    t = re.sub(r"https?://\S+|#\w+", "", t)
    t = re.sub(r"[\r\n\t]+", " ", t)
    return re.sub(r"\s+", " ", t).strip(" ,;:-")


def _tag(raw: Any, keep_case: bool = False) -> str:
    t = re.sub(r"[^0-9A-Za-z_]", "", str(raw or "").strip().lstrip("#"))
    if not t:
        return ""
    return "#" + (t if keep_case else t.lower())


def _mention(raw: Any) -> str:
    t = re.sub(r"[^0-9A-Za-z_.]", "", str(raw or "").strip().lstrip("@"))
    return "@" + t if t else ""


def _title(hook: str, campaign: Campaign) -> str:
    cleaned_hook = rewrite_third_person_summary(_clean_sentence(hook))
    base = cleaned_hook or _clean_sentence(campaign.title) or "Clip"
    base = base.rstrip(".!?,;: ")
    if base.isupper():
        base = base.capitalize()
    if len(base) > TITLE_MAX:
        cut = base[:TITLE_MAX]
        sp = cut.rfind(" ")
        base = cut[:sp] if sp > 20 else cut
    return base.strip(" ,;:-")[:TITLE_MAX] or "Clip"


# Music video clips (the engine's `mode == "music"`): the real caption is the track and the overlay line, never the
# placeholder summary the engine puts on every music clip.
_PLACEHOLDER = re.compile(r"^\s*music moment:", re.I)
_TRACK_SEP = " \u00b7 "
_CAMPAIGN_TAIL = {"clipping", "clips", "campaign"}
_PODCAST_TAG = re.compile(r"podcast|interview")
_PODCAST_WORD = re.compile(r"\bpodcasts?\b", re.I)


def is_placeholder(text: Any) -> bool:
    """True for the engine's internal "Music moment: ..." line, which must never reach a caption or title."""
    return bool(_PLACEHOLDER.match(str(text or "")))


def is_music_clip(clip_score: dict, summary: Any = "") -> bool:
    return str((clip_score or {}).get("mode") or "").lower() == "music" or is_placeholder(summary)


def music_ok(campaign: Any) -> bool:
    """True ONLY when `campaign.kind == 'music'` (MV in docs/INVARIANTS.md).

    Gaming and clipping campaigns (`kind != 'music'`) never keep music-mode clips so silent or low-speech gameplay
    never ships with music-video hooks like 'WAIT UNTIL THE BASS HITS'.
    """
    return str(getattr(campaign, "kind", "") or "").lower() == "music"


def entry_is_music(entry: dict, score_clips: list | None = None) -> bool:
    """True when one engine clip entry is a music-path clip. The score of an entry is `score_clips[entry["clip"]]`
    when `score_clips` is given (out of range or malformed counts as an empty score), else the entry itself."""
    if score_clips is None:
        score: Any = entry
    else:
        try:
            idx = int(entry["clip"])
        except (KeyError, TypeError, ValueError):
            idx = -1
        score = score_clips[idx] if 0 <= idx < len(score_clips) else {}
    if not isinstance(score, dict):
        score = {}
    return is_music_clip(score, score.get("summary", ""))


def split_entries(entries: list, campaign: Any, score_clips: list | None = None) -> tuple[list, list]:
    """(kept, dropped): the engine's clip entries for one source split by the music gate. An entry is dropped exactly
    when it is a music-path clip and `music_ok(campaign)` is false; order is kept, so kept + dropped is a partition
    of `entries`. An allowed campaign keeps everything."""
    if music_ok(campaign):
        return list(entries), []
    kept: list = []
    dropped: list = []
    for entry in entries:
        (dropped if entry_is_music(entry, score_clips) else kept).append(entry)
    return kept, dropped


_MUSIC_ONLY_HASHTAGS = frozenset({"#music", "#livemusic", "#newmusic", "#musicclips", "#musicvideo"})


def podcast_campaign(campaign: Campaign) -> bool:
    """True when the campaign is a podcast/interview/founder/tech/AI/speaker/quote campaign."""
    text = f"{getattr(campaign, 'title', '')} {getattr(campaign, 'brief_text', '')}"
    if _PODCAST_WORD.search(text):
        return True
    return nichemod.is_spoken_campaign(campaign)


def _text(value: Any) -> str:
    """A cleaned string, or "" for anything that is not a string (wrong-typed data counts as unknown)."""
    return _clean_sentence(value) if isinstance(value, str) else ""


def track_label_of(data: dict) -> str:
    """The track card text ("<Artist> \u00b7 <Song>") of a render entry or an evidence dict, or ""."""
    label = _text(data.get("track_label"))
    if label:
        return label
    layers = data.get("layers")
    for layer in layers if isinstance(layers, list) else []:
        if isinstance(layer, dict) and layer.get("role") == "track_card" and _text(layer.get("text")):
            return _text(layer.get("text"))
    return ""


def _overlay_of(entry: dict) -> str:
    overlay = entry.get("hook_overlay")
    return _text(overlay.get("text")) if isinstance(overlay, dict) else ""


def _track_names(label: str) -> list[str]:
    return [p.strip() for p in str(label or "").split("\u00b7") if p.strip()][:2]


def track_tags(label: str) -> list[str]:
    """Artist tag then song tag from the track label: a-z0-9 only, lowercase, none under 3 characters."""
    out: list[str] = []
    for name in _track_names(label):
        t = re.sub(r"[^a-z0-9]", "", name.lower())
        if len(t) >= 3 and "#" + t not in out:
            out.append("#" + t)
    return out


def _sentence_case(text: str, names: list[str]) -> str:
    """Lowercase with a capital first letter; artist and song names keep the capitalisation of the track label."""
    t = text.lower()
    t = t[:1].upper() + t[1:]
    for n in names:
        t = re.sub(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", lambda _m, n=n: n, t, flags=re.I)
    return t


def music_line(label: str, overlay: str, campaign: Campaign) -> str:
    """The caption line of a music clip: overlay plus track, track only, overlay only, else the cleaned campaign title."""
    label, overlay = _text(label), _text(overlay)
    if overlay:
        end = overlay[-1] if overlay[-1] in ".!?" else "."
        text = _sentence_case(overlay.rstrip(".!?, "), _track_names(label)) + end
        return tidy_line(text if not label or contains_text(overlay, label) else f"{text} {label}")
    if label:
        return tidy_line(label)
    words = _clean_sentence(str(getattr(campaign, "title", "") or "").split("|")[0]).split()
    while words and words[-1].lower() in _CAMPAIGN_TAIL:
        words.pop()
    return tidy_line(" ".join(words)) or "New music"


def build_caption(
    campaign: Campaign, hook: str, tags: list[str], platform: str, niche: str = "", music: bool = False,
    exempt_tags: list[str] | None = None,
) -> dict[str, Any]:
    """Caption, hashtags and title for one clip, applying the campaign caption rules.

    * the plain-language `hook` line comes first, then required mentions and tags
    * every campaign `required_tags` / `required_mentions` entry is present, but only one of the disclosure tags
      (#ad, #advertisement, #sponsored) when any is required
    * 3 to 5 topical hashtags from `tags`; when fewer than 3 good ones are given the list is topped up from the
      default tags of the posting account's `niche` (else of the campaign's own niche), never from words of the
      hook or the campaign title; never a tag of another niche, never #fyp, #reels, #explore (nor the other banned tags); on Instagram the whole
      caption stays at 5 hashtags unless the required tags alone already exceed that
    * title under 70 characters, no hashtags, no em dashes
    * `music` (a music video clip): no podcast or interview tags from any source, unless the campaign is about a podcast
    * `exempt_tags` (a music clip's artist and song tags): skip the niche fit and podcast checks; banned tags and the
      caps still apply

    Returns {"caption": str, "hashtags": [required + topical, with '#'], "title": str}.
    """
    line = rewrite_third_person_summary(_clean_sentence(hook)) or _clean_sentence(campaign.title)
    if is_placeholder(line):
        line = music_line("", "", campaign)  # the engine's placeholder is never a caption
    line = tidy_line(line)  # the caption's first line and the title made from it end on a complete thought
    no_podcast = music and not podcast_campaign(campaign)
    spoken_non_music = nichemod.is_spoken_campaign(campaign)
    exempt = {_tag(t) for t in exempt_tags or []} - {""}
    never = set(nichemod.WARMUP_NEVER_TAGS) if campaign.source == "warmup" else set()  # from any source (PSR1)
    required: list[str] = []
    for t in campaign.required_tags or []:
        n = _tag(t, keep_case=True)
        if n and n.lower() not in never and n.lower() not in {r.lower() for r in required}:
            required.append(n)
    disclosures = [r for r in required if r.lower() in DISCLOSURE_TAGS]
    if disclosures:  # they all say the same thing: one stays, #ad when it is among them
        keep = next((r for r in disclosures if r.lower() == "#ad"), disclosures[0])
        required = [r for r in required if r == keep or r not in disclosures]
    mentions: list[str] = []
    for m in campaign.required_mentions or []:
        n = _mention(m)
        if n and n.lower() not in {x.lower() for x in mentions}:
            mentions.append(n)

    taken = {r.lower() for r in required} | NEVER_TAGS | never | (DISCLOSURE_TAGS if disclosures else set())
    lane = nichemod.account_lane(niche)
    if lane == nichemod.GENERAL:
        lane = nichemod.campaign_lane(campaign)
    candidates: list[str] = []
    clip_topic = f"{line} {' '.join(tags or [])}"
    shopping = nichemod.is_shopping_campaign(campaign)
    for source in (tags or [], nichemod.tags_for(niche, campaign, clip_text=clip_topic), nichemod.default_tags(nichemod.GENERAL)):
        for t in source:
            n = _tag(t)
            if spoken_non_music and n in _MUSIC_ONLY_HASHTAGS:
                continue
            if n in exempt or (shopping and n in nichemod.SHOPPING_TAGS):  # these count as sports words in fits_tag
                fits = True
            else:
                fits = not (no_podcast and _PODCAST_TAG.search(n)) and nichemod.fits_tag(lane, n)
            if n and n not in taken and n not in candidates and fits:
                candidates.append(n)
    if str(platform).lower() in ("instagram", "reels", "ig"):
        want = max(TOPICAL_MIN, min(TOPICAL_MAX, IG_HASHTAG_CAP - len(required)))
    else:
        want = TOPICAL_MAX
    topical = candidates[:want]

    all_tags = required + topical
    tail = "\n".join(x for x in (" ".join(mentions), " ".join(all_tags)) if x)
    caption = "\n\n".join(x for x in (line, tail) if x)
    return {"caption": caption.strip(), "hashtags": all_tags, "title": _title(line, campaign)}


# ---------------------------------------------------------------------------
# Brief parsing (pure)

_SEC = r"(?:s|sec|secs|second|seconds)\b"
_MIN = r"(?:m|min|mins|minute|minutes)\b"


def _to_s(value: str, unit: str) -> float:
    return float(value) * (60.0 if unit.lower().startswith("m") else 1.0)


def parse_brief_limits(brief: str) -> tuple[float | None, float | None]:
    """(min_s, max_s) lengths the brief asks for, or None where it says nothing."""
    text = (brief or "").lower()
    lo = hi = None
    m = re.search(rf"(\d+(?:\.\d+)?)\s*(?:-|to|and)\s*(\d+(?:\.\d+)?)\s*({_SEC}|{_MIN})", text)
    if m:
        lo, hi = _to_s(m.group(1), m.group(3)), _to_s(m.group(2), m.group(3))
    m = re.search(
        rf"(?:max(?:imum)?(?: length)?|up to|no longer than|at most|shorter than|under|less than)\s*:?\s*(\d+(?:\.\d+)?)\s*({_SEC}|{_MIN})",
        text,
    )
    if m:
        hi = _to_s(m.group(1), m.group(2))
    m = re.search(
        rf"(?:min(?:imum)?(?: length)?|at least|no shorter than|longer than)\s*:?\s*(\d+(?:\.\d+)?)\s*({_SEC}|{_MIN})",
        text,
    )
    if m:
        lo = _to_s(m.group(1), m.group(2))

    def ok(v: float | None) -> bool:
        return v is not None and 5.0 <= v <= 300.0

    lo, hi = (lo if ok(lo) else None), (hi if ok(hi) else None)
    if lo is not None and hi is not None and lo > hi:
        lo = None
    return lo, hi


# ---------------------------------------------------------------------------
# Running the pipeline

def pipeline_dir(cfg: Config) -> Path:
    """The `pipeline/` directory of the publikclip checkout that has the autoclip profile."""
    repo = Path(cfg.publikclip_repo).expanduser()
    candidates: list[Path] = []
    for raw in (os.environ.get("PUBLIKCLIP_WORKTREE"), cfg.settings.get("publikclip_worktree")):
        if raw:
            candidates.append(Path(str(raw)).expanduser())
    candidates += [repo, repo.parent / f"{repo.name}-autoclip"]
    for c in candidates:
        if (c / PROFILE_MARKER).is_dir():
            return c / "pipeline"
    raise RuntimeError(
        "no publikclip checkout with the autoclip profile found "
        f"(looked in {', '.join(str(c) for c in candidates)}); set PUBLIKCLIP_WORKTREE"
    )


def _uv() -> str:
    return shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")


def _account_niche(cfg: Config, campaign: Campaign, account: Any = None) -> str:
    """The niche of the account this campaign's clips will go to: the posting `account` when given, else the active
    account (on a platform the campaign accepts) whose niche fits the campaign best. Never just the first account."""
    if account is not None:
        return account.niche or ""
    best, best_fit = "", 0
    for a in cfg.active_accounts():
        if not a.niche or (campaign.platforms and a.platform not in {p.lower() for p in campaign.platforms}):
            continue
        if not nichemod.account_allows_campaign(a, campaign.id):
            continue
        fit = nichemod.fits(a.niche, campaign)
        if fit > best_fit:
            best, best_fit = a.niche, fit
    return best or nichemod.campaign_lane(campaign)


def _credit_text(campaign: Campaign) -> str:
    brief = (campaign.brief_text or "").lower()
    if campaign.required_mentions and re.search(r"\bcredit\b|\battribut", brief):
        return f"Clip from {_mention(campaign.required_mentions[0])}"
    return ""


def _clean_source_url(url: str) -> str:
    """Strip query tokens from source URLs while keeping YouTube video/playlist identifiers."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return raw.split("?", 1)[0]
    if not parsed.scheme or not parsed.netloc:
        return raw.split("?", 1)[0]
    host = parsed.netloc.lower()
    keep_query = ""
    if "youtube.com" in host or "youtu.be" in host:
        qs = parse_qs(parsed.query)
        kept = [(k, qs[k][0]) for k in ("v", "list") if k in qs and qs[k] and qs[k][0]]
        if kept:
            keep_query = urlencode(kept)
    return urlunparse(parsed._replace(query=keep_query, fragment=""))


def resolve_target_accounts(
    cfg: Config,
    campaign: Campaign,
    *,
    target_accounts: list[Any] | None = None,
) -> list[Any]:
    """Resolve active accounts connected to `campaign`, preserving caller priority order (e.g. most-starved first)."""
    pool = cfg.active_accounts() if target_accounts is None else [a for a in target_accounts if getattr(a, "active", True)]
    if not pool:
        return []
    matched = nichemod.lane_accounts(pool, campaign)
    if not matched:
        plats = {p.lower() for p in (campaign.platforms or [])}
        matched = [
            a for a in pool
            if (not plats or a.platform in plats) and nichemod.account_allows_campaign(a, campaign.id)
        ]
    seen: set[str] = set()
    out: list[Any] = []
    for acct in matched:
        aid = str(getattr(acct, "id", "") or "")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        out.append(acct)
    return out


def resolve_allowed_sources(
    conn: Any,
    campaign: Campaign,
    source: Source | None = None,
    *,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Collect the campaign's connected YouTube channels, allowed source URLs, and current source origin."""
    channels: list[str] = []
    seen_channels: set[str] = set()
    source_urls: list[str] = []
    seen_urls: set[str] = set()
    playlist_ids: list[str] = []
    seen_playlists: set[str] = set()
    origin = ""

    def _add_channel(val: str) -> None:
        v = str(val or "").strip()
        key = v.lower()
        if v and key not in seen_channels:
            seen_channels.add(key)
            channels.append(v)

    def _add_url(val: str) -> None:
        cleaned = _clean_source_url(val)
        if cleaned and cleaned not in seen_urls:
            seen_urls.add(cleaned)
            source_urls.append(cleaned)

    for raw in campaign.source_footage_urls or []:
        _add_url(raw)

    try:
        from .research.allowed import resolve_allowed

        allowed = resolve_allowed(campaign, cfg)
        for entry in allowed.entries:
            cleaned_url = _clean_source_url(entry.url)
            if cleaned_url:
                _add_url(cleaned_url)
            if entry.kind == "channel":
                if entry.handle:
                    _add_channel(f"@{entry.handle.lstrip('@')}")
                if entry.channel_id:
                    _add_channel(entry.channel_id)
                if cleaned_url:
                    _add_channel(cleaned_url)
            elif entry.kind == "playlist" and entry.playlist_id and entry.playlist_id not in seen_playlists:
                seen_playlists.add(entry.playlist_id)
                playlist_ids.append(entry.playlist_id)
    except Exception:  # noqa: BLE001  (research/allowed enrichment never blocks clipping)
        for cleaned in source_urls:
            low = cleaned.lower()
            if "youtube.com/" in low and any(seg in low for seg in ("/@", "/channel/", "/c/", "/user/")):
                _add_channel(cleaned)

    if source is not None and conn is not None:
        try:
            from . import research

            raw_origin = research.origin_url(conn, source.sha256)
            if raw_origin:
                origin = _clean_source_url(raw_origin)
        except Exception:  # noqa: BLE001
            pass

    return {
        "channels": channels,
        "source_urls": source_urls,
        "playlist_ids": sorted(playlist_ids),
        "source_origin_url": origin,
    }


def format_clip_context_block(target_accounts: list[Any], allowed_sources: dict[str, Any]) -> str:
    """Concise structured account and connected-channel context appended to the pipeline brief_text for AI selection."""
    lines: list[str] = []
    if target_accounts:
        parts: list[str] = []
        for acct in target_accounts:
            meta: list[str] = []
            handle = str(getattr(acct, "handle", "") or "").strip()
            if handle:
                meta.append(handle if handle.startswith("@") else f"@{handle}")
            platform = str(getattr(acct, "platform", "") or "").strip()
            if platform:
                meta.append(f"platform={platform}")
            niche = str(getattr(acct, "niche", "") or "").strip()
            if niche:
                meta.append(f"niche={niche}")
            only = [str(x).strip() for x in (getattr(acct, "only_campaigns", ()) or ()) if str(x).strip()]
            if only:
                meta.append(f"only_campaigns={','.join(only)}")
            aid = str(getattr(acct, "id", "") or "").strip()
            parts.append(f"{aid} ({', '.join(meta)})" if meta else aid)
        lines.append("Target accounts: " + "; ".join(parts))
    channels = [str(c) for c in (allowed_sources.get("channels") or []) if str(c).strip()]
    if channels:
        lines.append("Connected YouTube channels: " + ", ".join(channels))
    source_urls = [str(u) for u in (allowed_sources.get("source_urls") or []) if str(u).strip()]
    if source_urls:
        lines.append("Allowed source URLs: " + ", ".join(source_urls))
    origin = str(allowed_sources.get("source_origin_url") or "").strip()
    if origin:
        lines.append(f"Current source origin: {origin}")
    if not lines:
        return ""
    return "[Autoclip Target Context]\n" + "\n".join(lines)


def _research_options(conn, campaign: Campaign, source: Source | None) -> dict[str, Any]:
    """moment_hints and reference_hooks from the research module for the source being clipped (both optional keys;
    an older pipeline ignores them). Empty lists when research knows nothing about this source."""
    try:
        from . import research

        url = research.origin_url(conn, source.sha256) if source is not None else None
        if url is None and source is None:
            q = research.list_suggestions(conn, campaign_id=campaign.id, kind="source", statuses=("queued",), limit=1)
            url = q[0].source_url if q else None
        return {"moment_hints": research.moment_hints(conn, campaign.id, url),
                "reference_hooks": research.reference_hooks(conn, campaign.id, limit=3)}
    except Exception:  # noqa: BLE001  (research never blocks clipping)
        return {"moment_hints": [], "reference_hooks": []}


def _learned_options(conn, cfg: Config) -> dict[str, Any]:
    """learn.option_overrides, restricted to ALLOWED_OPTION_KEYS; {} when learning is off, cold or failing."""
    try:
        from . import learn

        return {k: v for k, v in learn.option_overrides(conn, cfg).items() if k in learn.ALLOWED_OPTION_KEYS}
    except Exception:
        return {}


# Footage folders that hand out ready-made vertical edits (fetch names the files like this).
FINISHED_EDIT_PREFIXES = ("bloxclips_",)
FINISHED_GUIDE_CHARS = 12000


def build_options(
    conn,
    cfg: Config,
    campaign: Campaign,
    source: Source | None = None,
    *,
    target_accounts: list[Any] | None = None,
) -> dict[str, Any]:
    """The JSON handed to `--autoclip-config`."""
    from .loop import CLIP_BLOCKING_STATUSES  # lazy: loop imports clip lazily, keep this import edge one-way

    own_sha = str(source.sha256 or "") if source is not None else ""
    # K1, K2 (docs/INVARIANTS.md): only clips with a post that went out or may have gone out are known;
    # clips with only failed posts, or no post, contribute nothing; a clip posted anywhere counts once (set below).
    blocking = ",".join("?" * len(CLIP_BLOCKING_STATUSES))
    prior = conn.execute(
        "SELECT c.source_sha256, c.json FROM clips c WHERE EXISTS "
        f"(SELECT 1 FROM posts p WHERE p.clip_id = c.id AND p.status IN ({blocking}))",
        tuple(CLIP_BLOCKING_STATUSES),
    ).fetchall()
    prior_all = conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0]  # rotation_offset: every clip row, as before
    known_set: set[str] = set()
    for row in prior:
        if own_sha and str(row["source_sha256"] or "") == own_sha:
            continue
        try:
            d = json.loads(row["json"])
            p = d.get("phash") if isinstance(d, dict) else None
        except (ValueError, TypeError):
            p = None
        if p:
            known_set.add(str(p))
    known = sorted(known_set)
    lo, hi = parse_brief_limits(campaign.brief_text)
    c_min = getattr(campaign, "min_length_s", None)
    c_max = getattr(campaign, "max_length_s", None)
    if c_min is not None:
        lo = max(float(lo), float(c_min)) if lo is not None else float(c_min)
    if c_max is not None:
        hi = min(float(hi), float(c_max)) if hi is not None else float(c_max)
    if lo is not None and hi is not None and lo > hi:
        lo = float(c_min) if c_min is not None else lo
    resolved_accounts = resolve_target_accounts(cfg, campaign, target_accounts=target_accounts)
    primary_account = resolved_accounts[0] if (target_accounts and resolved_accounts) else None
    allowed_sources = resolve_allowed_sources(conn, campaign, source, cfg=cfg)
    account_context = [
        {
            "account_id": str(a.id),
            "handle": str(a.handle or ""),
            "platform": str(a.platform or ""),
            "niche": str(a.niche or ""),
            **({"only_campaigns": list(a.only_campaigns)} if getattr(a, "only_campaigns", ()) else {}),
        }
        for a in resolved_accounts
    ]
    base_brief = (campaign.brief_text or "").strip()
    context_block = format_clip_context_block(resolved_accounts, allowed_sources)
    enriched_brief = f"{base_brief}\n\n{context_block}" if (base_brief and context_block) else (base_brief or context_block)
    opts: dict[str, Any] = {
        "title": campaign.title,
        "brief_text": enriched_brief,
        "niche": _account_niche(cfg, campaign, account=primary_account),
        "rotation_offset": int(prior_all),
        "known_phashes": known,
        "credit_text": _credit_text(campaign),
        "target_accounts": account_context,
        "allowed_sources": allowed_sources,
        "source_origin_url": allowed_sources["source_origin_url"],
        # Commentary voiceover is opt-in (needs the pipeline's `voice` dependency group).
        "vo": bool(cfg.settings.get("vo", False)),
        "vo_engine": str(cfg.settings.get("vo_engine", "kokoro")),
    }
    if str(getattr(campaign, "kind", "") or "").lower() != "music":
        opts["no_speech_fallback"] = "action"
        opts["action_text_from_frames"] = True  # hook and card of a wordless clip come from what it shows
    if source is not None and Path(str(source.path or "")).name.startswith(FINISHED_EDIT_PREFIXES):
        opts["finished_edit"] = True  # the engine still checks that the file really is 9:16 and short
        from .loop import _extra_rules  # lazy, like CLIP_BLOCKING_STATUSES above

        guide = _extra_rules(conn, campaign).strip()
        if guide:  # the text we add on screen has to follow the campaign's own guide
            opts["brief_text"] = f"{enriched_brief}\n\n[Campaign guide]\n{guide[:FINISHED_GUIDE_CHARS]}"
    opts.update(_research_options(conn, campaign, source))
    opts.update(_learned_options(conn, cfg))  # learning: bucket, hook and caption mix only (autoclip.learn)
    try:
        from . import rsi_loop

        rsi_opts = rsi_loop.rsi_option_overrides(conn, cfg, campaign, target_accounts=resolved_accounts)
        if rsi_opts:
            opts.update(rsi_opts)
    except Exception:
        pass
    if lo is not None:
        opts["min_length_s"] = lo
    if hi is not None:
        opts["max_length_s"] = hi
    if getattr(campaign, "source", None) == "warmup":
        opts["keyword_callouts"] = False  # pop-up words are picked by length and emphasis, often without a meaning ("WELL")
    return opts


def _research_used(conn, source: Source) -> None:
    """The researched video this source came from has been clipped: its suggestion becomes used."""
    try:
        from . import research

        research.on_clipped(conn, source.sha256)
    except Exception:  # noqa: BLE001
        pass


def _read_stage(job_dir: Path, name: str) -> dict:
    env = json.loads((job_dir / f"{name}.json").read_text(encoding="utf-8"))
    return env.get("data", env)


class SourceVerdict(RuntimeError):
    """A verdict about the footage itself, not a render fault: retrying or self-healing will not help."""


class NoSpeech(SourceVerdict):
    """publikclip found no dialogue in the source: the footage cannot be clipped, retrying or healing will not help."""


def _last_parens_text(msg: str) -> tuple[bool, str]:
    stack: list[int] = []
    last = ""
    found = False
    for i, ch in enumerate(msg):
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            start = stack.pop()
            last = msg[start + 1 : i]
            found = True
    return found, last.strip() if found else ""


def _parse_reject_counts(inner: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not inner:
        return counts
    for item in inner.split(";"):
        m = re.match(r"^clip\s+\d+\s*:\s*(.+)$", item.strip())
        if not m:
            continue
        tokens = [t for t in re.split(r"[,+\s]+", m.group(1).strip()) if t]
        if tokens and all(re.fullmatch(r"[a-z0-9_]*[a-z][a-z0-9_]*", t) for t in tokens):
            for code in dict.fromkeys(tokens):
                counts[code] = counts.get(code, 0) + 1
    return counts


class NoUsableClip(SourceVerdict):
    """publikclip rendered candidates but none passed the profile rules (for example originality_two_layer_share)."""

    def __init__(self, msg: str = "") -> None:
        super().__init__(msg)
        found, inner = _last_parens_text(str(msg or ""))
        self.reason = inner or "no clip passed the profile rules"
        self.counts = _parse_reject_counts(inner) if found else {}


_NO_USABLE_CLIP_MARKERS = ("no clip passed the profile rules", "no music clip passed the profile rules")


def pipeline_env(base: dict) -> dict:
    """Env for the publikclip child: a copy of base plus the Hugging Face no-symlink switches (Windows without
    Developer Mode fails model loading with WinError 1314). Everything else is left untouched."""
    env = dict(base)
    env["HF_HUB_DISABLE_SYMLINKS"] = "1"
    env["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    return env


def _record_bot_job(cfg: Config, job_id: str | None, conn: Any = None) -> None:
    """Persist bot ownership of a publikclip job folder as soon as the job event arrives."""
    jid = str(job_id or "").strip()
    if not jid:
        return
    if conn is not None:
        try:
            db.record_bot_job(conn, jid)
            return
        except Exception:  # noqa: BLE001
            pass
    if getattr(cfg, "db_path", None) is None:
        return
    c = None
    try:
        c = db.connect(cfg)
        db.record_bot_job(c, jid)
    except Exception:  # noqa: BLE001
        pass
    finally:
        if c is not None:
            c.close()


def _run_pipeline(cfg: Config, source: Source, options_file: Path) -> tuple[Path, dict]:
    cmd = [
        _uv(), "run", "publikclip", "--jsonl", "run", str(source.path),
        "--profile", "autoclip", "--llm", cfg.llm_mode, "--autoclip-config", str(options_file),
    ]
    log_event(cfg, STAGE, msg="pipeline start", cmd=cmd)
    run_env = pipeline_env(dict(os.environ))
    if getattr(cfg, "publikclip_home", None):
        run_env["PUBLIKCLIP_HOME"] = str(cfg.publikclip_home)
    proc = subprocess.Popen(
        cmd, cwd=str(pipeline_dir(cfg)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=run_env, text=True, encoding="utf-8", errors="replace",
    )
    job_dir: Path | None = None
    job_id: str | None = None
    result: dict = {}
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("event")
            if kind == "job":
                job_dir = Path(ev["dir"])
                if ev.get("job_id"):
                    job_id = str(ev["job_id"]).strip() or None
                _record_bot_job(cfg, job_id or job_dir.name)
            elif kind == "result":
                result = ev
            elif kind == "progress" and ev.get("message") in ("done", "starting"):
                log_event(cfg, STAGE, msg=f"{ev.get('stage')}: {ev.get('message')}")
        code = proc.wait(timeout=float(cfg.settings.get("clip_timeout_s", 4 * 3600)))
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("publikclip timed out")
    if job_dir is None:
        raise RuntimeError(f"publikclip printed no job event (exit {code})")
    if code != 0 or not result.get("ok"):
        msg = f"publikclip failed: {result.get('error') or f'exit {code}'}"
        low = msg.lower()
        if any(m in low for m in SOURCE_VERDICT_MARKERS):
            raise NoSpeech(msg)  # a verdict about the footage (no speech, no audio, nothing scoreable, or no candidate moments), not a render fault
        if any(m in msg for m in _NO_USABLE_CLIP_MARKERS):
            raise NoUsableClip(msg)  # likewise: this footage yields nothing that passes the rules
        raise RuntimeError(msg)
    if job_id and not result.get("job_id"):
        result = {**result, "job_id": job_id}
    return job_dir, result


def _clip_id(source: Source, entry: dict, warmup: bool = False) -> str:
    """One id per footage and segments. A warm-up gets its own: the same file may be a campaign's source too."""
    key = json.dumps([source.sha256, [(s["start"], s["end"]) for s in entry.get("segments", [])], *(["warmup"] if warmup else [])])
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _existing(conn, source: Source, campaign: Campaign) -> list:
    rows = conn.execute(
        "SELECT json, status FROM clips WHERE source_sha256=? AND campaign_id=? ORDER BY score DESC",
        (source.sha256, campaign.id),
    ).fetchall()
    return rows


def caption_for_entry(entry: dict, clip_score: dict, campaign: Campaign, platform: str, niche: str = "") -> dict[str, Any]:
    """The whole clip-time caption job for one rendered clip: `_topical_from`, then `build_caption` with the music
    and artist-tag arguments a music clip needs. The clip stage uses this single path."""
    hook, tags = _topical_from(entry, clip_score, campaign)
    music = is_music_clip(clip_score, clip_score.get("summary", ""))
    artist_tags = track_tags(track_label_of(entry)) if music and not podcast_campaign(campaign) else []
    return build_caption(campaign, hook, tags, platform, niche, music=music, exempt_tags=artist_tags)


def _topical_from(entry: dict, clip_score: dict, campaign: Campaign) -> tuple[str, list[str]]:
    """(hook line, topical tag candidates). The tags come from the campaign's niche, never from words of the hook.
    A music clip gets the overlay and track line and the artist and song tags first (see `music_line`)."""
    summary = _clean_sentence(clip_score.get("summary", ""))
    lane = nichemod.campaign_lane(campaign)
    spoken = nichemod.is_spoken_campaign(campaign)
    spoken_tags = nichemod.spoken_tags_for(campaign)
    lane_tags = list(nichemod.SHOPPING_TAGS) if nichemod.is_shopping_campaign(campaign) else (
        [] if lane == nichemod.GENERAL else nichemod.default_tags(lane)
    )
    if is_music_clip(clip_score, summary):
        label = track_label_of(entry)
        hook = music_line(label, _overlay_of(entry), campaign)
        if podcast_campaign(campaign):
            return hook, (spoken_tags if spoken else lane_tags)
        return hook, track_tags(label) + [t for t in nichemod.default_tags("music") if not _PODCAST_TAG.search(t)]
    overlay_text = _overlay_of(entry)
    if (entry.get("finished_edit") is True or entry.get("text_from_frames") is True) and overlay_text:
        # the texts written from the frames say what the video is; the scoring summary only heard its sound
        extra = _clean_sentence((entry.get("context_card") or {}).get("text", ""))
        first = overlay_text.rstrip(" .") + ("" if overlay_text.rstrip().endswith(("?", "!")) else ".")
        return f"{first} {extra}".strip(), lane_tags
    quote_hook = _clean_sentence(
        clip_score.get("hook") or clip_score.get("hook_line") or clip_score.get("quote") or clip_score.get("key_quote") or ""
    )
    fallback_hook = overlay_text or quote_hook
    if summary and is_third_person_summary(summary):
        summary = rewrite_third_person_summary(summary, overlay=fallback_hook)
    card = _clean_sentence((entry.get("context_card") or {}).get("text", ""))
    if card and is_third_person_summary(card):
        card = rewrite_third_person_summary(card, overlay=fallback_hook)
    hook = tidy_line(summary or card or _clean_sentence(campaign.title))
    if spoken:
        return hook, spoken_tags
    return hook, lane_tags


def write_evidence(
    clip_path: Path,
    rec: ClipRecord,
    source: Source,
    entry: dict,
    mode: str = "",
    *,
    clip_context: dict[str, Any] | None = None,
) -> Path:
    """`<clip>.evidence.json` next to the mp4: the per-clip originality evidence the
    pipeline recorded (`mode` is the clip score mode, "music" for music video clips; layers, VO script, hook archetype, added-value seconds and ratio,
    variety fields, hashes). The post stage copies it to evidence/<post_id>.json."""
    ev = dict(entry.get("evidence") or {})
    ev.update(
        {
            "clip_id": rec.id,
            "source_sha256": source.sha256,
            "source_path": str(source.path),
            "campaign_id": rec.campaign_id,
            "caption_preset": rec.caption_preset,
            "card_style": rec.card_style,
            "track_label": track_label_of(entry),
            "hook_overlay_text": _overlay_of(entry),
            "mode": str(mode or ""),
        }
    )
    if clip_context:
        ev["target_accounts"] = clip_context.get("target_accounts") or []
        ev["allowed_sources"] = clip_context.get("allowed_sources") or {}
        ev["source_origin_url"] = clip_context.get("source_origin_url") or ""
    out = clip_path.with_suffix(".evidence.json")
    out.write_text(json.dumps(ev, indent=1, default=str), encoding="utf-8")
    return out


def _drop_job_dir(cfg: Config, job_dir: Path) -> None:
    """Delete the publikclip job dir after a successful run, only when it sits inside a directory named `jobs`.
    A failed run never gets here (error.txt stays for debugging; janitor rule d removes it later)."""
    try:
        resolved = Path(job_dir).resolve()
        if resolved.name and any(part.lower() == "jobs" for part in resolved.parts[:-1]) and resolved.is_dir():
            shutil.rmtree(resolved, ignore_errors=True)
            log_event(cfg, STAGE, msg="job dir removed", job_dir=str(resolved))
    except Exception:  # noqa: BLE001  (cleanup never fails a clip run)
        pass


def effective_clip_score(score: float, duration_s: float) -> float:
    """Duration-aware ranking score for posting selection: crisp 15-45s high-retention clips are
    prioritized over sluggish 55s+ rambling clips. Unknown duration (<= 0) returns score unchanged."""
    s = float(score or 0.0)
    d = float(duration_s or 0.0)
    if d <= 0.0:
        return s
    if 15.0 <= d <= 45.0:
        return round(s * 1.08, 4)
    if d >= 55.0:
        return round(s * 0.85, 4)
    if d < 15.0:
        return round(s * 0.92, 4)
    return round(s, 4)


def subtitle_qc_failure(render: dict[str, Any], entry: dict[str, Any], clip_score: dict[str, Any]) -> str | None:
    """Hard post-render subtitle & visual QC gate for spoken clips.

    Returns an exclude_reason when a spoken clip must be blocked from `status="ready"`, or None if it passes.
    Music and action clips are exempt; a finished vertical edit brings its own captions, so it only skips
    the check for captions of ours. Backward-compatible with minimal test fixtures whose render.json omits
    `captions_burned`, `cap_dialogue_count`, and `qc`.
    """
    mode = str(entry.get("mode") or clip_score.get("mode") or "").strip().lower()
    if mode in ("music", "action"):
        return None
    if "captions_burned" in entry:
        burned = entry.get("captions_burned")
    elif "captions_burned" in render:
        burned = render.get("captions_burned")
    else:
        burned = None
    if burned is False:
        return "qc_captions_not_burned"
    if entry.get("finished_edit") is not True and entry.get("cap_dialogue_count") == 0:
        return "qc_zero_cap_dialogues"
    qc = entry.get("qc")
    if isinstance(qc, dict) and (qc.get("ok") is False or qc.get("passed") is False):
        reasons = qc.get("reasons") or qc.get("errors") or qc.get("reason") or "failed"
        if isinstance(reasons, list):
            detail = ",".join(str(r).strip() for r in reasons if str(r).strip()) or "failed"
        else:
            detail = str(reasons).strip() or "failed"
        return f"qc_visual_failed:{detail}"
    return None


def run(
    conn,
    cfg: Config,
    source: Source,
    campaign: Campaign,
    *,
    target_accounts: list[Any] | None = None,
) -> list[ClipRecord]:
    """Clip one source for one campaign. Returns the clips ready to post (best first)."""
    done = _existing(conn, source, campaign)
    if done:
        # Idempotent: this footage was already clipped for this campaign (rows of any status).
        log_event(cfg, STAGE, msg="already clipped", source=source.sha256, clips=len(done))
        _research_used(conn, source)
        return [ClipRecord.from_json(r["json"]) for r in done if r["status"] == "ready"]

    cfg.ensure_dirs()
    work = cfg.clip_jobs_dir / source.sha256[:16]
    work.mkdir(parents=True, exist_ok=True)
    options_file = work / "autoclip_options.json"
    opts = build_options(conn, cfg, campaign, source, target_accounts=target_accounts)
    options_file.write_text(json.dumps(opts, indent=1), encoding="utf-8")
    clip_context = {
        "target_accounts": opts.get("target_accounts") or [],
        "allowed_sources": opts.get("allowed_sources") or {},
        "source_origin_url": opts.get("source_origin_url") or "",
    }

    job_dir, pipe_result = _run_pipeline(cfg, source, options_file)
    job_id = str((pipe_result or {}).get("job_id") or job_dir.name).strip() or None
    if job_id:
        _record_bot_job(cfg, job_id, conn=conn)
    render = _read_stage(job_dir, "render")
    score = _read_stage(job_dir, "score")
    score_clips = score.get("clips", [])

    platforms = [p.lower() for p in campaign.platforms]
    platform = "instagram" if ("instagram" in platforms or not platforms) else platforms[0]
    out_dir = cfg.clips_dir / campaign.id
    out_dir.mkdir(parents=True, exist_ok=True)

    entries, dropped = split_entries(list(render.get("outputs", [])), campaign, score_clips)
    if dropped:
        log_event(
            cfg, STAGE, msg="music-path clips dropped: campaign kind is not music",
            campaign_id=campaign.id, source=source.sha256, source_id=source.sha256, count=len(dropped),
        )
        if not entries:
            _drop_job_dir(cfg, job_dir)  # nothing is kept: the pipeline's scratch is not needed
            raise NoSpeech("no dialogue for this campaign: every clip of this source is a music-path clip")

    ready: list[ClipRecord] = []
    for entry in entries:
        idx = int(entry["clip"])
        clip_score = score_clips[idx] if 0 <= idx < len(score_clips) else {}
        cap = caption_for_entry(entry, clip_score, campaign, platform, nichemod.campaign_lane(campaign))
        cid = _clip_id(source, dict(entry, segments=[]) if entry.get("segments") is None else entry,
                       warmup=campaign.source == "warmup")
        dest = out_dir / f"{cid}.mp4"
        shutil.copy2(entry["path"], dest)
        rec = ClipRecord(
            id=cid,
            campaign_id=campaign.id,
            source_sha256=source.sha256,
            path=str(dest),
            duration_s=float(entry.get("duration", 0.0)),
            score=float(entry.get("score", 0.0)),
            best_platform=str(entry.get("best_platform") or ""),
            originality=list(entry.get("originality") or []),
            caption_preset=str(entry.get("caption_preset") or ""),
            card_style=str(entry.get("card_style") or ""),
            phash=str(entry.get("phash") or ""),
            caption_text=cap["caption"],
            hashtags=cap["hashtags"],
            title=cap["title"],
            hook_archetype=str(entry.get("hook_archetype") or ""),
            segments=[{"start": float(s["start"]), "end": float(s["end"])} for s in (entry.get("segments") or [])
                      if isinstance(s, dict) and "start" in s and "end" in s],
            job_id=job_id,
            clip_index=idx,
        )
        excluded = bool(entry.get("excluded"))
        exclude_reason = entry.get("exclude_reason")
        if not excluded:
            qc_reason = subtitle_qc_failure(render, entry, clip_score)
            if qc_reason:
                excluded = True
                exclude_reason = qc_reason
                entry = {**entry, "excluded": True, "exclude_reason": qc_reason}
        write_evidence(dest, rec, source, entry, mode=str(clip_score.get("mode") or ""), clip_context=clip_context)
        db.save_clip(conn, rec, status="excluded" if excluded else "ready")
        log_event(
            cfg, STAGE, msg="clip excluded" if excluded else "clip ready", clip=cid,
            reason=exclude_reason, score=rec.score, originality=rec.originality,
        )
        if not excluded:
            ready.append(rec)
    ready.sort(key=lambda c: effective_clip_score(c.score, c.duration_s), reverse=True)
    keep_ed = bool(getattr(cfg, "keep_editable", True))
    clips_cfg = (getattr(cfg, "settings", None) or {}).get("clips")
    if isinstance(clips_cfg, dict) and "keep_editable" in clips_cfg and keep_ed is True:
        v = clips_cfg["keep_editable"]
        keep_ed = v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off")
    if not (keep_ed and ready):
        _drop_job_dir(cfg, job_dir)  # keep_editable is off or no ready clip was kept: drop pipeline scratch
    _research_used(conn, source)
    return ready
