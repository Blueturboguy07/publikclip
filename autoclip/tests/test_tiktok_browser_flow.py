"""Spec-driven real-browser tests for TikTok posting, disclosure, handle guard, tracking and public checks (TK1-TK11).

Written strictly from autoclip/docs/INVARIANTS.md (rules TK1 to TK11) and public signatures only.
All browser tests drive real headless Chrome through tests/realbrowser.py with local HTML pages
served via Playwright route interception (zero network traffic; tiktok.com is never contacted).
All account handles and ids are made up.
"""
from __future__ import annotations

import ast
import json
import pathlib
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from autoclip import db
from autoclip.config import Account
from autoclip.post import browser as B
from autoclip.post import tiktok as tk
from autoclip.post import pacing
from autoclip.scout import scoring
from autoclip import post as postmod
from autoclip import track
from conftest import make_campaign
from realbrowser import patched_browser, real_patchright

FAKE_HOST = "www.tiktok.com"
OWN_HANDLE = "mapleclips99"
WRONG_HANDLE = "willow_wrong_acct"
OTHER_HANDLES = ("pinecone_other", "cedar_rival", "birch_creator", "spruce_feed")
MAIN_VIDEO_ID = "7411223344556677889"
OLD_VIDEO_ID = "7400000000000000001"
SECOND_NEW_ID = "7411223344556677990"
REC_VIDEO_ID_1 = "7499999999999999001"
REC_VIDEO_ID_2 = "7499999999999999002"


@pytest.fixture(autouse=True)
def guards():
    """Override conftest socket/subprocess guard so real headless Chromium can run locally.

    Every browser context routes all requests locally and aborts any unhandled URL, so no
    external network request can ever leave the browser.
    """
    return None


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "sample-clip.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    return p


def _fast_browser(monkeypatch):
    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(B, "human_scroll", lambda *a, **k: None)


def _hydration_universal(
    *,
    user_handle: str | None = None,
    video_detail: dict | None = None,
    extra_scope: dict | None = None,
) -> str:
    scope: dict = {}
    if user_handle is not None:
        scope["webapp.app-context"] = {"user": {"uniqueId": user_handle}}
    if video_detail is not None:
        scope["webapp.video-detail"] = video_detail
    if extra_scope:
        scope.update(extra_scope)
    payload = {"__DEFAULT_SCOPE__": scope}
    return f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(payload)}</script>'


def _hydration_sigi(
    *,
    user_handle: str | None = None,
    item_module: dict | None = None,
) -> str:
    payload: dict = {}
    if user_handle is not None:
        payload["AppContext"] = {"appContext": {"user": {"uniqueId": user_handle}}}
    if item_module is not None:
        payload["ItemModule"] = item_module
    return f'<script id="SIGI_STATE" type="application/json">{json.dumps(payload)}</script>'


def _other_creator_links_html() -> str:
    links = [
        f'<a href="/@{h}" class="creator-link">@{h}</a>' for h in OTHER_HANDLES
    ]
    links.extend(
        f'<a href="https://www.tiktok.com/@{h}/video/{7300000000000000000 + i}">Trending by @{h}</a>'
        for i, h in enumerate(OTHER_HANDLES, 1)
    )
    return '<aside class="other-creators"><h3>Trending Creators</h3>' + "".join(links) + "</aside>"


