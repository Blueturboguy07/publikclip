"""Spec-driven real-browser tests for TK5 switch and checkbox clicks on TikTok Studio.

Written strictly from autoclip/docs/INVARIANTS.md (section TK5 and WU3) and the public
posting entry points. Drives real headless Chromium via Patchright against a local fake
TikTok Studio page served over route interception (zero external network traffic).

Rule TK5 ("One wanted change is one change"):
- If a click on a switch or box reports an error (for example a slider drawn over the
  control takes the click) although the control already reads the wanted state, the driver
  must not click again, and the upload goes on.
- If it still reads the old state, the driver clicks the part around it once.
- If the control never changes to the wanted state, the upload stops as failed_safe and
  is never published.
- Holds for the disclosure switch (on for paid, off for unpaid), each disclosure option
  (Your brand, Branded content), and every other switch the driver sets (Run a copyright
  check, including settings behind "Show more").
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from hypothesis import given, seed, settings, strategies as st

from autoclip import db
from autoclip import post as postmod
from autoclip.post import browser as B
from autoclip.post import tiktok as tk
from autoclip.post.browser import StepError
from autoclip.types import ClipRecord, Source
from realbrowser import real_patchright

FAKE_HOST = "www.tiktok.com"
OWN_HANDLE = "cedarswitch99"
MAIN_VIDEO_ID = "7422334455667788991"

# Synchronous main-thread stall slightly longer than the driver's ~3.0s click timeout so
# Patchright's real locator.click() raises TimeoutError AFTER the click landed and flipped
# the control in headless Chromium.
CLICK_ERROR_STALL_MS = 3400

MODES = (
    "normal",
    "slider_flips_then_errors",
    "slider_blocks_nothing_flips",
    "never_changes",
    "slider_blocks_never_changes",
)

HYP_SWITCH = settings(max_examples=4, deadline=None, derandomize=True, database=None)


@pytest.fixture(autouse=True)
def guards():
    """Allow real local headless Chromium; all network routes are local or aborted."""
    return None


@pytest.fixture(scope="module")
def shared_browser():
    """One headless Chromium instance shared across the module for fast real-browser runs."""
    real = real_patchright()
    with real["sync_api"].sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, channel="chrome")
        except Exception:
            browser = p.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "switch-clip.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    return p


def _fast_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(B, "human_scroll", lambda *a, **k: None)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)


class _SharedChromium:
    def __init__(self, browser, site):
        self._browser = browser
        self._site = site

    def launch_persistent_context(self, **kw):
        if hasattr(self._site, "launch_kwargs"):
            self._site.launch_kwargs.append(dict(kw))
        ctx = self._browser.new_context(viewport={"width": 1280, "height": 720})
        self._site.install(ctx)
        return ctx


class _SharedPlaywright:
    def __init__(self, browser, site):
        self.chromium = _SharedChromium(browser, site)


class _SharedSyncPlaywright:
    def __init__(self, browser, site):
        self._browser = browser
        self._site = site

    def __enter__(self):
        return _SharedPlaywright(self._browser, self._site)

    def __exit__(self, *exc):
        return False


@contextlib.contextmanager
def shared_patched_browser(monkeypatch: pytest.MonkeyPatch, browser, site):
    """Run real postmod.post -> open_profile -> upload_video against a context from shared_browser."""
    real = real_patchright()
    shim = type(sys)("patchright.sync_api")
    shim.__dict__.update({k: v for k, v in vars(real["sync_api"]).items() if not k.startswith("__")})
    shim.sync_playwright = lambda: _SharedSyncPlaywright(browser, site)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "patchright", real["pkg"])
        m.setitem(sys.modules, "patchright.sync_api", shim)
        yield real


def _make_tiktok_env(make_env, *, handle: str = OWN_HANDLE, warmup: bool = False, home_name: str = "home"):
    acct: dict[str, Any] = {
        "id": "tt1",
        "platform": "tiktok",
        "handle": handle,
        "niche": "podcasts",
        "active": True,
        "created_at": "2026-11-01",
    }
    if warmup:
        acct["schedule_start"] = datetime.now(timezone.utc).date().isoformat()
    return make_env(accounts=[acct], home_name=home_name)


def _seed_warmup_clip(env, video_path, cid: str = "wu_sw_1", commercial_music: Any = None) -> str:
    """Seed a warm-up clip on tt1 so postmod.post drives TikTok with require_copyright_check=True."""
    src_url = f"https://www.youtube.com/watch?v={cid:0<11}"[:43]
    sources_path = env.cfg.home / "warmup_sources.yaml"
    entry: dict[str, Any] = {
        "person": "Ada Lovelace",
        "accounts": ["tt1"],
        "url": src_url,
        "start": 100.0,
        "end": 130.0,
        "permission_url": "https://example.com/policy",
        "permission_quote": "Clippers may repost short highlights with credit.",
        "why": "memorable talk moment",
        "title": "Warmup talk clip",
    }
    if commercial_music is not None:
        entry["commercial_music"] = commercial_music
    sources_path.write_text(yaml.safe_dump([entry], sort_keys=False), encoding="utf-8")

    conn = db.connect(env.cfg)
    try:
        db.save_source(conn, Source("", str(video_path) + ".src", f"sha-{cid}"))
        db.save_clip(
            conn,
            ClipRecord(
                id=cid,
                campaign_id="",
                source_sha256=f"sha-{cid}",
                path=str(video_path),
                duration_s=30.0,
                score=85.0,
                best_platform="tiktok",
                originality=["context_card"],
                caption_preset="bold",
                card_style="a",
                phash="",
                caption_text="Warmup switch test clip",
                title="Warmup talk clip",
                hashtags=["#story"],
                segments=[{"start": 100.0, "end": 130.0}],
            ),
        )
        conn.execute(
            "INSERT INTO warmups(clip_id, account_id, item_key, person, source_url, moment_json, "
            "permission_url, permission_quote, why, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                "tt1",
                f"item-{cid}",
                "Ada Lovelace",
                src_url,
                json.dumps([[100.0, 130.0]]),
                "https://example.com/policy",
                "Clippers may repost short highlights with credit.",
                "memorable talk moment",
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        key = f"{cid}:tt1"
        conn.execute(
            "INSERT OR IGNORE INTO posts(clip_id, account_id, platform, idempotency_key, status) "
            "VALUES (?, 'tt1', 'tiktok', ?, 'pending')",
            (cid, key),
        )
        conn.commit()
    finally:
        conn.close()
    return key


class LocalTikTokSwitchSite:
    """Local TikTok Studio simulator with configurable switch and checkbox click modes."""

    def __init__(
        self,
        *,
        handle: str = OWN_HANDLE,
        initial_disclosure_on: bool = False,
        behind_show_more: bool = False,
        has_copyright_switch: bool = False,
        disclosure_mode: str = "normal",
        your_brand_mode: str = "normal",
        branded_content_mode: str = "normal",
        copyright_mode: str = "normal",
        stall_ms: int = CLICK_ERROR_STALL_MS,
        video_id: str = MAIN_VIDEO_ID,
    ) -> None:
        for name, m in (
            ("disclosure_mode", disclosure_mode),
            ("your_brand_mode", your_brand_mode),
            ("branded_content_mode", branded_content_mode),
            ("copyright_mode", copyright_mode),
        ):
            assert m in MODES, f"Unknown {name}: {m!r}"

        self.handle = handle
        self.initial_disclosure_on = initial_disclosure_on
        self.behind_show_more = behind_show_more
        self.has_copyright_switch = has_copyright_switch
        self.disclosure_mode = disclosure_mode
        self.your_brand_mode = your_brand_mode
        self.branded_content_mode = branded_content_mode
        self.copyright_mode = copyright_mode
        self.stall_ms = stall_ms
        self.video_id = video_id

        self.events: list[tuple[str, str]] = []
        self.last_post_state: dict[str, Any] = {}
        self.profile_videos: list[tuple[str, str]] = []
        self.launch_kwargs: list[dict[str, Any]] = []

    def event_names(self) -> list[str]:
        return [e[0] for e in self.events]

    def change_count(self, control: str) -> int:
        return sum(1 for name, _ in self.events if name == f"{control}_change")

    def wrap_click_count(self, control: str) -> int:
        return sum(1 for name, _ in self.events if name == f"{control}_wrap_click")

    def slider_hit_count(self, control: str) -> int:
        return sum(1 for name, _ in self.events if name == f"{control}_slider_hit")

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _switch_markup(self, *, ctrl_id: str, wrap_id: str, slider_id: str, label: str, checked: bool, mode: str) -> str:
        checked_str = "true" if checked else "false"
        if mode in ("slider_blocks_nothing_flips", "slider_blocks_never_changes"):
            # Sibling slider drawn over the button intercepts pointer events on the control
            # itself; clicking the surrounding wrapper hits the slider (a descendant of wrap).
            return (
                f'<div class="sw-wrap" id="{wrap_id}">'
                f'  <button id="{ctrl_id}" type="button" role="switch" '
                f'          aria-label="{label}" aria-checked="{checked_str}"></button>'
                f'  <span class="sw-slider blocking" id="{slider_id}"></span>'
                f'</div>'
            )
        if mode == "slider_flips_then_errors":
            # Visual slider drawn inside and covering the switch takes the real click, flips
            # the switch, and stalls past the click timeout so Patchright reports TimeoutError.
            return (
                f'<div class="sw-wrap" id="{wrap_id}">'
                f'  <button id="{ctrl_id}" type="button" role="switch" '
                f'          aria-label="{label}" aria-checked="{checked_str}">'
                f'    <span class="sw-slider inner-slider" id="{slider_id}"></span>'
                f'  </button>'
                f'</div>'
            )
        return (
            f'<div class="sw-wrap" id="{wrap_id}">'
            f'  <button id="{ctrl_id}" type="button" role="switch" '
            f'          aria-label="{label}" aria-checked="{checked_str}">'
            f'    <span class="sw-slider passthrough" id="{slider_id}"></span>'
            f'  </button>'
            f'</div>'
        )

    def _checkbox_markup(self, *, ctrl_id: str, wrap_id: str, slider_id: str, label: str, mode: str) -> str:
        if mode in ("slider_blocks_nothing_flips", "slider_blocks_never_changes"):
            # Sibling overlay covers the checkbox input so clicking the input directly fails
            # hit-testing; clicking the surrounding <label> activates the checkbox once.
            return (
                f'<label class="cb-wrap" id="{wrap_id}">'
                f'  <input type="checkbox" id="{ctrl_id}" aria-label="{label}">'
                f'  <span class="cb-slider blocking" id="{slider_id}"></span>'
                f'  <span>{label}</span>'
                f'</label>'
            )
        return (
            f'<label class="cb-wrap" id="{wrap_id}">'
            f'  <input type="checkbox" id="{ctrl_id}" aria-label="{label}">'
            f'  <span class="cb-slider passthrough" id="{slider_id}"></span>'
            f'  <span>{label}</span>'
            f'</label>'
        )

    def _upload_html(self) -> str:
        hydration = json.dumps(
            {"__DEFAULT_SCOPE__": {"webapp.app-context": {"user": {"uniqueId": self.handle}}}}
        )
        disc_sw = self._switch_markup(
            ctrl_id="disclosure-switch",
            wrap_id="disc-wrap",
            slider_id="disc-slider",
            label="Disclose video content",
            checked=self.initial_disclosure_on,
            mode=self.disclosure_mode,
        )
        brand_cb = self._checkbox_markup(
            ctrl_id="opt-your-brand",
            wrap_id="brand-wrap",
            slider_id="brand-slider",
            label="Your brand",
            mode=self.your_brand_mode,
        )
        branded_cb = self._checkbox_markup(
            ctrl_id="opt-branded",
            wrap_id="branded-wrap",
            slider_id="branded-slider",
            label="Branded content",
            mode=self.branded_content_mode,
        )

        cp_html = ""
        if self.has_copyright_switch:
            cp_sw = self._switch_markup(
                ctrl_id="copyright-switch",
                wrap_id="cp-wrap",
                slider_id="cp-slider",
                label="Run a copyright check",
                checked=False,
                mode=self.copyright_mode,
            )
            cp_html = f"""
            <div class="field-group" id="copyright-group">
              <span class="field-title">Run a copyright check</span>
              {cp_sw}
              <p class="helper">We'll check your video for potential copyright infringements on used sounds.</p>
              <div id="copyright-status" role="status"></div>
            </div>
            """

        disc_disp = "block" if self.initial_disclosure_on else "none"
        show_more_btn = (
            '<button id="show-more-btn" type="button" aria-expanded="false">Show more</button>'
            if self.behind_show_more
            else ""
        )
        more_cls = "hidden" if self.behind_show_more else ""

        cfg_js = json.dumps(
            {
                "disclosure_mode": self.disclosure_mode,
                "your_brand_mode": self.your_brand_mode,
                "branded_content_mode": self.branded_content_mode,
                "copyright_mode": self.copyright_mode,
                "stall_ms": self.stall_ms,
            }
        )

        return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Upload | TikTok Studio</title>
<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{hydration}</script>
<style>
  body {{ font: 14px sans-serif; margin: 16px; }}
  .hidden {{ display: none; }}
  #caption-box {{ border: 1px solid #333; min-height: 50px; padding: 8px; width: 420px; }}
  .field-group {{ margin: 14px 0; }}
  .sw-wrap {{ position: relative; display: inline-block; width: 52px; height: 28px; vertical-align: middle; }}
  .sw-wrap button {{ position: relative; width: 52px; height: 28px; padding: 0; border: 1px solid #666; border-radius: 14px; background: #ddd; }}
  .sw-slider {{ position: absolute; inset: 0; border-radius: 14px; }}
  .sw-slider.blocking {{ z-index: 5; pointer-events: auto; background: rgba(0, 120, 255, 0.35); }}
  .sw-slider.inner-slider {{ z-index: 5; pointer-events: auto; background: rgba(0, 180, 120, 0.35); }}
  .sw-slider.passthrough {{ pointer-events: none; }}
  .cb-wrap {{ position: relative; display: inline-flex; align-items: center; gap: 6px; padding: 4px 8px; margin-right: 12px; }}
  .cb-wrap input {{ width: 20px; height: 20px; margin: 0; }}
  .cb-slider {{ position: absolute; left: 0; top: 0; width: 32px; height: 32px; }}
  .cb-slider.blocking {{ z-index: 5; pointer-events: auto; background: rgba(255, 80, 0, 0.3); }}
  .cb-slider.passthrough {{ pointer-events: none; }}
</style>
</head><body>
<header><nav aria-label="Account"><a href="/@{self.handle}" data-e2e="nav-profile">@{self.handle}</a></nav></header>
<main>
  <h1>Upload video</h1>
  <section id="upload-area">
    <input type="file" id="file-input" accept="video/*,video/mp4">
    <div id="upload-status" role="status"></div>
  </section>
  <section id="details-area" class="hidden">
    <div class="field-group">
      <label for="caption-box">Caption</label>
      <div id="caption-box" role="textbox" aria-label="Caption" contenteditable="true" data-contents="true"></div>
    </div>
    <div class="field-group">
      <label for="vis-select">Who can watch this video</label>
      <select id="vis-select" aria-label="Who can watch this video">
        <option value="Everyone" selected>Everyone</option>
        <option value="Friends">Friends</option>
        <option value="Only you">Only you</option>
      </select>
    </div>
    {show_more_btn}
    <div id="more-section" class="{more_cls}">
      <div class="field-group" id="disclosure-group">
        <span class="field-title">Disclose video content</span>
        {disc_sw}
        <div id="disclosure-options" style="display:{disc_disp}">
          {brand_cb}
          {branded_cb}
        </div>
      </div>
      {cp_html}
    </div>
    <button id="post-btn" type="button" disabled>Post</button>
    <div id="post-result" role="status"></div>
  </section>
</main>
<script>
const CFG = {cfg_js};
const counts = {{ disclosure: 0, your_brand: 0, branded_content: 0, copyright: 0 }};
const stalledOnce = {{ disclosure: false, your_brand: false, branded_content: false, copyright: false }};

function beacon(name, data) {{
  fetch('/__t/' + name + '?d=' + encodeURIComponent(data || ''), {{keepalive: true}}).catch(() => {{}});
}}

function stallMainThread(ms) {{
  const end = Date.now() + ms;
  while (Date.now() < end) {{}}
}}

const fileInput = document.getElementById('file-input');
const details = document.getElementById('details-area');
const postBtn = document.getElementById('post-btn');
const capBox = document.getElementById('caption-box');
const visSelect = document.getElementById('vis-select');
const showMore = document.getElementById('show-more-btn');
const moreSec = document.getElementById('more-section');

const discSwitch = document.getElementById('disclosure-switch');
const discWrap = document.getElementById('disc-wrap');
const discSlider = document.getElementById('disc-slider');
const discOpts = document.getElementById('disclosure-options');

const optBrand = document.getElementById('opt-your-brand');
const brandWrap = document.getElementById('brand-wrap');
const optBranded = document.getElementById('opt-branded');
const brandedWrap = document.getElementById('branded-wrap');

const cpSwitch = document.getElementById('copyright-switch');
const cpWrap = document.getElementById('cp-wrap');
const cpSlider = document.getElementById('cp-slider');
const cpStatus = document.getElementById('copyright-status');

fileInput.addEventListener('change', () => {{
  beacon('file_selected', 'ok');
  details.classList.remove('hidden');
  document.getElementById('upload-status').textContent = 'Uploaded';
  postBtn.disabled = false;
}});

if (showMore) {{
  showMore.addEventListener('click', () => {{
    moreSec.classList.remove('hidden');
    showMore.setAttribute('aria-expanded', 'true');
    beacon('show_more_click', 'ok');
  }});
}}

function wireSwitch(key, btn, wrap, slider, mode, onFlip) {{
  if (!btn || !wrap) return;
  function doToggle() {{
    if (mode === 'never_changes' || mode === 'slider_blocks_never_changes') {{
      beacon(key + '_refused', btn.getAttribute('aria-checked'));
      return;
    }}
    const next = btn.getAttribute('aria-checked') !== 'true';
    btn.setAttribute('aria-checked', next ? 'true' : 'false');
    counts[key] += 1;
    beacon(key + '_change', next ? 'on' : 'off');
    if (onFlip) onFlip(next);
  }}

  btn.addEventListener('click', (e) => {{
    if (slider && e.target === slider) {{
      beacon(key + '_slider_hit', 'btn');
    }}
    doToggle();
    if (mode === 'slider_flips_then_errors' && !stalledOnce[key]) {{
      stalledOnce[key] = true;
      stallMainThread(CFG.stall_ms);
    }}
  }});

  wrap.addEventListener('click', (e) => {{
    if (e.target === btn || btn.contains(e.target)) {{
      return;
    }}
    if (slider && e.target === slider) {{
      beacon(key + '_slider_hit', 'wrap');
    }}
    beacon(key + '_wrap_click', '1');
    doToggle();
  }});
}}

wireSwitch('disclosure', discSwitch, discWrap, discSlider, CFG.disclosure_mode, (next) => {{
  discOpts.style.display = next ? 'block' : 'none';
  if (!next) {{
    optBrand.checked = false;
    optBranded.checked = false;
  }}
}});

wireSwitch('copyright', cpSwitch, cpWrap, cpSlider, CFG.copyright_mode, (next) => {{
  if (cpStatus) {{
    cpStatus.textContent = next ? 'No issues found' : '';
  }}
}});

function wireCheckbox(key, input, wrap, mode) {{
  if (!input || !wrap) return;

  wrap.addEventListener('click', (e) => {{
    if (e.target !== input) {{
      beacon(key + '_wrap_click', '1');
    }}
    if (mode === 'never_changes' || mode === 'slider_blocks_never_changes') {{
      e.preventDefault();
      input.checked = false;
      beacon(key + '_refused', 'off');
    }}
  }});

  input.addEventListener('click', (e) => {{
    if (mode === 'never_changes' || mode === 'slider_blocks_never_changes') {{
      e.preventDefault();
      input.checked = false;
      beacon(key + '_refused', 'off');
      return;
    }}
    if (mode === 'slider_flips_then_errors' && !stalledOnce[key]) {{
      stalledOnce[key] = true;
      // Record the real flip synchronously before stalling past click timeout.
      counts[key] += 1;
      beacon(key + '_slider_hit', 'input');
      beacon(key + '_change', input.checked ? 'on' : 'off');
      stallMainThread(CFG.stall_ms);
    }}
  }});

  input.addEventListener('change', () => {{
    if (mode === 'never_changes' || mode === 'slider_blocks_never_changes') {{
      input.checked = false;
      return;
    }}
    if (mode === 'slider_flips_then_errors' && counts[key] === 1 && input.checked) {{
      // Already counted on click before the stall.
      return;
    }}
    counts[key] += 1;
    beacon(key + '_change', input.checked ? 'on' : 'off');
  }});
}}

wireCheckbox('your_brand', optBrand, brandWrap, CFG.your_brand_mode);
wireCheckbox('branded_content', optBranded, brandedWrap, CFG.branded_content_mode);

postBtn.addEventListener('click', () => {{
  const state = {{
    caption: capBox.innerText || '',
    visibility: visSelect.value,
    disclosure_on: discSwitch.getAttribute('aria-checked') === 'true',
    your_brand: !!optBrand.checked,
    branded_content: !!optBranded.checked,
    copyright_on: cpSwitch ? cpSwitch.getAttribute('aria-checked') === 'true' : null,
    changes: Object.assign({{}}, counts),
  }};
  beacon('post_click', JSON.stringify(state));
  document.getElementById('post-result').textContent = 'Your video has been uploaded';
}});
</script>
</body></html>"""

    def _profile_html(self, handle: str) -> str:
        items = "".join(
            f'<div data-e2e="user-post-item"><a href="/@{handle}/video/{vid}">{cap}</a></div>'
            for vid, cap in self.profile_videos
        )
        return f"<!doctype html><html><body><h1>@{handle}</h1><main>{items}</main></body></html>"

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != FAKE_HOST:
            route.abort()
            return
        if u.path.startswith("/__t/"):
            name = u.path[len("/__t/") :]
            data = (parse_qs(u.query).get("d") or [""])[0]
            self.events.append((name, data))
            if name == "post_click":
                try:
                    self.last_post_state = json.loads(data)
                except Exception:
                    self.last_post_state = {}
                self.profile_videos.insert(0, (self.video_id, self.last_post_state.get("caption", "")))
            route.fulfill(status=204, body="")
            return
        if "/video/" in u.path:
            vid = u.path.rsplit("/video/", 1)[1].split("/")[0]
            cap = next((c for v, c in self.profile_videos if v == vid), "")
            hyd = json.dumps(
                {
                    "__DEFAULT_SCOPE__": {
                        "webapp.app-context": {"user": {"uniqueId": self.handle}},
                        "webapp.video-detail": {
                            "statusCode": 0,
                            "itemInfo": {
                                "itemStruct": {
                                    "id": vid,
                                    "desc": cap,
                                    "author": {"uniqueId": self.handle},
                                    "stats": {"playCount": 1, "diggCount": 0, "commentCount": 0},
                                }
                            },
                        },
                    }
                }
            )
            body = (
                f'<!doctype html><html><head><meta charset="utf-8">'
                f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{hyd}</script>'
                f'</head><body><h1 data-e2e="browse-video-desc">{cap}</h1></body></html>'
            )
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)
            return
        if u.path.startswith("/@"):
            handle = u.path[2:].split("/")[0]
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._profile_html(handle))
            return
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._upload_html())


