"""Discover, store, and draw campaign logos on rendered clips.

Discovery reads the campaign brief, linked rules, and footage shares (Frame.io,
Google Drive, Dropbox, direct image links) to find one unambiguous logo image
per campaign. Preference order: PNG with transparency > SVG (only when a
converter is available in the environment) > opaque PNG > WebP with transparency
> opaque WebP > JPG/JPEG. Never guesses when multiple distinct logos tie for top
rank or when none is found.

Stored logos live under `<home>/logos/` with their SHA-256 recorded in SQLite
`kv` under `campaign_logo:<campaign_id>`. Drawing uses `ffmpeg` to composite the
logo across the full duration of the clip inside the platform safe area (keeping
aspect ratio, near-lossless video re-encode, audio copied bit-for-bit, exact
same dimensions, frame rate, and duration).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import zipfile
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import unquote, urlparse

import httpx
from PIL import Image

from . import clipsterbrief, db, fetch, joinpolicy, requirements, rulelinks, vertex
from .config import GEMINI_CLI, configured_llm
from .db import iso

KV_PREFIX = "campaign_logo:"
REVIEW_KV_PREFIX = "logo_review:"
CHECK_TTL = timedelta(hours=24)
UNJUDGED_RETRY_TTL = timedelta(minutes=15)

VISION_MAX_DIM = 1024
VISION_TIMEOUT = 60.0
GEMINI_VISION_MODEL = "gemini-2.5-flash"
PUBLIK_VISION_BASE_URL = "https://publikhq.com/api/v1"
PUBLIK_VISION_MODEL = "publik-vision"
CLAUDE_VISION_MODEL = "claude-sonnet-5-5"
CLAUDE_STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

PROHIBITED_REASONS: dict[str, str] = {
    "gambling_or_betting": "the logo advertises betting",
    "deposit_bonus": "the logo advertises a deposit bonus",
    "alcohol": "the logo advertises alcohol",
    "tobacco_or_vapes": "the logo advertises tobacco or vapes",
    "adult_content": "the logo advertises adult content",
    "crypto_or_trading": "the logo advertises crypto or trading promises",
    "promo_code_offer": "the logo advertises a promo code offer",
}

LOGO_JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "visible_text",
        "what_it_shows",
        "brand_name",
        "is_logo_or_sponsor_mark",
        "prohibited_categories",
        "clear",
    ],
    "properties": {
        "visible_text": {"type": "string"},
        "what_it_shows": {"type": "string"},
        "brand_name": {"type": "string"},
        "is_logo_or_sponsor_mark": {"type": "boolean"},
        "prohibited_categories": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": list(PROHIBITED_REASONS.keys()),
            },
        },
        "clear": {"type": "boolean"},
    },
}

_LOGO_JUDGE_PROMPT = (
    "Inspect this candidate campaign logo image carefully. "
    "Return ONLY one JSON object matching the schema with these fields:\n"
    "- visible_text: verbatim transcription of every word, number, URL, or code shown in the image (empty string if none).\n"
    "- what_it_shows: concise one-sentence factual description of what the image depicts.\n"
    "- brand_name: the single primary brand, show, game, or company name shown (empty string if none or unclear).\n"
    "- is_logo_or_sponsor_mark: true ONLY if this is a clean brand logo, wordmark, emblem, or sponsor mark; "
    "false if it is a promotional ad banner, call-to-action strip, deposit bonus graphic, screenshot, photo, or anything with an offer.\n"
    "- prohibited_categories: list every applicable category from "
    '["gambling_or_betting", "deposit_bonus", "alcohol", "tobacco_or_vapes", "adult_content", "crypto_or_trading", "promo_code_offer"] '
    "(empty list [] if none apply). Include gambling_or_betting for any casino, sportsbook, betting, or gambling brand "
    "(including 1xBet, Stake.com, Betway, Rainbet, Roobet, Duelbits, JackpotCity, Rollbit, BC.Game, Bet365, BetMGM, DraftKings, FanDuel, Bovada, PokerStars, etc.) "
    "even when shown as a wordmark or icon without extra offer text.\n"
    "- clear: true only if the image is clearly legible and you are certain of the fields above; false if blank, corrupted, unreadable, or unsure."
)

_IMAGE_TEXT_PROHIBITED: list[tuple[str, str]] = [
    (
        "the logo advertises a deposit bonus",
        r"\b(?:(?:first[- ]?)?deposit bonus|bonus on (?:your )?first deposit|welcome bonus|get up to \d+%\s*bonus|free spins?)\b",
    ),
    (
        "the logo advertises a promo code offer",
        r"\b(?:promo\s*code|bonus\s*code|coupon\s*code|referral\s*code|use\s+code\b|enter\s+code\b)\b",
    ),
    (
        "the logo advertises alcohol",
        r"\b(?:vodka|whiskey|whisky|bourbon|tequila|gin\b|rum\b|beer\b|lager|wine\b|champagne|cognac|liquor|hard seltzer|brewery|distillery|drink responsibly)\b",
    ),
    (
        "the logo advertises tobacco or vapes",
        r"\b(?:nicotine|cigarettes?|cigars?|tobacco|vapes?|vaping|e-?cigs?|zyns?|snus|puff bar|juul|elf\s*bar|geek\s*bar)\b",
    ),
    (
        "the logo advertises crypto or trading promises",
        r"\b(?:guaranteed returns?|100x|crypto(?:currency)?|memecoins?|trading signals?|forex|binary options?|funded trader|prop firm)\b",
    ),
]

MAX_LOGO_BYTES = 25 * 1024 * 1024  # 25 MiB per image
MAX_LOGO_ZIP_BYTES = 100 * 1024 * 1024  # 100 MiB Dropbox folder zip scan cap
MAX_LOGO_CANDIDATES = 40
MIN_LOGO_PX = 16
MAX_LOGO_PX = 8192

DEFAULT_WIDTH_RATIO = 0.22  # ~22% of frame width for compact logos
WIDE_LOGO_AR_THRESHOLD = 2.0  # width / height >= 2.0 counts as a wide horizontal logo
WIDE_WIDTH_RATIO = 0.34  # nearer the allowed maximum so wide logos stay readable on a phone
MAX_WIDTH_RATIO = 0.36
MAX_HEIGHT_RATIO = 0.14  # cap tall/square logos so they stay readable but not dominant
MIN_GAP_RATIO = 0.015  # clear gap of at least 1.5% of frame height on every side
SAFE_LEFT_RATIO = 0.06
SAFE_RIGHT_UPPER_RATIO = 0.94
SAFE_RIGHT_LOWER_RATIO = 0.84  # clear of TikTok/IG/Shorts right-side buttons
SAFE_TOP_RATIO = 0.14  # clear of top status/nav chrome
SAFE_DEFAULT_Y_RATIO = 0.22
SAFE_BOTTOM_RATIO = 0.79  # clear of bottom 20% social UI red zone
DEFAULT_HEADLINE_BAND = (0.14, 0.31)  # measured safe band clearing 1 to 3 line headlines
DEFAULT_CAPTION_BAND = (0.60, 0.77)   # measured safe band clearing all caption presets
CAPTION_PRESET_MARGIN_V: dict[str, int] = {
    "gaming_punch": 460,
    "viral_gold": 500,
    "podcast_clean": 500,
    "minimal": 500,
    "classic": 560,
    "beast": 560,
    "hormozi": 560,
    "karaoke-pop": 560,
}

FFMPEG_CRF = 16
FFMPEG_PRESET = "medium"
DURATION_TOLERANCE_S = 0.25
FPS_TOLERANCE_RATIO = 0.02

VALID_PLACEMENTS = (
    "default",
    "top",
    "bottom",
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
)

_IMAGE_EXTS = {".png", ".svg", ".webp", ".jpg", ".jpeg"}
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_LOGO_LABEL_RE = re.compile(
    r"\b(?:logo|logos|watermark|brand\s*kit|brand\s*assets?|png\s*logo|logo\s*folder|logo\s*file|overlay)\b",
    re.I,
)
_NEG_LOGO_RE = re.compile(r"\b(?:no|not|without|don'?t|do\s+not|never|avoid)\s+(?:\w+\s+){0,2}logos?\b", re.I)
_LOGO_FOLDER_RE = re.compile(r"\blogos?\b", re.I)
_BRAND_FOLDER_RE = re.compile(r"\b(?:brand(?:ing)?|watermark|overlay|assets?|pngs?|graphics?)\b", re.I)
_LOGO_NAME_RE = re.compile(r"(?:^|[^a-z0-9])(?:logo|watermark|wordmark|logotype|brandmark)(?:[^a-z0-9]|$)", re.I)
_NON_LOGO_NAME_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:thumb(?:nail)?|screenshot|screen_shot|example|sample|cover|preview|minimap|backdrop|wallpaper)(?:[^a-z0-9]|$)",
    re.I,
)
_PREPLACED_NAME_RE = re.compile(r"(?:pre[_\-\s]?placed|template)", re.I)

_MD_LINK_RE = re.compile(r"\[([^\]]{1,120})\]\((https?://[^\s)]+)\)")
_HTML_LINK_RE = re.compile(r'<a\b[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
_PLAIN_URL_RE = re.compile(r"https?://[^\s<>\"')\]}]+")


@dataclass(frozen=True)
class _Candidate:
    name: str
    source_url: str
    source_tier: int  # 3 = explicit logo link / logo subfolder, 2 = same folder / brand subfolder, 1 = other subfolder
    name_tier: int  # 2 = logo in filename, 1 = inside logo link or logo folder, 0 = neutral
    format_tier: int  # 6=png+alpha, 5=svg(conv), 4=png opaque, 3=webp+alpha, 2=webp opaque, 1=jpg
    fmt: str  # "png" | "webp" | "jpg"
    has_alpha: bool
    width: int
    height: int
    is_preplaced: bool
    sha256: str
    data: bytes
    share_key: str = ""
    folder_path: tuple[str, ...] = ()

    @property
    def rank(self) -> tuple[int, int, int]:
        return (self.source_tier, self.name_tier, self.format_tier)


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _safe_campaign_slug(campaign_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", str(campaign_id or "")).strip("._-")
    if not slug:
        slug = hashlib.sha256(str(campaign_id).encode("utf-8")).hexdigest()[:16]
    if len(slug) > 80:
        h = hashlib.sha256(str(campaign_id).encode("utf-8")).hexdigest()[:12]
        slug = f"{slug[:64]}_{h}"
    return slug


def _clean_url(url: str) -> str:
    return url.strip().rstrip(".,;:!?")


def svg_converter_available() -> str | None:
    """Return the name of an available SVG-to-PNG converter in the runtime, or None."""
    try:
        import cairosvg  # noqa: F401
        return "cairosvg"
    except Exception:
        pass
    for tool in ("rsvg-convert", "inkscape"):
        if shutil.which(tool):
            return tool
    return None


def _convert_svg_to_png(svg_bytes: bytes) -> bytes | None:
    conv = svg_converter_available()
    if conv is None:
        return None
    if conv == "cairosvg":
        import cairosvg

        out = cairosvg.svg2png(bytestring=svg_bytes, output_width=1024)
        return bytes(out) if out else None
    with tempfile.TemporaryDirectory(prefix="autoclip_svg_") as td:
        src = Path(td) / "in.svg"
        dst = Path(td) / "out.png"
        src.write_bytes(svg_bytes)
        if conv == "rsvg-convert":
            cmd = ["rsvg-convert", "-w", "1024", "-o", str(dst), str(src)]
        else:
            cmd = ["inkscape", str(src), "--export-type=png", f"--export-filename={dst}", "--export-width=1024"]
        res = subprocess.run(cmd, capture_output=True, timeout=30)
        if res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
            return dst.read_bytes()
    return None


def extract_logo_links(text: str) -> list[tuple[str, bool]]:
    """Extract `(url, is_logo_labelled)` pairs from brief/rules text, deduplicated in order."""
    if not text:
        return []
    order: list[str] = []
    labelled: dict[str, bool] = {}

    def _add(url: str, is_logo: bool) -> None:
        u = _clean_url(url)
        if not u.startswith(("http://", "https://")):
            return
        if u not in labelled:
            order.append(u)
            labelled[u] = is_logo
        elif is_logo:
            labelled[u] = True

    for m in _MD_LINK_RE.finditer(text):
        label, url = m.group(1), m.group(2)
        ctx = text[max(0, m.start() - 60): min(len(text), m.end() + 40)]
        is_logo = bool(_LOGO_LABEL_RE.search(label)) or (
            bool(_LOGO_LABEL_RE.search(ctx)) and not bool(_NEG_LOGO_RE.search(ctx))
        )
        _add(url, is_logo)

    for m in _HTML_LINK_RE.finditer(text):
        url, inner = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2))
        ctx = text[max(0, m.start() - 60): min(len(text), m.end() + 40)]
        is_logo = bool(_LOGO_LABEL_RE.search(inner)) or (
            bool(_LOGO_LABEL_RE.search(ctx)) and not bool(_NEG_LOGO_RE.search(ctx))
        )
        _add(url, is_logo)

    for m in _PLAIN_URL_RE.finditer(text):
        url = m.group(0)
        before = text[max(0, m.start() - 70): m.start()]
        after = text[m.end(): min(len(text), m.end() + 30)]
        line_ctx = f"{before} {after}"
        # Restrict line context to same line/sentence so unrelated lines do not bleed
        before_line = before.splitlines()[-1] if before.splitlines() else ""
        after_line = after.splitlines()[0] if after.splitlines() else ""
        same_line = f"{before_line} {after_line}"
        is_logo = bool(_LOGO_LABEL_RE.search(same_line)) and not bool(_NEG_LOGO_RE.search(line_ctx))
        _add(url, is_logo)

    return [(u, labelled[u]) for u in order]


def parse_placement(text: str) -> str:
    """Parse simple logo placement instructions from brief/rules text.

    Returns one of VALID_PLACEMENTS:
    "default", "top", "bottom", "top_left", "top_right", "bottom_left", "bottom_right".
    """
    if not text:
        return "default"
    # Inspect lines/sentences mentioning logo/watermark/overlay/placement/position,
    # falling back to explicit placement phrases ("below the clip", "top right corner").
    clauses = re.split(r"[\r\n.!?;]+", text)
    relevant = [
        c.strip() for c in clauses
        if re.search(r"\b(?:logo|watermark|overlay|plac(?:e|ement)|position|corner|below\s+the\s+(?:clip|video)|above\s+the\s+(?:clip|video))\b", c, re.I)
    ]
    scan = "\n".join(relevant) if relevant else ""
    if not scan:
        return "default"

    # Explicit corners first
    if re.search(r"\b(?:top|upper)[\s\-]+left\b|\bleft[\s\-]+(?:top|upper)\b", scan, re.I):
        return "top_left"
    if re.search(r"\b(?:top|upper)[\s\-]+right\b|\bright[\s\-]+(?:top|upper)\b", scan, re.I):
        return "top_right"
    if re.search(r"\b(?:bottom|lower)[\s\-]+left\b|\bleft[\s\-]+(?:bottom|lower)\b", scan, re.I):
        return "bottom_left"
    if re.search(r"\b(?:bottom|lower)[\s\-]+right\b|\bright[\s\-]+(?:bottom|lower)\b", scan, re.I):
        return "bottom_right"
    if re.search(r"\b(?:in|at|on)\s+(?:the\s+|a\s+)?corner\b|\bcorner\s+(?:of\s+the\s+)?(?:clip|video|screen|frame)\b|\blogo\s+(?:in\s+)?(?:the\s+)?corner\b", scan, re.I):
        return "top_left"

    # Below / bottom vs above / top
    has_bottom = bool(re.search(
        r"\b(?:below|under|underneath)\s+(?:the\s+)?(?:clip|video|footage|frame|content|gameplay)\b"
        r"|\b(?:at|on|near|in|to)\s+(?:the\s+)?(?:bottom|lower)\b"
        r"|\bbottom\s+(?:of\s+the\s+)?(?:clip|video|screen|frame|center|middle)\b"
        r"|\blogo\s+(?:at\s+the\s+)?(?:bottom|below)\b",
        scan, re.I,
    ))
    has_top = bool(re.search(
        r"\b(?:above|over)\s+(?:the\s+)?(?:clip|video|footage|frame|content|gameplay)\b"
        r"|\b(?:at|on|near|in|to)\s+(?:the\s+)?(?:top|upper)\b"
        r"|\btop\s+(?:of\s+the\s+)?(?:clip|video|screen|frame|center|middle)\b"
        r"|\blogo\s+(?:at\s+the\s+)?(?:top|above)\b",
        scan, re.I,
    ))
    if has_bottom and not has_top:
        return "bottom"
    if has_top and not has_bottom:
        return "top"
    return "default"


def _norm_y(val: Any, frame_h: int) -> int | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    v = float(val)
    if v < 0:
        return None
    if 0.0 < v <= 1.0:
        return int(round(v * frame_h))
    return int(round(v))


def _box_y_band(box: Any, frame_h: int) -> tuple[int, int] | None:
    if isinstance(box, dict):
        if "top" in box and "bottom" in box:
            t, b = _norm_y(box["top"], frame_h), _norm_y(box["bottom"], frame_h)
            if t is not None and b is not None and b > t:
                return (t, b)
        if "y" in box and ("h" in box or "height" in box):
            t = _norm_y(box["y"], frame_h)
            h = _norm_y(box.get("h", box.get("height")), frame_h)
            if t is not None and h is not None and h > 0:
                return (t, t + h)
    elif isinstance(box, (list, tuple)):
        if len(box) == 2:
            t, b = _norm_y(box[0], frame_h), _norm_y(box[1], frame_h)
            if t is not None and b is not None and b > t:
                return (t, b)
        elif len(box) == 4:
            t, h = _norm_y(box[1], frame_h), _norm_y(box[3], frame_h)
            if t is not None and h is not None and h > 0:
                return (t, t + h)
    return None


def _resolve_headline_band(
    frame_h: int,
    clip_meta: dict[str, Any] | None,
    headline_band: tuple[int, int] | None,
) -> tuple[int, int] | None:
    if headline_band is not None:
        t, b = int(headline_band[0]), int(headline_band[1])
        return (t, b) if b > t >= 0 else None

    if isinstance(clip_meta, dict):
        for key in ("headline_box", "hook_box", "card_box"):
            if key in clip_meta and clip_meta[key] is not None:
                band = _box_y_band(clip_meta[key], frame_h)
                if band is not None:
                    return band
        if "headline_bottom_y" in clip_meta and clip_meta["headline_bottom_y"] is not None:
            b = _norm_y(clip_meta["headline_bottom_y"], frame_h)
            if b is None or b <= 0:
                return None
            t = _norm_y(clip_meta.get("headline_top_y"), frame_h)
            return (t if t is not None and t < b else int(round(SAFE_TOP_RATIO * frame_h)), b)
        if clip_meta.get("has_headline") is False or clip_meta.get("headline_lines") == 0:
            return None
        lines = clip_meta.get("headline_lines")
        if isinstance(lines, int) and not isinstance(lines, bool) and lines > 0:
            ratio = 0.21 if lines == 1 else (0.24 if lines == 2 else DEFAULT_HEADLINE_BAND[1])
            return (int(round(DEFAULT_HEADLINE_BAND[0] * frame_h)), int(round(ratio * frame_h)))

        has_any_key = any(k in clip_meta for k in ("headline", "hook", "card_text", "card_style"))
        if has_any_key:
            hook_obj = clip_meta.get("hook")
            hook_txt = str(hook_obj.get("overlay_text") or "").strip() if isinstance(hook_obj, dict) else ""
            txt = str(clip_meta.get("headline") or "").strip() or hook_txt or str(clip_meta.get("card_text") or "").strip()
            cstyle = str(clip_meta.get("card_style") or "").strip()
            if not txt and not cstyle:
                return None
            if txt:
                n_lines = sum(max(1, len(textwrap.wrap(ln, width=18, break_long_words=False)))
                              for ln in txt.splitlines() if ln.strip())
                n_lines = max(1, min(3, n_lines))
                ratio = 0.21 if n_lines == 1 else (0.24 if n_lines == 2 else DEFAULT_HEADLINE_BAND[1])
                return (int(round(DEFAULT_HEADLINE_BAND[0] * frame_h)), int(round(ratio * frame_h)))
            return (int(round(DEFAULT_HEADLINE_BAND[0] * frame_h)), int(round(DEFAULT_HEADLINE_BAND[1] * frame_h)))

    return (int(round(DEFAULT_HEADLINE_BAND[0] * frame_h)), int(round(DEFAULT_HEADLINE_BAND[1] * frame_h)))


def _resolve_caption_band(
    frame_h: int,
    clip_meta: dict[str, Any] | None,
    caption_band: tuple[int, int] | None,
) -> tuple[int, int] | None:
    if caption_band is not None:
        t, b = int(caption_band[0]), int(caption_band[1])
        return (t, b) if b > t >= 0 else None

    if isinstance(clip_meta, dict):
        if clip_meta.get("has_captions") is False:
            return None
        if clip_meta.get("caption_box") is not None:
            band = _box_y_band(clip_meta["caption_box"], frame_h)
            if band is not None:
                return band
        if clip_meta.get("caption_top_y") is not None:
            t = _norm_y(clip_meta["caption_top_y"], frame_h)
            b = _norm_y(clip_meta.get("caption_bottom_y"), frame_h)
            if t is not None:
                return (t, b if (b is not None and b > t) else int(round(DEFAULT_CAPTION_BAND[1] * frame_h)))
        preset = str(clip_meta.get("caption_preset") or "").strip().lower()
        if preset in CAPTION_PRESET_MARGIN_V:
            mv = CAPTION_PRESET_MARGIN_V[preset]
            top_y = int(round(frame_h - ((mv + 200) * frame_h / 1920.0)))
            bot_y = int(round(frame_h - (max(0, mv - 30) * frame_h / 1920.0)))
            return (max(0, top_y), min(frame_h, bot_y))

    return (int(round(DEFAULT_CAPTION_BAND[0] * frame_h)), int(round(DEFAULT_CAPTION_BAND[1] * frame_h)))


def compute_overlay_geometry(
    frame_w: int,
    frame_h: int,
    logo_w: int,
    logo_h: int,
    placement: str = "default",
    *,
    is_preplaced: bool = False,
    clip_meta: dict[str, Any] | None = None,
    headline_band: tuple[int, int] | None = None,
    caption_band: tuple[int, int] | None = None,
) -> dict[str, int | str]:
    """Compute exact `(x, y, width, height, placement)` for drawing a logo inside the safe area.

    Guarantees a clear gap >= `MIN_GAP_RATIO * frame_h` (1.5% of frame height) on every side from
    the headline box, captions band, and safe edges, and sizes wide logos near the allowed maximum
    so they stay readable on a phone.
    """
    if frame_w < 64 or frame_h < 64:
        raise ValueError(f"invalid video frame size: {frame_w}x{frame_h}")
    if logo_w < 1 or logo_h < 1:
        raise ValueError(f"invalid logo size: {logo_w}x{logo_h}")

    if is_preplaced:
        frame_ar = frame_w / frame_h
        logo_ar = logo_w / logo_h
        if abs(frame_ar - logo_ar) / frame_ar <= 0.03:
            return {"x": 0, "y": 0, "width": int(frame_w), "height": int(frame_h), "placement": "preplaced"}

    pos = placement if placement in VALID_PLACEMENTS else "default"
    gap = max(1, int(math.ceil(MIN_GAP_RATIO * frame_h)))

    hb = _resolve_headline_band(frame_h, clip_meta, headline_band)
    cb = _resolve_caption_band(frame_h, clip_meta, caption_band)

    safe_left = max(int(round(SAFE_LEFT_RATIO * frame_w)), gap)
    safe_right_upper = min(int(round(SAFE_RIGHT_UPPER_RATIO * frame_w)), frame_w - gap)
    safe_right_lower = min(int(round(SAFE_RIGHT_LOWER_RATIO * frame_w)), frame_w - gap)
    safe_top = int(round(SAFE_TOP_RATIO * frame_h))
    safe_bottom = int(round(SAFE_BOTTOM_RATIO * frame_h))

    is_lower = pos in ("bottom", "bottom_left", "bottom_right")
    x_right = safe_right_lower if is_lower else safe_right_upper

    slot_top = max(safe_top + gap, hb[1] + gap) if hb is not None else (safe_top + gap)
    slot_bottom = min(safe_bottom - gap, cb[0] - gap) if cb is not None else (safe_bottom - gap)
    if slot_bottom <= slot_top + 4:
        slot_top = safe_top + gap
        slot_bottom = max(slot_top + 4, safe_bottom - gap)

    logo_ar = logo_w / logo_h
    width_ratio = WIDE_WIDTH_RATIO if logo_ar >= WIDE_LOGO_AR_THRESHOLD else DEFAULT_WIDTH_RATIO
    max_w = max(2, min(int(round(MAX_WIDTH_RATIO * frame_w)), x_right - safe_left))
    target_w = max(2, min(int(round(width_ratio * frame_w)), max_w))
    max_h = max(2, min(int(round(MAX_HEIGHT_RATIO * frame_h)), slot_bottom - slot_top))

    scale = min(target_w / logo_w, max_h / logo_h)
    lw = max(2, int(round(logo_w * scale)))
    lh = max(2, int(round(logo_h * scale)))
    if lw > max_w:
        s2 = max_w / logo_w
        lw = max(2, int(math.floor(logo_w * s2)))
        lh = max(2, int(round(logo_h * s2)))
    if lh > max_h:
        s2 = max_h / logo_h
        lh = max(2, int(math.floor(logo_h * s2)))
        lw = max(2, int(round(logo_w * s2)))

    if pos in ("default", "top", "bottom"):
        x = int(round((frame_w - lw) / 2))
        x = max(safe_left, min(x, x_right - lw))
    elif pos in ("top_left", "bottom_left"):
        x = safe_left
    elif pos == "top_right":
        x = safe_right_upper - lw
    else:
        x = safe_right_lower - lw

    if is_lower or (pos == "default" and hb is not None and hb[1] > int(round(0.27 * frame_h))):
        y = max(slot_top, slot_bottom - lh)
    else:
        y = slot_top

    x = max(safe_left, min(x, x_right - lw))
    y = max(slot_top, min(y, slot_bottom - lh))
    return {"x": int(x), "y": int(y), "width": int(lw), "height": int(lh), "placement": pos}


def evidence_has_drawn_logo(evidence: dict[str, Any] | None, clip_path: Path | str | None = None) -> bool:
    """True only when the clip's evidence proves a campaign logo was really drawn onto this clip."""
    if not isinstance(evidence, dict):
        return False
    logo = evidence.get("logo")
    if not isinstance(logo, dict) or logo.get("drawn") is not True:
        return False
    sha = str(logo.get("sha256") or "").strip().lower()
    if not _HEX64_RE.match(sha):
        return False
    clip_sha = str(logo.get("clip_sha256") or "").strip().lower()
    if clip_path is not None and clip_sha:
        p = Path(clip_path)
        if not p.is_file():
            return False
        if not _HEX64_RE.match(clip_sha):
            return False
        try:
            if fetch.sha256_file(p).lower() != clip_sha:
                return False
        except OSError:
            return False
    return True