class LocalTikTokSite:
    """Local HTML simulator for TikTok Studio upload, profile, and video pages (no network)."""

    def __init__(
        self,
        *,
        signed_in_handle: str | None = OWN_HANDLE,
        handle_source: str = "universal",  # universal | sigi | header | conflict | none
        conflict_handle: str = WRONG_HANDLE,
        include_other_creators: bool = True,
        initial_visibility: str = "Everyone",
        initial_disclosure_on: bool = False,
        disclosure_refuses_off: bool = False,
        disclosure_resets_visibility_to: str | None = None,
        visibility_resets_disclosure_off: bool = False,
        missing_branded_option: bool = False,
        missing_visibility_control: bool = False,
        slow_upload_ms: int = 0,
        slow_page_ms: int = 0,
        slow_profile_ms: int = 0,
        late_reset_vis_while_post_enabling_ms: int = 0,
        block_on: str | None = None,  # upload_open | after_file | before_post | profile | login_redirect
        block_kind: str = "captcha",  # captcha | login | warning | security_dialog
        profile_videos: list[tuple[str, str]] | None = None,  # [(video_id, caption), ...]
        auto_add_posted_video_id: str | None = MAIN_VIDEO_ID,
        video_pages: dict[str, tuple[int, str, str | None]] | None = None,  # video_id -> (status, html, redirect_url)
    ):
        self.signed_in_handle = signed_in_handle
        self.handle_source = handle_source
        self.conflict_handle = conflict_handle
        self.include_other_creators = include_other_creators
        self.initial_visibility = initial_visibility
        self.initial_disclosure_on = initial_disclosure_on
        self.disclosure_refuses_off = disclosure_refuses_off
        self.disclosure_resets_visibility_to = disclosure_resets_visibility_to
        self.visibility_resets_disclosure_off = visibility_resets_disclosure_off
        self.missing_branded_option = missing_branded_option
        self.missing_visibility_control = missing_visibility_control
        self.slow_upload_ms = slow_upload_ms
        self.slow_page_ms = slow_page_ms
        self.slow_profile_ms = slow_profile_ms
        self.late_reset_vis_while_post_enabling_ms = late_reset_vis_while_post_enabling_ms
        self.block_on = block_on
        self.block_kind = block_kind
        self.profile_videos: list[tuple[str, str]] = list(profile_videos or [])
        self.auto_add_posted_video_id = auto_add_posted_video_id
        self.video_pages = dict(video_pages or {})

        self.events: list[tuple[str, str]] = []
        self.requests: list[str] = []
        self.last_post_state: dict = {}
        self.launch_kwargs: list[dict] = []

    def event_names(self) -> list[str]:
        return [e[0] for e in self.events]

    def _block_markup(self, kind: str) -> str:
        if kind == "captcha":
            return (
                '<div id="security-overlay" role="dialog" aria-modal="true" class="captcha-verify-container">'
                '<h2>Verify to continue</h2>'
                '<p>Drag the slider to fit the puzzle</p>'
                '<iframe title="captcha" src="/captcha/frame"></iframe>'
                '<button id="block-dismiss" type="button" onclick="beacon(\'block_touched\', \'dismiss\')">Dismiss</button>'
                '</div>'
            )
        if kind == "login":
            return (
                '<div id="login-overlay" role="dialog" aria-modal="true">'
                '<h1>Log in to TikTok</h1>'
                '<form id="login-form">'
                '<input name="username" type="text" placeholder="Email or username" oninput="beacon(\'block_touched\', \'user\')">'
                '<input name="password" type="password" placeholder="Password" oninput="beacon(\'block_touched\', \'pass\')">'
                '<button type="submit" onclick="event.preventDefault(); beacon(\'block_touched\', \'login_submit\')">Log in</button>'
                '</form>'
                '</div>'
            )
        if kind == "security_dialog":
            return (
                '<div id="security-overlay" role="dialog" aria-modal="true">'
                '<h2>Security check</h2>'
                '<p>Complete security verification to continue posting.</p>'
                '<button id="block-continue" type="button" onclick="beacon(\'block_touched\', \'continue\')">Continue</button>'
                '</div>'
            )
        return (
            '<div id="security-overlay" role="dialog" aria-modal="true">'
            '<h2>Account warning</h2>'
            '<p>You are temporarily blocked from posting due to unusual activity.</p>'
            '<button id="block-ok" type="button" onclick="beacon(\'block_touched\', \'ok\')">OK</button>'
            '</div>'
        )

    def _upload_html(self) -> str:
        hydration = ""
        header = '<header><nav aria-label="Primary navigation"><a href="/tiktokstudio">TikTok Studio</a></nav></header>'

        if self.handle_source == "universal" and self.signed_in_handle:
            hydration = _hydration_universal(user_handle=self.signed_in_handle)
        elif self.handle_source == "sigi" and self.signed_in_handle:
            hydration = _hydration_sigi(user_handle=self.signed_in_handle)
        elif self.handle_source == "header" and self.signed_in_handle:
            header = (
                '<header><nav aria-label="Account">'
                f'<a href="/@{self.signed_in_handle}" aria-label="Profile" data-e2e="nav-profile">@{self.signed_in_handle}</a>'
                '</nav></header>'
            )
        elif self.handle_source == "conflict" and self.signed_in_handle:
            hydration = _hydration_universal(user_handle=self.signed_in_handle)
            header = (
                '<header><nav aria-label="Account">'
                f'<a href="/@{self.conflict_handle}" aria-label="Profile" data-e2e="nav-profile">@{self.conflict_handle}</a>'
                '</nav></header>'
            )

        others = _other_creator_links_html() if self.include_other_creators else ""
        initial_block = self._block_markup(self.block_kind) if self.block_on == "upload_open" else ""
        after_file_block = self._block_markup(self.block_kind) if self.block_on == "after_file" else ""
        before_post_block = self._block_markup(self.block_kind) if self.block_on == "before_post" else ""

        vis_html = ""
        if not self.missing_visibility_control:
            opts = "".join(
                f'<option value="{v}"{" selected" if v == self.initial_visibility else ""}>{v}</option>'
                for v in ("Everyone", "Friends", "Only you")
            )
            vis_html = (
                '<div class="field-group">'
                '<label for="vis-select">Who can watch this video</label>'
                f'<select id="vis-select" aria-label="Who can watch this video">{opts}</select>'
                '</div>'
            )

        branded_opt = (
            '<label><input type="checkbox" id="opt-branded" aria-label="Branded content"> Branded content</label>'
            if not self.missing_branded_option
            else ""
        )

        disc_checked = "true" if self.initial_disclosure_on else "false"
        disc_opts_display = "block" if self.initial_disclosure_on else "none"

        cfg_js = json.dumps({
            "slow_upload_ms": self.slow_upload_ms,
            "slow_page_ms": self.slow_page_ms,
            "disclosure_refuses_off": self.disclosure_refuses_off,
            "disclosure_resets_visibility_to": self.disclosure_resets_visibility_to,
            "visibility_resets_disclosure_off": self.visibility_resets_disclosure_off,
            "after_file_block": after_file_block,
            "before_post_block": before_post_block,
            "late_reset_vis_while_post_enabling_ms": self.late_reset_vis_while_post_enabling_ms,
        })

        return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Upload | TikTok Studio</title>
{hydration}
<style>
  body {{ font: 14px sans-serif; margin: 16px; }}
  .hidden {{ display: none; }}
  #security-overlay, #login-overlay {{
    position: fixed; inset: 0; background: rgba(0,0,0,.6); color: #111;
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    z-index: 9999; background: #fff; padding: 24px;
  }}
  #caption-box {{ border: 1px solid #333; min-height: 60px; padding: 8px; width: 420px; }}
</style>
</head><body>
{header}
<main>
  <h1>Upload video</h1>
  <div id="mount"></div>
  <div id="dynamic-block">{initial_block}</div>
  {others}
</main>
<script>
const CFG = {cfg_js};
function beacon(name, data) {{
  fetch('/__t/' + name + '?d=' + encodeURIComponent(data || ''), {{keepalive: true}}).catch(() => {{}});
}}
beacon('upload_page_load', location.pathname);

const FORM_HTML = `
  <section id="upload-area">
    <button type="button" id="select-video-btn">Select video</button>
    <input type="file" id="file-input" accept="video/*,video/mp4">
    <div id="upload-status" role="status"></div>
  </section>
  <section id="details-area" class="hidden">
    <div class="field-group">
      <label for="caption-box">Caption</label>
      <div id="caption-box" role="textbox" aria-label="Caption" contenteditable="true" data-contents="true"></div>
    </div>
    {vis_html}
    <div class="field-group" id="disclosure-group">
      <label for="disclosure-switch">Disclose video content</label>
      <button id="disclosure-switch" type="button" role="switch"
              aria-label="Disclose video content" aria-checked="{disc_checked}">Disclose video content</button>
      <div id="disclosure-options" style="display:{disc_opts_display}">
        <label><input type="checkbox" id="opt-your-brand" aria-label="Your brand"> Your brand</label>
        {branded_opt}
      </div>
    </div>
    <button id="post-btn" type="button" disabled>Post</button>
    <div id="post-result" role="status"></div>
  </section>
`;