# ---------------------------------------------------------------------------
# 1. Disclosure switch turning ON for a paid clip (directly visible & behind "Show more")
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("behind_show_more", [False, True], ids=["visible", "behind_show_more"])
def test_tk5_disclosure_switch_paid_on(
    make_env, shared_browser, video, monkeypatch, mode: str, behind_show_more: bool
):
    """TK5: Paid clip turns Content Disclosure ON across all click modes and behind Show more."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)
    site = LocalTikTokSwitchSite(
        initial_disclosure_on=False,
        behind_show_more=behind_show_more,
        disclosure_mode=mode,
    )

    with shared_patched_browser(monkeypatch, shared_browser, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption=f"Paid disclosure on {mode} {behind_show_more}",
            hashtags=[],
            cover_path=None,
            idempotency_key=f"sw-disc-on-{mode}-{behind_show_more}",
            paid_content=True,
            disclosure="branded_content",
        )

    if behind_show_more:
        assert "show_more_click" in site.event_names(), "Driver did not expand Show more"

    if mode in ("never_changes", "slider_blocks_never_changes"):
        assert res.status == "failed_safe", f"Expected failed_safe for {mode}, got {res}"
        assert "post_click" not in site.event_names(), "Posted despite disclosure switch refusing to turn ON"
        assert site.change_count("disclosure") == 0
        if mode == "slider_blocks_never_changes":
            assert site.wrap_click_count("disclosure") == 1, (
                f"Expected surrounding part clicked once when state stayed old, got {site.wrap_click_count('disclosure')}"
            )
    else:
        assert res.status == "published", f"Expected published for {mode}, got {res}"
        assert site.event_names().count("post_click") == 1
        assert site.last_post_state.get("disclosure_on") is True
        assert site.last_post_state.get("branded_content") is True
        assert site.change_count("disclosure") == 1, (
            f"TK5 violated ({mode}): disclosure changed {site.change_count('disclosure')} times, expected 1"
        )
        assert site.last_post_state["changes"]["disclosure"] == 1
        if mode == "slider_flips_then_errors":
            assert site.slider_hit_count("disclosure") == 1
            assert site.wrap_click_count("disclosure") == 0, (
                "TK5 violated: clicked surrounding part after control already flipped"
            )
        elif mode == "slider_blocks_nothing_flips":
            assert site.wrap_click_count("disclosure") == 1, (
                f"TK5 violated: expected surrounding part clicked once, got {site.wrap_click_count('disclosure')}"
            )


# ---------------------------------------------------------------------------
# 2. Each disclosure option: Your brand and Branded content
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("option", ["your_brand", "branded_content"])
@pytest.mark.parametrize("mode", MODES)
def test_tk5_disclosure_options_click_modes(
    make_env, shared_browser, video, monkeypatch, option: str, mode: str
):
    """TK5: Each disclosure option (Your brand, Branded content) obeys one-change click rules."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)
    site_kw: dict[str, Any] = {
        "initial_disclosure_on": False,
        "behind_show_more": False,
    }
    site_kw[f"{option}_mode"] = mode
    site = LocalTikTokSwitchSite(**site_kw)

    with shared_patched_browser(monkeypatch, shared_browser, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption=f"Disclosure option {option} {mode}",
            hashtags=[],
            cover_path=None,
            idempotency_key=f"sw-opt-{option}-{mode}",
            paid_content=True,
            disclosure=option,
        )

    other = "branded_content" if option == "your_brand" else "your_brand"
    if mode in ("never_changes", "slider_blocks_never_changes"):
        assert res.status == "failed_safe", f"Expected failed_safe for {option}/{mode}, got {res}"
        assert "post_click" not in site.event_names(), f"Posted without {option} selected"
        assert site.change_count(option) == 0
        if mode == "slider_blocks_never_changes":
            assert site.wrap_click_count(option) == 1
    else:
        assert res.status == "published", f"Expected published for {option}/{mode}, got {res}"
        assert site.event_names().count("post_click") == 1
        assert site.last_post_state.get("disclosure_on") is True
        assert site.last_post_state.get(option) is True
        assert site.last_post_state.get(other) is False
        assert site.change_count(option) == 1, (
            f"TK5 violated ({option}/{mode}): changed {site.change_count(option)} times, expected 1"
        )
        assert site.last_post_state["changes"][option] == 1
        if mode == "slider_flips_then_errors":
            assert site.wrap_click_count(option) == 0, (
                f"TK5 violated ({option}): clicked surrounding part after checkbox already flipped"
            )
        elif mode == "slider_blocks_nothing_flips":
            assert site.wrap_click_count(option) == 1


