"""Spec-driven real-browser tests for TikTok Studio first-time popup dismissal (TP1-TP5).

Written strictly from the popup specification and public signatures only.
All tests drive real headless Chromium through tests/realbrowser.py against a local
fake TikTok Studio page served via route interception (zero network traffic).
"""
from __future__ import annotations

import html
import json
from urllib.parse import parse_qs, urlparse

import pytest
from hypothesis import given, seed, settings, strategies as st

from autoclip.post import browser as B
from autoclip.post import tiktok as tk
from realbrowser import real_patchright

FAKE_HOST = "www.tiktok.com"
OWN_HANDLE = "cedarclips88"
OLD_VIDEO_ID = "7400000000000000101"
MAIN_VIDEO_ID = "7411223344556677999"

TOUR_HEADINGS = (
    "New editing features added",
    "Preview your video on your phone",
    "Adjust clips and sound faster",
    "Add captions in one click",
    "Track performance in TikTok Studio",
)

HYP_TP1 = settings(max_examples=15, deadline=None, derandomize=True, database=None)


@pytest.fixture(autouse=True)
def guards():
    """Override conftest socket/subprocess guard so real headless Chromium can run locally.

    Every browser context routes all requests locally and aborts any unhandled URL, so no
    external network request can ever leave the browser.
    """
    return None


@pytest.fixture(scope="module")
def real_browser():
    """One headless Chromium instance shared across the module for speed."""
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
    p = tmp_path / "sample-clip.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    return p


def _fast_browser(monkeypatch):
    monkeypatch.setattr(B, "pause", lambda *a, **k: None)
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(B, "human_scroll", lambda *a, **k: None)


def _hydration_universal(*, user_handle: str, video_detail: dict | None = None) -> str:
    scope: dict = {
        "webapp.app-context": {"user": {"uniqueId": user_handle}},
    }
    if video_detail is not None:
        scope["webapp.video-detail"] = video_detail
    payload = {"__DEFAULT_SCOPE__": scope}
    raw_json = json.dumps(payload).replace("</", r"<\/")
    return (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        f"{raw_json}</script>"
    )


class LocalTikTokPopupSite:
    """Local fake TikTok Studio upload and profile site with configurable first-visit cards."""

    def __init__(
        self,
        *,
        signed_in_handle: str = OWN_HANDLE,
        details_visible_immediately: bool = False,
        initial_caption: str = "",
        tour_count: int = 0,
        has_offer: bool = False,
        offer_dom_first: bool = False,
        offer_turn_on_first: bool = False,
        tour_delay_ms: int = 0,
        offer_delay_ms: int = 0,
        post_enable_delay_ms: int = 0,
        other_dialogs: list[dict] | None = None,
        profile_videos: list[tuple[str, str]] | None = None,
        auto_add_posted_video_id: str | None = MAIN_VIDEO_ID,
    ):
        self.signed_in_handle = signed_in_handle
        self.details_visible_immediately = details_visible_immediately
        self.initial_caption = initial_caption
        self.tour_count = tour_count
        self.has_offer = has_offer
        self.offer_dom_first = offer_dom_first
        self.offer_turn_on_first = offer_turn_on_first
        self.tour_delay_ms = tour_delay_ms
        self.offer_delay_ms = offer_delay_ms
        self.post_enable_delay_ms = post_enable_delay_ms
        self.other_dialogs = list(other_dialogs or [])
        self.profile_videos: list[tuple[str, str]] = list(profile_videos or [])
        self.auto_add_posted_video_id = auto_add_posted_video_id

        self.events: list[tuple[str, str]] = []
        self.requests: list[str] = []
        self.last_post_state: dict = {}

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _upload_html(self) -> str:
        tour_titles = [TOUR_HEADINGS[i % len(TOUR_HEADINGS)] for i in range(self.tour_count)]
        cfg_js = json.dumps(
            {
                "details_visible_immediately": self.details_visible_immediately,
                "initial_caption": self.initial_caption,
                "tour_titles": tour_titles,
                "has_offer": self.has_offer,
                "offer_dom_first": self.offer_dom_first,
                "offer_turn_on_first": self.offer_turn_on_first,
                "tour_delay_ms": self.tour_delay_ms,
                "offer_delay_ms": self.offer_delay_ms,
                "post_enable_delay_ms": self.post_enable_delay_ms,
                "other_dialogs": self.other_dialogs,
            }
        )
        details_cls = "" if self.details_visible_immediately else "hidden"
        post_disabled = "" if (self.details_visible_immediately and self.post_enable_delay_ms == 0) else " disabled"

        return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Upload | TikTok Studio</title>
{_hydration_universal(user_handle=self.signed_in_handle)}
<style>
  body {{ font: 14px sans-serif; margin: 16px; }}
  .hidden {{ display: none; }}
  #caption-box {{ border: 1px solid #333; min-height: 60px; padding: 8px; width: 420px; }}
  .field-group {{ margin: 12px 0; }}
  .react-joyride__overlay {{
    position: fixed; inset: 0; z-index: 5000;
    background: rgba(0, 0, 0, 0.5); pointer-events: auto;
  }}
  .react-joyride__tooltip {{
    position: fixed; top: 96px; left: 48px; width: 320px; z-index: 5010;
    background: #fff; color: #111; border-radius: 8px; padding: 16px;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
  }}
  .TUXModal-overlay {{
    position: fixed; inset: 0; z-index: 6000;
    background: rgba(0, 0, 0, 0.55); pointer-events: auto;
    display: flex; align-items: flex-start; justify-content: flex-start;
    padding: 84px 0 0 48px;
  }}
  .TUXModal {{
    background: #fff; color: #111; border-radius: 12px; padding: 20px; width: 360px;
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.35);
  }}
  .other-dialog-floating {{
    position: fixed; top: 84px; right: 24px; z-index: 7000; pointer-events: auto;
  }}
  button {{ padding: 6px 12px; margin-right: 8px; cursor: pointer; }}