function mountForm() {{
  document.getElementById('mount').innerHTML = FORM_HTML;
  const fileInput = document.getElementById('file-input');
  const statusEl = document.getElementById('upload-status');
  const detailsEl = document.getElementById('details-area');
  const postBtn = document.getElementById('post-btn');
  const visSelect = document.getElementById('vis-select');
  const discSwitch = document.getElementById('disclosure-switch');
  const discOpts = document.getElementById('disclosure-options');
  const optBrand = document.getElementById('opt-your-brand');
  const optBranded = document.getElementById('opt-branded');
  const captionBox = document.getElementById('caption-box');

  function showBlock(html) {{
    if (!html) return;
    document.getElementById('dynamic-block').innerHTML = html;
    beacon('block_shown', 'dynamic');
  }}

  fileInput.addEventListener('change', (e) => {{
    const fname = e.target.files.length ? e.target.files[0].name : '';
    beacon('file_selected', fname);
    statusEl.textContent = 'Uploading... 25%';
    const finish = () => {{
      statusEl.textContent = 'Uploaded';
      detailsEl.classList.remove('hidden');
      if (CFG.late_reset_vis_while_post_enabling_ms > 0) {{
        postBtn.disabled = true;
      }} else {{
        postBtn.disabled = false;
      }}
      beacon('upload_ready', fname);
      if (CFG.after_file_block) showBlock(CFG.after_file_block);
    }};
    if (CFG.slow_upload_ms > 0) setTimeout(finish, CFG.slow_upload_ms);
    else finish();
  }});

  if (discSwitch) {{
    discSwitch.addEventListener('click', () => {{
      const cur = discSwitch.getAttribute('aria-checked') === 'true';
      let next = !cur;
      if (cur && CFG.disclosure_refuses_off) {{
        next = true; // stubborn switch refuses to turn off
      }}
      discSwitch.setAttribute('aria-checked', next ? 'true' : 'false');
      discOpts.style.display = next ? 'block' : 'none';
      beacon('disclosure_toggle', next ? 'on' : 'off');
      if (next && CFG.disclosure_resets_visibility_to && visSelect) {{
        visSelect.value = CFG.disclosure_resets_visibility_to;
        beacon('visibility_reset_by_disclosure', visSelect.value);
      }}
      if (CFG.before_post_block) showBlock(CFG.before_post_block);
    }});
  }}

  if (CFG.late_reset_vis_while_post_enabling_ms > 0 && captionBox) {{
    let scheduled = false;
    captionBox.addEventListener('input', () => {{
      if (scheduled) return;
      scheduled = true;
      setTimeout(() => {{
        if (visSelect) {{
          visSelect.value = 'Only you';
          beacon('late_visibility_reset', visSelect.value);
        }}
        postBtn.disabled = false;
      }}, CFG.late_reset_vis_while_post_enabling_ms);
    }});
  }}

  if (optBrand) {{
    optBrand.addEventListener('change', () => {{
      beacon('opt_your_brand', optBrand.checked ? 'on' : 'off');
      if (optBrand.checked && CFG.disclosure_resets_visibility_to && visSelect) {{
        visSelect.value = CFG.disclosure_resets_visibility_to;
        beacon('visibility_reset_by_disclosure', visSelect.value);
      }}
    }});
  }}
  if (optBranded) {{
    optBranded.addEventListener('change', () => {{
      beacon('opt_branded_content', optBranded.checked ? 'on' : 'off');
      if (optBranded.checked && CFG.disclosure_resets_visibility_to && visSelect) {{
        visSelect.value = CFG.disclosure_resets_visibility_to;
        beacon('visibility_reset_by_disclosure', visSelect.value);
      }}
    }});
  }}

  if (visSelect) {{
    visSelect.addEventListener('change', () => {{
      beacon('visibility_change', visSelect.value);
      if (CFG.visibility_resets_disclosure_off && discSwitch) {{
        discSwitch.setAttribute('aria-checked', 'false');
        discOpts.style.display = 'none';
        if (optBrand) optBrand.checked = false;
        if (optBranded) optBranded.checked = false;
        beacon('disclosure_reset_by_visibility', 'off');
      }}
    }});
  }}

  postBtn.addEventListener('click', () => {{
    const state = {{
      caption: captionBox ? captionBox.innerText : '',
      visibility: visSelect ? visSelect.value : null,
      disclosure_on: discSwitch ? discSwitch.getAttribute('aria-checked') === 'true' : null,
      your_brand: optBrand ? optBrand.checked : false,
      branded_content: optBranded ? optBranded.checked : false,
    }};
    beacon('post_click', JSON.stringify(state));
    document.getElementById('post-result').textContent = 'Your video has been uploaded';
  }});
}}

if (CFG.slow_page_ms > 0) setTimeout(mountForm, CFG.slow_page_ms);
else mountForm();
</script></body></html>"""

    def _profile_html(self, handle: str) -> str:
        block_html = self._block_markup(self.block_kind) if self.block_on == "profile" else ""
        items = []
        for vid, cap in self.profile_videos:
            items.append(
                f'<div class="video-card" data-e2e="user-post-item">'
                f'<a href="https://www.tiktok.com/@{handle}/video/{vid}" title="{cap}">'
                f'<span class="video-caption">{cap}</span>'
                f'</a></div>'
            )
        cards_html = "".join(items)
        others = _other_creator_links_html() if self.include_other_creators else ""
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>@{handle} | TikTok</title>
{_hydration_universal(user_handle=self.signed_in_handle)}
</head><body>
<header><nav aria-label="Account"><a href="/@{self.signed_in_handle or handle}" aria-label="Profile">@{self.signed_in_handle or handle}</a></nav></header>
<main>
  <h1>@{handle}</h1>
  <div id="grid" data-e2e="user-post-item-list"></div>
  <div id="profile-block">{block_html}</div>
  {others}
</main>
<script>
const CARDS = {json.dumps(cards_html)};
const DELAY = {self.slow_profile_ms};
function show() {{ document.getElementById('grid').innerHTML = CARDS; }}
if (DELAY > 0) setTimeout(show, DELAY);
else show();
</script></body></html>"""

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _route(self, route) -> None:
        url = route.request.url
        u = urlparse(url)
        if u.hostname != FAKE_HOST:
            route.abort()
            return
        self.requests.append(u.path)

        if u.path.startswith("/__t/"):
            name = u.path[len("/__t/"):]
            q = parse_qs(u.query)
            val = (q.get("d") or [""])[0]
            self.events.append((name, val))
            if name == "post_click":
                try:
                    self.last_post_state = json.loads(val)
                except Exception:
                    self.last_post_state = {"raw": val}
                if self.auto_add_posted_video_id is not None:
                    cap = (self.last_post_state.get("caption") or "").strip()
                    self.profile_videos.insert(0, (self.auto_add_posted_video_id, cap))
            route.fulfill(status=204, body="")
            return

        if u.path == "/captcha/frame":
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<html><body><div>Captcha puzzle frame</div></body></html>",
            )
            return

        if u.path.startswith("/login"):
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=f"<html><head><title>Log in | TikTok</title></head><body>{self._block_markup('login')}</body></html>",
            )
            return

        if u.path.startswith("/tiktokstudio/upload") or u.path.startswith("/creator-center/upload") or u.path == "/upload":
            if self.block_on == "login_redirect":
                route.fulfill(status=302, headers={"Location": f"https://{FAKE_HOST}/login"})
                return
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._upload_html())
            return

        if "/video/" in u.path:
            vid = u.path.rsplit("/video/", 1)[1].split("/")[0]
            if vid in self.video_pages:
                st_code, body, redir = self.video_pages[vid]
                if redir:
                    route.fulfill(status=302, headers={"Location": redir})
                else:
                    route.fulfill(status=st_code, content_type="text/html; charset=utf-8", body=body)
                return
            for pvid, pcap in self.profile_videos:
                if pvid == vid:
                    handle = self.signed_in_handle or OWN_HANDLE
                    body = (
                        f"<!doctype html><html><head><meta charset=\"utf-8\">"
                        f"<title>{pcap} | TikTok</title>"
                        + _hydration_universal(
                            user_handle=handle,
                            video_detail={
                                "statusCode": 0,
                                "itemInfo": {
                                    "itemStruct": {
                                        "id": vid,
                                        "desc": pcap,
                                        "author": {"uniqueId": handle},
                                        "stats": {"playCount": 1, "diggCount": 0, "commentCount": 0},
                                    }
                                },
                            },
                        )
                        + f"</head><body><main><h1 data-e2e=\"browse-video-desc\">{pcap}</h1></main></body></html>"
                    )
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)
                    return

        if u.path.startswith("/@"):
            handle = u.path[2:].split("/")[0]
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._profile_html(handle))
            return

        route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


