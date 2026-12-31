"""TikTok's own status code decides (docs/INVARIANTS.md, TKO1). Written from the rule text and the public contract.

TKO1: let c be the `statusCode` (or `status_code`) of `__DEFAULT_SCOPE__["webapp.video-detail"]` in the page's
`__UNIVERSAL_DATA_FOR_REHYDRATION__` script, or null when the script, the entry or a whole number is missing. For a
TikTok page that is no block page and no 404 or 410, `track.detect_offline_or_block` says offline iff c is one of
{10204, 10216, 10217, 10221, 10222}, or c is null and the page says "video currently unavailable" or "couldn't find
this account" (upper or lower case). The next read of a live post clears an earlier `offline` (VW7).

Public name used: track.detect_offline_or_block(platform, status_code, html, url). The pages are shaped like a real
TikTok video page: the page data script, whose translation data carries both phrases on every page.
"""
from __future__ import annotations

import json
import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from autoclip import appbridge, db, track

from test_new3_views_payouts import (_allow_loopback_only, _insert_post, _iso, _setup_home,
                                     _start_local_server, _utc)

VIDEO_ID = "7301234567890123456"
URL = f"https://www.tiktok.com/@ttcreator/video/{VIDEO_ID}"
REMOVED = (10204, 10216, 10217, 10221, 10222)
PHRASES = ("Video currently unavailable", "Couldn't find this account")
TRANSLATIONS = {
    "translation": {
        "webapp_video_unavailable": PHRASES[0],
        "webapp_user_not_found": PHRASES[1],
        "webapp_like": "Like",
    }
}
_ABSENT = object()


def item(views=4321, likes=55, comments=7) -> dict:
    return {"itemInfo": {"itemStruct": {"id": VIDEO_ID, "desc": "final lap",
                                        "stats": {"playCount": views, "diggCount": likes, "commentCount": comments}}}}


def script(payload: str) -> str:
    return f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{payload}</script>'


def document(body: str) -> str:
    return ('<!DOCTYPE html><html lang="en"><head><title>TikTok - Make Your Day</title></head>'
            f'<body><div id="app"></div>{body}</body></html>')


def page(code=0, *, key="statusCode", translations=TRANSLATIONS, detail=_ABSENT, live: dict | None = None) -> str:
    """A TikTok video page. `detail` replaces the whole video-detail entry (None leaves the entry out)."""
    if detail is _ABSENT:
        detail = dict(live if live is not None else (item() if code == 0 else {}))
        if code is not _ABSENT:
            detail[key] = code
        detail["statusMsg"] = ""
    scope: dict = {"webapp.app-context": {"language": "en", "region": "US"}}
    if translations is not None:
        scope["webapp.i18n-translation"] = translations
    if detail is not None:
        scope["webapp.video-detail"] = detail
    return document(script(json.dumps({"__DEFAULT_SCOPE__": scope})))


def said(html: str, status: int = 200, url: str = URL):
    return track.detect_offline_or_block("tiktok", status, html, url)


def assert_offline(got):
    kind, reason = got
    assert kind == "offline" and isinstance(reason, str) and reason.strip(), got


# ================================================================================================================
# examples
# ================================================================================================================
def test_the_live_page_really_carries_both_phrases():
    html = page(0).lower()
    for phrase in PHRASES:
        assert phrase.lower() in html


@pytest.mark.parametrize("key", ["statusCode", "status_code"])
def test_a_live_page_is_not_offline_although_it_carries_the_words(key):
    assert said(page(0, key=key)) == (None, None)


@pytest.mark.parametrize("key", ["statusCode", "status_code"])
@pytest.mark.parametrize("code", REMOVED)
def test_each_removed_code_is_offline_with_or_without_the_words(code, key):
    assert_offline(said(page(code, key=key)))
    assert_offline(said(page(code, key=key, translations=None)))


@pytest.mark.parametrize("code", [1, 10000, 10203, 10205, 10215, 10218, 10220, 10223, 100002, -1])
def test_another_code_is_not_offline_even_with_the_words(code):
    assert said(page(code)) == (None, None)


