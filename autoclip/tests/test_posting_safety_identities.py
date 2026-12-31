"""Posting safety rules PS2 (Instagram identity) and PS6 (YouTube account identity).

Written strictly from docs/INVARIANTS.md ("Posting safety", PS2 and PS6) and public contracts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from abkit import FakeContext, FakePage, make_opener, make_youtube_page, seed_profile_dir
from autoclip import appbridge, config, db, loop, post, signin
from autoclip.post import browser
from autoclip.types import ClipRecord
from conftest import install_accepting_campaign_status, iso, make_campaign
from loopclock import FakeClock
from loopkit import neutralize_stages

UTC = timezone.utc
START = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
CH_A = "UC" + "a" * 22
CH_B = "UC" + "b" * 22
CH_C = "UC" + "c" * 22
_ENV_N = 0


# ---------------------------------------------------------------------------
# Pure-Python Playwright-like Instagram Upload Page for PS2
# ---------------------------------------------------------------------------


class _IGLocator:
    def __init__(self, page: "FakeIGUploadPage", kind: str, query: str = "", idx: int = 0):
        self._page = page
        self._kind = kind
        self._query = query
        self._idx = idx

    @property
    def first(self) -> "_IGLocator":
        return _IGLocator(self._page, self._kind, self._query, 0)

    def nth(self, i: int) -> "_IGLocator":
        return _IGLocator(self._page, self._kind, self._query, i)

    def locator(self, sub: str) -> "_IGLocator":
        return _IGLocator(self._page, "css", f"{self._query} {sub}".strip(), 0)

    def filter(self, **_kw: Any) -> "_IGLocator":
        return self

    def _matches(self) -> list[dict[str, Any]]:
        return self._page._resolve(self._kind, self._query)

    def count(self) -> int:
        return len(self._matches())

    def all(self) -> list["_IGLocator"]:
        return [_IGLocator(self._page, self._kind, self._query, i) for i in range(self.count())]

    def is_visible(self, **_kw: Any) -> bool:
        return self.count() > self._idx

    def wait_for(self, **_kw: Any) -> None:
        if not self.is_visible():
            raise TimeoutError(f"not visible: {self._kind}:{self._query}")

    def bounding_box(self, **_kw: Any) -> dict[str, float] | None:
        return {"x": 10.0, "y": 10.0, "width": 40.0, "height": 40.0} if self.is_visible() else None

    def scroll_into_view_if_needed(self, **_kw: Any) -> None:
        return None

    def get_attribute(self, name: str, **_kw: Any) -> str | None:
        m = self._matches()
        if self._idx >= len(m):
            return None
        return m[self._idx].get("attrs", {}).get(name)

    def inner_text(self, **_kw: Any) -> str:
        m = self._matches()
        if self._idx >= len(m):
            return ""
        return m[self._idx].get("text", "")

    def text_content(self, **_kw: Any) -> str:
        return self.inner_text()

    def click(self, **_kw: Any) -> None:
        m = self._matches()
        if self._idx >= len(m):
            raise TimeoutError(f"cannot click missing {self._kind}:{self._query}")
        action = m[self._idx].get("action")
        if callable(action):
            action()

    def fill(self, value: str, **_kw: Any) -> None:
        self._page.caption_typed = value

    def input_value(self, **_kw: Any) -> str:
        return self._page.caption_typed or ""

    def set_input_files(self, path: Any, **_kw: Any) -> None:
        self._page.file_uploaded = str(path)
        self._page.stage = "crop"
        if self._page.on_file_uploaded is not None:
            self._page.on_file_uploaded(self._page)


class FakeIGUploadPage:
    """Models Instagram web nav handle, ds_user_id cookies, Create->Next->Share flow, and Share click count."""

    def __init__(
        self,
        *,
        nav_handle: str | None,
        ds_user_ids: list[str] | None = None,
        on_file_uploaded: Callable[["FakeIGUploadPage"], None] | None = None,
    ):
        self.url = "https://www.instagram.com/"
        self.nav_handle = nav_handle
        self.ds_user_ids = list(ds_user_ids or [])
        self.on_file_uploaded = on_file_uploaded
        self.stage = "home"
        self.share_clicks = 0
        self.file_uploaded: str | None = None
        self.caption_typed: str | None = None
        self.keyboard = self
        self.mouse = SimpleNamespace(move=lambda *a, **k: None, click=lambda *a, **k: None, wheel=lambda *a, **k: None)
        self.viewport_size = {"width": 1280, "height": 800}
        self._listeners: dict[str, list[Any]] = {}

    def on(self, event: str, cb: Any) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def remove_listener(self, event: str, cb: Any) -> None:
        if cb in self._listeners.get(event, []):
            self._listeners[event].remove(cb)

    def screenshot(self, *a, **k) -> bytes:
        return b""

    def set_viewport_size(self, sz, **k) -> None:
        self.viewport_size = dict(sz)

    def type(self, text: str, **_kw: Any) -> None:
        self.caption_typed = (self.caption_typed or "") + text

    def press(self, *_a: Any, **_kw: Any) -> None:
        return None

    def goto(self, url: str, **_kw: Any) -> None:
        self.url = url

    def wait_for_load_state(self, *_a: Any, **_kw: Any) -> None:
        return None

    def wait_for_timeout(self, *_a: Any, **_kw: Any) -> None:
        return None

    def add_locator_handler(self, *_a: Any, **_kw: Any) -> None:
        return None

    def remove_locator_handler(self, *_a: Any, **_kw: Any) -> None:
        return None

    def title(self) -> str:
        return "Instagram"

    def content(self) -> str:
        if self.stage == "shared":
            return '<html><body>Your reel has been shared <a href="/reel/IGOK123456/">View</a></body></html>'
        prof = f'<nav><a href="/{self.nav_handle}/">Profile</a></nav>' if self.nav_handle else "<nav></nav>"
        return f"<html><body>{prof}</body></html>"

    def inner_text(self, sel: str = "body", **_kw: Any) -> str:
        if self.stage == "shared":
            return "Your reel has been shared"
        return "Profile Create" if self.nav_handle else "Create"

    def locator(self, sel: str) -> _IGLocator:
        return _IGLocator(self, "css", sel)

    def get_by_role(self, role: str, **kw: Any) -> _IGLocator:
        name = kw.get("name", "")
        if isinstance(name, re.Pattern):
            name = name.pattern
        return _IGLocator(self, "role", f"{role}:{name}")

    def get_by_text(self, text: Any, **_kw: Any) -> _IGLocator:
        q = text.pattern if isinstance(text, re.Pattern) else str(text)
        return _IGLocator(self, "text", q)

    def evaluate(self, script: str, *args: Any) -> Any:
        s = script.lower()
        if self.stage == "shared" and "reel" in s:
            return "/reel/IGOK123456/"
        if "href" in s or "profile" in s or "nav" in s:
            if self.nav_handle:
                href = f"/{self.nav_handle.lstrip('@')}/"
                if "queryselectorall" in s or "map(" in s or "for (" in s:
                    return [href]
                return href
            return [] if ("queryselectorall" in s or "map(" in s or "for (" in s) else None
        if "innertext" in s or "textcontent" in s:
            return self.inner_text()
        return None

    def _on_create(self) -> None:
        self.stage = "picker"

    def _on_next(self) -> None:
        if self.stage == "crop":
            self.stage = "edit"
        elif self.stage == "edit":
            self.stage = "caption"

    def _on_share(self) -> None:
        self.share_clicks += 1
        self.stage = "shared"
        self.url = "https://www.instagram.com/reel/IGOK123456/"
        payload = {"status": "ok", "code": "IGOK123456", "media": {"code": "IGOK123456", "pk": "987654321"}}
        raw_bytes = json.dumps(payload).encode("utf-8")
        fake_resp = SimpleNamespace(
            status=200,
            ok=True,
            url="https://www.instagram.com/api/v1/media/configure_to_clips/",
            request=SimpleNamespace(method="POST", url="https://www.instagram.com/api/v1/media/configure_to_clips/"),
            headers={"content-type": "application/json"},
            json=lambda: payload,
            text=lambda: raw_bytes.decode("utf-8"),
            body=lambda: raw_bytes,
        )
        for cb in list(self._listeners.get("response", [])):
            cb(fake_resp)

    def _resolve(self, kind: str, query: str) -> list[dict[str, Any]]:
        q = query.lower()
        # Shared confirmation / reel links
        if self.stage == "shared" and any(tok in q for tok in ("shared", "/reel/", "reel")):
            return [{"text": "Your reel has been shared", "attrs": {"href": "/reel/IGOK123456/"}}]
        # Profile navigation link
        if self.nav_handle and ("profile" in q or ("nav" in q and "a[" in q) or "a[href]" == q):
            return [{"text": "Profile", "attrs": {"href": f"/{self.nav_handle.lstrip('@')}/", "aria-label": "Profile"}}]
        # Create button
        if self.stage == "home" and any(tok in q for tok in ("create", "new post")):
            return [{"text": "Create", "attrs": {"aria-label": "New post"}, "action": self._on_create}]
        # File input
        if self.stage in ("picker", "home") and ('type="file"' in q or "type='file'" in q):
            return [{"text": "", "attrs": {"type": "file"}}]
        # Next button (in crop/edit dialog)
        if self.stage in ("crop", "edit") and ("next" in q or "_ac76" in q):
            return [{"text": "Next", "attrs": {"role": "button"}, "action": self._on_next}]
        # Caption box
        if self.stage == "caption" and any(tok in q for tok in ("textbox", "caption", "contenteditable", "textarea")):
            return [{"text": self.caption_typed or "", "attrs": {"contenteditable": "true"}, "action": lambda: None}]
        # Share button (in caption dialog)
        if self.stage == "caption" and (("share" in q and "shared" not in q) or "_ac76" in q):
            return [{"text": "Share", "attrs": {"role": "button"}, "action": self._on_share}]
        return []


class FakeIGContext:
    def __init__(self, page: FakeIGUploadPage):
        self.pages = [page]
        self._page = page

    def new_page(self) -> FakeIGUploadPage:
        return self._page

    def cookies(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [
            {"name": "ds_user_id", "value": uid, "domain": ".instagram.com", "path": "/"}
            for uid in self._page.ds_user_ids
        ]

    def close(self) -> None:
        return None


def _build_ig_env(make_env, monkeypatch, *, handle: str = "@ig_owner", saved_uid: str | None = None):
    global _ENV_N
    _ENV_N += 1
    clock = FakeClock(START)
    clock.install(monkeypatch)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(browser, "presence", lambda *_a, **_k: None)
    monkeypatch.setattr(browser, "pause", lambda *_a, **_k: None)
    monkeypatch.setattr(browser, "human_scroll", lambda *_a, **_k: None)
    e = make_env(accounts=[], home_name=f"ps2-{_ENV_N}")
    acct = {
        "id": "ig1",
        "platform": "instagram",
        "niche": "podcasts",
        "handle": handle,
        "profile_dir": "profiles/ig1",
        "active": True,
        "posting": True,
        "created_at": iso(START - timedelta(days=15)),
    }
    seed_profile_dir(e.home, "profiles/ig1")
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [acct]}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)
    e.conn.close()
    e.conn = db.connect(e.cfg)

    camp = make_campaign(
        id="cr-ps2",
        title="IG Identity Campaign",
        platforms=["instagram"],
        cpm_by_platform={"instagram": 3.0},
        ends_at="2030-06-30T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(e.conn, camp, status="joined")
    install_accepting_campaign_status(monkeypatch)
    neutralize_stages(monkeypatch)

    if saved_uid is not None:
        norm = handle.strip().lstrip("@").lower()
        db.kv_set(e.conn, f"instagram_user_id:ig1:{norm}", saved_uid)

    clip_path = e.home / "clips" / "cr-ps2" / "c-ig.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"igidentity" * 40)
    digest = hashlib.sha256(clip_path.read_bytes()).hexdigest()
    clip_path.with_suffix(".evidence.json").write_text(
        json.dumps({
            "clip_sha256": digest,
            "layers": [{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Info", "adds_info": True}],
        }),
        encoding="utf-8",
    )
    rec = ClipRecord(
        id="c-ig",
        campaign_id="cr-ps2",
        source_sha256="src-ig",
        path=str(clip_path),
        duration_s=24.0,
        score=88.0,
        best_platform="instagram",
        originality=["card"],
        caption_preset="clean",
        card_style="dark",
        phash=digest[:16],
        caption_text="Morning coffee routine #ad",
        hashtags=["#ad", "#coffee"],
        title="Morning coffee routine",
    )
    db.save_clip(e.conn, rec, status="ready")
    return e, clock, clip_path


def _install_fake_ig_page(monkeypatch, page: FakeIGUploadPage) -> None:
    @contextlib.contextmanager
    def open_profile(_profile_dir, **_k):
        ctx = FakeIGContext(page)
        try:
            yield ctx, page
        finally:
            ctx.close()

    monkeypatch.setattr(browser, "open_profile", open_profile)
    monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
    monkeypatch.setattr(post, "public_check", lambda *a, **k: True)
    monkeypatch.setattr(post, "public_check_detail", lambda *a, **k: (True, "ok"))


# ---------------------------------------------------------------------------
# PS2: Instagram identity truth table, mid-upload flip, kv save/delete
# ---------------------------------------------------------------------------


def test_ps2_first_positive_handle_match_with_cookie_posts_and_saves_user_id(make_env, monkeypatch):
    e, clock, _ = _build_ig_env(make_env, monkeypatch, handle="@IG_Owner", saved_uid=None)
    page = FakeIGUploadPage(nav_handle="ig_owner", ds_user_ids=["99887766"])
    _install_fake_ig_page(monkeypatch, page)

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-ig")
    assert page.share_clicks == 1
    assert db.kv_get(e.conn, "instagram_user_id:ig1:ig_owner") == "99887766"
    row = e.conn.execute("SELECT status, error FROM posts WHERE clip_id='c-ig'").fetchone()
    assert row is not None and row[0] != "failed_safe", row
    assert not str(row[1] or "").startswith("Instagram identity:"), row


def test_ps2_old_account_without_saved_id_or_cookie_can_post_on_positive_handle_match(make_env, monkeypatch):
    e, clock, _ = _build_ig_env(make_env, monkeypatch, handle="@legacy_ig", saved_uid=None)
    page = FakeIGUploadPage(nav_handle="legacy_ig", ds_user_ids=[])
    _install_fake_ig_page(monkeypatch, page)

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-ig")
    assert page.share_clicks == 1
    row = e.conn.execute("SELECT status, error FROM posts WHERE clip_id='c-ig'").fetchone()
    assert row is not None and row[0] != "failed_safe", row
    assert not str(row[1] or "").startswith("Instagram identity:"), row


def test_ps2_unreadable_nav_handle_succeeds_when_cookie_matches_saved_id(make_env, monkeypatch):
    e, clock, _ = _build_ig_env(make_env, monkeypatch, handle="@ig_owner", saved_uid="55443322")
    page = FakeIGUploadPage(nav_handle=None, ds_user_ids=["55443322"])
    _install_fake_ig_page(monkeypatch, page)

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-ig")
    assert page.share_clicks == 1
    row = e.conn.execute("SELECT status, error FROM posts WHERE clip_id='c-ig'").fetchone()
    assert row is not None and row[0] != "failed_safe", row
    assert not str(row[1] or "").startswith("Instagram identity:"), row


@pytest.mark.parametrize(
    "case,nav_handle,ds_ids,saved_uid",
    [
        ("wrong_handle_no_cookie", "someone_else", [], None),
        ("wrong_handle_even_with_matching_cookie", "someone_else", ["112233"], "112233"),
        ("wrong_cookie_even_with_matching_handle", "ig_owner", ["999999"], "112233"),
        ("both_unknown", None, [], "112233"),
        ("cookie_only_no_saved_id", None, ["112233"], None),
        ("multiple_conflicting_cookies_no_handle", None, ["112233", "445566"], "112233"),
        ("empty_cookie_no_handle", None, [""], "112233"),
    ],
)
def test_ps2_mismatched_or_unknown_identity_before_upload_blocks_with_zero_clicks(
    make_env, monkeypatch, case, nav_handle, ds_ids, saved_uid
):
    e, clock, _ = _build_ig_env(make_env, monkeypatch, handle="@ig_owner", saved_uid=saved_uid)
    page = FakeIGUploadPage(nav_handle=nav_handle, ds_user_ids=ds_ids)
    _install_fake_ig_page(monkeypatch, page)

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-ig")
    assert page.share_clicks == 0, f"PS2 ({case}): Share was clicked despite bad/unknown identity!"
    row = e.conn.execute("SELECT status, error, posted_at FROM posts WHERE clip_id='c-ig'").fetchone()
    assert row is not None
    assert row[0] == "failed_safe", f"PS2 ({case}): expected failed_safe, got {row!r}"
    assert str(row[1] or "").startswith("Instagram identity: "), f"PS2 ({case}): unexpected error {row[1]!r}"
    assert not row[2]
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-ig'").fetchone()[0] == "ready"
    retry_rows = e.conn.execute("SELECT key, value FROM kv WHERE key LIKE '%retry%'").fetchall()
    assert not any("c-ig" in k for k, _ in retry_rows)


@pytest.mark.parametrize("flip_kind", ["handle_switched", "cookie_switched", "both_vanished"])
def test_ps2_identity_rechecked_right_before_share_stops_mid_upload_account_switch(
    make_env, monkeypatch, flip_kind
):
    e, clock, _ = _build_ig_env(make_env, monkeypatch, handle="@ig_owner", saved_uid="777888")

    def switch_session(pg: FakeIGUploadPage) -> None:
        if flip_kind == "handle_switched":
            pg.nav_handle = "other_account"
        elif flip_kind == "cookie_switched":
            pg.ds_user_ids = ["999000"]
        else:
            pg.nav_handle = None
            pg.ds_user_ids = []

    page = FakeIGUploadPage(nav_handle="ig_owner", ds_user_ids=["777888"], on_file_uploaded=switch_session)
    _install_fake_ig_page(monkeypatch, page)

    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-ig")
    assert page.file_uploaded is not None, "upload should have started before mid-upload switch"
    assert page.share_clicks == 0, f"PS2: Share clicked after mid-upload {flip_kind}!"
    row = e.conn.execute("SELECT status, error FROM posts WHERE clip_id='c-ig'").fetchone()
    assert row[0] == "failed_safe" and str(row[1] or "").startswith("Instagram identity: "), row
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-ig'").fetchone()[0] == "ready"


def test_ps2_bridge_handle_change_and_account_remove_delete_saved_instagram_user_id(make_env, monkeypatch):
    e, _, _ = _build_ig_env(make_env, monkeypatch, handle="@ig_owner", saved_uid="12345678")
    assert db.kv_get(e.conn, "instagram_user_id:ig1:ig_owner") == "12345678"

    r_set = appbridge.dispatch(e.cfg, ["account-set", "--id", "ig1", "--handle", "@ig_renamed"])
    assert r_set["ok"] is True, r_set
    assert db.kv_get(e.conn, "instagram_user_id:ig1:ig_owner") is None

    db.kv_set(e.conn, "instagram_user_id:ig1:ig_renamed", "87654321")
    appbridge.dispatch(config.load(e.home), ["account-set", "--id", "ig1", "--posting", "false"])
    monkeypatch.setattr(browser, "chrome_holds_profile", lambda *_a, **_k: False)
    r_rm = appbridge.dispatch(config.load(e.home), ["account-remove", "--id", "ig1"])
    assert r_rm["ok"] is True, r_rm
    assert db.kv_get(e.conn, "instagram_user_id:ig1:ig_renamed") is None


def test_ps2_instagram_signin_saves_ds_user_id_binding(make_env, monkeypatch):
    global _ENV_N
    _ENV_N += 1
    e = make_env(accounts=[], home_name=f"ps2-signin-{_ENV_N}")
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": []}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)

    start = signin.verb_account_signin_start(
        e.cfg, platform="instagram", spawner=lambda *_a, **_k: SimpleNamespace(pid=4242)
    )
    assert start["ok"] is True, start
    sid = start["session_id"]

    ig_page = FakePage(
        url="https://www.instagram.com/",
        title="Instagram",
        body="Profile",
        cookies=[
            {"name": "sessionid", "value": "sess_val", "domain": ".instagram.com", "path": "/"},
            {"name": "ds_user_id", "value": "31415926", "domain": ".instagram.com", "path": "/"},
        ],
    )
    monkeypatch.setattr(
        signin,
        "inspect_signin_page",
        lambda platform, ctx, page: ("signed_in", {"handle": "new_ig_user", "instagram_user_id": "31415926", "ds_user_id": "31415926"}),
    )
    opener_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    rc = signin.run_signin_worker(
        e.home, sid, opener=make_opener(ig_page, calls=opener_calls), poll_interval_s=0.01, awake_timeout_s=2.0
    )
    assert rc == 0
    st_out = signin.verb_account_signin_status(config.load(e.home), session_id=sid)
    assert st_out.get("status") == "connected", st_out
    aid = st_out["account"]["id"]
    final_acct = config.load(e.home).account(aid)
    assert final_acct is not None and final_acct.profile_dir.is_dir()
    staging_dir = Path(opener_calls[0][0][0]).resolve()
    assert staging_dir != final_acct.profile_dir.resolve()
    assert not staging_dir.exists()
    c = db.connect(config.load(e.home))
    try:
        assert db.kv_get(c, f"instagram_user_id:{aid}:new_ig_user") == "31415926"
    finally:
        c.close()


@seed(2026122802)
@settings(max_examples=12, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    nav=st.sampled_from([None, "ig_owner", "IG_OWNER", "wrong_user"]),
    cookie=st.sampled_from([None, "1001", "2002"]),
    saved=st.sampled_from([None, "1001"]),
)
def test_ps2_instagram_identity_truth_table(make_env, monkeypatch, nav, cookie, saved):
    with monkeypatch.context() as mp:
        e, clock, _ = _build_ig_env(make_env, mp, handle="@ig_owner", saved_uid=saved)
        try:
            page = FakeIGUploadPage(nav_handle=nav, ds_user_ids=[cookie] if cookie is not None else [])
            _install_fake_ig_page(mp, page)
            loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-ig")

            h_norm = nav.lower() if nav else None
            h_match = h_norm == "ig_owner"
            h_mismatch = h_norm is not None and h_norm != "ig_owner"
            i_match = cookie is not None and saved is not None and cookie == saved
            i_mismatch = cookie is not None and saved is not None and cookie != saved
            expected_allow = (h_match or i_match) and (not h_mismatch) and (not i_mismatch)

            if expected_allow:
                assert page.share_clicks == 1, f"expected allow for {(nav, cookie, saved)}"
            else:
                assert page.share_clicks == 0, f"expected block for {(nav, cookie, saved)}"
        finally:
            e.conn.close()


# ---------------------------------------------------------------------------
# PS6: YouTube account identity (sign-in without --id, explicit re-auth, account-check)
# ---------------------------------------------------------------------------


def _make_yt_home(make_env, accounts: list[dict[str, Any]], tag: str):
    global _ENV_N
    _ENV_N += 1
    e = make_env(accounts=[], home_name=f"ps6-{tag}-{_ENV_N}")
    for a in accounts:
        if a.get("profile_dir"):
            seed_profile_dir(e.home, a["profile_dir"])
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)
    e.conn.close()
    e.conn = db.connect(e.cfg)
    return e


def _run_yt_signin(home: Path, monkeypatch, *, channel_id: str, handle: str | None, account_id: str | None = None):
    cfg = config.load(home)
    start = signin.verb_account_signin_start(
        cfg, platform="youtube", account_id=account_id, spawner=lambda *_a, **_k: SimpleNamespace(pid=4242)
    )
    assert start["ok"] is True, start
    sid = start["session_id"]
    page = make_youtube_page(channel_id=channel_id, handle=handle)
    monkeypatch.setattr(
        signin,
        "inspect_signin_page",
        lambda platform, ctx, pg: ("signed_in", {"channel_id": channel_id, "handle": handle or ""}),
    )
    opener_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    rc = signin.run_signin_worker(
        home, sid, opener=make_opener(page, calls=opener_calls), poll_interval_s=0.01, awake_timeout_s=2.0
    )
    assert rc == 0
    st_out = signin.verb_account_signin_status(config.load(home), session_id=sid)
    if st_out.get("status") == "connected":
        aid = st_out["account"]["id"]
        final_acct = config.load(home).account(aid)
        assert final_acct is not None and final_acct.profile_dir.is_dir()
        if account_id is None:
            staging_dir = Path(opener_calls[0][0][0]).resolve()
            assert staging_dir != final_acct.profile_dir.resolve()
            assert not staging_dir.exists()
    return st_out


def test_ps6_signin_without_id_reuses_matching_channel_id_only(make_env, monkeypatch):
    existing = [{
        "id": "yt_existing",
        "platform": "youtube",
        "niche": "podcasts",
        "handle": "@old_handle",
        "channel_id": CH_A,
        "profile_dir": "profiles/yt_existing",
        "active": True,
        "posting": True,
        "created_at": iso(START - timedelta(days=10)),
    }]
    e = _make_yt_home(make_env, existing, "reuse")
    st_out = _run_yt_signin(e.home, monkeypatch, channel_id=CH_A, handle="@renamed_handle")
    assert st_out["status"] == "connected", st_out
    assert st_out["account"]["id"] == "yt_existing"
    assert len(config.load(e.home).accounts) == 1


@pytest.mark.parametrize("existing_channel_id", [CH_B, None, ""])
def test_ps6_signin_without_id_same_handle_different_or_missing_channel_id_creates_new_account(
    make_env, monkeypatch, existing_channel_id
):
    acct_row: dict[str, Any] = {
        "id": "yt_orig",
        "platform": "youtube",
        "niche": "podcasts",
        "handle": "@shared_handle",
        "profile_dir": "profiles/yt_orig",
        "active": True,
        "posting": True,
        "created_at": iso(START - timedelta(days=10)),
    }
    if existing_channel_id is not None:
        acct_row["channel_id"] = existing_channel_id

    e = _make_yt_home(make_env, [acct_row], f"noreplace-{existing_channel_id or 'none'}")
    st_out = _run_yt_signin(e.home, monkeypatch, channel_id=CH_A, handle="@Shared_Handle")
    assert st_out["status"] == "connected", st_out

    cfg_after = config.load(e.home)
    assert len(cfg_after.accounts) == 2, "PS6: sign-in overwrote existing row instead of creating new account!"
    orig = next(a for a in cfg_after.accounts if a.id == "yt_orig")
    created = next(a for a in cfg_after.accounts if a.id != "yt_orig")

    assert orig.posting is True
    assert orig.profile_dir == e.home / "profiles/yt_orig"
    assert created.id != orig.id
    assert created.profile_dir != orig.profile_dir
    assert created.channel_id == CH_A
    assert created.posting is False
    norm = lambda h: str(h or "").strip().lstrip("@").lower()
    assert norm(created.handle) != norm(orig.handle), (
        f"PS6: new account handle {created.handle!r} collided with {orig.handle!r}"
    )


def test_ps6_explicit_reauth_and_account_check_channel_id_takes_precedence_over_handle(make_env, monkeypatch):
    existing = [{
        "id": "yt1",
        "platform": "youtube",
        "niche": "podcasts",
        "handle": "@alpha_ch",
        "channel_id": CH_A,
        "profile_dir": "profiles/yt1",
        "active": True,
        "posting": True,
        "created_at": iso(START - timedelta(days=10)),
    }]
    e = _make_yt_home(make_env, existing, "precedence")

    # 1. Equal channel_id with DIFFERENT handle -> succeeds in account-check!
    same_id_diff_handle = make_youtube_page(channel_id=CH_A, handle="@completely_new_handle")
    chk_ok = appbridge.verb_account_check(e.cfg, account_id="yt1", opener=make_opener(same_id_diff_handle), now=START)
    assert chk_ok["ok"] is True and chk_ok["state"] != "wrong_account", chk_ok

    # 2. Unequal channel_id with SAME handle -> wrong_account in account-check!
    diff_id_same_handle = make_youtube_page(channel_id=CH_B, handle="@alpha_ch")
    chk_bad = appbridge.verb_account_check(e.cfg, account_id="yt1", opener=make_opener(diff_id_same_handle), now=START)
    assert chk_bad["ok"] is True and chk_bad["state"] == "wrong_account", chk_bad
    assert db.account_wrong_account(e.conn, "yt1") is True

    # 3. Explicit re-auth (--id yt1) with unequal channel_id and SAME handle -> wrong_account and turns posting OFF!
    st_out = _run_yt_signin(e.home, monkeypatch, channel_id=CH_B, handle="@alpha_ch", account_id="yt1")
    assert st_out["status"] == "wrong_account", st_out
    acct_after = next(a for a in config.load(e.home).accounts if a.id == "yt1")
    assert acct_after.posting is False, "PS6: wrong_account on explicit re-auth must turn posting off"


def test_ps6_title_match_alone_never_grants_posting_permission(make_env):
    existing = [{
        "id": "yt_title",
        "platform": "youtube",
        "niche": "podcasts",
        "handle": "@studio_clips",
        "channel_id": CH_A,
        "profile_dir": "profiles/yt_title",
        "active": True,
        "posting": False,
        "created_at": iso(START - timedelta(days=10)),
    }]
    e = _make_yt_home(make_env, existing, "titleonly")

    title_only_page = FakePage(
        url=f"https://studio.youtube.com/channel/{CH_B}/videos",
        title="studio_clips - YouTube Studio",
        body="studio_clips channel dashboard",
        html="<html><head><title>studio_clips</title></head><body><h1>studio_clips</h1></body></html>",
        cookies=[{"name": "SID", "value": "ok", "domain": ".youtube.com"}],
        elements=[],
    )
    chk = appbridge.verb_account_check(e.cfg, account_id="yt_title", opener=make_opener(title_only_page), now=START)
    assert chk["state"] == "wrong_account", f"PS6: title match alone passed check: {chk!r}"

    r_on = appbridge.dispatch(config.load(e.home), ["account-set", "--id", "yt_title", "--posting", "true"])
    assert r_on["ok"] is False, f"PS6: title match allowed posting=true: {r_on!r}"


@pytest.mark.parametrize(
    "case,chan_id,chan_title,expected_label",
    [
        ("no_handle_with_name", CH_A, "First Channel", "First Channel"),
        ("no_handle_no_name", CH_C, "", CH_C),
    ],
)
def test_ps6_switcher_entry_without_handle_uses_name_or_channel_id_as_label(
    make_env, monkeypatch, case, chan_id, chan_title, expected_label
):
    e = _make_yt_home(make_env, [], f"switcher-{case}")
    start = signin.verb_account_signin_start(
        e.cfg, platform="youtube", spawner=lambda *_a, **_k: SimpleNamespace(pid=4242)
    )
    sid = start["session_id"]
    channels = [
        {"channel_id": chan_id, "handle": "", "title": chan_title},
        {"channel_id": CH_B, "handle": "@second_ch", "title": "Second Channel"},
    ]
    monkeypatch.setattr(
        signin,
        "inspect_signin_page",
        lambda platform, ctx, pg: ("pick_channel", {"channels": channels}),
    )
    opener_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    signin.run_signin_worker(
        e.home,
        sid,
        opener=make_opener(make_youtube_page(channel_id=chan_id), calls=opener_calls),
        poll_interval_s=0.01,
        awake_timeout_s=0.2,
    )
    picked = signin.verb_account_signin_pick(config.load(e.home), session_id=sid, channel_id=chan_id)
    assert picked["ok"] is True, picked
    acct_obj = next(a for a in config.load(e.home).accounts if a.id == picked["account"]["id"])
    assert acct_obj.profile_dir.is_dir()
    staging_dir = Path(opener_calls[0][0][0]).resolve()
    assert staging_dir != acct_obj.profile_dir.resolve()
    assert not staging_dir.exists()
    assert acct_obj.channel_id == chan_id
    assert str(acct_obj.handle) == expected_label, (
        f"PS6 ({case}): expected label {expected_label!r}, got {acct_obj!r}"
    )


@seed(2026122806)
@settings(max_examples=12, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    existing_specs=st.lists(
        st.tuples(
            st.sampled_from(["@demo", "DEMO", "@other"]),
            st.sampled_from([None, CH_B, CH_C]),
        ),
        min_size=1,
        max_size=3,
    ),
    incoming_cid=st.sampled_from([CH_A, CH_B]),
)
def test_ps6_youtube_identity_resolution(make_env, monkeypatch, existing_specs, incoming_cid):
    accounts = []
    for idx, (h, cid) in enumerate(existing_specs):
        row: dict[str, Any] = {
            "id": f"yt_{idx}",
            "platform": "youtube",
            "niche": "podcasts",
            "handle": h,
            "profile_dir": f"profiles/yt_{idx}",
            "active": True,
            "posting": True,
            "created_at": iso(START - timedelta(days=10)),
        }
        if cid is not None:
            row["channel_id"] = cid
        accounts.append(row)

    e = _make_yt_home(make_env, accounts, "prop")
    try:
        with monkeypatch.context() as mp:
            _run_yt_signin(e.home, mp, channel_id=incoming_cid, handle="@demo")
        cfg_after = config.load(e.home)

        matching_existing = [a for a in accounts if a.get("channel_id") == incoming_cid]
        if matching_existing:
            assert len(cfg_after.accounts) == len(accounts), "should reuse matching channel_id row"
        else:
            assert len(cfg_after.accounts) == len(accounts) + 1, "must create new row when no channel_id matches"
            new_acct = cfg_after.accounts[-1]
            assert new_acct.channel_id == incoming_cid
            assert new_acct.posting is False
            norm = lambda s: str(s or "").strip().lstrip("@").lower()
            old_handles = {norm(a["handle"]) for a in accounts}
            assert norm(new_acct.handle) not in old_handles
            assert new_acct.profile_dir not in {a["profile_dir"] for a in accounts}
    finally:
        e.conn.close()
