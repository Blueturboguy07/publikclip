"""Spec-driven real-browser tests for TikTok post confirmation (TC1-TC6).

Written strictly from the confirmation rules and the public signature of
autoclip.post.tiktok.find_recent_post. All tests drive real headless Chrome
through tests/realbrowser.py against local routed pages with zero network traffic.
"""
from __future__ import annotations

from dataclasses import dataclass
import html
import json
from urllib.parse import urlparse

import pytest
from hypothesis import Phase, given, seed, settings, strategies as st

from autoclip.post import tiktok as tk
from realbrowser import real_patchright

FAKE_HOST = "www.tiktok.com"
OWN_HANDLE = "cedarclips88"
DISPLAY_NAME = "Cedar Clips"

VID_1 = "7420000000000000101"
VID_2 = "7420000000000000202"
VID_3 = "7420000000000000303"
VID_REC = "7499999999999999999"

MULTI_PARA_CAPTION = (
    "That shot was a clean hit.\n\n"
    "Clip from Episode 42\n\n"
    "#podcast #clips #fyp"
)

HYP_TC6 = settings(
    max_examples=12,
    deadline=None,
    derandomize=True,
    database=None,
    phases=(Phase.explicit, Phase.reuse, Phase.generate),
)


@pytest.fixture(autouse=True)
def guards():
    """Allow real local headless Chrome; all browser requests are locally routed or aborted."""
    return None


@pytest.fixture(scope="module")
def real_browser():
    """Share one headless Chrome instance across the module."""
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


@dataclass
class VideoPageSpec:
    """Configuration for a routed local TikTok video page."""

    video_id: str
    handle: str = OWN_HANDLE
    display_name: str = DISPLAY_NAME
    # Three caption places; None means omitted from the page.
    json_desc: str | None = None
    dom_desc: str | None = None
    dom_join_lines_no_space: bool = False
    meta_caption: str | None = None
    meta_raw: str | None = None
    # Delayed hydration in milliseconds (0 = rendered immediately in HTML).
    delay_ms: int = 0
    # Optional recommended videos shown lower on the page.
    recommended_captions: tuple[str, ...] = ()
    include_recommended_in_json: bool = False


def _meta_wrap(caption: str, *, display_name: str = DISPLAY_NAME, handle: str = OWN_HANDLE) -> str:
    return f'TikTok video from {display_name} (@{handle}): "{caption}". original sound.'


def _render_dom_desc_inner(caption: str, *, join_lines_no_space: bool) -> str:
    if not join_lines_no_space:
        return html.escape(caption)
    # Real TikTok renders paragraphs as adjacent inline spans without spaces between lines,
    # e.g. "hit.Clip from", followed by linked hashtag elements.
    lines = [line for line in caption.splitlines() if line.strip()]
    parts: list[str] = []
    for idx, line in enumerate(lines):
        tokens = line.split(" ")
        if all(tok.startswith("#") for tok in tokens if tok):
            tag_html = " ".join(
                f'<a href="/tag/{html.escape(tok.lstrip("#"))}"><strong>{html.escape(tok)}</strong></a>'
                for tok in tokens
                if tok
            )
            prefix = " " if idx > 0 else ""
            parts.append(f"{prefix}<span>{tag_html}</span>")
        else:
            parts.append(f"<span>{html.escape(line)}</span>")
    return "".join(parts)


def _json_script_tag(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False).replace("</", r"<\/")
    return f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{raw}</script>'