# ---------------------------------------------------------------------------
# 3. Turning disclosure OFF for an unpaid clip
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", MODES)
def test_tk5_unpaid_clip_turns_disclosure_off(
    make_env, shared_browser, video, monkeypatch, mode: str
):
    """TK5: Unpaid clip turns pre-enabled Content Disclosure OFF with one wanted change."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)
    site = LocalTikTokSwitchSite(
        initial_disclosure_on=True,
        behind_show_more=False,
        disclosure_mode=mode,
    )

    with shared_patched_browser(monkeypatch, shared_browser, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption=f"Unpaid disclosure off {mode}",
            hashtags=[],
            cover_path=None,
            idempotency_key=f"sw-disc-off-{mode}",
            paid_content=False,
        )

    if mode in ("never_changes", "slider_blocks_never_changes"):
        assert res.status == "failed_safe", f"Expected failed_safe for unpaid/{mode}, got {res}"
        assert "post_click" not in site.event_names(), "Posted unpaid clip with disclosure still ON"
        assert site.change_count("disclosure") == 0
        if mode == "slider_blocks_never_changes":
            assert site.wrap_click_count("disclosure") == 1
    else:
        assert res.status == "published", f"Expected published for unpaid/{mode}, got {res}"
        assert site.event_names().count("post_click") == 1
        assert site.last_post_state.get("disclosure_on") is False
        assert site.change_count("disclosure") == 1, (
            f"TK5 violated (unpaid/{mode}): disclosure changed {site.change_count('disclosure')} times, expected 1"
        )
        assert site.last_post_state["changes"]["disclosure"] == 1
        if mode == "slider_flips_then_errors":
            assert site.slider_hit_count("disclosure") == 1
            assert site.wrap_click_count("disclosure") == 0
        elif mode == "slider_blocks_nothing_flips":
            assert site.wrap_click_count("disclosure") == 1


# ---------------------------------------------------------------------------
# 4. Other switch the driver sets: Run a copyright check behind "Show more" (WU3 + TK5)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", MODES)
def test_tk5_copyright_check_switch_behind_show_more(
    make_env, shared_browser, video, monkeypatch, mode: str
):
    """TK5 + WU3: Copyright check toggle behind Show more obeys one-change click rules."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, warmup=True)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)
    key = _seed_warmup_clip(env, video, cid=f"wu_cp_{mode[:6]}", commercial_music=None)

    site = LocalTikTokSwitchSite(
        initial_disclosure_on=False,
        behind_show_more=True,
        has_copyright_switch=True,
        copyright_mode=mode,
    )

    with shared_patched_browser(monkeypatch, shared_browser, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption=f"Warmup copyright switch {mode}",
            hashtags=["#story"],
            cover_path=None,
            idempotency_key=key,
            paid_content=False,
        )

    assert "show_more_click" in site.event_names(), "Driver did not expand Show more for copyright switch"

    if mode in ("never_changes", "slider_blocks_never_changes"):
        assert res.status == "failed_safe", f"Expected failed_safe for copyright/{mode}, got {res}"
        assert "post_click" not in site.event_names(), "Posted warm-up clip when copyright switch never turned ON"
        assert site.change_count("copyright") == 0
        if mode == "slider_blocks_never_changes":
            assert site.wrap_click_count("copyright") == 1
    else:
        assert res.status == "published", f"Expected published for copyright/{mode}, got {res}"
        assert site.event_names().count("post_click") == 1
        assert site.last_post_state.get("copyright_on") is True
        assert site.last_post_state.get("disclosure_on") is False
        assert site.change_count("copyright") == 1, (
            f"TK5 violated (copyright/{mode}): changed {site.change_count('copyright')} times, expected 1"
        )
        assert site.last_post_state["changes"]["copyright"] == 1
        if mode == "slider_flips_then_errors":
            assert site.slider_hit_count("copyright") == 1
            assert site.wrap_click_count("copyright") == 0
        elif mode == "slider_blocks_nothing_flips":
            assert site.wrap_click_count("copyright") == 1