def _kv_key(campaign_id: str) -> str:
    return f"{KV_PREFIX}{campaign_id}"


def _review_key(sha256: str, asset_kind: str = "logo") -> str:
    suffix = "" if asset_kind == "logo" else f":{asset_kind}"
    return f"{REVIEW_KV_PREFIX}{sha256.strip().lower()}{suffix}"


def logo_review(conn: sqlite3.Connection, sha256: str, asset_kind: str = "logo") -> dict[str, Any] | None:
    """Return the cached vision judgement dict for image `sha256`, or None if never judged."""
    sha = str(sha256 or "").strip().lower()
    if not _HEX64_RE.match(sha):
        return None
    raw = db.kv_get(conn, _review_key(sha, asset_kind))
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def logo_status(conn: sqlite3.Connection, campaign_id: str) -> dict[str, Any] | None:
    """Return the parsed stored kv dict for `campaign_id`, or None if never checked."""
    raw = db.kv_get(conn, _kv_key(campaign_id))
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def campaign_refusal(conn: sqlite3.Connection, campaign_id: str) -> str | None:
    """Return a whole-campaign block reason (`not allowed: <reason>`) when the campaign's logo was refused
    for prohibited content (or a previously stored logo matches current gambling/betting rules), else None."""
    rec = logo_status(conn, campaign_id)
    if not rec:
        return None
    if rec.get("status") == "refused" and rec.get("campaign_blocking"):
        reason = str(rec.get("reason") or "").strip()
        if not reason:
            return None
        if reason.startswith("not allowed:"):
            return reason
        return f"not allowed: {reason}"
    if rec.get("status") == "found":
        # The file name only: the folder is ours, and a word in it says nothing about the campaign.
        meta_bits = [Path(str(rec.get("path") or "")).name, *(str(rec.get(k) or "") for k in ("name", "source_url"))]
        sha = str(rec.get("sha256") or "").strip().lower()
        rev = logo_review(conn, sha, rec.get("asset_kind") or "logo") if _HEX64_RE.match(sha) else None
        if isinstance(rev, dict):
            meta_bits.extend(str(rev.get(k) or "") for k in ("visible_text", "what_it_shows", "brand_name"))
        if any(joinpolicy.gambling_hit(b, skip_negated=False) for b in meta_bits if b.strip()):
            return "not allowed: the logo advertises betting"
    return None