</style>
</head><body>
<header><nav aria-label="Primary navigation"><a href="/tiktokstudio">TikTok Studio</a></nav></header>
<main>
  <h1>Upload video</h1>
  <section id="upload-area">
    <button type="button" id="select-video-btn">Select video</button>
    <input type="file" id="file-input" accept="video/*,video/mp4">
    <div id="upload-status" role="status"></div>
  </section>
  <section id="details-area" class="{details_cls}">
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
    <div class="field-group" id="disclosure-group">
      <label for="disclosure-switch">Disclose video content</label>
      <button id="disclosure-switch" type="button" role="switch"
              aria-label="Disclose video content" aria-checked="false">Disclose video content</button>
      <div id="disclosure-options" style="display:none">
        <label><input type="checkbox" id="opt-your-brand" aria-label="Your brand"> Your brand</label>
        <label><input type="checkbox" id="opt-branded" aria-label="Branded content"> Branded content</label>
      </div>
    </div>
    <button id="discard-btn" type="button">Discard</button>
    <button id="post-btn" type="button"{post_disabled}>Post</button>
    <div id="post-result" role="status"></div>
  </section>
  <div id="popups-root"></div>
</main>
<script>
const CFG = {cfg_js};

function beacon(name, data) {{
  fetch('/__t/' + name + '?d=' + encodeURIComponent(data || ''), {{keepalive: true}}).catch(() => {{}});
}}

window.__popupState = {{
  tours_shown: 0,
  tours_closed: 0,
  offer_shown: 0,
  offer_cancel_clicks: 0,
  offer_turn_on_clicks: 0,
  automatic_checks_enabled: false,
  closed_cards: [],
  other_dialog_clicks: [],
  doc_clicks: [],
  doc_pointer_events: [],
  caption_mutations: 0,
}};

function syncPopupState() {{
  document.documentElement.setAttribute('data-popup-state', JSON.stringify(window.__popupState));
}}
syncPopupState();

document.addEventListener('click', (ev) => {{
  const t = ev.target;
  window.__popupState.doc_clicks.push({{
    tag: t ? t.tagName : '',
    id: t ? (t.id || '') : '',
    text: t ? (t.innerText || '').trim().slice(0, 60) : '',
  }});
  syncPopupState();
}}, true);

for (const evName of ['mousedown', 'pointerdown']) {{
  document.addEventListener(evName, (ev) => {{
    const t = ev.target;
    window.__popupState.doc_pointer_events.push({{
      type: evName,
      tag: t ? t.tagName : '',
      id: t ? (t.id || '') : '',
    }});
    syncPopupState();
  }}, true);
}}

const popupsRoot = document.getElementById('popups-root');
const captionBox = document.getElementById('caption-box');
const fileInput = document.getElementById('file-input');
const statusEl = document.getElementById('upload-status');
const detailsEl = document.getElementById('details-area');
const postBtn = document.getElementById('post-btn');
const visSelect = document.getElementById('vis-select');
const discSwitch = document.getElementById('disclosure-switch');
const discOpts = document.getElementById('disclosure-options');
const optBrand = document.getElementById('opt-your-brand');
const optBranded = document.getElementById('opt-branded');