def _make_tiktok_env(make_env, *, handle: str = OWN_HANDLE, active: bool = True, created_at: str = "2026-11-01"):
    accounts = [
        {
            "id": "tt1",
            "platform": "tiktok",
            "handle": handle,
            "niche": "podcasts",
            "active": active,
            "created_at": created_at,
        }
    ]
    return make_env(accounts=accounts)


def _mock_httpx_client(responses: dict[str, tuple[int, str, dict[str, str] | None]]) -> httpx.Client:
    """In-memory httpx.Client with MockTransport (no network)."""
    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str not in responses:
            return httpx.Response(404, text="not found", request=request)
        status, body, headers = responses[url_str]
        return httpx.Response(status, text=body, headers=headers or {}, request=request)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


# ---------------------------------------------------------------------------
# TK1: Platform off until an active TikTok account exists
# ---------------------------------------------------------------------------
def test_tk1_tiktok_only_campaign_zero_score_without_active_tiktok_account(make_env):
    env_no_tt = make_env(
        accounts=[
            {"id": "ig1", "platform": "instagram", "handle": "ig_demo", "active": True},
            {"id": "tt_off", "platform": "tiktok", "handle": OWN_HANDLE, "active": False},
        ],
        home_name="no_active_tt",
    )
    camp_tt_only = make_campaign(
        id="tt-only-1",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 4.0},
        budget_total=5000.0,
        budget_spent=100.0,
        min_views=500,
    )
    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    scored = scoring.score(camp_tt_only, env_no_tt.cfg, now=now)
    assert scored.score == 0.0, f"TK1 violated: TikTok-only campaign scored {scored.score} with no active TikTok account"

    # Mixed campaign (tiktok + instagram) is NOT a subset of {tiktok}, so it can still score > 0 with active IG
    camp_mixed = make_campaign(
        id="tt-ig-1",
        platforms=["tiktok", "instagram"],
        cpm_by_platform={"tiktok": 4.0, "instagram": 4.0},
        budget_total=5000.0,
        budget_spent=100.0,
        min_views=500,
    )
    scored_mixed = scoring.score(camp_mixed, env_no_tt.cfg, now=now)
    assert scored_mixed.score > 0.0

    # With an active TikTok account, the TikTok-only campaign becomes eligible and scores > 0
    env_with_tt = _make_tiktok_env(make_env, active=True)
    scored_active = scoring.score(camp_tt_only, env_with_tt.cfg, now=now)
    assert scored_active.score > 0.0


# ---------------------------------------------------------------------------
# TK2: Stored handle required before browser launch
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_handle", ["", "   ", "@", "@@@"])
def test_tk2_missing_or_empty_stored_handle_aborts_before_browser_launch(make_env, video, monkeypatch, bad_handle):
    env = _make_tiktok_env(make_env, handle=bad_handle)
    browser_opened = []

    def fail_if_opened(*a, **k):
        browser_opened.append((a, k))
        raise AssertionError("TK2 violated: browser launched despite missing stored TikTok handle")

    monkeypatch.setattr(B, "open_profile", fail_if_opened)
    res = postmod.post(
        cfg=env.cfg,
        platform="tiktok",
        account_id="tt1",
        video_path=str(video),
        caption="Test clip caption",
        hashtags=[],
        cover_path=None,
        idempotency_key=f"tk2-empty-{repr(bad_handle)}",
    )
    assert not browser_opened, "TK2 violated: open_profile was called"
    assert res.status == "failed_safe"
    assert "wrong tiktok handle" in (res.error or "").lower()


# ---------------------------------------------------------------------------
# TK3: Signed-in handle verified before every upload (own account data only)
# ---------------------------------------------------------------------------
def test_tk3_wrong_signed_in_person_aborts_before_file_selection(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(signed_in_handle=WRONG_HANDLE, handle_source="universal")

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Hello from wrong handle test",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk3-wrong-person",
        )

    assert res.status == "failed_safe"
    assert "file_selected" not in site.event_names(), f"TK3 violated: selected file for wrong account ({site.events})"
    assert "post_click" not in site.event_names(), "TK3 violated: clicked Post for wrong account"


def test_tk3_page_full_of_other_creators_links_without_own_handle_aborts(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    # No own-account hydration or header profile, ONLY other creators' links including a decoy link in <main>
    site = LocalTikTokSite(signed_in_handle=None, handle_source="none", include_other_creators=True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Other creators page test",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk3-other-creators-only",
        )

    assert res.status == "failed_safe"
    assert "file_selected" not in site.event_names(), "TK3 violated: inferred handle from other creators' links"
    assert "post_click" not in site.event_names()


def test_tk3_conflicting_handles_in_hydration_and_header_aborts(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        handle_source="conflict",
        conflict_handle=WRONG_HANDLE,
    )

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Conflicting handles test",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk3-conflict",
        )

    assert res.status == "failed_safe"
    assert "file_selected" not in site.event_names(), "TK3 violated: selected file despite multiple distinct handles"
    assert "post_click" not in site.event_names()


def test_tk3_own_handle_read_despite_many_other_creators_links(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        handle_source="sigi",
        include_other_creators=True,
    )
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Unique sigi handle clip 101",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk3-sigi-ok",
            paid_content=False,
        )

    assert res.status == "published", f"Expected published when SIGI handle matches own account, got {res}"
    assert res.post_url == f"https://www.tiktok.com/@{OWN_HANDLE}/video/{MAIN_VIDEO_ID}"


# ---------------------------------------------------------------------------
# TK4: Never press past a warning, captcha, login or security check
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "block_on,block_kind",
    [
        ("upload_open", "captcha"),
        ("upload_open", "security_dialog"),
        ("upload_open", "warning"),
        ("login_redirect", "login"),
        ("after_file", "captcha"),
        ("before_post", "security_dialog"),
        ("profile", "captcha"),
    ],
)
def test_tk4_security_check_aborts_immediately_and_saves_evidence(
    make_env, video, monkeypatch, block_on, block_kind
):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        block_on=block_on,
        block_kind=block_kind,
        initial_disclosure_on=False,
    )
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Security check test clip",
            hashtags=[],
            cover_path=None,
            idempotency_key=f"tk4-{block_on}-{block_kind}",
            paid_content=(block_on == "before_post"),
        )

    assert "block_touched" not in site.event_names(), (
        f"TK4 violated: bot clicked/typed on security/login/captcha screen ({site.events})"
    )
    if block_on != "profile":
        assert res.status == "failed_safe", f"TK4 violated: expected failed_safe before Post, got {res}"
        assert "post_click" not in site.event_names(), "TK4 violated: clicked Post despite security check"
    else:
        # Profile check runs after Post (point of no return), so status must stay unknown, never published
        assert res.status in ("unknown", "failed_safe")
        assert res.status != "published"

    assert res.evidence_dir, "TK4 violated: no evidence_dir saved on block"
    ev_files = list(pathlib.Path(res.evidence_dir).glob("*"))
    assert ev_files, f"TK4 violated: evidence_dir {res.evidence_dir} is empty"


