"""Real browser readers for autonomous Content Rewards appeals.

Provides the production readers used by `autoclip.appeal.run_stage`, `gather_evidence`, and
`follow_outcomes` when tests do not inject custom callables:

  1. YouTube Studio single-clip reader (`read_youtube_clip_studio`):
     Opens the account's own Chrome profile via `post.browser.browser_locks` + `open_profile`,
     verifies the expected YouTube channel first (matching `post/youtube.py`), reads Overview,
     Reach, Engagement, and Audience for the period "Since published", and takes non-blank
     screenshots. Never opens a public watch/shorts page.
  2. Multi-clip YouTube Studio reader + PDF builder (`read_all_campaign_clips_studio`,
     `read_youtube_appeal_bundle`, `build_rich_studio_pdf`):
     Walks every published clip of ours on that campaign and account at a human pace and builds
     one PDF (<= 10 MB) with title, link, date, pictures, and measured numbers per clip. Lower
     JPEG quality/resolution is used when needed; a clip is never omitted silently (if reading
     fails, the PDF explicitly states why).
  3. Uncut Studio MP4 recorder (`_StudioScreencast`, `record_studio_walkthrough`):
     Captures one continuous uncut CDP screencast across the Studio pages, encodes to H.264 MP4
     (< 45 MB, no audio), and verifies blank-frame ratio using pixel analysis.
  4. Instagram Professional Dashboard reader (`read_instagram_insights`):
     Reads likes, comments, views, and Professional Dashboard metrics from the account's own
     profile without opening public reel watch pages; missing metrics stay missing (never guessed).
  5. Content Rewards Support outcome reader (`read_cr_support_outcome`):
     Reads the Content Rewards Support page (`Inbox` / `Waiting` / `Done`) and returns
     `won`, `lost`, or `pending` with the decision text.

Safety and non-blocking rules:
  - Waits only briefly for browser/profile locks (`BRIEF_LOCK_WAIT_S = 10s`), so appeal reading
    never blocks posting.
  - Never starts a browser read for an account within `PRE_POST_GUARD_MINUTES = 15` minutes
    before a planned post of that account.
  - Any security check, login wall, wrong channel, or read failure stops immediately and raises
    `AppealReadError` so `appeal.py` leaves state `pending_evidence` with a counted retry
    (3 tries, then `needs_review` with the reason).
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Config, iso, log_event
from .post import browser as B
from .post import pacing
from .post import youtube as yt

STAGE = "appeal"

BRIEF_LOCK_WAIT_S = 10.0
PRE_POST_GUARD_MINUTES = 15
PDF_MAX_BYTES = 10 * 1024 * 1024
RECORDING_TARGET_BYTES = 45 * 1024 * 1024
SCREENSHOT_RETRIES = 4
BLANK_STD_THRESHOLD = 6.0
BLANK_DOMINANT_FRAC = 0.96
MAX_RECORDING_BLANK_PCT = 25.0

CR_SUPPORT_URL = "https://contentrewards.com/c/support"
IG_HOME_URL = "https://www.instagram.com/"
IG_PRO_DASHBOARD_URL = "https://www.instagram.com/professional_dashboard/"

YT_ANALYTICS_TABS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("overview", "tab-overview", "Overview", ("views", "watch time", "how viewers found")),
    ("reach", "tab-reach_viewers", "Reach", ("how viewers found", "unique viewers", "shorts feed")),
    ("engagement", "tab-interest_viewers", "Engagement", ("engaged views", "average view duration", "stayed to watch", "likes")),
    ("audience", "tab-build_audience", "Audience", ("unique viewers", "top geographies", "device type", "watch behavior")),
)


class AppealReadError(RuntimeError):
    """A reader failed, hit a security check, or landed on the wrong channel (counts toward 3-try limit)."""

    def __init__(self, kind: str, detail: str = "") -> None:
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}" if detail else kind)


class AppealReadDeferred(RuntimeError):
    """A non-failure deferral (planned post within 15 min, or profile lock briefly busy)."""

    def __init__(self, kind: str, detail: str = "") -> None:
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}" if detail else kind)


class _BriefLockCfg:
    """Thin proxy around Config that caps `profile_lock_timeout_s` so reads never stall posting."""

    def __init__(self, cfg: Config, timeout_s: float = BRIEF_LOCK_WAIT_S) -> None:
        self._cfg = cfg
        self.profile_lock_timeout_s = float(timeout_s)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cfg, name)


def _aware_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_yt_video_id(post_id: Any, post_url: str | None) -> str:
    url = str(post_url or "").strip()
    for pat in (
        r"youtube\.com/shorts/([A-Za-z0-9_-]{8,20})",
        r"youtube\.com/watch\?[^#]*v=([A-Za-z0-9_-]{8,20})",
        r"youtu\.be/([A-Za-z0-9_-]{8,20})",
        r"studio\.youtube\.com/video/([A-Za-z0-9_-]{8,20})",
    ):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    pid = str(post_id or "").strip()
    # Never treat a numeric local SQLite posts.id (e.g. "164") as a YouTube video id
    if pid and not pid.isdigit() and re.fullmatch(r"[A-Za-z0-9_-]{8,20}", pid):
        return pid
    return ""


def _yt_analytics_url(video_id: str, tab_slug: str) -> str:
    return f"{yt.STUDIO_URL}/video/{video_id}/analytics/{tab_slug}/period-since_publish"


def _find_account(cfg: Config, account_id: str) -> Any | None:
    for a in cfg.accounts or ():
        if str(getattr(a, "id", "")) == str(account_id):
            return a
    return None


# ---- Pre-post guard (never run within 15 minutes before a planned post of that account) -------------

def post_due_within(
    conn: Any,
    cfg: Config,
    account_id: str,
    now: datetime | None = None,
    *,
    minutes: float = PRE_POST_GUARD_MINUTES,
) -> tuple[bool, datetime | None, str]:
    """Return `(is_due_soon, next_slot_utc, reason)` for `account_id`.

    Checks `pacing.explain_next_slot` (which covers today and upcoming slots). If a slot is
    scheduled at or before `now + minutes`, returns `(True, slot, reason)` so the reader defers.
    """
    now_u = _aware_utc(now)
    if not account_id or _find_account(cfg, account_id) is None:
        return False, None, "account_not_in_cfg"
    try:
        slot, reason = pacing.explain_next_slot(conn, cfg, account_id, now_u)
    except Exception:  # noqa: BLE001
        return False, None, "pacing_unavailable"
    if slot is None:
        return False, None, str(reason or "no_slot")
    low_reason = str(reason or "").lower()
    if any(w in low_reason for w in ("blocked", "inactive", "stopped", "paused", "muted")):
        return False, None, str(reason or "")
    slot_u = _aware_utc(slot)
    if slot_u <= now_u + timedelta(minutes=float(minutes)):
        return True, slot_u, f"planned post at {slot_u.isoformat()} (within {int(minutes)}m)"
    return False, slot_u, "clear"


# ---- Blank image / frame pixel verification ---------------------------------------------------------

def is_blank_image(
    source: Path | str | bytes,
    *,
    std_threshold: float = BLANK_STD_THRESHOLD,
    dominant_frac: float = BLANK_DOMINANT_FRAC,
) -> tuple[bool, dict[str, float]]:
    """Return `(is_blank, stats)` by inspecting pixel variance and dominant colour fraction.

    A screenshot or video frame that is blank white/grey/black or still a nearly uniform
    loading screen has very low grayscale standard deviation OR >= 96% of its pixels inside a
    tiny band around the median luminance.
    """
    from PIL import Image

    if isinstance(source, (bytes, bytearray)):
        if not source:
            return True, {"std": 0.0, "dominant_frac": 1.0}
        img = Image.open(io.BytesIO(source))
    else:
        p = Path(source)
        if not p.is_file() or p.stat().st_size == 0:
            return True, {"std": 0.0, "dominant_frac": 1.0}
        img = Image.open(p)

    with img:
        gray = img.convert("L")
        # Downsample for fast deterministic analysis while preserving UI chrome + charts
        gray.thumbnail((320, 180))
        pixels = list(gray.tobytes())
        if not pixels:
            return True, {"std": 0.0, "dominant_frac": 1.0}
        n = len(pixels)
        mean = sum(pixels) / n
        var = sum((px - mean) ** 2 for px in pixels) / n
        std = var ** 0.5
        # Quantise into 8-level buckets to measure dominant single-colour area
        buckets: dict[int, int] = {}
        for px in pixels:
            b = px // 8
            buckets[b] = buckets.get(b, 0) + 1
        dom = max(buckets.values()) / n
        # Also check the central content region (skipping top/left nav bars that can add variance
        # while the main Studio pane is still blank white/grey)
        w, h = gray.size
        cx0, cy0 = int(w * 0.22), int(h * 0.16)
        cx1, cy1 = int(w * 0.96), int(h * 0.92)
        if cx1 > cx0 + 10 and cy1 > cy0 + 10:
            center_px = list(gray.crop((cx0, cy0, cx1, cy1)).tobytes())
            cn = len(center_px)
            cmean = sum(center_px) / cn
            cstd = (sum((px - cmean) ** 2 for px in center_px) / cn) ** 0.5
            cbuckets: dict[int, int] = {}
            for px in center_px:
                b = px // 8
                cbuckets[b] = cbuckets.get(b, 0) + 1
            cdom = max(cbuckets.values()) / cn
        else:
            cstd, cdom = std, dom

    stats = {
        "std": round(std, 2),
        "dominant_frac": round(dom, 4),
        "center_std": round(cstd, 2),
        "center_dominant_frac": round(cdom, 4),
    }
    blank = (
        std < std_threshold
        or dom >= dominant_frac
        or cstd < std_threshold
        or cdom >= dominant_frac
    )
    return blank, stats


def take_non_blank_screenshot(
    page: Any,
    out_path: Path,
    *,
    retries: int = SCREENSHOT_RETRIES,
    wait_s: float = 1.5,
) -> Path | None:
    """Capture a screenshot to `out_path`, retrying if pixels look blank or still loading.

    Returns `out_path` on a verified non-blank image, or `None` (never leaving a blank file
    behind for upload).
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(max(1, retries)):
        try:
            raw = page.screenshot(type="png")
        except Exception:  # noqa: BLE001
            time.sleep(wait_s)
            continue
        blank, _stats = is_blank_image(raw)
        if not blank:
            out_path.write_bytes(raw)
            return out_path
        time.sleep(wait_s * (1.0 + 0.5 * attempt))
    try:
        if out_path.exists():
            out_path.unlink()
    except OSError:
        pass
    return None


def check_recording_blank_frames(
    mp4_path: Path,
    *,
    ffmpeg_bin: str | None = None,
) -> dict[str, Any]:
    """Sample 1 fps frames from `mp4_path` with ffmpeg and count blank/uniform frames."""
    ff = ffmpeg_bin or shutil.which("ffmpeg")
    out: dict[str, Any] = {
        "size_mb": round(mp4_path.stat().st_size / (1024 * 1024), 2) if mp4_path.is_file() else 0.0,
        "total_1fps_frames": 0,
        "empty_frames": 0,
        "empty_pct": 0.0,
        "empty_seconds": [],
    }
    if not ff or not mp4_path.is_file():
        return out
    with tempfile.TemporaryDirectory(prefix="appeal_chk_") as td:
        pattern = str(Path(td) / "f_%05d.jpg")
        try:
            subprocess.run(
                [ff, "-hide_banner", "-loglevel", "error", "-i", str(mp4_path), "-vf", "fps=1", "-q:v", "4", pattern],
                check=True,
                timeout=120,
            )
        except Exception:  # noqa: BLE001
            return out
        frames = sorted(Path(td).glob("f_*.jpg"))
        out["total_1fps_frames"] = len(frames)
        empties: list[int] = []
        for idx, fp in enumerate(frames):
            blank, _ = is_blank_image(fp)
            if blank:
                empties.append(idx)
        out["empty_frames"] = len(empties)
        out["empty_pct"] = round((len(empties) / len(frames) * 100.0), 2) if frames else 0.0
        out["empty_seconds"] = empties
    return out


# ---- Uncut CDP screencast recorder ------------------------------------------------------------------