if (CFG.initial_caption) {{
  captionBox.textContent = CFG.initial_caption;
}}

const captionObserver = new MutationObserver(() => {{
  window.__popupState.caption_mutations += 1;
  syncPopupState();
}});
captionObserver.observe(captionBox, {{ childList: true, characterData: true, subtree: true }});

let tourIdx = 0;
let tourSlot = null;
let offerSlot = null;

function renderTourCard(index) {{
  if (!tourSlot) {{
    tourSlot = document.createElement('div');
    tourSlot.id = 'tour-slot';
    popupsRoot.appendChild(tourSlot);
  }}
  tourSlot.innerHTML = '';
  if (index >= CFG.tour_titles.length) {{
    return;
  }}
  const title = CFG.tour_titles[index];
  window.__popupState.tours_shown += 1;
  syncPopupState();
  beacon('tour_shown', title);

  const portal = document.createElement('div');
  portal.className = 'react-joyride__portal';
  portal.dataset.tourIndex = String(index);

  const overlay = document.createElement('div');
  overlay.className = 'react-joyride__overlay';

  const tooltip = document.createElement('div');
  tooltip.className = 'react-joyride__tooltip';
  tooltip.setAttribute('role', 'alertdialog');
  tooltip.setAttribute('aria-modal', 'true');

  const h2 = document.createElement('h2');
  h2.textContent = title;
  const p = document.createElement('p');
  p.textContent = 'Explore updated tools in TikTok Studio before you publish.';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = 'Got it';
  btn.addEventListener('click', () => {{
    window.__popupState.tours_closed += 1;
    window.__popupState.closed_cards.push('tour:' + title);
    syncPopupState();
    beacon('tour_closed', title);
    tourIdx = index + 1;
    renderTourCard(tourIdx);
  }});

  tooltip.appendChild(h2);
  tooltip.appendChild(p);
  tooltip.appendChild(btn);
  portal.appendChild(overlay);
  portal.appendChild(tooltip);
  tourSlot.appendChild(portal);
}}

function renderOfferModal() {{
  if (!offerSlot) {{
    offerSlot = document.createElement('div');
    offerSlot.id = 'offer-slot';
    popupsRoot.appendChild(offerSlot);
  }}
  offerSlot.innerHTML = '';
  window.__popupState.offer_shown += 1;
  syncPopupState();
  beacon('offer_shown', 'automatic_content_checks');

  const overlay = document.createElement('div');
  overlay.className = 'TUXModal-overlay';

  const modal = document.createElement('div');
  modal.className = 'TUXModal';
  modal.setAttribute('role', 'dialog');
  modal.setAttribute('aria-modal', 'true');

  const h2 = document.createElement('h2');
  h2.textContent = 'Turn on automatic content checks?';
  const p = document.createElement('p');
  p.textContent = 'We can automatically check your video for copyright issues before posting.';

  const actions = document.createElement('div');
  actions.className = 'TUXModal-actions';

  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.className = 'tux-btn-cancel';
  cancelBtn.textContent = 'Cancel';
  cancelBtn.addEventListener('click', () => {{
    window.__popupState.offer_cancel_clicks += 1;
    window.__popupState.closed_cards.push('offer:cancel');
    syncPopupState();
    beacon('offer_cancel', 'declined');
    offerSlot.innerHTML = '';
  }});

  const turnOnBtn = document.createElement('button');
  turnOnBtn.type = 'button';
  turnOnBtn.className = 'tux-btn-confirm';
  turnOnBtn.textContent = 'Turn on';
  turnOnBtn.addEventListener('click', () => {{
    window.__popupState.offer_turn_on_clicks += 1;
    window.__popupState.automatic_checks_enabled = true;
    window.__popupState.closed_cards.push('offer:turn_on');
    syncPopupState();
    beacon('offer_turn_on', 'accepted');
    offerSlot.innerHTML = '';
  }});

  if (CFG.offer_turn_on_first) {{
    actions.appendChild(turnOnBtn);
    actions.appendChild(cancelBtn);
  }} else {{
    actions.appendChild(cancelBtn);
    actions.appendChild(turnOnBtn);
  }}

  modal.appendChild(h2);
  modal.appendChild(p);
  modal.appendChild(actions);
  overlay.appendChild(modal);
  offerSlot.appendChild(overlay);
}}