def campaign_hold(conn: sqlite3.Connection, campaign_id: str) -> str | None:
    """Return an owner-hold reason when a campaign's provided logo could not be read or recognised."""
    rec = logo_status(conn, campaign_id)
    if not rec or rec.get("status") != "unjudged":
        return None
    reason = str(rec.get("reason") or "").strip()
    if reason:
        return f"owner only: logo could not be read or recognised ({reason})"
    return "owner only: logo could not be read or recognised"


def stored_logo(conn: sqlite3.Connection, campaign_id: str) -> dict[str, Any] | None:
    """Return the stored logo record only when status=='found', file exists, sha256 matches,
    and the image has an approved vision judgement in `logo_review:<sha256>` (LG10)."""
    if campaign_refusal(conn, campaign_id):
        return None
    rec = logo_status(conn, campaign_id)
    if not rec or rec.get("status") != "found":
        return None
    path_raw = rec.get("path")
    sha = str(rec.get("sha256") or "").strip().lower()
    if not path_raw or not _HEX64_RE.match(sha):
        return None
    rev = logo_review(conn, sha, rec.get("asset_kind") or "logo")
    if not rev or rev.get("verdict") != "approved":
        return None
    p = Path(str(path_raw))
    if not p.is_file():
        return None
    try:
        if fetch.sha256_file(p).lower() != sha:
            return None
    except OSError:
        return None
    return rec