class _StudioScreencast:
    """Continuous uncut Chromium tab screencast via CDP `Page.startScreencast` -> H.264 MP4 (< 45 MB)."""

    def __init__(self, ctx: Any, page: Any, work_dir: Path) -> None:
        self._ctx = ctx
        self._page = page
        self._work_dir = Path(work_dir)
        self._frames_dir = self._work_dir / "_screencast_frames"
        self._cdp: Any = None
        self._frames: list[tuple[float, Path]] = []
        self._started_at: float = 0.0
        self._active = False

    def start(self) -> bool:
        if self._active:
            return True
        if not shutil.which("ffmpeg"):
            return False
        self._frames_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._cdp = self._ctx.new_cdp_session(self._page)
            self._cdp.on("Page.screencastFrame", self._on_frame)
            self._started_at = time.monotonic()
            self._active = True
            self._cdp.send(
                "Page.startScreencast",
                {"format": "jpeg", "quality": 76, "everyNthFrame": 1},
            )
            return True
        except Exception:  # noqa: BLE001
            self._active = False
            self._cdp = None
            return False

    def _on_frame(self, params: dict[str, Any]) -> None:
        sid = params.get("sessionId")
        data_b64 = params.get("data")
        now_m = time.monotonic()
        if data_b64 and self._active:
            try:
                raw = base64.b64decode(data_b64)
                idx = len(self._frames) + 1
                fp = self._frames_dir / f"frame_{idx:06d}.jpg"
                fp.write_bytes(raw)
                self._frames.append((now_m, fp))
            except Exception:  # noqa: BLE001
                pass
        if sid is not None and self._cdp is not None:
            try:
                self._cdp.send("Page.screencastFrameAck", {"sessionId": sid})
            except Exception:  # noqa: BLE001
                pass

    def stop_and_encode(self, out_mp4: Path, *, target_bytes: int = RECORDING_TARGET_BYTES) -> tuple[Path | None, dict[str, Any]]:
        end_m = time.monotonic()
        self._active = False
        if self._cdp is not None:
            try:
                self._cdp.send("Page.stopScreencast")
            except Exception:  # noqa: BLE001
                pass
            try:
                self._cdp.detach()
            except Exception:  # noqa: BLE001
                pass
            self._cdp = None

        ff = shutil.which("ffmpeg")
        if not ff or len(self._frames) < 2:
            self._cleanup_frames()
            return None, {"error": "insufficient_frames", "frames": len(self._frames)}

        # Trim only leading pure-blank frames before the first rendered frame so the uncut walkthrough
        # starts on live content without splicing anything in the middle.
        first_valid = 0
        while first_valid < len(self._frames) - 1:
            blank, _ = is_blank_image(self._frames[first_valid][1])
            if not blank:
                break
            first_valid += 1
        kept = self._frames[first_valid:]
        if len(kept) < 2:
            self._cleanup_frames()
            return None, {"error": "all_frames_blank", "frames": len(self._frames)}

        concat_txt = self._frames_dir / "concat.txt"
        lines: list[str] = []
        for idx, (ts, fp) in enumerate(kept):
            next_ts = kept[idx + 1][0] if idx + 1 < len(kept) else max(end_m, ts + 0.5)
            dur = max(0.04, min(15.0, next_ts - ts))
            safe_path = str(fp.resolve()).replace("\\", "/").replace("'", "'\\''")
            lines.append(f"file '{safe_path}'")
            lines.append(f"duration {dur:.4f}")
        last_safe = str(kept[-1][1].resolve()).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{last_safe}'")
        concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

        out_mp4 = Path(out_mp4)
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        # Progressive quality ladder so the uncut video always fits under 45 MB
        presets = [
            (28, "scale=trunc(iw/2)*2:trunc(ih/2)*2"),
            (32, "scale='min(1280,iw)':-2"),
            (36, "scale='min(960,iw)':-2"),
            (40, "scale='min(800,iw)':-2"),
        ]
        encoded_ok = False
        for crf, vf in presets:
            cmd = [
                ff,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-vf",
                vf,
                "-fps_mode",
                "vfr",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
                "-an",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            try:
                subprocess.run(cmd, check=True, timeout=300)
            except Exception:  # noqa: BLE001
                continue
            if out_mp4.is_file() and 0 < out_mp4.stat().st_size <= target_bytes:
                encoded_ok = True
                break

        self._cleanup_frames()
        if not encoded_ok:
            try:
                if out_mp4.exists():
                    out_mp4.unlink()
            except OSError:
                pass
            return None, {"error": "encode_failed_or_over_limit"}

        check = check_recording_blank_frames(out_mp4, ffmpeg_bin=ff)
        check["wall_clock_s"] = round(max(0.0, end_m - kept[0][0]), 1)
        check["captured_frames"] = len(kept)
        return out_mp4, check

    def _cleanup_frames(self) -> None:
        try:
            if self._frames_dir.exists():
                shutil.rmtree(self._frames_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass


# ---- Rich multi-clip Studio PDF builder (<= 10 MB, never omits a clip silently) ---------------------

def _wrap_text(text: str, width: int = 92) -> list[str]:
    out: list[str] = []
    for para in str(text or "").splitlines():
        words = para.split()
        if not words:
            out.append("")
            continue
        cur = words[0]
        for w in words[1:]:
            if len(cur) + 1 + len(w) <= width:
                cur = f"{cur} {w}"
            else:
                out.append(cur)
                cur = w
        out.append(cur)
    return out


def _format_clip_numbers_line(clip: dict[str, Any]) -> str:
    if clip.get("read_error"):
        return f"Studio analytics could not be read: {clip['read_error']}"
    parts: list[str] = []
    if clip.get("views") is not None:
        parts.append(f"Views: {int(clip['views']):,}")
    if clip.get("engaged_views") is not None:
        parts.append(f"Engaged views: {int(clip['engaged_views']):,}")
    if clip.get("stayed_to_watch_pct") is not None:
        parts.append(f"Stayed to watch: {float(clip['stayed_to_watch_pct']):.1f}%")
    if clip.get("avg_view_duration_s") is not None:
        parts.append(f"Avg view duration: {int(clip['avg_view_duration_s'])}s")
    ts = clip.get("traffic_sources") or {}
    if isinstance(ts, dict) and ts:
        sf = next((v for k, v in ts.items() if "shorts feed" in str(k).lower()), None)
        if sf is not None:
            parts.append(f"Shorts feed: {float(sf):.1f}%")
        else:
            top_k, top_v = next(iter(ts.items()))
            parts.append(f"{top_k}: {float(top_v):.1f}%")
    if clip.get("likes") is not None:
        parts.append(f"Likes: {int(clip['likes']):,}")
    if clip.get("comments") is not None:
        parts.append(f"Comments: {int(clip['comments']):,}")
    if clip.get("shares") is not None:
        parts.append(f"Shares: {int(clip['shares']):,}")
    if clip.get("t1_share_pct") is not None:
        parts.append(f"Tier-1 share: {float(clip['t1_share_pct']):.1f}%")
    if clip.get("tv_pct") is not None:
        parts.append(f"TV watch time: {float(clip['tv_pct']):.1f}%")
    return " | ".join(parts) if parts else "Studio analytics could not be read (no measured numbers)."


def _pdf_text_escape(text: str) -> str:
    clean = str(text or "").encode("latin-1", "replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _write_jpeg_pages_pdf(
    out_path: Path,
    jpeg_pages: list[tuple[bytes, int, int]],
    *,
    page_texts: list[list[str]] | None = None,
    has_letter_page: bool = False,
) -> Path:
    """Write a standard PDF-1.4 document embedding one JPEG XObject per page.

    When `page_texts` is provided, each page also carries an invisible text layer (PDF render mode 3)
    so text extraction tools can read quotes, URLs, dates, and numbers without altering visual output.
    """
    objs: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_placeholder = add_obj(b"")
    page_ids: list[int] = []
    for p_idx, (jpg, pw, ph) in enumerate(jpeg_pages):
        img_id = add_obj(
            (
                f"<< /Type /XObject /Subtype /Image /Width {pw} /Height {ph} "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpg)} >>\nstream\n"
            ).encode("ascii")
            + jpg
            + b"\nendstream"
        )
        # Fit page to Letter/A4-like portrait in PDF points (max 792 pt)
        scale = min(612.0 / max(1, pw), 792.0 / max(1, ph))
        pt_w = round(pw * scale, 2)
        pt_h = round(ph * scale, 2)

        text_cmds: list[str] = []
        lines = page_texts[p_idx] if (page_texts and p_idx < len(page_texts)) else []
        cleaned_lines = [ln for ln in (str(x or "").strip() for x in lines) if ln]
        if cleaned_lines:
            text_cmds.append(f"BT /F1 8 Tf 3 Tr 12 {max(20.0, pt_h - 18.0):.2f} Td 9 TL")
            first = True
            for ln in cleaned_lines[:160]:
                esc = _pdf_text_escape(ln[:220])
                if first:
                    text_cmds.append(f"({esc}) Tj")
                    first = False
                else:
                    text_cmds.append(f"T* ({esc}) Tj")
            text_cmds.append("ET")
        text_cmds.append(f"q {pt_w} 0 0 {pt_h} 0 0 cm /Im0 Do Q")
        content = "\n".join(text_cmds).encode("latin-1", "replace")
        content_id = add_obj(
            f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream"
        )
        page_id = add_obj(
            (
                f"<< /Type /Page /Parent {pages_placeholder} 0 R /MediaBox [0 0 {pt_w} {pt_h}] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> /XObject << /Im0 {img_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[pages_placeholder - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    extra_cat = " /AutoclipLetterPage 1" if has_letter_page else ""
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_placeholder} 0 R{extra_cat} >>".encode("ascii"))

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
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


def _load_pdf_font(size: int, *, bold: bool = False) -> Any:
    from PIL import ImageFont

    candidates = (
        (
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/Library/Fonts/Arial Bold.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            "DejaVuSans-Bold.ttf",
            "arialbd.ttf",
        )
        if bold
        else (
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/Library/Fonts/Arial Unicode.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            "DejaVuSans.ttf",
            "arial.ttf",
        )
    )
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:  # noqa: BLE001
            continue
    return ImageFont.load_default()


def _load_unicode_font(size: int) -> Any:
    from PIL import ImageFont

    for candidate in (
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        r"C:\Windows\Fonts\Nirmala.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\segoeui.ttf",
        "NotoSans-Regular.ttf",
        "DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:  # noqa: BLE001
            continue
    return _load_pdf_font(size)


def _load_emoji_font(size: int) -> tuple[Any | None, int]:
    from PIL import ImageFont

    # Apple Color Emoji only supports fixed bitmap strike sizes; pick nearest >= size.
    apple_strikes = (20, 32, 40, 48, 64)
    strike = next((s for s in apple_strikes if s >= size), 32)
    for candidate, try_size in (
        ("/System/Library/Fonts/Apple Color Emoji.ttc", strike),
        ("/System/Library/Fonts/Apple Color Emoji.ttc", 20),
        (r"C:\Windows\Fonts\seguiemj.ttf", size),
        ("NotoColorEmoji.ttf", strike),
    ):
        try:
            return ImageFont.truetype(candidate, size=try_size), try_size
        except Exception:  # noqa: BLE001
            continue
    return None, size


def _is_emoji_cp(cp: int) -> bool:
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0xFE0F, 0x200D)
    )


def _split_rich_runs(text: str) -> list[tuple[str, str]]:
    """Split text into contiguous runs tagged as 'latin', 'nonlatin', or 'emoji'."""
    runs: list[tuple[str, str]] = []
    cur: list[str] = []
    cur_kind = ""
    for ch in str(text or ""):
        cp = ord(ch)
        if _is_emoji_cp(cp):
            kind = "emoji"
        elif cp > 0x024F:
            kind = "nonlatin"
        else:
            kind = "latin"
        if cur and kind != cur_kind:
            runs.append(("".join(cur), cur_kind))
            cur = [ch]
            cur_kind = kind
        else:
            cur.append(ch)
            cur_kind = kind
    if cur:
        runs.append(("".join(cur), cur_kind))
    return runs


def _run_width(
    seg: str,
    kind: str,
    font: Any,
    unicode_font: Any,
    emoji_info: tuple[Any | None, int],
    target_size: int,
) -> float:
    emoji_font, emoji_strike = emoji_info
    if kind == "emoji" and emoji_font is not None:
        try:
            raw_w = float(emoji_font.getlength(seg))
            scale = min(1.0, target_size / max(1, emoji_strike))
            return raw_w * scale
        except Exception:  # noqa: BLE001
            return float(target_size * max(1, len(seg)))
    use_font = unicode_font if kind == "nonlatin" else font
    try:
        return float(use_font.getlength(seg))
    except Exception:  # noqa: BLE001
        return float(len(seg) * target_size * 0.55)


def _measure_rich_text(
    text: str,
    font: Any,
    unicode_font: Any,
    emoji_info: tuple[Any | None, int],
    target_size: int,
) -> float:
    return sum(
        _run_width(seg, kind, font, unicode_font, emoji_info, target_size)
        for seg, kind in _split_rich_runs(text)
    )


def _draw_rich_text(
    im: Any,
    draw: Any,
    xy: tuple[float, float],
    text: str,
    *,
    fill: tuple[int, int, int],
    font: Any,
    unicode_font: Any,
    emoji_info: tuple[Any | None, int],
    target_size: int,
    align: str = "left",
    box_w: float | None = None,
) -> None:
    """Draw text with seamless Latin, non-Latin Unicode, and Color Emoji fallback."""
    from PIL import Image, ImageDraw

    s = str(text or "")
    if not s:
        return
    x, y = float(xy[0]), float(xy[1])
    if align == "right" and box_w is not None:
        tw = _measure_rich_text(s, font, unicode_font, emoji_info, target_size)
        x = x + max(0.0, float(box_w) - tw)
    elif align == "center" and box_w is not None:
        tw = _measure_rich_text(s, font, unicode_font, emoji_info, target_size)
        x = x + max(0.0, (float(box_w) - tw) / 2.0)

    emoji_font, emoji_strike = emoji_info
    for seg, kind in _split_rich_runs(s):
        if kind == "emoji" and emoji_font is not None:
            try:
                raw_w = max(1, int(round(float(emoji_font.getlength(seg)) + 4)))
                raw_h = max(1, int(round(emoji_strike * 1.35)))
                tmp = Image.new("RGBA", (raw_w, raw_h), (0, 0, 0, 0))
                td = ImageDraw.Draw(tmp)
                td.text((0, 0), seg, font=emoji_font, embedded_color=True)
                scale = min(1.0, target_size / max(1, emoji_strike))
                if scale < 0.99:
                    nw = max(1, int(round(raw_w * scale)))
                    nh = max(1, int(round(raw_h * scale)))
                    tmp = tmp.resize((nw, nh), Image.Resampling.LANCZOS)
                im.paste(tmp, (int(round(x)), int(round(y))), tmp)
                x += float(emoji_font.getlength(seg)) * scale
                continue
            except Exception:  # noqa: BLE001
                pass
        use_font = unicode_font if kind == "nonlatin" else font
        try:
            draw.text((x, y), seg, fill=fill, font=use_font)
        except Exception:  # noqa: BLE001
            safe = seg.encode("ascii", "replace").decode("ascii")
            draw.text((x, y), safe, fill=fill, font=font)
        x += _run_width(seg, kind, font, unicode_font, emoji_info, target_size)