class LocalTikTokConfirmSite:
    """Routed local TikTok profile + video site with zero external network access."""

    def __init__(
        self,
        *,
        signed_in_handle: str = OWN_HANDLE,
        profile_video_ids: list[str] | None = None,
        profile_captions: dict[str, str] | None = None,
        video_pages: dict[str, VideoPageSpec] | None = None,
        profile_delay_ms: int = 0,
    ):
        self.signed_in_handle = signed_in_handle
        self.profile_video_ids = list(profile_video_ids or [])
        self.profile_captions = dict(profile_captions or {})
        self.video_pages = dict(video_pages or {})
        self.profile_delay_ms = profile_delay_ms
        self.requests: list[str] = []

    def install(self, ctx) -> None:
        ctx.route("**/*", self._route)

    def _profile_html(self, handle: str) -> str:
        cards: list[str] = []
        for vid in self.profile_video_ids:
            cap = self.profile_captions.get(vid, "")
            if cap:
                cards.append(
                    f'<div class="video-card" data-e2e="user-post-item">'
                    f'<a href="https://{FAKE_HOST}/@{handle}/video/{vid}" title="{html.escape(cap, quote=True)}">'
                    f'<span class="video-caption">{html.escape(cap)}</span>'
                    f"</a></div>"
                )
            else:
                # Realistic profile grid thumbnail without caption text.
                cards.append(
                    f'<div class="video-card" data-e2e="user-post-item">'
                    f'<a href="https://{FAKE_HOST}/@{handle}/video/{vid}">'
                    f'<div class="thumb"><span data-e2e="video-views">12</span></div>'
                    f"</a></div>"
                )
        cards_html = "".join(cards)
        hydration = _json_script_tag(
            {
                "__DEFAULT_SCOPE__": {
                    "webapp.app-context": {"user": {"uniqueId": self.signed_in_handle}},
                }
            }
        )
        return (
            f'<!doctype html><html><head><meta charset="utf-8">'
            f"<title>@{html.escape(handle)} | TikTok</title>"
            f"{hydration}</head><body>"
            f'<header><nav><a href="/@{html.escape(self.signed_in_handle)}">@{html.escape(self.signed_in_handle)}</a></nav></header>'
            f'<main><h1>@{html.escape(handle)}</h1>'
            f'<div id="grid" data-e2e="user-post-item-list"></div></main>'
            f"<script>"
            f"const CARDS = {json.dumps(cards_html)};"
            f"const DELAY = {int(self.profile_delay_ms)};"
            f"function mount() {{ document.getElementById('grid').innerHTML = CARDS; }}"
            f"if (DELAY > 0) setTimeout(mount, DELAY); else mount();"
            f"</script></body></html>"
        )

    def _video_html(self, spec: VideoPageSpec) -> str:
        rec_blocks: list[str] = []
        for idx, rec_cap in enumerate(spec.recommended_captions):
            rec_id = str(int(VID_REC) - idx)
            rec_blocks.append(
                f'<article class="recommend-card" data-e2e="recommend-list-item-container">'
                f'<a href="https://{FAKE_HOST}/@othercreator{idx}/video/{rec_id}" '
                f'title="{html.escape(rec_cap, quote=True)}" '
                f'aria-label="{html.escape(rec_cap, quote=True)}">'
                f'<div class="recommend-desc">{html.escape(rec_cap)}</div>'
                f"</a></article>"
            )
        rec_html = (
            '<section id="recommended-videos" aria-label="You may like">'
            "<h2>You may like</h2>"
            + "".join(rec_blocks)
            + "</section>"
            if rec_blocks
            else ""
        )

        scope_immediate: dict = {
            "webapp.app-context": {"user": {"uniqueId": self.signed_in_handle}},
        }
        if spec.include_recommended_in_json and spec.recommended_captions:
            scope_immediate["webapp.recommend-video"] = {
                "itemList": [
                    {
                        "id": str(int(VID_REC) - idx),
                        "desc": rec_cap,
                        "author": {"uniqueId": f"othercreator{idx}"},
                    }
                    for idx, rec_cap in enumerate(spec.recommended_captions)
                ]
            }

        meta_str: str | None = None
        if spec.meta_raw is not None:
            meta_str = spec.meta_raw
        elif spec.meta_caption is not None:
            meta_str = _meta_wrap(
                spec.meta_caption,
                display_name=spec.display_name,
                handle=spec.handle,
            )

        if spec.delay_ms <= 0:
            if spec.json_desc is not None:
                scope_immediate["webapp.video-detail"] = {
                    "statusCode": 0,
                    "itemInfo": {
                        "itemStruct": {
                            "id": spec.video_id,
                            "desc": spec.json_desc,
                            "author": {"uniqueId": spec.handle},
                        }
                    },
                }
            meta_tag = (
                f'<meta name="description" content="{html.escape(meta_str, quote=True)}">'
                if meta_str is not None
                else ""
            )
            dom_block = (
                f'<div data-e2e="browse-video-desc">'
                f"{_render_dom_desc_inner(spec.dom_desc, join_lines_no_space=spec.dom_join_lines_no_space)}"
                f"</div>"
                if spec.dom_desc is not None
                else ""
            )
            hydration = _json_script_tag({"__DEFAULT_SCOPE__": scope_immediate})
            return (
                f'<!doctype html><html><head><meta charset="utf-8">'
                f"<title>TikTok</title>{meta_tag}{hydration}</head><body>"
                f'<main id="video-main"><div class="player-shell"></div>{dom_block}</main>'
                f"{rec_html}</body></html>"
            )

        # Delayed hydration: start with an empty shell and populate after delay_ms.
        delayed_payload = {
            "delay_ms": int(spec.delay_ms),
            "json_payload": (
                {
                    "__DEFAULT_SCOPE__": {
                        **scope_immediate,
                        "webapp.video-detail": {
                            "statusCode": 0,
                            "itemInfo": {
                                "itemStruct": {
                                    "id": spec.video_id,
                                    "desc": spec.json_desc,
                                    "author": {"uniqueId": spec.handle},
                                }
                            },
                        },
                    }
                }
                if spec.json_desc is not None
                else None
            ),
            "dom_inner_html": (
                _render_dom_desc_inner(spec.dom_desc, join_lines_no_space=spec.dom_join_lines_no_space)
                if spec.dom_desc is not None
                else None
            ),
            "meta_content": meta_str,
        }
        cfg_js = json.dumps(delayed_payload, ensure_ascii=False).replace("</", r"<\/")
        return (
            f'<!doctype html><html><head><meta charset="utf-8"><title>TikTok</title></head><body>'
            f'<main id="video-main"><div class="player-shell">Loading...</div></main>'
            f"{rec_html}"
            f"<script>"
            f"const DELAYED = {cfg_js};"
            f"setTimeout(() => {{"
            f"  if (DELAYED.meta_content !== null) {{"
            f"    const m = document.createElement('meta');"
            f"    m.setAttribute('name', 'description');"
            f"    m.setAttribute('content', DELAYED.meta_content);"
            f"    document.head.appendChild(m);"
            f"  }}"
            f"  if (DELAYED.json_payload !== null) {{"
            f"    const s = document.createElement('script');"
            f"    s.id = '__UNIVERSAL_DATA_FOR_REHYDRATION__';"
            f"    s.type = 'application/json';"
            f"    s.textContent = JSON.stringify(DELAYED.json_payload);"
            f"    document.head.appendChild(s);"
            f"  }}"
            f"  if (DELAYED.dom_inner_html !== null) {{"
            f"    const d = document.createElement('div');"
            f"    d.setAttribute('data-e2e', 'browse-video-desc');"
            f"    d.innerHTML = DELAYED.dom_inner_html;"
            f"    document.getElementById('video-main').appendChild(d);"
            f"  }}"
            f"}}, DELAYED.delay_ms);"
            f"</script></body></html>"
        )

    def _route(self, route) -> None:
        u = urlparse(route.request.url)
        if u.hostname != FAKE_HOST:
            route.abort()
            return
        self.requests.append(u.path)

        if "/video/" in u.path:
            vid = u.path.rsplit("/video/", 1)[1].split("/")[0]
            spec = self.video_pages.get(vid)
            if spec is not None:
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=self._video_html(spec),
                )
                return
            route.fulfill(
                status=404,
                content_type="text/html; charset=utf-8",
                body="<html><body>Not found</body></html>",
            )
            return

        if u.path.startswith("/@"):
            handle = u.path[2:].split("/")[0]
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=self._profile_html(handle),
            )
            return

        route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")