def has_logo(conn: sqlite3.Connection, campaign_id: str) -> bool:
    """True only when a valid, vision-approved stored logo file with matching sha256 exists for `campaign_id`."""
    return stored_logo(conn, campaign_id) is not None


def artwork_for_brief(conn, campaign, extra_text: str = "") -> dict | None:
    record = stored_logo(conn, campaign.id)
    if record and clipsterbrief.applies(campaign) and clipsterbrief.data(campaign):
        if record.get("brief_revision") != clipsterbrief.revision(campaign, extra_text):
            return None
    return record


def due(
    conn: sqlite3.Connection,
    campaign: Any,
    now: datetime | None = None,
    extra_text: str = "",
) -> bool:
    """True when `campaign` demands a logo, has no valid stored logo, and its retry TTL has elapsed.
    Unjudged images retry after UNJUDGED_RETRY_TTL (15m); other checks retry after CHECK_TTL (24h)."""
    if not requirements.demands_logo(campaign, extra_text):
        return False
    cid = str(getattr(campaign, "id", "") or "")
    if not cid:
        return False
    if artwork_for_brief(conn, campaign, extra_text):
        return False
    rec = logo_status(conn, cid)
    if (clipsterbrief.applies(campaign) and clipsterbrief.data(campaign)
            and (rec or {}).get("brief_revision") != clipsterbrief.revision(campaign, extra_text)):
        return True
    if rec:
        checked = _parse_iso(rec.get("checked_at"))
        ttl = UNJUDGED_RETRY_TTL if rec.get("status") == "unjudged" else CHECK_TTL
        if checked is not None and (_now_utc(now) - checked) < ttl:
            return False
    return True


def _normalize_brand(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _prepare_vision_jpeg(img_bytes: bytes) -> bytes:
    """Render a normalized RGB JPEG preview (alpha composited onto neutral mid-gray so both white
    and black logos stay legible, capped to VISION_MAX_DIM px)."""
    with Image.open(io.BytesIO(img_bytes)) as im:
        im.load()
        if max(im.size) > VISION_MAX_DIM:
            im.thumbnail((VISION_MAX_DIM, VISION_MAX_DIM), Image.Resampling.LANCZOS)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (128, 128, 128, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = im.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=90)
        return buf.getvalue()


def _extract_json_object(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    dec = json.JSONDecoder()
    pos = 0
    while True:
        lo = s.find("{", pos)
        if lo < 0:
            break
        try:
            obj, _ = dec.raw_decode(s, lo)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        pos = lo + 1
    return None


def _publik_shared_file() -> Path:
    override = os.environ.get("PUBLIK_SHARED_AUTH_FILE")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "publik" / "apps" / "publikclip.json"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "publik" / "apps" / "publikclip.json"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "publik" / "apps" / "publikclip.json"


def _publikclip_secrets(cfg: Any) -> dict[str, Any]:
    candidates: list[Path] = []
    env_home = os.environ.get("PUBLIKCLIP_HOME")
    if env_home:
        candidates.append(Path(env_home).expanduser() / "secrets.json")
    cfg_pk = getattr(cfg, "publikclip_home", None)
    if cfg_pk:
        candidates.append(Path(cfg_pk).expanduser() / "secrets.json")
    candidates.append(Path.home() / ".publikclip" / "secrets.json")
    for fp in candidates:
        if fp.is_file():
            try:
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    return {}


def _resolve_publik_cred(cfg: Any) -> tuple[str, str, str] | None:
    """Return `(base_url, api_key, vision_model)` if Publik API credentials exist, else None."""
    env_key = (os.environ.get("PUBLIK_API_KEY") or "").strip()
    env_base = (os.environ.get("PUBLIK_API_BASE_URL") or "").strip().rstrip("/")
    if env_key:
        return env_base or PUBLIK_VISION_BASE_URL, env_key, PUBLIK_VISION_MODEL
    sec = _publikclip_secrets(cfg)
    if isinstance(sec.get("publik_api_key"), str) and sec["publik_api_key"].strip():
        base = str(sec.get("publik_base_url") or PUBLIK_VISION_BASE_URL).strip().rstrip("/")
        return base, sec["publik_api_key"].strip(), PUBLIK_VISION_MODEL
    shared = _publik_shared_file()
    if shared.is_file():
        try:
            d = json.loads(shared.read_text(encoding="utf-8-sig"))
            key = str(d.get("api_key") or d.get("token") or "").strip()
            if key:
                base = str(d.get("base_url") or PUBLIK_VISION_BASE_URL).strip().rstrip("/")
                models = d.get("models") if isinstance(d.get("models"), dict) else {}
                model = str(models.get("vision") or PUBLIK_VISION_MODEL).strip()
                return base, key, model
        except Exception:
            pass
    return None


def _resolve_gemini_key(cfg: Any) -> str | None:
    for var in ("PUBLIKCLIP_GEMINI_API_KEY", "GEMINI_API_KEY"):
        val = (os.environ.get(var) or "").strip()
        if val:
            return val
    sec = _publikclip_secrets(cfg)
    val = str(sec.get("gemini_api_key") or "").strip()
    return val or None


def _usage_cost_usd(usage: dict[str, Any] | None, model: str) -> float | None:
    if not isinstance(usage, dict):
        return None
    in_tok = int(usage.get("promptTokenCount") or 0)
    out_tok = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
    if "2.5-flash" in model:
        p = {"in": 0.30, "out": 2.50}
    else:
        return None
    return round((in_tok * p["in"] + out_tok * p["out"]) / 1_000_000.0, 6)


def _generate_content_vision(
    url: str,
    headers: dict[str, str],
    jpeg_bytes: bytes,
    *,
    provider: str,
    model: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    return _generate_content_json(
        url, headers, _LOGO_JUDGE_PROMPT, LOGO_JUDGE_SCHEMA,
        provider=provider, model=model, media=("image/jpeg", jpeg_bytes),
    )


def _generate_content_json(
    url: str, headers: dict[str, str], prompt: str, schema: dict,
    *, provider: str, model: str, media: tuple[str, bytes] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    parts = [{"text": prompt}]
    if media:
        mime, data = media
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}})
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": schema, "temperature": 0.0},
    }
    with httpx.Client(timeout=VISION_TIMEOUT) as client:
        r = client.post(url, headers=headers, json=body)
        r.raise_for_status()
        payload = r.json()
    cands = payload.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    text = "".join(str(pt.get("text") or "") for pt in parts if isinstance(pt, dict) and not pt.get("thought"))
    parsed = _extract_json_object(text)
    if parsed is None:
        raise RuntimeError(f"{provider} returned non-JSON vision response")
    cost_usd: float | None = None
    charge_hdr = r.headers.get("x-publik-charge-micros")
    if charge_hdr:
        try:
            cost_usd = round(int(charge_hdr) / 1_000_000.0, 6)
        except ValueError:
            pass
    if cost_usd is None:
        cost_usd = _usage_cost_usd(payload.get("usageMetadata"), model)
    meta = {
        "provider": provider,
        "model": model,
        "cost_usd": cost_usd,
        "usage": payload.get("usageMetadata") if isinstance(payload.get("usageMetadata"), dict) else None,
    }
    return parsed, meta


def _call_claude_cli_vision(jpeg_bytes: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="autoclip_logo_vision_") as td:
        img_path = Path(td) / "logo.jpg"
        img_path.write_bytes(jpeg_bytes)
        prompt = f"Use the Read tool to view {img_path} and inspect it.\n\n{_LOGO_JUDGE_PROMPT}"
        return _call_claude_json(prompt, td, image=img_path)


def _call_claude_json(prompt: str, cwd: str, *, image: Path | None = None,
                      schema: dict | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    override = os.environ.get("PUBLIKCLIP_CLAUDE_BIN")
    cbin = (shutil.which(override) or (override if Path(override).exists() else None)) if override else shutil.which("claude")
    if not cbin:
        raise RuntimeError("claude CLI not found on PATH")
    model = os.environ.get("PUBLIKCLIP_CLAUDE_MODEL_LARGE") or CLAUDE_VISION_MODEL
    env = {k: v for k, v in os.environ.items() if k not in CLAUDE_STRIPPED_ENV}
    cmd = [cbin, "-p", "--output-format", "json", "--model", model,
           "--tools", "Read" if image else "", "--no-session-persistence", "--disable-slash-commands"]
    if image:
        cmd.extend(["--allowedTools", "Read"])
    if schema:
        cmd.extend(["--json-schema", json.dumps(schema)])
    if not schema:
        cmd.append(prompt)
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=env, timeout=120)
    else:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd, env=env, timeout=120)
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        payload = {}
    if proc.returncode != 0 or payload.get("is_error"):
        detail = str(payload.get("result") or proc.stderr or "claude failed").strip()
        raise RuntimeError(f"claude CLI failed: {detail[:240]}")
    parsed = payload.get("structured_output") if schema else _extract_json_object(str(payload.get("result") or ""))
    if not isinstance(parsed, dict):
        raise RuntimeError("claude CLI returned non-JSON response")
    cost = payload.get("total_cost_usd")
    return parsed, {"provider": "claude", "model": model,
                    "cost_usd": round(float(cost), 6) if isinstance(cost, (int, float)) else None}