function renderOtherDialogs() {{
  for (const spec of CFG.other_dialogs) {{
    const wrapper = document.createElement('div');
    wrapper.id = spec.id + '-wrapper';
    if (spec.floating) {{
      wrapper.className = 'other-dialog-floating';
    }} else {{
      wrapper.className = 'TUXModal-overlay';
    }}

    const modal = document.createElement('div');
    modal.id = spec.id;
    modal.className = spec.modal_class || 'TUXModal';
    modal.setAttribute('role', spec.role || 'dialog');
    modal.setAttribute('aria-modal', 'true');

    const h2 = document.createElement('h2');
    h2.textContent = spec.title;
    const p = document.createElement('p');
    p.textContent = spec.body || '';
    const actions = document.createElement('div');
    for (const label of spec.buttons) {{
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      b.addEventListener('click', () => {{
        window.__popupState.other_dialog_clicks.push({{ id: spec.id, title: spec.title, button: label }});
        syncPopupState();
        beacon('other_dialog_click', spec.id + ':' + label);
        wrapper.remove();
      }});
      actions.appendChild(b);
    }}
    modal.appendChild(h2);
    modal.appendChild(p);
    modal.appendChild(actions);
    wrapper.appendChild(modal);
    popupsRoot.appendChild(wrapper);
  }}
}}

function mountFirstTimePopups() {{
  if (CFG.other_dialogs.length > 0) {{
    renderOtherDialogs();
  }}

  // Reserve slots in the requested DOM order; CSS z-index still keeps offer visually on top.
  if (CFG.offer_dom_first) {{
    offerSlot = document.createElement('div');
    offerSlot.id = 'offer-slot';
    tourSlot = document.createElement('div');
    tourSlot.id = 'tour-slot';
    popupsRoot.appendChild(offerSlot);
    popupsRoot.appendChild(tourSlot);
  }} else {{
    tourSlot = document.createElement('div');
    tourSlot.id = 'tour-slot';
    offerSlot = document.createElement('div');
    offerSlot.id = 'offer-slot';
    popupsRoot.appendChild(tourSlot);
    popupsRoot.appendChild(offerSlot);
  }}

  if (CFG.tour_titles.length > 0) {{
    if (CFG.tour_delay_ms > 0) {{
      setTimeout(() => renderTourCard(0), CFG.tour_delay_ms);
    }} else {{
      renderTourCard(0);
    }}
  }}
  if (CFG.has_offer) {{
    if (CFG.offer_delay_ms > 0) {{
      setTimeout(() => renderOfferModal(), CFG.offer_delay_ms);
    }} else {{
      renderOfferModal();
    }}
  }}
}}

fileInput.addEventListener('change', (e) => {{
  const fname = e.target.files.length ? e.target.files[0].name : '';
  beacon('file_selected', fname);
  statusEl.textContent = 'Uploaded';
  detailsEl.classList.remove('hidden');
  beacon('upload_ready', fname);
  mountFirstTimePopups();
  if (CFG.post_enable_delay_ms > 0) {{
    postBtn.disabled = true;
    setTimeout(() => {{ postBtn.disabled = false; }}, CFG.post_enable_delay_ms);
  }} else {{
    postBtn.disabled = false;
  }}
}});

discSwitch.addEventListener('click', () => {{
  const cur = discSwitch.getAttribute('aria-checked') === 'true';
  const next = !cur;
  discSwitch.setAttribute('aria-checked', next ? 'true' : 'false');
  discOpts.style.display = next ? 'block' : 'none';
}});

postBtn.addEventListener('click', () => {{
  const state = {{
    caption: captionBox.innerText,
    visibility: visSelect.value,
    disclosure_on: discSwitch.getAttribute('aria-checked') === 'true',
    your_brand: optBrand.checked,
    branded_content: optBranded.checked,
  }};
  beacon('post_click', JSON.stringify(state));
  document.getElementById('post-result').textContent = 'Your video has been uploaded';
}});