def _run_find_recent(
    browser,
    site: LocalTikTokConfirmSite,
    *,
    caption: str,
    expected_handle: str = OWN_HANDLE,
    known: set[str] | tuple[str, ...] = (),
) -> str | None:
    ctx = browser.new_context(viewport={"width": 1280, "height": 720})
    site.install(ctx)
    page = ctx.new_page()
    page.set_default_timeout(12_000)
    try:
        return tk.find_recent_post(
            ctx,
            page,
            caption=caption,
            expected_handle=expected_handle,
            known=known,
        )
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# TC1: Any one of the three places confirms the post, even when other places differ
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "source_place,others_mode",
    [
        pytest.param("json", "absent", id="json-only-others-absent"),
        pytest.param("json", "different", id="json-matches-others-different"),
        pytest.param("dom_joined", "absent", id="dom-joined-lines-others-absent"),
        pytest.param("dom_joined", "different", id="dom-joined-lines-others-different"),
        pytest.param("dom_plain", "different", id="dom-plain-others-different"),
        pytest.param("meta", "absent", id="meta-wrapped-others-absent"),
        pytest.param("meta", "different", id="meta-wrapped-others-different"),
    ],
)
def test_tc1_any_single_place_confirms_post(real_browser, source_place: str, others_mode: str):
    """TC1: Confirm numeric video id when any one of the 3 video-page places matches."""
    other_json = "Stale unrelated JSON caption #other" if others_mode == "different" else None
    other_dom = "Stale unrelated screen caption #other" if others_mode == "different" else None
    other_meta = "Stale unrelated meta caption #other" if others_mode == "different" else None

    spec = VideoPageSpec(
        video_id=VID_1,
        json_desc=other_json,
        dom_desc=other_dom,
        meta_caption=other_meta,
    )
    if source_place == "json":
        spec.json_desc = MULTI_PARA_CAPTION
    elif source_place == "dom_joined":
        spec.dom_desc = MULTI_PARA_CAPTION
        spec.dom_join_lines_no_space = True
    elif source_place == "dom_plain":
        spec.dom_desc = MULTI_PARA_CAPTION
        spec.dom_join_lines_no_space = False
    elif source_place == "meta":
        spec.meta_caption = MULTI_PARA_CAPTION

    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)

    assert found == VID_1, (
        f"TC1 failed for source={source_place}, others={others_mode}: expected {VID_1}, got {found!r}"
    )
    assert f"/@{OWN_HANDLE}" in site.requests
    assert f"/@{OWN_HANDLE}/video/{VID_1}" in site.requests


