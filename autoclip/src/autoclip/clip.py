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

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from . import joinpolicy, briefjudge, campaignlogo, captioncheck, clipsterbrief, db, disclosure, episodes, fetch, mild_words, niche as nichemod, picture_qc, picture_rules, requirements
from .config import BANNED_HASHTAGS, BOT_WORK_MARKER, DISCLOSURE_TAGS, Config, configured_llm, load, log_event
from .post.lines import contains_text, is_truncated_summary, rewrite_third_person_summary, tidy_line, viewer_line, whole_title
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


def _title(hook: str, campaign: Campaign, *, music: bool = False) -> str:
    raw_hook = _clean_sentence(hook)
    cleaned_hook = "" if (not music and is_truncated_summary(raw_hook)) else rewrite_third_person_summary(raw_hook)
    base = cleaned_hook or _clean_sentence(campaign.title) or "Clip"
    if not music:
        base = whole_title(cleaned_hook, TITLE_MAX) or whole_title(_clean_sentence(campaign.title), TITLE_MAX) or "Clip"
    base = base.rstrip(".!?,;: ")
    if base.isupper():
        base = base.capitalize()
    # Restore natural proper-noun casing for exact artist/song names (never lowercase "Travis Scott" or song titles).
    try:
        from . import compliance as _comp
        _mr = _comp.extract_campaign_rules(campaign)
        for _exact in (*(_mr.get("keep_exact") or ()), _mr.get("artist") or "", _mr.get("focus_subject") or ""):
            _ex = str(_exact or "").strip()
            if _ex and not _ex.isupper():
                base = re.sub(re.escape(_ex), lambda _m, _rep=_ex: _rep, base, flags=re.I)
    except Exception:
        pass
    if music and len(base) > TITLE_MAX:
        cut = base[:TITLE_MAX]
        sp = cut.rfind(" ")
        base = cut[:sp] if sp > 20 else cut
    return base.strip(" ,;:-") or "Clip"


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
    exempt_tags: list[str] | None = None, *, rules_text: str = "", disclose: bool = True, episode_url: str = "",
    checked_title: str = "",
) -> dict[str, Any]:
    """Caption, hashtags and title for one clip, applying the campaign caption rules.

    * the paid disclosure and plain-language `hook` come first, then required mentions and tags
    * every campaign `required_tags` / `required_mentions` entry is present, but only one of the disclosure tags
      (#ad, #advertisement, #sponsored) on paid posts, unless the campaign forbids adding it
    * 3 to 5 topical hashtags from `tags`; when fewer than 3 good ones are given the list is topped up from the
      default tags of the posting account's `niche` (else of the campaign's own niche), never from words of the
      hook or the campaign title; never a tag of another niche, never #fyp, #reels, #explore (nor the other banned tags); on Instagram the whole
      caption stays at 5 hashtags unless the required tags alone already exceed that
    * title under 70 characters, no hashtags, no em dashes
    * `music` (a music video clip): no podcast or interview tags from any source, unless the campaign is about a podcast
    * `exempt_tags` (a music clip's artist and song tags): skip the niche fit and podcast checks; banned tags and the
      caps still apply

    * `checked_title` (with `hook` the checked line, CQ1): both are used as they are, without rewriting

    Returns {"caption": str, "hashtags": [required + topical, with '#'], "title": str}.
    """
    paid = disclose and disclosure.paid(campaign)
    if paid:
        hook = disclosure.strip_tags(hook or "")
    raw_hook = _clean_sentence(hook)
    line = str(hook).strip() if checked_title else (rewrite_third_person_summary(raw_hook) or _clean_sentence(campaign.title))
    if is_placeholder(line):
        line = music_line("", "", campaign)  # the engine's placeholder is never a caption
    from . import compliance as _comp
    camp_rules = _comp.extract_campaign_rules(campaign, rules_text)
    focus_subject = str(camp_rules.get("focus_subject") or "").strip()
    if focus_subject and focus_subject.lower() not in line.lower():
        song_t = str(camp_rules.get("song_title") or "").strip()
        if song_t and song_t.lower() not in line.lower():
            line = f"{focus_subject} - {song_t}. {line}"
        else:
            line = f"{focus_subject}: {line}"
    keep_exact = disclosure.keep_exact_of(campaign, platform, rules_text)
    line = mild_words.mask_text(line if checked_title else tidy_line(line), keep_exact=keep_exact)  # first line and title end on a complete thought
    for _exact in (*keep_exact, str(camp_rules.get("artist") or ""), focus_subject):
        _ex = str(_exact or "").strip()
        if _ex and not _ex.isupper():
            line = re.sub(re.escape(_ex), lambda _m, _rep=_ex: _rep, line, flags=re.I)
    no_podcast = music and not podcast_campaign(campaign)
    spoken_non_music = nichemod.is_spoken_campaign(campaign)
    exempt = {_tag(t) for t in exempt_tags or []} - {""}
    never = set(nichemod.WARMUP_NEVER_TAGS) if campaign.source == "warmup" else set()  # from any source (PSR1)
    required: list[str] = []
    for t in campaign.required_tags or []:
        n = _tag(t, keep_case=True)
        if n and n.lower() not in never and n.lower() not in {r.lower() for r in required}:
            required.append(n)
    disc_set = disclosure.accepted_tags(campaign)
    disclosures = [r for r in required if r.lower() in disc_set]
    if disclosures:  # they all say the same thing: one stays, #ad when it is among them
        keep = next((r for r in disclosures if r.lower() == "#ad"), disclosures[0])
        required = [r for r in required if r == keep or r not in disclosures]
    label = disclosure.text_tag(campaign, rules_text) if paid else ""
    req_low = {r.lower() for r in required}
    extra = [label] if label and not disclosures and label.lower() not in req_low else []
    mentions: list[str] = []
    for m in campaign.required_mentions or []:
        n = _mention(m)
        if n and n.lower() not in {x.lower() for x in mentions}:
            mentions.append(n)

    taken = req_low | NEVER_TAGS | never | (disc_set if disclosures or paid else set())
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
            if n and n not in taken and n not in candidates and fits and not mild_words.has_masked_word(_tag(t, keep_case=True), keep_exact=keep_exact):
                candidates.append(n)
    if str(platform).lower() in ("instagram", "reels", "ig"):
        floor = 0 if paid else TOPICAL_MIN
        want = max(floor, min(TOPICAL_MAX, IG_HASHTAG_CAP - len(required) - len(extra)))
    else:
        want = TOPICAL_MAX
    forbids = disclosure.forbids_extra(campaign, rules_text)
    topical = [] if forbids else candidates[:want]

    all_tags: list[str] = []
    seen_tags: set[str] = set()
    for t in required + topical + extra:
        tl = t.lower()
        if tl not in seen_tags:
            seen_tags.add(tl)
            all_tags.append(t)
    tail = "\n".join(x for x in (" ".join(mentions), " ".join(all_tags)) if x)
    demands = picture_rules.read(f"{campaign.brief_text}\n{rules_text}", campaign.title)
    credit = f"Credit: {demands.show_name}" if demands.caption_credit and demands.show_name else ""
    episode = f"Full episode: {episode_url}" if demands.episode_link and episode_url and episode_url not in line else ""
    caption = "\n\n".join(x for x in (line, "\n".join(x for x in (credit, episode) if x), tail) if x)
    if paid:
        caption = disclosure.generated_text(caption, campaign, platform, rules_text)
        visible = {m[0].lower() for m in disclosure.HASHTAG.finditer(caption)}
        all_tags = [t for t in all_tags if t.lower() in visible]
        line = disclosure.strip_tags(line, campaign)
    else:
        caption = mild_words.mask_text(caption, keep_exact=keep_exact)
    title_source = "" if (not music and is_truncated_summary(raw_hook)) else line
    if forbids:
        title_source = re.sub(r"\s*#\w+", "", title_source).strip()
    title = checked_title or _title(title_source, campaign, music=music)
    final_title = mild_words.mask_text(title, keep_exact=keep_exact)
    return {"caption": caption.strip(), "hashtags": all_tags, "title": final_title}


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