def broken_pages(words: bool) -> dict[str, str]:
    """Pages on which there is no status code. With `words` they also say both phrases."""
    t = TRANSLATIONS if words else None
    text = "".join(f"<p>{p}</p>" for p in PHRASES) if words else "<p>Loading</p>"
    return {
        "no-script": document(text),
        "cut-off-json": document(text + script('{"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCo')),
        "empty-script": document(text + script("")),
        "json-list": document(text + script("[1, 2]")),
        "json-null": document(text + script("null")),
        "scope-not-a-dict": document(text + script('{"__DEFAULT_SCOPE__": 5}')),
        "no-video-detail": page(translations=t, detail=None),
        "detail-not-a-dict": page(translations=t, detail="nope"),
        "detail-null": document(text + script('{"__DEFAULT_SCOPE__": {"webapp.video-detail": null}}')),
        "no-status-code": page(_ABSENT, translations=t),
        "status-null": page(None, translations=t),
        "status-words": page("ok", translations=t),
    }


@pytest.mark.parametrize("name", sorted(broken_pages(True)))
def test_without_a_status_code_the_words_decide(name):
    assert_offline(said(broken_pages(True)[name]))
    assert said(broken_pages(False)[name]) == (None, None)


@pytest.mark.parametrize("phrase", PHRASES)
@pytest.mark.parametrize("change", [str.lower, str.upper, str.title])
def test_each_phrase_alone_in_any_case_counts_when_there_is_no_code(phrase, change):
    assert_offline(said(document(f"<main><h2>{change(phrase)}</h2></main>")))


@pytest.mark.parametrize("status,url,extra", [
    (429, URL, ""),
    (200, "https://www.tiktok.com/captcha", ""),
    (200, URL, "<div id='captcha-verify'>Please complete captcha</div>"),
], ids=["rate-limit", "captcha-redirect", "captcha-page"])
@pytest.mark.parametrize("code", [0, 10204, None])
def test_a_block_page_is_blocked_whatever_its_code_and_words(status, url, extra, code):
    html = page(code).replace("</body>", extra + "</body>")
    kind, reason = said(html, status, url)
    assert kind == "blocked" and reason, (kind, reason)


@pytest.mark.parametrize("status", [404, 410])
def test_404_and_410_stay_offline(status):
    assert_offline(said(page(0), status))


@pytest.mark.parametrize("key", ["statusCode", "status_code"])
@pytest.mark.parametrize("code", REMOVED)
def test_a_removed_code_written_as_text_is_offline(code, key):
    assert_offline(said(page(str(code), key=key, translations=None)))


@pytest.mark.parametrize("code", ["0", "10205"])
def test_another_code_written_as_text_is_not_offline_even_with_the_words(code):
    assert said(page(code)) == (None, None)


# ================================================================================================================
# TKO1, generated
# ================================================================================================================
@st.composite
def cased(draw, text):
    flags = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(c.upper() if f else c.lower() for c, f in zip(text, flags))


codes = st.one_of(
    st.just(0),
    st.sampled_from(REMOVED),
    st.integers(min_value=-10**6, max_value=10**6),
    st.sampled_from(["no-script", "broken-json", "no-entry", "no-field", "null", "words"]),
)


@seed(20261230)
@settings(max_examples=400, deadline=None, database=None)
@given(code=codes, key=st.sampled_from(["statusCode", "status_code"]),
       phrases=st.lists(st.sampled_from(PHRASES).flatmap(cased), max_size=2), in_translations=st.booleans(),
       views=st.integers(min_value=0, max_value=10**8), as_text=st.booleans())
