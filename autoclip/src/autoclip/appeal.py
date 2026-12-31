"""Autonomous Content Rewards rejection appeals, evidence packs, verdicting, and rejection feedback loop.

Workflow:
  1. discover_rejections: find `submissions` with `cr_status='rejected'` and create one `appeals` row per submission.
  2. gather_evidence: build `<home>/appeals/<submission_id>/` with measured metrics, Studio analytics (read-only pace,
     never opening public watch pages), rule texts (campaign page vs linked doc), and the 5-file upload pack:
       - 1 multi-clip Studio PDF (<= 10 MB) covering every clip of ours on that campaign and account
       - 1 uncut screen recording (< 45 MB) when available
       - up to 3 screenshots of the rejected clip (<= 10 MB each)
  3. decide_verdict: classify into `strong`, `weak`, `do_not_appeal`, or `rule_not_on_campaign_page`.
     Missing data is never read as good. Missing paid-promotion disclosure is always listed as a risk.
  4. draft_appeal: template-based field draft <= 500 chars and full PDF letter <= 1,600 chars using measured numbers only, never answering an unmade
     accusation, mentioning only files actually in `upload_files`, never claiming a person made or posted the
     clip by hand, dropping whole blocks least-important first (never cutting mid-sentence), and including
     `settings.appeals.about` verbatim if configured.
  5. apply_rejection_feedback: store the rejection class and apply feedback for future clips, surfaced in status.
  6. send_appeal / auto-send: default `settings.appeals.mode = 'auto'` (a present but unknown value falls back
     to `'ask'`). Under `auto`, the very first appeal ever is always shown first; verdict `'strong'`, and
     `'rule_not_on_campaign_page'` when real Studio data proves organic views, may auto-send; `'weak'`,
     `'do_not_appeal'`, and verified-org rejections are never auto-sent; at most 1 appeal per day; inside
     30-day deadline; one appeal per submission; crash-resilient state write (`state='sending'`,
     `send_attempted_at`) committed BEFORE pressing "Start appeal".
  7. follow_outcomes: track pending appeals to `won` or `lost` with reason (defaulting to the real Content
     Rewards Support reader in `autoclip.appealread`).

Testable seams (all injectable into `run_stage`, `gather_evidence`, `send_appeal`, `follow_outcomes`):
  - `metrics_reader(submission_ctx) -> dict | None`
  - `studio_reader(submission_ctx, pack_dir) -> dict | None`
  - `all_clips_studio_reader(campaign_id, account_id, pack_dir) -> list[dict]`
  - `recorder(submission_ctx, pack_dir) -> Path | None`
  - `sender(appeal_ctx, draft, files, before_final_click) -> dict`
  - `outcome_reader(appeal_row) -> dict | None`
  - `notifier(cfg, appeal_row, reason) -> None`
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import mimetypes
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

from . import compliance, db, memberrules, rulelinks
from .config import DISCLOSURE_TAGS, Config, iso, load_accounts_yaml, log_event
from .post.browser import _OSFileLock

STAGE = "appeal"
CR_SUPPORT_URL = "https://contentrewards.com/c/support"

CATEGORIES = ("engagement", "brief_rule", "follower_req", "disclosure", "campaign_over", "no_reason", "other")
VERDICTS = ("strong", "weak", "do_not_appeal", "rule_not_on_campaign_page")
STATES = (
    "pending_evidence",
    "ready",
    "needs_review",
    "do_not_appeal",
    "skipped",
    "expired",
    "sending",
    "sent",
    "send_uncertain",
    "won",
    "lost",
)
ATTEMPTED_OR_FINAL_STATES = frozenset({"sending", "sent", "send_uncertain", "won", "lost"})

DRAFT_MAX_CHARS = 500
FULL_LETTER_MAX_CHARS = 1600
PDF_LETTER_MARKER = "Full Appeal Letter"
PDF_LETTER_POINTER = "The full explanation is on page 1 of the attached PDF."
MAX_UPLOAD_FILES = 5
MAX_PICTURES = 3
MAX_VIDEO_BYTES = 45 * 1024 * 1024  # target uncut recording < 45 MB (CR cap is 50 MB)
CR_VIDEO_HARD_LIMIT_BYTES = 50 * 1024 * 1024
MAX_OTHER_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_DEADLINE_DAYS = 30
DEFAULT_MAX_PER_DAY = 1

_T1_COUNTRIES = frozenset({
    "united states",
    "us",
    "usa",
    "united kingdom",
    "uk",
    "canada",
    "australia",
    "new zealand",
    "ireland",
    "germany",
    "netherlands",
    "sweden",
    "norway",
    "denmark",
    "switzerland",
})

_ORGANIC_YT_TRAFFIC_KEYS = frozenset({
    "shorts_feed",
    "youtube_search",
    "browse_features",
    "suggested_videos",
    "channel_pages",
    "notifications",
})


@dataclass(frozen=True)
class RuleQuote:
    id: str
    title: str
    source: str
    text: str
    url: str
    read_date: str
    note: str = ""


# Single source of truth for all platform rule quotes (exact text, source URL, date read).
RULE_QUOTES: dict[str, RuleQuote] = {
    "yt_shorts_views": RuleQuote(
        id="yt_shorts_views",
        title="YouTube Help: how Shorts views are counted",
        source="YouTube Help",
        text=(
            "Views will count the number of times a Short starts to play or replay, "
            "with no minimum watch time requirement."
        ),
        url="https://support.google.com/youtube/answer/10059070",
        read_date="2026-12-27",
    ),
    "yt_tv_coviews": RuleQuote(
        id="yt_tv_coviews",
        title="YouTube Help: TV co-views in public view counts",
        source="YouTube Help",
        text=(
            "Beginning November 2026, YouTube public view counts on video watch pages "
            "incorporate co-views by estimating the number of individual viewers watching "
            "together on TV screens."
        ),
        url="https://support.google.com/youtube/answer/12220281",
        read_date="2026-12-27",
        note=(
            "This YouTube Help note applies to video watch pages. "
            "YouTube Studio reports TV share as share of watch time, not share of views."
        ),
    ),
    "cr_rule_not_on_page": RuleQuote(
        id="cr_rule_not_on_page",
        title="Content Rewards: which rules a clip can be rejected for",
        source="Content Rewards",
        text="A rule that only lives in a chat or a separate document isn't a valid reason to reject.",
        url="https://contentrewards.com/articles/why-clips-get-rejected",
        read_date="2026-12-27",
    ),
}

CR_RULE_QUOTE = RULE_QUOTES["cr_rule_not_on_page"].text
YT_VIEWS_QUOTE = RULE_QUOTES["yt_shorts_views"].text
YT_COVIEW_QUOTE = RULE_QUOTES["yt_tv_coviews"].text
YT_VIEWS_BLOCK = f"YouTube counts views like this: \"{YT_VIEWS_QUOTE}\" So a Short can have many views and few likes."

# Exact thresholds for account comparison honesty (AP19).
COMPARISON_SAME_CAMPAIGN_MIN = 3
COMPARISON_MIN_CLIPS_FOR_PROOF = 2
COMPARISON_MAX_CLIPS = 12
COMPARISON_LIKE_RATE_MIN_RATIO = 0.50
COMPARISON_AVD_MIN_RATIO = 0.50
COMPARISON_STAYED_MAX_DROP_PP = 15.0
COMPARISON_SHORTS_FEED_MAX_DROP_PP = 15.0


@dataclass(frozen=True)
class AppealSettings:
    mode: str = "auto"  # auto | ask | off
    about: str = ""
    max_per_day: int = DEFAULT_MAX_PER_DAY
    deadline_days: int = DEFAULT_DEADLINE_DAYS
    record_video: bool = True


def get_settings(cfg: Config | Any) -> AppealSettings:
    """Read `settings.appeals` from Config.

    Mode defaults to `auto` when missing or unset (`None`). A present but unknown value
    falls back to `ask`.
    """
    raw_settings = getattr(cfg, "settings", None) or {}
    if isinstance(cfg, Config):
        # The loop holds its Config for the life of the worker. Honor app changes
        # to appeal settings without waiting for a worker restart.
        try:
            data = load_accounts_yaml(cfg.accounts_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        else:
            raw_settings = data.get("settings") if isinstance(data, dict) else None
    raw = raw_settings.get("appeals") if isinstance(raw_settings, dict) else None
    if not isinstance(raw, dict):
        return AppealSettings()
    if "mode" not in raw or raw.get("mode") is None:
        mode = "auto"
    else:
        raw_mode = raw.get("mode")
        mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) else ""
        if mode not in ("auto", "ask", "off"):
            mode = "ask"
    about = str(raw.get("about") or "").strip()
    try:
        max_per_day = max(1, int(raw.get("max_per_day", DEFAULT_MAX_PER_DAY)))
    except (TypeError, ValueError):
        max_per_day = DEFAULT_MAX_PER_DAY
    try:
        deadline_days = max(1, int(raw.get("deadline_days", DEFAULT_DEADLINE_DAYS)))
    except (TypeError, ValueError):
        deadline_days = DEFAULT_DEADLINE_DAYS
    rec = raw.get("record_video", True)
    record_video = rec if isinstance(rec, bool) else str(rec).strip().lower() not in ("0", "false", "no", "off")
    return AppealSettings(
        mode=mode,
        about=about,
        max_per_day=max_per_day,
        deadline_days=deadline_days,
        record_video=record_video,
    )


def _aware_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_iso(raw: Any) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(str(raw))
    except (ValueError, TypeError):
        return default


# ---- Rejection classification ------------------------------------------------------------------------

_DISCLOSURE_RE = re.compile(
    r"\b(?:paid\s*promot\w*|paid\s*partnership|disclos\w*|ftc|undisclosed|sponsored\s*label|ad\s*label)\b"
    r"|(?:#ad|#sponsored|#advertisement)\b",
    re.I,
)
_ENGAGEMENT_RE = re.compile(
    r"\b(?:engagement|fake\s*views?|bot(?:ted|s)?\s*views?|artificial\s*views?|suspicious\s*views?|"
    r"view[\s-]*to[\s-]*like|like[\s-]*to[\s-]*view|low\s*likes|inorganic|spam\s*views?|purchased\s*views?|"
    r"inflated\s*views?|engagement\s*rate)\b",
    re.I,
)
_FOLLOWER_RE = re.compile(
    r"\b(?:follower(?:s)?|subscriber(?:s)?|sub\s*count|account\s*size|min(?:imum)?\s*followers?|"
    r"min(?:imum)?\s*subs?(?:cribers?)?)\b",
    re.I,
)
_CAMPAIGN_OVER_RE = re.compile(
    r"\b(?:insufficient|not\s*enough|no\s*(?:more\s*|remaining\s*)?|out\s*of|ran\s*out\s*of|exceeded(?:\s*the)?)\s*(?:campaign\s*)?(?:budget|fund(?:s|ing)?)\b"
    r"|\b(?:budget|fund(?:s|ing)?|(?:pay\s*out|prize|reward|bonus|campaign)\s*(?:pool|pot))\s*(?:for\s*(?:this|the)\s*campaign\s*)?"
    r"(?:(?:is|are|was|were|got|has|have|had)\s*)?(?:been\s*)?(?:now\s*|already\s*)?(?:fully\s*|all\s*|completely\s*)?"
    r"(?:exhausted|depleted|used\s*up|spent|empty|r[au]n\s*(?:out|dry)|reached|gone)\b"
    r"|\bcampaign\s*(?:is\s*|was\s*|has\s*(?:been\s*)?)?(?:already\s*)?(?:ended|over|closed|finished|completed|cancell?ed|expired)\b",
    re.I,
)
_BRIEF_RULE_RE = re.compile(
    r"\b(?:brief|guideline|requirement|rule|hashtag|tag(?:ging|ged)?|mention|@|watermark|logo|duration|"
    r"length|too\s*short|too\s*long|caption|title|audio|sound|music|t1|tier\s*1|geograph\w*|country|"
    r"audience|quality|low\s*effort|duplicate|repost|stolen|copyright|negativity|collab|story\s*share|"
    r"bio|pinned\s*comment|wrong\s*(?:game|footage|clip|video|creator)|gta\s*5)\b",
    re.I,
)
_NO_REASON_RE = re.compile(
    r"^(?:none|n/?a|no\s*reason(?:\s*given|\s*provided)?|rejected|denied|-+|\.+|\s*)$",
    re.I,
)


def classify_rejection(note: str | None) -> str:
    """Classify a Content Rewards rejection note into one of CATEGORIES."""
    text = re.sub(r"\s+", " ", str(note or "")).strip()
    if not text or _NO_REASON_RE.match(text):
        return "no_reason"
    if _DISCLOSURE_RE.search(text):
        return "disclosure"
    if _ENGAGEMENT_RE.search(text):
        return "engagement"
    if _FOLLOWER_RE.search(text):
        return "follower_req"
    if _CAMPAIGN_OVER_RE.search(text):
        return "campaign_over"
    if _BRIEF_RULE_RE.search(text):
        return "brief_rule"
    return "other"


# ---- Paid-promotion disclosure & rule parsing --------------------------------------------------------

_TEXT_DISCLOSURE_RE = re.compile(
    r"(?:^|\s)(?:#ad|#advertisement|#sponsored)\b|\bpaid\s+(?:promotion|partnership|sponsorship)\b",
    re.I,
)


def has_paid_disclosure(
    caption: str = "",
    title: str = "",
    hashtags: Sequence[str] = (),
    paid_label: bool = False,
) -> bool:
    """True when the clip carries an explicit paid-promotion disclosure tag or platform label."""
    if paid_label:
        return True
    for tag in hashtags or ():
        norm = "#" + str(tag or "").strip().lstrip("#").lower()
        if norm in DISCLOSURE_TAGS:
            return True
    combined = f"{title or ''}\n{caption or ''}"
    return bool(_TEXT_DISCLOSURE_RE.search(combined))


_MIN_ENG_PATS = (
    re.compile(
        r"\b(?:min(?:imum)?|at\s+least|>=|reach(?:\s+a)?(?:\s+minimum(?:\s+of)?)?)\s*(\d+(?:\.\d+)?)\s*%\s*engagement\b",
        re.I,
    ),
    re.compile(
        r"\bengagement(?:\s+rate)?\s*(?:must\s+be|of|>=|at\s+least|minimum(?:\s+of)?)\s*(?:at\s+least\s+)?(\d+(?:\.\d+)?)\s*%",
        re.I,
    ),
    re.compile(
        r"\b(\d+(?:\.\d+)?)\s*%\s*(?:min(?:imum)?\s+)?engagement(?:\s+rate)?(?:\s+(?:minimum|min|required|to\s+be\s+approved))?\b",
        re.I,
    ),
)
_NEGATED_BEFORE_RE = re.compile(r"\b(?:no|not|without|never|don't|do\s+not)\s+$", re.I)


def parse_min_engagement_from_text(raw_text: str | None) -> float | None:
    """Extract a stated minimum engagement percentage (0 < pct <= 100) from rule text, or None."""
    return compliance.extract_min_engagement_pct(raw_text)


_T1_CLAUSE_RE = re.compile(
    r"\b(?:t1|tier\s*-?\s*1|us\s+audience|u\.?s\.?\s*/\s*uk|geograph\w*\s+(?:share|audience|views?))\b",
    re.I,
)
_T1_PCT_BEFORE_RE = re.compile(
    r"(?:(?:minimum|min\.?|at\s+least|>=|over|above|must\s+(?:be|have)|requires?)\s*(?:of\s*)?)?"
    r"(\d+(?:\.\d+)?)\s*%\+?\s*"
    r"(?:(?:of\s+)?(?:views?|viewers?|audience|traffic|watch\s*time)\s+(?:from|in)\s+)?"
    r"(?:t1|tier\s*-?\s*1|us\s+audience|u\.?s\.?\s*/\s*uk)",
    re.I,
)
_T1_PCT_AFTER_RE = re.compile(
    r"(?:t1|tier\s*-?\s*1|us\s+audience|u\.?s\.?\s*/\s*uk)"
    r"(?:\s+(?:audience|share|viewership|views?|countries|geo|geography|traffic))?"
    r"\s*(?:[:=]|>=|of|at\s+least|minimum(?:\s+of)?|min\.?|must\s+be(?:\s+at\s+least)?|requires?)\s*"
    r"(\d+(?:\.\d+)?)\s*%",
    re.I,
)


def parse_min_tier1_pct_from_text(raw_text: str | None) -> float | None:
    """Extract a stated minimum Tier-1 / geography audience percentage (0 < pct <= 100) from rule text, or None."""
    if not raw_text:
        return None
    for clause in re.split(r"[\r\n.!?;]+", str(raw_text)):
        if not _T1_CLAUSE_RE.search(clause):
            continue
        for pat in (_T1_PCT_BEFORE_RE, _T1_PCT_AFTER_RE):
            m = pat.search(clause)
            if m:
                try:
                    val = float(m.group(1))
                except (TypeError, ValueError):
                    continue
                if 0.0 < val <= 100.0:
                    return val
    return None


# ---- Pure parsers for YouTube Studio & CR Support snapshots ------------------------------------------

def _parse_compact_number(raw: str | None) -> float | None:
    if not raw:
        return None
    s = str(raw).strip().replace(",", "")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMB])?$", s, re.I)
    if not m:
        return None
    val = float(m.group(1))
    mult = {"K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}.get((m.group(2) or "").upper(), 1.0)
    return val * mult


def _parse_mmss(raw: str | None) -> int | None:
    if not raw:
        return None
    parts = str(raw).strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def _next_value_after_label(lines: list[str], label: str, *, pattern: re.Pattern[str]) -> str | None:
    low = label.lower()
    for idx, line in enumerate(lines):
        if line.strip().lower() == low:
            for nxt in lines[idx + 1: idx + 4]:
                cand = nxt.strip()
                if cand and pattern.match(cand):
                    return cand
    return None


_NUM_LINE_RE = re.compile(r"^\d[\d,]*(?:\.\d+)?\s*[KMB]?$", re.I)
_PCT_LINE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*%$")
_DUR_LINE_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")


def parse_yt_studio_overview(text: str) -> dict[str, Any]:
    """Parse metrics from a YouTube Studio Video Analytics Overview page text."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    out: dict[str, Any] = {}

    views_s = _next_value_after_label(lines, "Views", pattern=_NUM_LINE_RE)
    if views_s:
        v = _parse_compact_number(views_s)
        if v is not None:
            out["views"] = int(round(v))

    wt_s = _next_value_after_label(lines, "Watch time (hours)", pattern=_NUM_LINE_RE)
    if wt_s:
        wt = _parse_compact_number(wt_s)
        if wt is not None:
            out["watch_time_hours"] = round(wt, 2)

    uv_s = _next_value_after_label(lines, "Unique viewers", pattern=_NUM_LINE_RE)
    if uv_s:
        uv = _parse_compact_number(uv_s)
        if uv is not None:
            out["unique_viewers"] = int(round(uv))

    # Duration near "Your video"
    for idx, ln in enumerate(lines):
        if ln.lower() == "your video" and idx > 0 and _DUR_LINE_RE.match(lines[idx - 1]):
            out["duration_s"] = _parse_mmss(lines[idx - 1])
            break

    # Stayed to watch / Swiped away
    for idx, ln in enumerate(lines):
        if ln.lower() == "stayed to watch" and idx > 0:
            m = _PCT_LINE_RE.match(lines[idx - 1])
            if m:
                out["stayed_to_watch_pct"] = float(m.group(1))
        elif ln.lower() == "swiped away" and idx > 0:
            m = _PCT_LINE_RE.match(lines[idx - 1])
            if m:
                out["swiped_away_pct"] = float(m.group(1))

    # Traffic sources ("Since published" block preferred, else first block)
    traffic: dict[str, float] = {}
    traffic_labels = {
        "shorts feed": "shorts_feed",
        "youtube search": "youtube_search",
        "browse features": "browse_features",
        "suggested videos": "suggested_videos",
        "channel pages": "channel_pages",
        "external": "external",
        "direct or unknown": "direct_or_unknown",
        "other": "other",
        "other youtube features": "other_youtube",
    }
    in_since_published = False
    for idx, ln in enumerate(lines):
        low = ln.lower()
        if "since published" in low and idx > 0 and "found this" in lines[idx - 1].lower():
            in_since_published = True
            traffic = {}
            continue
        if low in traffic_labels and idx + 1 < len(lines):
            m = _PCT_LINE_RE.match(lines[idx + 1])
            if m and (in_since_published or traffic_labels[low] not in traffic):
                traffic[traffic_labels[low]] = float(m.group(1))
    if traffic:
        out["traffic_sources"] = traffic
    return out


def parse_yt_studio_engagement(text: str) -> dict[str, Any]:
    """Parse metrics from a YouTube Studio Video Analytics Engagement page text."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    out: dict[str, Any] = {}

    ev_s = _next_value_after_label(lines, "Engaged views", pattern=_NUM_LINE_RE)
    if ev_s:
        ev = _parse_compact_number(ev_s)
        if ev is not None:
            out["engaged_views"] = int(round(ev))

    avd_s = _next_value_after_label(lines, "Average view duration", pattern=_DUR_LINE_RE)
    if avd_s:
        avd = _parse_mmss(avd_s)
        if avd is not None:
            out["avg_view_duration_s"] = avd

    likes_s = _next_value_after_label(lines, "Likes", pattern=_NUM_LINE_RE)
    if likes_s:
        lk = _parse_compact_number(likes_s)
        if lk is not None:
            out["likes"] = int(round(lk))

    shares_s = _next_value_after_label(lines, "Shares", pattern=_NUM_LINE_RE)
    if shares_s:
        sh = _parse_compact_number(shares_s)
        if sh is not None:
            out["shares"] = int(round(sh))

    for idx, ln in enumerate(lines):
        if ln.lower() == "stayed to watch" and idx > 0:
            m = _PCT_LINE_RE.match(lines[idx - 1])
            if m:
                out["stayed_to_watch_pct"] = float(m.group(1))
        elif ln.lower() == "swiped away" and idx > 0:
            m = _PCT_LINE_RE.match(lines[idx - 1])
            if m:
                out["swiped_away_pct"] = float(m.group(1))
    return out


def parse_yt_studio_audience(text: str) -> dict[str, Any]:
    """Parse Top geographies, Unique viewers, and TV / co-view info from a YouTube Studio Audience page text."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    out: dict[str, Any] = {}

    uv_s = _next_value_after_label(lines, "Unique viewers", pattern=_NUM_LINE_RE)
    if uv_s:
        uv = _parse_compact_number(uv_s)
        if uv is not None:
            out["unique_viewers"] = int(round(uv))

    geos: dict[str, float] = {}
    in_geo = False
    for idx, ln in enumerate(lines):
        low = ln.lower()
        if low == "top geographies":
            in_geo = True
            continue
        if in_geo:
            if low in ("age", "gender", "watch behavior", "subtitle/cc", "demographics", "device type"):
                break
            if idx + 1 < len(lines):
                m = _PCT_LINE_RE.match(lines[idx + 1])
                if m and not _PCT_LINE_RE.match(ln) and "views" not in low:
                    geos[ln] = float(m.group(1))
    if geos:
        out["top_geographies"] = geos
        t1 = sum(pct for country, pct in geos.items() if country.strip().lower() in _T1_COUNTRIES)
        out["t1_share_pct"] = round(t1, 1)

    # Device type TV percentage & Co-view rate (when shown on Audience tab)
    for idx, ln in enumerate(lines):
        low = ln.lower()
        if low == "tv":
            for nxt in lines[idx + 1 : idx + 4]:
                m_cv = re.search(r"co-view\s+rate\s*:\s*(\d+(?:\.\d+)?)", nxt, re.I)
                if m_cv:
                    out["coview_rate"] = float(m_cv.group(1))
                m_p = _PCT_LINE_RE.match(nxt)
                if m_p:
                    out["tv_pct"] = float(m_p.group(1))
                    break
    return out


def parse_yt_studio_bundle(
    pages: dict[str, Any] | None = None,
    *,
    overview: str = "",
    reach: str = "",
    engagement: str = "",
    audience: str = "",
) -> dict[str, Any]:
    """Combine YouTube Studio overview, reach, engagement, and audience page texts into one clean metrics dict."""
    src: dict[str, Any] = {}
    if isinstance(pages, dict):
        src = pages.get("pages") if isinstance(pages.get("pages"), dict) else pages
    merged: dict[str, Any] = {"source": "youtube_studio"}

    def _txt(key_candidates: Sequence[str], explicit: str) -> str:
        if explicit and explicit.strip():
            return explicit
        for k in key_candidates:
            v = src.get(k)
            if isinstance(v, dict) and v.get("text"):
                return str(v["text"])
            if isinstance(v, str) and v.strip():
                return v
        return ""

    ov = _txt(("video_overview", "overview"), overview)
    if ov:
        merged.update(parse_yt_studio_overview(ov))
    eng = _txt(("video_engagement", "engagement"), engagement)
    if eng:
        merged.update(parse_yt_studio_engagement(eng))
    aud = _txt(("video_audience", "audience"), audience)
    if aud:
        for k, v in parse_yt_studio_audience(aud).items():
            if k not in merged or k in ("top_geographies", "t1_share_pct", "tv_pct", "coview_rate"):
                merged[k] = v
    rch = _txt(("video_reach", "reach"), reach)
    if rch:
        parsed_r = parse_yt_studio_overview(rch)
        # Reach tab shows traffic sources to 0.1% precision (Overview rounds to whole %)
        if "traffic_sources" in parsed_r:
            merged["traffic_sources"] = parsed_r["traffic_sources"]
        for k, v in parsed_r.items():
            if k not in merged:
                merged[k] = v
    if eng and "traffic_sources" not in merged:
        parsed_e = parse_yt_studio_overview(eng)
        if "traffic_sources" in parsed_e:
            merged["traffic_sources"] = parsed_e["traffic_sources"]

    traffic = merged.get("traffic_sources")
    if isinstance(traffic, dict) and traffic:
        merged["organic_share_pct"] = round(
            sum(float(v) for k, v in traffic.items() if k in _ORGANIC_YT_TRAFFIC_KEYS), 2
        )
        merged["external_plus_direct_pct"] = round(
            float(traffic.get("external") or 0.0) + float(traffic.get("direct_or_unknown") or 0.0), 2
        )

    views = merged.get("views")
    ev = merged.get("engaged_views")
    if isinstance(views, (int, float)) and views > 0 and isinstance(ev, (int, float)):
        merged["engaged_view_rate_pct"] = round((float(ev) / float(views)) * 100.0, 2)
    return merged if len(merged) > 1 else {}