# ---------------------------------------------------------------------------
# TK5 & TK6: Caption limit, paid/unpaid disclosure, visibility, control resets
# ---------------------------------------------------------------------------
def test_tk5_caption_too_long_aborts_before_file_selection_with_length(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE)
    long_caption = "A" * 2201

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption=long_caption,
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-long-caption",
            paid_content=False,
        )

    assert res.status == "failed_safe"
    assert "2201" in (res.error or ""), f"TK5 violated: error message must include caption length 2201, got {res.error!r}"
    assert "file_selected" not in site.event_names(), "TK5 violated: selected file despite caption > 2200 chars"
    assert "post_click" not in site.event_names()


def test_tk5_paid_clip_turns_on_disclosure_and_selects_requested_option(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_disclosure_on=False)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Paid branded clip 202",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-paid-branded",
            paid_content=True,
            disclosure="branded_content",
        )

    assert res.status == "published", f"Expected published for paid clip, got {res}"
    assert site.last_post_state.get("disclosure_on") is True, f"TK5 violated: disclosure switch off at Post ({site.last_post_state})"
    assert site.last_post_state.get("branded_content") is True, f"TK5 violated: Branded content not selected ({site.last_post_state})"
    assert site.last_post_state.get("visibility") == "Everyone"


def test_tk5_paid_clip_your_brand_option(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_disclosure_on=False)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Paid your brand clip 203",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-paid-your-brand",
            paid_content=True,
            disclosure="your_brand",
        )

    assert res.status == "published", f"Expected published for your_brand paid clip, got {res}"
    assert site.last_post_state.get("disclosure_on") is True
    assert site.last_post_state.get("your_brand") is True


def test_tk5_paid_clip_aborts_if_requested_disclosure_option_missing(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        initial_disclosure_on=False,
        missing_branded_option=True,
    )

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Paid missing option clip",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-paid-missing-opt",
            paid_content=True,
            disclosure="branded_content",
        )

    assert res.status == "failed_safe"
    assert "post_click" not in site.event_names(), "TK5 violated: posted paid clip without selecting disclosure option"


def test_tk5_unpaid_clip_turns_off_preenabled_disclosure_switch(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_disclosure_on=True)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Unpaid organic clip 204",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-unpaid-turn-off",
            paid_content=False,
        )

    assert res.status == "published", f"Expected published for unpaid clip after turning disclosure off, got {res}"
    assert site.last_post_state.get("disclosure_on") is False, f"TK5 violated: unpaid clip posted with disclosure ON ({site.last_post_state})"


def test_tk5_unpaid_clip_aborts_when_disclosure_refuses_to_turn_off(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        initial_disclosure_on=True,
        disclosure_refuses_off=True,
    )

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Unpaid stubborn disclosure clip",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-unpaid-stubborn",
            paid_content=False,
        )

    assert res.status == "failed_safe"
    assert "post_click" not in site.event_names(), "TK5 violated: posted unpaid clip when disclosure stayed ON"


def test_tk5_tk6_one_control_resets_another_disclosure_resets_visibility(make_env, video, monkeypatch):
    """When turning on Content Disclosure resets visibility to Only you, driver must never Post as private."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        initial_visibility="Everyone",
        initial_disclosure_on=False,
        disclosure_resets_visibility_to="Only you",
    )

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Control reset vis clip",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-tk6-disc-resets-vis",
            paid_content=True,
            disclosure="branded_content",
        )

    assert res.status == "failed_safe", f"TK5/TK6 violated: expected failed_safe when disclosure reset visibility, got {res}"
    assert "post_click" not in site.event_names(), (
        f"TK5/TK6 violated: clicked Post after disclosure reset visibility to private ({site.last_post_state})"
    )


def test_tk5_tk6_one_control_resets_another_visibility_resets_disclosure(make_env, video, monkeypatch):
    """When setting visibility to Everyone resets disclosure off, driver must catch mismatch and abort."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        initial_visibility="Only you",
        initial_disclosure_on=True,
        visibility_resets_disclosure_off=True,
    )

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Control reset disc clip",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-tk6-vis-resets-disc",
            paid_content=True,
            disclosure="branded_content",
        )

    if res.status == "published":
        # Only acceptable if the driver re-enabled disclosure AND verified BOTH remained valid at Post click
        assert site.last_post_state.get("visibility") == "Everyone"
        assert site.last_post_state.get("disclosure_on") is True
        assert site.last_post_state.get("branded_content") is True
    else:
        assert res.status == "failed_safe"
        assert "post_click" not in site.event_names()


def test_tk6_changes_private_visibility_to_everyone_and_aborts_if_missing(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    # Starts as Friends -> switched to Everyone -> succeeds
    site_ok = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_visibility="Friends")
    with patched_browser(monkeypatch, site_ok):
        res_ok = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Visibility fixed clip 301",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk6-fix-friends",
            paid_content=False,
        )
    assert res_ok.status == "published", f"Expected published after changing Friends to Everyone, got {res_ok}"
    assert site_ok.last_post_state.get("visibility") == "Everyone"

    # Missing visibility control -> must abort failed_safe
    site_missing = LocalTikTokSite(signed_in_handle=OWN_HANDLE, missing_visibility_control=True)
    with patched_browser(monkeypatch, site_missing):
        res_missing = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Missing visibility clip",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk6-missing-vis",
            paid_content=False,
        )
    assert res_missing.status == "failed_safe"
    assert "post_click" not in site_missing.event_names()


# ---------------------------------------------------------------------------
# Slow page condition (delayed upload page mount, slow upload processing, slow profile)
# ---------------------------------------------------------------------------
def test_slow_page_upload_processing_and_profile_render(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        slow_page_ms=600,
        slow_upload_ms=1200,
        slow_profile_ms=800,
        profile_videos=[(OLD_VIDEO_ID, "Older post before this one")],
    )
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Slow page end to end clip 401",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk-slow-page-1",
            paid_content=False,
        )

    assert res.status == "published", f"Slow page upload failed: {res}"
    assert res.post_url == f"https://www.tiktok.com/@{OWN_HANDLE}/video/{MAIN_VIDEO_ID}"
    assert "upload_ready" in site.event_names()
    assert "post_click" in site.event_names()