def engine_option_names(cfg: Config) -> set[str] | None:
    """Field names of AutoclipOptions in the configured publikclip checkout, or None when unreadable (never raises)."""
    try:
        opt_file = pipeline_dir(cfg) / "publikclip_pipeline" / "autoclip_profile" / "options.py"
        tree = ast.parse(opt_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "AutoclipOptions":
            names: set[str] = set()
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    names.add(stmt.target.id)
            return names
    return None


def missing_hook_options(cfg: Config, campaign: Campaign, rules_text: str = "") -> list[str]:
    """Required hook options this campaign demands that the configured engine checkout does not know (VY12)."""
    req_hooks, must_contain = requirements.on_screen_hook_rules(campaign, rules_text)
    needed = (["required_hooks"] if req_hooks else []) + (["hook_must_contain"] if must_contain else [])
    if not needed:
        return []
    known = engine_option_names(cfg)
    if known is None:
        return needed
    return [k for k in needed if k not in known]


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


def _credit_text(campaign: Campaign, demands: picture_rules.Demands) -> str:
    if demands.picture_fill and demands.caption_credit and demands.show_name:
        return f"Clip from {demands.show_name}"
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

    facts: dict[str, Any] = {}
    if source is not None and conn is not None:
        try:
            from . import research

            raw_origin = research.origin_url(conn, source.sha256)
            if raw_origin:
                origin = _clean_source_url(raw_origin)
        except Exception:  # noqa: BLE001
            pass
        facts = source_facts(conn, source.sha256)
        if not origin and facts.get("vod_url"):
            origin = _clean_source_url(str(facts["vod_url"]))

    out_allowed: dict[str, Any] = {
        "channels": channels,
        "source_urls": source_urls,
        "playlist_ids": sorted(playlist_ids),
        "source_origin_url": origin,
    }
    if facts:
        out_allowed["source_facts"] = facts
    return out_allowed


def logical_source_id(conn: Any, sha256: str) -> str:
    """Logical source identifier for duplicate detection and clip ids (TV7): returns vod_source_id for VOD stretches,
    otherwise the file sha256."""
    sha = str(sha256 or "").strip()
    if not sha or conn is None:
        return sha
    try:
        meta = fetch.source_meta(conn, sha)
    except Exception:  # noqa: BLE001
        meta = None
    if isinstance(meta, dict):
        vid = str(meta.get("vod_source_id") or "").strip()
        if vid:
            return vid
    return sha


def source_offset_s(conn: Any, sha256: str) -> float:
    """Start offset in seconds on the original VOD timeline for a downloaded stretch, or 0.0 (TV7)."""
    sha = str(sha256 or "").strip()
    if not sha or conn is None:
        return 0.0
    try:
        meta = fetch.source_meta(conn, sha)
    except Exception:  # noqa: BLE001
        meta = None
    if isinstance(meta, dict) and meta.get("vod_offset_s") is not None:
        try:
            off = float(meta["vod_offset_s"])
            if off >= 0.0 and off < float("inf"):
                return off
        except (TypeError, ValueError):
            pass
    return 0.0


def source_facts(conn: Any, sha256: str) -> dict[str, Any]:
    """Structured factual metadata of a Twitch/Kick VOD stretch for evidence and caption context (TV7)."""
    sha = str(sha256 or "").strip()
    if not sha or conn is None:
        return {}
    try:
        meta = fetch.source_meta(conn, sha)
    except Exception:  # noqa: BLE001
        meta = None
    if not isinstance(meta, dict) or not meta.get("vod_source_id"):
        return {}
    return {
        "source_id": str(meta.get("vod_source_id") or ""),
        "platform": str(meta.get("platform") or ""),
        "channel": str(meta.get("channel") or ""),
        "channel_display": str(meta.get("channel_display") or meta.get("channel") or ""),
        "title": str(meta.get("title") or ""),
        "category": str(meta.get("category") or ""),
        "vod_url": str(meta.get("origin_url") or ""),
        "published_at": str(meta.get("published_at") or ""),
        "stretch_start_s": float(meta.get("vod_offset_s") or 0.0),
        "stretch_end_s": float(meta.get("vod_end_s") or 0.0),
        "vod_duration_s": float(meta.get("vod_duration_s") or 0.0),
    }


def shift_segments(raw_segments: Any, offset_s: float) -> list[dict[str, float]]:
    """Shift slice-local segments by `+ offset_s` onto the original VOD timeline (TV7)."""
    delta = float(offset_s or 0.0)
    out: list[dict[str, float]] = []
    for s in raw_segments or []:
        if isinstance(s, dict) and "start" in s and "end" in s:
            out.append({
                "start": round(float(s["start"]) + delta, 3),
                "end": round(float(s["end"]) + delta, 3),
            })
    return out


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
    facts = allowed_sources.get("source_facts")
    if isinstance(facts, dict) and facts:
        parts = []
        if facts.get("channel_display") or facts.get("channel"):
            parts.append(f"creator={facts.get('channel_display') or facts.get('channel')}")
        if facts.get("platform"):
            parts.append(f"platform={facts['platform']}")
        if facts.get("title"):
            parts.append(f"title={str(facts['title'])[:120]}")
        if facts.get("category"):
            parts.append(f"category={facts['category']}")
        if facts.get("stretch_end_s"):
            parts.append(f"vod_window={int(facts.get('stretch_start_s') or 0)}s-{int(facts['stretch_end_s'])}s")
        if parts:
            lines.append("Source facts: " + "; ".join(parts))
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


def _apply_quality(conn, cfg: Config, opts: dict[str, Any], accounts: list[Any] | None) -> None:
    """Once posts have been read, the trait mix comes from how long people watched (PQ5, PQ6), in place of the mixes
    learned from dollars and views; until a trait is proven it stays on its default. Changes nothing on a fault."""
    try:
        from . import postquality

        platforms = sorted({str(getattr(a, "platform", "")).lower() for a in accounts or []} - {""})
        platform = "youtube" if "youtube" in platforms or not platforms else platforms[0]  # one set of options a job
        mix, live = postquality.option_mix(conn, cfg, platform, datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001  (PQ11)
        return
    if live:
        for key in ("bucket_weights", "hook_archetypes", "caption_presets", "caption_preset", "layout_wish"):
            opts.pop(key, None)
        opts.update(mix)
    elif mix.get("layout_wish"):  # the trial (PQ13) rides along with what was learned before
        opts["layout_wish"] = mix["layout_wish"]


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
    rules_text: str | None = None,
) -> dict[str, Any]:
    """The JSON handed to `--autoclip-config`."""
    from .loop import CLIP_BLOCKING_STATUSES, _extra_rules  # lazy: loop imports clip lazily, keep this import edge one-way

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
    own_src = logical_source_id(conn, own_sha) if own_sha else ""
    known_set: set[str] = set()
    for row in prior:
        row_sha = str(row["source_sha256"] or "")
        if own_src and (row_sha == own_sha or logical_source_id(conn, row_sha) == own_src):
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
    sf = campaign.score_factors if isinstance(campaign.score_factors, dict) else {}
    sf_in = sf.get("inputs") if isinstance(sf.get("inputs"), dict) else {}
    on_screen_text = str(sf.get("on_screen_text") or sf_in.get("on_screen_text") or "").strip()
    caption_guide = str(sf.get("caption_guidance") or sf_in.get("caption_guidance") or "").strip()
    guide_extras: list[str] = []
    if on_screen_text and on_screen_text not in base_brief:
        guide_extras.append(f"On-screen text: {on_screen_text}")
    if caption_guide and caption_guide not in base_brief:
        guide_extras.append(f"Caption rules: {caption_guide}")
    if guide_extras:
        base_brief = "\n\n".join(x for x in (base_brief, *guide_extras) if x)
    context_block = format_clip_context_block(resolved_accounts, allowed_sources)
    enriched_brief = f"{base_brief}\n\n{context_block}" if (base_brief and context_block) else (base_brief or context_block)
    if rules_text is None:
        rules_text = _extra_rules(conn, campaign)
    demands = picture_rules.read(f"{base_brief}\n{rules_text}", campaign.title)
    if clipsterbrief.applies(campaign):
        from .loop import campaign_checklist

        current = db.get_campaign(conn, campaign.id) or campaign
        rows = campaign_checklist(conn, current)
        instructions = briefjudge.maker_text([
            r for r in rows if r["category"] in {"guidance", "construction"} or r["kind"] == "dont"
        ])
        enriched_brief = "\n\n".join(part for part in (instructions, context_block) if part)
    opts: dict[str, Any] = {
        "title": campaign.title,
        "brief_text": enriched_brief,
        "niche": _account_niche(cfg, campaign, account=primary_account),
        "rotation_offset": int(prior_all),
        "known_phashes": known,
        "credit_text": _credit_text(campaign, demands),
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
        guide = rules_text.strip()
        if guide and not clipsterbrief.applies(campaign):  # Clipster's numbered guidance is already in the brief.
            opts["brief_text"] = f"{enriched_brief}\n\n[Campaign guide]\n{guide[:FINISHED_GUIDE_CHARS]}"
    r_opts = _research_options(conn, campaign, source)
    try:
        from . import postquality, research

        if not postquality.enabled(cfg):  # reference hooks as ranked, not outliers first
            r_opts["reference_hooks"] = research.reference_hooks(conn, campaign.id, limit=3, outliers_first=False)
    except Exception:  # noqa: BLE001
        pass
    if source is not None and conn is not None:
        smeta = fetch.source_meta(conn, source.sha256)
        if isinstance(smeta, dict) and isinstance(smeta.get("moment_hints"), list) and smeta["moment_hints"]:
            r_opts = {**r_opts, "moment_hints": [*(r_opts.get("moment_hints") or []), *smeta["moment_hints"]]}
    opts.update(r_opts)
    opts.update(_learned_options(conn, cfg))  # learning: bucket, hook and caption mix only (autoclip.learn)
    req_hooks, must_contain = requirements.on_screen_hook_rules(campaign, rules_text)
    if req_hooks:
        opts["required_hooks"] = req_hooks
        opts["hook_overlay"] = True
    if must_contain:
        opts["hook_must_contain"] = must_contain
        opts["hook_overlay"] = True
    if on_screen_text and re.search(
        r"\bhook\b[^.!?;]{0,35}\b(?:first|opening)\s+(?:\d+|three|few)\s+seconds?\b",
        on_screen_text,
        re.I,
    ):
        opts["hook_overlay"] = True
        opts["hook_first"] = True
    try:
        from . import rsi_loop

        rsi_opts = rsi_loop.rsi_option_overrides(conn, cfg, campaign, target_accounts=resolved_accounts)
        if rsi_opts:
            opts.update(rsi_opts)
    except Exception:
        pass
    _apply_quality(conn, cfg, opts, resolved_accounts)
    if demands.picture_fill:
        opts["picture_layout"] = "full"
        opts.pop("layout_wish", None)  # the campaign wins over what was learned (PQ13)
    if demands.hook_first:
        opts["hook_first"] = True
    if lo is not None:
        opts["min_length_s"] = lo
    if hi is not None:
        opts["max_length_s"] = hi
    # Wire structured brief machine rules (TS1-TS8) into engine options
    from . import compliance as _comp
    mrules = _comp.extract_campaign_rules(campaign, rules_text)
    if mrules.get("music_video"):
        opts["music_video"] = True
        opts.pop("layout_wish", None)
        opts["no_speech_fallback"] = "music"
        opts["niche_style"] = "music"
        opts["beat_cut"] = True
        opts["preserve_source_fps"] = True
        opts["info_card"] = False
        opts["progress_bar"] = False
        opts["visual_overlays"] = False
        opts["sfx"] = False
        opts["graphics"] = False
        opts["cutouts"] = False
        if not getattr(demands, "credit", None) and not opts.get("credit_text"):
            opts["credit_text"] = ""
    if mrules.get("artist"):
        opts["track_artist"] = mrules["artist"]
    if mrules.get("song_title"):
        opts["track_song"] = mrules["song_title"]
    if isinstance(mrules.get("focus_segment"), dict):
        if mrules["focus_segment"].get("start_s") is not None:
            opts["focus_start_s"] = float(mrules["focus_segment"]["start_s"])
        if mrules["focus_segment"].get("end_s") is not None:
            opts["focus_end_s"] = float(mrules["focus_segment"]["end_s"])
    if mrules.get("no_foreign_footage"):
        opts["no_foreign_footage"] = True
        opts["visual_overlays"] = False
        opts["graphics"] = False
        opts["cutouts"] = False
    if mrules.get("positive_only"):
        opts["positive_only"] = True
        negs = list(opts.get("wording_never") or [])
        for w in ("trash", "worst", "bad", "hate", "mid", "boring", "ruined", "flop", "overrated"):
            if w not in negs:
                negs.append(w)
        opts["wording_never"] = negs
    if mrules.get("focus_subject") and not opts.get("hook_must_contain"):
        opts["hook_must_contain"] = mrules["focus_subject"]
        opts["hook_overlay"] = True
    if mrules.get("keep_exact"):
        existing_exact = list(opts.get("keep_exact") or [])
        for ex in mrules["keep_exact"]:
            if ex not in existing_exact:
                existing_exact.append(ex)
        opts["keep_exact"] = existing_exact
    if disclosure.paid(campaign) and opts.get("music_video"):
        opts["paid_campaign"] = True
        prods = list(opts.get("product_names") or [])
        for pname in (mrules.get("song_title"), mrules.get("artist")):
            if pname and pname not in prods:
                prods.append(pname)
        opts["product_names"] = prods
        musts = list(opts.get("wording_must") or [])
        if mrules.get("focus_subject") and mrules["focus_subject"] not in musts:
            musts.append(mrules["focus_subject"])
        opts["wording_must"] = musts
    if getattr(campaign, "source", None) == "warmup":
        opts["keyword_callouts"] = False  # pop-up words are picked by length and emphasis, often without a meaning ("WELL")
    return opts


def _with_recipe(conn, cfg: Config, campaign: Campaign, source: Source, opts: dict) -> tuple[dict, str | None]:
    """A viral recipe applied on top of the campaign's options (VR9); without one the options are untouched."""
    try:
        from . import recipes

        return recipes.clip_options(conn, cfg, campaign, source, opts)
    except Exception as e:  # noqa: BLE001  (a recipe never stops clip making)
        log_event(cfg, STAGE, "warn", "recipes unavailable", error=repr(e)[:200])
        return opts, None


def _recipe_refusal(conn, cfg: Config, source: Source, campaign: Campaign, segments: list, overlay: str,
                    recipe_id: str | None) -> str | None:
    """VR10, VR11. A recipe clip that cannot be checked is not kept; any other clip goes on as before."""
    try:
        from . import recipes

        return recipes.refuse_clip(conn, source, campaign, segments, overlay, recipe_id)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "recipe check failed", error=repr(e)[:200])
        return "recipe: the clip could not be checked" if recipe_id else None


def _record_recipe(conn, cfg: Config, clip_id: str, recipe_id: str, campaign: Campaign, source: Source,
                   segments: list) -> None:
    try:
        from . import recipes

        recipes.record_use(conn, clip_id, recipe_id, campaign.id, recipes.video_key(conn, source.sha256), segments)
    except Exception as e:  # noqa: BLE001
        log_event(cfg, STAGE, "warn", "recipe use not recorded", clip=clip_id, error=repr(e)[:200])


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


# "no clip", "no music clip" and "no action clip" passed: whatever kind of clip the engine looked for.
_NO_USABLE_CLIP_MARKERS = ("clip passed the profile rules",)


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
    engine = configured_llm(load(cfg.home).settings) or cfg.llm_mode
    cmd = [
        _uv(), "run", "publikclip", "--jsonl", "run", str(source.path),
        "--profile", "autoclip", "--llm", engine, "--autoclip-config", str(options_file),
    ]
    log_event(cfg, STAGE, msg="pipeline start", cmd=cmd)
    run_env = pipeline_env({**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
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


def _clip_id(
    source: Source, entry: dict, warmup: bool = False, brief_key: tuple[str, ...] = (), *, source_id: str | None = None,
) -> str:
    """One id per footage and segments. A warm-up gets its own: the same file may be a campaign's source too."""
    sid = source_id or source.sha256
    key = json.dumps([sid, [(s["start"], s["end"]) for s in entry.get("segments", [])], *(["warmup"] if warmup else []), *brief_key])
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _existing(conn, source: Source, campaign: Campaign) -> list:
    rows = conn.execute(
        "SELECT json, status FROM clips WHERE source_sha256=? AND campaign_id=? ORDER BY score DESC",
        (source.sha256, campaign.id),
    ).fetchall()
    return rows


def caption_for_entry(entry: dict, clip_score: dict, campaign: Campaign, platform: str, niche: str = "", *,
                      rules_text: str = "", episode_url: str = "") -> dict[str, Any]:
    """The whole clip-time caption job for one rendered clip: `_topical_from`, then `build_caption` with the music
    and artist-tag arguments a music clip needs. The clip stage uses this single path."""
    hook, tags = _topical_from(entry, clip_score, campaign)
    music = is_music_clip(clip_score, clip_score.get("summary", ""))
    artist_tags = track_tags(track_label_of(entry)) if music and not podcast_campaign(campaign) else []
    return build_caption(campaign, hook, tags, platform, niche, music=music, exempt_tags=artist_tags,
                         rules_text=rules_text, episode_url=episode_url)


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
    spoken_hook = entry.get("spoken_hook") or {}
    quote_hook = _clean_sentence(spoken_hook.get("text") or clip_score.get("hook") or clip_score.get("hook_line")
                                 or clip_score.get("quote") or clip_score.get("key_quote") or "")
    fallback_hook = whole_title(overlay_text, TITLE_MAX) or whole_title(quote_hook, TITLE_MAX)
    summary = viewer_line(summary, overlay=fallback_hook)
    card = _clean_sentence((entry.get("context_card") or {}).get("text", ""))
    card = viewer_line(card, overlay=fallback_hook)
    hook = tidy_line(summary or card or _clean_sentence(campaign.title))
    if spoken:
        return hook, spoken_tags
    return hook, lane_tags


def _compute_clip_phash(video_path: Path) -> str:
    """Compute a perceptual hash of a middle frame of `video_path` after rendering/logo overlay; '' on failure."""
    import io as _io
    import imagehash
    from PIL import Image

    try:
        dur = campaignlogo._probe_video(video_path).get("duration_s") or 0.0
        ss = f"{max(0.0, dur / 2.0):.3f}"
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", ss, "-i", str(video_path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
            capture_output=True,
            timeout=20,
        )
        if res.returncode != 0 or not res.stdout:
            return ""
        with Image.open(_io.BytesIO(res.stdout)) as im:
            return str(imagehash.phash(im))
    except Exception:
        return ""


SUPPLIED_MAX_S = 180.0


def _supplied_render(source: Source, campaign: Campaign, rules_text: str) -> dict[str, Any] | None:
    """CR13: the render result for a finished video that is posted as it is (no engine, nothing drawn on it).
    None when this file is not one to post: a name the brief says to skip, not an upright short video, or a
    campaign that also wants a logo drawn."""
    path = Path(str(source.path))
    if any(n and n in path.name.lower() for n in requirements.skipped_names(campaign, rules_text)):
        return None
    if requirements.demands_logo(campaign, rules_text):
        return None
    try:
        probe = campaignlogo._probe_video(path)
        duration = float(probe.get("duration_s") or 0.0)
        upright = float(probe.get("height") or 0) > float(probe.get("width") or 0)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        return None
    if not upright or not 0.0 < duration <= SUPPLIED_MAX_S:
        return None
    return {"outputs": [{"clip": 0, "path": str(path), "duration": duration, "score": 50.0,
                         "segments": [{"start": 0.0, "end": duration}],
                         "finished_edit": True, "posted_unchanged": True}]}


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
    if isinstance(entry.get("cut_words"), str):
        ev["cut_words"] = entry["cut_words"]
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
    for key in ("picture_check", "episode_url", "exclude_reason", "logo", "clip_sha256", "clipster_brief_revision", "clipster_review", "brief_revision",
                "slice_segments", "posted_unchanged", "needs_you", "needs_you_details", "machine_rules"):
        if entry.get(key):
            ev[key] = entry[key]
    if clip_context:
        ev["target_accounts"] = clip_context.get("target_accounts") or []
        ev["allowed_sources"] = clip_context.get("allowed_sources") or {}
        ev["source_origin_url"] = clip_context.get("source_origin_url") or ""
        if clip_context.get("source_id"):
            ev["source_id"] = clip_context["source_id"]
        if clip_context.get("source_offset_s"):
            ev["source_offset_s"] = clip_context["source_offset_s"]
        if clip_context.get("source_facts"):
            ev["source_facts"] = clip_context["source_facts"]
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

def credit_problem(demands: picture_rules.Demands, caption: str, episode_url: str) -> str | None:
    """Verify required text after caption formatting, including when the uploader uses a manually set caption."""
    visible_words = re.sub(r"https?://\S+", "", caption)
    problems = []
    if demands.caption_credit and (not demands.show_name or not contains_text(visible_words, demands.show_name)):
        problems.append("Caption is missing the required show credit by name.")
    if demands.episode_link and (not episode_url or episode_url not in episodes.urls_in(caption)):
        problems.append("Caption is missing a verified link to the full episode.")
    return " ".join(problems) or None


def run(
    conn,
    cfg: Config,
    source: Source,
    campaign: Campaign,
    *,
    target_accounts: list[Any] | None = None,
) -> list[ClipRecord]:
    """Clip one source for one campaign. Returns the clips ready to post (best first)."""
    from . import approval_policy, fairrules, handcampaign, postquality
    from .loop import _extra_rules, _stored_evidence, campaign_block, campaign_checklist, campaign_unlisted

    current = db.get_campaign(conn, campaign.id) or campaign
    if campaign_unlisted(conn, current, datetime.now(timezone.utc)):
        log_event(cfg, STAGE, "warn", "campaign closed", campaign=campaign.id)
        return []
    if approval_policy.source_key(current.source) == "contentrewards" and not fairrules.marketplace_on(conn, current.source):
        log_event(cfg, STAGE, "warn", "marketplace off: contentrewards", campaign=current.id)
        return []
    if approval_policy.pasted_campaign(current):
        if why := handcampaign.work_stop(conn, cfg, current, datetime.now(timezone.utc)):
            log_event(cfg, STAGE, "warn", "Pasted campaign held", campaign=current.id, reason=why)
            return []
        campaign = current
    rules_text = _extra_rules(conn, campaign)
    if why := joinpolicy.block(conn, current, rules_text):
        log_event(cfg, STAGE, "warn", "clip held by policy", campaign=campaign.id, reason=why)
        return []
    brief_key = ()
    pasted_revision = handcampaign.revision(campaign, rules_text) if approval_policy.pasted_campaign(campaign) else ""
    artwork = None
    brief_rows = []
    if clipsterbrief.applies(campaign):
        current = db.get_campaign(conn, campaign.id) or campaign
        if why := campaign_block(conn, current, cfg=cfg):
            log_event(cfg, STAGE, "warn", "Clipster clip held", campaign=campaign.id, reason=why)
            return []
        brief_key = (current.id, clipsterbrief.revision(current, rules_text))
        artwork = clipsterbrief.visual(current, rules_text)
        brief_rows = campaign_checklist(conn, current)
    full_rules = f"{campaign.brief_text}\n{rules_text}"
    demands = picture_rules.read(full_rules, campaign.title)
    needs_caption_check = bool(demands.caption_credit or demands.episode_link)
    done = _existing(conn, source, campaign)
    if brief_key:
        done = [r for r in done
                if _stored_evidence(ClipRecord.from_json(r["json"])).get("clipster_brief_revision") == brief_key[1]]
    elif pasted_revision:
        done = [r for r in done
                if _stored_evidence(ClipRecord.from_json(r["json"])).get("brief_revision") == pasted_revision]
    if done:
        # Idempotent: this footage was already clipped for this campaign (rows of any status).
        log_event(cfg, STAGE, msg="already clipped", source=source.sha256, clips=len(done))
        _research_used(conn, source)
        return [ClipRecord.from_json(r["json"]) for r in done if r["status"] == "ready"]

    cfg.ensure_dirs()
    work = cfg.clip_jobs_dir / source.sha256[:16]
    try:
        work.mkdir()
    except FileExistsError:
        pass
    else:
        (work / BOT_WORK_MARKER).write_text(str(cfg.home.resolve()), encoding="utf-8")
    options_file = work / "autoclip_options.json"
    if missing_opts := missing_hook_options(cfg, campaign, rules_text):
        log_event(
            cfg, STAGE, "warn", "engine does not support required hook options",
            campaign=campaign.id, source=source.sha256, missing=missing_opts,
        )
        return []
    opts = build_options(conn, cfg, campaign, source, target_accounts=target_accounts, rules_text=rules_text)
    opts, recipe_id = _with_recipe(conn, cfg, campaign, source, opts)
    options_file.write_text(json.dumps(opts, indent=1), encoding="utf-8")
    src_id = logical_source_id(conn, source.sha256)
    offset_s = source_offset_s(conn, source.sha256)
    facts = source_facts(conn, source.sha256)
    clip_context = {
        "target_accounts": opts.get("target_accounts") or [],
        "allowed_sources": opts.get("allowed_sources") or {},
        "source_origin_url": opts.get("source_origin_url") or "",
        **({"source_id": src_id} if src_id != source.sha256 else {}),
        **({"source_offset_s": offset_s} if offset_s > 0.0 else {}),
        **({"source_facts": facts} if facts else {}),
    }

    if requirements.post_unchanged(campaign, rules_text):
        render = _supplied_render(source, campaign, rules_text)
        if render is None:
            log_event(cfg, STAGE, "warn", "supplied video not used", campaign=campaign.id, source=source.sha256)
            return []
        job_dir, job_id = work, None
        score = {"clips": [{"summary": re.sub(r"\[[^\]]*\]", "", campaign.title or "").strip()}]}
    else:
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

    episode_url = ""
    if demands.episode_link and entries:
        try:
            source_probe = _read_stage(job_dir, "ingest").get("probe") or {}
            source_duration = float(source_probe.get("duration_sec") or 0)
        except (OSError, TypeError, ValueError):
            source_duration = 0.0
        allowed = opts["allowed_sources"]
        episode_url = episodes.resolve(source.path, opts["source_origin_url"], campaign, demands.show_name,
                                       full_rules, allowed["channels"], source_duration=source_duration,
                                       source_urls=allowed["source_urls"])
    ready: list[ClipRecord] = []
    for entry in entries:
        idx = int(entry["clip"])
        clip_score = score_clips[idx] if 0 <= idx < len(score_clips) else {}
        pass_rules = rules_text if (needs_caption_check or disclosure.forbids_extra(campaign, rules_text)) else ""
        cap = caption_for_entry(entry, clip_score, campaign, platform, nichemod.campaign_lane(campaign),
                                rules_text=pass_rules, episode_url=episode_url)
        raw_segs = [
            {"start": float(s["start"]), "end": float(s["end"])}
            for s in (entry.get("segments") or [])
            if isinstance(s, dict) and "start" in s and "end" in s
        ]
        vod_segs = shift_segments(raw_segs, offset_s) if offset_s > 0.0 else raw_segs
        id_entry = {**entry, "segments": vod_segs}
        cid = _clip_id(source, id_entry, warmup=campaign.source == "warmup", brief_key=brief_key,
                       source_id=src_id if src_id != source.sha256 else None)
        dest = out_dir / f"{cid}.mp4"
        shutil.copy2(entry["path"], dest)
        campaign_problems = []
        entry = {
            **entry,
            "episode_url": episode_url,
            **({"slice_segments": raw_segs} if offset_s > 0.0 and raw_segs else {}),
        }
        if brief_key:
            entry["clipster_brief_revision"] = brief_key[1]
        if pasted_revision:
            entry["brief_revision"] = pasted_revision
        clip_phash = str(entry.get("phash") or "")
        if requirements.demands_logo(campaign, rules_text):
            logo_rec = campaignlogo.artwork_for_brief(conn, current if brief_key else campaign, rules_text)
            if logo_rec is None:
                campaign_problems.append(f"required campaign {artwork['item'] if artwork else 'logo'} is not stored")
            else:
                try:
                    logo_meta = campaignlogo.draw_logo(
                        dest,
                        Path(str(logo_rec["path"])),
                        brief_text=full_rules,
                        logo_sha256=str(logo_rec.get("sha256") or ""),
                        is_preplaced=bool(logo_rec.get("is_preplaced", False)) if not artwork
                        or artwork["position"] == "default" else False,
                        clip_meta=entry,
                        **({"placement_override": artwork["position"]} if artwork else {}),
                    )
                    entry["logo"] = logo_meta
                    entry["clip_sha256"] = logo_meta["clip_sha256"]
                    recomputed = _compute_clip_phash(dest)
                    if recomputed:
                        clip_phash = recomputed
                except Exception as exc:  # noqa: BLE001
                    campaign_problems.append(f"failed to draw campaign {artwork['item'] if artwork else 'logo'}: {exc}")
        if "clip_sha256" not in entry and dest.is_file():
            try:
                entry["clip_sha256"] = fetch.sha256_file(dest).lower()
            except OSError:
                pass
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
            phash=clip_phash,
            caption_text=cap["caption"],
            hashtags=cap["hashtags"],
            title=cap["title"],
            hook_archetype=str(entry.get("hook_archetype") or ""),
            layout=postquality.recorded_layout(entry) or "",
            segments=vod_segs,
            job_id=job_id,
            clip_index=idx,
        )
        cut_words = None
        if not (entry.get("excluded") or campaign_problems):
            cut_words = captioncheck.job_words(job_dir, raw_segs)
        if cut_words is not None:  # no stored words: the bot's pass over stored clips looks at the finished file
            rec = captioncheck.rewritten(
                conn, cfg, rec, campaign, words=cut_words,
                ev={"mode": str(clip_score.get("mode") or ""), "track_label": track_label_of(entry)})
            entry["cut_words"] = cut_words
            if rec.checked_line:
                captioncheck.log_change(cfg, {"clip_id": cid, "old_title": cap["title"], "new_title": rec.title,
                                              "old_caption": cap["caption"], "new_caption": rec.caption_text})
                cap = {**cap, "title": rec.title, "caption": rec.caption_text}
        if demands.picture_fill:
            entry["picture_check"] = picture_qc.measure(dest)
            if not entry["picture_check"]["passed"]:
                campaign_problems.append(entry["picture_check"]["reason"])
        if needs_caption_check:
            from .post import handed_text, paid_text

            if disclosure.paid(campaign):
                displayed, _ = paid_text(platform, cap["caption"], cap["hashtags"], None, campaign, rules_text)
            else:
                displayed, _ = handed_text(platform, cap["caption"], cap["hashtags"], None)
            if missing_credit := credit_problem(demands, displayed, episode_url):
                campaign_problems.append(missing_credit)
        if brief_key and (why := clipsterbrief.picture_problem(campaign, rules_text, dest)):
            campaign_problems.append(why)
        if hook_prob := requirements.hook_text_problem(_overlay_of(entry), campaign, rules_text):
            campaign_problems.append(hook_prob)
        if repeat := _recipe_refusal(conn, cfg, source, campaign, vod_segs, _overlay_of(entry), recipe_id):
            campaign_problems.append(repeat)
        excluded = bool(entry.get("excluded")) or bool(campaign_problems)
        exclude_reason = " ".join([*campaign_problems, *([entry["exclude_reason"]] if entry.get("exclude_reason") else [])]) or None
        if brief_key and not excluded:
            from .post import handed_text, paid_text
            from .loop import with_rules

            if disclosure.paid(campaign):
                displayed, title = paid_text(platform, cap["caption"], cap["hashtags"], None,
                                             with_rules(conn, campaign, platform), rules_text)
            else:
                displayed, title = handed_text(platform, cap["caption"], cap["hashtags"], None)
            proof, why = briefjudge.review(
                cfg, briefjudge.guidance(brief_rows, platform), dest, entry.get("clip_sha256", ""),
                displayed, title, clip_context["source_origin_url"], platform,
            )
            if why:
                excluded, exclude_reason = True, why
                campaign_problems.append(why)
            elif proof:
                entry["clipster_review"] = {platform: proof}
        if exclude_reason:
            entry.update(excluded=True, exclude_reason=exclude_reason)
        if not excluded:
            qc_reason = subtitle_qc_failure(render, entry, clip_score)
            if qc_reason:
                excluded = True
                exclude_reason = qc_reason
                entry = {**entry, "excluded": True, "exclude_reason": qc_reason}
        from . import compliance as _comp
        _ny_details = requirements.needs_you_instructions(campaign, rules_text)
        _mrules = _comp.extract_campaign_rules(campaign, rules_text)
        if _ny_details.get("flag"):
            entry = {**entry, "needs_you": _ny_details["flag"], "needs_you_details": _ny_details, "machine_rules": _mrules}
        else:
            entry = {**entry, "machine_rules": _mrules}
        write_evidence(dest, rec, source, entry, mode=str(clip_score.get("mode") or ""), clip_context=clip_context)
        db.save_clip(conn, rec, status="excluded" if excluded else "ready",
                     **({"exclude_reason": exclude_reason} if campaign_problems else {}))
        if recipe_id and not excluded:
            _record_recipe(conn, cfg, cid, recipe_id, campaign, source, vod_segs)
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