def test_tc1_dom_literal_hit_clip_from_concatenation(real_browser):
    """TC1: On-screen text running lines together without a space ('hit.Clip from') confirms."""
    wanted = "Clean hit.\n\nClip from the main show\n\n#clips #podcast"
    spec = VideoPageSpec(
        video_id=VID_1,
        json_desc="Different JSON description #wrong",
        dom_desc=wanted,
        dom_join_lines_no_space=True,
        meta_caption="Different meta description #wrong",
    )
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    ctx = real_browser.new_context(viewport={"width": 1280, "height": 720})
    site.install(ctx)
    page = ctx.new_page()
    page.set_default_timeout(12_000)
    try:
        page.goto(f"https://{FAKE_HOST}/@{OWN_HANDLE}/video/{VID_1}", wait_until="domcontentloaded")
        rendered = page.locator('[data-e2e="browse-video-desc"]').inner_text()
        assert "hit.Clip from" in rendered, f"Setup sanity check failed: rendered={rendered!r}"

        found = tk.find_recent_post(ctx, page, caption=wanted, expected_handle=OWN_HANDLE)
        assert found == VID_1, f"TC1 failed on joined lines 'hit.Clip from': got {found!r}"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# TC2: Delayed page hydration up to ~2 seconds after opening still confirms
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "source_place,delay_ms",
    [
        pytest.param("json", 1500, id="json-hydrates-at-1500ms"),
        pytest.param("dom", 1800, id="dom-hydrates-at-1800ms"),
        pytest.param("meta", 1600, id="meta-hydrates-at-1600ms"),
    ],
)
def test_tc2_delayed_video_page_fill_in_still_confirms(real_browser, source_place: str, delay_ms: int):
    """TC2: A video page that fills in up to about 2 seconds after opening still confirms."""
    spec = VideoPageSpec(video_id=VID_1, delay_ms=delay_ms)
    if source_place == "dom":
        spec.dom_desc = MULTI_PARA_CAPTION
    elif source_place == "json":
        spec.json_desc = MULTI_PARA_CAPTION
    elif source_place == "meta":
        spec.meta_caption = MULTI_PARA_CAPTION

    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)
    assert found == VID_1, (
        f"TC2 failed for delayed {source_place} ({delay_ms}ms): expected {VID_1}, got {found!r}"
    )