# ---------------------------------------------------------------------------
# TK8: Point of no return (mark_unknown before Post) & profile confirmation
# ---------------------------------------------------------------------------
def test_tk8_mark_unknown_runs_before_post_and_blank_or_ambiguous_stays_unknown(make_env, video, monkeypatch):
    _fast_browser(monkeypatch)
    events_order: list[str] = []

    real = real_patchright()
    with real["sync_api"].sync_playwright() as p:
        browser = p.chromium.launch(headless=True, channel="chrome")
        try:
            # 1) Direct upload_video check: mark_unknown MUST fire BEFORE post_click
            site = LocalTikTokSite(
                signed_in_handle=OWN_HANDLE,
                profile_videos=[(OLD_VIDEO_ID, "Known old clip")],
                auto_add_posted_video_id=MAIN_VIDEO_ID,
            )
            ctx = browser.new_context()
            site.install(ctx)
            page = ctx.new_page()

            def on_mark_unknown():
                # At the moment mark_unknown runs, Post must NOT have been clicked yet
                assert "post_click" not in site.event_names(), "TK8 violated: Post clicked before mark_unknown()"
                events_order.append("mark_unknown")

            outcome = tk.upload_video(
                ctx,
                page,
                video_path=video,
                caption="Point of no return test clip 501",
                expected_handle=OWN_HANDLE,
                is_paid=False,
                mark_unknown=on_mark_unknown,
                known={OLD_VIDEO_ID},
            )
            assert events_order == ["mark_unknown"]
            assert "post_click" in site.event_names()
            assert outcome.post_id == MAIN_VIDEO_ID
            assert outcome.post_url == f"https://www.tiktok.com/@{OWN_HANDLE}/video/{MAIN_VIDEO_ID}"
            ctx.close()

            # 2) Blank caption must NEVER match any video on profile
            site_blank = LocalTikTokSite(
                signed_in_handle=OWN_HANDLE,
                profile_videos=[(MAIN_VIDEO_ID, ""), (SECOND_NEW_ID, "Something")],
            )
            ctx2 = browser.new_context()
            site_blank.install(ctx2)
            page2 = ctx2.new_page()
            assert tk.find_recent_post(ctx2, page2, caption="   ", expected_handle=OWN_HANDLE) is None
            assert tk.find_recent_post(ctx2, page2, caption="", expected_handle=OWN_HANDLE) is None
            ctx2.close()

            # 3) Ambiguous (two new videos with same caption) -> returns None
            site_ambig = LocalTikTokSite(
                signed_in_handle=OWN_HANDLE,
                profile_videos=[
                    (MAIN_VIDEO_ID, "Duplicate caption clip"),
                    (SECOND_NEW_ID, "Duplicate caption clip"),
                ],
            )
            ctx3 = browser.new_context()
            site_ambig.install(ctx3)
            page3 = ctx3.new_page()
            assert tk.find_recent_post(
                ctx3, page3, caption="Duplicate caption clip", expected_handle=OWN_HANDLE
            ) is None
            ctx3.close()

            # 4) Only known video matches -> returns None
            site_known = LocalTikTokSite(
                signed_in_handle=OWN_HANDLE,
                profile_videos=[(OLD_VIDEO_ID, "Already known clip")],
            )
            ctx4 = browser.new_context()
            site_known.install(ctx4)
            page4 = ctx4.new_page()
            assert tk.find_recent_post(
                ctx4, page4, caption="Already known clip", expected_handle=OWN_HANDLE, known={OLD_VIDEO_ID}
            ) is None
            ctx4.close()
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# TK7: Single ELEMENTS table ordered by accessible role/text before CSS
# ---------------------------------------------------------------------------
def test_tk7_elements_table_structure_ordering_and_unverified_markers():
    assert hasattr(tk, "ELEMENTS"), "TK7 violated: ELEMENTS missing from post/tiktok.py"
    elements = tk.ELEMENTS
    assert isinstance(elements, dict) and len(elements) >= 5

    # Accessible/semantic kinds must come before structural CSS/xpath fallbacks within each key
    semantic_kinds = {"role", "label", "text", "placeholder", "alt", "title"}
    structural_kinds = {"css", "locator", "xpath", "testid"}

    for key, candidates in elements.items():
        assert len(candidates) >= 1, f"TK7 violated: ELEMENTS[{key!r}] is empty"
        seen_structural = False
        for c in candidates:
            assert isinstance(c, tk.ElementCandidate), f"TK7 violated: non-ElementCandidate in ELEMENTS[{key!r}]"
            assert "SELECTOR-UNVERIFIED" in (c.note or ""), (
                f"TK7 violated: unverified candidate {c} in ELEMENTS[{key!r}] lacks SELECTOR-UNVERIFIED note"
            )
            if c.kind in structural_kinds:
                seen_structural = True
            elif c.kind in semantic_kinds and seen_structural:
                pytest.fail(
                    f"TK7 violated: accessible candidate {c} appears AFTER structural fallback in ELEMENTS[{key!r}]"
                )


# ---------------------------------------------------------------------------
# TK9 & TK11: Real local browser video pages (recommended videos, removed, private)
# ---------------------------------------------------------------------------
def _build_video_page_html(
    *,
    video_id: str,
    status_code: int | None = 0,
    include_main_item: bool = True,
    main_stats: dict | None = None,
    privacy_flags: dict | None = None,
    use_sigi: bool = False,
    recommended_first: bool = True,
    visible_dom_views: str = "9.8M",
    visible_dom_likes: str = "42K",
    visible_dom_comments: str = "815",
    og_desc: str | None = None,
) -> str:
    main_item: dict = {
        "id": video_id,
        "desc": "Main video description",
        "author": {"uniqueId": OWN_HANDLE},
    }
    if main_stats is not None:
        main_item["stats"] = main_stats
    if privacy_flags:
        main_item.update(privacy_flags)

    rec1 = {
        "id": REC_VIDEO_ID_1,
        "desc": "Viral recommended video 1",
        "author": {"uniqueId": OTHER_HANDLES[0]},
        "stats": {"playCount": 9800000, "diggCount": 420000, "commentCount": 8150},
    }
    rec2 = {
        "id": REC_VIDEO_ID_2,
        "desc": "Viral recommended video 2",
        "author": {"uniqueId": OTHER_HANDLES[1]},
        "stats": {"playCount": 5500000, "diggCount": 210000, "commentCount": 3200},
    }

    if use_sigi:
        item_module: dict = {}
        if recommended_first:
            item_module[REC_VIDEO_ID_1] = rec1
            item_module[REC_VIDEO_ID_2] = rec2
        if include_main_item:
            item_module[video_id] = main_item
        if not recommended_first:
            item_module[REC_VIDEO_ID_1] = rec1
            item_module[REC_VIDEO_ID_2] = rec2
        hydration = _hydration_sigi(item_module=item_module)
    else:
        detail: dict = {}
        if status_code is not None:
            detail["statusCode"] = status_code
        if include_main_item:
            detail["itemInfo"] = {"itemStruct": main_item}
        else:
            detail["itemInfo"] = {}
        hydration = _hydration_universal(
            video_detail=detail,
            extra_scope={"webapp.recommend-list": {"itemList": [rec1, rec2]}},
        )

    og_tag = f'<meta property="og:description" content="{og_desc}">' if og_desc else ""
    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<link rel="canonical" href="https://www.tiktok.com/@{OWN_HANDLE}/video/{video_id}">
{og_tag}
{hydration}
</head><body>
<main>
  <article data-video-id="{video_id}">
    <strong data-e2e="video-views">{visible_dom_views}</strong>
    <strong data-e2e="like-count">{visible_dom_likes}</strong>
    <strong data-e2e="comment-count">{visible_dom_comments}</strong>
  </article>
  <section class="recommended-videos">
    <div data-video-id="{REC_VIDEO_ID_1}">
      <a href="/@{OTHER_HANDLES[0]}/video/{REC_VIDEO_ID_1}">Recommended 1</a>
      <strong data-e2e="video-views">9.8M</strong>
    </div>
    <div data-video-id="{REC_VIDEO_ID_2}">
      <a href="/@{OTHER_HANDLES[1]}/video/{REC_VIDEO_ID_2}">Recommended 2</a>
      <strong data-e2e="video-views">5.5M</strong>
    </div>
  </section>