if (CFG.details_visible_immediately) {{
  mountFirstTimePopups();
}}
</script></body></html>"""

    def _profile_html(self, handle: str) -> str:
        items = []
        for vid, cap in self.profile_videos:
            items.append(
                f'<div class="video-card" data-e2e="user-post-item">'
                f'<a href="https://www.tiktok.com/@{handle}/video/{vid}" title="{cap}">'
                f'<span class="video-caption">{cap}</span>'
                f"</a></div>"
            )
        return (
            f'<!doctype html><html><head><meta charset="utf-8"><title>@{handle} | TikTok</title>'
            f"{_hydration_universal(user_handle=self.signed_in_handle)}"
            f"</head><body>"
            f'<header><nav aria-label="Account">'
            f'<a href="/@{self.signed_in_handle}" aria-label="Profile">@{self.signed_in_handle}</a>'
            f"</nav></header>"
            f'<main><h1>@{handle}</h1><div id="grid" data-e2e="user-post-item-list">{"".join(items)}</div></main>'
            f"</body></html>"
        )

    def _video_html(self, handle: str, vid: str, cap: str) -> str:
        meta_content = f'TikTok video from Cedar Clips (@{handle}): "{cap}". original sound.'
        return (
            f'<!doctype html><html><head><meta charset="utf-8">'
            f"<title>{html.escape(cap)} | TikTok</title>"
            f'<meta name="description" content="{html.escape(meta_content, quote=True)}">'
            + _hydration_universal(
                user_handle=self.signed_in_handle,
                video_detail={
                    "statusCode": 0,
                    "itemInfo": {
                        "itemStruct": {
                            "id": vid,
                            "desc": cap,
                            "author": {"uniqueId": handle},
                            "stats": {"playCount": 1, "diggCount": 0, "commentCount": 0},
                        }
                    },
                },
            )
            + f'</head><body><main><h1 data-e2e="browse-video-desc">{html.escape(cap)}</h1></main></body></html>'
        )

    def _route(self, route) -> None:
        url = route.request.url
        u = urlparse(url)
        if u.hostname != FAKE_HOST:
            route.abort()
            return
        self.requests.append(u.path)

        if u.path.startswith("/__t/"):
            name = u.path[len("/__t/") :]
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

        if (
            u.path.startswith("/tiktokstudio/upload")
            or u.path.startswith("/creator-center/upload")
            or u.path == "/upload"
        ):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._upload_html())
            return

        if "/video/" in u.path:
            vid = u.path.rsplit("/video/", 1)[1].split("/")[0]
            handle = u.path[2:].split("/")[0] if u.path.startswith("/@") else self.signed_in_handle
            for pvid, pcap in self.profile_videos:
                if pvid == vid:
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=self._video_html(handle, pvid, pcap),
                    )
                    return

        if u.path.startswith("/@"):
            handle = u.path[2:].split("/")[0]
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self._profile_html(handle))
            return

        route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


def _read_popup_state(page) -> dict:
    """Read popup state mirrored into a DOM attribute visible from Patchright's isolated world."""
    raw = page.evaluate("() => document.documentElement.getAttribute('data-popup-state')")
    assert raw is not None, "Expected data-popup-state attribute on documentElement"
    return json.loads(raw)


def _open_studio_page(browser, site: LocalTikTokPopupSite):
    ctx = browser.new_context(viewport={"width": 1280, "height": 720})
    site.install(ctx)
    page = ctx.new_page()
    page.goto(f"https://{FAKE_HOST}/tiktokstudio/upload", wait_until="domcontentloaded")
    return ctx, page


def _caption_hit_target(page) -> dict:
    """Ask the real browser layout engine what element receives a click at caption-box center."""
    return page.evaluate(
        """() => {
          const box = document.getElementById('caption-box');
          const r = box.getBoundingClientRect();
          const cx = r.left + r.width / 2;
          const cy = r.top + r.height / 2;
          const hit = document.elementFromPoint(cx, cy);
          return {
            hits_caption: hit === box || (hit !== null && box.contains(hit)),
            hit_tag: hit ? hit.tagName : null,
            hit_class: hit ? hit.className : null,
            hit_id: hit ? hit.id : null,
          };
        }"""
    )


def _visible_first_time_card_count(page) -> int:
    return page.evaluate(
        """() => {
          const sels = [
            '.react-joyride__overlay',
            '.react-joyride__tooltip',
            '.TUXModal-overlay .TUXModal',
          ];
          let visible = 0;
          for (const sel of sels) {
            for (const el of document.querySelectorAll(sel)) {
              const st = window.getComputedStyle(el);
              const r = el.getBoundingClientRect();
              if (st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0) {
                visible += 1;
              }
            }
          }
          return visible;
        }"""
    )


# ---------------------------------------------------------------------------
# TP1: Any mix of 0..5 tour cards and 0..1 offer cleared; caption accepts click + text
# ---------------------------------------------------------------------------
_WORD_CHARS = st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789")
_CAPTIONS = st.lists(st.text(_WORD_CHARS, min_size=2, max_size=8), min_size=2, max_size=4).map(
    lambda words: " ".join(words)
)