def _wrap_rich_text(
    text: str,
    max_px: float,
    font: Any,
    unicode_font: Any,
    emoji_info: tuple[Any | None, int],
    target_size: int,
) -> list[str]:
    """Wrap text strictly by rendered pixel width, breaking unbroken tokens (URLs, CJK) cleanly."""
    out: list[str] = []
    limit = max(40.0, float(max_px))
    for para in str(text or "").splitlines():
        if not para.strip():
            out.append("")
            continue
        words = para.split(" ")
        cur = ""
        for raw_word in words:
            word = raw_word
            candidate = f"{cur} {word}" if cur else word
            if _measure_rich_text(candidate, font, unicode_font, emoji_info, target_size) <= limit:
                cur = candidate
                continue
            if cur:
                out.append(cur)
                cur = ""
            # If the single word still exceeds limit (long URL or CJK without spaces), split by character
            if _measure_rich_text(word, font, unicode_font, emoji_info, target_size) <= limit:
                cur = word
            else:
                chunk = ""
                for ch in word:
                    cand = chunk + ch
                    if chunk and _measure_rich_text(cand, font, unicode_font, emoji_info, target_size) > limit:
                        out.append(chunk)
                        chunk = ch
                    else:
                        chunk = cand
                cur = chunk
        if cur:
            out.append(cur)
    return out


def _truncate_rich_line(
    text: str,
    max_px: float,
    font: Any,
    unicode_font: Any,
    emoji_info: tuple[Any | None, int],
    target_size: int,
) -> str:
    s = str(text or "")
    if _measure_rich_text(s, font, unicode_font, emoji_info, target_size) <= max_px:
        return s
    ell = "..."
    ell_w = _measure_rich_text(ell, font, unicode_font, emoji_info, target_size)
    budget = max(12.0, max_px - ell_w)
    cur = ""
    for ch in s:
        if _measure_rich_text(cur + ch, font, unicode_font, emoji_info, target_size) > budget:
            break
        cur += ch
    return cur.rstrip() + ell