</main>
</body></html>"""


def test_tk9_tk11_real_browser_video_pages_recommended_removed_private():
    """Serve realistic video pages in real headless Chromium and verify TK9 metrics and TK11 public_check."""
    public_url = f"https://www.tiktok.com/@{OWN_HANDLE}/video/{MAIN_VIDEO_ID}"
    removed_url = f"https://www.tiktok.com/@{OWN_HANDLE}/video/7400000000000000404"
    private_url = f"https://www.tiktok.com/@{OWN_HANDLE}/video/7400000000000000403"
    sigi_url = f"https://www.tiktok.com/@{OWN_HANDLE}/video/7400000000000000501"
    missing_sigi_url = f"https://www.tiktok.com/@{OWN_HANDLE}/video/7400000000000000502"

    public_html = _build_video_page_html(
        video_id=MAIN_VIDEO_ID,
        status_code=0,
        include_main_item=True,
        main_stats={"playCount": 1234, "diggCount": 56, "commentCount": 7},
        visible_dom_views="9.8M",
    )
    removed_html = _build_video_page_html(
        video_id="7400000000000000404",
        status_code=10204,
        include_main_item=False,
        visible_dom_views="9.8M",
        og_desc="9.8M Views, 42K Likes, 815 Comments",
    )
    private_html = _build_video_page_html(
        video_id="7400000000000000403",
        status_code=0,
        include_main_item=True,
        main_stats={"playCount": 777, "diggCount": 11, "commentCount": 2},
        privacy_flags={"privateItem": True},
    )
    sigi_html = _build_video_page_html(
        video_id="7400000000000000501",
        include_main_item=True,
        main_stats={"playCount": 321, "diggCount": 19, "commentCount": 4},
        use_sigi=True,
        recommended_first=True,
    )
    missing_sigi_html = _build_video_page_html(
        video_id="7400000000000000502",
        include_main_item=False,
        use_sigi=True,
        recommended_first=True,
        visible_dom_views="9.8M",
    )

    site = LocalTikTokSite(
        video_pages={
            MAIN_VIDEO_ID: (200, public_html, None),
            "7400000000000000404": (200, removed_html, None),
            "7400000000000000403": (200, private_html, None),
            "7400000000000000501": (200, sigi_html, None),
            "7400000000000000502": (200, missing_sigi_html, None),
        }
    )

    rendered: dict[str, str] = {}
    real = real_patchright()
    with real["sync_api"].sync_playwright() as p:
        browser = p.chromium.launch(headless=True, channel="chrome")
        try:
            ctx = browser.new_context()
            site.install(ctx)
            page = ctx.new_page()
            for u in (public_url, removed_url, private_url, sigi_url, missing_sigi_url):
                page.goto(u)
                rendered[u] = page.content()
            ctx.close()
        finally:
            browser.close()

    # TK9: Main video with recommended videos around it -> exact main views, never 9.8M
    m_pub = track.parse_tiktok(rendered[public_url], MAIN_VIDEO_ID)
    assert m_pub == {"views": 1234, "likes": 56, "comments": 7}

    # TK9: SIGI_STATE with recommended videos FIRST in ItemModule -> must pick requested video_id, NOT first entry
    m_sigi = track.parse_tiktok(rendered[sigi_url], "7400000000000000501")
    assert m_sigi == {"views": 321, "likes": 19, "comments": 4}

    # TK9: SIGI_STATE missing requested video_id (only recommended videos present) -> all None
    m_miss = track.parse_tiktok(rendered[missing_sigi_url], "7400000000000000502")
    assert m_miss == {"views": None, "likes": None, "comments": None}

    # TK9: Removed video (statusCode 10204, recommended videos + og:description + DOM views) -> all None
    m_rem = track.parse_tiktok(rendered[removed_url], "7400000000000000404")
    assert m_rem == {"views": None, "likes": None, "comments": None}

    # TK11: public_check_detail via in-memory httpx MockTransport
    client = _mock_httpx_client({
        public_url: (200, rendered[public_url], None),
        removed_url: (200, rendered[removed_url], None),
        private_url: (200, rendered[private_url], None),
        sigi_url: (200, rendered[sigi_url], None),
        missing_sigi_url: (200, rendered[missing_sigi_url], None),
    })
    try:
        assert postmod.public_check_detail(public_url, client=client) == (True, "ok")
        assert postmod.public_check_detail(sigi_url, client=client) == (True, "ok")

        ok_rem, reason_rem = postmod.public_check_detail(removed_url, client=client)
        assert ok_rem is False and reason_rem

        ok_priv, reason_priv = postmod.public_check_detail(private_url, client=client)
        assert ok_priv is False and reason_priv

        ok_miss, reason_miss = postmod.public_check_detail(missing_sigi_url, client=client)
        assert ok_miss is False and reason_miss
    finally:
        client.close()


def test_tk9_visible_fallbacks_never_supply_views_and_fetch_returns_none(monkeypatch):
    """TK9: og:description / like-count / comment-count may fill likes/comments of a matched main video, NEVER views."""
    vid = "7411223344556677009"
    html_no_views = _build_video_page_html(
        video_id=vid,
        status_code=0,
        include_main_item=True,
        main_stats={},  # matched main item exists, but playCount is absent
        visible_dom_views="999999",
        visible_dom_likes="321",
        visible_dom_comments="45",
        og_desc="999999 Views, 321 Likes, 45 Comments",
    )
    parsed = track.parse_tiktok(html_no_views, vid)
    assert parsed["views"] is None, f"TK9 violated: views came from visible fallback ({parsed})"

    # fetch_public_metrics("tiktok", url) MUST return None whenever views is None
    url = f"https://www.tiktok.com/@{OWN_HANDLE}/video/{vid}"
    fake_resp = httpx.Response(200, text=html_no_views, request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: fake_resp)
    assert track.fetch_public_metrics("tiktok", url) is None


# ---------------------------------------------------------------------------
# TK10: TikTok pacing defaults
# ---------------------------------------------------------------------------
def test_tk10_tiktok_pacing_defaults():
    from autoclip import loop

    today = date(2026, 12, 25)
    for age, expected_cap in [(0, 0), (1, 0), (2, 0), (3, 2), (5, 2), (7, 2), (8, 3), (30, 3)]:
        acct = Account(
            id="tt1",
            platform="tiktok",
            profile_dir=pathlib.Path("/tmp/tt1"),
            handle=OWN_HANDLE,
            created_at=today - timedelta(days=age),
        )
        assert pacing.daily_cap(acct, today) == expected_cap, f"TK10 violated at age={age}"
        assert pacing.account_gap_minutes(acct) == 180.0
        assert acct.active_hours == "09:00-23:00"

    assert loop.HASHTAG_CAPS["tiktok"] == 5


# ---------------------------------------------------------------------------
# Additional behavioral tests closing mutation gaps (M10, M18b)
# ---------------------------------------------------------------------------
def test_tk5_campaign_backed_clip_auto_enables_disclosure_without_explicit_flag(make_env, video, monkeypatch):
    """TK5 (kills M10): Campaign-backed clip with paid_content=None must auto-detect p=1 and enable disclosure."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    from autoclip import campaignstatus as cs
    camp = make_campaign(
        id="paid-camp-tk5",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 5.0},
        ends_at="2099-01-01T00:00:00+00:00",
    )
    env.seed.campaign(camp)
    cs.record(
        env.conn,
        camp.id,
        cs.Reading(accepting=True, reason="Accepting submissions", ts=datetime.now(timezone.utc)),
    )
    clip_id = env.seed.clip(camp.id, str(video))
    key = "tk5-campaign-auto-paid"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
        (clip_id, "tt1", "tiktok", key, "failed_safe"),
    )
    env.conn.commit()

    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_disclosure_on=False)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="#ad Campaign-backed auto disclosure clip 601 @acmepod #acme",
            hashtags=["#acme", "#ad"],
            cover_path=None,
            idempotency_key=key,
            paid_content=None,
        )

    assert res.status == "published", f"Expected published for campaign-backed clip, got {res}"
    assert site.last_post_state.get("disclosure_on") is True, (
        f"TK5 violated: campaign-backed clip posted without Content Disclosure ON ({site.last_post_state})"
    )
    assert site.last_post_state.get("branded_content") is True