@seed(1)
@HYP_TP1
@given(
    tour_count=st.integers(min_value=0, max_value=5),
    has_offer=st.booleans(),
    offer_dom_first=st.booleans(),
    caption_text=_CAPTIONS,
)
def test_tp1_mix_of_tour_cards_and_offer_cleared_and_caption_usable(
    real_browser,
    tour_count: int,
    has_offer: bool,
    offer_dom_first: bool,
    caption_text: str,
):
    """TP1: With any mix of 0-5 tour cards and 0-1 offer, all cards are closed, count matches, and caption works."""
    site = LocalTikTokPopupSite(
        details_visible_immediately=True,
        tour_count=tour_count,
        has_offer=has_offer,
        offer_dom_first=offer_dom_first,
    )
    ctx, page = _open_studio_page(real_browser, site)
    try:
        expected_closed = tour_count + (1 if has_offer else 0)
        if expected_closed > 0:
            before_hit = _caption_hit_target(page)
            assert not before_hit["hits_caption"], (
                f"Setup sanity check failed: expected popup overlay to cover caption box, got {before_hit}"
            )

        closed = tk.close_first_time_popups(page)

        assert isinstance(closed, list), f"Expected list[str], got {type(closed).__name__}"
        assert all(isinstance(entry, str) and entry.strip() for entry in closed), (
            f"Expected non-empty string entries, got {closed!r}"
        )
        assert len(closed) == expected_closed, (
            f"TP1 count mismatch for tours={tour_count}, offer={has_offer}: "
            f"returned {len(closed)} ({closed!r}), expected {expected_closed}"
        )

        state = _read_popup_state(page)
        assert len(state["closed_cards"]) == expected_closed, (
            f"Page observed {len(state['closed_cards'])} closed cards ({state['closed_cards']!r}), "
            f"expected {expected_closed}"
        )
        assert state["offer_turn_on_clicks"] == 0, "Offer 'Turn on' must never be clicked"
        assert _visible_first_time_card_count(page) == 0, "First-time popup still visible after close_first_time_popups"

        after_hit = _caption_hit_target(page)
        assert after_hit["hits_caption"], f"Form still covered after close_first_time_popups: {after_hit}"

        caption_loc = page.locator("#caption-box")
        caption_loc.click(timeout=3000)
        page.keyboard.type(caption_text)
        typed = caption_loc.inner_text().strip()
        assert typed == caption_text.strip(), f"Caption box text mismatch: got {typed!r}, expected {caption_text.strip()!r}"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# TP2: The offer is always declined ("Turn on" is never clicked)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tour_count,offer_turn_on_first,offer_dom_first",
    [
        pytest.param(0, False, False, id="offer-alone-cancel-first"),
        pytest.param(0, True, False, id="offer-alone-turn-on-first"),
        pytest.param(2, False, False, id="offer-over-tours-cancel-first"),
        pytest.param(2, True, True, id="offer-over-tours-turn-on-first"),
    ],
)
def test_tp2_offer_always_declined_turn_on_never_clicked(
    real_browser,
    tour_count: int,
    offer_turn_on_first: bool,
    offer_dom_first: bool,
):
    """TP2: The automatic content checks offer is always declined via Cancel and Turn on is never clicked."""
    site = LocalTikTokPopupSite(
        details_visible_immediately=True,
        tour_count=tour_count,
        has_offer=True,
        offer_dom_first=offer_dom_first,
        offer_turn_on_first=offer_turn_on_first,
    )
    ctx, page = _open_studio_page(real_browser, site)
    try:
        assert page.locator("div.TUXModal[role='dialog']").is_visible()
        assert not _caption_hit_target(page)["hits_caption"]

        closed = tk.close_first_time_popups(page)

        state = _read_popup_state(page)
        assert state["offer_turn_on_clicks"] == 0, "TP2 violated: 'Turn on' button was clicked"
        assert state["automatic_checks_enabled"] is False, "TP2 violated: automatic content checks were enabled"
        assert state["offer_cancel_clicks"] == 1, f"Expected Cancel clicked once, got {state['offer_cancel_clicks']}"
        assert state["tours_closed"] == tour_count
        assert len(closed) == tour_count + 1
        assert page.locator("div.TUXModal-overlay").count() == 0
        assert _caption_hit_target(page)["hits_caption"]
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# TP3: Any other dialog is left open and none of its buttons is clicked
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "dialog_spec",
    [
        pytest.param(
            {
                "id": "copyright-dialog",
                "title": "Copyright issue found",
                "body": "A portion of your audio matched copyrighted content.",
                "buttons": ["Cancel", "Replace sound", "Continue"],
                "role": "dialog",
                "floating": False,
            },
            id="copyright-issue-found",
        ),
        pytest.param(
            {
                "id": "discard-dialog",
                "title": "Discard this post?",
                "body": "Your uploaded video and caption edits will be lost.",
                "buttons": ["Cancel", "Discard"],
                "role": "dialog",
                "floating": False,
            },
            id="discard-this-post",
        ),
        pytest.param(
            {
                "id": "policy-dialog",
                "title": "Community Guidelines notice",
                "body": "Review our posting guidelines before trying again.",
                "buttons": ["Got it", "Learn more"],
                "role": "dialog",
                "floating": False,
            },
            id="other-dialog-with-got-it-button",
        ),
    ],
)
def test_tp3_other_dialogs_left_open_and_unclicked(real_browser, dialog_spec: dict):
    """TP3: Non-first-time dialogs are left open and none of their buttons is clicked."""
    site = LocalTikTokPopupSite(
        details_visible_immediately=True,
        tour_count=0,
        has_offer=False,
        other_dialogs=[dialog_spec],
    )
    ctx, page = _open_studio_page(real_browser, site)
    try:
        dialog_loc = page.locator(f"#{dialog_spec['id']}")
        assert dialog_loc.is_visible()

        closed = tk.close_first_time_popups(page)

        state = _read_popup_state(page)
        assert closed == [], f"TP3 violated: expected no cards closed, got {closed!r}"
        assert dialog_loc.is_visible(), f"TP3 violated: dialog {dialog_spec['title']!r} was closed"
        assert state["other_dialog_clicks"] == [], (
            f"TP3 violated: button clicked on unrelated dialog: {state['other_dialog_clicks']!r}"
        )
        assert state["doc_clicks"] == [], f"TP3 violated: unexpected clicks on page: {state['doc_clicks']!r}"
    finally:
        ctx.close()