# ---------------------------------------------------------------------------
# 5. Stock patched_browser end-to-end check (fresh persistent context launch)
# ---------------------------------------------------------------------------
def test_tk5_end_to_end_combined_faults_behind_show_more(make_env, shared_browser, video, monkeypatch):
    """End-to-end check with Show more and mixed faults on disclosure switch and option."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)
    site = LocalTikTokSwitchSite(
        initial_disclosure_on=False,
        behind_show_more=True,
        disclosure_mode="slider_flips_then_errors",
        branded_content_mode="slider_blocks_nothing_flips",
    )

    with shared_patched_browser(monkeypatch, shared_browser, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Combined switch fault end to end",
            hashtags=[],
            cover_path=None,
            idempotency_key="sw-e2e-combined",
            paid_content=True,
            disclosure="branded_content",
        )

    assert res.status == "published", f"Expected published, got {res}"
    assert "show_more_click" in site.event_names()
    assert site.last_post_state.get("disclosure_on") is True
    assert site.last_post_state.get("branded_content") is True
    assert site.change_count("disclosure") == 1
    assert site.wrap_click_count("disclosure") == 0
    assert site.change_count("branded_content") == 1
    assert site.wrap_click_count("branded_content") == 1


# ---------------------------------------------------------------------------
# 6. Seeded Hypothesis property test over combinations (under ~30 seconds)
# ---------------------------------------------------------------------------
def test_tk5_property_seeded_switch_combinations(shared_browser, video, monkeypatch):
    """Seeded property test: one wanted change is always at most one change across combinations."""
    _fast_browser(monkeypatch)
    case_idx = [0]

    @HYP_SWITCH
    @seed(20261229)
    @given(
        is_paid=st.booleans(),
        disclosure_opt=st.sampled_from(["branded_content", "your_brand"]),
        initial_disclosure=st.booleans(),
        behind_show_more=st.booleans(),
        fault_target=st.sampled_from(["disclosure", "option", "copyright"]),
        fault_mode=st.sampled_from(MODES),
    )
    def _prop(
        is_paid: bool,
        disclosure_opt: str,
        initial_disclosure: bool,
        behind_show_more: bool,
        fault_target: str,
        fault_mode: str,
    ) -> None:
        idx = case_idx[0]
        case_idx[0] += 1
        use_cp = fault_target == "copyright"

        disc_mode = fault_mode if fault_target == "disclosure" else "normal"
        yb_mode = fault_mode if (fault_target == "option" and disclosure_opt == "your_brand") else "normal"
        bc_mode = fault_mode if (fault_target == "option" and disclosure_opt == "branded_content") else "normal"
        cp_mode = fault_mode if use_cp else "normal"

        site = LocalTikTokSwitchSite(
            initial_disclosure_on=initial_disclosure,
            behind_show_more=behind_show_more,
            has_copyright_switch=use_cp,
            disclosure_mode=disc_mode,
            your_brand_mode=yb_mode,
            branded_content_mode=bc_mode,
            copyright_mode=cp_mode,
            video_id=f"74223344556677{idx:05d}",
        )

        ctx = shared_browser.new_context(viewport={"width": 1280, "height": 720})
        site.install(ctx)
        page = ctx.new_page()
        page.set_default_timeout(5000)

        disc_needs_change = initial_disclosure != is_paid
        opt_needs_change = is_paid
        cp_needs_change = use_cp

        disc_stuck = disc_needs_change and disc_mode in ("never_changes", "slider_blocks_never_changes")
        opt_stuck = opt_needs_change and (
            (disclosure_opt == "your_brand" and yb_mode in ("never_changes", "slider_blocks_never_changes"))
            or (disclosure_opt == "branded_content" and bc_mode in ("never_changes", "slider_blocks_never_changes"))
        )
        cp_stuck = cp_needs_change and cp_mode in ("never_changes", "slider_blocks_never_changes")

        try:
            if disc_stuck or opt_stuck or cp_stuck:
                with pytest.raises(StepError):
                    tk.upload_video(
                        ctx,
                        page,
                        video_path=video,
                        caption=f"Prop clip {idx}",
                        expected_handle=OWN_HANDLE,
                        is_paid=is_paid,
                        disclosure=disclosure_opt,
                        require_copyright_check=use_cp,
                        copyright_timeout_s=0.6,
                        upload_timeout_s=12.0,
                    )
                assert "post_click" not in site.event_names()
            else:
                out = tk.upload_video(
                    ctx,
                    page,
                    video_path=video,
                    caption=f"Prop clip {idx}",
                    expected_handle=OWN_HANDLE,
                    is_paid=is_paid,
                    disclosure=disclosure_opt,
                    require_copyright_check=use_cp,
                    copyright_timeout_s=0.6,
                    upload_timeout_s=12.0,
                )
                assert out.post_id == f"74223344556677{idx:05d}"
                assert site.event_names().count("post_click") == 1
                assert site.last_post_state.get("disclosure_on") is is_paid
                assert site.change_count("disclosure") == (1 if disc_needs_change else 0)
                if is_paid:
                    assert site.last_post_state.get(disclosure_opt) is True
                    assert site.change_count(disclosure_opt) == 1
                if use_cp:
                    assert site.last_post_state.get("copyright_on") is True
                    assert site.change_count("copyright") == 1
        finally:
            ctx.close()

    _prop()