# ---------------------------------------------------------------------------
# TC3: Non-matching captions and captions only in recommended videos return None
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "actual_caption",
    [
        pytest.param("Completely unrelated video caption #other", id="completely-different"),
        pytest.param(
            "That shot was a clean miss.\n\nClip from Episode 42\n\n#podcast #clips #fyp",
            id="differs-by-one-word",
        ),
        pytest.param(
            "That shot was a clean hit.\n\nClip from Episode 43\n\n#podcast #clips #fyp",
            id="differs-by-one-number",
        ),
        pytest.param(
            "That shot was a clean hit.\n\nClip from Episode 42\n\n#podcast #reels #fyp",
            id="differs-by-one-hashtag",
        ),
        pytest.param(
            "That shot was a clean hit.\n\nClip from Episode 42\n\n#podcast #clips",
            id="missing-hashtag",
        ),
    ],
)
def test_tc3_mismatch_returns_none(real_browser, actual_caption: str):
    """TC3: Any word, number, or hashtag difference across all places returns None."""
    spec = VideoPageSpec(
        video_id=VID_1,
        json_desc=actual_caption,
        dom_desc=actual_caption,
        meta_caption=actual_caption,
    )
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)
    assert found is None, f"TC3 violated: mismatched caption {actual_caption!r} returned {found!r}"


def test_tc3_empty_video_page_returns_none(real_browser):
    """TC3: When no place on the video page carries any caption, return None."""
    spec = VideoPageSpec(video_id=VID_1, json_desc=None, dom_desc=None, meta_caption=None)
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)
    assert found is None, f"TC3 violated: empty video page returned {found!r}"


def test_tc3_recommended_video_carrying_caption_does_not_confirm(real_browser):
    """TC3: A recommended video lower on the page carrying the exact caption must NOT confirm."""
    main_other = "Different main video about morning coffee\n\n#coffee #daily"
    spec = VideoPageSpec(
        video_id=VID_1,
        json_desc=main_other,
        dom_desc=main_other,
        meta_caption=main_other,
        recommended_captions=(MULTI_PARA_CAPTION, "Another suggestion #extra"),
        include_recommended_in_json=True,
    )
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)
    assert found is None, (
        f"TC3 violated: caption appeared only in recommended videos lower on the page, yet returned {found!r}"
    )


# ---------------------------------------------------------------------------
# TC4: A video whose id is in `known` is never returned
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("known_collection", [({VID_1},), ((VID_1,),)], ids=["set", "tuple"])
def test_tc4_known_id_never_returned_when_only_match(real_browser, known_collection):
    """TC4: When the only matching video is in `known`, return None."""
    (known_arg,) = known_collection
    spec = VideoPageSpec(
        video_id=VID_1,
        json_desc=MULTI_PARA_CAPTION,
        dom_desc=MULTI_PARA_CAPTION,
        meta_caption=MULTI_PARA_CAPTION,
    )
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION, known=known_arg)
    assert found is None, f"TC4 violated: known video {VID_1} was returned ({found!r})"