def _call_vision_model(cfg: Any, img_bytes: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call ONLY the vision model access named in the bot's own settings (publik, claude, or gemini
    with the bot's own key; works on macOS and Windows). Missing/limit/unsupported engines raise
    RuntimeError so the image stays unjudged and is tried again later."""
    jpeg_bytes = _prepare_vision_jpeg(img_bytes)
    settings = getattr(cfg, "settings", None)
    engine = (configured_llm(settings) if isinstance(settings, dict) else None) or str(getattr(cfg, "llm_mode", "") or "claude")
    engine = engine.strip().lower()

    if engine == "publik":
        cred = _resolve_publik_cred(cfg)
        if not cred:
            raise RuntimeError("vision model unavailable (publik: no credential configured)")
        base, key, model = cred
        url = f"{base}/gemini/v1beta/models/{model}:generateContent"
        return _generate_content_vision(
            url,
            {"x-goog-api-key": key, "Content-Type": "application/json"},
            jpeg_bytes,
            provider="publik",
            model=model,
        )
    if engine == "gemini":
        key = _resolve_gemini_key(cfg)
        if not key:
            raise RuntimeError("vision model unavailable (gemini: no API key configured)")
        model = os.environ.get("PUBLIKCLIP_GEMINI_MODEL") or GEMINI_VISION_MODEL
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        return _generate_content_vision(
            url,
            {"x-goog-api-key": key, "Content-Type": "application/json"},
            jpeg_bytes,
            provider="gemini",
            model=model,
        )
    if engine == "claude":
        return _call_claude_cli_vision(jpeg_bytes)
    if engine == GEMINI_CLI:
        return vertex.ask(_LOGO_JUDGE_PROMPT, LOGO_JUDGE_SCHEMA, media=("image/jpeg", jpeg_bytes))

    raise RuntimeError(f"vision model unavailable (engine '{engine}' does not provide vision access)")


def evaluate_logo_judgement(raw: Any, *, asset_kind: str = "logo") -> dict[str, Any]:
    """Deterministically evaluate a vision model's reading of a candidate logo image.
    Runs extracted text through the same gambling and topic checks used on campaign briefs
    (`scout.scoring.GAMBLING_ADULT_PATTERNS` and `joinpolicy.topic`).
    Missing/malformed/unclear answers return verdict='unjudged' (fail closed, retry later)."""
    if not isinstance(raw, dict):
        return {"verdict": "unjudged", "reason": "vision model returned an invalid answer", "campaign_blocking": False}

    clear = raw.get("clear")
    is_logo = raw.get("is_logo_or_sponsor_mark")
    visible_text = raw.get("visible_text")
    what_it_shows = raw.get("what_it_shows")
    brand_name = raw.get("brand_name")
    prohibited = raw.get("prohibited_categories")

    if (
        not isinstance(clear, bool)
        or not isinstance(is_logo, bool)
        or not isinstance(visible_text, str)
        or not isinstance(what_it_shows, str)
        or not isinstance(prohibited, list)
    ):
        return {"verdict": "unjudged", "reason": "vision model answer was incomplete", "campaign_blocking": False}

    if not clear or not what_it_shows.strip():
        return {"verdict": "unjudged", "reason": "vision model could not clearly read the image", "campaign_blocking": False}

    clean_brand = str(brand_name or "").strip() if isinstance(brand_name, str) else ""
    clean_prohibited = [str(c).strip().lower() for c in prohibited if str(c).strip().lower() in PROHIBITED_REASONS]

    from .scout import scoring as _scoring

    text_hits: list[str] = []
    reason = ""

    if clean_prohibited:
        reason = PROHIBITED_REASONS[clean_prohibited[0]]

    gambling_hits_text = _scoring._matches(_scoring.GAMBLING_ADULT_PATTERNS, visible_text, skip_negated=False)
    gambling_hits_brand = _scoring._matches(_scoring.GAMBLING_ADULT_PATTERNS, clean_brand, skip_negated=False) if clean_brand else []
    gambling_hits_desc = _scoring._matches(_scoring.GAMBLING_ADULT_PATTERNS, what_it_shows, skip_negated=True)
    gambling_hits = list(dict.fromkeys([*gambling_hits_text, *gambling_hits_brand, *gambling_hits_desc]))
    if gambling_hits:
        text_hits.extend(gambling_hits)
        if not reason:
            adult_re = re.compile(r"porn|onlyfans|nsfw|18\+|xxx|adult|camgirl", re.I)
            if all(adult_re.search(h) for h in gambling_hits):
                reason = "the logo advertises adult content"
            else:
                reason = "the logo advertises betting"

    for snippet, skip_neg in ((visible_text, False), (clean_brand, False), (what_it_shows, True)):
        if not snippet.strip():
            continue
        ghit = joinpolicy.gambling_hit(snippet, skip_negated=skip_neg)
        if ghit:
            if ghit not in text_hits:
                text_hits.append(ghit)
            if not reason:
                reason = "the logo advertises betting"
        topic = joinpolicy.topic(SimpleNamespace(title="", brief_text=snippet))
        if topic:
            if f"topic:{topic}" not in text_hits:
                text_hits.append(f"topic:{topic}")
            if not reason:
                reason = "the logo advertises betting" if topic == "gambling or betting" else f"the logo advertises {topic}"

    for plain_reason, pat in _IMAGE_TEXT_PROHIBITED:
        m = re.search(pat, visible_text, re.I)
        if m:
            if m.group(0) not in text_hits:
                text_hits.append(m.group(0))
            if not reason:
                reason = plain_reason

    base = {
        "visible_text": visible_text.strip(),
        "what_it_shows": what_it_shows.strip(),
        "brand_name": clean_brand,
        "is_logo_or_sponsor_mark": is_logo,
        "prohibited_categories": clean_prohibited,
        "text_policy_hits": text_hits,
    }

    if reason:
        return {**base, "verdict": "refused", "reason": reason, "campaign_blocking": True}

    if not is_logo and asset_kind == "logo":
        return {
            **base,
            "verdict": "refused",
            "reason": "the image is not a logo or sponsor mark",
            "campaign_blocking": False,
        }

    if asset_kind == "logo" and not visible_text.strip() and not clean_brand:
        return {
            **base,
            "verdict": "unjudged",
            "reason": "vision model could not read text or recognise the brand on the logo",
            "campaign_blocking": False,
        }

    return {**base, "verdict": "approved", "reason": "", "campaign_blocking": False}


def judge_logo_image(
    conn: sqlite3.Connection,
    cfg: Any,
    img_bytes: bytes,
    sha256: str,
    *,
    name: str = "",
    asset_kind: str = "logo",
    judge_fn: Callable[[bytes, str], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read and judge a candidate logo image. Cached permanently in kv under `logo_review:<sha256>`
    only when a clear approved/refused judgement is produced; errors and unclear answers return
    verdict='unjudged' without caching so the image is tried again later (never treated as fine)."""
    sha = str(sha256 or hashlib.sha256(img_bytes).hexdigest()).strip().lower()
    cached = logo_review(conn, sha, asset_kind)
    if cached and cached.get("verdict") in ("approved", "refused"):
        return cached

    meta: dict[str, Any] = {"provider": "custom" if judge_fn is not None else "", "model": "", "cost_usd": None}
    try:
        if judge_fn is not None:
            raw = judge_fn(img_bytes, name)
        else:
            raw, meta = _call_vision_model(cfg, img_bytes)
    except Exception as exc:
        return {
            "verdict": "unjudged",
            "sha256": sha,
            "reason": f"logo could not be judged: {exc}",
            "campaign_blocking": False,
            "visible_text": "",
            "what_it_shows": "",
            "brand_name": "",
            "is_logo_or_sponsor_mark": False,
            "prohibited_categories": [],
            "text_policy_hits": [],
            "provider": meta.get("provider") or "",
            "model": meta.get("model") or "",
            "cost_usd": meta.get("cost_usd"),
        }

    res = evaluate_logo_judgement(raw, asset_kind=asset_kind)
    out = {
        **res,
        "sha256": sha,
        "provider": meta.get("provider") or "",
        "model": meta.get("model") or "",
        "cost_usd": meta.get("cost_usd"),
        "judged_at": iso(_now_utc(now)),
    }
    if out["verdict"] in ("approved", "refused"):
        db.kv_set(conn, _review_key(sha, asset_kind), json.dumps(out))
    return out


def _inspect_image(
    raw_bytes: bytes,
    name: str,
    source_url: str,
    source_tier: int,
    *,
    in_logo_folder: bool = False,
    from_logo_link: bool = False,
    share_key: str = "",
    folder_path: tuple[str, ...] = (),
    notes: list[str],
    raster_only: bool = False,
) -> _Candidate | None:
    ext = Path(name).suffix.lower()
    is_svg = ext == ".svg" or raw_bytes.lstrip()[:200].lower().startswith((b"<svg", b"<?xml")) and b"<svg" in raw_bytes[:2048].lower()
    was_svg = False
    img_bytes = raw_bytes
    if is_svg:
        if raster_only:
            return None
        converted = _convert_svg_to_png(raw_bytes)
        if converted is None:
            notes.append(f"svg logo skipped ({name}: no svg converter available)")
            return None
        img_bytes = converted
        was_svg = True

    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            pil_fmt = str(im.format or "").upper()
            w, h = im.size
            if w < MIN_LOGO_PX or h < MIN_LOGO_PX or w > MAX_LOGO_PX or h > MAX_LOGO_PX:
                return None
            if raster_only and (pil_fmt not in ("PNG", "WEBP", "JPEG") or getattr(im, "n_frames", 1) != 1):
                return None
            im.load()
            has_alpha = False
            is_preplaced = False
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                alpha = rgba.getchannel("A")
                extrema = alpha.getextrema()
                if extrema and extrema[0] < 250 and extrema[1] > 10:
                    has_alpha = True
                # Detect Clipster 1080x1920 pre-placed full-frame transparent template
                if has_alpha and _PREPLACED_NAME_RE.search(name) and abs((w / h) - (9 / 16)) <= 0.03:
                    bbox = rgba.getbbox()
                    if bbox is not None:
                        bw = bbox[2] - bbox[0]
                        bh = bbox[3] - bbox[1]
                        if (bw * bh) < 0.45 * (w * h):
                            is_preplaced = True
    except Exception:
        return None

    if was_svg:
        fmt = "png"
        format_tier = 5
    elif pil_fmt == "PNG":
        fmt = "png"
        format_tier = 6 if has_alpha else 4
    elif pil_fmt == "WEBP":
        fmt = "webp"
        format_tier = 3 if has_alpha else 2
    elif pil_fmt in ("JPEG", "JPG"):
        fmt = "jpg"
        format_tier = 1
    else:
        return None

    has_logo_name = bool(_LOGO_NAME_RE.search(name))
    if not has_logo_name and source_tier < 3 and _NON_LOGO_NAME_RE.search(name):
        return None

    if has_logo_name:
        name_tier = 2
    elif in_logo_folder or from_logo_link:
        name_tier = 1
    else:
        name_tier = 0

    sha = hashlib.sha256(img_bytes).hexdigest()
    return _Candidate(
        name=name,
        source_url=source_url,
        source_tier=source_tier,
        name_tier=name_tier,
        format_tier=format_tier,
        fmt=fmt,
        has_alpha=has_alpha,
        width=int(w),
        height=int(h),
        is_preplaced=is_preplaced,
        sha256=sha,
        data=img_bytes,
        share_key=share_key,
        folder_path=folder_path,
    )


def _download_bytes_capped(client: Any, url: str, max_bytes: int = MAX_LOGO_BYTES) -> tuple[bytes, str, str]:
    """Stream `url` into memory up to `max_bytes`; returns `(bytes, filename_hint, content_type)`."""
    with client.stream("GET", url) as r:
        r.raise_for_status()
        cl = fetch._content_length(r)
        if cl > max_bytes:
            raise RuntimeError(f"logo file exceeds size cap ({cl} > {max_bytes} bytes)")
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        cd = fetch._content_disposition_name(r.headers.get("content-disposition"))
        fname = cd or unquote(urlparse(str(r.url)).path.rstrip("/").split("/")[-1]) or ""
        buf = bytearray()
        for chunk in r.iter_bytes(1 << 16):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise RuntimeError(f"logo file exceeds size cap ({len(buf)} > {max_bytes} bytes)")
        return bytes(buf), fname, ctype


def _folder_source_tier(folder_path: tuple[str, ...], link_is_logo: bool, name: str) -> tuple[int, bool] | None:
    """Return `(source_tier, in_logo_folder)` or None if this folder/file should be ignored."""
    in_logo_folder = any(_LOGO_FOLDER_RE.search(seg) for seg in folder_path)
    if link_is_logo or in_logo_folder:
        return 3, in_logo_folder
    if not folder_path:
        return 2, False
    if any(_BRAND_FOLDER_RE.search(seg) for seg in folder_path):
        return 2, False
    if _LOGO_NAME_RE.search(name):
        return 1, False
    return None


def _collect_from_frameio(url: str, is_logo_link: bool, client: Any, out: list[_Candidate], notes: list[str], seen_names: list[str] | None = None) -> None:
    try:
        info = fetch.list_frameio_share(url, require_downloads=False, client=client)
    except Exception as exc:
        notes.append(str(exc))
        return
    if not info.get("downloading_enabled", True):
        notes.append(f"frame.io share {info.get('share_id') or url} has downloads switched off")
        return
    if seen_names is not None:
        if info.get("title"):
            seen_names.append(str(info["title"]))
        for _e in info.get("entries") or []:
            if _e.name:
                seen_names.append(str(_e.name))
            for _fp in (_e.folder_path or ()):
                if _fp:
                    seen_names.append(str(_fp))
    for entry in info.get("entries") or []:
        if len(out) >= MAX_LOGO_CANDIDATES:
            break
        if entry.kind != "image" or not entry.download_url:
            continue
        if entry.filesize is not None and entry.filesize > MAX_LOGO_BYTES:
            continue
        tier_info = _folder_source_tier(entry.folder_path, is_logo_link, entry.name)
        if tier_info is None:
            continue
        stier, in_logo_folder = tier_info
        try:
            raw, _fname, _ct = _download_bytes_capped(client, entry.download_url, MAX_LOGO_BYTES)
        except Exception as exc:
            notes.append(f"frame.io image download failed ({entry.name}): {exc}")
            continue
        cand = _inspect_image(
            raw,
            entry.name,
            fetch._no_query(url),
            stier,
            in_logo_folder=in_logo_folder,
            from_logo_link=is_logo_link,
            share_key=f"frameio:{info.get('share_id') or fetch._no_query(url)}",
            folder_path=entry.folder_path,
            notes=notes,
            raster_only=getattr(client, "clipster_raster_only", False),
        )
        if cand is not None:
            out.append(cand)


def _collect_from_gdrive(url: str, is_logo_link: bool, client: Any, out: list[_Candidate], notes: list[str], seen_names: list[str] | None = None) -> None:
    fid = fetch.gdrive_folder_id(url)
    if fid:
        queue: deque[tuple[str, tuple[str, ...], int]] = deque([(fid, (), 0)])
        visited: set[str] = {fid}
        listed = 0
        while queue and listed < fetch.GDRIVE_MAX_FOLDERS and len(out) < MAX_LOGO_CANDIDATES:
            cur_id, fpath, depth = queue.popleft()
            try:
                entries = fetch._list_gdrive_folder(cur_id, top=(depth == 0))
            except Exception as exc:
                notes.append(f"google drive folder listing failed: {exc}")
                continue
            listed += 1
            for e in entries:
                if len(out) >= MAX_LOGO_CANDIDATES:
                    break
                ekind = e.get("kind")
                ename = str(e.get("name") or "")
                if seen_names is not None and ename:
                    seen_names.append(ename)
                eid = str(e.get("id") or "")
                if ekind == "folder":
                    if eid and eid not in visited and depth < fetch.GDRIVE_MAX_DEPTH:
                        visited.add(eid)
                        # Prioritize logo/brand subfolders when exploring Drive folders
                        if is_logo_link or _LOGO_FOLDER_RE.search(ename) or _BRAND_FOLDER_RE.search(ename) or depth == 0:
                            queue.append((eid, fpath + (ename,), depth + 1))
                    continue
                if ekind != "file" or not eid:
                    continue
                if Path(ename).suffix.lower() not in _IMAGE_EXTS:
                    continue
                tier_info = _folder_source_tier(fpath, is_logo_link, ename)
                if tier_info is None:
                    continue
                stier, in_logo_folder = tier_info
                dl_url = f"https://drive.usercontent.google.com/download?id={eid}&export=download&confirm=t"
                try:
                    raw, _fname, ctype = _download_bytes_capped(client, dl_url, MAX_LOGO_BYTES)
                except Exception as exc:
                    notes.append(f"google drive image download failed ({ename}): {exc}")
                    continue
                if "text/html" in ctype:
                    continue
                cand = _inspect_image(
                    raw,
                    ename,
                    dl_url,
                    stier,
                    in_logo_folder=in_logo_folder,
                    from_logo_link=is_logo_link,
                    share_key=f"gdrive_folder:{fid}",
                    folder_path=fpath,
                    notes=notes,
                    raster_only=getattr(client, "clipster_raster_only", False),
                )
                if cand is not None:
                    out.append(cand)
        return

    file_id = fetch.gdrive_file_id(url)
    if file_id and is_logo_link:
        dl_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
        try:
            raw, fname, ctype = _download_bytes_capped(client, dl_url, MAX_LOGO_BYTES)
        except Exception as exc:
            notes.append(f"google drive file download failed: {exc}")
            return
        if "text/html" in ctype:
            notes.append("google drive logo link returned an HTML page instead of an image")
            return
        cand = _inspect_image(
            raw,
            fname or f"gdrive_{file_id}.png",
            dl_url,
            3,
            from_logo_link=True,
            share_key=f"gdrive_file:{file_id}",
            folder_path=(),
            notes=notes,
            raster_only=getattr(client, "clipster_raster_only", False),
        )
        if cand is not None:
            out.append(cand)


def _collect_from_dropbox(url: str, is_logo_link: bool, client: Any, out: list[_Candidate], notes: list[str], seen_names: list[str] | None = None) -> None:
    dl_url = fetch.dropbox_download_url(url)
    if fetch.is_dropbox_folder(url):
        try:
            raw, _fname, ctype = _download_bytes_capped(client, dl_url, MAX_LOGO_ZIP_BYTES)
        except Exception as exc:
            notes.append(f"dropbox folder download failed: {exc}")
            return
        if "text/html" in ctype:
            notes.append("dropbox logo folder returned an HTML page")
            return
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                for info in zf.infolist():
                    if len(out) >= MAX_LOGO_CANDIDATES:
                        break
                    if info.is_dir() or info.file_size <= 0 or info.file_size > MAX_LOGO_BYTES:
                        continue
                    parts = [p for p in Path(info.filename).parts if p not in ("", ".", "/")]
                    if not parts or any(p.startswith("__MACOSX") or p.startswith("._") for p in parts):
                        continue
                    ename = parts[-1]
                    if seen_names is not None:
                        seen_names.extend(parts)
                    if Path(ename).suffix.lower() not in _IMAGE_EXTS:
                        continue
                    fpath = tuple(parts[:-1])
                    tier_info = _folder_source_tier(fpath, is_logo_link, ename)
                    if tier_info is None:
                        continue
                    stier, in_logo_folder = tier_info
                    data = zf.read(info)
                    cand = _inspect_image(
                        data,
                        ename,
                        url,
                        stier,
                        in_logo_folder=in_logo_folder,
                        from_logo_link=is_logo_link,
                        share_key=f"dropbox:{fetch._no_query(url)}",
                        folder_path=fpath,
                        notes=notes,
                        raster_only=getattr(client, "clipster_raster_only", False),
                    )
                    if cand is not None:
                        out.append(cand)
        except zipfile.BadZipFile:
            notes.append("dropbox folder link did not return a valid zip archive")
        return

    if is_logo_link or Path(urlparse(url).path).suffix.lower() in _IMAGE_EXTS:
        try:
            raw, fname, ctype = _download_bytes_capped(client, dl_url, MAX_LOGO_BYTES)
        except Exception as exc:
            notes.append(f"dropbox file download failed: {exc}")
            return
        if "text/html" in ctype:
            return
        cand = _inspect_image(
            raw,
            fname or Path(urlparse(url).path).name or "dropbox_logo.png",
            dl_url,
            3 if is_logo_link else 2,
            from_logo_link=is_logo_link,
            share_key=f"dropbox:{fetch._no_query(url)}",
            folder_path=(),
            notes=notes,
            raster_only=getattr(client, "clipster_raster_only", False),
        )
        if cand is not None:
            out.append(cand)


def _collect_from_direct(url: str, is_logo_link: bool, client: Any, out: list[_Candidate], notes: list[str]) -> None:
    ext = Path(urlparse(url).path).suffix.lower()
    if ext not in _IMAGE_EXTS and not is_logo_link:
        return
    try:
        raw, fname, ctype = _download_bytes_capped(client, url, MAX_LOGO_BYTES)
    except Exception as exc:
        if is_logo_link:
            notes.append(f"direct logo download failed: {exc}")
        return
    if ext not in _IMAGE_EXTS and not ctype.startswith("image/"):
        return
    name = fname or Path(urlparse(url).path).name or "logo.png"
    parsed_u = urlparse(url)
    cand = _inspect_image(
        raw,
        name,
        url,
        3 if is_logo_link else 2,
        from_logo_link=is_logo_link,
        share_key=f"direct:{parsed_u.netloc.lower()}/{Path(parsed_u.path).parent.as_posix()}",
        folder_path=(),
        notes=notes,
        raster_only=getattr(client, "clipster_raster_only", False),
    )
    if cand is not None:
        out.append(cand)


def _logos_dir(cfg: Any) -> Path:
    if hasattr(cfg, "logos_dir"):
        d = Path(cfg.logos_dir)
    else:
        d = Path(cfg.home) / "logos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def find_and_store_logo(
    conn: sqlite3.Connection,
    cfg: Any,
    campaign: Any,
    *,
    extra_text: str = "",
    now: datetime | None = None,
    judge_fn: Callable[[bytes, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Find the campaign's logo from brief links and footage shares, read and judge candidate images
    via a vision model (cached by sha256), store one approved logo under `<home>/logos/`, and record
    the result (found, refused, unjudged, or not_found with reason) in SQLite kv."""
    ts = iso(_now_utc(now))
    cid = str(getattr(campaign, "id", "") or "")
    text = f"{getattr(campaign, 'brief_text', '') or ''}\n{extra_text or ''}"

    structured = clipsterbrief.applies(campaign) and bool(clipsterbrief.data(campaign))
    visual = clipsterbrief.visual(campaign, extra_text) if structured else None
    kind = visual["item"] if visual else "logo"
    binding = {"brief_revision": clipsterbrief.revision(campaign, extra_text), "asset_kind": kind} if structured else {}
    if structured and not visual:
        return {"status": "not_found", "reason": "No supported visual instruction was found."}

    sources: list[tuple[str, bool]] = list(extract_logo_links(text))
    if visual and visual["links"]:
        sources = [(u, True) for u in visual["links"]]
    elif kind == "logo":
        seen_urls = {u for u, _ in sources}
        for u in (getattr(campaign, "source_footage_urls", None) or []):
            cu = _clean_url(str(u or ""))
            if cu.startswith(("http://", "https://")) and cu not in seen_urls:
                seen_urls.add(cu)
                sources.append((cu, False))

    candidates: list[_Candidate] = []
    notes: list[str] = []
    seen_names: list[str] = []
    factory = rulelinks.public_client if structured else fetch.HTTP_CLIENT_FACTORY
    with factory() as client:
        if structured:
            client.clipster_raster_only = True
        for url, is_logo_link in sources:
            if len(candidates) >= MAX_LOGO_CANDIDATES:
                break
            if kind != "logo":
                # The brief must designate this exact raster file. Do not guess from a folder or convert a file.
                try:
                    raw, name, mime = _download_bytes_capped(client, url)
                    if mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                        candidate = _inspect_image(raw, name, url, 3, from_logo_link=True,
                                                   share_key=url, folder_path=(), notes=notes, raster_only=True)
                        if candidate and candidate.fmt == "png" and candidate.has_alpha:
                            candidates.append(candidate)
                except Exception as exc:
                    notes.append(f"Could not read the linked {kind}: {exc}")
            elif fetch.is_frameio(url):
                seen_names.append(url)
                _collect_from_frameio(url, is_logo_link, client, candidates, notes, seen_names)
            elif fetch.is_google(url):
                seen_names.append(url)
                _collect_from_gdrive(url, is_logo_link, client, candidates, notes, seen_names)
            elif fetch.is_dropbox(url):
                seen_names.append(url)
                _collect_from_dropbox(url, is_logo_link, client, candidates, notes, seen_names)
            else:
                seen_names.append(url)
                if structured and Path(urlparse(url).path).suffix.lower() == ".svg":
                    notes.append("SVG conversion is unsupported for Clipster assets.")
                    continue
                _collect_from_direct(url, is_logo_link, client, candidates, notes)

    for c in candidates:
        seen_names.append(c.name)
        seen_names.extend(c.folder_path)
    joinpolicy.record_asset_names(conn, cid, seen_names)

    for raw_name in seen_names:
        ghit = joinpolicy.gambling_hit(raw_name, skip_negated=False)
        if ghit:
            rec = {
                **binding,
                "status": "refused",
                "campaign_blocking": True,
                "reason": f"gambling or betting in asset name ({ghit})",
                "refused_name": raw_name,
                "checked_at": ts,
            }
            db.kv_set(conn, _kv_key(cid), json.dumps(rec))
            return rec

    # Deduplicate byte-identical images by sha256, keeping highest rank
    by_sha: dict[str, _Candidate] = {}
    for c in candidates:
        prev = by_sha.get(c.sha256)
        if prev is None or c.rank > prev.rank:
            by_sha[c.sha256] = c
    unique = list(by_sha.values())

    if not unique:
        reason = notes[0] if notes else "no logo image found in brief links or footage share"
        rec = {
            **binding,
            "status": "not_found",
            "reason": reason,
            "checked_at": ts,
        }
        db.kv_set(conn, _kv_key(cid), json.dumps(rec))
        return rec

    ranks_desc = sorted({c.rank for c in unique}, reverse=True)
    winner: _Candidate | None = None
    winner_rev: dict[str, Any] | None = None
    non_logo_reason = ""

    for rnk in ranks_desc:
        tier = sorted((c for c in unique if c.rank == rnk), key=lambda c: c.name.lower())
        judged: list[tuple[_Candidate, dict[str, Any]]] = [
            (c, judge_logo_image(conn, cfg, c.data, c.sha256, name=c.name, asset_kind=kind, judge_fn=judge_fn, now=now))
            for c in tier
        ]
        for c, rev in judged:
            if rev.get("verdict") == "refused" and rev.get("campaign_blocking"):
                rec = {
                    **binding,
                    "status": "refused",
                    "campaign_blocking": True,
                    "reason": str(rev.get("reason") or "logo refused"),
                    "refused_sha256": c.sha256,
                    "refused_name": c.name,
                    "source_url": c.source_url,
                    "visible_text": rev.get("visible_text") or "",
                    "what_it_shows": rev.get("what_it_shows") or "",
                    "checked_at": ts,
                }
                db.kv_set(conn, _kv_key(cid), json.dumps(rec))
                return rec
        for c, rev in judged:
            if rev.get("verdict") == "unjudged":
                rec = {
                    **binding,
                    "status": "unjudged",
                    "campaign_blocking": False,
                    "reason": str(rev.get("reason") or "logo could not be judged"),
                    "checked_at": ts,
                }
                db.kv_set(conn, _kv_key(cid), json.dumps(rec))
                return rec

        passing = [(c, rev) for c, rev in judged if rev.get("verdict") == "approved"]
        if not passing:
            if not non_logo_reason and judged:
                non_logo_reason = str(judged[0][1].get("reason") or "the image is not a logo or sponsor mark")
            continue

        if len(passing) == 1:
            winner, winner_rev = passing[0]
            break

        share_keys = {c.share_key for c, _ in passing if c.share_key}
        same_share = len(share_keys) == 1 and all(bool(c.share_key) for c, _ in passing)
        norm_brands = [_normalize_brand(str(rev.get("brand_name") or "")) for _, rev in passing]
        same_brand = all(bool(b) for b in norm_brands) and len(set(norm_brands)) == 1
        if same_share and same_brand:
            winner, winner_rev = max(
                passing,
                key=lambda pair: (pair[0].width / pair[0].height, pair[0].width, -len(pair[0].name)),
            )
            break

        names = ", ".join(c.name for c, _ in passing[:5])
        rec = {
            **binding,
            "status": "not_found",
            "reason": f"ambiguous: {len(passing)} different logos fit equally well ({names})",
            "checked_at": ts,
        }
        db.kv_set(conn, _kv_key(cid), json.dumps(rec))
        return rec

    if winner is None or winner_rev is None:
        rec = {
            **binding,
            "status": "not_found",
            "reason": non_logo_reason or "no usable logo image found",
            "checked_at": ts,
        }
        db.kv_set(conn, _kv_key(cid), json.dumps(rec))
        return rec

    ldir = _logos_dir(cfg)
    ext = ".jpg" if winner.fmt == "jpg" else f".{winner.fmt}"
    version = "-" + winner.sha256[:16] if structured else ""
    dest = ldir / f"{_safe_campaign_slug(cid)}{version}{ext}"
    tmp = ldir / f"{dest.name}.part"
    try:
        tmp.write_bytes(winner.data)
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    rec = {
        **binding,
        "status": "found",
        "path": str(dest),
        "sha256": winner.sha256,
        "source_url": winner.source_url,
        "name": winner.name,
        "format": winner.fmt,
        "has_alpha": winner.has_alpha,
        "width": winner.width,
        "height": winner.height,
        "is_preplaced": winner.is_preplaced,
        "brand_name": winner_rev.get("brand_name") or "",
        "visible_text": winner_rev.get("visible_text") or "",
        "what_it_shows": winner_rev.get("what_it_shows") or "",
        "reason": "",
        "checked_at": ts,
    }
    db.kv_set(conn, _kv_key(cid), json.dumps(rec))
    return rec


def refresh(
    conn: sqlite3.Connection,
    cfg: Any,
    campaign: Any,
    *,
    extra_text: str = "",
    now: datetime | None = None,
    judge_fn: Callable[[bytes, str], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Check for a campaign logo at most once per CHECK_TTL (24h, or UNJUDGED_RETRY_TTL when unjudged)."""
    if not due(conn, campaign, now=now, extra_text=extra_text):
        return logo_status(conn, str(getattr(campaign, "id", "") or ""))
    return find_and_store_logo(conn, cfg, campaign, extra_text=extra_text, now=now, judge_fn=judge_fn)


def _probe_video(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,width,height,r_frame_rate,avg_frame_rate,duration:format=duration",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {res.stderr.strip()[:300]}")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        raise RuntimeError(f"no video stream in {path}")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    w = int(vstream["width"])
    h = int(vstream["height"])
    fps_str = str(vstream.get("avg_frame_rate") or vstream.get("r_frame_rate") or "0/1")
    if fps_str in ("0/0", "0/1", ""):
        fps_str = str(vstream.get("r_frame_rate") or "0/1")
    try:
        fps = float(Fraction(fps_str)) if "/" in fps_str else float(fps_str)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    dur_raw = (data.get("format") or {}).get("duration") or vstream.get("duration") or 0.0
    try:
        dur = float(dur_raw)
    except (TypeError, ValueError):
        dur = 0.0
    return {"width": w, "height": h, "fps": fps, "duration_s": dur, "has_audio": has_audio}


def _detect_headline_box_band(video_path: Path, frame_w: int, frame_h: int, duration_s: float) -> tuple[int, int] | None:
    """Measure a solid bright headline card box in an early frame (y in 10%..45% H), or None."""
    t_probe = min(1.0, max(0.0, duration_s * 0.25)) if duration_s > 0 else 0.0
    try:
        with tempfile.TemporaryDirectory(prefix="autoclip_hbox_") as td:
            fp = Path(td) / "f.png"
            res = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{t_probe:.2f}", "-i", str(video_path), "-frames:v", "1", str(fp),
                ],
                capture_output=True,
                timeout=15,
            )
            if res.returncode != 0 or not fp.is_file():
                return None
            with Image.open(fp) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                y0, y1 = int(h * 0.10), int(h * 0.45)
                x0, x1 = w // 4, (3 * w) // 4
                step_x = max(1, (x1 - x0) // 40)
                bright_rows: list[int] = []
                for y in range(y0, y1):
                    hi = 0
                    tot = 0
                    for x in range(x0, x1, step_x):
                        r, g, b = rgb.getpixel((x, y))
                        tot += 1
                        if r > 220 and g > 220 and b > 220:
                            hi += 1
                    if tot and hi >= 0.65 * tot:
                        bright_rows.append(y)
                if len(bright_rows) >= int(h * 0.03):
                    runs: list[tuple[int, int]] = []
                    rs = re_end = bright_rows[0]
                    for y in bright_rows[1:]:
                        if y <= re_end + 12:
                            re_end = y
                        else:
                            runs.append((rs, re_end))
                            rs = re_end = y
                    runs.append((rs, re_end))
                    top_y, bot_y = max(runs, key=lambda ab: ab[1] - ab[0])
                    if (bot_y - top_y) >= int(h * 0.035):
                        return (int(round(top_y * frame_h / h)), int(round(bot_y * frame_h / h)))
    except Exception:
        pass
    return None


def draw_logo(
    video_path: Path | str,
    logo_path: Path | str,
    *,
    brief_text: str = "",
    output_path: Path | str | None = None,
    logo_sha256: str = "",
    is_preplaced: bool | None = None,
    clip_meta: dict[str, Any] | None = None,
    placement_override: str | None = None,
) -> dict[str, Any]:
    """Composite `logo_path` onto `video_path` across the full clip using ffmpeg.

    Keeps aspect ratio, places inside the platform safe area (honouring simple
    placement cues in `brief_text`), copies audio bit-for-bit, re-encodes video
    near-losslessly (`libx264 -crf 16`), and verifies identical dimensions, frame
    rate, and duration before replacing the target file atomically.
    """
    src = Path(video_path)
    lg = Path(logo_path)
    if not src.is_file():
        raise FileNotFoundError(f"video file not found: {src}")
    if not lg.is_file():
        raise FileNotFoundError(f"logo file not found: {lg}")

    actual_logo_sha = fetch.sha256_file(lg).lower()
    if logo_sha256 and actual_logo_sha != logo_sha256.strip().lower():
        raise RuntimeError(f"stored logo sha256 mismatch for {lg}")

    src_info = _probe_video(src)
    with Image.open(lg) as im:
        im.load()
        logo_w, logo_h = im.size
        logo_has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        auto_preplaced = False
        if is_preplaced is None and _PREPLACED_NAME_RE.search(lg.name):
            if logo_has_alpha:
                rgba = im.convert("RGBA")
                bbox = rgba.getbbox()
                if bbox is not None and abs((logo_w / logo_h) - (src_info["width"] / src_info["height"])) <= 0.03:
                    bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
                    if (bw * bh) < 0.45 * (logo_w * logo_h):
                        auto_preplaced = True

    explicit_hbox = isinstance(clip_meta, dict) and (
        any(clip_meta.get(k) is not None for k in ("headline_box", "hook_box", "card_box", "headline_bottom_y"))
        or clip_meta.get("has_headline") is False
        or clip_meta.get("headline_lines") == 0
    )
    detected_hb = None
    if not explicit_hbox:
        detected_hb = _detect_headline_box_band(src, src_info["width"], src_info["height"], float(src_info.get("duration_s") or 0.0))
    resolved_hb = detected_hb

    use_preplaced = bool(is_preplaced) if is_preplaced is not None else auto_preplaced
    placement = placement_override or parse_placement(brief_text)
    below_clip = placement == "below_clip"
    geom = compute_overlay_geometry(
        src_info["width"],
        src_info["height"],
        logo_w,
        logo_h,
        "bottom" if below_clip else placement,
        is_preplaced=use_preplaced and not below_clip,
        clip_meta={"has_headline": False, "caption_lines": 0} if below_clip else clip_meta,
        headline_band=None if below_clip else resolved_hb,
    )
    base = "[0:v]"
    layout = ""
    if below_clip:
        # Place the full original frame above the logo on the same vertical canvas.
        panel_height = (geom["y"] - int(src_info["height"] * MIN_GAP_RATIO)) // 2 * 2
        width, height = src_info["width"], src_info["height"]
        if panel_height < height // 2:
            raise RuntimeError("No safe room below the clip for the campaign logo.")
        layout = (f"[0:v]scale=-2:{panel_height},setsar=1,"
                  f"pad={width}:{height}:(ow-iw)/2:0:color=black[panel];")
        base = "[panel]"
        geom["placement"] = "below_clip"

    if placement_override not in (None, "default") and geom["placement"] != placement_override:
        raise RuntimeError(f"cannot place campaign image at {placement_override}")

    target = Path(output_path) if output_path is not None else src
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.stem}.logo.tmp{target.suffix or '.mp4'}")

    if logo_has_alpha and geom["placement"] != "preplaced":
        shadow_pad = 12
        sx = max(0, int(geom["x"]) - shadow_pad)
        sy = max(0, int(geom["y"]) - shadow_pad + 3)
        filt = (
            f"[1:v]scale={geom['width']}:{geom['height']}:flags=lanczos,format=rgba,split=2[fg][sh0];"
            f"[sh0]pad=iw+{2 * shadow_pad}:ih+{2 * shadow_pad}:{shadow_pad}:{shadow_pad}:color=0x00000000,"
            f"colorchannelmixer=rr=0:gg=0:bb=0:aa=0.65,boxblur=6:1[sh];"
            f"{base}[sh]overlay=x={sx}:y={sy}:format=auto:eof_action=repeat[bg];"
            f"[bg][fg]overlay=x={geom['x']}:y={geom['y']}:format=auto:eof_action=repeat[v]"
        )
    else:
        filt = (
            f"[1:v]scale={geom['width']}:{geom['height']}:flags=lanczos,format=rgba[lg];"
            f"{base}[lg]overlay=x={geom['x']}:y={geom['y']}:format=auto:eof_action=repeat[v]"
        )
    filt = layout + filt
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src),
        "-i",
        str(lg),
        "-filter_complex",
        filt,
        "-map",
        "[v]",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-crf",
        str(FFMPEG_CRF),
        "-preset",
        FFMPEG_PRESET,
        "-pix_fmt",
        "yuv420p",
        "-fps_mode",
        "passthrough",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(tmp),
    ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg logo overlay failed: {res.stderr.strip()[:400]}")
        out_info = _probe_video(tmp)
        if out_info["width"] != src_info["width"] or out_info["height"] != src_info["height"]:
            raise RuntimeError(
                f"rendered video dimensions changed: {out_info['width']}x{out_info['height']} != "
                f"{src_info['width']}x{src_info['height']}"
            )
        if src_info["duration_s"] > 0 and abs(out_info["duration_s"] - src_info["duration_s"]) > DURATION_TOLERANCE_S:
            raise RuntimeError(
                f"rendered video duration drifted: {out_info['duration_s']:.3f}s vs {src_info['duration_s']:.3f}s"
            )
        if src_info["fps"] > 0 and out_info["fps"] > 0:
            if abs(out_info["fps"] - src_info["fps"]) / src_info["fps"] > FPS_TOLERANCE_RATIO:
                raise RuntimeError(
                    f"rendered video frame rate drifted: {out_info['fps']:.3f} vs {src_info['fps']:.3f}"
                )
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    clip_sha = fetch.sha256_file(target).lower()
    return {
        "drawn": True,
        "path": str(lg),
        "sha256": actual_logo_sha,
        "placement": str(geom["placement"]),
        "x": int(geom["x"]),
        "y": int(geom["y"]),
        "width": int(geom["width"]),
        "height": int(geom["height"]),
        "frame_width": int(src_info["width"]),
        "frame_height": int(src_info["height"]),
        "clip_sha256": clip_sha,
    }