def _fmt_read_time(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return "not read"
    return s.replace("T", " ").replace("+00:00", " UTC")[:23]


def _fmt_comp_value(key: str, val: Any) -> str:
    """Format one comparison table metric cell. Missing values are ALWAYS 'not read', never 0."""
    if val is None:
        return "not read"
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return "not read"
    if fv != fv:  # NaN check
        return "not read"
    if key in ("views", "likes", "comments"):
        return f"{int(round(fv)):,}"
    if key == "like_rate_pct":
        return f"{fv:.2f}%"
    if key in ("stayed_to_watch_pct", "shorts_feed_pct"):
        return f"{fv:.1f}%"
    if key == "avg_view_duration_s":
        secs = max(0, int(round(fv)))
        return f"{secs // 60}:{secs % 60:02d}"
    return str(val)


def render_full_letter_page(
    full_letter: str,
    *,
    meta: dict[str, Any] | None = None,
    width: int = 1240,
    height: int = 1754,
) -> tuple[Any, list[str]]:
    """Render Page 1 of the appeal PDF: the full appeal letter (up to ~1,600 chars)."""
    from PIL import Image, ImageDraw

    meta = meta or {}
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    margin = 64
    content_w = width - 2 * margin
    text_lines: list[str] = []

    font_h1 = _load_pdf_font(34, bold=True)
    font_sub = _load_pdf_font(18)
    font_foot = _load_pdf_font(15)
    uni_h1 = _load_unicode_font(34)
    uni_sub = _load_unicode_font(18)
    uni_foot = _load_unicode_font(15)
    emo_h1 = _load_emoji_font(34)
    emo_sub = _load_emoji_font(18)
    emo_foot = _load_emoji_font(15)

    # Top accent bar
    draw.rectangle([(0, 0), (width, 14)], fill=(29, 78, 216))

    y = 52.0
    title = "Full Appeal Letter"
    _draw_rich_text(im, draw, (margin, y), title, fill=(15, 23, 42), font=font_h1, unicode_font=uni_h1, emoji_info=emo_h1, target_size=34)
    text_lines.append(title)
    y += 48

    camp = str(meta.get("campaign_title") or "").strip()
    acct = str(meta.get("account_id") or "").strip()
    plat = str(meta.get("platform") or "").strip()
    clip_title = str(meta.get("clip_title") or "").strip()
    read_at = _fmt_read_time(meta.get("read_at"))

    meta_parts = [p for p in (
        f"Campaign: {camp}" if camp else "",
        f"Platform: {plat.capitalize()}" if plat else "",
        f"Account: {acct}" if acct else "",
    ) if p]
    if meta_parts:
        sub_line = "  |  ".join(meta_parts)
        for ln in _wrap_rich_text(sub_line, content_w, font_sub, uni_sub, emo_sub, 18):
            _draw_rich_text(im, draw, (margin, y), ln, fill=(71, 85, 105), font=font_sub, unicode_font=uni_sub, emoji_info=emo_sub, target_size=18)
            text_lines.append(ln)
            y += 26
    if clip_title:
        for ln in _wrap_rich_text(f"Clip: {clip_title}", content_w, font_sub, uni_sub, emo_sub, 18)[:2]:
            _draw_rich_text(im, draw, (margin, y), ln, fill=(71, 85, 105), font=font_sub, unicode_font=uni_sub, emoji_info=emo_sub, target_size=18)
            text_lines.append(ln)
            y += 26
    read_line = f"Evidence read: {read_at}"
    _draw_rich_text(im, draw, (margin, y), read_line, fill=(100, 116, 139), font=font_foot, unicode_font=uni_foot, emoji_info=emo_foot, target_size=15)
    text_lines.append(read_line)
    y += 30
    draw.line([(margin, y), (width - margin, y)], fill=(203, 213, 225), width=2)
    y += 30

    # Pick largest body font size in (22, 20, 18, 16) that fits all paragraphs cleanly above the footer
    avail_h = height - y - 90
    chosen_size = 20
    wrapped_paras: list[list[str]] = []
    paragraphs = [p.strip() for p in str(full_letter or "").split("\n\n") if p.strip()]
    for sz in (22, 20, 18, 16):
        f_b = _load_pdf_font(sz)
        u_b = _load_unicode_font(sz)
        e_b = _load_emoji_font(sz)
        line_h = int(round(sz * 1.50))
        para_gap = int(round(sz * 0.85))
        cand_paras = [_wrap_rich_text(p, content_w - 28, f_b, u_b, e_b, sz) for p in paragraphs]
        total_h = sum(len(pl) * line_h for pl in cand_paras) + max(0, len(cand_paras) - 1) * para_gap + 40
        chosen_size = sz
        wrapped_paras = cand_paras
        if total_h <= avail_h:
            break

    f_body = _load_pdf_font(chosen_size)
    u_body = _load_unicode_font(chosen_size)
    e_body = _load_emoji_font(chosen_size)
    line_h = int(round(chosen_size * 1.50))
    para_gap = int(round(chosen_size * 0.85))

    # Subtle letter frame box
    box_top = y - 10
    total_body_h = sum(len(pl) * line_h for pl in wrapped_paras) + max(0, len(wrapped_paras) - 1) * para_gap
    box_bot = min(height - 82, box_top + total_body_h + 44)
    draw.rectangle([(margin, box_top), (width - margin, box_bot)], fill=(250, 251, 253), outline=(226, 232, 240), width=1)

    y = box_top + 22
    for p_idx, pl in enumerate(wrapped_paras):
        for ln in pl:
            if y + line_h > height - 86:
                break
            _draw_rich_text(
                im, draw, (margin + 18, y), ln,
                fill=(15, 23, 42), font=f_body, unicode_font=u_body, emoji_info=e_body, target_size=chosen_size,
            )
            text_lines.append(ln)
            y += line_h
        if p_idx + 1 < len(wrapped_paras):
            y += para_gap

    # Footer
    draw.line([(margin, height - 66), (width - margin, height - 66)], fill=(226, 232, 240), width=1)
    foot = f"Page 1: Full appeal letter  |  Evidence read: {read_at}"
    _draw_rich_text(im, draw, (margin, height - 50), foot, fill=(100, 116, 139), font=font_foot, unicode_font=uni_foot, emoji_info=emo_foot, target_size=15)
    text_lines.append(foot)
    return im, text_lines


def render_quotes_page(
    quotes: list[dict[str, Any]],
    *,
    meta: dict[str, Any] | None = None,
    width: int = 1240,
    height: int = 1754,
) -> tuple[Any, list[str]]:
    """Render Page A: platform rules quoted word for word with source URL and date read."""
    from PIL import Image, ImageDraw

    meta = meta or {}
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    margin = 64
    content_w = width - 2 * margin
    text_lines: list[str] = []

    font_h1 = _load_pdf_font(34, bold=True)
    font_h2 = _load_pdf_font(22, bold=True)
    font_quote = _load_pdf_font(20)
    font_note = _load_pdf_font(17, bold=True)
    font_meta = _load_pdf_font(16)
    font_foot = _load_pdf_font(15)

    uni_h1 = _load_unicode_font(34)
    uni_h2 = _load_unicode_font(22)
    uni_quote = _load_unicode_font(20)
    uni_note = _load_unicode_font(17)
    uni_meta = _load_unicode_font(16)
    uni_foot = _load_unicode_font(15)

    emo_h1 = _load_emoji_font(34)
    emo_h2 = _load_emoji_font(22)
    emo_quote = _load_emoji_font(20)
    emo_note = _load_emoji_font(17)
    emo_meta = _load_emoji_font(16)
    emo_foot = _load_emoji_font(15)

    draw.rectangle([(0, 0), (width, 14)], fill=(29, 78, 216))

    y = 52.0
    heading = "Platform Rules Quoted in This Appeal"
    _draw_rich_text(im, draw, (margin, y), heading, fill=(15, 23, 42), font=font_h1, unicode_font=uni_h1, emoji_info=emo_h1, target_size=34)
    text_lines.append(heading)
    y += 48

    camp = str(meta.get("campaign_title") or "").strip()
    plat = str(meta.get("platform") or "").strip()
    clip_title = str(meta.get("clip_title") or "").strip()
    sub_parts = [p for p in (
        f"Campaign: {camp}" if camp else "",
        f"Platform: {plat.capitalize()}" if plat else "",
        "Every quote below is word for word from the source listed.",
    ) if p]
    sub_str = "  |  ".join(sub_parts)
    for ln in _wrap_rich_text(sub_str, content_w, font_meta, uni_meta, emo_meta, 16):
        _draw_rich_text(im, draw, (margin, y), ln, fill=(71, 85, 105), font=font_meta, unicode_font=uni_meta, emoji_info=emo_meta, target_size=16)
        text_lines.append(ln)
        y += 24
    if clip_title:
        for ln in _wrap_rich_text(f"Clip: {clip_title}", content_w, font_meta, uni_meta, emo_meta, 16)[:2]:
            _draw_rich_text(im, draw, (margin, y), ln, fill=(71, 85, 105), font=font_meta, unicode_font=uni_meta, emoji_info=emo_meta, target_size=16)
            text_lines.append(ln)
            y += 24

    y += 14
    draw.line([(margin, y), (width - margin, y)], fill=(203, 213, 225), width=2)
    y += 28

    for q in quotes:
        q_title = str(q.get("title") or q.get("source") or "Platform rule")
        q_text = str(q.get("text") or "").strip()
        q_url = str(q.get("url") or "").strip()
        q_date = str(q.get("read_date") or "").strip() or "not read"
        q_note = str(q.get("note") or "").strip()
        tv_wt = q.get("tv_watch_time_pct")
        if tv_wt is not None and "watch time" not in q_note.lower():
            q_note = (
                f"Applies to video watch pages. For this clip, Studio reports TV as "
                f"{float(tv_wt):.1f}% share of watch time (not share of views)."
            )

        inner_w = content_w - 48
        t_lines = _wrap_rich_text(q_title, inner_w, font_h2, uni_h2, emo_h2, 22)
        b_lines = _wrap_rich_text(f'"{q_text}"', inner_w, font_quote, uni_quote, emo_quote, 20)
        n_lines = _wrap_rich_text(q_note, inner_w, font_note, uni_note, emo_note, 17) if q_note else []
        s_lines = _wrap_rich_text(f"Source: {q_url}", inner_w, font_meta, uni_meta, emo_meta, 16) if q_url else []
        d_line = f"Date read: {q_date}"

        card_h = (
            22
            + len(t_lines) * 30
            + 12
            + len(b_lines) * 30
            + (12 + len(n_lines) * 25 if n_lines else 0)
            + 14
            + len(s_lines) * 23
            + 24
            + 20
        )
        if y + card_h > height - 80:
            break

        # Card background + blue left bar
        draw.rectangle([(margin, y), (width - margin, y + card_h)], fill=(248, 250, 252), outline=(203, 213, 225), width=1)
        draw.rectangle([(margin, y), (margin + 8, y + card_h)], fill=(29, 78, 216))

        cy = y + 20
        cx = margin + 28
        for ln in t_lines:
            _draw_rich_text(im, draw, (cx, cy), ln, fill=(15, 23, 42), font=font_h2, unicode_font=uni_h2, emoji_info=emo_h2, target_size=22)
            text_lines.append(ln)
            cy += 30
        cy += 10
        for ln in b_lines:
            _draw_rich_text(im, draw, (cx, cy), ln, fill=(30, 41, 59), font=font_quote, unicode_font=uni_quote, emoji_info=emo_quote, target_size=20)
            text_lines.append(ln)
            cy += 30
        if n_lines:
            cy += 10
            for ln in n_lines:
                _draw_rich_text(im, draw, (cx, cy), ln, fill=(146, 64, 14), font=font_note, unicode_font=uni_note, emoji_info=emo_note, target_size=17)
                text_lines.append(ln)
                cy += 25
        cy += 12
        for ln in s_lines:
            _draw_rich_text(im, draw, (cx, cy), ln, fill=(37, 99, 235), font=font_meta, unicode_font=uni_meta, emoji_info=emo_meta, target_size=16)
            text_lines.append(ln)
            cy += 23
        _draw_rich_text(im, draw, (cx, cy), d_line, fill=(71, 85, 105), font=font_meta, unicode_font=uni_meta, emoji_info=emo_meta, target_size=16)
        text_lines.append(d_line)

        y += card_h + 26

    draw.line([(margin, height - 66), (width - margin, height - 66)], fill=(226, 232, 240), width=1)
    foot = f"Platform rules reference  |  Quotes included: {len(quotes)}"
    _draw_rich_text(im, draw, (margin, height - 50), foot, fill=(100, 116, 139), font=font_foot, unicode_font=uni_foot, emoji_info=emo_foot, target_size=15)
    text_lines.append(foot)
    return im, text_lines


def render_comparison_page(
    comparison: dict[str, Any],
    *,
    meta: dict[str, Any] | None = None,
    width: int = 1240,
    height: int = 1754,
) -> tuple[Any, list[str]]:
    """Render Page B: comparison table of rejected clip vs other clips on the same account (+ median row).

    Layout holds for long titles, 0 to 12 comparison clips, emoji, and non-Latin scripts.
    Every unread value is shown verbatim as 'not read', never as 0.
    When `comparison['supports_appeal']` is False, any favourable summary sentence is omitted.
    """
    from PIL import Image, ImageDraw

    meta = meta or {}
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    margin = 52
    table_w = width - 2 * margin  # 1136 px
    text_lines: list[str] = []

    font_h1 = _load_pdf_font(32, bold=True)
    font_sub = _load_pdf_font(17)
    font_th = _load_pdf_font(14, bold=True)
    font_cell = _load_pdf_font(14)
    font_cell_b = _load_pdf_font(14, bold=True)
    font_para_h = _load_pdf_font(19, bold=True)
    font_para = _load_pdf_font(17)
    font_foot = _load_pdf_font(14)

    uni_h1 = _load_unicode_font(32)
    uni_sub = _load_unicode_font(17)
    uni_cell = _load_unicode_font(14)
    uni_para = _load_unicode_font(17)
    uni_foot = _load_unicode_font(14)

    emo_h1 = _load_emoji_font(32)
    emo_sub = _load_emoji_font(17)
    emo_cell = _load_emoji_font(14)
    emo_para = _load_emoji_font(17)
    emo_foot = _load_emoji_font(14)

    draw.rectangle([(0, 0), (width, 14)], fill=(29, 78, 216))

    y = 48.0
    heading = "Account Comparison"
    _draw_rich_text(im, draw, (margin, y), heading, fill=(15, 23, 42), font=font_h1, unicode_font=uni_h1, emoji_info=emo_h1, target_size=32)
    text_lines.append(heading)
    y += 44

    scope = str(comparison.get("scope") or "same_account")
    acct = str(comparison.get("account_id") or meta.get("account_id") or "").strip()
    camp = str(meta.get("campaign_title") or comparison.get("campaign_id") or "").strip()
    raw_others = comparison.get("others") if comparison.get("others") is not None else (comparison.get("other_clips") or [])
    others = list(raw_others)[:12]
    total_others = int(comparison.get("total_pool_count") or comparison.get("total_other_clips") or len(others))
    scope_desc = (
        f"Same account ({acct or 'this account'}), same campaign ({camp or 'this campaign'}): {len(others)} other clip(s)"
        if scope == "same_campaign"
        else f"Same account ({acct or 'this account'}), all clips on this account: {len(others)} other clip(s)"
    )
    if total_others > len(others):
        scope_desc += f" shown of {total_others}"
    for ln in _wrap_rich_text(scope_desc, table_w, font_sub, uni_sub, emo_sub, 17)[:2]:
        _draw_rich_text(im, draw, (margin, y), ln, fill=(51, 65, 85), font=font_sub, unicode_font=uni_sub, emoji_info=emo_sub, target_size=17)
        text_lines.append(ln)
        y += 24

    read_at = _fmt_read_time(comparison.get("read_at") or meta.get("read_at"))
    read_line = f"Evidence read: {read_at}  |  Values not read from Studio are shown as 'not read'."
    _draw_rich_text(im, draw, (margin, y), read_line, fill=(100, 116, 139), font=font_foot, unicode_font=uni_foot, emoji_info=emo_foot, target_size=14)
    text_lines.append(read_line)
    y += 28

    # Column definitions summing exactly to table_w = 1136
    cols: list[tuple[str, str, int, str]] = [
        ("title", "Clip", 366, "left"),
        ("views", "Views", 104, "right"),
        ("likes", "Likes", 86, "right"),
        ("like_rate_pct", "Like rate", 106, "right"),
        ("comments", "Comments", 102, "right"),
        ("stayed_to_watch_pct", "Stayed to\nwatch", 124, "right"),
        ("avg_view_duration_s", "Avg time\nwatched", 124, "right"),
        ("shorts_feed_pct", "Shorts\nfeed", 124, "right"),
    ]
    col_xs: list[int] = []
    cx = margin
    for _k, _lbl, cw, _al in cols:
        col_xs.append(cx)
        cx += cw

    # Table header
    hdr_h = 54
    draw.rectangle([(margin, y), (margin + table_w, y + hdr_h)], fill=(241, 245, 249), outline=(203, 213, 225), width=1)
    hdr_text_row: list[str] = []
    for idx, (_k, lbl, cw, al) in enumerate(cols):
        x0 = col_xs[idx]
        if idx > 0:
            draw.line([(x0, y), (x0, y + hdr_h)], fill=(203, 213, 225), width=1)
        sub_lines = lbl.split("\n")
        hdr_text_row.append(" ".join(sub_lines))
        ty = y + (16 if len(sub_lines) == 1 else 9)
        for sl in sub_lines:
            _draw_rich_text(
                im, draw, (x0 + 8, ty), sl,
                fill=(15, 23, 42), font=font_th, unicode_font=uni_cell, emoji_info=emo_cell,
                target_size=14, align=al, box_w=cw - 16,
            )
            ty += 18
    text_lines.append(" | ".join(hdr_text_row))
    y += hdr_h

    def _draw_data_row(
        row_dict: dict[str, Any],
        *,
        label_override: str | None = None,
        bg: tuple[int, int, int] = (255, 255, 255),
        bold_row: bool = False,
        top_border_color: tuple[int, int, int] | None = None,
    ) -> None:
        nonlocal y
        f_use = font_cell_b if bold_row else font_cell
        raw_title = label_override if label_override is not None else str(row_dict.get("title") or "Clip")
        title_max_w = cols[0][2] - 16
        wrapped_t = _wrap_rich_text(raw_title, title_max_w, f_use, uni_cell, emo_cell, 14)
        if len(wrapped_t) > 2:
            wrapped_t = [wrapped_t[0], _truncate_rich_line(" ".join(wrapped_t[1:]), title_max_w, f_use, uni_cell, emo_cell, 14)]
        elif not wrapped_t:
            wrapped_t = ["Clip"]

        row_h = 56 if len(wrapped_t) > 1 else 44
        # Keep tight vertical rhythm when there are 10-12 clips so everything fits comfortably above paragraph
        if len(others) >= 9:
            row_h = 50 if len(wrapped_t) > 1 else 40

        draw.rectangle([(margin, y), (margin + table_w, y + row_h)], fill=bg, outline=(226, 232, 240), width=1)
        if top_border_color is not None:
            draw.line([(margin, y), (margin + table_w, y)], fill=top_border_color, width=2)

        row_txt_parts: list[str] = [" ".join(wrapped_t)]
        for c_idx, (k, _lbl, cw, al) in enumerate(cols):
            x0 = col_xs[c_idx]
            if c_idx > 0:
                draw.line([(x0, y), (x0, y + row_h)], fill=(226, 232, 240), width=1)
            if c_idx == 0:
                ty = y + ((row_h - len(wrapped_t) * 18) / 2.0)
                for tl in wrapped_t:
                    _draw_rich_text(
                        im, draw, (x0 + 8, ty), tl,
                        fill=(15, 23, 42), font=f_use, unicode_font=uni_cell, emoji_info=emo_cell,
                        target_size=14, align="left", box_w=cw - 16,
                    )
                    ty += 18
            else:
                val_str = _fmt_comp_value(k, row_dict.get(k))
                row_txt_parts.append(val_str)
                val_color = (148, 163, 184) if val_str == "not read" else (15, 23, 42)
                ty = y + (row_h - 17) / 2.0
                _draw_rich_text(
                    im, draw, (x0 + 8, ty), val_str,
                    fill=val_color, font=f_use, unicode_font=uni_cell, emoji_info=emo_cell,
                    target_size=14, align=al, box_w=cw - 16,
                )
        text_lines.append(" | ".join(row_txt_parts))
        y += row_h

    # Row 1: Rejected clip
    rej = dict(comparison.get("rejected") or {})
    rej_title = str(rej.get("title") or meta.get("clip_title") or "Rejected clip")
    _draw_data_row(rej, label_override=f"[Rejected] {rej_title}", bg=(255, 244, 229), bold_row=True)

    # Rows 2..N+1: Other clips (0 to 12)
    if not others:
        empty_h = 46
        draw.rectangle([(margin, y), (margin + table_w, y + empty_h)], fill=(250, 251, 253), outline=(226, 232, 240), width=1)
        empty_msg = "No other clips on this account were read for comparison."
        _draw_rich_text(im, draw, (margin + 12, y + 14), empty_msg, fill=(100, 116, 139), font=font_cell, unicode_font=uni_cell, emoji_info=emo_cell, target_size=14)
        text_lines.append(empty_msg)
        y += empty_h
    else:
        for o_idx, oc in enumerate(others):
            bg_c = (255, 255, 255) if o_idx % 2 == 0 else (248, 250, 252)
            _draw_data_row(dict(oc), bg=bg_c, bold_row=False)

    # Final Row: Median (others)
    med = dict(comparison.get("median") if comparison.get("median") is not None else (comparison.get("median_others") or {}))
    med_label = f"Median (others, n={len(others)})"
    _draw_data_row(med, label_override=med_label, bg=(238, 242, 255), bold_row=True, top_border_color=(148, 163, 184))

    # Summary paragraph below the table (strict honesty rule!)
    y += 28
    supports = bool(comparison.get("supports_appeal"))
    summary_para = str(comparison.get("summary_paragraph") or "").strip() if supports else ""

    if supports and summary_para:
        sec_title = "What the numbers show"
        p_lines = _wrap_rich_text(summary_para, table_w - 36, font_para, uni_para, emo_para, 17)
        box_h = 22 + 28 + len(p_lines) * 26 + 18
        if y + box_h <= height - 74:
            draw.rectangle([(margin, y), (margin + table_w, y + box_h)], fill=(240, 253, 244), outline=(187, 247, 208), width=1)
            draw.rectangle([(margin, y), (margin + 7, y + box_h)], fill=(22, 163, 74))
            py = y + 18
            _draw_rich_text(im, draw, (margin + 22, py), sec_title, fill=(20, 83, 45), font=font_para_h, unicode_font=uni_para, emoji_info=emo_para, target_size=19)
            text_lines.append(sec_title)
            py += 30
            for pl in p_lines:
                _draw_rich_text(im, draw, (margin + 22, py), pl, fill=(15, 23, 42), font=font_para, unicode_font=uni_para, emoji_info=emo_para, target_size=17)
                text_lines.append(pl)
                py += 26
    else:
        neutral_note = (
            "This table reports the measured evidence as read. "
            "No favourable comparison claim is made from these rows."
        )
        p_lines = _wrap_rich_text(neutral_note, table_w - 32, font_foot, uni_foot, emo_foot, 14)
        box_h = 18 + len(p_lines) * 22 + 14
        if y + box_h <= height - 74:
            draw.rectangle([(margin, y), (margin + table_w, y + box_h)], fill=(248, 250, 252), outline=(226, 232, 240), width=1)
            py = y + 16
            for pl in p_lines:
                _draw_rich_text(im, draw, (margin + 16, py), pl, fill=(71, 85, 105), font=font_foot, unicode_font=uni_foot, emoji_info=emo_foot, target_size=14)
                text_lines.append(pl)
                py += 22

    # Footer
    draw.line([(margin, height - 62), (width - margin, height - 62)], fill=(226, 232, 240), width=1)
    foot = f"Account comparison  |  Evidence read: {read_at}"
    _draw_rich_text(im, draw, (margin, height - 46), foot, fill=(100, 116, 139), font=font_foot, unicode_font=uni_foot, emoji_info=emo_foot, target_size=14)
    text_lines.append(foot)
    return im, text_lines


def build_rich_studio_pdf(
    out_path: Path,
    clips: list[dict[str, Any]],
    extra_screenshots: list[Path] | None = None,
    *,
    max_bytes: int = PDF_MAX_BYTES,
    full_letter: str = "",
    quotes: list[dict[str, Any]] | None = None,
    comparison: dict[str, Any] | None = None,
    proof_meta: dict[str, Any] | None = None,
) -> Path:
    """Build one readable multi-clip Studio PDF (<= 10 MB) with front proof pages before screenshots.

    Front proof page order (when supplied):
      1. Full Appeal Letter (up to ~1,600 chars)
      2. Page A: Platform Rules Quoted Word for Word (with source URL and date read)
      3. Page B: Account Comparison Table (rejected clip vs same-account / same-campaign clips + median row)
      4+: Per-clip Studio detail & screenshot pages

    Every clip in `clips` is always represented. If a clip could not be read, its section states so
    explicitly. If the PDF exceeds `max_bytes`, picture quality and resolution are lowered until it
    fits without ever dropping a page or clip.
    """
    from PIL import Image, ImageDraw

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Render logical pages at a base canvas size (1240 x 1754 portrait)
    W, H = 1240, 1754
    font_h1 = _load_pdf_font(28, bold=True)
    font_h2 = _load_pdf_font(20, bold=True)
    font_body = _load_pdf_font(16)
    font_small = _load_pdf_font(14)
    uni_h1 = _load_unicode_font(28)
    uni_h2 = _load_unicode_font(20)
    uni_body = _load_unicode_font(16)
    uni_small = _load_unicode_font(14)
    emo_h1 = _load_emoji_font(28)
    emo_h2 = _load_emoji_font(20)
    emo_body = _load_emoji_font(16)
    emo_small = _load_emoji_font(14)

    pages: list[Any] = []
    page_texts: list[list[str]] = []

    def new_page() -> tuple[Any, Any]:
        im = Image.new("RGB", (W, H), (255, 255, 255))
        return im, ImageDraw.Draw(im)

    camp_title = str(
        (proof_meta or {}).get("campaign_title")
        or (clips[0].get("campaign_title") if clips else "")
        or "Campaign"
    )
    acct_id = str(
        (proof_meta or {}).get("account_id")
        or (clips[0].get("account_id") if clips else "")
        or ""
    )
    meta = dict(proof_meta or {})
    meta.setdefault("campaign_title", camp_title)
    meta.setdefault("account_id", acct_id)

    has_letter_page = False
    has_front_proof = False

    # Front Page 1: Full Appeal Letter
    if str(full_letter or "").strip():
        pg_im, pg_txt = render_full_letter_page(str(full_letter).strip(), meta=meta, width=W, height=H)
        pages.append(pg_im)
        page_texts.append(pg_txt)
        has_letter_page = True
        has_front_proof = True

    # Front Page A: Platform Rules Quoted Word for Word (only when applicable quotes exist)
    clean_quotes = [q for q in (quotes or []) if isinstance(q, dict) and str(q.get("text") or "").strip()]
    if clean_quotes:
        pg_im, pg_txt = render_quotes_page(clean_quotes, meta=meta, width=W, height=H)
        pages.append(pg_im)
        page_texts.append(pg_txt)
        has_front_proof = True

    # Front Page B: Account Comparison Table
    if isinstance(comparison, dict):
        pg_im, pg_txt = render_comparison_page(comparison, meta=meta, width=W, height=H)
        pages.append(pg_im)
        page_texts.append(pg_txt)
        has_front_proof = True

    # Legacy summary page when caller did not provide front proof pages
    if not has_front_proof:
        im, draw = new_page()
        s_txt: list[str] = []
        y = 48
        h_line = f"Studio Analytics Summary: {camp_title}"
        _draw_rich_text(im, draw, (48, y), h_line, fill=(20, 20, 20), font=font_h1, unicode_font=uni_h1, emoji_info=emo_h1, target_size=28)
        s_txt.append(h_line)
        y += 42
        a_line = f"Account: {acct_id or 'not read'} | Published clips included: {len(clips)}"
        _draw_rich_text(im, draw, (48, y), a_line, fill=(70, 70, 70), font=font_body, unicode_font=uni_body, emoji_info=emo_body, target_size=16)
        s_txt.append(a_line)
        y += 34
        draw.line([(48, y), (W - 48, y)], fill=(200, 200, 200), width=2)
        y += 20

        if not clips:
            msg = "No published clips recorded for this campaign and account."
            _draw_rich_text(im, draw, (48, y), msg, fill=(60, 60, 60), font=font_body, unicode_font=uni_body, emoji_info=emo_body, target_size=16)
            s_txt.append(msg)
            pages.append(im)
            page_texts.append(s_txt)
        else:
            for idx, c in enumerate(clips, start=1):
                if y > H - 180:
                    pages.append(im)
                    page_texts.append(s_txt)
                    im, draw = new_page()
                    s_txt = []
                    y = 48
                title = str(c.get("title") or c.get("post_id") or f"Clip {idx}")
                url = str(c.get("post_url") or "")
                posted = str(c.get("posted_at") or "not read")[:19]
                status = str(c.get("cr_status") or c.get("status") or "")
                header = _truncate_rich_line(f"{idx:02d}. {title}", W - 96, font_h2, uni_h2, emo_h2, 20)
                _draw_rich_text(im, draw, (48, y), header, fill=(15, 15, 15), font=font_h2, unicode_font=uni_h2, emoji_info=emo_h2, target_size=20)
                s_txt.append(header)
                y += 28
                meta_ln = f"Link: {url or 'not read'} | Date: {posted}" + (f" | Status: {status}" if status else "")
                for ln in _wrap_rich_text(meta_ln, W - 112, font_small, uni_small, emo_small, 14):
                    _draw_rich_text(im, draw, (64, y), ln, fill=(60, 60, 120), font=font_small, unicode_font=uni_small, emoji_info=emo_small, target_size=14)
                    s_txt.append(ln)
                    y += 20
                nums = _format_clip_numbers_line(c)
                num_color = (160, 30, 30) if c.get("read_error") else (25, 25, 25)
                for ln in _wrap_rich_text(nums, W - 112, font_body, uni_body, emo_body, 16):
                    _draw_rich_text(im, draw, (64, y), ln, fill=num_color, font=font_body, unicode_font=uni_body, emoji_info=emo_body, target_size=16)
                    s_txt.append(ln)
                    y += 22
                y += 14
                draw.line([(48, y - 6), (W - 48, y - 6)], fill=(230, 230, 230), width=1)
            pages.append(im)
            page_texts.append(s_txt)

    # Per-clip detail pages with title, link, date, numbers, and non-blank screenshots (2 images per page)
    used_paths: set[str] = set()
    for idx, c in enumerate(clips, start=1):
        shots_raw = [Path(p) for p in (c.get("screenshots") or []) if p]
        valid_shots: list[Path] = []
        for sp in shots_raw:
            if not sp.is_file():
                continue
            blank, _ = is_blank_image(sp)
            if not blank:
                valid_shots.append(sp)
                used_paths.add(str(sp.resolve()))

        title = str(c.get("title") or c.get("post_id") or f"Clip {idx}")
        url = str(c.get("post_url") or "")
        posted = str(c.get("posted_at") or "not read")[:19]
        status = str(c.get("cr_status") or c.get("status") or "")
        nums = _format_clip_numbers_line(c)

        # Pair screenshots 2 per page; if a clip has 0 screenshots (e.g. read failed), still emit a clear note
        batches = [valid_shots[i : i + 2] for i in range(0, len(valid_shots), 2)] or [[]]
        for b_idx, batch in enumerate(batches):
            im, draw = new_page()
            c_txt: list[str] = []
            y = 40
            suffix = f" (part {b_idx + 1}/{len(batches)})" if len(batches) > 1 else ""
            hdr = _truncate_rich_line(f"Clip {idx:02d}: {title}{suffix}", W - 96, font_h2, uni_h2, emo_h2, 20)
            _draw_rich_text(im, draw, (48, y), hdr, fill=(15, 15, 15), font=font_h2, unicode_font=uni_h2, emoji_info=emo_h2, target_size=20)
            c_txt.append(hdr)
            y += 30
            meta_ln = f"Link: {url or 'not read'} | Date: {posted}" + (f" | Status: {status}" if status else "")
            for ln in _wrap_rich_text(meta_ln, W - 96, font_small, uni_small, emo_small, 14):
                _draw_rich_text(im, draw, (48, y), ln, fill=(60, 60, 120), font=font_small, unicode_font=uni_small, emoji_info=emo_small, target_size=14)
                c_txt.append(ln)
                y += 20
            num_color = (160, 30, 30) if c.get("read_error") else (25, 25, 25)
            for ln in _wrap_rich_text(nums, W - 96, font_body, uni_body, emo_body, 16):
                _draw_rich_text(im, draw, (48, y), ln, fill=num_color, font=font_body, unicode_font=uni_body, emoji_info=emo_body, target_size=16)
                c_txt.append(ln)
                y += 22
            y += 10
            draw.line([(48, y), (W - 48, y)], fill=(200, 200, 200), width=1)
            y += 16

            if not batch:
                msg = (
                    f"Could not capture Studio screenshots for this clip: {c.get('read_error')}"
                    if c.get("read_error")
                    else "No non-blank Studio screenshots were captured for this clip."
                )
                _draw_rich_text(im, draw, (48, y + 10), msg, fill=(160, 30, 30), font=font_body, unicode_font=uni_body, emoji_info=emo_body, target_size=16)
                c_txt.append(msg)
            else:
                avail_h = (H - y - 48 - (18 * (len(batch) - 1))) // len(batch)
                avail_w = W - 96
                for sp in batch:
                    try:
                        with Image.open(sp) as sim:
                            srgb = sim.convert("RGB")
                            scale = min(avail_w / max(1, srgb.width), avail_h / max(1, srgb.height))
                            nw = max(1, int(srgb.width * scale))
                            nh = max(1, int(srgb.height * scale))
                            resized = srgb.resize((nw, nh), Image.Resampling.LANCZOS)
                            x_off = 48 + (avail_w - nw) // 2
                            im.paste(resized, (x_off, y))
                            draw.rectangle([(x_off, y), (x_off + nw, y + nh)], outline=(190, 190, 190), width=1)
                            y += nh + 18
                    except Exception:  # noqa: BLE001
                        err_s = f"[Unreadable screenshot: {sp.name}]"
                        _draw_rich_text(im, draw, (48, y), err_s, fill=(160, 30, 30), font=font_small, unicode_font=uni_small, emoji_info=emo_small, target_size=14)
                        c_txt.append(err_s)
                        y += 28
            pages.append(im)
            page_texts.append(c_txt)

    # Include any extra non-blank screenshots not already embedded
    extra_valid: list[Path] = []
    for sp in extra_screenshots or []:
        p = Path(sp)
        if not p.is_file() or str(p.resolve()) in used_paths:
            continue
        blank, _ = is_blank_image(p)
        if not blank:
            extra_valid.append(p)
            used_paths.add(str(p.resolve()))
    for i in range(0, len(extra_valid), 2):
        batch = extra_valid[i : i + 2]
        im, draw = new_page()
        e_txt = ["Additional Studio Screenshots"]
        y = 40
        _draw_rich_text(im, draw, (48, y), e_txt[0], fill=(15, 15, 15), font=font_h2, unicode_font=uni_h2, emoji_info=emo_h2, target_size=20)
        y += 38
        avail_h = (H - y - 48 - (18 * (len(batch) - 1))) // len(batch)
        avail_w = W - 96
        for sp in batch:
            try:
                with Image.open(sp) as sim:
                    srgb = sim.convert("RGB")
                    scale = min(avail_w / max(1, srgb.width), avail_h / max(1, srgb.height))
                    nw = max(1, int(srgb.width * scale))
                    nh = max(1, int(srgb.height * scale))
                    resized = srgb.resize((nw, nh), Image.Resampling.LANCZOS)
                    x_off = 48 + (avail_w - nw) // 2
                    im.paste(resized, (x_off, y))
                    y += nh + 18
            except Exception:  # noqa: BLE001
                continue
        pages.append(im)
        page_texts.append(e_txt)

    # Encode all pages at progressively lower quality / scale until <= max_bytes (NEVER dropping pages)
    ladder = [
        (1.00, 82),
        (0.90, 72),
        (0.80, 62),
        (0.70, 52),
        (0.60, 42),
        (0.50, 32),
        (0.42, 24),
        (0.35, 18),
    ]
    for scale, quality in ladder:
        encoded: list[tuple[bytes, int, int]] = []
        for pg in pages:
            cur = pg
            if scale < 0.999:
                nw = max(320, int(pg.width * scale))
                nh = max(440, int(pg.height * scale))
                cur = pg.resize((nw, nh), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            cur.save(buf, format="JPEG", quality=quality, optimize=True)
            encoded.append((buf.getvalue(), cur.width, cur.height))
        _write_jpeg_pages_pdf(out_path, encoded, page_texts=page_texts, has_letter_page=has_letter_page)
        if out_path.stat().st_size <= max_bytes:
            return out_path
    return out_path


# ---- YouTube Studio navigation and reading helpers --------------------------------------------------

def _verify_youtube_studio_channel(
    page: Any,
    expected_channel_id: str | None,
    evidence_dir: Path,
) -> None:
    """Open Studio home for the expected channel and verify login, challenge, and channel identity."""
    start_url = f"{yt.STUDIO_URL}/channel/{expected_channel_id}" if expected_channel_id else f"{yt.STUDIO_URL}/"
    try:
        page.goto(start_url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as exc:  # noqa: BLE001
        raise AppealReadError("studio_navigation_failed", repr(exc)) from exc
    B.pause(1.8, 3.0)
    try:
        yt.settle_signin_prompt(page, start_url)
        B.ensure_clear(page, "youtube", evidence_dir, "appeal-studio-open")
        yt.ensure_channel(page, expected_channel_id, evidence_dir)
    except B.BlockedError as exc:
        raise AppealReadError("security_check", str(exc)) from exc
    except yt.WrongYouTubeChannelError as exc:
        raise AppealReadError("wrong_channel", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise AppealReadError("channel_check_failed", repr(exc)) from exc


_WRONG_PERIOD_RE = re.compile(r"\b(?:last|past)\s+\d+\s+days\b", re.I)
_SINCE_PUBLISHED_RE = re.compile(r"\bsince\s+published\b", re.I)
_PERIOD_TRIGGER_RE = re.compile(
    r"\b(?:(?:last|past)\s+\d+\s+days|lifetime|date\s+range|custom)\b",
    re.I,
)


def _studio_period_state(page: Any) -> tuple[bool, str]:
    """Inspect the live Studio page and return (is_since_published, observed_label)."""
    wrong_labels: list[str] = []
    saw_since_published = False

    # 1. Check explicit "Since published" button/chip state if visible
    try:
        btn = page.get_by_role("button", name=_SINCE_PUBLISHED_RE).first
        if btn.count() > 0 and btn.is_visible(timeout=600):
            aria_pressed = (btn.get_attribute("aria-pressed") or "").strip().lower()
            aria_selected = (btn.get_attribute("aria-selected") or "").strip().lower()
            if aria_pressed == "false" or aria_selected == "false":
                return False, "Since published button is not selected"
            saw_since_published = True
    except Exception:  # noqa: BLE001
        pass

    # 2. Check visible period dropdown triggers and labels
    for sel in (
        "#period-dropdown",
        "#period-label",
        "[aria-haspopup='listbox']",
        "[aria-haspopup='menu']",
        "ytcp-dropdown-trigger",
        "yta-time-picker",
    ):
        try:
            locs = page.locator(sel)
            cnt = min(locs.count(), 6)
            for i in range(cnt):
                loc = locs.nth(i)
                if not loc.is_visible(timeout=400):
                    continue
                txt = " ".join((loc.inner_text(timeout=1_000) or "").split())
                if not txt:
                    continue
                if _WRONG_PERIOD_RE.search(txt):
                    wrong_labels.append(txt[:80])
                elif _SINCE_PUBLISHED_RE.search(txt):
                    saw_since_published = True
        except Exception:  # noqa: BLE001
            continue

    if wrong_labels:
        return False, wrong_labels[0]

    # 3. Check visible headings and page text for wrong period or confirmed "Since published"
    try:
        headings = page.locator("h1, h2, h3")
        for i in range(min(headings.count(), 8)):
            h = headings.nth(i)
            if not h.is_visible(timeout=300):
                continue
            htxt = " ".join((h.inner_text(timeout=1_000) or "").split())
            if _WRONG_PERIOD_RE.search(htxt):
                return False, htxt[:80]
            if _SINCE_PUBLISHED_RE.search(htxt):
                saw_since_published = True
    except Exception:  # noqa: BLE001
        pass

    if saw_since_published:
        return True, "Since published"

    try:
        body_txt = page.locator("body").inner_text(timeout=2_500)
    except Exception:  # noqa: BLE001
        body_txt = ""
    m_wrong = _WRONG_PERIOD_RE.search(body_txt)
    if m_wrong:
        return False, m_wrong.group(0)
    if _SINCE_PUBLISHED_RE.search(body_txt):
        return True, "Since published"
    return False, "period not confirmed as Since published"


def _click_since_published_if_needed(page: Any) -> None:
    """Switch YouTube Studio analytics to 'Since published' (button or dropdown) and verify it took effect."""
    ok, observed = _studio_period_state(page)
    if ok:
        return

    # Attempt 1: direct visible "Since published" button/chip
    try:
        btn = page.get_by_role("button", name=_SINCE_PUBLISHED_RE).first
        if btn.count() > 0 and btn.is_visible(timeout=1_200):
            B.human_click(page, btn, timeout=4_000)
            B.pause(0.8, 1.5)
            ok, observed = _studio_period_state(page)
            if ok:
                return
    except Exception:  # noqa: BLE001
        pass

    # Attempt 2: open period dropdown (e.g. "Last 28 days") and select "Since published"
    trigger_clicked = False
    trigger_candidates: list[Any] = []
    for sel in (
        "#period-dropdown",
        "[aria-haspopup='listbox']",
        "[aria-haspopup='menu']",
        "ytcp-dropdown-trigger",
        "yta-time-picker",
    ):
        try:
            locs = page.locator(sel)
            for i in range(min(locs.count(), 5)):
                loc = locs.nth(i)
                if loc.is_visible(timeout=400):
                    txt = (loc.inner_text(timeout=1_000) or "").strip()
                    if _PERIOD_TRIGGER_RE.search(txt) or (txt and not _SINCE_PUBLISHED_RE.search(txt)):
                        trigger_candidates.append(loc)
        except Exception:  # noqa: BLE001
            continue
    try:
        btn_trig = page.get_by_role("button", name=_PERIOD_TRIGGER_RE).first
        if btn_trig.count() > 0 and btn_trig.is_visible(timeout=600):
            trigger_candidates.append(btn_trig)
    except Exception:  # noqa: BLE001
        pass

    for trig in trigger_candidates:
        try:
            B.human_click(page, trig, timeout=4_000)
            B.pause(0.4, 0.8)
            trigger_clicked = True
        except Exception:  # noqa: BLE001
            continue

        option_clicked = False
        for opt_fn in (
            lambda: page.get_by_role("option", name=_SINCE_PUBLISHED_RE).first,
            lambda: page.get_by_role("menuitem", name=_SINCE_PUBLISHED_RE).first,
            lambda: page.locator("tp-yt-paper-item:has-text('Since published')").first,
            lambda: page.get_by_text(re.compile(r"^\s*since\s+published\s*$", re.I)).first,
        ):
            try:
                opt = opt_fn()
                if opt.count() > 0 and opt.is_visible(timeout=1_200):
                    B.human_click(page, opt, timeout=4_000)
                    B.pause(0.8, 1.5)
                    option_clicked = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if option_clicked:
            break

    # Final verification: wait briefly for UI re-render, then require "Since published"
    deadline = time.monotonic() + 3.0
    while True:
        ok, observed = _studio_period_state(page)
        if ok:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.3)

    raise AppealReadError(
        "wrong_period",
        f"YouTube Studio period could not be switched to 'Since published' (page shows: {observed}; dropdown_opened={trigger_clicked})",
    )


def _wait_for_tab_text(page: Any, markers: tuple[str, ...], *, timeout_s: float = 16.0) -> str:
    """Wait until YouTube Studio analytics text settles and contains expected tab markers."""
    deadline = time.monotonic() + timeout_s
    last_text = ""
    while time.monotonic() < deadline:
        try:
            txt = page.locator("body").inner_text(timeout=4_000)
        except Exception:  # noqa: BLE001
            txt = ""
        if txt:
            last_text = txt
            low = txt.lower()
            if any(m in low for m in markers) and len(txt) > 120:
                return txt
        time.sleep(0.75)
    return last_text


def _click_or_goto_tab(
    page: Any,
    video_id: str,
    tab_slug: str,
    tab_label: str,
    *,
    prefer_click: bool = True,
) -> None:
    """Navigate to an analytics tab, preferring in-page tab clicks to avoid white flashes."""
    if prefer_click:
        for locator_fn in (
            lambda: page.get_by_role("tab", name=re.compile(rf"^\s*{re.escape(tab_label)}\s*$", re.I)).first,
            lambda: page.locator(f"tp-yt-paper-tab:has-text('{tab_label}')").first,
        ):
            try:
                loc = locator_fn()
                if loc.is_visible(timeout=2_500):
                    B.human_click(page, loc, timeout=6_000)
                    B.pause(1.2, 2.2)
                    return
            except Exception:  # noqa: BLE001
                continue
    page.goto(_yt_analytics_url(video_id, tab_slug), wait_until="domcontentloaded", timeout=45_000)
    B.pause(1.8, 3.0)


def _scroll_main_pane(page: Any, delta_y: int) -> None:
    """Gently scroll the YouTube Studio analytics scroll container (or page window)."""
    try:
        page.evaluate(
            """(dy) => {
                const candidates = [
                    document.querySelector('#main-container'),
                    document.querySelector('yta-entity-page #content'),
                    document.querySelector('main'),
                    document.scrollingElement,
                ].filter(Boolean);
                for (const el of candidates) {
                    if (el.scrollHeight > el.clientHeight + 20) {
                        el.scrollTop = Math.max(0, el.scrollTop + dy);
                        return;
                    }
                }
                window.scrollBy(0, dy);
            }""",
            delta_y,
        )
    except Exception:  # noqa: BLE001
        try:
            page.mouse.wheel(0, delta_y)
        except Exception:  # noqa: BLE001
            pass


def _read_single_yt_video_on_page(
    page: Any,
    video_id: str,
    shots_dir: Path,
    *,
    prefix: str,
    evidence_dir: Path,
    expected_channel_id: str | None = None,
    screencast: _StudioScreencast | None = None,
) -> dict[str, Any]:
    """Read Overview, Reach, Engagement, and Audience for one video on an already-open Studio page."""
    from . import appeal as appeal_mod

    shots_dir.mkdir(parents=True, exist_ok=True)
    # Guard: never open a public watch URL
    overview_url = _yt_analytics_url(video_id, "tab-overview")
    if "youtube.com/watch" in overview_url or "youtube.com/shorts" in overview_url:
        raise AppealReadError("forbidden_public_url", overview_url)

    page.goto(overview_url, wait_until="domcontentloaded", timeout=45_000)
    B.pause(2.0, 3.2)
    try:
        B.ensure_clear(page, "youtube", evidence_dir, f"appeal-yt-{video_id}")
    except B.BlockedError as exc:
        raise AppealReadError("security_check", str(exc)) from exc

    # Verify Studio did not show permission denied or wrong channel
    cur_url = str(getattr(page, "url", "") or "")
    body_check = _wait_for_tab_text(page, YT_ANALYTICS_TABS[0][3], timeout_s=14.0)
    if yt.PERMISSION_DENIED_RE.search(body_check):
        raise AppealReadError("wrong_channel", f"permission denied on {cur_url[:180]}")
    actual_ch = yt.studio_channel_id(cur_url)
    if expected_channel_id and actual_ch and actual_ch != expected_channel_id:
        raise AppealReadError("wrong_channel", f"expected {expected_channel_id}, got {actual_ch}")

    _click_since_published_if_needed(page)

    # Start the uncut recording once the first page has settled so frame 1 is real content
    if screencast is not None:
        screencast.start()

    tab_texts: dict[str, str] = {}
    tab_shots: dict[str, Path] = {}
    for idx, (tab_key, tab_slug, tab_label, markers) in enumerate(YT_ANALYTICS_TABS):
        if idx > 0:
            _click_or_goto_tab(page, video_id, tab_slug, tab_label, prefer_click=True)
            try:
                B.ensure_clear(page, "youtube", evidence_dir, f"appeal-yt-{video_id}-{tab_key}")
            except B.BlockedError as exc:
                raise AppealReadError("security_check", str(exc)) from exc
            _click_since_published_if_needed(page)
        txt = _wait_for_tab_text(page, markers, timeout_s=14.0)
        tab_texts[tab_key] = txt
        # Scroll to top for primary tab shot
        _scroll_main_pane(page, -4000)
        B.pause(0.8, 1.4)
        shot_path = take_non_blank_screenshot(page, shots_dir / f"{prefix}_{tab_key}.png")
        if shot_path is not None:
            tab_shots[tab_key] = shot_path
        # Scroll gently down on Audience / Reach so lower cards (geographies / search terms) are visible in video
        if tab_key in ("reach", "audience", "engagement"):
            _scroll_main_pane(page, 550)
            B.pause(1.0, 1.8)
            if tab_key == "audience":
                lower_shot = take_non_blank_screenshot(page, shots_dir / f"{prefix}_{tab_key}_lower.png")
                if lower_shot is not None:
                    tab_shots[f"{tab_key}_lower"] = lower_shot
            _scroll_main_pane(page, -4000)

    bundle = appeal_mod.parse_yt_studio_bundle(
        overview=tab_texts.get("overview", ""),
        reach=tab_texts.get("reach", ""),
        engagement=tab_texts.get("engagement", ""),
        audience=tab_texts.get("audience", ""),
    )
    # Prefer the 3 sharpest distinct screenshots for the rejected clip: Reach/Traffic, Engagement, Audience
    ordered_shots: list[Path] = []
    for k in ("reach", "engagement", "audience_lower", "audience", "overview"):
        p = tab_shots.get(k)
        if p is not None and p not in ordered_shots:
            ordered_shots.append(p)
    bundle["screenshots"] = [str(p) for p in ordered_shots]
    bundle["pictures"] = [str(p) for p in ordered_shots[:3]]
    bundle["tabs_read"] = [k for k, t in tab_texts.items() if t and len(t) > 80]
    bundle["read_at"] = iso(_aware_utc(None))
    return bundle


def read_youtube_clip_studio(
    conn: Any,
    cfg: Config,
    sub_ctx: dict[str, Any],
    pack_dir: Path,
    *,
    now: datetime | None = None,
    lock_wait_s: float = BRIEF_LOCK_WAIT_S,
) -> dict[str, Any]:
    """Read YouTube Studio Overview/Reach/Engagement/Audience (Since published) for one clip."""
    acct_id = str(sub_ctx.get("account_id") or "")
    acct = _find_account(cfg, acct_id)
    if acct is None or not getattr(acct, "profile_dir", None):
        raise AppealReadError("missing_account_profile", f"account {acct_id!r} has no configured profile_dir")

    due_soon, _slot, reason = post_due_within(conn, cfg, acct_id, now)
    if due_soon:
        raise AppealReadDeferred("post_due_soon", reason)

    video_id = _extract_yt_video_id(sub_ctx.get("platform_post_id") or sub_ctx.get("post_id"), sub_ctx.get("post_url"))
    if not video_id:
        raise AppealReadError("missing_video_id", f"submission {sub_ctx.get('submission_id')} has no YouTube video id")

    ev_dir = Path(pack_dir) / "read_evidence"
    shots_dir = Path(pack_dir) / "shots"
    brief_cfg = _BriefLockCfg(cfg, timeout_s=lock_wait_s)
    try:
        with B.browser_locks(cfg.home, acct_id, wait_seconds=lock_wait_s):
            with B.open_profile(acct.profile_dir, proxy=getattr(acct, "proxy", None), cfg=brief_cfg) as (_ctx, page):
                _verify_youtube_studio_channel(page, getattr(acct, "channel_id", None), ev_dir)
                return _read_single_yt_video_on_page(
                    page,
                    video_id,
                    shots_dir,
                    prefix=f"rejected_{video_id}",
                    evidence_dir=ev_dir,
                    expected_channel_id=getattr(acct, "channel_id", None),
                )
    except (B.LockBusy, B.ProfileBusy) as exc:
        raise AppealReadDeferred("profile_busy", str(exc)) from exc
    except (AppealReadError, AppealReadDeferred):
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppealReadError("youtube_studio_read_failed", repr(exc)) from exc


def read_youtube_appeal_bundle(
    conn: Any,
    cfg: Config,
    sub_ctx: dict[str, Any],
    pack_dir: Path,
    *,
    all_clips_from_db: list[dict[str, Any]],
    record_video: bool = True,
    now: datetime | None = None,
    lock_wait_s: float = BRIEF_LOCK_WAIT_S,
) -> dict[str, Any]:
    """Read the rejected clip + every published clip of ours on that campaign & account + uncut MP4
    in ONE browser session under the account's profile lock (brief wait, 15-min pre-post guard).
    """
    acct_id = str(sub_ctx.get("account_id") or "")
    acct = _find_account(cfg, acct_id)
    if acct is None or not getattr(acct, "profile_dir", None):
        raise AppealReadError("missing_account_profile", f"account {acct_id!r} has no configured profile_dir")

    due_soon, _slot, reason = post_due_within(conn, cfg, acct_id, now)
    if due_soon:
        raise AppealReadDeferred("post_due_soon", reason)

    rejected_vid = _extract_yt_video_id(sub_ctx.get("platform_post_id") or sub_ctx.get("post_id"), sub_ctx.get("post_url"))
    if not rejected_vid:
        raise AppealReadError("missing_video_id", f"submission {sub_ctx.get('submission_id')} has no YouTube video id")

    # Build ordered list with rejected clip first, followed by every other published clip on that campaign & account
    ordered_clips: list[dict[str, Any]] = []
    seen_vids: set[str] = set()
    rejected_item: dict[str, Any] | None = None
    for item in all_clips_from_db:
        vid = _extract_yt_video_id(item.get("post_id"), item.get("post_url"))
        copy_item = dict(item)
        if vid:
            copy_item["video_id"] = vid
        if item.get("submission_id") == sub_ctx.get("submission_id") or (vid and vid == rejected_vid):
            rejected_item = copy_item
            seen_vids.add(vid or rejected_vid)
    if rejected_item is None:
        rejected_item = {
            "submission_id": sub_ctx.get("submission_id"),
            "campaign_title": sub_ctx.get("campaign_title") or "",
            "account_id": acct_id,
            "post_id": rejected_vid,
            "video_id": rejected_vid,
            "post_url": sub_ctx.get("post_url") or "",
            "posted_at": sub_ctx.get("posted_at") or "",
            "title": sub_ctx.get("clip_title") or "",
            "cr_status": "rejected",
        }
        seen_vids.add(rejected_vid)
    ordered_clips.append(rejected_item)

    for item in all_clips_from_db:
        vid = _extract_yt_video_id(item.get("post_id"), item.get("post_url"))
        if vid and vid in seen_vids:
            continue
        if item.get("submission_id") == sub_ctx.get("submission_id"):
            continue
        copy_item = dict(item)
        if vid:
            copy_item["video_id"] = vid
            seen_vids.add(vid)
        ordered_clips.append(copy_item)

    pack_dir = Path(pack_dir)
    ev_dir = pack_dir / "read_evidence"
    shots_dir = pack_dir / "shots"
    brief_cfg = _BriefLockCfg(cfg, timeout_s=lock_wait_s)

    rejected_studio: dict[str, Any] = {}
    recording_path: Path | None = None
    recording_check: dict[str, Any] = {}

    try:
        with B.browser_locks(cfg.home, acct_id, wait_seconds=lock_wait_s):
            with B.open_profile(acct.profile_dir, proxy=getattr(acct, "proxy", None), cfg=brief_cfg) as (ctx, page):
                _verify_youtube_studio_channel(page, getattr(acct, "channel_id", None), ev_dir)
                screencast = _StudioScreencast(ctx, page, pack_dir) if record_video else None
                try:
                    for idx, item in enumerate(ordered_clips, start=1):
                        vid = str(item.get("video_id") or "")
                        if not vid:
                            item["read_error"] = "missing YouTube video id"
                            continue
                        is_rejected = idx == 1
                        prefix = f"clip_{idx:02d}_{vid}"
                        try:
                            data = _read_single_yt_video_on_page(
                                page,
                                vid,
                                shots_dir,
                                prefix=prefix,
                                evidence_dir=ev_dir,
                                expected_channel_id=getattr(acct, "channel_id", None),
                                screencast=screencast if is_rejected else None,
                            )
                            for k, v in data.items():
                                if v is not None:
                                    item[k] = v
                            if is_rejected:
                                rejected_studio = dict(data)
                        except AppealReadError as exc:
                            # Security check or wrong channel aborts the whole read immediately!
                            if exc.kind in ("security_check", "wrong_channel", "forbidden_public_url"):
                                raise
                            if is_rejected:
                                raise
                            item["read_error"] = str(exc)
                        except Exception as exc:  # noqa: BLE001
                            if is_rejected:
                                raise AppealReadError("rejected_clip_read_failed", repr(exc)) from exc
                            item["read_error"] = repr(exc)
                        if idx < len(ordered_clips):
                            B.pause(1.6, 3.2)
                finally:
                    if screencast is not None:
                        rec_mp4, rec_chk = screencast.stop_and_encode(pack_dir / "studio_walkthrough.mp4")
                        recording_check = rec_chk
                        if rec_mp4 is not None:
                            checked = int(rec_chk.get("total_1fps_frames") or 0) > 0
                            if checked and float(rec_chk.get("empty_pct") or 0.0) <= MAX_RECORDING_BLANK_PCT:
                                recording_path = rec_mp4
                            else:
                                recording_check["dropped_reason"] = (
                                    f"too many blank frames ({rec_chk.get('empty_pct')}% > {MAX_RECORDING_BLANK_PCT}%)"
                                    if checked else "the frames could not be checked"
                                )
                                try:
                                    rec_mp4.unlink()
                                except OSError:
                                    pass
    except (B.LockBusy, B.ProfileBusy) as exc:
        raise AppealReadDeferred("profile_busy", str(exc)) from exc
    except (AppealReadError, AppealReadDeferred):
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppealReadError("youtube_bundle_failed", repr(exc)) from exc

    if recording_check:
        try:
            (pack_dir / "recording_check.json").write_text(
                json.dumps(recording_check, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

    out = dict(rejected_studio)
    out["all_clips"] = ordered_clips
    if recording_path is not None:
        out["recording"] = str(recording_path)
    out["recording_check"] = recording_check
    return out


def read_all_campaign_clips_studio(
    conn: Any,
    cfg: Config,
    campaign_id: str,
    account_id: str,
    pack_dir: Path,
    *,
    clips_from_db: list[dict[str, Any]],
    now: datetime | None = None,
    lock_wait_s: float = BRIEF_LOCK_WAIT_S,
) -> list[dict[str, Any]]:
    """Standalone multi-clip Studio reader for all published clips on `(campaign_id, account_id)`."""
    if not clips_from_db:
        return []
    first = clips_from_db[0]
    sub_ctx = {
        "submission_id": first.get("submission_id") or "",
        "campaign_id": campaign_id,
        "campaign_title": first.get("campaign_title") or "",
        "account_id": account_id,
        "post_id": first.get("post_id") or "",
        "post_url": first.get("post_url") or "",
        "posted_at": first.get("posted_at") or "",
        "clip_title": first.get("title") or "",
    }
    bundle = read_youtube_appeal_bundle(
        conn,
        cfg,
        sub_ctx,
        pack_dir,
        all_clips_from_db=clips_from_db,
        record_video=False,
        now=now,
        lock_wait_s=lock_wait_s,
    )
    return list(bundle.get("all_clips") or clips_from_db)


def record_studio_walkthrough(
    conn: Any,
    cfg: Config,
    sub_ctx: dict[str, Any],
    pack_dir: Path,
    *,
    clips_from_db: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    lock_wait_s: float = BRIEF_LOCK_WAIT_S,
) -> Path | None:
    """Record one uncut MP4 walkthrough (< 45 MB) of the Studio pages for this campaign & account."""
    bundle = read_youtube_appeal_bundle(
        conn,
        cfg,
        sub_ctx,
        pack_dir,
        all_clips_from_db=list(clips_from_db or []),
        record_video=True,
        now=now,
        lock_wait_s=lock_wait_s,
    )
    rec = bundle.get("recording")
    return Path(rec) if rec and Path(rec).is_file() else None


# ---- Instagram Professional Dashboard reader (missing stays missing, never guessed) -----------------

def parse_instagram_dashboard_text(text: str) -> dict[str, Any]:
    """Parse measured numbers from Instagram Professional Dashboard / Insights text.

    Any field not explicitly shown is omitted (and listed in `missing_fields`), never guessed.
    """
    from . import appeal as appeal_mod

    raw = str(text or "")
    out: dict[str, Any] = {}

    patterns = (
        ("accounts_reached", r"accounts\s+reached\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("accounts_engaged", r"accounts\s+engaged\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("views", r"\b(?:views|plays)\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("likes", r"\blikes\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("comments", r"\bcomments\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("shares", r"\bshares\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("saves", r"\bsaves\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
        ("followers_gained", r"total\s+followers\s*[:\n\r\s]+([\d,.]+[KMBkmb]?)"),
    )
    for field, pat in patterns:
        m = re.search(pat, raw, re.I)
        if m:
            val = appeal_mod._parse_compact_number(m.group(1))
            if val is not None:
                out[field] = int(round(val))

    expected_fields = ("views", "likes", "comments", "accounts_reached", "accounts_engaged")
    missing = [f for f in expected_fields if out.get(f) is None]
    # The dashboard adds up the whole account, so its numbers must never stand for the numbers of one clip.
    out = {k if k.startswith("account") else f"account_{k}": v for k, v in out.items()}
    out["missing_fields"] = missing
    out["dashboard_summary"] = raw[:1200].strip() if raw.strip() else ""
    return out


def _wait_for_handle(page: Any, handle: str, timeout_ms: int = 10_000) -> int:
    """How many links to our own profile the page shows, after giving the menu time to appear."""
    links = page.locator(f'a[href="/{handle}/"]')
    try:
        links.first.wait_for(state="attached", timeout=timeout_ms)
        return int(links.count())
    except Exception:  # noqa: BLE001
        return 0


def read_instagram_insights(
    conn: Any,
    cfg: Config,
    sub_ctx: dict[str, Any],
    pack_dir: Path,
    *,
    now: datetime | None = None,
    lock_wait_s: float = BRIEF_LOCK_WAIT_S,
) -> dict[str, Any]:
    """Read Instagram Professional Dashboard & account insights without opening public reel URLs.

    Missing metrics are reported as missing (`None` / `missing_fields`), never guessed.
    """
    acct_id = str(sub_ctx.get("account_id") or "")
    acct = _find_account(cfg, acct_id)
    if acct is None or not getattr(acct, "profile_dir", None):
        raise AppealReadError("missing_account_profile", f"account {acct_id!r} has no configured profile_dir")

    due_soon, _slot, reason = post_due_within(conn, cfg, acct_id, now)
    if due_soon:
        raise AppealReadDeferred("post_due_soon", reason)

    pack_dir = Path(pack_dir)
    ev_dir = pack_dir / "read_evidence"
    shots_dir = pack_dir / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    brief_cfg = _BriefLockCfg(cfg, timeout_s=lock_wait_s)
    expected_handle = str(getattr(acct, "handle", "") or "").lstrip("@").strip().lower()

    try:
        with B.browser_locks(cfg.home, acct_id, wait_seconds=lock_wait_s):
            with B.open_profile(acct.profile_dir, proxy=getattr(acct, "proxy", None), cfg=brief_cfg) as (_ctx, page):
                page.goto(IG_HOME_URL, wait_until="domcontentloaded", timeout=45_000)
                B.pause(2.0, 3.2)
                try:
                    B.ensure_clear(page, "instagram", ev_dir, "appeal-ig-home")
                except B.BlockedError as exc:
                    raise AppealReadError("security_check", str(exc)) from exc

                # Check login state and expected handle (never open public /reel/ watch pages)
                if expected_handle:
                    try:
                        profile_links = page.locator(f'a[href="/{expected_handle}/"]').count()
                    except Exception:  # noqa: BLE001
                        profile_links = 0
                    if profile_links == 0:
                        profile_links = _wait_for_handle(page, expected_handle)
                    if profile_links == 0:
                        # Check if logged into a different profile handle in the left nav
                        try:
                            nav_text = page.locator("nav").inner_text(timeout=3_000).lower()
                        except Exception:  # noqa: BLE001
                            nav_text = ""
                        if "log in" in nav_text and "profile" not in nav_text:
                            raise AppealReadError("login_required", "Instagram profile is not logged in")
                        raise AppealReadError("wrong_channel", f"the page does not show @{expected_handle} as the signed-in account")

                # Open Professional Dashboard (read-only insights, no public watch page view)
                page.goto(IG_PRO_DASHBOARD_URL, wait_until="domcontentloaded", timeout=45_000)
                B.pause(2.5, 4.0)
                try:
                    B.ensure_clear(page, "instagram", ev_dir, "appeal-ig-dashboard")
                except B.BlockedError as exc:
                    raise AppealReadError("security_check", str(exc)) from exc

                try:
                    dash_text = page.locator("body").inner_text(timeout=6_000)
                except Exception:  # noqa: BLE001
                    dash_text = ""

                pics: list[str] = []
                shot = take_non_blank_screenshot(page, shots_dir / "ig_professional_dashboard.png")
                if shot is not None:
                    pics.append(str(shot))

                parsed = parse_instagram_dashboard_text(dash_text)
                parsed["pictures"] = pics
                parsed["screenshots"] = pics
                parsed["platform"] = "instagram"
                parsed["read_at"] = iso(_aware_utc(now))
                return parsed
    except (B.LockBusy, B.ProfileBusy) as exc:
        raise AppealReadDeferred("profile_busy", str(exc)) from exc
    except (AppealReadError, AppealReadDeferred):
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppealReadError("instagram_read_failed", repr(exc)) from exc


# ---- Content Rewards Support outcome reader ---------------------------------------------------------

_WON_DECISION_RE = re.compile(
    r"\b(?:appeal\s+(?:approved|accepted|won|granted)|rejection\s+(?:overturned|reversed)|"
    r"clip\s+(?:reinstated|approved)|payout\s+(?:restored|approved)|phase\s*[\n:]\s*approved)\b",
    re.I,
)
_LOST_DECISION_RE = re.compile(
    r"\b(?:appeal\s+(?:denied|rejected|declined|closed|lost)|rejection\s+(?:upheld|stands|confirmed)|"
    r"decision\s+(?:stands|upheld|final)|remains\s+rejected|not\s+overturned)\b",
    re.I,
)


def parse_support_outcome_text(text: str) -> dict[str, Any]:
    """Classify a Content Rewards Support case page text into `won`, `lost`, or `pending` + decision text."""
    from . import appeal as appeal_mod

    raw = str(text or "").strip()
    details = appeal_mod.parse_support_clip_details(raw)
    outcome = "pending"
    reason = ""

    # Extract concise decision lines (skipping the left sidebar chrome)
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    body_lines: list[str] = []
    started = False
    for ln in lines:
        if ln.lower() in ("content rewards support", "think this rejection is wrong?", "your clip was rejected"):
            started = True
        if started:
            body_lines.append(ln)
    decision_blob = "\n".join(body_lines) if body_lines else raw

    if _WON_DECISION_RE.search(decision_blob):
        outcome = "won"
    elif _LOST_DECISION_RE.search(decision_blob):
        outcome = "lost"
    else:
        phase = str(details.get("phase") or "").strip().lower()
        if phase == "approved":
            outcome = "won"
        else:
            outcome = "pending"

    # Pull the most relevant sentence/line containing the decision wording
    for ln in body_lines or lines:
        if _WON_DECISION_RE.search(ln) or _LOST_DECISION_RE.search(ln):
            reason = ln[:400]
            break
    if not reason and outcome != "pending":
        reason = " ".join((body_lines or lines)[:6])[:400]

    return {
        "outcome": outcome,
        "reason": reason,
        "case_id": details.get("case_id"),
        "reviewer": details.get("reviewer"),
        "phase": details.get("phase"),
    }


def _parse_support_date(raw: Any) -> Any:
    """Parse a short Support date (e.g. 12/27/26 or ISO timestamp) to a date object, or None."""
    s = str(raw or "").strip()
    if not s:
        return None
    if "T" in s or re.match(r"^\d{4}-\d{2}-\d{2}", s):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                return datetime.strptime(s[:10], "%Y-%m-%d").date()
            except ValueError:
                return None
    for fmt in ("%m/%d/%y", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _read_support_detail_text(page: Any) -> str:
    """Read text strictly from the opened Support case detail panel when present."""
    for selector in ("#case-detail", "#main", "main"):
        try:
            loc = page.locator(selector).first
            if loc.count() > 0 and loc.is_visible(timeout=800):
                txt = loc.inner_text(timeout=3_000)
                low = txt.lower()
                if "case id" in low or "clip details" in low or "phase" in low or "decision" in low:
                    return txt
        except Exception:  # noqa: BLE001
            continue
    try:
        return page.locator("body").inner_text(timeout=5_000)
    except Exception:  # noqa: BLE001
        return ""


def _collect_support_case_candidates(
    page: Any,
    camp_title: str,
    known_ids: set[str],
    *,
    max_items: int = 25,
) -> list[tuple[Any, str]]:
    """Return clickable case-list items in the active Support tab, prioritizing known IDs and campaign title."""
    entries: list[tuple[int, Any, str]] = []
    seen_sigs: set[str] = set()

    def _add_locator(loc: Any) -> None:
        try:
            if not loc.is_visible(timeout=500):
                return
            in_detail = False
            try:
                in_detail = bool(loc.evaluate("el => Boolean(el.closest('#case-detail'))"))
            except Exception:  # noqa: BLE001
                in_detail = False
            if in_detail:
                return
            txt = (loc.inner_text(timeout=1_000) or "").strip()
        except Exception:  # noqa: BLE001
            return
        if not txt:
            return
        sig = " ".join(txt.lower().split())[:160]
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)
        low = txt.lower()
        prio = 2
        if any(kid in low for kid in known_ids):
            prio = 0
        elif camp_title and camp_title.lower() in low:
            prio = 1
        entries.append((prio, loc, txt))

    for sel in ("#case-list .case-item", ".case-item"):
        try:
            rows = page.locator(sel)
            cnt = min(rows.count(), max_items)
            for i in range(cnt):
                _add_locator(rows.nth(i))
        except Exception:  # noqa: BLE001
            continue
        if entries:
            break

    if not entries:
        for kid in sorted(known_ids):
            try:
                rows = page.get_by_text(re.compile(re.escape(kid), re.I))
                cnt = min(rows.count(), max_items)
                for i in range(cnt):
                    _add_locator(rows.nth(i))
            except Exception:  # noqa: BLE001
                continue
        if camp_title:
            try:
                rows = page.get_by_text(camp_title, exact=False)
                cnt = min(rows.count(), max_items)
                for i in range(cnt):
                    _add_locator(rows.nth(i))
            except Exception:  # noqa: BLE001
                pass
        if not entries:
            for sel in ("#sidebar [role='listitem']", "#sidebar button", "[role='listitem']"):
                try:
                    rows = page.locator(sel)
                    cnt = min(rows.count(), max_items)
                    for i in range(cnt):
                        _add_locator(rows.nth(i))
                except Exception:  # noqa: BLE001
                    continue
                if entries:
                    break

    entries.sort(key=lambda item: item[0])
    return [(loc, txt) for _, loc, txt in entries[:max_items]]


def _match_waiting_new_case(
    combined_text: str,
    detail_text: str,
    parsed: dict[str, Any],
    appeal_ctx: dict[str, Any],
    other_ids: set[str],
) -> tuple[bool, int]:
    """Check whether an opened Waiting case unambiguously matches a newly assigned appeal case ID."""
    from . import appeal as appeal_mod

    opened_id = str(parsed.get("case_id") or "").strip().lstrip("#").lower()
    if not opened_id or opened_id in other_ids:
        return False, 0
    if parsed.get("outcome") in ("won", "lost"):
        return False, 0

    details = appeal_mod.parse_support_clip_details(detail_text)
    appealed_raw = str(details.get("appealed") or "").strip()
    phase_low = str(parsed.get("phase") or details.get("phase") or "").strip().lower()
    low_comb = combined_text.lower()
    low_det = detail_text.lower()

    is_in_review = (
        (bool(appealed_raw) and appealed_raw.lower() != "not yet")
        or ("review" in phase_low)
        or ("appeal" in phase_low)
        or ("wait" in phase_low)
        or ("appeal sent" in low_det)
        or ("in review" in low_det)
    )
    if not is_in_review:
        return False, 0

    camp_title = str(appeal_ctx.get("campaign_title") or "").strip()
    if camp_title and camp_title.lower() not in low_comb:
        return False, 0

    score = 1
    rej_note = str(appeal_ctx.get("rejection_note") or "").strip()
    if rej_note:
        norm_note = " ".join(rej_note.lower().split())
        norm_det = " ".join(low_det.split())
        if norm_note in norm_det:
            score += 3
        elif "rejection reason" in norm_det:
            lines = [ln.strip() for ln in detail_text.splitlines() if ln.strip()]
            for idx, ln in enumerate(lines):
                if ln.lower() == "rejection reason" and idx + 1 < len(lines):
                    page_reason = " ".join(lines[idx + 1].lower().split())
                    if page_reason and page_reason not in norm_note and norm_note not in page_reason:
                        return False, 0

    rej_dt = _parse_support_date(appeal_ctx.get("rejected_at"))
    page_rej_dt = _parse_support_date(details.get("rejected_date"))
    if rej_dt is not None and page_rej_dt is not None:
        if abs((rej_dt - page_rej_dt).days) > 1:
            return False, 0
        score += 2

    sent_dt = _parse_support_date(appeal_ctx.get("sent_at") or appeal_ctx.get("send_attempted_at"))
    page_app_dt = _parse_support_date(appealed_raw)
    if sent_dt is not None and page_app_dt is not None:
        if abs((sent_dt - page_app_dt).days) > 1:
            return False, 0
        score += 2

    clip_title = str(appeal_ctx.get("clip_title") or "").strip()
    if clip_title and clip_title.lower() in low_comb:
        score += 2

    return True, score


def read_cr_support_outcome(
    cfg: Config,
    appeal_ctx: dict[str, Any],
    *,
    lock_wait_s: float = BRIEF_LOCK_WAIT_S,
) -> dict[str, Any]:
    """Read Content Rewards Support (`Done` / `Waiting` / `Inbox`) strictly by opened case ID.

    Never reports a result for a case it did not open. When no known case ID matches in any tab
    (because Content Rewards assigns a new appeal case ID after submission), checks `Waiting`
    for an unambiguous unclaimed in-review case matching this appeal and returns its new case ID
    and phase with outcome `pending`.
    """
    from .submit import sync_cr

    cr_profile = sync_cr.resolve_cr_profile_dir(cfg)
    if cr_profile is None or not cr_profile.exists():
        for fallback_name in ("marketplace_vyro", "marketplace_contentrewards", "contentrewards"):
            cand = cfg.home / "profiles" / fallback_name
            if cand.is_dir():
                cr_profile = cand
                break
    if cr_profile is None or not cr_profile.exists():
        raise AppealReadError("no_cr_profile", "Content Rewards browser profile not found")

    sub_id = str(appeal_ctx.get("submission_id") or "")
    cr_sub_id = str(appeal_ctx.get("cr_submission_id") or "").strip()
    stored_case_id = str(appeal_ctx.get("case_id") or "").strip().lstrip("#")
    cr_sub_short = cr_sub_id[:8] if cr_sub_id else ""
    known_ids = {x.lower() for x in (stored_case_id, cr_sub_short) if x}
    camp_title = str(appeal_ctx.get("campaign_title") or "").strip()
    other_ids = {
        str(x).strip().lstrip("#").lower()
        for x in (appeal_ctx.get("other_case_ids") or [])
        if str(x).strip()
    } - known_ids

    if not known_ids and not camp_title:
        return {"outcome": "pending", "reason": "no case id to look for"}
    ev_dir = cfg.appeals_dir / (sub_id or "support") / "outcome_evidence"
    brief_cfg = _BriefLockCfg(cfg, timeout_s=lock_wait_s)

    try:
        with B.browser_locks(cfg.home, "contentrewards", wait_seconds=lock_wait_s):
            with B.open_profile(cr_profile, cfg=brief_cfg) as (_ctx, page):
                page.goto(CR_SUPPORT_URL, wait_until="domcontentloaded", timeout=45_000)
                B.pause(2.0, 3.2)
                try:
                    B.ensure_clear(page, "contentrewards", ev_dir, "appeal-cr-support")
                except B.BlockedError as exc:
                    raise AppealReadError("security_check", str(exc)) from exc

                waiting_candidates: dict[str, tuple[int, dict[str, Any]]] = {}

                def _inspect_opened(tab_name: str, item_text: str) -> dict[str, Any] | None:
                    detail_text = _read_support_detail_text(page)
                    if not detail_text.strip():
                        return None
                    parsed = parse_support_outcome_text(detail_text)
                    opened_id = str(parsed.get("case_id") or "").strip().lstrip("#").lower()
                    if not opened_id:
                        return None
                    if opened_id in known_ids:
                        return {**parsed, "tab": tab_name}
                    if tab_name == "Waiting" and opened_id not in other_ids:
                        ok_cand, score = _match_waiting_new_case(
                            f"{item_text}\n{detail_text}",
                            detail_text,
                            parsed,
                            appeal_ctx,
                            other_ids,
                        )
                        if ok_cand:
                            prev = waiting_candidates.get(opened_id)
                            if prev is None or score > prev[0]:
                                waiting_candidates[opened_id] = (
                                    score,
                                    {**parsed, "outcome": "pending", "tab": "Waiting", "matched_new_case": True},
                                )
                    return None

                for tab_name in ("Done", "Waiting", "Inbox"):
                    try:
                        tab = page.get_by_text(re.compile(rf"^{tab_name}\b", re.I)).first
                        if tab.is_visible(timeout=2_000):
                            B.human_click(page, tab, timeout=4_000)
                            B.pause(0.8, 1.4)
                    except Exception:  # noqa: BLE001
                        pass

                    candidates = _collect_support_case_candidates(page, camp_title, known_ids)
                    for loc, item_text in candidates:
                        try:
                            B.human_click(page, loc, timeout=4_000)
                            B.pause(0.5, 1.0)
                        except Exception:  # noqa: BLE001
                            continue
                        exact = _inspect_opened(tab_name, item_text)
                        if exact is not None:
                            return exact

                    if not candidates:
                        exact = _inspect_opened(tab_name, "")
                        if exact is not None:
                            return exact

                if waiting_candidates:
                    top_score = max(sc for sc, _ in waiting_candidates.values())
                    top_matches = [res for sc, res in waiting_candidates.values() if sc == top_score]
                    if len(top_matches) == 1:
                        return top_matches[0]

                return {"outcome": "pending", "reason": "", "case_id": None, "reviewer": None, "phase": None}
    except (B.LockBusy, B.ProfileBusy) as exc:
        raise AppealReadDeferred("profile_busy", str(exc)) from exc
    except (AppealReadError, AppealReadDeferred):
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppealReadError("support_outcome_read_failed", repr(exc)) from exc


# ---- Default reader factories wired into appeal.run_stage -------------------------------------------

def default_bundle_reader(
    conn: Any,
    cfg: Config,
    *,
    now: datetime | None = None,
    record_video: bool = True,
) -> Any:
    """Return a default Studio reader callable for `appeal.gather_evidence` / `appeal.run_stage`."""
    from . import appeal as appeal_mod

    def _read(sub_ctx: dict[str, Any], pack_dir: Path) -> dict[str, Any]:
        platform = str(sub_ctx.get("platform") or "").strip().lower()
        if platform == "youtube":
            camp_id = str(sub_ctx.get("campaign_id") or "")
            acct_id = str(sub_ctx.get("account_id") or "")
            clips_db = appeal_mod._collect_campaign_clips_from_db(
                conn, camp_id, acct_id, str(sub_ctx.get("campaign_title") or "")
            )
            return read_youtube_appeal_bundle(
                conn,
                cfg,
                sub_ctx,
                pack_dir,
                all_clips_from_db=clips_db,
                record_video=record_video,
                now=now,
            )
        if platform == "instagram":
            return read_instagram_insights(conn, cfg, sub_ctx, pack_dir, now=now)
        log_event(cfg, STAGE, "warn", "no default reader for platform", platform=platform)
        return {}

    return _read


def default_outcome_reader(cfg: Config) -> Any:
    """Return a default Content Rewards Support outcome reader callable for `appeal.follow_outcomes`."""

    def _read(appeal_ctx: dict[str, Any]) -> dict[str, Any]:
        return read_cr_support_outcome(cfg, appeal_ctx)

    return _read