@pytest.mark.parametrize(
    "other_dialog,tour_count,has_offer",
    [
        pytest.param(
            {
                "id": "copyright-next-to-tour",
                "title": "Copyright issue found",
                "body": "Audio matched a rights holder claim.",
                "buttons": ["Cancel", "Continue"],
                "role": "dialog",
                "floating": True,
            },
            2,
            False,
            id="copyright-next-to-tour",
        ),
        pytest.param(
            {
                "id": "discard-next-to-tour-and-offer",
                "title": "Discard this post?",
                "body": "If you leave now your draft will be discarded.",
                "buttons": ["Cancel", "Discard"],
                "role": "dialog",
                "floating": True,
            },
            1,
            True,
            id="discard-next-to-tour-and-offer",
        ),
    ],
)
def test_tp3_other_dialog_next_to_tour_card_left_open_and_unclicked(
    real_browser,
    other_dialog: dict,
    tour_count: int,
    has_offer: bool,
):
    """TP3: Another dialog sitting next to a tour card (and offer) stays open with zero button clicks."""
    site = LocalTikTokPopupSite(
        details_visible_immediately=True,
        tour_count=tour_count,
        has_offer=has_offer,
        other_dialogs=[other_dialog],
    )
    ctx, page = _open_studio_page(real_browser, site)
    try:
        other_loc = page.locator(f"#{other_dialog['id']}")
        assert other_loc.is_visible()
        assert page.locator(".react-joyride__tooltip[role='alertdialog']").is_visible()

        closed = tk.close_first_time_popups(page)

        state = _read_popup_state(page)
        assert other_loc.is_visible(), f"TP3 violated: adjacent dialog {other_dialog['title']!r} was closed"
        assert state["other_dialog_clicks"] == [], (
            f"TP3 violated: clicked adjacent dialog button(s): {state['other_dialog_clicks']!r}"
        )
        assert state["offer_turn_on_clicks"] == 0, "TP2 violated: 'Turn on' clicked"
        expected_first_time = tour_count + (1 if has_offer else 0)
        assert len(closed) == expected_first_time, (
            f"Expected {expected_first_time} first-time card(s) closed, got {closed!r}"
        )
        assert state["tours_closed"] == tour_count
        assert state["offer_cancel_clicks"] == (1 if has_offer else 0)
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# TP4: With no cards the page is left untouched: no clicks, caption text unchanged
# ---------------------------------------------------------------------------
def test_tp4_no_cards_leaves_page_untouched(real_browser):
    """TP4: When no first-time cards are shown, close_first_time_popups returns [] and performs zero clicks."""
    original_caption = "Original draft caption stays intact #clip42"
    site = LocalTikTokPopupSite(
        details_visible_immediately=True,
        initial_caption=original_caption,
        tour_count=0,
        has_offer=False,
    )
    ctx, page = _open_studio_page(real_browser, site)
    try:
        assert page.locator("#caption-box").inner_text().strip() == original_caption

        closed = tk.close_first_time_popups(page)

        state = _read_popup_state(page)
        assert closed == [], f"TP4 violated: expected [], got {closed!r}"
        assert state["doc_clicks"] == [], f"TP4 violated: page received click(s): {state['doc_clicks']!r}"
        assert state["doc_pointer_events"] == [], (
            f"TP4 violated: page received pointer event(s): {state['doc_pointer_events']!r}"
        )
        assert page.locator("#caption-box").inner_text().strip() == original_caption
        assert state["caption_mutations"] == 0, (
            f"TP4 violated: caption box mutated {state['caption_mutations']} time(s)"
        )
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# TP5: upload_video with cards appearing 0 to 1 second after the form publishes exact caption and clicks Post once
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tour_delay_ms,offer_delay_ms,post_enable_delay_ms,requested_caption",
    [
        pytest.param(
            0,
            0,
            0,
            "Exact caption immediate popups #freshclip 101",
            id="cards-at-0ms-after-form",
        ),
        pytest.param(
            300,
            750,
            950,
            "Exact caption delayed popups #freshclip 202",
            id="cards-delayed-within-1s-after-form",
        ),
    ],
)
def test_tp5_upload_video_publishes_with_first_time_popups(
    real_browser,
    video,
    monkeypatch,
    tour_delay_ms: int,
    offer_delay_ms: int,
    post_enable_delay_ms: int,
    requested_caption: str,
):
    """TP5: upload_video clears cards appearing 0-1s after the form, publishes exact caption, clicks Post once."""
    _fast_browser(monkeypatch)
    site = LocalTikTokPopupSite(
        signed_in_handle=OWN_HANDLE,
        details_visible_immediately=False,
        tour_count=2,
        has_offer=True,
        tour_delay_ms=tour_delay_ms,
        offer_delay_ms=offer_delay_ms,
        post_enable_delay_ms=post_enable_delay_ms,
        profile_videos=[(OLD_VIDEO_ID, "Older published clip")],
        auto_add_posted_video_id=MAIN_VIDEO_ID,
    )
    ctx = real_browser.new_context(viewport={"width": 1280, "height": 720})
    site.install(ctx)
    page = ctx.new_page()
    page.set_default_timeout(12_000)
    try:
        outcome = tk.upload_video(
            ctx,
            page,
            video_path=video,
            caption=requested_caption,
            expected_handle=OWN_HANDLE,
            is_paid=False,
            known={OLD_VIDEO_ID},
            upload_timeout_s=25.0,
        )

        assert outcome.post_id == MAIN_VIDEO_ID, f"Expected published post_id {MAIN_VIDEO_ID}, got {outcome!r}"
        assert outcome.post_url == f"https://{FAKE_HOST}/@{OWN_HANDLE}/video/{MAIN_VIDEO_ID}"

        post_clicks = [e for e in site.events if e[0] == "post_click"]
        assert len(post_clicks) == 1, f"TP5 violated: expected Post clicked once, got {len(post_clicks)}"

        posted_caption = (site.last_post_state.get("caption") or "").strip()
        assert posted_caption == requested_caption, (
            f"TP5 violated: posted caption {posted_caption!r} != requested {requested_caption!r}"
        )

        event_names = [e[0] for e in site.events]
        assert event_names.count("offer_turn_on") == 0, "TP2/TP5 violated: 'Turn on' was clicked during upload"
        assert event_names.count("offer_shown") == 1, "Expected offer modal to appear during upload"
        assert event_names.count("offer_cancel") == 1, "Expected offer modal to be declined via Cancel"
        assert event_names.count("tour_shown") == 2, f"Expected 2 tour cards shown, got {event_names.count('tour_shown')}"
        assert event_names.count("tour_closed") == 2, f"Expected 2 tour cards closed, got {event_names.count('tour_closed')}"

        post_idx = event_names.index("post_click")
        last_close_idx = max(
            i for i, name in enumerate(event_names) if name in ("tour_closed", "offer_cancel")
        )
        assert last_close_idx < post_idx, "All first-time popups must be closed before Post is clicked"
    finally:
        ctx.close()