def test_tc4_known_match_ignored_so_unknown_match_is_returned(real_browser):
    """TC4: If a known video and an unknown video both match, return only the unknown id."""
    spec_old = VideoPageSpec(
        video_id=VID_1,
        json_desc=MULTI_PARA_CAPTION,
        dom_desc=MULTI_PARA_CAPTION,
        meta_caption=MULTI_PARA_CAPTION,
    )
    spec_new = VideoPageSpec(
        video_id=VID_2,
        json_desc=MULTI_PARA_CAPTION,
        dom_desc=MULTI_PARA_CAPTION,
        meta_caption=MULTI_PARA_CAPTION,
    )
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1, VID_2],
        video_pages={VID_1: spec_old, VID_2: spec_new},
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION, known={VID_1})
    assert found == VID_2, f"TC4 failed: expected unknown {VID_2}, got {found!r}"


# ---------------------------------------------------------------------------
# TC5: If two unknown videos both carry the caption, the answer is None
# ---------------------------------------------------------------------------
def test_tc5_two_unknown_matching_videos_return_none(real_browser):
    """TC5: Ambiguity across two unknown videos carrying the same caption returns None."""
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1, VID_2],
        video_pages={
            VID_1: VideoPageSpec(
                video_id=VID_1,
                json_desc=MULTI_PARA_CAPTION,
                dom_desc=MULTI_PARA_CAPTION,
                meta_caption=MULTI_PARA_CAPTION,
            ),
            VID_2: VideoPageSpec(
                video_id=VID_2,
                json_desc=MULTI_PARA_CAPTION,
                dom_desc=MULTI_PARA_CAPTION,
                meta_caption=MULTI_PARA_CAPTION,
            ),
        },
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)
    assert found is None, f"TC5 violated: two unknown matching videos returned {found!r}"


def test_tc5_two_unknown_videos_matching_via_json_and_dom_return_none(real_browser):
    """TC5: Two unknown videos matching via JSON and DOM separately are still ambiguous."""
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1, VID_2, VID_3],
        video_pages={
            VID_1: VideoPageSpec(
                video_id=VID_1,
                json_desc=MULTI_PARA_CAPTION,
                dom_desc="Wrong dom #a",
                meta_caption="Wrong meta #a",
            ),
            VID_2: VideoPageSpec(
                video_id=VID_2,
                json_desc="Wrong json #b",
                dom_desc=MULTI_PARA_CAPTION,
                meta_caption="Wrong meta #b",
            ),
            VID_3: VideoPageSpec(
                video_id=VID_3,
                json_desc=MULTI_PARA_CAPTION,
                dom_desc=MULTI_PARA_CAPTION,
                meta_caption=MULTI_PARA_CAPTION,
            ),
        },
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION, known={VID_3})
    assert found is None, f"TC5 violated: two unknown matches (JSON vs DOM) returned {found!r}"


def test_tc5_two_unknown_videos_matching_via_json_and_meta_return_none(real_browser):
    """TC5: Two unknown videos matching via JSON and meta separately are still ambiguous."""
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1, VID_2],
        video_pages={
            VID_1: VideoPageSpec(
                video_id=VID_1,
                json_desc=MULTI_PARA_CAPTION,
                dom_desc="Wrong dom #a",
                meta_caption="Wrong meta #a",
            ),
            VID_2: VideoPageSpec(
                video_id=VID_2,
                json_desc="Wrong json #b",
                dom_desc="Wrong dom #b",
                meta_caption=MULTI_PARA_CAPTION,
            ),
        },
    )
    found = _run_find_recent(real_browser, site, caption=MULTI_PARA_CAPTION)
    assert found is None, f"TC5 violated: two unknown matches (JSON vs meta) returned {found!r}"


# ---------------------------------------------------------------------------
# TC6: Property test (fixed seed) over rich generated captions
# ---------------------------------------------------------------------------
_WORDS = st.sampled_from(
    [
        "watch",
        "moment",
        "clip",
        "studio",
        "story",
        "coach",
        "reply",
        "finale",
        "round",
        "season",
        "break",
        "crowd",
    ]
)
_QUOTED = st.sampled_from(
    [
        '"never quit"',
        "'hold on'",
        'he said "wait"',
        "don't blink",
        '"best take"',
    ]
)
_EMOJIS = st.sampled_from(["\U0001f525", "\U0001f3af", "\U0001f602", "\U0001f3ac", "\U0001f680", "\U0001f4af"])
_TAGS = st.sampled_from(["#podcast", "#clips", "#fyp", "#storytime", "#2026", "#daily", "#highlight"])
_NUMS = st.integers(min_value=1, max_value=99).map(str)