def test_TKO1_property_the_status_code_decides_and_words_only_without_one(code, key, phrases, in_translations,
                                                                          views, as_text):
    translations = {"translation": {f"k{i}": p for i, p in enumerate(phrases)}} if in_translations else None
    visible = "" if in_translations else "".join(f"<p>{p}</p>" for p in phrases)
    live = item(views=views)
    if code == "no-script":
        html = document("".join(f"<p>{p}</p>" for p in phrases))  # no script at all: the words are on the page
        c = None
    elif code == "broken-json":
        body = json.dumps({"__DEFAULT_SCOPE__": {"webapp.i18n-translation": translations}})[:-3]
        html = document(visible + script(body))
        c = None
    elif code == "no-entry":
        html = page(translations=translations, detail=None).replace("</body>", visible + "</body>")
        c = None
    else:
        if isinstance(code, str):
            value = {"no-field": _ABSENT, "null": None, "words": "removed"}[code]
        else:  # text of digits counts as that number
            value = str(code) if as_text and code >= 0 else code
        html = page(value, key=key, translations=translations, live=live).replace("</body>", visible + "</body>")
        c = code if isinstance(code, int) else None

    offline = c in REMOVED or (c is None and bool(phrases))
    got = said(html)
    if offline:
        assert_offline(got)
    else:
        assert got == (None, None)


# ================================================================================================================
# the real tracking path: real fetcher, local HTTP server
# ================================================================================================================
PATH = f"/@ttcreator/video/{VIDEO_ID}"


def tracked(tmp_path, port):
    cfg, _ = _setup_home(tmp_path)
    conn = db.connect(cfg)
    old = _iso(_utc(-3600))
    post_id = _insert_post(conn, clip_id="tt-live", account_id="tt1", platform="tiktok", campaign_id=None,
                           post_url=f"http://127.0.0.1:{port}{PATH}", posted_at=old, status="published",
                           metrics=[(old, 100, 2)])
    return cfg, conn, post_id


def row_of(cfg, post_id) -> dict:
    listed = appbridge.verb_views_list(cfg, limit=50, procs=lambda: [])
    return {r["id"]: r for r in listed["posts"]}[post_id]


def refresh(conn, cfg, after_s):
    track.refresh_views(conn, cfg, now=lambda: _utc(after_s), fetcher=track.fetch_public_metrics_detailed,
                        sleep_fn=lambda s: None)


def one_pass(conn, cfg, after_s):
    track.run(conn, cfg, fetcher=track.fetch_public_metrics_detailed, sleep=False)


@pytest.mark.parametrize("read", [refresh, one_pass], ids=["refresh_views", "run"])
def test_a_post_marked_offline_is_cleared_by_the_next_read_of_its_live_page(tmp_path, monkeypatch, read):
    with _allow_loopback_only(monkeypatch):
        srv, port, hits = _start_local_server({PATH: (200, page(0, live=item(views=8765)), {})})
        try:
            cfg, conn, post_id = tracked(tmp_path, port)
            track.save_post_refresh_meta(conn, post_id, offline=True, error="Video currently unavailable",
                                         read_at=_iso(_utc(-3600)), gone_reason="Video currently unavailable")
            conn.commit()
            assert row_of(cfg, post_id)["offline"] is True

            read(conn, cfg, 0)

            row = row_of(cfg, post_id)
            assert PATH in hits
            assert row["offline"] is False
            assert row["read_error"] is None
            assert row["views"] == 8765
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


@pytest.mark.parametrize("read", [refresh, one_pass], ids=["refresh_views", "run"])
def test_a_removed_video_goes_offline_and_a_live_one_stays_online(tmp_path, monkeypatch, read):
    routes = {PATH: (200, page(0, live=item(views=500)), {})}
    with _allow_loopback_only(monkeypatch):
        srv, port, _hits = _start_local_server(routes)
        try:
            cfg, conn, post_id = tracked(tmp_path, port)

            read(conn, cfg, 0)
            row = row_of(cfg, post_id)
            assert row["offline"] is False and row["views"] == 500

            routes[PATH] = (200, page(10204), {})
            read(conn, cfg, 400)
            row = row_of(cfg, post_id)
            assert row["offline"] is True
            assert row["read_error"]
            assert row["views"] == 500, "the last count stays"
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
