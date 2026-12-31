"""Subprocess hook for app-hook CLI tests (AH1 to AH14).

Active only when APP_HOOK_GUARD=1.
  - Blocks any accidental real browser launch or external network call.
  - When APP_HOOK_FAKE_UPLOAD=1: replaces ONLY the social upload boundary
    (browser.open_profile, instagram.upload_reel, youtube.upload_short,
    tiktok.upload_video, public_check / public_check_detail / check_short),
    so every rule check in appbridge, loop.post_stage, and post.post runs for real.
  - When APP_HOOK_FAKE_ADLABEL=1: keeps detached `autoclip adlabel backfill`
    strictly offline with an optional controlled delay so live background-job
    lifecycle and wipe teardown can be tested safely.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path


def _append_event(env_key: str, payload: dict) -> None:
    path_s = os.environ.get(env_key)
    if not path_s:
        return
    p = Path(path_s)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


class _DummyPage:
    url = "about:blank"

    def close(self) -> None:
        return None


class _DummyCtx:
    def close(self) -> None:
        return None


def _install_guards() -> None:
    # Block real Playwright browser launch as a hard safety fence.
    try:
        import playwright.sync_api as pw_sync  # type: ignore

        def _blocked_pw(*_a, **_k):
            raise RuntimeError("Real Playwright browser launch is blocked in app-hook tests")

        pw_sync.sync_playwright = _blocked_pw  # type: ignore[assignment]
    except Exception:
        pass


def _install_fake_upload() -> None:
    from autoclip import post as post_mod
    from autoclip.post import browser as browser_mod
    from autoclip.post import instagram as ig_mod
    from autoclip.post import tiktok as tt_mod
    from autoclip.post import youtube as yt_mod

    @contextlib.contextmanager
    def _fake_open_profile(profile_dir, *, proxy=None, headless=False, cfg=None):
        yield _DummyCtx(), _DummyPage()

    def _run_upload(platform: str, *, video: Path | str, caption: str, title: str, handle: str, mark_unknown):
        entered = os.environ.get("APP_HOOK_UPLOAD_ENTERED_FILE")
        if entered:
            ep = Path(entered)
            ep.parent.mkdir(parents=True, exist_ok=True)
            ep.write_text(str(os.getpid()), encoding="utf-8")

        if os.environ.get("APP_HOOK_MARK_UNKNOWN") == "1" and callable(mark_unknown):
            mark_unknown()

        delay_s = float(os.environ.get("APP_HOOK_UPLOAD_DELAY_S", "0") or "0")
        if delay_s > 0:
            time.sleep(delay_s)

        pid = os.getpid()
        tag = f"AH{pid}_{int(time.time() * 1000) % 1000000}"
        if platform == "instagram":
            url = f"https://www.instagram.com/reel/{tag}/"
        elif platform == "youtube":
            url = f"https://www.youtube.com/shorts/{tag}"
        else:
            clean_h = (handle or "user").lstrip("@")
            url = f"https://www.tiktok.com/@{clean_h}/video/{tag}"

        _append_event(
            "APP_HOOK_UPLOAD_EVENTS",
            {
                "platform": platform,
                "video": str(video),
                "caption": caption,
                "title": title,
                "handle": handle,
                "post_url": url,
                "post_id": tag,
                "pid": pid,
                "ts": time.time(),
            },
        )
        return browser_mod.Outcome(post_url=url, post_id=tag, notes=[])

    def _fake_ig_upload(
        ctx,
        page,
        *,
        video,
        caption,
        cover,
        expected_handle,
        evidence_dir,
        mark_unknown,
        exact=False,
    ):
        return _run_upload(
            "instagram",
            video=video,
            caption=caption,
            title="",
            handle=expected_handle,
            mark_unknown=mark_unknown,
        )

    def _fake_yt_upload(
        ctx,
        page,
        *,
        video,
        title,
        description,
        cover,
        evidence_dir,
        mark_unknown,
        altered_content=False,
        clean_checks_only=False,
        expected_channel_id=None,
        known=(),
        processing_wait_seconds=0,
        clock=None,
        sleep=None,
        paid_promotion=None,
    ):
        if callable(paid_promotion):
            paid_promotion(True)
        return _run_upload(
            "youtube",
            video=video,
            caption=description,
            title=title,
            handle=expected_channel_id or "",
            mark_unknown=mark_unknown,
        )

    def _fake_tt_upload(
        ctx,
        page,
        *,
        video_path,
        caption,
        expected_handle,
        is_paid=False,
        disclosure="branded_content",
        evidence_dir=None,
        mark_unknown=None,
        known=(),
        base_url=None,
        upload_timeout_s=120.0,
    ):
        return _run_upload(
            "tiktok",
            video=video_path,
            caption=caption,
            title="",
            handle=expected_handle,
            mark_unknown=mark_unknown,
        )

    browser_mod.open_profile = _fake_open_profile  # type: ignore[assignment]
    browser_mod.presence = lambda page, lo=0.0, hi=0.0: None  # type: ignore[assignment]
    browser_mod.pause = lambda lo=0.0, hi=0.0: None  # type: ignore[assignment]
    ig_mod.upload_reel = _fake_ig_upload  # type: ignore[assignment]
    yt_mod.upload_short = _fake_yt_upload  # type: ignore[assignment]
    tt_mod.upload_video = _fake_tt_upload  # type: ignore[assignment]
    post_mod.public_check = lambda url: True  # type: ignore[assignment]
    post_mod.public_check_detail = lambda url, *, client=None: (True, "ok")  # type: ignore[assignment]
    yt_mod.check_short = lambda video_id, *, client=None: True  # type: ignore[assignment]

    try:
        from datetime import datetime, timezone
        from autoclip import campaignstatus as cs_mod

        def _offline_read_public(campaign):
            now = datetime.now(timezone.utc)
            if getattr(campaign, "requires_pre_approval", False):
                return cs_mod.Reading(accepting=False, reason="needs draft approval", ts=now)
            if getattr(campaign, "intake_open", True) is False or getattr(campaign, "status", "joined") in ("done", "gated"):
                return cs_mod.Reading(accepting=False, reason="Campaign closed", ts=now)
            return cs_mod.Reading(accepting=True, reason="Accepting submissions", ts=now)

        cs_mod.read_public = _offline_read_public  # type: ignore[assignment]
    except Exception:
        pass


def _install_fake_adlabel() -> None:
    from autoclip import adlabel as adlabel_mod
    from autoclip.post import browser as browser_mod
    from autoclip.post import youtube as yt_mod

    @contextlib.contextmanager
    def _fake_open_profile(profile_dir, *, proxy=None, headless=False, cfg=None):
        yield _DummyCtx(), _DummyPage()

    browser_mod.open_profile = _fake_open_profile  # type: ignore[assignment]
    yt_mod.backfill_paid_promotion = lambda *a, **k: None  # type: ignore[assignment]

    real_backfill = adlabel_mod.backfill

    def _wrapped_backfill(conn, cfg, *, dry_run=False, limit=adlabel_mod.RUN_LIMIT, account=None, post=None):
        if dry_run:
            return real_backfill(conn, cfg, dry_run=True, limit=limit, account=account, post=post)
        started_file = os.environ.get("APP_HOOK_ADLABEL_STARTED_FILE")
        if started_file:
            sp = Path(started_file)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(str(os.getpid()), encoding="utf-8")
        _append_event(
            "APP_HOOK_ADLABEL_EVENTS",
            {"pid": os.getpid(), "limit": limit, "ts": time.time()},
        )
        delay_s = float(os.environ.get("APP_HOOK_ADLABEL_DELAY_S", "0") or "0")
        if delay_s > 0:
            time.sleep(delay_s)
        return []

    adlabel_mod.backfill = _wrapped_backfill  # type: ignore[assignment]


if os.environ.get("APP_HOOK_GUARD") == "1":
    _install_guards()
    if os.environ.get("APP_HOOK_FAKE_UPLOAD") == "1":
        _install_fake_upload()
    if os.environ.get("APP_HOOK_FAKE_ADLABEL") == "1":
        _install_fake_adlabel()