@st.composite
def _rich_caption(draw) -> str:
    para1 = f"{draw(_WORDS)} {draw(_QUOTED)} {draw(_EMOJIS)}"
    para2 = f"{draw(_WORDS)} part {draw(_NUMS)} {draw(_WORDS)}"
    tags = draw(st.lists(_TAGS, min_size=2, max_size=3, unique=True))
    sep1 = draw(st.sampled_from(["\n\n", "\n"]))
    sep2 = draw(st.sampled_from(["\n\n", "\n"]))
    return f"{para1}{sep1}{para2}{sep2}{' '.join(tags)}"


def _vary_whitespace(text: str, mode: int) -> str:
    tokens = text.split()
    if mode == 0:
        return " ".join(tokens)
    if mode == 1:
        return "  " + "\n\n".join(tokens[:3]) + "   " + " ".join(tokens[3:]) + "  "
    if mode == 2:
        return text.replace("\n\n", "\n").replace(" ", "  ")
    return "\n".join(tokens)


def _mutate_non_whitespace(text: str, kind: int) -> str:
    if kind == 0:
        return text + " extra"
    if kind == 1:
        for idx, ch in enumerate(text):
            if ch.isdigit():
                new_digit = "0" if ch != "0" else "9"
                return text[:idx] + new_digit + text[idx + 1 :]
        return text + " 999"
    if kind == 2:
        return text + " #wrongtag"
    return "\u2728 " + text


@seed(20261229)
@HYP_TC6
@given(
    wanted=_rich_caption(),
    should_match=st.booleans(),
    place=st.sampled_from(["json", "dom", "meta"]),
    ws_mode=st.integers(min_value=0, max_value=3),
    mut_kind=st.integers(min_value=0, max_value=3),
    put_wanted_in_recommended=st.booleans(),
)
def test_tc6_property_caption_confirmed_iff_equal_up_to_whitespace(
    real_browser,
    wanted: str,
    should_match: bool,
    place: str,
    ws_mode: int,
    mut_kind: int,
    put_wanted_in_recommended: bool,
):
    """TC6: Confirmed iff the video's own caption equals wanted up to whitespace."""
    if should_match:
        video_caption = _vary_whitespace(wanted, ws_mode)
        assert " ".join(video_caption.split()) == " ".join(wanted.split())
    else:
        video_caption = _mutate_non_whitespace(wanted, mut_kind)
        assert " ".join(video_caption.split()) != " ".join(wanted.split())
        assert "".join(video_caption.split()) != "".join(wanted.split())

    spec = VideoPageSpec(
        video_id=VID_1,
        json_desc=video_caption if place == "json" else "Unrelated fallback json #none",
        dom_desc=video_caption if place == "dom" else "Unrelated fallback dom #none",
        meta_caption=video_caption if place == "meta" else "Unrelated fallback meta #none",
        recommended_captions=(wanted,) if (not should_match and put_wanted_in_recommended) else (),
        include_recommended_in_json=(not should_match and put_wanted_in_recommended),
    )
    site = LocalTikTokConfirmSite(
        profile_video_ids=[VID_1],
        video_pages={VID_1: spec},
    )
    found = _run_find_recent(real_browser, site, caption=wanted)

    if should_match:
        assert found == VID_1, (
            f"TC6 false negative (place={place}, ws_mode={ws_mode}):\n"
            f"  wanted={wanted!r}\n  video_caption={video_caption!r}\n  got={found!r}"
        )
    else:
        assert found is None, (
            f"TC6 false positive (place={place}, mut_kind={mut_kind}, rec={put_wanted_in_recommended}):\n"
            f"  wanted={wanted!r}\n  video_caption={video_caption!r}\n  got={found!r}"
        )