def parse_social_insights(platform: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize IG or TikTok insights strictly to fields the page actually offered. Never invents values."""
    if not isinstance(raw, dict) or not raw:
        return {}
    allowed = (
        "views",
        "plays",
        "reach",
        "accounts_reached",
        "likes",
        "comments",
        "shares",
        "saves",
        "avg_watch_time_s",
        "watch_time_hours",
        "engaged_views",
        "stayed_to_watch_pct",
        "traffic_sources",
        "top_geographies",
        "t1_share_pct",
    )
    out: dict[str, Any] = {"source": f"{platform}_insights"}
    for k in allowed:
        if raw.get(k) is not None:
            out[k] = raw[k]
    return out if len(out) > 1 else {}


def parse_support_clip_details(text: str) -> dict[str, Any]:
    """Parse Content Rewards Support page Clip details panel (Views, Phase, Reviewer, Case ID, Rejected, Appealed)."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    out: dict[str, Any] = {}
    keys = {
        "creator": "creator",
        "platform": "platform",
        "views": "views",
        "phase": "phase",
        "reviewer": "reviewer",
        "case id": "case_id",
        "rejected": "rejected_date",
        "appealed": "appealed",
    }
    # First parse inline "Key: Value" lines (e.g. "Appealed: Not yet") anywhere on the case page
    for ln in lines:
        if ":" in ln:
            k_part, v_part = ln.split(":", 1)
            kl = k_part.strip().lower()
            val = v_part.strip()
            if kl in keys and val and keys[kl] not in out:
                if keys[kl] == "views":
                    num = _parse_compact_number(val)
                    out["views"] = int(round(num)) if num is not None else val
                else:
                    out[keys[kl]] = val

    in_details = False
    for idx, ln in enumerate(lines):
        low = ln.lower()
        if low in ("clip details", "status", "case"):
            in_details = True
            continue
        if not in_details:
            continue
        if low in keys and idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if nxt.lower() not in keys and nxt.lower() not in ("status", "case"):
                if keys[low] == "views":
                    num = _parse_compact_number(nxt)
                    out["views"] = int(round(num)) if num is not None else nxt
                else:
                    out[keys[low]] = nxt
    return out


# ---- 5-file evidence pack (multi-clip Studio PDF + uncut recording + 3 screenshots) ------------------

def _pdf_escape(text: str) -> str:
    clean = text.encode("latin-1", "replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _write_text_pdf(out_path: Path, pages_lines: list[list[str]], *, has_letter_page: bool = False) -> Path:
    """Write a valid multi-page PDF with Helvetica text (zero external dependencies)."""
    objs: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    pages_placeholder = add_obj(b"")  # filled after page objects

    for lines in pages_lines or [["No Studio pages recorded."]]:
        cmds = ["BT", "/F1 10 Tf", "40 750 Td", "14 TL"]
        first = True
        for raw_ln in lines[:48]:
            ln = _pdf_escape(str(raw_ln)[:105])
            if first:
                cmds.append(f"({ln}) Tj")
                first = False
            else:
                cmds.append(f"T* ({ln}) Tj")
        cmds.append("ET")
        stream = "\n".join(cmds).encode("latin-1", "replace")
        content_id = add_obj(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_placeholder} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[pages_placeholder - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    extra_cat = " /AutoclipLetterPage 1" if has_letter_page else ""
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_placeholder} 0 R{extra_cat} >>".encode("ascii"))

    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for idx, obj in enumerate(objs, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii"))
        buf.extend(obj)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(bytes(buf))
    return out_path


def build_studio_pdf(
    out_path: Path,
    clips_data: list[dict[str, Any]],
    screenshot_paths: Sequence[Path] = (),
    *,
    full_letter: str = "",
    quotes: list[dict[str, Any]] | None = None,
    comparison: dict[str, Any] | None = None,
    proof_meta: dict[str, Any] | None = None,
) -> Path | None:
    """Build one multi-page PDF (<= 10 MB) with front proof pages before clip screenshots."""
    try:
        from . import appealread

        extra = [Path(p) for p in (screenshot_paths or ()) if Path(p).is_file()]
        pdf = appealread.build_rich_studio_pdf(
            Path(out_path),
            list(clips_data or []),
            extra_screenshots=extra,
            max_bytes=MAX_OTHER_FILE_BYTES,
            full_letter=full_letter,
            quotes=quotes,
            comparison=comparison,
            proof_meta=proof_meta,
        )
        if pdf.is_file() and pdf.stat().st_size <= MAX_OTHER_FILE_BYTES:
            return pdf
    except Exception:  # noqa: BLE001
        pass

    pages: list[list[str]] = []
    has_letter = bool(str(full_letter or "").strip())
    if has_letter:
        letter_lines = [PDF_LETTER_MARKER, "-" * 72]
        for para in str(full_letter).strip().splitlines():
            letter_lines.append(para[:100])
        pages.append(letter_lines)
    if quotes:
        q_lines = ["Platform Rules Quoted in This Appeal", "-" * 72]
        for q in quotes:
            if not isinstance(q, dict) or not q.get("text"):
                continue
            q_lines.append(str(q.get("title") or q.get("source") or "Rule"))
            q_lines.append(f'"{q.get("text")}"')
            if q.get("note"):
                q_lines.append(str(q.get("note")))
            q_lines.append(f"Source: {q.get('url') or ''} | Date read: {q.get('read_date') or 'not read'}")
            q_lines.append("")
        pages.append(q_lines)
    if isinstance(comparison, dict):
        c_lines = [
            f"Account Comparison ({comparison.get('scope') or 'same_account'})",
            f"Evidence read: {comparison.get('read_at') or 'not read'}",
            "-" * 72,
        ]
        def _cval(v: Any) -> str:
            return "not read" if v is None else str(v)
        rej = comparison.get("rejected") or {}
        c_lines.append(
            f"[Rejected] {rej.get('title') or 'Clip'}: views={_cval(rej.get('views'))}, "
            f"likes={_cval(rej.get('likes'))}, like_rate={_cval(rej.get('like_rate_pct'))}, "
            f"comments={_cval(rej.get('comments'))}, stayed={_cval(rej.get('stayed_to_watch_pct'))}, "
            f"avd={_cval(rej.get('avg_view_duration_s'))}, shorts_feed={_cval(rej.get('shorts_feed_pct'))}"
        )
        for oc in (comparison.get("others") if comparison.get("others") is not None else (comparison.get("other_clips") or []))[:12]:
            c_lines.append(
                f"{oc.get('title') or 'Clip'}: views={_cval(oc.get('views'))}, "
                f"likes={_cval(oc.get('likes'))}, like_rate={_cval(oc.get('like_rate_pct'))}, "
                f"comments={_cval(oc.get('comments'))}, stayed={_cval(oc.get('stayed_to_watch_pct'))}, "
                f"avd={_cval(oc.get('avg_view_duration_s'))}, shorts_feed={_cval(oc.get('shorts_feed_pct'))}"
            )
        med = comparison.get("median") if comparison.get("median") is not None else (comparison.get("median_others") or {})
        c_lines.append(
            f"Median (others): views={_cval(med.get('views'))}, likes={_cval(med.get('likes'))}, "
            f"like_rate={_cval(med.get('like_rate_pct'))}, comments={_cval(med.get('comments'))}, "
            f"stayed={_cval(med.get('stayed_to_watch_pct'))}, avd={_cval(med.get('avg_view_duration_s'))}, "
            f"shorts_feed={_cval(med.get('shorts_feed_pct'))}"
        )
        if comparison.get("supports_appeal") and comparison.get("summary_paragraph"):
            c_lines.append("")
            c_lines.append(str(comparison["summary_paragraph"]))
        pages.append(c_lines)
    for idx, clip in enumerate(clips_data or [], start=1):
        lines = [
            f"Studio Analytics Summary - Clip {idx} of {len(clips_data)}",
            f"Campaign: {clip.get('campaign_title') or clip.get('campaign_id') or ''}",
            f"Account: {clip.get('account_id') or ''} ({clip.get('platform') or ''})",
            f"Submission ID: {clip.get('submission_id') or ''}  Status: {clip.get('cr_status') or clip.get('status') or ''}",
            f"Title: {clip.get('title') or ''}",
            f"Post URL: {clip.get('post_url') or ''}",
            f"Posted At: {clip.get('posted_at') or ''}",
            "-" * 72,
        ]
        if clip.get("read_error"):
            lines.append(f"Studio analytics could not be read: {clip['read_error']}")
        for label, key in (
            ("Views", "views"),
            ("Engaged views", "engaged_views"),
            ("Engaged view rate (%)", "engaged_view_rate_pct"),
            ("Stayed to watch (%)", "stayed_to_watch_pct"),
            ("Average view duration (s)", "avg_view_duration_s"),
            ("Watch time (hours)", "watch_time_hours"),
            ("Unique viewers", "unique_viewers"),
            ("Likes", "likes"),
            ("Comments", "comments"),
            ("Shares", "shares"),
            ("T1 share (%)", "t1_share_pct"),
        ):
            val = clip.get(key)
            if val is not None:
                lines.append(f"{label}: {val}")
        ts = clip.get("traffic_sources")
        if isinstance(ts, dict) and ts:
            lines.append("Traffic sources: " + ", ".join(f"{k}={v}%" for k, v in sorted(ts.items())))
        geos = clip.get("top_geographies")
        if isinstance(geos, dict) and geos:
            lines.append("Top geographies: " + ", ".join(f"{k}={v}%" for k, v in geos.items()))
        pages.append(lines)

    if not pages:
        pages = [["No Studio clip records available for this campaign and account."]]
    _write_text_pdf(out_path, pages, has_letter_page=has_letter)
    if out_path.is_file() and out_path.stat().st_size <= MAX_OTHER_FILE_BYTES:
        return out_path
    return None


def select_upload_files(
    pdf_path: Path | None,
    recording_path: Path | None,
    pictures: Sequence[Path],
) -> list[dict[str, Any]]:
    """Select up to 5 valid upload files matching Content Rewards Support limits:
      - 1 multi-clip Studio PDF (<= 10 MB)
      - 1 uncut screen recording (< 45 MB, hard cap <= 50 MB)
      - up to 3 screenshots of the rejected clip (<= 10 MB each)
    """
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(p: Path | None, kind: str, max_bytes: int) -> bool:
        if p is None or len(selected) >= MAX_UPLOAD_FILES:
            return False
        path = Path(p)
        if not path.is_file():
            return False
        resolved = str(path.resolve())
        if resolved in seen:
            return False
        size = path.stat().st_size
        if size <= 0 or size > max_bytes:
            return False
        seen.add(resolved)
        selected.append({"path": resolved, "kind": kind, "size_bytes": size})
        return True

    _add(pdf_path, "studio_pdf", MAX_OTHER_FILE_BYTES)
    _add(recording_path, "screen_recording", min(MAX_VIDEO_BYTES, CR_VIDEO_HARD_LIMIT_BYTES))
    pic_count = 0
    for pic in pictures or ():
        if pic_count >= MAX_PICTURES or len(selected) >= MAX_UPLOAD_FILES:
            break
        if _add(Path(pic), "screenshot", MAX_OTHER_FILE_BYTES):
            pic_count += 1
    return selected


# ---- Verdict engine ----------------------------------------------------------------------------------

def _compute_social_engagement_pct(public_metrics: dict[str, Any], studio: dict[str, Any]) -> float | None:
    views = public_metrics.get("views")
    if views is None:
        views = studio.get("views")
    if not isinstance(views, (int, float)) or views <= 0:
        return None
    likes = public_metrics.get("likes")
    if likes is None:
        likes = studio.get("likes")
    if likes is None:
        return None
    comments = public_metrics.get("comments")
    if comments is None:
        comments = studio.get("comments") or 0
    shares = public_metrics.get("shares")
    if shares is None:
        shares = studio.get("shares") or 0
    total = float(likes) + float(comments or 0) + float(shares or 0)
    return round((total / float(views)) * 100.0, 3)


def _studio_proves_organic(studio: dict[str, Any]) -> tuple[bool, list[str]]:
    """True only when real Studio / platform source data supports organic views and genuine viewer engagement."""
    if not isinstance(studio, dict) or not studio:
        return False, []
    traffic = studio.get("traffic_sources")
    if not isinstance(traffic, dict) or not traffic:
        return False, []
    organic_pct = sum(float(v) for k, v in traffic.items() if k in _ORGANIC_YT_TRAFFIC_KEYS)
    external_pct = float(traffic.get("external") or 0.0) + float(traffic.get("direct_or_unknown") or 0.0)
    if not (organic_pct >= 60.0 and external_pct < 35.0):
        return False, []

    proofs: list[str] = []
    engaged_rate = studio.get("engaged_view_rate_pct")
    if engaged_rate is None and studio.get("engaged_views") and studio.get("views"):
        try:
            engaged_rate = round((float(studio["engaged_views"]) / float(studio["views"])) * 100.0, 2)
        except (TypeError, ValueError, ZeroDivisionError):
            engaged_rate = None
    if not isinstance(engaged_rate, bool) and isinstance(engaged_rate, (int, float)) and engaged_rate >= 20.0:
        proofs.append(f"{engaged_rate:.1f}% engaged view rate")

    stayed = studio.get("stayed_to_watch_pct")
    if not isinstance(stayed, bool) and isinstance(stayed, (int, float)) and stayed >= 45.0:
        proofs.append(f"{stayed:.1f}% stayed to watch")

    avd = studio.get("avg_view_duration_s")
    dur = studio.get("duration_s")
    if not isinstance(avd, bool) and isinstance(avd, (int, float)) and avd > 0:
        if not isinstance(dur, bool) and isinstance(dur, (int, float)) and dur > 0 and (avd / dur) >= 0.5:
            proofs.append(f"average view duration {int(avd)}s on {int(dur)}s clip")
        elif avd >= 10:
            proofs.append(f"average view duration {int(avd)}s")

    if not proofs:
        return False, []
    top_key, top_pct = max(traffic.items(), key=lambda entry: float(entry[1]))
    traffic_proof = f"organic traffic {organic_pct:.1f}% (top: {top_key.replace('_', ' ')} {float(top_pct):.1f}%)"
    return True, [traffic_proof, *proofs]


def _rule_location(on_page: bool, in_doc: bool) -> str:
    if on_page:
        return "campaign_page"
    if in_doc:
        return "linked_doc_only"
    return "none"


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _opt_int(val: Any) -> int | None:
    num = _opt_float(val)
    if num is None:
        return None
    return int(round(num))


def _extract_shorts_feed_pct(clip: dict[str, Any]) -> float | None:
    direct = _opt_float(clip.get("shorts_feed_pct"))
    if direct is not None:
        return round(direct, 1)
    ts = clip.get("traffic_sources")
    if isinstance(ts, dict):
        for k, v in ts.items():
            kl = str(k).strip().lower()
            if kl == "shorts_feed" or "shorts feed" in kl or "shorts_feed" in kl:
                fv = _opt_float(v)
                if fv is not None:
                    return round(fv, 1)
    return None


def _extract_tv_watch_time_pct(studio: dict[str, Any]) -> float | None:
    if not isinstance(studio, dict):
        return None
    for key in ("tv_pct", "tv_watch_time_pct", "device_tv_pct"):
        fv = _opt_float(studio.get(key))
        if fv is not None and fv > 0.0:
            return round(fv, 1)
    devices = studio.get("devices") or studio.get("device_types")
    if isinstance(devices, dict):
        for k, v in devices.items():
            if str(k).strip().lower() in ("tv", "tv screens", "television"):
                fv = _opt_float(v)
                if fv is not None and fv > 0.0:
                    return round(fv, 1)
    return None


def _is_youtube_short(evidence: dict[str, Any]) -> bool:
    sub = evidence.get("submission") or {}
    clip = evidence.get("clip") or {}
    studio = evidence.get("studio_analytics") or {}
    platform = str(sub.get("platform") or clip.get("platform") or "").strip().lower()
    if platform != "youtube":
        return False
    if clip.get("is_short") is False or sub.get("is_short") is False or studio.get("is_short") is False:
        return False
    post_url = str(sub.get("post_url") or clip.get("post_url") or "").strip().lower()
    if "/shorts/" in post_url:
        return True
    if bool(sub.get("short_confirmed")) or bool(clip.get("is_short")) or bool(sub.get("is_short")) or bool(studio.get("is_short")):
        return True
    if "youtube.com/watch" in post_url or "youtu.be/" in post_url:
        return False
    sf = _extract_shorts_feed_pct(studio)
    if sf is not None and sf > 0.0:
        return True
    if _opt_float(studio.get("stayed_to_watch_pct")) is not None:
        return True
    return False


def select_rule_quotes(
    evidence: dict[str, Any],
    verdict_info: dict[str, Any],
) -> list[dict[str, Any]]:
    """Select the exact platform rule quotes permitted for this case (AP20).

    Rules:
      - Instagram and TikTok (any non-YouTube platform) get NO YouTube quote.
      - yt_shorts_views: ONLY for YouTube Shorts engagement rejections.
      - yt_tv_coviews: ONLY for YouTube engagement rejections whose own Studio
        device data shows TV share > 0; states plainly it applies to video watch
        pages and the clip's TV figure is share of watch time, not share of views.
      - cr_rule_not_on_page: ONLY when verdict == 'rule_not_on_campaign_page'.
    """
    sub = evidence.get("submission") or {}
    studio = evidence.get("studio_analytics") or {}
    platform = str(sub.get("platform") or "").strip().lower()
    category = str(sub.get("category") or classify_rejection(sub.get("rejection_note"))).strip().lower()
    verdict = str(verdict_info.get("verdict") or "").strip().lower()
    shortfall = verdict_info.get("shortfall") if isinstance(verdict_info.get("shortfall"), dict) else {}
    is_engagement = category == "engagement" or (
        verdict == "rule_not_on_campaign_page" and str(shortfall.get("metric") or "") == "engagement_pct"
    )

    out: list[dict[str, Any]] = []
    if platform == "youtube" and is_engagement:
        if _is_youtube_short(evidence):
            q = RULE_QUOTES["yt_shorts_views"]
            out.append({
                "id": q.id,
                "title": q.title,
                "source": q.source,
                "text": q.text,
                "url": q.url,
                "read_date": q.read_date,
                "note": q.note,
            })
        tv_pct = _extract_tv_watch_time_pct(studio)
        if tv_pct is not None and tv_pct > 0.0:
            q = RULE_QUOTES["yt_tv_coviews"]
            out.append({
                "id": q.id,
                "title": q.title,
                "source": q.source,
                "text": q.text,
                "url": q.url,
                "read_date": q.read_date,
                "tv_watch_time_pct": tv_pct,
                "note": (
                    f"This YouTube Help note is about video watch pages. "
                    f"On this clip, YouTube Studio shows TV as {tv_pct:.1f}% share of watch time "
                    f"(not share of views)."
                ),
            })

    if verdict == "rule_not_on_campaign_page":
        q = RULE_QUOTES["cr_rule_not_on_page"]
        out.append({
            "id": q.id,
            "title": q.title,
            "source": q.source,
            "text": q.text,
            "url": q.url,
            "read_date": q.read_date,
            "note": q.note,
        })

    return out


def _clean_label(raw: Any, fallback: str) -> str:
    txt = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
    txt = txt.replace("\u2014", " - ")
    return txt or fallback


def _extract_comparison_row(
    clip: dict[str, Any],
    *,
    is_rejected: bool = False,
    default_read_at: str | None = None,
    fallback_label: str = "Clip",
) -> dict[str, Any]:
    views = _opt_int(clip.get("views"))
    likes = _opt_int(clip.get("likes"))
    comments = _opt_int(clip.get("comments"))
    stayed = _opt_float(clip.get("stayed_to_watch_pct"))
    if stayed is not None:
        stayed = round(stayed, 1)
    avd_raw = _opt_float(clip.get("avg_view_duration_s"))
    avd = int(round(avd_raw)) if avd_raw is not None else None
    dur = _opt_int(clip.get("duration_s"))
    shorts_feed = _extract_shorts_feed_pct(clip)
    like_rate: float | None = None
    if likes is not None and views is not None and views > 0:
        like_rate = round((likes / views) * 100.0, 2)
    elif _opt_float(clip.get("like_rate_pct")) is not None:
        like_rate = round(float(clip["like_rate_pct"]), 2)

    read_at_raw = clip.get("read_at") or clip.get("metrics_ts") or clip.get("gathered_at") or default_read_at
    read_at = str(read_at_raw).strip() if read_at_raw else None

    title = _clean_label(
        clip.get("title") or clip.get("label") or clip.get("video_id") or clip.get("submission_id"),
        fallback_label,
    )
    return {
        "title": title,
        "submission_id": str(clip.get("submission_id") or ""),
        "post_id": clip.get("post_id"),
        "video_id": str(clip.get("video_id") or clip.get("platform_post_id") or ""),
        "post_url": str(clip.get("post_url") or ""),
        "account_id": str(clip.get("account_id") or ""),
        "campaign_id": str(clip.get("campaign_id") or ""),
        "posted_at": str(clip.get("posted_at") or ""),
        "is_rejected": bool(is_rejected),
        "read_at": read_at,
        "read_error": str(clip.get("read_error") or ""),
        "views": views,
        "likes": likes,
        "like_rate_pct": like_rate,
        "comments": comments,
        "stayed_to_watch_pct": stayed,
        "avg_view_duration_s": avd,
        "duration_s": dur,
        "shorts_feed_pct": shorts_feed,
    }


def _is_same_clip(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("submission_id") and b.get("submission_id") and str(a["submission_id"]) == str(b["submission_id"]):
        return True
    if a.get("post_id") is not None and b.get("post_id") is not None and str(a["post_id"]) == str(b["post_id"]):
        return True
    vid_a = str(a.get("video_id") or a.get("platform_post_id") or "").strip()
    vid_b = str(b.get("video_id") or b.get("platform_post_id") or "").strip()
    if vid_a and vid_b and vid_a == vid_b:
        return True
    url_a = str(a.get("post_url") or "").strip()
    url_b = str(b.get("post_url") or "").strip()
    if url_a and url_b and url_a == url_b:
        return True
    return False


def _median_opt(values: list[float | int | None], *, digits: int | None = None) -> float | int | None:
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if not clean:
        return None
    med = float(statistics.median(clean))
    if digits is None:
        return int(round(med))
    return round(med, digits)


def build_account_comparison(
    rejected_clip: dict[str, Any],
    other_clips: Sequence[dict[str, Any]],
    *,
    account_id: str = "",
    campaign_id: str = "",
    default_read_at: str | None = None,
    read_at: str | None = None,
    max_clips: int = COMPARISON_MAX_CLIPS,
) -> dict[str, Any]:
    """Compare the rejected clip with other clips on the SAME account (AP19).

    Scope:
      - Only clips on the same account_id are ever included; the rejected clip is excluded from others.
      - When there are at least 3 other clips on that account from the same campaign_id,
        scope is 'same_campaign'; otherwise scope is 'same_account'.
      - At most `max_clips` (default 12) comparison clips are shown in the table.
    Honesty:
      - Unread values stay None (rendered as 'not read', never 0 and never guessed).
      - `supports_appeal` is True only when >= 2 other clips have read views > 0, at least 1 rate/retention
        metric is comparable against >= 2 others, and the rejected clip is not an outlier on any
        comparable metric.
    """
    default_read_at = read_at or default_read_at
    acct = str(account_id or rejected_clip.get("account_id") or "").strip()
    camp = str(campaign_id or rejected_clip.get("campaign_id") or "").strip()
    rej_row = _extract_comparison_row(
        rejected_clip,
        is_rejected=True,
        default_read_at=default_read_at,
        fallback_label="Rejected clip",
    )

    same_campaign: list[dict[str, Any]] = []
    other_campaigns: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []

    for idx, raw in enumerate(other_clips or (), start=1):
        if not isinstance(raw, dict):
            continue
        if raw.get("is_rejected"):
            continue
        if _is_same_clip(raw, rejected_clip):
            continue
        cand_acct = str(raw.get("account_id") or "").strip()
        if acct and cand_acct and cand_acct != acct:
            continue
        if any(_is_same_clip(raw, prev) for prev in seen):
            continue
        seen.append(raw)
        row = _extract_comparison_row(
            raw,
            is_rejected=False,
            default_read_at=default_read_at,
            fallback_label=f"Clip {idx}",
        )
        cand_camp = row["campaign_id"]
        if camp and cand_camp and cand_camp == camp:
            same_campaign.append(row)
        else:
            other_campaigns.append(row)

    if len(same_campaign) >= COMPARISON_SAME_CAMPAIGN_MIN:
        scope = "same_campaign"
        pool = list(same_campaign)
    else:
        scope = "same_account"
        pool = list(same_campaign) + list(other_campaigns)

    total_pool_count = len(pool)
    cap = max(0, int(max_clips))
    if len(pool) > cap:
        if any(r.get("posted_at") for r in pool):
            pool = sorted(pool, key=lambda r: str(r.get("posted_at") or ""), reverse=True)[:cap]
        else:
            pool = pool[:cap]

    median_row: dict[str, Any] = {
        "title": "Median (others)",
        "is_median": True,
        "views": _median_opt([r["views"] for r in pool], digits=None),
        "likes": _median_opt([r["likes"] for r in pool], digits=None),
        "like_rate_pct": _median_opt([r["like_rate_pct"] for r in pool], digits=2),
        "comments": _median_opt([r["comments"] for r in pool], digits=None),
        "stayed_to_watch_pct": _median_opt([r["stayed_to_watch_pct"] for r in pool], digits=1),
        "avg_view_duration_s": _median_opt([r["avg_view_duration_s"] for r in pool], digits=None),
        "shorts_feed_pct": _median_opt([r["shorts_feed_pct"] for r in pool], digits=1),
    }

    lr_vals = [float(r["like_rate_pct"]) for r in pool if r["like_rate_pct"] is not None]
    sf_vals = [float(r["shorts_feed_pct"]) for r in pool if r["shorts_feed_pct"] is not None]
    ranges: dict[str, Any] = {
        "like_rate_min_pct": round(min(lr_vals), 2) if lr_vals else None,
        "like_rate_max_pct": round(max(lr_vals), 2) if lr_vals else None,
        "shorts_feed_min_pct": round(min(sf_vals), 1) if sf_vals else None,
        "shorts_feed_max_pct": round(max(sf_vals), 1) if sf_vals else None,
    }

    measured_others = sum(1 for r in pool if r["views"] is not None and r["views"] > 0)
    comparable_metrics: list[str] = []
    for key in ("like_rate_pct", "stayed_to_watch_pct", "avg_view_duration_s", "shorts_feed_pct"):
        other_count = sum(1 for r in pool if r[key] is not None)
        if rej_row[key] is not None and other_count >= COMPARISON_MIN_CLIPS_FOR_PROOF:
            comparable_metrics.append(key)

    outlier_metrics: list[str] = []
    med_lr = median_row["like_rate_pct"]
    rej_lr = rej_row["like_rate_pct"]
    if med_lr is not None and float(med_lr) > 0.0:
        if rej_lr is None:
            outlier_metrics.append("like_rate_pct_not_read")
        elif float(rej_lr) < COMPARISON_LIKE_RATE_MIN_RATIO * float(med_lr):
            outlier_metrics.append("like_rate_pct")

    med_stayed = median_row["stayed_to_watch_pct"]
    rej_stayed = rej_row["stayed_to_watch_pct"]
    if med_stayed is not None and rej_stayed is not None:
        if float(rej_stayed) < float(med_stayed) - COMPARISON_STAYED_MAX_DROP_PP:
            outlier_metrics.append("stayed_to_watch_pct")

    med_avd = median_row["avg_view_duration_s"]
    rej_avd = rej_row["avg_view_duration_s"]
    if med_avd is not None and float(med_avd) > 0.0 and rej_avd is not None:
        if float(rej_avd) < COMPARISON_AVD_MIN_RATIO * float(med_avd):
            outlier_metrics.append("avg_view_duration_s")

    med_sf = median_row["shorts_feed_pct"]
    rej_sf = rej_row["shorts_feed_pct"]
    if med_sf is not None and rej_sf is not None:
        if float(rej_sf) < float(med_sf) - COMPARISON_SHORTS_FEED_MAX_DROP_PP:
            outlier_metrics.append("shorts_feed_pct")

    if measured_others < COMPARISON_MIN_CLIPS_FOR_PROOF:
        supports_appeal = False
        reason = "too_few_comparison_clips"
    elif not comparable_metrics:
        supports_appeal = False
        reason = "no_comparable_metrics"
    elif outlier_metrics:
        supports_appeal = False
        reason = "outlier:" + ",".join(outlier_metrics)
    else:
        supports_appeal = True
        reason = "in_line_with_account"

    summary_paragraph = ""
    if supports_appeal:
        scope_phrase = "other clips for this campaign on this account" if scope == "same_campaign" else "other clips on this account"
        clauses: list[str] = []
        if rej_lr is not None and med_lr is not None and ranges["like_rate_min_pct"] is not None:
            clauses.append(
                f"like rate runs from {ranges['like_rate_min_pct']:.2f}% to {ranges['like_rate_max_pct']:.2f}% "
                f"(median {float(med_lr):.2f}%, compared with {float(rej_lr):.2f}% on the rejected clip)"
            )
        if rej_sf is not None and med_sf is not None:
            clauses.append(
                f"Shorts feed share has a median of {float(med_sf):.1f}% "
                f"(compared with {float(rej_sf):.1f}% on the rejected clip)"
            )
        if rej_stayed is not None and med_stayed is not None:
            clauses.append(
                f"stayed to watch has a median of {float(med_stayed):.1f}% "
                f"(compared with {float(rej_stayed):.1f}% on the rejected clip)"
            )
        if rej_avd is not None and med_avd is not None and not clauses:
            clauses.append(
                f"average time watched has a median of {int(med_avd)}s "
                f"(compared with {int(rej_avd)}s on the rejected clip)"
            )
        detail = "; ".join(clauses)
        summary_paragraph = (
            f"Across {measured_others} {scope_phrase}, {detail}. "
            "The rejected clip is close to the other clips on this account."
        )

    read_times = sorted({str(r["read_at"]) for r in [rej_row, *pool] if r.get("read_at")})
    return {
        "account_id": acct,
        "campaign_id": camp,
        "scope": scope,
        "rejected": rej_row,
        "others": pool,
        "total_pool_count": total_pool_count,
        "measured_other_count": measured_others,
        "median": median_row,
        "ranges": ranges,
        "comparable_metrics": comparable_metrics,
        "outlier_metrics": outlier_metrics,
        "supports_appeal": supports_appeal,
        "reason": reason,
        "summary_paragraph": summary_paragraph,
        "read_times": read_times,
        "read_at": read_times[-1] if read_times else (str(default_read_at) if default_read_at else None),
    }


def format_comparison_draft_line(comparison: dict[str, Any] | None) -> str:
    """Return one concise honest sentence on the account comparison ONLY when AP19 allows it."""
    if not isinstance(comparison, dict) or not comparison.get("supports_appeal"):
        return ""
    n = int(comparison.get("measured_other_count") or 0)
    if n < COMPARISON_MIN_CLIPS_FOR_PROOF:
        return ""
    scope = str(comparison.get("scope") or "same_account")
    scope_txt = "clips for this campaign" if scope == "same_campaign" else "clips on this account"
    rej = comparison.get("rejected") or {}
    med = comparison.get("median") or {}
    ranges = comparison.get("ranges") or {}

    parts: list[str] = []
    if rej.get("like_rate_pct") is not None and med.get("like_rate_pct") is not None:
        lo = ranges.get("like_rate_min_pct")
        hi = ranges.get("like_rate_max_pct")
        if lo is not None and hi is not None:
            parts.append(
                f"like rate is {float(lo):.2f}% to {float(hi):.2f}% "
                f"(median {float(med['like_rate_pct']):.2f}%, vs {float(rej['like_rate_pct']):.2f}% here)"
            )
        else:
            parts.append(
                f"median like rate is {float(med['like_rate_pct']):.2f}% "
                f"(vs {float(rej['like_rate_pct']):.2f}% here)"
            )
    if rej.get("shorts_feed_pct") is not None and med.get("shorts_feed_pct") is not None:
        parts.append(f"median Shorts feed share is {float(med['shorts_feed_pct']):.1f}%")
    elif rej.get("stayed_to_watch_pct") is not None and med.get("stayed_to_watch_pct") is not None:
        parts.append(f"median stayed to watch is {float(med['stayed_to_watch_pct']):.1f}%")
    elif rej.get("avg_view_duration_s") is not None and med.get("avg_view_duration_s") is not None:
        parts.append(f"median watch time is {int(med['avg_view_duration_s'])}s")

    if not parts:
        return ""
    return f"Similar on this account: across {n} other {scope_txt}, {' and '.join(parts)}."


def _resolve_comparison(evidence: dict[str, Any]) -> dict[str, Any] | None:
    """Return prebuilt `account_comparison`, or compute it from `account_clips_studio` / `campaign_clips_studio`."""
    existing = evidence.get("account_comparison")
    if isinstance(existing, dict):
        return existing
    raw_clips = evidence.get("account_clips_studio") or evidence.get("campaign_clips_studio")
    if not isinstance(raw_clips, list):
        return None
    sub = evidence.get("submission") or {}
    pub = evidence.get("public_metrics") or {}
    studio = evidence.get("studio_analytics") or {}
    clip = evidence.get("clip") or {}
    rej = dict(studio)
    for k in ("views", "likes", "comments"):
        if rej.get(k) is None and pub.get(k) is not None:
            rej[k] = pub[k]
    rej.setdefault("submission_id", sub.get("submission_id"))
    rej.setdefault("post_id", sub.get("post_id"))
    rej.setdefault("post_url", sub.get("post_url") or clip.get("post_url"))
    rej.setdefault("account_id", sub.get("account_id"))
    rej.setdefault("campaign_id", sub.get("campaign_id"))
    rej.setdefault("title", sub.get("clip_title") or clip.get("title") or "Rejected clip")
    read_at = str(studio.get("read_at") or evidence.get("gathered_at") or "").strip() or None
    return build_account_comparison(
        rej,
        raw_clips,
        account_id=str(sub.get("account_id") or ""),
        campaign_id=str(sub.get("campaign_id") or ""),
        read_at=read_at,
    )


def _compact_comparison_for_status(comp: dict[str, Any] | None) -> dict[str, Any] | None:
    """Safe, compact comparison summary for status.json (no private paths, tokens, or whole evidence)."""
    if not isinstance(comp, dict):
        return None
    metric_keys = (
        "views",
        "likes",
        "like_rate_pct",
        "comments",
        "stayed_to_watch_pct",
        "avg_view_duration_s",
        "shorts_feed_pct",
    )
    rej_raw = comp.get("rejected") or {}
    med_raw = comp.get("median") if comp.get("median") is not None else (comp.get("median_others") or {})
    others_raw = comp.get("others") if comp.get("others") is not None else (comp.get("other_clips") or [])
    other_count = int(comp.get("other_clip_count") or len(others_raw))
    measured_count = int(
        comp.get("measured_other_count")
        if comp.get("measured_other_count") is not None
        else (comp.get("comparable_clips") or 0)
    )
    return {
        "scope": str(comp.get("scope") or "same_account"),
        "other_clip_count": other_count,
        "measured_other_count": measured_count,
        "comparable_clips": measured_count,
        "supports_appeal": bool(comp.get("supports_appeal")),
        "outlier_metrics": [str(x) for x in (comp.get("outlier_metrics") or [])],
        "read_at": str(comp.get("read_at")) if comp.get("read_at") else None,
        "rejected": {k: rej_raw.get(k) for k in metric_keys},
        "median_others": {k: med_raw.get(k) for k in metric_keys},
    }


def decide_verdict(evidence: dict[str, Any]) -> dict[str, Any]:
    """Decide appeal verdict (`strong` | `weak` | `do_not_appeal` | `rule_not_on_campaign_page`).

    Rules enforced:
      - Missing data is NEVER read as good.
      - Missing paid-promotion disclosure is ALWAYS listed as a risk.
      - Missing disclosure on a disclosure rejection is ALWAYS `do_not_appeal` regardless of brief.
      - Engagement appeal is `strong` ONLY with real source data supporting organic views.
      - A rule broken that appears only in a linked doc / absent from campaign page gives `rule_not_on_campaign_page`.
      - A true rule break on the campaign page gives `do_not_appeal` + `next_time` guidance.
    """
    sub = evidence.get("submission") or {}
    pub = evidence.get("public_metrics") or {}
    studio = evidence.get("studio_analytics") or {}
    rules = evidence.get("rules") or {}
    clip = evidence.get("clip") or {}

    note = str(sub.get("rejection_note") or "").strip()
    category = str(sub.get("category") or classify_rejection(note))
    page_text = str(rules.get("campaign_page_text") or "")
    doc_text = str(rules.get("linked_doc_text") or "")

    reasons: list[str] = []
    risks: list[str] = []
    next_time = ""
    rule_loc = "none"
    shortfall: dict[str, Any] = {}

    disclosed = any(_clip_disclosure(clip))
    if not disclosed:
        risks.append("Missing paid-promotion disclosure (#ad / platform paid partnership label).")

    social_eng_pct = _compute_social_engagement_pct(pub, studio)
    organic_ok, organic_proofs = _studio_proves_organic(studio)

    if category == "disclosure":
        if disclosed:
            verdict = "strong"
            reasons.append(_disclosure_proof_sentence(clip) or "Clip includes paid-promotion disclosure.")
        else:
            verdict = "do_not_appeal"
            reasons.append("Missing paid-promotion disclosure is a valid rejection reason regardless of brief wording.")
            next_time = "Include paid-promotion disclosure (#ad or platform paid partnership label) before posting."

    elif category == "engagement":
        min_page = rules.get("min_engagement_pct_page")
        if min_page is None:
            min_page = parse_min_engagement_from_text(page_text)
        min_doc = rules.get("min_engagement_pct_doc")
        if min_doc is None:
            min_doc = parse_min_engagement_from_text(doc_text)
        rule_loc = _rule_location(min_page is not None, min_doc is not None)

        if min_page is not None:
            if social_eng_pct is None:
                verdict = "weak"
                reasons.append("Missing measured engagement counts; cannot verify against campaign page minimum.")
            elif social_eng_pct < float(min_page):
                verdict = "do_not_appeal"
                reasons.append(
                    f"Measured engagement ({social_eng_pct:.2f}%) is below the campaign page minimum ({float(min_page):.2f}%)."
                )
                next_time = (
                    f"Stop posting to this campaign from accounts below {float(min_page):.2f}% engagement."
                )
                shortfall = {"metric": "engagement_pct", "measured": social_eng_pct, "required": float(min_page)}
            elif organic_ok:
                verdict = "strong"
                reasons.append(
                    f"Measured engagement ({social_eng_pct:.2f}%) meets campaign page minimum ({float(min_page):.2f}%)."
                )
                reasons.extend(organic_proofs)
            else:
                verdict = "weak"
                reasons.append("Missing real Studio/source analytics proving views are organic.")

        elif min_doc is not None:
            if social_eng_pct is not None and social_eng_pct < float(min_doc):
                verdict = "rule_not_on_campaign_page"
                reasons.append(
                    f"Measured engagement ({social_eng_pct:.2f}%) is below {float(min_doc):.2f}%, "
                    "which is stated only in an attached document and absent from the campaign page."
                )
                if organic_ok:
                    reasons.extend(organic_proofs)
                next_time = (
                    f"Attached doc asks for {float(min_doc):.2f}% engagement; enforce account engagement minimum for future clips."
                )
                shortfall = {"metric": "engagement_pct", "measured": social_eng_pct, "required": float(min_doc)}
            elif social_eng_pct is not None and social_eng_pct >= float(min_doc):
                if organic_ok:
                    verdict = "strong"
                    reasons.append(f"Measured engagement ({social_eng_pct:.2f}%) meets {float(min_doc):.2f}% threshold.")
                    reasons.extend(organic_proofs)
                else:
                    verdict = "weak"
                    reasons.append("Missing real Studio/source analytics proving views are organic.")
            else:
                verdict = "weak"
                reasons.append("Missing measured engagement counts; missing data is never read as good.")

        else:
            traffic = studio.get("traffic_sources") if isinstance(studio, dict) else None
            inorganic = False
            if isinstance(traffic, dict) and traffic:
                org_p = sum(float(v) for k, v in traffic.items() if k in _ORGANIC_YT_TRAFFIC_KEYS)
                ext_p = float(traffic.get("external") or 0.0) + float(traffic.get("direct_or_unknown") or 0.0)
                if org_p < 35.0 or ext_p >= 50.0:
                    inorganic = True
            if organic_ok:
                verdict = "strong"
                reasons.append("Real Studio analytics confirm organic views and genuine viewer engagement.")
                reasons.extend(organic_proofs)
            elif inorganic:
                verdict = "do_not_appeal"
                reasons.append("Studio traffic sources show predominantly non-organic/external traffic.")
                next_time = "Investigate traffic source anomaly before posting further clips from this account."
            else:
                verdict = "weak"
                reasons.append("No real Studio/source analytics supporting organic views were found.")

    elif category == "follower_req":
        req_page = compliance.extract_min_followers(page_text)
        req_doc = compliance.extract_min_followers(doc_text)
        req_camp = int(rules.get("min_followers") or 0)
        rule_loc = _rule_location(req_page > 0 or (req_camp > 0 and req_doc == 0), req_doc > 0)
        req = req_page or req_doc or req_camp
        foll = pub.get("account_followers")
        if foll is None:
            verdict = "weak"
            reasons.append("Measured account follower count is missing; cannot verify against requirement.")
        elif req > 0 and int(foll) >= req:
            verdict = "strong"
            reasons.append(f"Account has {int(foll):,} followers, meeting the {req:,} minimum.")
        elif req > 0 and int(foll) < req:
            shortfall = {"metric": "followers", "measured": int(foll), "required": req}
            if rule_loc == "linked_doc_only":
                verdict = "rule_not_on_campaign_page"
                reasons.append(
                    f"Account has {int(foll):,} followers (below {req:,}), but that minimum appears only outside the campaign page."
                )
                next_time = f"Do not post to this campaign from accounts under {req:,} followers."
            else:
                verdict = "do_not_appeal"
                reasons.append(f"Account has {int(foll):,} followers, below the campaign minimum of {req:,}.")
                next_time = f"Do not post to this campaign from accounts under {req:,} followers."
        else:
            verdict = "weak"
            reasons.append("No specific numeric follower minimum could be verified from the campaign rules.")

    elif category == "brief_rule":
        verdict, br_reasons, br_next, br_loc, br_shortfall = _evaluate_brief_rule(
            note, page_text, doc_text, clip, studio, rules
        )
        reasons.extend(br_reasons)
        next_time = br_next
        rule_loc = br_loc
        shortfall = br_shortfall

    elif category == "campaign_over":
        verdict = "do_not_appeal"
        reasons.append("The campaign ended or ran out of budget. The clip broke no rule, so there is nothing to appeal.")

    elif category == "no_reason":
        verdict = "weak"
        reasons.append("Rejection gave no specific reason; review manually before appealing.")

    else:
        verdict = "weak"
        reasons.append("Rejection reason does not map cleanly to verified evidence; review manually.")

    comparison = _resolve_comparison(evidence)
    comp_supports = bool(comparison and comparison.get("supports_appeal"))
    is_eng_case = category == "engagement" or (
        verdict == "rule_not_on_campaign_page" and str(shortfall.get("metric") or "") == "engagement_pct"
    )
    if comp_supports and is_eng_case and verdict in ("strong", "rule_not_on_campaign_page"):
        comp_line = format_comparison_draft_line(comparison)
        if comp_line:
            reasons.append(comp_line)

    out_v: dict[str, Any] = {
        "verdict": verdict,
        "reasons": reasons,
        "risks": risks,
        "next_time": next_time,
        "rule_location": rule_loc,
        "shortfall": shortfall,
        "social_engagement_pct": social_eng_pct,
        "disclosed": disclosed,
        "organic_proven": bool(organic_ok),
        "comparison_supports_appeal": comp_supports,
    }
    selected_quotes = select_rule_quotes(evidence, out_v)
    out_v["quotes"] = selected_quotes
    out_v["quotes_used"] = [str(q["id"]) for q in selected_quotes]
    return out_v


def _evaluate_brief_rule(
    note: str,
    page_text: str,
    doc_text: str,
    clip: dict[str, Any],
    studio: dict[str, Any],
    rules: dict[str, Any],
) -> tuple[str, list[str], str, str, dict[str, Any]]:
    low = note.lower()
    title = str(clip.get("title") or "")
    caption = str(clip.get("caption") or "")
    combined = f"{title}\n{caption}"

    # Tag / mention check
    if re.search(r"\b(?:tag|hashtag|mention)\b|@", low):
        req_tags_p, req_mentions_p = compliance.extract_required_tags_and_mentions(page_text)
        req_tags_d, req_mentions_d = compliance.extract_required_tags_and_mentions(doc_text)
        structured_tags = [str(x).strip() for x in (rules.get("required_tags") or []) if str(x).strip()]
        structured_mentions = [str(x).strip() for x in (rules.get("required_mentions") or []) if str(x).strip()]
        req_tags = list(dict.fromkeys([*structured_tags, *req_tags_p, *req_tags_d]))
        req_mentions = list(dict.fromkeys([*structured_mentions, *req_mentions_p, *req_mentions_d]))
        has_page_req = bool(req_tags_p or req_mentions_p or ((structured_tags or structured_mentions) and not (req_tags_d or req_mentions_d)))
        has_doc_req = bool(req_tags_d or req_mentions_d)
        loc = _rule_location(has_page_req, has_doc_req)
        if not combined.strip():
            return (
                "weak",
                ["Missing published clip caption and title; cannot verify required tags or mentions."],
                "",
                loc,
                {},
            )
        combined_low = combined.lower()
        missing_on_page = [
            x for x in (*req_tags_p, *req_mentions_p) if x.lower() not in combined_low
        ]
        missing_doc_only = [
            x for x in (*req_tags_d, *req_mentions_d)
            if x.lower() not in combined_low and x not in missing_on_page
        ]
        missing_structured = [
            x for x in (*structured_tags, *structured_mentions)
            if x.lower() not in combined_low and x not in missing_on_page and x not in missing_doc_only
        ]
        if missing_on_page:
            return (
                "do_not_appeal",
                [f"Clip is missing required campaign-page tag/mention: {', '.join(missing_on_page)}."],
                f"Ensure every clip for this campaign includes {', '.join(missing_on_page)}.",
                "campaign_page",
                {"metric": "missing_tags", "measured": missing_on_page},
            )
        if missing_doc_only:
            return (
                "rule_not_on_campaign_page",
                [f"Clip omitted {', '.join(missing_doc_only)}, which appeared only in a linked doc and not on the campaign page."],
                f"Include {', '.join(missing_doc_only)} on future clips for this campaign.",
                "linked_doc_only",
                {"metric": "missing_tags", "measured": missing_doc_only},
            )
        if missing_structured:
            return (
                "do_not_appeal",
                [f"Clip is missing required campaign tag/mention: {', '.join(missing_structured)}."],
                f"Ensure every clip for this campaign includes {', '.join(missing_structured)}.",
                "campaign_page",
                {"metric": "missing_tags", "measured": missing_structured},
            )
        if req_tags or req_mentions:
            return (
                "strong",
                ["All required campaign tags and mentions are present in the published clip text."],
                "",
                loc,
                {},
            )

    # Length / duration check
    if re.search(r"\b(?:duration|length|too\s*short|too\s*long|seconds?)\b", low):
        dur = clip.get("duration_s")
        lo_p, hi_p = compliance.extract_length_limits(page_text)
        lo_d, hi_d = compliance.extract_length_limits(doc_text)
        lo = lo_p if lo_p is not None else (rules.get("min_length_s") if rules.get("min_length_s") is not None else lo_d)
        hi = hi_p if hi_p is not None else (rules.get("max_length_s") if rules.get("max_length_s") is not None else hi_d)
        loc = _rule_location(lo_p is not None or hi_p is not None, lo_d is not None or hi_d is not None)
        if dur is None or (lo is None and hi is None):
            return ("weak", ["Missing measured clip duration or duration rule limits."], "", loc, {})
        dur_f = float(dur)
        too_short = lo is not None and dur_f < float(lo)
        too_long = hi is not None and dur_f > float(hi)
        if too_short or too_long:
            bound = f"{lo}s-{hi}s"
            if loc == "linked_doc_only":
                return (
                    "rule_not_on_campaign_page",
                    [f"Clip duration ({dur_f:.1f}s) is outside {bound}, stated only in a linked doc."],
                    f"Keep clips for this campaign within {bound}.",
                    loc,
                    {"metric": "duration_s", "measured": dur_f, "required": bound},
                )
            return (
                "do_not_appeal",
                [f"Clip duration ({dur_f:.1f}s) is outside the campaign page limit ({bound})."],
                f"Keep clips for this campaign within {bound}.",
                "campaign_page",
                {"metric": "duration_s", "measured": dur_f, "required": bound},
            )
        return (
            "strong",
            [f"Clip duration ({dur_f:.1f}s) is within the stated length limit."],
            "",
            loc,
            {},
        )

    # Geography / T1 audience check
    if re.search(r"\b(?:t1|tier\s*-?\s*1|geograph\w*|country|audience|us\s*audience)\b", low):
        t1_pct = studio.get("t1_share_pct")
        req_page = parse_min_tier1_pct_from_text(page_text)
        req_doc = parse_min_tier1_pct_from_text(doc_text)
        req_rule = _opt_float(
            rules.get("min_t1_pct") if rules.get("min_t1_pct") is not None else rules.get("min_t1_share_pct")
        )
        if req_page is not None:
            required_pct = req_page
            loc = "campaign_page"
        elif req_doc is not None:
            required_pct = req_doc
            loc = "linked_doc_only"
        elif req_rule is not None:
            required_pct = req_rule
            loc = "campaign_page"
        else:
            on_page = bool(re.search(r"\b(?:t1|tier\s*-?\s*1|geograph\w*|us\s*audience)\b", page_text, re.I))
            in_doc = bool(re.search(r"\b(?:t1|tier\s*-?\s*1|geograph\w*|us\s*audience)\b", doc_text, re.I))
            loc = _rule_location(on_page, in_doc)
            return (
                "weak",
                ["No specific numeric Tier-1 audience percentage minimum could be verified from the campaign rules."],
                "",
                loc,
                {},
            )
        if t1_pct is None:
            return ("weak", ["Missing Studio geography data; cannot verify Tier-1 audience share."], "", loc, {})
        if float(t1_pct) >= required_pct:
            return (
                "strong",
                [f"Studio audience data shows {float(t1_pct):.1f}% Tier-1 viewership, meeting the {required_pct:.1f}% requirement."],
                "",
                loc,
                {},
            )
        if loc == "linked_doc_only":
            return (
                "rule_not_on_campaign_page",
                [f"Tier-1 share ({float(t1_pct):.1f}%) is below {required_pct:.1f}%, and that Tier-1 requirement appears only in a linked doc."],
                f"Target accounts with at least {required_pct:.1f}% Tier-1 audience share for this campaign.",
                loc,
                {"metric": "t1_share_pct", "measured": float(t1_pct), "required": required_pct},
            )
        return (
            "do_not_appeal",
            [f"Studio audience data shows {float(t1_pct):.1f}% Tier-1 viewership, below the campaign page minimum ({required_pct:.1f}%)."],
            f"Target accounts with at least {required_pct:.1f}% Tier-1 audience share for this campaign.",
            "campaign_page",
            {"metric": "t1_share_pct", "measured": float(t1_pct), "required": required_pct},
        )

    return (
        "weak",
        [f"Brief rule rejection ({note}) could not be conclusively verified from local data."],
        f"Review brief rule cited in rejection before clipping again: {note[:160]}",
        "none",
        {},
    )


# ---- Template drafters (field <= 500 chars, full PDF letter <= 1,600 chars) --------------------------

def _clip_disclosure(clip: dict[str, Any]) -> tuple[bool, bool]:
    """Use only posted caption and title when that pair is available."""
    return (
        has_paid_disclosure(
            caption=str(clip.get("caption") or ""),
            title=str(clip.get("title") or ""),
            hashtags=() if clip.get("caption_source") == "handed_text" else clip.get("hashtags") or (),
        ),
        clip.get("paid_label") is True,
    )


def _disclosure_proof_sentence(clip: dict[str, Any]) -> str:
    """Describe only the disclosure the clip actually had (AP20)."""
    has_text, has_label = _clip_disclosure(clip)
    if has_label and has_text:
        return (
            "The published post includes paid-promotion disclosure in its caption/title "
            "and the confirmed platform paid-promotion label."
        )
    if has_label:
        return "The published post has the confirmed platform paid-promotion label."
    if has_text:
        return "The published post includes paid-promotion disclosure in its caption/title."
    return ""


def _measured_engagement_lines(pub: dict[str, Any], studio: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    views = studio.get("views") if studio.get("views") is not None else pub.get("views")
    if views is not None:
        parts.append(f"Views: {int(views):,}")
    if studio.get("engaged_views") is not None:
        ev = int(studio["engaged_views"])
        ev_pct = studio.get("engaged_view_rate_pct")
        if ev_pct is not None:
            parts.append(f"Engaged views: {ev:,} ({float(ev_pct):.1f}% of views)")
        else:
            parts.append(f"Engaged views: {ev:,}")
    if studio.get("stayed_to_watch_pct") is not None:
        parts.append(f"Stayed to watch: {float(studio['stayed_to_watch_pct']):.1f}%")
    if studio.get("avg_view_duration_s") is not None:
        avd = int(studio["avg_view_duration_s"])
        dur = studio.get("duration_s")
        if dur:
            parts.append(f"Average view duration: {avd}s on a {int(dur)}s clip")
        else:
            parts.append(f"Average view duration: {avd}s")
    if studio.get("watch_time_hours") is not None:
        parts.append(f"Watch time: {float(studio['watch_time_hours']):.1f} hours")
    traffic = studio.get("traffic_sources")
    if isinstance(traffic, dict) and traffic:
        top_items = sorted(traffic.items(), key=lambda kv: -float(kv[1]))[:3]
        t_str = ", ".join(f"{k.replace('_', ' ')} {float(v):.1f}%" for k, v in top_items)
        parts.append(f"Traffic sources: {t_str}")
    tv_pct = _extract_tv_watch_time_pct(studio)
    if tv_pct is not None:
        parts.append(f"TV share of watch time (not views): {tv_pct:.1f}%")
    likes = pub.get("likes") if pub.get("likes") is not None else studio.get("likes")
    comments = pub.get("comments") if pub.get("comments") is not None else studio.get("comments")
    if likes is not None:
        c_str = f", {int(comments):,} comments" if comments is not None else ""
        parts.append(f"Public interactions: {int(likes):,} likes{c_str}")
    return parts


def _compact_measured_engagement(pub: dict[str, Any], studio: dict[str, Any]) -> str:
    """Compact strongest-proof-first summary of measured Studio analytics for the 500-char box."""
    parts: list[str] = []
    views = studio.get("views") if studio.get("views") is not None else pub.get("views")
    if views is not None:
        parts.append(f"{int(views):,} views")
    traffic = studio.get("traffic_sources")
    if isinstance(traffic, dict) and traffic:
        top_items = sorted(traffic.items(), key=lambda kv: -float(kv[1]))[:2]
        t_str = ", ".join(f"{k.replace('_', ' ')} {float(v):.1f}%" for k, v in top_items)
        parts.append(t_str)
    elif studio.get("organic_share_pct") is not None:
        parts.append(f"{float(studio['organic_share_pct']):.1f}% organic traffic")
    if studio.get("stayed_to_watch_pct") is not None:
        parts.append(f"{float(studio['stayed_to_watch_pct']):.1f}% stayed")
    if studio.get("avg_view_duration_s") is not None:
        avd = int(studio["avg_view_duration_s"])
        dur = studio.get("duration_s")
        parts.append(f"{avd}s avg on {int(dur)}s clip" if dur else f"{avd}s avg view")
    likes = pub.get("likes") if pub.get("likes") is not None else studio.get("likes")
    comments = pub.get("comments") if pub.get("comments") is not None else studio.get("comments")
    if likes is not None:
        c_str = f", {int(comments):,} comments" if comments is not None else ""
        parts.append(f"{int(likes):,} likes{c_str}")
    if not parts:
        return ""
    return "Studio proof: " + "; ".join(parts) + "."


def _attachment_summary_line(upload_files: Sequence[dict[str, Any]] | None) -> str:
    """Describe ONLY the files actually present in `upload_files`, naming each file accurately."""
    items = [f for f in (upload_files or ()) if isinstance(f, dict) and f.get("path")]
    if not items:
        return ""
    pdfs: list[str] = []
    recs: list[str] = []
    shots: list[str] = []
    others: list[str] = []
    for f in items:
        name = Path(str(f["path"])).name
        kind = str(f.get("kind") or "other").strip().lower()
        if kind == "studio_pdf":
            pdfs.append(name)
        elif kind == "screen_recording":
            recs.append(name)
        elif kind == "screenshot" and name.startswith("ig_"):
            others.append(f"Instagram dashboard screenshot ({name})")
        elif kind == "screenshot":
            shots.append(name)
        else:
            others.append(name)
    parts: list[str] = []
    if pdfs:
        parts.append(f"Studio analytics PDF ({', '.join(pdfs)})")
    if recs:
        parts.append(f"uncut Studio screen recording ({', '.join(recs)})")
    if shots:
        label = "Studio screenshot" if len(shots) == 1 else f"{len(shots)} Studio screenshots"
        parts.append(f"{label} ({', '.join(shots)})")
    if others:
        parts.append(", ".join(others))
    if not parts:
        return ""
    return "Attached files: " + "; ".join(parts) + "."


def _pdf_has_letter_marker(pdf_path: Path) -> bool:
    try:
        if not pdf_path.is_file():
            return False
        raw = pdf_path.read_bytes()
        return PDF_LETTER_MARKER.encode("latin-1") in raw or b"/AutoclipLetterPage 1" in raw
    except OSError:
        return False


def _pack_has_letter_page(evidence: dict[str, Any]) -> bool:
    """True ONLY when the upload pack actually contains a PDF whose page 1 is the full letter."""
    upload_files = evidence.get("upload_files") or []
    pdf_items = [
        f for f in upload_files
        if isinstance(f, dict) and str(f.get("kind") or "").strip().lower() == "studio_pdf" and f.get("path")
    ]
    if not pdf_items:
        return False
    if "pdf_has_letter_page" in evidence and evidence["pdf_has_letter_page"] is not None:
        return bool(evidence["pdf_has_letter_page"])
    for item in pdf_items:
        if "has_letter_page" in item and item["has_letter_page"] is not None:
            return bool(item["has_letter_page"])
    for item in pdf_items:
        if _pdf_has_letter_marker(Path(str(item["path"]))):
            return True
    return False


def _fit_whole_blocks(
    prioritized_blocks: list[tuple[int, str]], budget: int, measure: Callable[[str], int] = len,
) -> str:
    """Join blocks to fit within `budget` by dropping whole blocks, least important first.

    Never truncates a sentence in the middle with '...'.
    """
    if budget <= 0:
        return ""
    active: list[tuple[int, int, str]] = [
        (idx, prio, txt.strip())
        for idx, (prio, txt) in enumerate(prioritized_blocks)
        if txt and txt.strip()
    ]
    if not active:
        return ""

    def _render(items: list[tuple[int, int, str]]) -> str:
        return "\n\n".join(txt for _i, _p, txt in sorted(items, key=lambda x: x[0]))

    while len(active) > 1 and measure(_render(active)) > budget:
        # Drop the lowest-priority block; break ties by dropping the later block first
        drop_pos = min(range(len(active)), key=lambda k: (active[k][1], -active[k][0]))
        active.pop(drop_pos)

    rendered = _render(active)
    if measure(rendered) <= budget:
        return rendered

    # If even the single highest-priority block exceeds budget, keep complete sentences only
    sentences = re.split(r"(?<=[.!?])\s+", rendered)
    kept: list[str] = []
    for sent in sentences:
        cand = " ".join([*kept, sent]).strip()
        if measure(cand) <= budget:
            kept.append(sent)
        else:
            break
    return " ".join(kept).strip()


def _quote_blocks_for_text(quotes: Sequence[dict[str, Any]]) -> list[tuple[int, str]]:
    """Build prioritized text blocks from already-scoped platform rule quotes."""
    out: list[tuple[int, str]] = []
    for q in quotes:
        qid = str(q.get("id") or "")
        if qid == "yt_shorts_views":
            out.append((50, YT_VIEWS_BLOCK))
        elif qid == "yt_tv_coviews":
            tv_pct = q.get("tv_watch_time_pct")
            tv_clause = (
                f"On this clip, Studio shows TV as {float(tv_pct):.1f}% share of watch time (not views)."
                if tv_pct is not None
                else "Studio reports TV share as share of watch time, not views."
            )
            out.append((
                45,
                f"YouTube Help (video watch pages) also states: \"{YT_COVIEW_QUOTE}\" {tv_clause}",
            ))
    return out


def draft_full_letter(
    evidence: dict[str, Any],
    verdict_info: dict[str, Any],
    about: str = "",
    *,
    max_chars: int = FULL_LETTER_MAX_CHARS,
) -> str:
    """Draft the full appeal letter (<= 1,600 chars) placed on page 1 of the PDF (AP18, AP20, AP21).

    Same honesty rules as `draft_appeal`:
      - Measured numbers only, never answers unmade accusations.
      - Account comparison line ONLY when `account_comparison.supports_appeal` is True.
      - Scoped platform rule quotes ONLY from `select_rule_quotes` (zero YouTube quotes on IG/TikTok).
      - Never claims the owner made or posted the clip.
      - Never claims an ad label the clip did not have.
      - Whole blocks dropped least-important first; never cuts mid-sentence; zero em dashes.
    """
    verdict = str(verdict_info.get("verdict") or "weak")
    if verdict == "do_not_appeal":
        return ""

    sub = evidence.get("submission") or {}
    pub = evidence.get("public_metrics") or {}
    studio = evidence.get("studio_analytics") or {}
    clip = evidence.get("clip") or {}
    upload_files = evidence.get("upload_files") or []
    comparison = _resolve_comparison(evidence)
    quotes = select_rule_quotes(evidence, verdict_info)

    category = str(sub.get("category") or "other")
    note = str(sub.get("rejection_note") or "").strip()
    camp_title = str(sub.get("campaign_title") or sub.get("campaign_id") or "this campaign").strip()
    shortfall = verdict_info.get("shortfall") or {}
    attach_line = _attachment_summary_line(upload_files)
    comp_line = format_comparison_draft_line(comparison)

    blocks: list[tuple[int, str]] = []

    if verdict == "rule_not_on_campaign_page":
        blocks.append((100, f"Hello, this is an appeal of the rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        metric = shortfall.get("metric")
        if metric == "engagement_pct":
            meas = shortfall.get("measured")
            req = shortfall.get("required")
            blocks.append((
                90,
                f"To be direct, the clip's like/comment engagement rate was {float(meas):.2f}%, "
                f"which is below the {float(req):.2f}% figure written in the linked document.",
            ))
            eng_lines = _measured_engagement_lines(pub, studio)
            if eng_lines:
                blocks.append((80, "Measured Studio analytics show organic reach: " + "; ".join(eng_lines) + "."))
            if comp_line:
                blocks.append((55, comp_line))
            blocks.extend(_quote_blocks_for_text(quotes))
        elif metric == "followers":
            blocks.append((
                90,
                f"To be direct, this account has {int(shortfall['measured']):,} followers, "
                f"which is below the {int(shortfall['required']):,} figure listed outside the campaign page.",
            ))
        elif metric == "duration_s":
            blocks.append((
                90,
                f"To be direct, the clip length was {float(shortfall['measured']):.1f}s, "
                f"outside the {shortfall['required']} limit listed outside the campaign page.",
            ))
        elif metric == "missing_tags":
            blocks.append((
                90,
                f"To be direct, the clip did not include {', '.join(shortfall.get('measured') or [])}, "
                "which was written outside the campaign page.",
            ))
        elif metric == "t1_share_pct":
            blocks.append((
                90,
                f"To be direct, measured Tier-1 share was {float(shortfall['measured']):.1f}%, "
                "and that threshold was written outside the campaign page.",
            ))
        blocks.append((
            95,
            f"Content Rewards says: \"{CR_RULE_QUOTE}\" This rule was not on the campaign page itself, "
            "so please reconsider this rejection.",
        ))
        if attach_line:
            blocks.append((60, attach_line))

    elif category == "engagement":
        blocks.append((100, f"Hello, this is an appeal of the engagement rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        eng_lines = _measured_engagement_lines(pub, studio)
        if eng_lines:
            blocks.append((
                90,
                "Measured Studio analytics for this clip show organic delivery and real viewer engagement: "
                + "; ".join(eng_lines)
                + ".",
            ))
        if comp_line:
            blocks.append((55, comp_line))
        blocks.extend(_quote_blocks_for_text(quotes))
        if attach_line:
            blocks.append((60, attach_line))

    elif category == "disclosure":
        blocks.append((100, f"Hello, this is an appeal of the disclosure rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        disc_line = _disclosure_proof_sentence(clip)
        if disc_line:
            blocks.append((90, disc_line))
        if attach_line:
            blocks.append((60, attach_line))

    elif category == "follower_req":
        blocks.append((100, f"Hello, this is an appeal of the follower-requirement rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        if pub.get("account_followers") is not None:
            blocks.append((
                90,
                f"Measured account followers: {int(pub['account_followers']):,}, which meets the campaign requirement.",
            ))
        if attach_line:
            blocks.append((60, attach_line))

    elif category == "brief_rule":
        blocks.append((100, f"Hello, this is an appeal of the brief-rule rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        for r in verdict_info.get("reasons") or []:
            if r:
                blocks.append((85, str(r)))
        if clip.get("duration_s") is not None and re.search(r"duration|length|short|long|second", note, re.I):
            blocks.append((80, f"Measured clip duration: {float(clip['duration_s']):.1f}s."))
        if studio.get("t1_share_pct") is not None and re.search(r"t1|tier\s*1|geograph|audience|country", note, re.I):
            geos = studio.get("top_geographies") or {}
            g_str = ", ".join(f"{k} {float(v):.1f}%" for k, v in list(geos.items())[:4])
            blocks.append((80, f"Measured Studio geography: Tier-1 {float(studio['t1_share_pct']):.1f}% ({g_str})."))
        if attach_line:
            blocks.append((60, attach_line))

    elif category == "no_reason":
        blocks.append((100, f"Hello, this is an appeal of the rejection on {camp_title}, as no specific rejection reason was provided."))
        eng_lines = _measured_engagement_lines(pub, studio)
        if eng_lines:
            blocks.append((80, "Measured clip metrics: " + "; ".join(eng_lines) + "."))
        if attach_line:
            blocks.append((60, attach_line))
        blocks.append((30, "Please review the submission or share which campaign-page requirement was not met."))

    else:
        blocks.append((100, f"Hello, this is an appeal of the rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        if attach_line:
            blocks.append((60, attach_line))
        blocks.append((30, "Please review the submission details and reconsider the rejection."))

    about_clean = str(about or "").strip().replace("\u2014", " - ")
    if about_clean:
        if len(about_clean) <= max_chars:
            sep = "\n\n"
            budget = max_chars - len(about_clean) - len(sep)
            body = _fit_whole_blocks(blocks, budget)
            out = f"{body}{sep}{about_clean}" if body else about_clean
            return out
        blocks.append((35, about_clean))

    return _fit_whole_blocks(blocks, max_chars).replace("\u2014", " - ")


def draft_appeal(
    evidence: dict[str, Any],
    verdict_info: dict[str, Any],
    about: str = "",
) -> str:
    """Draft the short appeal field text (<= DRAFT_MAX_CHARS = 500 chars) (AP6, AP17, AP19-AP22).

    Rules:
      - At most 500 characters, whole sentences/blocks only (never truncates mid-sentence).
      - Strongest measured proof first.
      - Includes one line on the account comparison ONLY when AP19 allows it (`supports_appeal` is True).
      - Scoped platform rule quotes ONLY from `select_rule_quotes` (zero YouTube quotes on IG/TikTok).
      - Never answers an unmade accusation; never writes that the owner made or posted the clip;
        never claims an ad label the clip did not have.
      - Ends with `PDF_LETTER_POINTER` ONLY when page 1 of the PDF (the full letter) is really in the pack.
    """
    verdict = str(verdict_info.get("verdict") or "weak")
    if verdict == "do_not_appeal":
        return ""

    sub = evidence.get("submission") or {}
    pub = evidence.get("public_metrics") or {}
    studio = evidence.get("studio_analytics") or {}
    clip = evidence.get("clip") or {}
    upload_files = evidence.get("upload_files") or []
    comparison = _resolve_comparison(evidence)
    quotes = select_rule_quotes(evidence, verdict_info)
    has_letter_page = _pack_has_letter_page(evidence)

    category = str(sub.get("category") or "other")
    note = str(sub.get("rejection_note") or "").strip()
    camp_title = str(sub.get("campaign_title") or sub.get("campaign_id") or "this campaign").strip()
    shortfall = verdict_info.get("shortfall") or {}
    attach_line = _attachment_summary_line(upload_files)
    comp_line = format_comparison_draft_line(comparison)
    compact_eng = _compact_measured_engagement(pub, studio)

    blocks: list[tuple[int, str]] = []

    if verdict == "rule_not_on_campaign_page":
        metric = shortfall.get("metric")
        if metric == "engagement_pct":
            meas = shortfall.get("measured")
            req = shortfall.get("required")
            blocks.append((
                100,
                f"Appealing {camp_title}: the {float(req):.2f}% engagement rule was only in a linked doc, "
                f"not the campaign page (clip measured {float(meas):.2f}%).",
            ))
            if compact_eng:
                blocks.append((92, compact_eng))
            blocks.append((96, f"Content Rewards says: \"{CR_RULE_QUOTE}\""))
            if comp_line:
                blocks.append((65, comp_line))
            blocks.extend(_quote_blocks_for_text(quotes))
        elif metric == "followers":
            blocks.append((
                100,
                f"Appealing {camp_title}: this account has {int(shortfall['measured']):,} followers, "
                f"and the {int(shortfall['required']):,} minimum was only outside the campaign page.",
            ))
            blocks.append((96, f"Content Rewards says: \"{CR_RULE_QUOTE}\""))
        elif metric == "duration_s":
            blocks.append((
                100,
                f"Appealing {camp_title}: clip length was {float(shortfall['measured']):.1f}s, "
                f"and the {shortfall['required']} limit was only outside the campaign page.",
            ))
            blocks.append((96, f"Content Rewards says: \"{CR_RULE_QUOTE}\""))
        elif metric == "missing_tags":
            blocks.append((
                100,
                f"Appealing {camp_title}: {', '.join(shortfall.get('measured') or [])} "
                "was required only outside the campaign page.",
            ))
            blocks.append((96, f"Content Rewards says: \"{CR_RULE_QUOTE}\""))
        elif metric == "t1_share_pct":
            blocks.append((
                100,
                f"Appealing {camp_title}: measured Tier-1 share was {float(shortfall['measured']):.1f}%, "
                "and that threshold was only outside the campaign page.",
            ))
            blocks.append((96, f"Content Rewards says: \"{CR_RULE_QUOTE}\""))
        else:
            blocks.append((100, f"Appealing {camp_title}: this rule was not on the campaign page."))
            blocks.append((96, f"Content Rewards says: \"{CR_RULE_QUOTE}\""))
        if attach_line and not has_letter_page:
            blocks.append((70, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))

    elif category == "engagement":
        if compact_eng:
            blocks.append((100, f"Appealing the engagement rejection on {camp_title}. {compact_eng}"))
        else:
            blocks.append((100, f"Appealing the engagement rejection on {camp_title}."))
        if comp_line:
            blocks.append((72, comp_line))
        if attach_line and not has_letter_page:
            blocks.append((75, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))
        blocks.extend(_quote_blocks_for_text(quotes))
        if note:
            blocks.append((30, f"Rejection note: \"{note}\"."))

    elif category == "disclosure":
        disc_line = _disclosure_proof_sentence(clip)
        if disc_line:
            blocks.append((100, f"Appealing the disclosure rejection on {camp_title}. {disc_line}"))
        else:
            blocks.append((100, f"Appealing the disclosure rejection on {camp_title}."))
        if attach_line and not has_letter_page:
            blocks.append((75, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))
        if note:
            blocks.append((30, f"Rejection note: \"{note}\"."))

    elif category == "follower_req":
        if pub.get("account_followers") is not None:
            blocks.append((
                100,
                f"Appealing the follower-requirement rejection on {camp_title}. "
                f"Measured account followers: {int(pub['account_followers']):,}.",
            ))
        else:
            blocks.append((100, f"Appealing the follower-requirement rejection on {camp_title}."))
        if attach_line and not has_letter_page:
            blocks.append((75, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))

    elif category == "brief_rule":
        blocks.append((100, f"Appealing the brief-rule rejection on {camp_title}."))
        for r in verdict_info.get("reasons") or []:
            if r:
                blocks.append((90, str(r)))
        if clip.get("duration_s") is not None and re.search(r"duration|length|short|long|second", note, re.I):
            blocks.append((85, f"Measured clip duration: {float(clip['duration_s']):.1f}s."))
        if studio.get("t1_share_pct") is not None and re.search(r"t1|tier\s*1|geograph|audience|country", note, re.I):
            geos = studio.get("top_geographies") or {}
            g_str = ", ".join(f"{k} {float(v):.1f}%" for k, v in list(geos.items())[:4])
            blocks.append((85, f"Measured Studio geography: Tier-1 {float(studio['t1_share_pct']):.1f}% ({g_str})."))
        if attach_line and not has_letter_page:
            blocks.append((70, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))

    elif category == "no_reason":
        if compact_eng:
            blocks.append((100, f"Appealing the rejection on {camp_title} (no reason was given). {compact_eng}"))
        else:
            blocks.append((100, f"Appealing the rejection on {camp_title}, as no specific reason was provided."))
        if attach_line and not has_letter_page:
            blocks.append((70, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))
        blocks.append((30, "Please review the submission or share which campaign-page rule was not met."))

    else:
        blocks.append((100, f"Appealing the rejection on {camp_title}."))
        if note:
            blocks.append((40, f"Rejection note: \"{note}\"."))
        if attach_line and not has_letter_page:
            blocks.append((70, attach_line))
        elif attach_line:
            blocks.append((42, attach_line))
        blocks.append((30, "Please review the submission details and reconsider the rejection."))

    about_clean = str(about or "").strip().replace("\u2014", " - ")
    if about_clean and len(about_clean) < DRAFT_MAX_CHARS:
        # Keep `about` as a whole block (priority 58) so it fits cleanly when short,
        # and drops cleanly as a whole block (living verbatim on PDF page 1) if too long.
        blocks.append((58, about_clean))

    blocks = [(priority, block.replace("\u2014", " - ")) for priority, block in blocks]

    # Last sentence pointing to PDF page 1 ONLY when that page is really in the pack.
    if has_letter_page:
        sep = "\n\n"
        pointer_budget = DRAFT_MAX_CHARS - len(PDF_LETTER_POINTER) - len(sep)
        if pointer_budget > 0:
            body = _fit_whole_blocks(blocks, pointer_budget, draft_field_length)
            out = f"{body}{sep}{PDF_LETTER_POINTER}" if body else PDF_LETTER_POINTER
            return out

    return _fit_whole_blocks(blocks, DRAFT_MAX_CHARS, draft_field_length)


# ---- Rejection feedback loop -------------------------------------------------------------------------

def apply_rejection_feedback(
    conn: sqlite3.Connection,
    cfg: Config,
    appeal_row: dict[str, Any] | sqlite3.Row,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Record rejection class feedback so future clips adapt (engagement, disclosure, brief rule, follower req)."""
    row = dict(appeal_row)
    sub_id = str(row.get("submission_id") or "")
    if not sub_id:
        return None
    category = str(row.get("category") or "other")
    camp_id = str(row.get("campaign_id") or "")
    acct_id = str(row.get("account_id") or "")
    platform = str(row.get("platform") or "")
    verdict = str(row.get("verdict") or "")
    outcome = str(row.get("outcome") or "")
    next_time = str(row.get("next_time") or "").strip()
    note = str(row.get("rejection_note") or "").strip()
    now_iso = iso(_aware_utc(now))

    action = ""
    detail = ""

    if category == "disclosure" and (verdict == "do_not_appeal" or outcome == "lost"):
        action = "require_disclosure"
        detail = next_time or f"Require paid-promotion disclosure (#ad) on future clips for {camp_id}."
        if camp_id:
            db.kv_set(
                conn,
                f"feedback:require_disclosure:{camp_id}",
                json.dumps({"submission_id": sub_id, "applied_at": now_iso, "detail": detail}),
                commit=False,
            )

    elif category == "engagement":
        action = "engagement_minimum_check"
        detail = next_time or f"Engagement rejection on {camp_id} ({acct_id}); verify account engagement minimum."
        if camp_id and acct_id:
            db.kv_set(
                conn,
                f"feedback:engagement:{camp_id}:{acct_id}",
                json.dumps({"submission_id": sub_id, "applied_at": now_iso, "detail": detail}),
                commit=False,
            )

    elif category == "follower_req" and (verdict in ("do_not_appeal", "rule_not_on_campaign_page") or outcome == "lost"):
        action = "follower_req_block"
        detail = next_time or f"Skip account {acct_id} for campaign {camp_id} due to follower minimum."
        if camp_id and acct_id:
            db.kv_set(
                conn,
                f"feedback:follower_block:{camp_id}:{acct_id}",
                json.dumps({"submission_id": sub_id, "applied_at": now_iso, "detail": detail}),
                commit=False,
            )

    elif category == "brief_rule" and (next_time or verdict in ("do_not_appeal", "rule_not_on_campaign_page") or outcome == "lost"):
        action = "brief_rule_note"
        detail = next_time or f"Follow brief rule cited in rejection: {note[:160]}"
        if camp_id:
            key = f"feedback:brief_rule:{camp_id}"
            existing = _safe_json_loads(db.kv_get(conn, key), [])
            if not isinstance(existing, list):
                existing = []
            if not any(isinstance(x, dict) and x.get("submission_id") == sub_id for x in existing):
                existing.append({"submission_id": sub_id, "applied_at": now_iso, "detail": detail})
                db.kv_set(conn, key, json.dumps(existing[-20:]), commit=False)

    if not action:
        return None

    conn.execute(
        """INSERT INTO rejection_feedback(
             submission_id, campaign_id, account_id, platform, category, action, detail, applied_at, active
           ) VALUES (?,?,?,?,?,?,?,?,1)
           ON CONFLICT(submission_id) DO UPDATE SET
             category=excluded.category, action=excluded.action, detail=excluded.detail,
             applied_at=excluded.applied_at, active=1""",
        (sub_id, camp_id, acct_id, platform, category, action, detail, now_iso),
    )
    fb = {"category": category, "action": action, "detail": detail, "applied_at": now_iso}
    conn.execute(
        "UPDATE appeals SET feedback_json=?, updated_at=? WHERE submission_id=?",
        (json.dumps(fb), now_iso, sub_id),
    )
    conn.commit()
    return fb


def list_feedback_changes(
    conn: sqlite3.Connection,
    *,
    active_only: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return feedback actions taken because of rejections/appeals, newest first."""
    where = "WHERE active=1" if active_only else ""
    rows = conn.execute(
        f"""SELECT submission_id, campaign_id, account_id, platform, category, action, detail, applied_at
            FROM rejection_feedback {where}
            ORDER BY applied_at DESC, id DESC LIMIT ?""",
        (int(limit),),
    ).fetchall()
    return [dict(r) for r in rows]


def campaign_requires_disclosure_feedback(conn: sqlite3.Connection, campaign_id: str) -> bool:
    """True when a prior disclosure rejection flagged this campaign to include paid-promotion disclosure."""
    if not campaign_id:
        return False
    return db.kv_get(conn, f"feedback:require_disclosure:{campaign_id}") is not None


def account_follower_blocked_feedback(
    conn: sqlite3.Connection,
    campaign_id: str,
    account_id: str,
) -> dict[str, Any] | None:
    """Return stored follower-block feedback for (campaign_id, account_id), or None."""
    if not campaign_id or not account_id:
        return None
    raw = db.kv_get(conn, f"feedback:follower_block:{campaign_id}:{account_id}")
    data = _safe_json_loads(raw, None)
    return data if isinstance(data, dict) else None


# ---- Discovery & Evidence gathering ------------------------------------------------------------------

def _campaign_org_verified(camp: Any) -> int | None:
    if camp is None:
        return None
    sf = getattr(camp, "score_factors", None) or {}
    inp = sf.get("inputs") if isinstance(sf, dict) else {}
    if isinstance(inp, dict) and isinstance(inp.get("org_verified"), bool):
        return 1 if inp["org_verified"] else 0
    return None


def _campaign_org_name(camp: Any) -> str:
    if camp is None:
        return ""
    sf = getattr(camp, "score_factors", None) or {}
    inp = sf.get("inputs") if isinstance(sf, dict) else {}
    return str(inp.get("org_name") or "").strip() if isinstance(inp, dict) else ""


def discover_rejections(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Create at most one `appeals` row for each rejected submission (`cr_status='rejected'`)."""
    now_dt = _aware_utc(now)
    now_iso = iso(now_dt)
    settings = get_settings(cfg)

    rows = conn.execute(
        """SELECT s.id AS submission_id, s.cr_submission_id, s.post_id, s.campaign_id,
                  s.rejection_note, s.cr_reviewed_at, s.submitted_at,
                  p.account_id, p.platform, p.clip_id, p.post_url, p.post_id AS platform_post_id
           FROM submissions s
           LEFT JOIN posts p ON p.id = s.post_id
           WHERE LOWER(COALESCE(s.cr_status, '')) = 'rejected'
             AND NOT EXISTS (SELECT 1 FROM appeals a WHERE a.submission_id = s.id)
           ORDER BY COALESCE(s.cr_reviewed_at, s.submitted_at) ASC"""
    ).fetchall()

    created: list[str] = []
    for r in rows:
        sub_id = str(r["submission_id"])
        camp = db.get_campaign(conn, str(r["campaign_id"] or "")) if r["campaign_id"] else None
        clip = db.get_clip(conn, str(r["clip_id"] or "")) if r["clip_id"] else None
        title = ""
        if clip is not None:
            title = str(getattr(clip, "title", "") or getattr(clip, "hook", "") or "")
        note = str(r["rejection_note"] or "").strip()
        cat = classify_rejection(note)
        rej_dt = _parse_iso(r["cr_reviewed_at"]) or _parse_iso(r["submitted_at"]) or now_dt
        deadline_dt = rej_dt + timedelta(days=settings.deadline_days)
        org_ver = _campaign_org_verified(camp)
        ev_dir = str(cfg.appeals_dir / sub_id)

        conn.execute(
            """INSERT OR IGNORE INTO appeals(
                 submission_id, cr_submission_id, post_id, campaign_id, account_id, platform,
                 clip_title, rejection_note, category, rejected_at, deadline_at, org_verified,
                 state, evidence_dir, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                sub_id,
                r["cr_submission_id"],
                r["post_id"],
                r["campaign_id"],
                r["account_id"],
                r["platform"],
                title,
                note,
                cat,
                iso(rej_dt),
                iso(deadline_dt),
                org_ver,
                "pending_evidence",
                ev_dir,
                now_iso,
                now_iso,
            ),
        )
        created.append(sub_id)
    if created:
        conn.commit()
    return created


def _read_db_public_metrics(conn: sqlite3.Connection, sub_row: sqlite3.Row, account_id: str | None) -> dict[str, Any]:
    """Read measured public metrics from local DB only (never opens public watch pages)."""
    out: dict[str, Any] = {
        "views": sub_row["cr_views"],
        "likes": sub_row["cr_likes"],
        "comments": sub_row["cr_comments"],
        "shares": None,
        "account_followers": None,
        "read_at": sub_row["cr_reviewed_at"] if "cr_reviewed_at" in sub_row.keys() else None,
    }
    post_id = sub_row["post_id"]
    if post_id is not None:
        mrow = conn.execute(
            "SELECT views, likes, comments, source, ts FROM metrics WHERE post_id=? ORDER BY ts DESC LIMIT 1",
            (int(post_id),),
        ).fetchone()
        if mrow is not None:
            if out["views"] is None and mrow["views"] is not None:
                out["views"] = int(mrow["views"])
            if out["likes"] is None and mrow["likes"] is not None:
                out["likes"] = int(mrow["likes"])
            if out["comments"] is None and mrow["comments"] is not None:
                out["comments"] = int(mrow["comments"])
            if mrow["ts"]:
                out["read_at"] = str(mrow["ts"])
    if account_id:
        foll_raw = db.kv_get(conn, f"account_followers:{account_id}")
        if foll_raw is not None:
            try:
                out["account_followers"] = int(foll_raw)
            except (TypeError, ValueError):
                pass
    return out


def _row_to_clip_dict(
    conn: sqlite3.Connection,
    r: sqlite3.Row,
    *,
    default_campaign_title: str = "",
) -> dict[str, Any]:
    clip = db.get_clip(conn, str(r["clip_id"] or "")) if r["clip_id"] else None
    views = r["cr_views"]
    likes = r["cr_likes"]
    comments = r["cr_comments"]
    read_at = r["cr_reviewed_at"] if "cr_reviewed_at" in r.keys() else None
    mrow = conn.execute(
        "SELECT views, likes, comments, ts FROM metrics WHERE post_id=? ORDER BY ts DESC LIMIT 1",
        (int(r["post_id"]),),
    ).fetchone()
    if mrow is not None:
        views = views if views is not None else mrow["views"]
        likes = likes if likes is not None else mrow["likes"]
        comments = comments if comments is not None else mrow["comments"]
        if mrow["ts"]:
            read_at = str(mrow["ts"])
    camp_id = str(r["resolved_campaign_id"] or "")
    return {
        "submission_id": r["submission_id"] or "",
        "post_id": r["post_id"],
        "platform_post_id": r["platform_post_id"],
        "campaign_id": camp_id,
        "campaign_title": default_campaign_title if camp_id else "",
        "account_id": r["account_id"],
        "platform": r["platform"],
        "title": getattr(clip, "title", "") if clip else "",
        "post_url": r["post_url"] or "",
        "posted_at": r["posted_at"] or "",
        "status": r["status"] or "",
        "cr_status": r["cr_status"] or "",
        "views": views,
        "likes": likes,
        "comments": comments,
        "read_at": read_at,
    }


def _collect_campaign_clips_from_db(
    conn: sqlite3.Connection,
    campaign_id: str,
    account_id: str,
    campaign_title: str = "",
) -> list[dict[str, Any]]:
    """Collect every published clip of ours on (campaign_id, account_id) for the multi-clip Studio PDF."""
    rows = conn.execute(
        """SELECT s.id AS submission_id, s.cr_status, s.status, s.cr_views, s.cr_likes, s.cr_comments, s.cr_reviewed_at,
                  COALESCE(s.campaign_id, cl.campaign_id, '') AS resolved_campaign_id,
                  p.id AS post_id, p.post_id AS platform_post_id, p.account_id, p.platform, p.post_url, p.posted_at, p.clip_id
           FROM posts p
           LEFT JOIN submissions s ON s.post_id = p.id
           LEFT JOIN clips cl ON cl.id = p.clip_id
           WHERE p.account_id = ?
             AND COALESCE(s.campaign_id, cl.campaign_id) = ?
             AND LOWER(COALESCE(p.status, '')) = 'published'
           ORDER BY p.posted_at ASC, p.id ASC""",
        (account_id, campaign_id),
    ).fetchall()
    return [_row_to_clip_dict(conn, r, default_campaign_title=campaign_title) for r in rows]


def _collect_account_clips_from_db(
    conn: sqlite3.Connection,
    campaign_id: str,
    account_id: str,
    *,
    rejected_submission_id: str = "",
    rejected_post_id: int | None = None,
    campaign_title: str = "",
    max_other_clips: int = COMPARISON_MAX_CLIPS,
) -> list[dict[str, Any]]:
    """Collect clips on the SAME account for comparison (AP19).

    Returns all same-campaign clips on `account_id`, plus (when fewer than 3 OTHER
    same-campaign clips exist) up to `max_other_clips` recent other published clips
    on the same account.
    """
    same_camp = _collect_campaign_clips_from_db(conn, campaign_id, account_id, campaign_title=campaign_title)
    other_same_camp_count = sum(
        1
        for c in same_camp
        if not (
            (rejected_submission_id and str(c.get("submission_id") or "") == rejected_submission_id)
            or (rejected_post_id is not None and c.get("post_id") == rejected_post_id)
        )
    )
    if other_same_camp_count >= COMPARISON_SAME_CAMPAIGN_MIN or not account_id:
        return same_camp

    extra_rows = conn.execute(
        """SELECT s.id AS submission_id, s.cr_status, s.status, s.cr_views, s.cr_likes, s.cr_comments, s.cr_reviewed_at,
                  COALESCE(s.campaign_id, cl.campaign_id, '') AS resolved_campaign_id,
                  p.id AS post_id, p.post_id AS platform_post_id, p.account_id, p.platform, p.post_url, p.posted_at, p.clip_id
           FROM posts p
           LEFT JOIN submissions s ON s.post_id = p.id
           LEFT JOIN clips cl ON cl.id = p.clip_id
           WHERE p.account_id = ?
             AND COALESCE(s.campaign_id, cl.campaign_id, '') != ?
             AND LOWER(COALESCE(p.status, '')) = 'published'
           ORDER BY p.posted_at DESC, p.id DESC
           LIMIT ?""",
        (account_id, campaign_id, max(0, int(max_other_clips))),
    ).fetchall()
    extras = [_row_to_clip_dict(conn, r) for r in extra_rows]
    return same_camp + extras


def _read_campaign_rule_texts(conn: sqlite3.Connection, campaign_id: str) -> tuple[str, str, Any]:
    """Return `(campaign_page_text, linked_doc_text, campaign_obj)` cleanly separated."""
    camp = db.get_campaign(conn, campaign_id) if campaign_id else None
    page_parts: list[str] = []
    if camp is not None:
        if getattr(camp, "title", ""):
            page_parts.append(str(camp.title))
        if getattr(camp, "brief_text", ""):
            page_parts.append(str(camp.brief_text))
        mem = memberrules.text(conn, camp)
        if mem and mem not in "\n".join(page_parts):
            page_parts.append(mem)
    page_text = "\n\n".join(p.strip() for p in page_parts if p and p.strip())

    doc_text = ""
    if camp is not None:
        try:
            doc_text = str(rulelinks.text(conn, camp) or "").strip()
        except Exception:
            doc_text = ""
    return page_text, doc_text, camp


MAX_EVIDENCE_RETRIES = 3


def _read_real_posted_text_and_label(
    conn: sqlite3.Connection,
    prow: sqlite3.Row | None,
    clip: Any,
    arow: sqlite3.Row,
    platform: str,
) -> dict[str, Any]:
    """Resolve the real caption/title handed to the site and YouTube paid label status.

    Priority for caption/title (Fault D):
      1. The saved caption from `post.read_handed_text` (plus title on YouTube), including blank values.
      2. `exactcaption.get(conn, clip_id)`
      3. stored clip caption/title
    Paid label:
      - kv `adlabel:youtube:<idempotency_key>` == `'confirmed'` (when platform is youtube).
    """
    from . import exactcaption
    from .post import PAID_PROMOTION_PREFIX, read_handed_text

    idem_key = str(prow["idempotency_key"] or "").strip() if prow is not None and "idempotency_key" in prow.keys() else ""
    clip_id = str(getattr(clip, "id", "") or (prow["clip_id"] if prow is not None else "") or "")
    stored_title = str(getattr(clip, "title", "") or arow["clip_title"] or "")
    stored_caption = str(getattr(clip, "caption", "") or "")
    hashtags = list(getattr(clip, "hashtags", None) or [])

    caption = stored_caption
    title = stored_title
    caption_source = "stored_clip"

    handed = read_handed_text(conn, idem_key) if idem_key else None
    if handed is not None:
        caption, handed_title = handed
        title = handed_title if platform == "youtube" else ""
        caption_source = "handed_text"
        hashtags = []
    elif clip_id:
        exact = exactcaption.get(conn, clip_id)
        if exact is not None:
            caption = str(exact[0] or "")
            if str(exact[1] or "").strip():
                title = str(exact[1] or "")
            caption_source = "exact_caption"

    paid_label = False
    if platform == "youtube" and idem_key:
        ad_val = db.kv_get(conn, f"{PAID_PROMOTION_PREFIX}{idem_key}")
        if str(ad_val or "").strip().lower() == "confirmed":
            paid_label = True

    return {
        "id": clip_id,
        "title": title,
        "caption": caption,
        "caption_source": caption_source,
        "hashtags": hashtags,
        "duration_s": getattr(clip, "duration_s", None) if clip else None,
        "paid_label": paid_label,
    }


def _record_reader_failure(
    conn: sqlite3.Connection,
    cfg: Config,
    arow: sqlite3.Row,
    submission_id: str,
    reason: str,
    now_iso: str,
) -> dict[str, Any]:
    """Increment `evidence_tries` on reader failure; move to `needs_review` on the 3rd try."""
    cur_tries = int(arow["evidence_tries"] or 0) if "evidence_tries" in arow.keys() else 0
    tries = cur_tries + 1
    clean_reason = str(reason or "reader_failed")[:500]
    if tries >= MAX_EVIDENCE_RETRIES:
        new_state = "needs_review"
        reasons = [f"Evidence reader failed {tries} times: {clean_reason}"]
        conn.execute(
            """UPDATE appeals
               SET state=?, evidence_tries=?, last_error=?, reasons_json=?, updated_at=?
               WHERE submission_id=?""",
            (new_state, tries, clean_reason, json.dumps(reasons), now_iso, submission_id),
        )
        conn.commit()
        log_event(
            cfg,
            STAGE,
            "warn",
            f"appeal evidence reader failed {tries}/{MAX_EVIDENCE_RETRIES}; marked needs_review",
            submission_id=submission_id,
            error=clean_reason,
            notify_owner=True,
        )
    else:
        new_state = "pending_evidence"
        conn.execute(
            """UPDATE appeals
               SET state=?, evidence_tries=?, last_error=?, updated_at=?
               WHERE submission_id=?""",
            (new_state, tries, clean_reason, now_iso, submission_id),
        )
        conn.commit()
        log_event(
            cfg,
            STAGE,
            "warn",
            f"appeal evidence reader failed ({tries}/{MAX_EVIDENCE_RETRIES}); will retry",
            submission_id=submission_id,
            error=clean_reason,
        )
    return {
        "submission_id": submission_id,
        "state": new_state,
        "failed": True,
        "evidence_tries": tries,
        "error": clean_reason,
    }


def gather_evidence(
    conn: sqlite3.Connection,
    cfg: Config,
    submission_id: str,
    *,
    now: datetime | None = None,
    metrics_reader: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    studio_reader: Callable[[dict[str, Any], Path], dict[str, Any] | None] | None = None,
    all_clips_studio_reader: Callable[[str, str, Path], list[dict[str, Any]]] | None = None,
    recorder: Callable[[dict[str, Any], Path], Path | None] | None = None,
) -> dict[str, Any]:
    """Prepare evidence while holding the same submission lock as the sender."""
    lock = _send_lock(cfg, submission_id)
    if not lock.try_acquire():
        return {"submission_id": submission_id, "deferred": True, "reason": "The appeal is busy."}
    try:
        return _gather_evidence(
            conn, cfg, submission_id, now=now, metrics_reader=metrics_reader, studio_reader=studio_reader,
            all_clips_studio_reader=all_clips_studio_reader, recorder=recorder,
        )
    finally:
        lock.release()


def _gather_evidence(
    conn: sqlite3.Connection,
    cfg: Config,
    submission_id: str,
    *,
    now: datetime | None = None,
    metrics_reader: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    studio_reader: Callable[[dict[str, Any], Path], dict[str, Any] | None] | None = None,
    all_clips_studio_reader: Callable[[str, str, Path], list[dict[str, Any]]] | None = None,
    recorder: Callable[[dict[str, Any], Path], Path | None] | None = None,
) -> dict[str, Any]:
    """Gather the evidence pack in `<home>/appeals/<submission_id>/`, decide verdict, draft, and apply feedback.

    Uses the real browser readers from `autoclip.appealread` by default when callers do not inject
    their own `studio_reader` / `all_clips_studio_reader` / `recorder`.
    """
    from . import appealread

    now_dt = _aware_utc(now)
    now_iso = iso(now_dt)
    settings = get_settings(cfg)

    arow = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (submission_id,)).fetchone()
    if arow is None:
        raise KeyError(f"appeal not found for submission {submission_id}")
    if arow["state"] in ATTEMPTED_OR_FINAL_STATES or arow["state"] == "skipped" or arow["send_attempted_at"] or arow["sent_at"]:
        return {"submission_id": submission_id, "state": arow["state"], "deferred": True}
    srow = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if srow is None:
        raise KeyError(f"submission not found: {submission_id}")
    prow = (
        conn.execute("SELECT * FROM posts WHERE id=?", (int(srow["post_id"]),)).fetchone()
        if srow["post_id"] is not None
        else None
    )
    clip = db.get_clip(conn, str(prow["clip_id"])) if (prow is not None and prow["clip_id"]) else None

    camp_id = str(arow["campaign_id"] or srow["campaign_id"] or "")
    acct_id = str(arow["account_id"] or (prow["account_id"] if prow else "") or "")
    platform = str(arow["platform"] or (prow["platform"] if prow else "") or "").lower()
    page_text, doc_text, camp = _read_campaign_rule_texts(conn, camp_id)

    pack_dir = Path(arow["evidence_dir"] or (cfg.appeals_dir / submission_id))
    pack_dir.mkdir(parents=True, exist_ok=True)

    sub_ctx = {
        "submission_id": submission_id,
        "cr_submission_id": arow["cr_submission_id"] or srow["cr_submission_id"],
        "post_id": srow["post_id"],
        "platform_post_id": prow["post_id"] if prow else None,
        "post_url": prow["post_url"] if prow else None,
        "posted_at": prow["posted_at"] if prow else None,
        "clip_title": str(getattr(clip, "title", "") or arow["clip_title"] or ""),
        "campaign_id": camp_id,
        "campaign_title": getattr(camp, "title", "") if camp else camp_id,
        "account_id": acct_id,
        "platform": platform,
        "rejection_note": str(arow["rejection_note"] or srow["rejection_note"] or "").strip(),
        "category": str(arow["category"] or classify_rejection(arow["rejection_note"] or srow["rejection_note"])),
        "rejected_at": arow["rejected_at"],
        "deadline_at": arow["deadline_at"],
        "org_verified": arow["org_verified"],
        "org_name": _campaign_org_name(camp),
        "reviewer": arow["reviewer"],
        "case_id": arow["case_id"],
    }

    pub_metrics = _read_db_public_metrics(conn, srow, acct_id)
    if metrics_reader is not None:
        extra_pub = metrics_reader(sub_ctx)
        if isinstance(extra_pub, dict):
            for k, v in extra_pub.items():
                if v is not None:
                    pub_metrics[k] = v

    # Default to real readers in appealread.py when none were injected
    use_default_bundle = studio_reader is None and all_clips_studio_reader is None and recorder is None
    eff_studio_reader = (
        appealread.default_bundle_reader(conn, cfg, now=now_dt, record_video=settings.record_video)
        if use_default_bundle
        else studio_reader
    )

    studio_raw: dict[str, Any] = {}
    pictures: list[Path] = []
    pdf_screenshots: list[Path] = []
    recording_path: Path | None = None
    bundle_all_clips: list[dict[str, Any]] | None = None

    try:
        if eff_studio_reader is not None:
            res = eff_studio_reader(sub_ctx, pack_dir)
            if isinstance(res, dict):
                if res.get("ok") is False and res.get("error"):
                    raise appealread.AppealReadError("reader_error", str(res["error"]))
                if isinstance(res.get("all_clips"), list):
                    bundle_all_clips = list(res["all_clips"])
                if "pages" in res and platform == "youtube":
                    studio_raw = parse_yt_studio_bundle(res)
                elif platform == "youtube":
                    studio_raw = dict(res)
                else:
                    studio_raw = parse_social_insights(platform, res)
                    if res.get("missing_fields") is not None:
                        studio_raw["missing_fields"] = list(res["missing_fields"])
                    if res.get("dashboard_summary"):
                        studio_raw["dashboard_summary"] = str(res["dashboard_summary"])
                for pic in res.get("pictures") or res.get("screenshots") or ():
                    p = Path(pic)
                    if p.is_file():
                        pictures.append(p)
                if res.get("recording"):
                    rp = Path(res["recording"])
                    if rp.is_file():
                        recording_path = rp

        if recording_path is None and settings.record_video and recorder is not None:
            rp = recorder(sub_ctx, pack_dir)
            if rp is not None and Path(rp).is_file():
                recording_path = Path(rp)

        # All clips of ours on that campaign & account (plus same-account fallback if <3 same-campaign)
        if all_clips_studio_reader is not None:
            all_clips = list(all_clips_studio_reader(camp_id, acct_id, pack_dir) or [])
        elif bundle_all_clips is not None:
            all_clips = list(bundle_all_clips)
        else:
            all_clips = _collect_account_clips_from_db(conn, camp_id, acct_id, rejected_submission_id=submission_id, rejected_post_id=srow["post_id"], campaign_title=sub_ctx["campaign_title"])

        # Supplement with other same-account clips from DB when fewer than 3 same-campaign others exist
        if all_clips_studio_reader is not None or bundle_all_clips is not None:
            seen_keys = {
                (str(c.get("submission_id") or ""), str(c.get("post_id") or ""), str(c.get("post_url") or ""))
                for c in all_clips
            }
            same_camp_others = [
                c for c in all_clips
                if str(c.get("submission_id") or "") != submission_id
                and (not camp_id or str(c.get("campaign_id") or camp_id) == camp_id)
            ]
            if len(same_camp_others) < COMPARISON_SAME_CAMPAIGN_MIN:
                for db_clip in _collect_account_clips_from_db(conn, camp_id, acct_id, rejected_submission_id=submission_id, rejected_post_id=srow["post_id"], campaign_title=sub_ctx["campaign_title"]):
                    ck = (
                        str(db_clip.get("submission_id") or ""),
                        str(db_clip.get("post_id") or ""),
                        str(db_clip.get("post_url") or ""),
                    )
                    if ck not in seen_keys:
                        all_clips.append(db_clip)
                        seen_keys.add(ck)
    except appealread.AppealReadDeferred as exc:
        conn.execute(
            "UPDATE appeals SET last_error=?, updated_at=? WHERE submission_id=?",
            (str(exc)[:500], now_iso, submission_id),
        )
        conn.commit()
        log_event(cfg, STAGE, "info", "appeal evidence read deferred", submission_id=submission_id, reason=str(exc))
        return {
            "submission_id": submission_id,
            "state": "pending_evidence",
            "deferred": True,
            "reason": str(exc),
        }
    except Exception as exc:  # noqa: BLE001
        return _record_reader_failure(conn, cfg, arow, submission_id, str(exc), now_iso)

    read_at_iso = str(studio_raw.get("read_at") or now_iso)
    if studio_raw and not studio_raw.get("read_at"):
        studio_raw["read_at"] = read_at_iso

    # Merge rejected clip's Studio analytics into its row in all_clips
    rejected_row_for_comp: dict[str, Any] = {
        "submission_id": submission_id,
        "post_id": srow["post_id"],
        "post_url": sub_ctx.get("post_url"),
        "account_id": acct_id,
        "campaign_id": camp_id,
        "title": sub_ctx.get("clip_title") or "Rejected clip",
        "views": studio_raw.get("views") if studio_raw.get("views") is not None else pub_metrics.get("views"),
        "likes": studio_raw.get("likes") if studio_raw.get("likes") is not None else pub_metrics.get("likes"),
        "comments": studio_raw.get("comments") if studio_raw.get("comments") is not None else pub_metrics.get("comments"),
        "stayed_to_watch_pct": studio_raw.get("stayed_to_watch_pct"),
        "avg_view_duration_s": studio_raw.get("avg_view_duration_s"),
        "traffic_sources": studio_raw.get("traffic_sources"),
        "read_at": read_at_iso,
    }
    for item in all_clips:
        if not item.get("account_id"):
            item["account_id"] = acct_id
        if not item.get("read_at") and any(item.get(k) is not None for k in ("views", "likes", "comments", "stayed_to_watch_pct")):
            item["read_at"] = read_at_iso
        if item.get("submission_id") == submission_id or (srow["post_id"] and item.get("post_id") == srow["post_id"]):
            for k, v in studio_raw.items():
                if k not in ("pictures", "screenshots", "recording", "all_clips", "recording_check") and v is not None:
                    item[k] = v
            if item.get("title"):
                rejected_row_for_comp["title"] = item["title"]
        for sp in item.get("screenshots") or ():
            p = Path(sp)
            if p.is_file():
                pdf_screenshots.append(p)

    clip_meta = _read_real_posted_text_and_label(conn, prow, clip, arow, platform)
    if studio_raw.get("duration_s") is not None and not clip_meta["duration_s"]:
        clip_meta["duration_s"] = studio_raw["duration_s"]
    if clip_meta.get("title") and rejected_row_for_comp["title"] == "Rejected clip":
        rejected_row_for_comp["title"] = clip_meta["title"]

    account_comparison = build_account_comparison(
        rejected_row_for_comp,
        all_clips,
        account_id=acct_id,
        campaign_id=camp_id,
        read_at=read_at_iso,
    )

    rules_pack = {
        "campaign_page_text": page_text,
        "linked_doc_text": doc_text,
        "min_engagement_pct_page": parse_min_engagement_from_text(page_text),
        "min_engagement_pct_doc": parse_min_engagement_from_text(doc_text),
        "min_followers": int(getattr(camp, "min_followers", 0) or 0) if camp else 0,
        "min_length_s": getattr(camp, "min_length_s", None) if camp else None,
        "max_length_s": getattr(camp, "max_length_s", None) if camp else None,
        "required_tags": list(getattr(camp, "required_tags", None) or []) if camp else [],
        "required_mentions": list(getattr(camp, "required_mentions", None) or []) if camp else [],
    }

    studio_clean = {
        k: v
        for k, v in studio_raw.items()
        if k not in ("pictures", "screenshots", "recording", "all_clips", "recording_check")
    }
    planned_pdf = pack_dir / "studio_all_clips.pdf"
    planned_uploads = [{"path": str(planned_pdf), "kind": "studio_pdf", "size_bytes": 1}]
    planned_uploads.extend(select_upload_files(None, recording_path, pictures))

    evidence: dict[str, Any] = {
        "submission": sub_ctx,
        "public_metrics": pub_metrics,
        "studio_analytics": studio_clean,
        "campaign_clips_studio": all_clips,
        "account_clips_studio": all_clips,
        "account_comparison": account_comparison,
        "clip": clip_meta,
        "rules": rules_pack,
        "upload_files": planned_uploads,
        "gathered_at": now_iso,
        "read_at": read_at_iso,
    }

    verdict_info = decide_verdict(evidence)
    quotes_list = list(verdict_info.get("quotes") or [])
    quotes_used = list(verdict_info.get("quotes_used") or [])
    full_letter = draft_full_letter(evidence, verdict_info, about=settings.about)

    proof_meta = {
        "campaign_title": sub_ctx.get("campaign_title") or "",
        "account_id": acct_id,
        "platform": platform,
        "clip_title": rejected_row_for_comp.get("title") or sub_ctx.get("clip_title") or "",
        "read_at": read_at_iso,
    }

    # Build the PDF with front proof pages (Page 1 Full Letter, Page A Rules, Page B Comparison) before screenshots
    pdf_path = build_studio_pdf(
        planned_pdf,
        all_clips,
        pdf_screenshots,
        full_letter=full_letter,
        quotes=quotes_list,
        comparison=account_comparison,
        proof_meta=proof_meta,
    )
    upload_files = select_upload_files(pdf_path, recording_path, pictures)
    has_letter_page = bool(
        full_letter.strip()
        and pdf_path is not None
        and any(f.get("kind") == "studio_pdf" for f in upload_files)
    )
    for item in upload_files:
        if item.get("kind") == "studio_pdf":
            item["has_letter_page"] = has_letter_page

    evidence["upload_files"] = upload_files
    evidence["pdf_has_letter_page"] = has_letter_page
    evidence["full_letter"] = full_letter
    evidence["quotes"] = quotes_list
    evidence["quotes_used"] = quotes_used

    # Draft the <= 500 char appeal field text AFTER the real PDF with page 1 letter is in upload_files
    draft = draft_appeal(evidence, verdict_info, about=settings.about)

    proof_record = {
        "quotes_used": quotes_used,
        "comparison": _compact_comparison_for_status(account_comparison),
        "has_letter_page": has_letter_page,
        "read_at": read_at_iso,
    }

    # Persist readable pack files on disk
    (pack_dir / "rejection.txt").write_text(
        f"Submission: {submission_id}\nCR Submission: {sub_ctx['cr_submission_id'] or ''}\n"
        f"Category: {sub_ctx['category']}\nRejected At: {sub_ctx['rejected_at'] or ''}\n"
        f"Deadline: {sub_ctx['deadline_at'] or ''}\nReviewer: {sub_ctx['reviewer'] or ''}\n"
        f"Case ID: {sub_ctx['case_id'] or ''}\n\n{sub_ctx['rejection_note']}\n",
        encoding="utf-8",
    )
    (pack_dir / "rules.txt").write_text(
        f"=== CAMPAIGN PAGE ===\n{page_text}\n\n=== LINKED DOC ===\n{doc_text}\n",
        encoding="utf-8",
    )
    (pack_dir / "draft.txt").write_text(draft, encoding="utf-8")
    (pack_dir / "full_letter.txt").write_text(full_letter, encoding="utf-8")
    (pack_dir / "evidence.json").write_text(
        json.dumps({"evidence": evidence, "verdict": verdict_info, "proof": proof_record}, indent=2, default=str),
        encoding="utf-8",
    )

    # Determine state cleanly (never overwrite an already-sent/attempted/skipped/final row!)
    cur_state = str(arow["state"] or "pending_evidence")
    if cur_state in ATTEMPTED_OR_FINAL_STATES or cur_state == "skipped":
        new_state = cur_state
    else:
        deadline_dt = _parse_iso(arow["deadline_at"])
        if deadline_dt is not None and now_dt > deadline_dt:
            new_state = "expired"
        elif verdict_info["verdict"] == "do_not_appeal":
            new_state = "do_not_appeal"
        else:
            new_state = "ready"

    combined_reasons = list(verdict_info.get("reasons") or [])
    for rk in verdict_info.get("risks") or []:
        combined_reasons.append(f"RISK: {rk}")

    organic_flag = 1 if verdict_info.get("organic_proven") else 0

    conn.execute(
        """UPDATE appeals
           SET category=?, state=?, verdict=?, reasons_json=?, next_time=?, draft=?, draft_revision=draft_revision+1,
               evidence_dir=?, pictures_json=?, files_json=?, proof_json=?,
               evidence_tries=0, last_error=NULL, organic_proven=?, updated_at=?
           WHERE submission_id=?""",
        (
            sub_ctx["category"],
            new_state,
            verdict_info["verdict"],
            json.dumps(combined_reasons),
            verdict_info.get("next_time") or "",
            draft,
            str(pack_dir),
            json.dumps([str(p) for p in pictures[:MAX_PICTURES]]),
            json.dumps(upload_files),
            json.dumps(proof_record),
            organic_flag,
            now_iso,
            submission_id,
        ),
    )
    conn.commit()

    updated_row = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (submission_id,)).fetchone()
    if updated_row is not None:
        apply_rejection_feedback(conn, cfg, updated_row, now=now_dt)

    return {
        "submission_id": submission_id,
        "state": new_state,
        "verdict": verdict_info["verdict"],
        "organic_proven": bool(organic_flag),
        "reasons": combined_reasons,
        "next_time": verdict_info.get("next_time") or "",
        "draft": draft,
        "full_letter": full_letter,
        "quotes_used": quotes_used,
        "comparison": _compact_comparison_for_status(account_comparison),
        "evidence_dir": str(pack_dir),
        "files": upload_files,
    }


# ---- Auto-send gate & real Support form submission ---------------------------------------------------

def _sent_count_total(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM appeals WHERE sent_at IS NOT NULL OR state IN ('sent','won','lost')"
    ).fetchone()
    return int(row["n"]) if row else 0


def _sent_or_attempted_last_24h(conn: sqlite3.Connection, now_dt: datetime) -> int:
    cutoff = iso(now_dt - timedelta(hours=24))
    day_prefix = now_dt.strftime("%Y-%m-%d")
    row = conn.execute(
        """SELECT COUNT(*) AS n FROM appeals
           WHERE (sent_at IS NOT NULL AND (sent_at >= ? OR substr(sent_at, 1, 10) = ?))
              OR (send_attempted_at IS NOT NULL AND (send_attempted_at >= ? OR substr(send_attempted_at, 1, 10) = ?))""",
        (cutoff, day_prefix, cutoff, day_prefix),
    ).fetchone()
    return int(row["n"]) if row else 0


def _appeal_has_organic_proof(row: dict[str, Any]) -> bool:
    """Recheck the measured traffic and engagement before an automatic send."""
    ev_dir = str(row.get("evidence_dir") or "").strip()
    if ev_dir:
        ev_file = Path(ev_dir) / "evidence.json"
        if ev_file.is_file():
            try:
                blob = json.loads(ev_file.read_text(encoding="utf-8"))
                studio = (blob.get("evidence") or {}).get("studio_analytics") or {}
                ok, _ = _studio_proves_organic(studio)
                if ok:
                    return True
            except Exception:  # noqa: BLE001
                pass
    return False


def can_auto_send(
    conn: sqlite3.Connection,
    cfg: Config,
    appeal_row: dict[str, Any] | sqlite3.Row,
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return `(allowed, reason)` for autonomous sending under all AP invariants."""
    now_dt = _aware_utc(now)
    settings = get_settings(cfg)
    row = dict(appeal_row)

    if settings.mode == "off":
        return False, "appeals mode is off"
    if settings.mode == "ask":
        return False, "appeals mode is ask"

    state = str(row.get("state") or "")
    if state in ATTEMPTED_OR_FINAL_STATES or state in ("skipped", "expired") or row.get("send_attempted_at"):
        return False, f"already in state {state or 'attempted'}"

    deadline_dt = _parse_iso(row.get("deadline_at"))
    if deadline_dt is None or now_dt > deadline_dt:
        return False, "past 30-day appeal deadline"

    if row.get("org_verified") in (1, True):
        return False, "verified org rejection requires manual Support review"

    verdict = str(row.get("verdict") or "")
    if verdict not in ("strong", "rule_not_on_campaign_page"):
        return False, f"verdict is {verdict or 'unset'} (weak and do_not_appeal never auto-send)"
    if verdict == "rule_not_on_campaign_page" or row.get("category") == "engagement":
        if not _appeal_has_organic_proof(row):
            return False, "real Studio organic proof is required to auto-send this appeal"

    draft = str(row.get("draft") or "").strip()
    if not draft or draft_field_length(draft) > DRAFT_MAX_CHARS:
        return False, f"draft is missing or exceeds {DRAFT_MAX_CHARS} characters"

    if _sent_count_total(conn) == 0:
        return False, "very first appeal ever must be reviewed by owner first"

    if _sent_or_attempted_last_24h(conn, now_dt) >= settings.max_per_day:
        return False, f"daily appeal limit reached (max {settings.max_per_day} per day)"

    return True, "eligible for auto-send"


def _resolve_appeal(conn: sqlite3.Connection, appeal_id: str) -> sqlite3.Row | None:
    """Resolve an appeal by exact submission_id, cr_submission_id, case_id, or unique prefix."""
    key = str(appeal_id or "").strip()
    if not key:
        return None
    row = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (key,)).fetchone()
    if row is not None:
        return row
    matches = conn.execute("SELECT * FROM appeals WHERE cr_submission_id=? OR case_id=?", (key, key)).fetchall()
    if matches:
        return matches[0] if len(matches) == 1 else None
    matches = conn.execute(
        """SELECT * FROM appeals WHERE instr(lower(submission_id), lower(?))=1
           OR instr(lower(cr_submission_id), lower(?))=1 OR instr(lower(case_id), lower(?))=1""",
        (key, key, key),
    ).fetchall()
    return matches[0] if len(matches) == 1 else None


_FALLBACK_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".heic": "image/heic",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".m4v": "video/x-m4v",
    ".pdf": "application/pdf",
}

_CR_DEFAULT_ACCEPT = "image/*,video/*,application/pdf,.pdf"
_APPEAL_TEXTAREA = (
    'textarea[placeholder*="Appeal explanation" i], textarea[placeholder*="Explain" i], '
    'textarea[aria-label*="Appeal explanation" i], textarea[aria-label*="Explain your case" i], textarea'
)

_UPLOAD_ERROR_RE = re.compile(
    r"(?:upload\s+failed|failed\s+to\s+upload|file\s+too\s+large|exceeds\s+(?:the\s+)?(?:max|size|limit)|"
    r"unsupported\s+file|file\s+type\s+not\s+(?:supported|allowed)|not\s+supported|"
    r"invalid\s+file|error\s+uploading|could\s+not\s+upload|maximum\s+of\s+5\s+files|max\s+5\s+files)",
    re.I,
)


_FILE_REFUSED_RE = re.compile(
    r"reject|refus|declin|dropped|skipp|too\s+(?:large|big|many)|not\s+(?:added|attached|uploaded|allowed|accepted|supported)|"
    r"unsupported|invalid|fail|error|could\s+not|couldn.t|can.t|cannot",
    re.I,
)


def _attached_names(file_input: Any) -> set[str]:
    """File names the page still holds in its upload field; empty when the page clears the field itself."""
    try:
        names = file_input.evaluate("el => Array.from(el.files || []).map(f => f.name)")
    except Exception:  # noqa: BLE001 - the page may replace the field after taking the files
        return set()
    return {str(n).lower() for n in names} if isinstance(names, list) else set()


def _norm_eol(text: str) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n")


def draft_field_length(draft: str) -> int:
    """Count the UTF-16 units used by the appeal textarea's maxlength."""
    return len(_norm_eol(draft).encode("utf-16-le", errors="surrogatepass")) // 2


def _guess_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _FALLBACK_MIME_BY_EXT:
        return _FALLBACK_MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return (guessed or "").lower()


def evidence_path(root: Path, raw: Any) -> Path | None:
    path = Path(str(raw or ""))
    if not path.is_absolute():
        return None
    try:
        path = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return path if path != root and path.is_relative_to(root) else None


def upload_limit_bytes(path: Path) -> int:
    if _guess_mime_type(path).startswith("video/"):
        return CR_VIDEO_HARD_LIMIT_BYTES
    return MAX_OTHER_FILE_BYTES


def file_matches_accept(path: Path, accept: str | None) -> bool:
    """Check whether `path` is allowed by the file input's `accept` list and CR's image/video/PDF policy (AP23)."""
    ext = path.suffix.lower()
    mime = _guess_mime_type(path)
    # Content Rewards accepts only images, videos, or PDFs.
    cr_ok = mime.startswith("image/") or mime.startswith("video/") or mime == "application/pdf" or ext == ".pdf"
    if not cr_ok:
        return False

    raw = str(accept or "").strip()
    if not raw:
        return True
    tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    if not tokens:
        return True
    for tok in tokens:
        if tok == "*/*":
            return True
        if tok.startswith("."):
            if ext == tok:
                return True
        elif tok.endswith("/*"):
            prefix = tok[:-1]
            if mime.startswith(prefix):
                return True
        else:
            if mime == tok:
                return True
    return False


def missing_upload_files_error(names: Sequence[str]) -> str:
    return "These appeal attachments are missing: " + ", ".join(names) + "."


def _validate_upload_candidates(
    files: Sequence[dict[str, Any]],
    *,
    accept: str | None = None,
    max_files: int = MAX_UPLOAD_FILES,
) -> dict[str, Any]:
    """Validate file count <= 5, existence, size caps (50 MB video / 10 MB other), and `accept` list."""
    paths = [Path(str(f["path"])) for f in files if isinstance(f, dict) and f.get("path")]
    if len(paths) != len(files):
        return {"ok": False, "reason": "invalid_attachment", "error": "An appeal attachment has no file path."}

    missing: list[str] = []
    sizes: list[int] = []
    for path in paths:
        try:
            if path.is_file():
                sizes.append(path.stat().st_size)
                continue
        except OSError:
            pass
        missing.append(path.name)
    if missing:
        return {"ok": False, "reason": "file_missing", "missing_files": missing, "error": missing_upload_files_error(missing)}
    if len(paths) > max_files:
        return {
            "ok": False,
            "reason": "too_many_files",
            "file_count": len(paths),
            "max_files": max_files,
            "error": f"too_many_files: {len(paths)} files exceeds limit of {max_files}",
        }
    for p, sz in zip(paths, sizes, strict=True):
        limit = upload_limit_bytes(p)
        if sz <= 0 or sz > limit:
            return {
                "ok": False,
                "reason": "file_too_large",
                "file": p.name,
                "size_bytes": sz,
                "limit_bytes": limit,
                "error": (
                    f"{p.name} is over the {limit // (1024 * 1024)} MB limit."
                    if sz else f"{p.name} is empty."
                ),
            }
        if not file_matches_accept(p, accept):
            return {
                "ok": False,
                "reason": "file_not_accepted",
                "file": p.name,
                "accept": str(accept or _CR_DEFAULT_ACCEPT),
                "error": f"file_not_accepted: {p.name} does not match accept={accept or _CR_DEFAULT_ACCEPT}",
            }
    return {"ok": True, "file_paths": [str(p) for p in paths], "file_sizes": sizes}


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def fill_and_verify_appeal_form(
    page: Any,
    draft: str,
    files: Sequence[dict[str, Any]],
    *,
    initial_body_text: str = "",
    max_upload_files: int = MAX_UPLOAD_FILES,
    form_scope: Any = None,
) -> dict[str, Any]:
    """Fill the Content Rewards Support appeal form and verify text + uploads BEFORE clicking (AP23).

    Checks:
      1. Reads textarea `maxlength`; if draft exceeds it, stops with `reason='text_cut'` and both lengths.
      2. Fills textarea and reads the text back; if not identical (only line ends may differ), stops
         with `reason='text_cut'` and both lengths.
      3. Checks file count <= 5, size limits (50 MB video / 10 MB other), and file input `accept` list.
      4. Uploads files and verifies every filename is listed as uploaded on the page with no upload error.
    """
    scope = page if form_scope is None else form_scope
    textarea = scope.locator(_APPEAL_TEXTAREA).first
    if textarea.count() == 0:
        return {"ok": False, "clicked": False, "reason": "ui_mismatch", "error": "unexpected Support UI: appeal textarea not found"}

    expected_norm = _norm_eol(draft)
    expected_len = draft_field_length(expected_norm)

    field_maxlength = _parse_positive_int(textarea.get_attribute("maxlength"))
    if field_maxlength is None and hasattr(textarea, "evaluate"):
        try:
            field_maxlength = _parse_positive_int(textarea.evaluate("el => el.maxLength"))
        except Exception:
            field_maxlength = None

    limit = min(DRAFT_MAX_CHARS, field_maxlength or DRAFT_MAX_CHARS)
    if expected_len > limit:
        return {
            "ok": False,
            "clicked": False,
            "reason": "text_cut",
            "expected_len": expected_len,
            "actual_len": limit,
            "field_maxlength": field_maxlength,
            "error": f"text_cut: draft is {expected_len} chars, field maxlength is {limit}",
        }

    textarea.fill(draft)
    if hasattr(page, "wait_for_timeout"):
        page.wait_for_timeout(400)

    def check_text() -> dict[str, Any] | None:
        actual_norm = _norm_eol(textarea.input_value())
        if actual_norm == expected_norm:
            return None
        actual_len = draft_field_length(actual_norm)
        return {
            "ok": False,
            "clicked": False,
            "reason": "text_cut",
            "expected_len": expected_len,
            "actual_len": actual_len,
            "field_maxlength": field_maxlength,
            "error": "The appeal form did not keep the full draft.",
        }

    if (problem := check_text()) is not None:
        return problem

    items = [f for f in (files or ()) if isinstance(f, dict) and f.get("path")]
    if len(items) > max_upload_files:
        return {
            "ok": False,
            "clicked": False,
            "reason": "too_many_files",
            "file_count": len(items),
            "max_files": max_upload_files,
            "error": f"too_many_files: {len(items)} files exceeds limit of {max_upload_files}",
        }

    uploaded_names: list[str] = []
    if items:
        file_input = scope.locator('input[type="file"]').first
        if file_input.count() == 0:
            return {
                "ok": False,
                "clicked": False,
                "reason": "ui_mismatch",
                "error": "unexpected Support UI: file upload input not found",
            }
        accept_attr = file_input.get_attribute("accept")
        chk = _validate_upload_candidates(items, accept=accept_attr, max_files=max_upload_files)
        if not chk.get("ok"):
            return {"ok": False, "clicked": False, **{k: v for k, v in chk.items() if k != "ok"}}

        file_paths = chk["file_paths"]
        try:
            file_input.set_input_files(file_paths)
        except Exception:
            disappeared = _validate_upload_candidates(items, accept=accept_attr, max_files=max_upload_files)
            if disappeared.get("reason") == "file_missing":
                return {**disappeared, "clicked": False}
            raise
        if hasattr(page, "wait_for_timeout"):
            page.wait_for_timeout(1200)

        # Read visible page text and any alert/error nodes after uploading
        after_text = ""
        try:
            body = page.locator("body") if form_scope is None else form_scope
            after_text = str(body.inner_text(timeout=10_000) or "")
        except Exception:
            after_text = ""

        alert_texts: list[str] = []
        try:
            alerts = page.locator('[role="alert"], [aria-invalid="true"], .error, .upload-error')
            cnt = alerts.count()
            for i in range(min(cnt, 10)):
                txt = str(alerts.nth(i).inner_text() or "").strip()
                if txt:
                    alert_texts.append(txt)
        except Exception:
            pass

        initial_low = str(initial_body_text or "").lower()
        for atxt in alert_texts:
            if _UPLOAD_ERROR_RE.search(atxt) or ("error" in atxt.lower() and atxt.lower() not in initial_low):
                return {
                    "ok": False,
                    "clicked": False,
                    "reason": "file_upload_error",
                    "error": f"file_upload_error: {atxt[:200]}",
                }

        for m in _UPLOAD_ERROR_RE.finditer(after_text):
            snippet = m.group(0)
            if snippet.lower() not in initial_low:
                return {
                    "ok": False,
                    "clicked": False,
                    "reason": "file_upload_error",
                    "error": f"file_upload_error: {snippet}",
                }

        # A page that turns a file down still prints its name ("shot2.png rejected"), so the name alone proves nothing.
        kept = _attached_names(file_input)
        after_lines = [ln.lower() for ln in after_text.splitlines()]
        missing: list[str] = []
        for fp in file_paths:
            name = Path(fp).name
            uploaded_names.append(name)
            low = name.lower()
            naming = [ln for ln in after_lines if low in ln]
            refused = any(_FILE_REFUSED_RE.search(ln.replace(low, " ")) for ln in naming)
            if not naming or refused or (kept and low not in kept):
                missing.append(name)

        if missing:
            return {
                "ok": False,
                "clicked": False,
                "reason": "file_not_uploaded",
                "missing_files": missing,
                "error": f"file_not_uploaded: {', '.join(missing)}",
            }

        # Uploads may rerender the form. Check the draft again before returning to the click.
        if (problem := check_text()) is not None:
            return problem

    return {
        "ok": True,
        "field_maxlength": field_maxlength,
        "expected_len": expected_len,
        "actual_len": expected_len,
        "uploaded_files": uploaded_names,
    }


_SUPPORT_SUCCESS_RE = re.compile(
    r"^(?:your )?appeal (?:was )?(?:submitted|started|received)"
    r"(?: successfully)?[.!]?(?:\s+waiting for review[.!]?)?$",
    re.I | re.M,
)


def _support_case_id(value: Any) -> str:
    raw = str(value or "").strip().removeprefix("#").lower()
    return raw if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", raw) else ""


def _support_case_panel(page: Any) -> Any:
    """Find the opened detail panel without reading the case list as evidence."""
    for selector in ("#case-detail:visible", "#main:visible", "main:visible"):
        panel = page.locator(selector)
        if panel.count() == 1 and panel.locator("#sidebar, #case-list, .case-item").count() == 0:
            return panel
    heading = page.get_by_text("Clip details", exact=True)
    if heading.count() == 1:
        panel = heading.locator(
            "xpath=ancestor::*[not(self::body or self::html) and "
            "contains(., 'Think this rejection is wrong?') and contains(., 'Case ID')][1]"
        )
        if panel.count() == 1 and panel.locator("#sidebar, #case-list, .case-item").count() == 0:
            return panel
    return None


def _read_send_case(panel: Any) -> tuple[str, dict[str, Any]]:
    if panel is None:
        return "", {}
    text = panel.inner_text(timeout=3_000)
    details = parse_support_clip_details(text)
    # An ambiguous panel must never yield a usable ID or appeal status.
    for label, key in (("case id", "case_id"), ("appealed", "appealed")):
        if len(re.findall(rf"^\s*{label}\s*(?::|$)", text, re.I | re.M)) != 1:
            details.pop(key, None)
    return text, details


def _find_send_case(page: Any, appeal_ctx: dict[str, Any]) -> tuple[Any, str, dict[str, Any], str | None]:
    """Open every matching rejection, then reopen the unique identified case."""
    cr_id = _support_case_id(appeal_ctx.get("cr_submission_id"))
    known_case = _support_case_id(appeal_ctx.get("case_id"))
    # An old sender could save the ID of a mismatched panel in case_id.
    expected = ({cr_id, cr_id[:8]} if cr_id else {known_case}) - {""}
    if not expected or (appeal_ctx.get("cr_submission_id") and not cr_id):
        return None, "", {}, "This rejection has no readable case ID to verify."

    marker = re.compile(r"\bYour clip was rejected\b", re.I)
    rows = page.locator(".case-item:visible").filter(has_text=marker)
    use_marker = rows.count() == 0
    if use_marker:
        sidebar = "#sidebar" if page.locator("#sidebar:visible").count() else "body"
        rows = page.locator(f"{sidebar} :visible:not(#case-detail *, #main *)").and_(page.get_by_text(marker))
    labels = rows.all_inner_texts()
    campaign = str(appeal_ctx.get("campaign_title") or "").strip().lower()
    matches = []
    unreadable = False
    previous_text = None
    last_index = None

    def open_row(index: int) -> tuple[Any, str, dict[str, Any]]:
        rows.nth(index).click(timeout=5_000)
        page.wait_for_timeout(1000)
        panel = _support_case_panel(page)
        text, details = _read_send_case(panel)
        return panel, text, details

    for index, label in enumerate(labels):
        if rows.all_inner_texts() != labels:
            return None, "", {}, "The Support rejection list changed while checking cases."
        if campaign and campaign not in label.lower() and not use_marker:
            continue
        panel, text, details = open_row(index)
        case_id = _support_case_id(details.get("case_id"))
        if not case_id or text == previous_text:
            unreadable = True
        elif case_id in expected:
            matches.append((index, case_id))
        previous_text = text
        last_index = index

    if not labels:
        # Some Support links open one case directly, with no Inbox list.
        panel = _support_case_panel(page)
        text, details = _read_send_case(panel)
        if _support_case_id(details.get("case_id")) in expected:
            return panel, text, details, None

    if unreadable or len(matches) != 1:
        return None, "", {}, "Could not verify exactly one matching rejection in Support."
    if rows.all_inner_texts() != labels:
        return None, "", {}, "The Support rejection list changed while checking cases."
    index, case_id = matches[0]
    if index != last_index:
        panel, text, details = open_row(index)
    if _support_case_id(details.get("case_id")) != case_id:
        return None, "", {}, "The selected Support case changed while opening it."
    return panel, text, details, None


def _support_appeal_recorded(value: Any) -> bool:
    from .appealread import _parse_support_date

    status = str(value or "").strip()
    return status.lower() in {"yes", "appealed", "submitted", "already appealed"} or (
        _parse_support_date(status) is not None
    )


def _on_support_page(page: Any) -> bool:
    expected = urlsplit(CR_SUPPORT_URL)
    actual = urlsplit(page.url or "")
    path = actual.path.rstrip("/")
    root = expected.path.rstrip("/")
    return (actual.scheme, actual.netloc) == (expected.scheme, expected.netloc) and (
        path == root or path.startswith(root + "/")
    )


def submit_appeal_in_browser(
    cfg: Config,
    appeal_ctx: dict[str, Any],
    draft: str,
    files: list[dict[str, Any]],
    before_final_click: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Drive the real Content Rewards Support appeal form (`/c/support`).

    Safety rules:
      - Submits through the configured marketplace profile under lock, NEVER touching live profiles outside `cfg`.
      - Stops immediately without clicking "Start appeal" if headings, "Appealed: Not yet", textarea
        maxlength/read-back, accept list, file count (<= 5), uploaded file listing, or button state fail.
      - Calls `before_final_click(details)` right before pressing "Start appeal" so state is committed first.
    """
    from .post import browser
    from .submit.sync_cr import resolve_cr_profile_dir

    file_check = _validate_upload_candidates(files)
    if not file_check["ok"]:
        return {**file_check, "clicked": False}
    profile_dir = resolve_cr_profile_dir(cfg)
    if profile_dir is None:
        return {"ok": False, "clicked": False, "error": "marketplace profile directory not found"}

    with browser.open_profile(profile_dir, cfg=cfg) as (_ctx, page):
        page.goto(CR_SUPPORT_URL, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(1500)
        if not _on_support_page(page):
            return {"ok": False, "clicked": False, "error": "Content Rewards Support did not open. Check sign-in."}

        try:
            panel, body_text, details, case_problem = _find_send_case(page, appeal_ctx)
        except Exception:
            return {
                "ok": False, "clicked": False, "reason": "case_unverified",
                "error": "Could not read the rejection cases in Content Rewards Support.",
            }
        if case_problem:
            return {"ok": False, "clicked": False, "reason": "case_unverified", "error": case_problem}

        appealed_val = str(details.get("appealed") or "").strip().lower()
        if _support_appeal_recorded(details.get("appealed")):
            return {
                "ok": False, "clicked": False, "already_appealed": True,
                "error": f"clip already marked appealed on page ({details['appealed']})",
                "details": details,
            }
        if appealed_val != "not yet":
            return {
                "ok": False, "clicked": False, "reason": "case_unverified",
                "error": 'The matched Support case does not show "Appealed: Not yet".',
            }
        if "Think this rejection is wrong?" not in body_text:
            return {"ok": False, "clicked": False, "error": "unexpected Support UI: missing rejection heading"}
        if "You can appeal a clip only once" not in body_text:
            return {"ok": False, "clicked": False, "error": "unexpected Support UI: missing one-time appeal notice"}

        start_btn = panel.get_by_role("button", name=re.compile(r"^\s*Start appeal\s*$", re.I))
        if start_btn.count() != 1:
            return {"ok": False, "clicked": False, "error": "unexpected Support UI: Start appeal button not found", "details": details}

        if panel.locator('input[type="file"]').count() == 0:
            return {"ok": False, "clicked": False, "error": "unexpected Support UI: file upload input not found"}

        form_res = fill_and_verify_appeal_form(
            page,
            draft,
            files,
            initial_body_text=body_text,
            max_upload_files=MAX_UPLOAD_FILES,
            form_scope=panel,
        )
        if not form_res.get("ok"):
            return {
                **form_res,
                "ok": False,
                "clicked": False,
                "details": details,
            }

        case_id = _support_case_id(details["case_id"])
        pre_text, pre_details = _read_send_case(panel)
        if (
            not _on_support_page(page)
            or _support_case_id(pre_details.get("case_id")) != case_id
            or str(pre_details.get("appealed") or "").strip().lower() != "not yet"
        ):
            return {
                "ok": False, "clicked": False, "reason": "case_unverified",
                "error": "The verified Support case changed while preparing the appeal.",
            }
        button = start_btn.element_handle(timeout=3_000)
        if button.is_disabled() or not button.is_visible():
            return {"ok": False, "clicked": False, "error": "Start appeal button stayed disabled after filling form"}

        # Verify the very same panel and textarea in the browser turn that presses
        # the button. A rerender or draft change after writing intent is uncertain.
        before_final_click(pre_details)
        clicked = button.evaluate(
            """(button, [panel, text, textareaSelector, draft]) => {
                if (!button.isConnected || !panel.contains(button) ||
                    button.matches(':disabled, [aria-disabled=true]') ||
                    panel.innerText !== text || panel.querySelector(textareaSelector)?.value !== draft) {
                    return false;
                }
                button.click();
                return true;
            }""",
            [panel.element_handle(timeout=3_000), pre_text, _APPEAL_TEXTAREA, _norm_eol(draft)],
        )
        if not clicked:
            return {
                "ok": False, "clicked": False, "confirmed": False,
                "error": "The Support form changed just before the final press. Check this case in Support.",
            }

        confirmed = False
        success_before = bool(_SUPPORT_SUCCESS_RE.search(pre_text))
        for _ in range(20):
            if not _on_support_page(page):
                break
            after_text, after_details = _read_send_case(_support_case_panel(page))
            if _support_case_id(after_details.get("case_id")) == case_id:
                if _support_appeal_recorded(after_details.get("appealed")) or (
                    not success_before and _SUPPORT_SUCCESS_RE.search(after_text)
                ):
                    confirmed = True
                    break
            page.wait_for_timeout(250)

        return {
            "ok": confirmed,
            "clicked": True,
            "confirmed": confirmed,
            "details": pre_details,
            "error": "" if confirmed else "Support did not confirm this case's appeal. Check Support before taking any action.",
        }


def _send_lock(cfg: Config, submission_id: str) -> _OSFileLock:
    key = hashlib.sha256(submission_id.encode()).hexdigest()
    return _OSFileLock(cfg.home / "locks" / f"appeal-{key}.lock")


DRAFT_CHANGED_ERROR = "This appeal draft changed. Review the latest draft before sending."
SEND_IN_PROGRESS_ERROR = "This appeal is already being sent."


def send_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    appeal_id: str,
    *,
    now: datetime | None = None,
    sender: Callable[[dict[str, Any], str, list[dict[str, Any]], Callable[[dict[str, Any]], None]], dict[str, Any]] | None = None,
    dry_run: bool = False,
    force: bool = False,
    automatic: bool = False,
    draft_revision: int | None = None,
) -> dict[str, Any]:
    """Claim one submission before browser work, and record intent before the final click."""
    arow = _resolve_appeal(conn, appeal_id)
    if arow is None:
        return {"ok": False, "error": f"appeal not found: {appeal_id}"}

    sub_id = str(arow["submission_id"])
    cr_id = _rejected_submission_cr_id(conn, arow)
    requested = str(appeal_id).strip().lower()
    if cr_id and not (sub_id.lower().startswith(requested) or cr_id.lower().startswith(requested)):
        return {
            "ok": False, "submission_id": sub_id, "reason": "case_unverified",
            "error": "The requested case ID does not match this Content Rewards rejection.",
        }
    now_dt = _aware_utc(now)
    if (problem := _send_mode_problem(cfg, automatic)) is not None:
        return {"ok": False, "submission_id": sub_id, "error": problem}
    expected_revision = arow["draft_revision"] if draft_revision is None else draft_revision
    if dry_run:
        if expected_revision != arow["draft_revision"]:
            return {"ok": False, "submission_id": sub_id, "reason": "draft_changed", "error": DRAFT_CHANGED_ERROR}
        return _send_claimed_appeal(
            conn, cfg, arow, now_dt, cr_submission_id=cr_id, sender=sender, dry_run=True, force=force,
        )

    # The OS releases this lock even if the owner dies. Only its next holder
    # can replace a stale pre-click claim for this submission.
    lock = _send_lock(cfg, sub_id)
    if not lock.try_acquire():
        return {"ok": False, "submission_id": sub_id, "reason": "send_in_progress", "error": SEND_IN_PROGRESS_ERROR}
    now_iso = iso(now_dt)
    try:
        claimed = None
        refusal_error = "This appeal was already tried or is no longer ready to send."
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """UPDATE appeals
                   SET send_claimed=1, updated_at=?
                   WHERE submission_id=? AND draft_revision=?
                     AND send_attempted_at IS NULL
                     AND sent_at IS NULL
                     AND (state IN ('ready', 'needs_review') OR (? AND state IN ('skipped', 'do_not_appeal')))""",
                (now_iso, sub_id, expected_revision, 1 if force else 0),
            )
            if cur.rowcount == 1:
                claimed = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone()
            else:
                cur_row = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone()
                if cur_row is not None and cur_row["draft_revision"] != expected_revision:
                    return {"ok": False, "submission_id": sub_id, "reason": "draft_changed", "error": DRAFT_CHANGED_ERROR}
                if cur_row is not None and cur_row["state"] == "sending":
                    conn.execute(
                        "UPDATE appeals SET state='send_uncertain', updated_at=? WHERE submission_id=?",
                        (now_iso, sub_id),
                    )
                    cur_row = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone()
                refusal_error = _unclaimed_send_error(conn, cur_row, now_dt, now_iso, force=force)
        if claimed is None:
            return {"ok": False, "submission_id": sub_id, "error": refusal_error}
        try:
            return _send_claimed_appeal(
                conn, cfg, claimed, now_dt, cr_submission_id=cr_id, sender=sender,
                dry_run=False, force=force, automatic=automatic,
            )
        finally:
            with conn:
                conn.execute(
                    "UPDATE appeals SET send_claimed=0 WHERE submission_id=? AND send_claimed=1",
                    (sub_id,),
                )
    finally:
        lock.release()


def _unclaimed_send_error(
    conn: sqlite3.Connection,
    row: sqlite3.Row | None,
    now_dt: datetime,
    now_iso: str,
    *,
    force: bool,
) -> str:
    if row is None:
        return "This appeal was already tried or is no longer ready to send."
    state = str(row["state"] or "")
    if state == "expired":
        return "past 30-day appeal deadline"
    deadline_dt = _parse_iso(row["deadline_at"])
    if state not in ATTEMPTED_OR_FINAL_STATES and deadline_dt is not None and now_dt > deadline_dt:
        conn.execute(
            "UPDATE appeals SET state='expired', updated_at=? WHERE submission_id=?",
            (now_iso, str(row["submission_id"])),
        )
        return "past 30-day appeal deadline"
    if state in ATTEMPTED_OR_FINAL_STATES or row["send_attempted_at"] or row["sent_at"]:
        return f"already appealed or send attempted (state={state})"
    if state == "skipped" and not force:
        return "appeal was skipped (pass --force to override)"
    if state == "do_not_appeal" and not force:
        return "verdict is do_not_appeal (pass --force to override)"
    return "This appeal was already tried or is no longer ready to send."


def _send_mode_problem(cfg: Config, automatic: bool) -> str | None:
    mode = get_settings(cfg).mode
    if mode == "off":
        return "Appeals are turned off."
    if automatic and mode != "auto":
        return "This appeal needs your approval."
    return None


def _rejected_submission_cr_id(conn: sqlite3.Connection, appeal_row: sqlite3.Row) -> str:
    submission = conn.execute(
        "SELECT cr_submission_id FROM submissions WHERE id=?", (appeal_row["submission_id"],)
    ).fetchone()
    return str((submission["cr_submission_id"] if submission else None) or appeal_row["cr_submission_id"] or "").strip()


def _needs_disclosure_refresh(conn: sqlite3.Connection, row: sqlite3.Row, draft: str) -> bool:
    """Catch disclosure claims in packs generated before stored text took precedence."""
    if row["category"] != "disclosure" or not row["post_id"]:
        return False
    from .post import PAID_PROMOTION_PREFIX, read_handed_text

    post = conn.execute("SELECT idempotency_key FROM posts WHERE id=?", (row["post_id"],)).fetchone()
    if post is None or not post["idempotency_key"]:
        return False
    key = str(post["idempotency_key"])
    handed = read_handed_text(conn, key)
    if handed is None:
        return False
    is_youtube = row["platform"] == "youtube"
    has_text = has_paid_disclosure(caption=handed[0], title=handed[1] if is_youtube else "")
    label = db.kv_get(conn, f"{PAID_PROMOTION_PREFIX}{key}") if is_youtube else None
    has_label = str(label or "").strip().lower() == "confirmed"
    recorded = f"{draft}\n{row['reasons_json'] or ''}".lower()
    return (
        ("includes paid-promotion disclosure in its caption/title" in recorded and not has_text)
        or ("confirmed platform paid-promotion label" in recorded and not has_label)
        or (row["verdict"] == "strong" and not (has_text or has_label))
    )


def _send_claimed_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    arow: sqlite3.Row,
    now_dt: datetime,
    *,
    cr_submission_id: str,
    sender: Callable[..., dict[str, Any]] | None,
    dry_run: bool,
    force: bool,
    automatic: bool = False,
) -> dict[str, Any]:
    now_iso = iso(now_dt)

    sub_id = str(arow["submission_id"])
    state = str(arow["state"] or "")
    if state in ATTEMPTED_OR_FINAL_STATES or arow["send_attempted_at"] or arow["sent_at"]:
        return {"ok": False, "submission_id": sub_id, "error": f"already appealed or send attempted (state={state})"}
    if state == "skipped" and not force:
        return {"ok": False, "submission_id": sub_id, "error": "appeal was skipped (pass --force to override)"}
    if state == "expired":
        return {"ok": False, "submission_id": sub_id, "error": "past 30-day appeal deadline"}

    deadline_dt = _parse_iso(arow["deadline_at"])
    if deadline_dt is not None and now_dt > deadline_dt:
        if not dry_run:
            conn.execute("UPDATE appeals SET state='expired', updated_at=? WHERE submission_id=?", (now_iso, sub_id))
            conn.commit()
        return {"ok": False, "submission_id": sub_id, "error": "past 30-day appeal deadline"}

    if (state == "do_not_appeal" or arow["verdict"] == "do_not_appeal") and not force:
        return {"ok": False, "submission_id": sub_id, "error": "verdict is do_not_appeal (pass --force to override)"}

    draft = _norm_eol(str(arow["draft"] or "").strip())
    if not draft:
        return {"ok": False, "submission_id": sub_id, "error": "draft is empty"}
    draft_norm_len = draft_field_length(draft)
    if draft_norm_len > DRAFT_MAX_CHARS:
        err = f"The draft is longer than {DRAFT_MAX_CHARS} characters."
        if not dry_run:
            conn.execute(
                "UPDATE appeals SET state='needs_review', last_error=?, updated_at=? WHERE submission_id=?",
                (err, now_iso, sub_id),
            )
            conn.commit()
            log_event(cfg, STAGE, "warn", "appeal stopped before send: draft exceeds maxlength", submission_id=sub_id, error=err, notify_owner=True)
        return {
            "ok": False,
            "submission_id": sub_id,
            "state": "needs_review",
            "reason": "text_cut",
            "expected_len": draft_norm_len,
            "actual_len": DRAFT_MAX_CHARS,
            "error": err,
        }

    if _needs_disclosure_refresh(conn, arow, draft):
        err = "The saved posting text or label does not back up this draft. The appeal needs fresh evidence."
        if not dry_run:
            with conn:
                conn.execute(
                    """UPDATE appeals SET state='pending_evidence', last_error=?, updated_at=?
                       WHERE submission_id=?""",
                    (err, now_iso, sub_id),
                )
            log_event(cfg, STAGE, "warn", "appeal needs fresh disclosure evidence", submission_id=sub_id, notify_owner=True)
        return {
            "ok": False, "submission_id": sub_id, "state": "pending_evidence",
            "reason": "stale_disclosure", "error": err,
        }

    raw_files = _safe_json_loads(arow["files_json"] or "[]", None)
    if not isinstance(raw_files, list):
        return {
            "ok": False, "submission_id": sub_id, "reason": "invalid_attachment",
            "error": "The appeal attachment list could not be read.",
        }
    items = []
    root = cfg.appeals_dir.resolve()
    for item in raw_files:
        if not isinstance(item, dict) or not item.get("path"):
            items.append(item)
            continue
        path = evidence_path(root, item["path"])
        if path is None:
            return {"ok": False, "submission_id": sub_id, "error": "An attachment is outside the appeals folder."}
        items.append({**item, "path": str(path)})
    file_chk = _validate_upload_candidates(items)
    if not file_chk.get("ok"):
        err = str(file_chk.get("error") or file_chk.get("reason") or "invalid_files")
        if not dry_run:
            conn.execute(
                "UPDATE appeals SET state='needs_review', last_error=?, updated_at=? WHERE submission_id=?",
                (err, now_iso, sub_id),
            )
            conn.commit()
            log_event(cfg, STAGE, "warn", "appeal stopped before send: invalid upload files", submission_id=sub_id, error=err, notify_owner=True)
        return {
            "ok": False,
            "submission_id": sub_id,
            "state": "needs_review",
            **{k: v for k, v in file_chk.items() if k != "ok"},
        }

    validated_files: list[dict[str, Any]] = [
        {
            "path": f["path"],
            "kind": str(f.get("kind") or "other"),
            "size_bytes": size,
        }
        for f, size in zip(items, file_chk["file_sizes"], strict=True)
    ]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "submission_id": sub_id,
            "draft_len": draft_norm_len,
            "files": validated_files,
        }

    camp = db.get_campaign(conn, str(arow["campaign_id"] or "")) if arow["campaign_id"] else None
    appeal_ctx = dict(arow)
    appeal_ctx["cr_submission_id"] = cr_submission_id
    appeal_ctx["campaign_title"] = getattr(camp, "title", "") if camp else ""

    pre_clicked = False
    intent_reviewer = None
    intent_case_id = None

    def before_final_click(details: dict[str, Any]) -> None:
        nonlocal pre_clicked, intent_reviewer, intent_case_id
        if pre_clicked:
            raise RuntimeError("This appeal already has a final click intent.")
        if (problem := _send_mode_problem(cfg, automatic)) is not None:
            raise RuntimeError(problem)
        reviewer = str((details or {}).get("reviewer") or arow["reviewer"] or "").strip() or None
        case_id = str((details or {}).get("case_id") or arow["case_id"] or "").strip() or None
        ev_dir = Path(arow["evidence_dir"] or (cfg.appeals_dir / sub_id))
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "send_intent.json").write_text(
            json.dumps(
                {"submission_id": sub_id, "send_attempted_at": now_iso, "reviewer": reviewer, "case_id": case_id},
                indent=2,
            ),
            encoding="utf-8",
        )

        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _rejected_submission_cr_id(conn, arow) != cr_submission_id:
                raise RuntimeError("The rejected Content Rewards submission changed during the send.")
            changed = conn.execute(
                """UPDATE appeals
                   SET state='sending', send_attempted_at=?, attempted_draft=?, send_claimed=0,
                       reviewer=COALESCE(?, reviewer), case_id=COALESCE(?, case_id), updated_at=?
                   WHERE submission_id=? AND draft_revision=? AND send_claimed=1 AND send_attempted_at IS NULL
                     AND sent_at IS NULL AND state NOT IN ('sending', 'sent', 'send_uncertain', 'won', 'lost', 'expired')""",
                (now_iso, draft, reviewer, case_id, now_iso, sub_id, arow["draft_revision"]),
            ).rowcount
            if changed != 1:
                raise RuntimeError("This appeal no longer has a send claim.")
        intent_reviewer, intent_case_id = reviewer, case_id
        pre_clicked = True

    send_fn = sender or (lambda ctx, d, fls, cb: submit_appeal_in_browser(cfg, ctx, d, fls, cb))
    try:
        res = send_fn(appeal_ctx, draft, validated_files, before_final_click)
    except Exception as exc:  # noqa: BLE001
        if pre_clicked:
            conn.execute(
                "UPDATE appeals SET state='send_uncertain', last_error=?, updated_at=? WHERE submission_id=?",
                (repr(exc)[:400], now_iso, sub_id),
            )
            conn.commit()
            log_event(cfg, STAGE, "error", "appeal send crashed after final press; marked send_uncertain", submission_id=sub_id, error=repr(exc), notify_owner=True)
            return {"ok": False, "submission_id": sub_id, "state": "send_uncertain", "reason": "send_uncertain", "error": repr(exc)}
        log_event(cfg, STAGE, "warn", "appeal send stopped before final press", submission_id=sub_id, error=repr(exc))
        return {"ok": False, "submission_id": sub_id, "state": state, "error": repr(exc)}

    details = res.get("details") if isinstance(res.get("details"), dict) else {}
    reviewer = str(details.get("reviewer") or arow["reviewer"] or "").strip() or None
    case_id = str(details.get("case_id") or arow["case_id"] or "").strip() or None

    if pre_clicked:
        reviewer, case_id = intent_reviewer, intent_case_id

    if res.get("already_appealed") and not pre_clicked and not res.get("clicked"):
        conn.execute(
            """UPDATE appeals
               SET state='sent', reviewer=COALESCE(?, reviewer), case_id=COALESCE(?, case_id),
                   outcome=COALESCE(outcome, 'pending'), last_error=NULL, updated_at=?
               WHERE submission_id=?""",
            (reviewer, case_id, now_iso, sub_id),
        )
        conn.commit()
        # Nothing was sent now, so no send time is made up and the answer never says it was sent.
        return {
            "ok": False,
            "submission_id": sub_id,
            "state": "sent",
            "reason": "already_appealed",
            "already_appealed": True,
            "error": "This clip was already appealed. Nothing was sent.",
            "reviewer": reviewer,
            "case_id": case_id,
        }

    if pre_clicked and res.get("ok") and res.get("clicked", True) and res.get("confirmed", True):
        conn.execute(
            """UPDATE appeals
               SET state='sent', sent_at=?, reviewer=COALESCE(?, reviewer), case_id=COALESCE(?, case_id),
                   outcome='pending', last_error=NULL, updated_at=?
               WHERE submission_id=?""",
            (now_iso, reviewer, case_id, now_iso, sub_id),
        )
        conn.commit()
        log_event(cfg, STAGE, "info", "appeal sent", submission_id=sub_id, reviewer=reviewer, case_id=case_id)
        return {"ok": True, "submission_id": sub_id, "state": "sent", "reviewer": reviewer, "case_id": case_id}

    if pre_clicked or res.get("clicked") or res.get("ok"):
        err_msg = str(res.get("error") or "uncertain")[:400]
        conn.execute(
            """UPDATE appeals
               SET state='send_uncertain', reviewer=COALESCE(?, reviewer), case_id=COALESCE(?, case_id),
                   last_error=?, updated_at=?
               WHERE submission_id=?""",
            (reviewer, case_id, err_msg, now_iso, sub_id),
        )
        conn.commit()
        log_event(cfg, STAGE, "warn", "appeal click outcome uncertain", submission_id=sub_id, error=err_msg, notify_owner=True)
        return {"ok": False, "submission_id": sub_id, "state": "send_uncertain", "reason": "send_uncertain", "error": err_msg}

    # Stopped safely before final click (e.g. text_cut, file_not_uploaded, file_upload_error, unexpected UI)
    reason = str(res.get("reason") or "").strip()
    err_msg = str(res.get("error") or reason or "stopped")[:400]
    conn.execute(
        """UPDATE appeals
           SET state='needs_review', last_error=?, updated_at=?
           WHERE submission_id=?""",
        (err_msg, now_iso, sub_id),
    )
    conn.commit()
    log_event(cfg, STAGE, "warn", "appeal stopped before final press", submission_id=sub_id, reason=reason, error=err_msg, notify_owner=True)
    out_res: dict[str, Any] = {
        "ok": False,
        "submission_id": sub_id,
        "state": "needs_review",
        "error": err_msg,
    }
    for k in ("reason", "expected_len", "actual_len", "field_maxlength", "missing_files", "file_count", "max_files", "file"):
        if k in res and res[k] is not None:
            out_res[k] = res[k]
    return out_res


def skip_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    appeal_id: str,
    *,
    reason: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Mark an un-sent appeal as skipped so the bot never asks or sends it."""
    now_iso = iso(_aware_utc(now))
    arow = _resolve_appeal(conn, appeal_id)
    if arow is None:
        return {"ok": False, "error": f"appeal not found: {appeal_id}"}
    sub_id = str(arow["submission_id"])
    lock = _send_lock(cfg, sub_id)
    if not lock.try_acquire():
        return {"ok": False, "submission_id": sub_id, "error": "This appeal is already being sent."}
    try:
        with conn:
            changed = conn.execute(
                """UPDATE appeals
                   SET state='skipped', send_claimed=0, updated_at=?,
                       next_time=CASE WHEN ?='' THEN next_time
                           WHEN COALESCE(next_time, '')='' THEN 'skipped: ' || ?
                           ELSE next_time || '; skipped: ' || ? END
                   WHERE submission_id=? AND send_attempted_at IS NULL AND sent_at IS NULL
                     AND state NOT IN ('sending', 'sent', 'send_uncertain', 'won', 'lost')""",
                (now_iso, reason, reason, reason, sub_id),
            ).rowcount
        if changed != 1:
            return {"ok": False, "submission_id": sub_id, "error": "This appeal was already sent or tried."}
    finally:
        lock.release()
    log_event(cfg, STAGE, "info", "appeal skipped", submission_id=sub_id, reason=reason)
    return {"ok": True, "submission_id": sub_id, "state": "skipped"}


def _resolve_submission_row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    """Resolve a submission by exact id, cr_submission_id, or unique prefix."""
    k = str(key or "").strip()
    if not k:
        return None
    row = conn.execute(
        """SELECT s.id AS submission_id, s.cr_submission_id, s.post_id, s.campaign_id,
                  s.rejection_note, s.cr_reviewed_at, s.submitted_at,
                  p.account_id, p.platform, p.clip_id,
                  c.json AS clip_json
           FROM submissions s
           LEFT JOIN posts p ON p.id = s.post_id
           LEFT JOIN clips c ON c.id = p.clip_id
           WHERE s.id = ? OR s.cr_submission_id = ?""",
        (k, k),
    ).fetchone()
    if row is not None:
        return row
    matches = conn.execute(
        """SELECT s.id AS submission_id, s.cr_submission_id, s.post_id, s.campaign_id,
                  s.rejection_note, s.cr_reviewed_at, s.submitted_at,
                  p.account_id, p.platform, p.clip_id,
                  c.json AS clip_json
           FROM submissions s
           LEFT JOIN posts p ON p.id = s.post_id
           LEFT JOIN clips c ON c.id = p.clip_id
           WHERE s.id LIKE ? OR s.cr_submission_id LIKE ?""",
        (f"{k}%", f"{k}%"),
    ).fetchall()
    return matches[0] if len(matches) == 1 else None


def record_sent_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    submission_key: str,
    *,
    sent_at: str,
    case_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a hand-sent appeal so automatic runs never try that clip again.

    Refuses unknown submissions without writing to SQLite. Repeating the command on an
    already-sent (or resolved won/lost) appeal changes nothing.
    """
    sent_dt = _parse_iso(sent_at)
    if sent_dt is None:
        return {"ok": False, "error": f"invalid ISO timestamp for --at: {sent_at!r}"}
    sent_at_iso = iso(sent_dt)

    clean_case = str(case_id or "").strip().lstrip("#")
    if not clean_case:
        return {"ok": False, "error": "case ID is required (--case)"}

    key = str(submission_key or "").strip()
    if not key:
        return {"ok": False, "error": "submission is required"}

    arow = _resolve_appeal(conn, key)
    srow = None if arow is not None else _resolve_submission_row(conn, key)
    if arow is None and srow is None:
        return {"ok": False, "error": f"unknown submission: {submission_key}"}

    sub_id = str(arow["submission_id"] if arow is not None else srow["submission_id"])
    now_dt = _aware_utc(now)
    now_iso = iso(now_dt)

    lock = _send_lock(cfg, sub_id)
    if not lock.try_acquire():
        return {
            "ok": False,
            "submission_id": sub_id,
            "reason": "send_in_progress",
            "error": "This appeal is currently being sent.",
        }
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone()
            if existing is not None:
                cur_state = str(existing["state"] or "")
                if cur_state in ("sent", "won", "lost"):
                    known = str(existing["case_id"] or "").strip().lower()
                    given = clean_case.lower()
                    # The page shows the first characters of a case id, so one may be the start of the other.
                    if known and not (known.startswith(given) or given.startswith(known)):
                        return {
                            "ok": False,
                            "submission_id": sub_id,
                            "reason": "case_conflict",
                            "error": f"This appeal is already recorded with case {existing['case_id']}.",
                        }
                    return {
                        "ok": True,
                        "submission_id": sub_id,
                        "state": cur_state,
                        "case_id": existing["case_id"],
                        "sent_at": existing["sent_at"],
                        "changed": False,
                    }
                conn.execute(
                    """UPDATE appeals
                       SET state='sent',
                           case_id=?,
                           send_claimed=0,
                           send_attempted_at=COALESCE(send_attempted_at, ?),
                           attempted_draft=NULL,
                           sent_at=?,
                           outcome=COALESCE(outcome, 'pending'),
                           last_error=NULL,
                           updated_at=?
                       WHERE submission_id=?""",
                    (clean_case, sent_at_iso, sent_at_iso, now_iso, sub_id),
                )
            else:
                if srow is None:
                    return {"ok": False, "error": f"unknown submission: {submission_key}"}
                note = str(srow["rejection_note"] or "")
                category = classify_rejection(note)
                rej_dt = _parse_iso(srow["cr_reviewed_at"]) or _parse_iso(srow["submitted_at"]) or sent_dt
                deadline_dt = rej_dt + timedelta(days=DEFAULT_DEADLINE_DAYS)
                clip_meta = _safe_json_loads(srow["clip_json"], {})
                clip_title = ""
                if isinstance(clip_meta, dict):
                    clip_title = str(clip_meta.get("title") or clip_meta.get("caption") or "").strip()[:160]
                camp_obj = db.get_campaign(conn, str(srow["campaign_id"])) if srow["campaign_id"] else None
                sf = getattr(camp_obj, "score_factors", None) if camp_obj is not None else {}
                org_verified = 1 if isinstance(sf, dict) and isinstance(sf.get("inputs"), dict) and sf["inputs"].get("org_verified") else 0
                ev_dir = str(cfg.appeals_dir / sub_id)
                conn.execute(
                    """INSERT INTO appeals(
                           submission_id, cr_submission_id, post_id, campaign_id, account_id, platform,
                           clip_title, rejection_note, category, rejected_at, deadline_at, org_verified,
                           case_id, state, evidence_dir, send_claimed, send_attempted_at, sent_at,
                           outcome, created_at, updated_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sub_id,
                        srow["cr_submission_id"],
                        srow["post_id"],
                        srow["campaign_id"],
                        srow["account_id"],
                        srow["platform"],
                        clip_title,
                        note,
                        category,
                        iso(rej_dt),
                        iso(deadline_dt),
                        org_verified,
                        clean_case,
                        "sent",
                        ev_dir,
                        0,
                        sent_at_iso,
                        sent_at_iso,
                        "pending",
                        now_iso,
                        now_iso,
                    ),
                )
    finally:
        lock.release()

    log_event(
        cfg,
        STAGE,
        "info",
        "manual appeal recorded as sent",
        submission_id=sub_id,
        case_id=clean_case,
        sent_at=sent_at_iso,
    )
    return {
        "ok": True,
        "submission_id": sub_id,
        "state": "sent",
        "case_id": clean_case,
        "sent_at": sent_at_iso,
        "changed": True,
    }


# ---- Outcome tracking --------------------------------------------------------------------------------

def follow_outcomes(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    now: datetime | None = None,
    outcome_reader: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Follow sent/pending appeals to `won` or `lost` and record outcome + reason.

    Uses the real Content Rewards Support reader in `autoclip.appealread` by default when no
    custom `outcome_reader` is injected.
    """
    from . import appealread

    now_dt = _aware_utc(now)
    now_iso = iso(now_dt)

    rows = conn.execute(
        """SELECT a.*, s.cr_status AS sub_cr_status, s.rejection_note AS sub_rejection_note
           FROM appeals a
           LEFT JOIN submissions s ON s.id = a.submission_id
           WHERE a.state IN ('sent', 'sending', 'send_uncertain')"""
    ).fetchall()

    eff_reader = outcome_reader if outcome_reader is not None else appealread.default_outcome_reader(cfg)

    won = 0
    lost = 0
    for r in rows:
        sub_id = str(r["submission_id"])
        if r["state"] == "sending":
            lock = _send_lock(cfg, sub_id)
            if not lock.try_acquire():
                continue
            try:
                with conn:
                    conn.execute(
                        "UPDATE appeals SET state='send_uncertain', updated_at=? WHERE submission_id=? AND state='sending'",
                        (now_iso, sub_id),
                    )
            finally:
                lock.release()
        outcome = ""
        reason = ""
        reviewer = r["reviewer"]
        case_id = r["case_id"]
        phase = r["phase"] if "phase" in r.keys() else None

        if str(r["sub_cr_status"] or "").lower() == "approved":
            outcome = "won"
            reason = "submission approved on Content Rewards"
        elif eff_reader is not None:
            ctx = dict(r)
            if r["campaign_id"]:
                camp = db.get_campaign(conn, str(r["campaign_id"]))
                if camp is not None:
                    ctx["campaign_title"] = getattr(camp, "title", "")
            other_rows = conn.execute(
                "SELECT case_id, cr_submission_id FROM appeals WHERE submission_id != ?",
                (sub_id,),
            ).fetchall()
            other_ids: list[str] = []
            for orow in other_rows:
                ocid = str(orow["case_id"] or "").strip().lstrip("#")
                if ocid:
                    other_ids.append(ocid)
                osub = str(orow["cr_submission_id"] or "").strip()[:8]
                if osub:
                    other_ids.append(osub)
            ctx["other_case_ids"] = other_ids
            try:
                res = eff_reader(ctx)
            except (appealread.AppealReadDeferred, appealread.AppealReadError) as exc:
                log_event(cfg, STAGE, "warn", "outcome reader skipped/failed", submission_id=sub_id, error=str(exc))
                res = None
            except Exception as exc:  # noqa: BLE001
                log_event(cfg, STAGE, "warn", "outcome reader error", submission_id=sub_id, error=repr(exc))
                res = None
            if isinstance(res, dict):
                raw_out = str(res.get("outcome") or res.get("status") or "").strip().lower()
                if raw_out in ("won", "approved", "overturned", "accepted"):
                    outcome = "won"
                    reason = str(res.get("reason") or res.get("outcome_reason") or "appeal approved").strip()
                elif raw_out in ("lost", "denied", "rejected", "upheld"):
                    outcome = "lost"
                    reason = str(res.get("reason") or res.get("outcome_reason") or "appeal denied").strip()
                if res.get("reviewer"):
                    reviewer = str(res["reviewer"]).strip()
                if res.get("case_id"):
                    case_id = str(res["case_id"]).strip().lstrip("#")
                if res.get("phase"):
                    phase = str(res["phase"]).strip()

        if outcome in ("won", "lost"):
            conn.execute(
                """UPDATE appeals
                   SET state=?, outcome=?, outcome_reason=?, outcome_at=?,
                       reviewer=COALESCE(?, reviewer), case_id=COALESCE(?, case_id),
                       phase=COALESCE(?, phase), updated_at=?
                   WHERE submission_id=?""",
                (outcome, outcome, reason, now_iso, reviewer, case_id, phase, now_iso, sub_id),
            )
            conn.commit()
            if outcome == "won":
                won += 1
            else:
                lost += 1
                updated = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone()
                if updated is not None:
                    apply_rejection_feedback(conn, cfg, updated, now=now_dt)
            log_event(
                cfg,
                STAGE,
                "info",
                f"appeal {outcome}",
                submission_id=sub_id,
                outcome=outcome,
                reason=reason,
                notify_owner=True,
            )
        elif (
            (case_id and case_id != r["case_id"])
            or (reviewer and reviewer != r["reviewer"])
            or (phase and phase != (r["phase"] if "phase" in r.keys() else None))
        ):
            conn.execute(
                """UPDATE appeals
                   SET case_id=COALESCE(?, case_id),
                       reviewer=COALESCE(?, reviewer),
                       phase=COALESCE(?, phase),
                       updated_at=?
                   WHERE submission_id=?""",
                (case_id, reviewer, phase, now_iso, sub_id),
            )
            conn.commit()
    return {"checked": len(rows), "won": won, "lost": lost}


# ---- Stage orchestration -----------------------------------------------------------------------------

def _default_notify(cfg: Config, appeal_row: dict[str, Any], reason: str) -> None:
    sub_id = str(appeal_row.get("submission_id") or "")
    verdict = str(appeal_row.get("verdict") or "")
    log_event(
        cfg,
        STAGE,
        "info",
        f"appeal {sub_id} needs review ({verdict}): {reason}",
        submission_id=sub_id,
        verdict=verdict,
        category=appeal_row.get("category"),
        notify_owner=True,
    )


def run_stage(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    now: datetime | None = None,
    metrics_reader: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    studio_reader: Callable[[dict[str, Any], Path], dict[str, Any] | None] | None = None,
    all_clips_studio_reader: Callable[[str, str, Path], list[dict[str, Any]]] | None = None,
    recorder: Callable[[dict[str, Any], Path], Path | None] | None = None,
    sender: Callable[[dict[str, Any], str, list[dict[str, Any]], Callable[[dict[str, Any]], None]], dict[str, Any]] | None = None,
    outcome_reader: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    notifier: Callable[[Config, dict[str, Any], str], None] | None = None,
) -> dict[str, Any]:
    """Run one full appeals pass: discover -> gather -> verdict/draft -> feedback -> auto-send/notify -> outcomes."""
    now_dt = _aware_utc(now)
    now_iso = iso(now_dt)
    settings = get_settings(cfg)
    if settings.mode == "off":
        return {"mode": "off", "discovered": 0, "gathered": 0, "sent": 0, "notified": 0, "outcomes": {"checked": 0, "won": 0, "lost": 0}}

    discovered = discover_rejections(conn, cfg, now=now_dt)

    # Gather evidence for any pending_evidence rows
    pending = conn.execute("SELECT submission_id FROM appeals WHERE state='pending_evidence' ORDER BY created_at ASC").fetchall()
    gathered = 0
    for r in pending:
        g_res = gather_evidence(
            conn,
            cfg,
            str(r["submission_id"]),
            now=now_dt,
            metrics_reader=metrics_reader,
            studio_reader=studio_reader,
            all_clips_studio_reader=all_clips_studio_reader,
            recorder=recorder,
        )
        if not g_res.get("deferred") and not g_res.get("failed"):
            gathered += 1

    # Process ready / needs_review / do_not_appeal rows for auto-send or one-time notification
    notify_fn = notifier or _default_notify
    sent = 0
    notified = 0
    candidates = conn.execute(
        "SELECT * FROM appeals WHERE state IN ('ready', 'needs_review', 'do_not_appeal') ORDER BY created_at ASC"
    ).fetchall()
    for r in candidates:
        sub_id = str(r["submission_id"])
        deadline_dt = _parse_iso(r["deadline_at"])
        if deadline_dt is not None and now_dt > deadline_dt and r["state"] != "do_not_appeal":
            conn.execute("UPDATE appeals SET state='expired', updated_at=? WHERE submission_id=? AND state IN ('ready', 'needs_review') AND send_claimed=0 AND send_attempted_at IS NULL", (now_iso, sub_id))
            conn.commit()
            continue

        if r["state"] == "do_not_appeal":
            if not r["notified_at"]:
                notify_fn(cfg, dict(r), str(r["next_time"] or "do not appeal"))
                conn.execute("UPDATE appeals SET notified_at=?, updated_at=? WHERE submission_id=?", (now_iso, now_iso, sub_id))
                conn.commit()
                notified += 1
            continue

        ok_auto, why = can_auto_send(conn, cfg, r, now=now_dt)
        if ok_auto:
            res = send_appeal(conn, cfg, sub_id, now=now_dt, sender=sender, automatic=True)
            if res.get("ok"):
                sent += 1
        else:
            if r["state"] == "ready":
                conn.execute("UPDATE appeals SET state='needs_review', updated_at=? WHERE submission_id=? AND state='ready' AND send_claimed=0 AND send_attempted_at IS NULL", (now_iso, sub_id))
                conn.commit()
            if not r["notified_at"]:
                notify_fn(cfg, dict(r), why)
                conn.execute("UPDATE appeals SET notified_at=?, updated_at=? WHERE submission_id=?", (now_iso, now_iso, sub_id))
                conn.commit()
                notified += 1

    outcomes = follow_outcomes(conn, cfg, now=now_dt, outcome_reader=outcome_reader)
    return {
        "mode": settings.mode,
        "discovered": len(discovered),
        "gathered": gathered,
        "sent": sent,
        "notified": notified,
        "outcomes": outcomes,
    }


# ---- Status summary ----------------------------------------------------------------------------------

def _redact_status_text(raw: Any, *, limit: int = 1200, keep_newlines: bool = False) -> str:
    """Redact tokens, cookies, and private home paths for safe remote status.json serialization."""
    s = str(raw if raw is not None else "")
    if not s:
        return ""
    try:
        from . import appdata, selfheal

        s = selfheal.redact(s)
        s = appdata._HOME_PATH.sub("<home>", s)
        if not keep_newlines:
            s = selfheal.display_text(s)
        else:
            s = s.replace("\u2014", " - ").replace("\u2013", "-")
            s = "\n".join(" ".join(ln.split()) for ln in s.splitlines())
    except Exception:  # noqa: BLE001
        s = s.replace("\u2014", " - ")
    if not keep_newlines:
        s = " ".join(s.split())
    return s.strip()[:limit]


def _safe_public_url(raw: Any) -> str | None:
    s = str(raw or "").strip()
    if not s:
        return None
    low = s.lower()
    if not (low.startswith("https://") or low.startswith("http://")):
        return None
    cleaned = _redact_status_text(s, limit=300)
    return cleaned if (cleaned.lower().startswith("https://") or cleaned.lower().startswith("http://")) else None


def _split_reasons_and_risks(raw_json: Any) -> tuple[list[str], list[str]]:
    parsed = _safe_json_loads(raw_json, [])
    reasons: list[str] = []
    risks: list[str] = []
    if isinstance(parsed, dict):
        for r in parsed.get("reasons") or []:
            txt = _redact_status_text(r, limit=300)
            if txt:
                reasons.append(txt)
        for rk in parsed.get("risks") or []:
            txt = _redact_status_text(rk, limit=300)
            if txt:
                risks.append(txt)
        return reasons, risks
    if isinstance(parsed, list):
        for entry in parsed:
            txt = str(entry or "").strip()
            if not txt:
                continue
            if txt.upper().startswith("RISK:"):
                clean = _redact_status_text(txt[5:].strip(), limit=300)
                if clean:
                    risks.append(clean)
            else:
                clean = _redact_status_text(txt, limit=300)
                if clean:
                    reasons.append(clean)
    return reasons, risks


def status_summary(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Structured `appeals` block for status JSON and CLI status output.

    Safe for remote status.json: additive fields only, no private paths, tokens, or whole evidence.
    """
    now_dt = _aware_utc(now)
    settings = get_settings(cfg)
    rows = conn.execute(
        """SELECT a.*,
                  p.post_url AS joined_post_url,
                  cl.json AS joined_clip_json,
                  c.json AS joined_campaign_json
           FROM appeals a
           LEFT JOIN posts p ON p.id = a.post_id
           LEFT JOIN clips cl ON cl.id = p.clip_id
           LEFT JOIN campaigns c ON c.id = a.campaign_id
           ORDER BY a.updated_at DESC, a.created_at DESC"""
    ).fetchall()

    counts: dict[str, int] = {}
    pending_review: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []

    for r in rows:
        rd = dict(r)
        st = str(rd.get("state") or "")
        counts[st] = counts.get(st, 0) + 1

        clip_blob = _safe_json_loads(rd.get("joined_clip_json"), {})
        camp_blob = _safe_json_loads(rd.get("joined_campaign_json"), {})
        raw_clip_title = rd.get("clip_title") or (clip_blob.get("title") if isinstance(clip_blob, dict) else None)
        raw_camp_title = camp_blob.get("title") if isinstance(camp_blob, dict) else None

        clip_title = _redact_status_text(raw_clip_title, limit=200) or None
        campaign_title = _redact_status_text(raw_camp_title, limit=200) or None
        post_url = _safe_public_url(rd.get("joined_post_url"))
        rejection_note = _redact_status_text(rd.get("rejection_note"), limit=500) or None
        reasons, risks = _split_reasons_and_risks(rd.get("reasons_json"))
        draft_str = _redact_status_text(rd.get("draft") or "", limit=max(DRAFT_MAX_CHARS, 1600), keep_newlines=True)

        proof_blob = _safe_json_loads(rd.get("proof_json"), {})
        if not isinstance(proof_blob, dict):
            proof_blob = {}
        quotes_used = [str(q) for q in (proof_blob.get("quotes_used") or []) if str(q).strip()]
        comp_summary = _compact_comparison_for_status(proof_blob.get("comparison"))

        item = {
            "submission_id": rd.get("submission_id"),
            "cr_submission_id": rd.get("cr_submission_id"),
            "campaign_id": rd.get("campaign_id"),
            "campaign_title": campaign_title,
            "account_id": rd.get("account_id"),
            "platform": rd.get("platform"),
            "clip_title": clip_title,
            "post_url": post_url,
            "rejection_note": rejection_note,
            "category": rd.get("category"),
            "state": st,
            "verdict": rd.get("verdict"),
            "reasons": reasons,
            "risks": risks,
            "reviewer": rd.get("reviewer"),
            "case_id": rd.get("case_id"),
            "org_verified": bool(rd["org_verified"]) if rd.get("org_verified") is not None else None,
            "deadline_at": rd.get("deadline_at"),
            "send_attempted_at": rd.get("send_attempted_at"),
            "sent_at": rd.get("sent_at"),
            "outcome": rd.get("outcome"),
            "outcome_reason": _redact_status_text(rd.get("outcome_reason"), limit=300) or None,
            "next_time": _redact_status_text(rd.get("next_time") or "", limit=300),
            "draft": draft_str,
            "draft_len": draft_field_length(draft_str),
            "draft_max_chars": DRAFT_MAX_CHARS,
            "file_count": len(_safe_json_loads(rd.get("files_json"), [])),
            "comparison": comp_summary,
            "quotes_used": quotes_used,
        }
        if st in ("ready", "needs_review"):
            pending_review.append(item)
        if len(recent) < 20:
            recent.append(item)

    changes = list_feedback_changes(conn, active_only=True, limit=25)
    return {
        "mode": settings.mode,
        "about": _redact_status_text(settings.about, limit=600),
        "total": len(rows),
        "counts": counts,
        "total_sent": _sent_count_total(conn),
        "sent_today": _sent_or_attempted_last_24h(conn, now_dt),
        "max_per_day": settings.max_per_day,
        "pending_review": pending_review,
        "recent": recent,
        "changes": changes,
    }


# ---- CLI commands (`autoclip appeal list | show | send | skip | run`) --------------------------------

def _cmd_list(cfg: Config, args: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        rows = conn.execute("SELECT * FROM appeals ORDER BY created_at DESC").fetchall()
        items = [dict(r) for r in rows]
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(items, indent=2, default=str))
        return 0
    if not items:
        print("No appeals.")
        return 0
    for it in items:
        print(
            f"{it['submission_id']}  state={it['state']}  verdict={it.get('verdict') or '-'}  "
            f"cat={it.get('category') or '-'}  acct={it.get('account_id') or '-'}  "
            f"reviewer={it.get('reviewer') or '-'}  outcome={it.get('outcome') or '-'}"
        )
    return 0


def _cmd_show(cfg: Config, args: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        row = _resolve_appeal(conn, args.id)
        if row is None:
            print(f"error: appeal not found: {args.id}", file=sys.stderr)
            return 1
        data = dict(row)
        data["reasons"] = _safe_json_loads(data.get("reasons_json"), [])
        data["pictures"] = _safe_json_loads(data.get("pictures_json"), [])
        data["files"] = _safe_json_loads(data.get("files_json"), [])
        data["feedback"] = _safe_json_loads(data.get("feedback_json"), None)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, default=str))
        return 0
    print(f"Submission: {data['submission_id']} (CR: {data.get('cr_submission_id') or '-'}, Case: {data.get('case_id') or '-'})")
    print(f"Campaign:   {data.get('campaign_id') or '-'}  Account: {data.get('account_id') or '-'} ({data.get('platform') or '-'})")
    print(f"State:      {data['state']}  Verdict: {data.get('verdict') or '-'}  Category: {data.get('category') or '-'}")
    print(f"Reviewer:   {data.get('reviewer') or '-'}  Verified org: {data.get('org_verified')}")
    print(f"Deadline:   {data.get('deadline_at') or '-'}")
    print(f"Rejection:  {data.get('rejection_note') or '(none)'}")
    if data["reasons"]:
        print("Reasons / Risks:")
        for r in data["reasons"]:
            print(f"  - {r}")
    if data.get("next_time"):
        print(f"Next time:  {data['next_time']}")
    print(f"Pack files ({len(data['files'])}/{MAX_UPLOAD_FILES}):")
    for f in data["files"]:
        print(f"  - [{f.get('kind')}] {f.get('path')} ({f.get('size_bytes', 0)} bytes)")
    if data.get("outcome"):
        print(f"Outcome:    {data['outcome']} ({data.get('outcome_reason') or ''})")
    print(f"\nDraft ({len(str(data.get('draft') or ''))}/{DRAFT_MAX_CHARS} chars):\n{data.get('draft') or '(empty)'}")
    return 0


def _cmd_send(cfg: Config, args: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        res = send_appeal(
            conn,
            cfg,
            args.id,
            dry_run=bool(getattr(args, "dry_run", False)),
            force=bool(getattr(args, "force", False)),
        )
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2, default=str))
    else:
        if res.get("ok"):
            print(f"appeal {res.get('submission_id')}: {res.get('state') or 'dry-run ok'}")
        else:
            print(f"error: {res.get('error')}", file=sys.stderr)
    return 0 if res.get("ok") else 1


def _cmd_skip(cfg: Config, args: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        res = skip_appeal(conn, cfg, args.id, reason=str(getattr(args, "reason", "") or ""))
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2, default=str))
    else:
        if res.get("ok"):
            print(f"appeal {res.get('submission_id')}: skipped")
        else:
            print(f"error: {res.get('error')}", file=sys.stderr)
    return 0 if res.get("ok") else 1


def _cmd_record_sent(cfg: Config, args: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        res = record_sent_appeal(
            conn,
            cfg,
            args.id,
            sent_at=str(args.sent_at),
            case_id=str(args.case_id),
        )
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2, default=str))
    else:
        if res.get("ok"):
            suffix = " (unchanged)" if not res.get("changed") else ""
            print(f"appeal {res.get('submission_id')}: {res.get('state')} case={res.get('case_id')}{suffix}")
        else:
            print(f"error: {res.get('error')}", file=sys.stderr)
    return 0 if res.get("ok") else 1


def _cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    conn = db.connect(cfg)
    try:
        res = run_stage(conn, cfg)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2, default=str))
    else:
        print(
            f"appeal run (mode={res.get('mode')}): discovered={res.get('discovered', 0)} "
            f"gathered={res.get('gathered', 0)} sent={res.get('sent', 0)} notified={res.get('notified', 0)}"
        )
    return 0


def register(subparsers: Any) -> None:
    """Register `autoclip appeal list | show | send | skip | record-sent | run` on the CLI parser."""
    ap = subparsers.add_parser("appeal", help="manage Content Rewards rejection appeals")
    asub = ap.add_subparsers(dest="appeal_cmd", metavar="action")

    ls = asub.add_parser("list", help="list all rejection appeals")
    ls.add_argument("--json", action="store_true", help="output JSON")
    ls.set_defaults(fn=_cmd_list)

    sh = asub.add_parser("show", help="show evidence, verdict, files, and draft for one appeal")
    sh.add_argument("id", help="submission_id, cr_submission_id, or case_id")
    sh.add_argument("--json", action="store_true", help="output JSON")
    sh.set_defaults(fn=_cmd_show)

    sn = asub.add_parser("send", help="submit one appeal through the Content Rewards Support form")
    sn.add_argument("id", help="submission_id, cr_submission_id, or case_id")
    sn.add_argument("--dry-run", action="store_true", help="validate draft and pack files without opening browser")
    sn.add_argument("--force", action="store_true", help="allow sending skipped or do_not_appeal cases")
    sn.add_argument("--json", action="store_true", help="output JSON")
    sn.set_defaults(fn=_cmd_send)

    sk = asub.add_parser("skip", help="mark an appeal skipped so it is not sent")
    sk.add_argument("id", help="submission_id, cr_submission_id, or case_id")
    sk.add_argument("--reason", default="", help="optional reason for skipping")
    sk.add_argument("--json", action="store_true", help="output JSON")
    sk.set_defaults(fn=_cmd_skip)

    rs = asub.add_parser(
        "record-sent",
        help="record an appeal sent by hand so automatic runs never try that clip again",
    )
    rs.add_argument("id", help="submission_id, cr_submission_id, or case_id")
    rs.add_argument("--at", required=True, dest="sent_at", help="ISO-8601 timestamp when the appeal was sent")
    rs.add_argument("--case", required=True, dest="case_id", help="Content Rewards Support case ID")
    rs.add_argument("--json", action="store_true", help="output JSON")
    rs.set_defaults(fn=_cmd_record_sent)

    rn = asub.add_parser("run", help="discover rejections, gather evidence, decide verdicts, and process appeals")
    rn.add_argument("--json", action="store_true", help="output JSON")
    rn.set_defaults(fn=_cmd_run)