def test_tk5_campaign_backed_clip_missing_required_tag_and_mention_posts_nothing(make_env, video, monkeypatch):
    """Opposite case for TK5 pre-click check: without the campaign's required hashtag and mention, nothing is posted."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    from autoclip import campaignstatus as cs
    camp = make_campaign(
        id="paid-camp-tk5-missing",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 5.0},
        ends_at="2099-01-01T00:00:00+00:00",
    )
    env.seed.campaign(camp)
    cs.record(
        env.conn,
        camp.id,
        cs.Reading(accepting=True, reason="Accepting submissions", ts=datetime.now(timezone.utc)),
    )
    clip_id = env.seed.clip(camp.id, str(video))
    key = "tk5-campaign-missing-req"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
        (clip_id, "tt1", "tiktok", key, "failed_safe"),
    )
    env.conn.commit()

    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_disclosure_on=False)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="#ad Campaign-backed clip missing required tag and mention 601b",
            hashtags=["#ad"],
            cover_path=None,
            idempotency_key=key,
            paid_content=None,
        )

    assert res.status == "failed_safe", f"Expected failed_safe when required tag is missing, got {res}"
    assert res.post_url is None
    assert site.last_post_state == {}, f"Nothing should be posted when required tag is missing ({site.last_post_state})"
    err = (res.error or "").lower()
    # VY5: paid_text (via disclosure.generated_text) automatically inserts missing required mentions,
    # so only the missing required hashtag remains to block posting.
    assert "missing_required_tag:#acme" in err, res
    assert "missing_required_mention:@acmepod" not in err, res


def test_tk5_campaign_backed_clip_missing_only_mention_adds_mention_and_posts(make_env, video, monkeypatch):
    """Opposite case for VY5/TK5: when only the required mention is absent, paid_text inserts it and publishes."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    from autoclip import campaignstatus as cs
    camp = make_campaign(
        id="paid-camp-tk5-auto-mention",
        platforms=["tiktok"],
        cpm_by_platform={"tiktok": 5.0},
        ends_at="2099-01-01T00:00:00+00:00",
    )
    env.seed.campaign(camp)
    cs.record(
        env.conn,
        camp.id,
        cs.Reading(accepting=True, reason="Accepting submissions", ts=datetime.now(timezone.utc)),
    )
    clip_id = env.seed.clip(camp.id, str(video))
    key = "tk5-campaign-auto-mention"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES (?,?,?,?,?)",
        (clip_id, "tt1", "tiktok", key, "failed_safe"),
    )
    env.conn.commit()

    site = LocalTikTokSite(signed_in_handle=OWN_HANDLE, initial_disclosure_on=False)
    monkeypatch.setattr(postmod, "public_check", lambda url: True)

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="#ad Campaign-backed clip missing only required mention 601c #acme",
            hashtags=["#acme", "#ad"],
            cover_path=None,
            idempotency_key=key,
            paid_content=None,
        )

    assert res.status == "published", f"Expected published when only mention was absent from input, got {res}"
    assert res.post_url is not None
    posted_caption = (site.last_post_state.get("caption") or "").lower()
    assert "@acmepod" in posted_caption, f"Expected paid_text to insert @acmepod into posted caption: {posted_caption!r}"
    assert "#acme" in posted_caption, f"Expected #acme in posted caption: {posted_caption!r}"
    assert site.last_post_state.get("disclosure_on") is True
    assert site.last_post_state.get("branded_content") is True


def test_tk5_tk6_late_async_visibility_reset_while_post_enabling_aborts(make_env, video, monkeypatch):
    """TK5/TK6 (kills M18b): Visibility reset right as Post enables must be caught immediately before Post click."""
    _fast_browser(monkeypatch)
    env = _make_tiktok_env(make_env, handle=OWN_HANDLE)
    site = LocalTikTokSite(
        signed_in_handle=OWN_HANDLE,
        initial_visibility="Everyone",
        initial_disclosure_on=False,
        late_reset_vis_while_post_enabling_ms=900,
    )

    with patched_browser(monkeypatch, site):
        res = postmod.post(
            cfg=env.cfg,
            platform="tiktok",
            account_id="tt1",
            video_path=str(video),
            caption="Late async visibility reset clip 602",
            hashtags=[],
            cover_path=None,
            idempotency_key="tk5-tk6-late-async-reset",
            paid_content=False,
        )

    assert res.status == "failed_safe", f"TK5/TK6 violated: late visibility reset was not caught before Post ({res})"
    assert "post_click" not in site.event_names(), (
        f"TK5/TK6 violated: clicked Post after late async visibility reset to Only you ({site.last_post_state})"
    )
