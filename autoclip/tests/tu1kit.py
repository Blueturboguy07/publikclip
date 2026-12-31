"""Shared by the TU1 files (test_tu1_*.py). The rule and the fake page:

1. While the amount uploaded, as the page shows it, keeps growing between looks T apart, the bot keeps waiting and
   then posts normally once the form is ready.
2. If the amount shown did not change over a whole T, or the page shows no amount, the step fails after T (at most
   one more T) with a "did not become ready" error, evidence saved, Post never clicked.
3. No upload is waited for longer than 25 minutes in total.
4. A block or sign-in page that appears during the wait stops it at once.

The page is the local fake upload page of test_tiktok_browser_flow.py, headless, with no network. A script decides
what the progress line says and when the form becomes ready. Changes are either at most 0.6 T apart (every look
T apart sees a new amount) or at least 3.6 T apart (some whole T passes without one).
"""
from __future__ import annotations

import contextlib
import json
import time

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip.post import browser as B
from autoclip.post import tiktok as tk
from realbrowser import patched_browser
from test_tiktok_browser_flow import MAIN_VIDEO_ID, OWN_HANDLE, LocalTikTokSite

T = 1.0
SHORT = 0.6  # the longest pause of an upload that moves, in T
STALL = 2.4  # the shortest pause of one that stands still: past 2 T, when the rule says the bot has decided
SLACK = 1.5  # seconds the browser itself may need to notice and to save evidence
LATE = int(12 * T * 1000)  # the form of a stuck upload appears this late, so a bot that waits on posts instead of hanging
TOTAL = "19.64MB"


@pytest.fixture(autouse=True)
def guards():
    """As in test_tiktok_browser_flow.py: real headless Chrome, every request answered locally."""
    return None


def shown(kb: int) -> str:
    size = f"{kb}KB" if kb < 1000 else f"{kb / 1000:.2f}MB"
    return f"{size}/{TOTAL}"


class UploadSite(LocalTikTokSite):
    """The shared fake page, its upload driven by `script`.

    script: first (text at once), steps [[ms, text]], finish (ms or None), block (ms or None) with block_html,
    tick (ms or None): the amount grows for ever, one step each tick.
    """

    def __init__(self):
        super().__init__()
        self.script: dict = {}
        self.selected_at: float | None = None

    def set(self, *, first="Uploading...", steps=(), finish=None, block=None, block_kind="captcha", tick=None):
        self.script = dict(first=first, steps=list(steps), finish=finish, block=block, tick=tick,
                           block_html=self._block_markup(block_kind))
        self.events.clear()
        self.profile_videos.clear()
        self.selected_at = None

    def _upload_html(self) -> str:
        page = super()._upload_html()
        old_start = "statusEl.textContent = 'Uploading... 25%';"
        old_end = "if (CFG.slow_upload_ms > 0) setTimeout(finish, CFG.slow_upload_ms);\n    else finish();"
        assert old_start in page and old_end in page, "the shared fake upload page changed"
        start = """const S = %s;
    beacon('t0', String(Date.now()));  // the page's own time of the file: the route may hear of it late
    statusEl.textContent = S.first;
    S.steps.forEach(([ms, text]) => setTimeout(() => { statusEl.textContent = text; }, ms));
    if (S.tick) {
      let kb = 1000;
      setInterval(() => { kb += 10; statusEl.textContent = (kb / 1000).toFixed(2) + 'MB/%s'; }, S.tick);
    }
    if (S.block !== null) setTimeout(() => showBlock(S.block_html), S.block);""" % (json.dumps(self.script), TOTAL)
        return page.replace(old_start, start).replace(
            old_end, "if (S.finish !== null) setTimeout(finish, S.finish);")

    def _route(self, route) -> None:
        super()._route(route)
        if "/__t/t0?" in route.request.url:
            ago = time.time() - int(self.events[-1][1]) / 1000
            self.selected_at = time.monotonic() - ago


class Bot:
    def __init__(self, ctx, site, root):
        self.ctx, self.site, self.root, self.runs = ctx, site, root, 0
        self.video = root / "clip.mp4"
        self.video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)

    def upload(self, *, timeout_s=T, **script):
        """One real upload_video run. Returns (outcome or None, error or None, seconds since the file, evidence)."""
        self.runs += 1
        self.site.set(**script)
        evidence = self.root / f"evidence{self.runs}"
        page = self.ctx.new_page()
        outcome = error = None
        self.decided_at = None  # when the bot first saved evidence: its decision to stop, before the slow screenshot
        started = time.monotonic()
        try:
            outcome = tk.upload_video(self.ctx, page, video_path=self.video, caption=f"slow clip {self.runs}",
                                      expected_handle=OWN_HANDLE, evidence_dir=evidence, upload_timeout_s=timeout_s)
        except Exception as e:  # noqa: BLE001 - the test looks at what was raised
            error = e
        ended = self.decided_at or time.monotonic()
        page.close()
        return outcome, error, ended - (self.site.selected_at or started), evidence


@pytest.fixture
def bot(tmp_path, monkeypatch):
    for name in ("pause", "presence", "human_scroll"):
        monkeypatch.setattr(B, name, lambda *a, **k: None)
    site = UploadSite()
    bots: list[Bot] = []
    save = B.save_evidence

    def stamped(*a, **k):
        if bots and bots[0].decided_at is None:
            bots[0].decided_at = time.monotonic()
        return save(*a, **k)

    monkeypatch.setattr(B, "save_evidence", stamped)
    with patched_browser(monkeypatch, site):
        from patchright.sync_api import sync_playwright

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(user_data_dir=str(tmp_path / "profile"), channel="chrome")
            with contextlib.closing(ctx):
                bots.append(Bot(ctx, site, tmp_path))
                yield bots[0]


def steps(*points):
    """(at in T, KB) pairs to the script's [ms, text] steps."""
    return [[int(at * T * 1000), shown(kb)] for at, kb in points]


def assert_posted(bot, outcome, error):
    assert error is None, f"the upload was given up: {error}"
    assert bot.site.event_names().count("post_click") == 1, bot.site.events
    assert MAIN_VIDEO_ID in str(outcome), outcome


def assert_gave_up(bot, error, evidence):
    assert error is not None, "the bot did not give up"
    assert "did not become ready" in str(error), repr(error)
    assert type(error).__name__ == "StepError", repr(error)
    assert "post_click" not in bot.site.event_names(), "Post clicked for an upload that was not ready"
    assert evidence.is_dir() and any(evidence.iterdir()), "no evidence saved"
