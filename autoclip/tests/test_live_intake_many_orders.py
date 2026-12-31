"""Multi-post, multi-campaign, and ordering interaction tests for LI1 to LI5.

Tests several posts and campaigns in one pass in every order across nine accounts
on three platforms, including fresh posts, posts waiting for recheck, closed
campaigns, already-submitted/unknown/expired posts, posts whose 30-minute
window ends in this minute, marketplaces without a deadline, and inactive
accounts.
"""
from __future__ import annotations

import dataclasses
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

import conftest as conftest_mod
from autoclip import campaignstatus as cs
from autoclip import db, loop
from autoclip import post as postmod
from autoclip import submit as submitmod
from autoclip.post import browser as browsermod
from autoclip.submit import clipster as clipstermod
from autoclip.submit import window as windowmod
from conftest import iso, make_campaign
from live_intake_kit import (
    CID_A,
    CID_B,
    CID_C,
    CID_OTHER_PAGE,
    FAR_END,
    NOW,
    PODCASTS,
    CampaignPageServer,
    LiveIntakeWorld,
    RecordingPoliteClient,
    install_loopback_only_guards,
)
from loopclock import FakeClock
from loopkit import pick_campaign
from selfimprovekit import needs_you_text

SCRIPTS_CAMPAIGN_STATUS = True


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    return install_loopback_only_guards(monkeypatch)


UTC = timezone.utc

CID_D = "44444444-4444-4444-8444-444444444444"
CID_E = "55555555-5555-4555-8555-555555555555"
CID_F = "66666666-6666-4666-8666-666666666666"
CID_CLIPSTER = "77777777-7777-4777-8777-777777777777"


def nine_accounts(
    now: datetime = NOW,
    *,
    inactive_ids: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Nine accounts across Instagram, YouTube, and TikTok."""
    created = iso(now - timedelta(days=30))
    specs = [
        ("ig1", "instagram", "ig_live_1", None),
        ("ig2", "instagram", "ig_live_2", None),
        ("ig3", "instagram", "ig_live_3", None),
        ("yt1", "youtube", "yt_live_1", "UCtestManyLive00000001A"),
        ("yt2", "youtube", "yt_live_2", "UCtestManyLive00000002B"),
        ("yt3", "youtube", "yt_live_3", "UCtestManyLive00000003C"),
        ("tt1", "tiktok", "tt_live_1", None),
        ("tt2", "tiktok", "tt_live_2", None),
        ("tt3", "tiktok", "tt_live_3", None),
    ]
    out: list[dict[str, Any]] = []
    for aid, platform, handle, channel_id in specs:
        row: dict[str, Any] = {
            "id": aid,
            "platform": platform,
            "niche": PODCASTS,
            "handle": handle,
            "created_at": created,
            "active_hours": [0, 23],
            "active": aid not in inactive_ids,
            "paid_per_day": 6,
            "caps": {"posts_per_day": 6},
        }
        if channel_id is not None:
            row["channel_id"] = channel_id
        out.append(row)
    return out


def _post_url(platform: str, token: str) -> str:
    if platform == "instagram":
        return f"https://www.instagram.com/reel/{token}/"
    if platform == "youtube":
        return f"https://www.youtube.com/shorts/{token}"
    return f"https://www.tiktok.com/@tt_live_1/video/{token}"


def _insert_published_post(
    env,
    *,
    account_id: str,
    platform: str,
    campaign_id: str,
    posted_at: datetime,
    token: str,
    sub_status: str | None = None,
    sub_ref: str = "mk-existing",
) -> int:
    url = _post_url(platform, token)
    pid = env.seed.post(
        account_id,
        posted_at,
        platform=platform,
        status="published",
        campaign_id=campaign_id,
        video_path=f"/tmp/many-{token}.mp4",
        key=f"key-{token}",
        post_url=url,
        post_id=token,
        verified_public=1,
        short_confirmed=1,
    )
    if sub_status is not None:
        env.seed.submission(pid, campaign_id, status=sub_status, ref=sub_ref)
    return pid


@dataclasses.dataclass
class PageConfig:
    text: str = "Submitted"
    button: bool = True
    brief_text: str = ""
    on_fill: Callable[[], None] | None = None


class MultiCampaignBrowser:
    """Fake Playwright page driven per campaign URL for real contentrewards.submit_post."""

    def __init__(self, monkeypatch) -> None:
        self.configs: dict[str, PageConfig] = {}
        self.visited_urls: list[str] = []
        self.clicks: list[dict[str, Any]] = []
        self.current_url: str = ""
        self._page = _FakeMultiPage(self)

        @contextmanager
        def fake_open_profile(_profile_dir, **_kw):
            yield object(), self._page

        monkeypatch.setattr(browsermod, "open_profile", fake_open_profile)
        monkeypatch.setattr(postmod, "public_check", lambda *_a, **_k: True)
        monkeypatch.setattr(postmod, "public_check_detail", lambda *_a, **_k: (True, "ok"))
        monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)

    def set_url(
        self,
        url: str,
        *,
        text: str = "Submitted",
        button: bool = True,
        brief_text: str = "",
        on_fill: Callable[[], None] | None = None,
    ) -> None:
        self.configs[url] = PageConfig(
            text=text,
            button=button,
            brief_text=brief_text,
            on_fill=on_fill,
        )

    def clicks_for(self, url: str) -> list[dict[str, Any]]:
        return [c for c in self.clicks if c["url"] == url]

    def disabled_clicks_for(self, url: str) -> list[dict[str, Any]]:
        return [c for c in self.clicks if c["url"] == url and c["disabled"]]

    def confirm_clicks_for(self, url: str) -> list[dict[str, Any]]:
        return [c for c in self.clicks if c["url"] == url and c["confirm"]]


class _FakeLocator:
    def __init__(self, page: "_FakeMultiPage", selector: str, *, kind: str = "generic") -> None:
        self._page = page
        self._sel = selector
        self._kind = kind

    @property
    def first(self) -> "_FakeLocator":
        return self

    @property
    def last(self) -> "_FakeLocator":
        return self

    def nth(self, _index: int) -> "_FakeLocator":
        return self

    def filter(self, **_kw) -> "_FakeLocator":
        return self

    def or_(self, _other: "_FakeLocator") -> "_FakeLocator":
        return self

    def and_(self, _other: "_FakeLocator") -> "_FakeLocator":
        return self

    def locator(self, sel: str, **_kw) -> "_FakeLocator":
        return _FakeLocator(self._page, f"{self._sel} >> {sel}", kind=_classify_sel(sel))

    def get_by_role(self, role: str, name: Any = None, **_kw) -> "_FakeLocator":
        desc = f"role={role} name={name!r}"
        return _FakeLocator(self._page, f"{self._sel} >> {desc}", kind=_classify_role(role, name))

    def get_by_text(self, text: Any, **_kw) -> "_FakeLocator":
        return _FakeLocator(self._page, f"{self._sel} >> text={text!r}", kind="text")

    def get_by_label(self, text: Any, **_kw) -> "_FakeLocator":
        return _FakeLocator(self._page, f"{self._sel} >> label={text!r}", kind=_classify_sel(str(text)))

    def get_by_placeholder(self, text: Any, **_kw) -> "_FakeLocator":
        return _FakeLocator(self._page, f"{self._sel} >> placeholder={text!r}", kind="input")

    def _is_blocked_probe(self) -> bool:
        low = self._sel.lower()
        return any(
            w in low
            for w in ("captcha", "login", "log in", "sign in", "password", "challenge", "checkpoint", "verify", "draft")
        )

    def _is_submit_btn(self) -> bool:
        return self._kind in ("button", "confirm")

    def _is_form_control(self) -> bool:
        return self._kind in ("input", "checkbox", "dialog")

    def count(self) -> int:
        if self._is_blocked_probe():
            return 0
        if self._page._submitted and self._is_form_control():
            return 0
        if self._kind == "checkbox":
            return 1
        if self._kind in ("input", "dialog"):
            return 1 if self._page._form_opened else 0
        if self._kind == "status":
            if self._page._accepting:
                return 1 if self._page._submitted else 0
            return 1 if self._page._cfg.text else 0
        if self._kind == "text":
            return 1 if self._page.visible_text() else 0
        return 1

    def is_visible(self, **_kw) -> bool:
        return self.count() > 0

    def is_disabled(self, **_kw) -> bool:
        if self._is_submit_btn():
            return not self._page._cfg.button
        return False

    def is_enabled(self, **_kw) -> bool:
        return not self.is_disabled()

    def is_checked(self, **_kw) -> bool:
        return self._page._ticked

    def get_attribute(self, name: str, **_kw) -> str | None:
        low = name.lower()
        if low == "aria-checked":
            return "true" if self._page._ticked else "false"
        if low == "checked":
            return "" if self._page._ticked else None
        if low == "disabled":
            return None if not self.is_disabled() else ""
        if low == "aria-disabled":
            return "true" if self.is_disabled() else "false"
        if low == "href":
            return ""
        return None

    def bounding_box(self, **_kw) -> dict[str, float]:
        return {"x": 100.0, "y": 100.0, "width": 120.0, "height": 40.0}

    def input_value(self, **_kw) -> str:
        return self._page._typed

    def inner_text(self, **_kw) -> str:
        if self._is_submit_btn():
            return "Submit"
        return self._page.visible_text()

    def text_content(self, **_kw) -> str:
        return self.inner_text()

    def all_inner_texts(self) -> list[str]:
        t = self.inner_text()
        return [t] if t else []

    def all_text_contents(self) -> list[str]:
        return self.all_inner_texts()

    def wait_for(self, **_kw) -> None:
        return None

    def scroll_into_view_if_needed(self, **_kw) -> None:
        return None

    def fill(self, value: str, **_kw) -> None:
        self._page._typed = str(value)
        if self._page._cfg.on_fill is not None:
            cb = self._page._cfg.on_fill
            self._page._cfg.on_fill = None
            cb()

    def type(self, text: str, **_kw) -> None:
        self._page._typed += str(text)

    def clear(self, **_kw) -> None:
        self._page._typed = ""

    def check(self, **_kw) -> None:
        self._page._ticked = True

    def set_checked(self, checked: bool, **_kw) -> None:
        self._page._ticked = bool(checked)

    def click(self, **_kw) -> None:
        if self._kind == "checkbox":
            self._page._ticked = True
            return
        disabled = self.is_disabled()
        is_confirm = bool(self._page._typed) and self._is_submit_btn()
        self._page.owner.clicks.append(
            {
                "url": self._page.url,
                "selector": self._sel,
                "disabled": disabled,
                "confirm": is_confirm,
            }
        )
        if not self._page._form_opened and self._is_submit_btn() and not disabled:
            self._page._form_opened = True
        elif is_confirm and not disabled and self._page._accepting:
            self._page._submitted = True

    def press(self, _key: str, **_kw) -> None:
        self.click()

    def dispatch_event(self, _ev: str, **_kw) -> None:
        if self._kind == "checkbox":
            self._page._ticked = True

    def evaluate(self, script: str, arg: Any = None) -> Any:
        s = str(script)
        if "data-autoclip-form" in s and "setAttribute" in s:
            return True
        if "connect=1" in s:
            return False
        if "required sound" in s.lower():
            return ""
        if "aria-invalid" in s and 'role="alert"' in s:
            return [False, ""]
        if "data-autoclip-popup-btn" in s:
            return {"found": False}
        if "getClientRects" in s and "out.join" in s:
            return self._page.visible_text()
        if 'li, [role="listitem"]' in s:
            return []
        return self._page.visible_text()


def _classify_sel(sel: str) -> str:
    low = sel.lower()
    if "checkbox" in low:
        return "checkbox"
    if any(w in low for w in ("input", "url", "link", "paste")):
        return "input"
    if any(w in low for w in ("dialog", "modal", "form", "data-autoclip-form")):
        return "dialog"
    if any(w in low for w in ("status", "alert", "aria-live")):
        return "status"
    if any(w in low for w in ("button", "submit")):
        return "button"
    return "generic"


def _classify_role(role: str, _name: Any) -> str:
    r = role.lower()
    if r == "checkbox":
        return "checkbox"
    if r in ("textbox", "searchbox"):
        return "input"
    if r == "dialog":
        return "dialog"
    if r in ("status", "alert"):
        return "status"
    if r == "button":
        return "button"
    if r == "heading":
        return "heading"
    return "generic"


class _FakeMouse:
    def move(self, *_a, **_k) -> None:
        return None

    def down(self, *_a, **_k) -> None:
        return None

    def up(self, *_a, **_k) -> None:
        return None

    def click(self, *_a, **_k) -> None:
        return None

    def wheel(self, *_a, **_k) -> None:
        return None


class _FakeKeyboard:
    def __init__(self, page: "_FakeMultiPage") -> None:
        self._page = page

    def _fire_on_fill(self) -> None:
        if self._page._cfg.on_fill is not None:
            cb = self._page._cfg.on_fill
            self._page._cfg.on_fill = None
            cb()

    def type(self, text: str, **_kw) -> None:
        self._page._typed += str(text)
        self._fire_on_fill()

    def insert_text(self, text: str) -> None:
        self._page._typed += str(text)
        self._fire_on_fill()

    def press(self, _key: str, **_kw) -> None:
        return None


class _FakeResp:
    status = 200


class _FakeMultiPage:
    def __init__(self, owner: MultiCampaignBrowser) -> None:
        self.owner = owner
        self.url = ""
        self._cfg = PageConfig()
        self._accepting = True
        self._form_opened = False
        self._typed = ""
        self._ticked = False
        self._submitted = False
        self.mouse = _FakeMouse()
        self.keyboard = _FakeKeyboard(self)

    def on(self, *_a, **_k) -> None:
        return None

    def once(self, *_a, **_k) -> None:
        return None

    def remove_listener(self, *_a, **_k) -> None:
        return None

    def goto(self, url: str, **_kw) -> _FakeResp:
        self.url = str(url)
        self.owner.current_url = self.url
        self.owner.visited_urls.append(self.url)
        self._cfg = self.owner.configs.get(self.url, PageConfig())
        self._accepting = bool(conftest_mod._ACCEPT_RE.search(self._cfg.text))
        self._form_opened = False
        self._typed = ""
        self._ticked = False
        self._submitted = False
        return _FakeResp()

    def visible_text(self) -> str:
        parts: list[str] = []
        if self._cfg.brief_text:
            parts.append(self._cfg.brief_text)
        if self._accepting:
            if self._submitted:
                parts.append(self._cfg.text)
        else:
            if self._cfg.text:
                parts.append(self._cfg.text)
        return "\n".join(parts)

    def locator(self, sel: str, **_kw) -> _FakeLocator:
        return _FakeLocator(self, sel, kind=_classify_sel(sel))

    def get_by_role(self, role: str, name: Any = None, **_kw) -> _FakeLocator:
        return _FakeLocator(self, f"role={role} name={name!r}", kind=_classify_role(role, name))

    def get_by_text(self, text: Any, **_kw) -> _FakeLocator:
        return _FakeLocator(self, f"text={text!r}", kind="text")

    def get_by_label(self, text: Any, **_kw) -> _FakeLocator:
        return _FakeLocator(self, f"label={text!r}", kind=_classify_sel(str(text)))

    def get_by_placeholder(self, text: Any, **_kw) -> _FakeLocator:
        return _FakeLocator(self, f"placeholder={text!r}", kind="input")

    def inner_text(self, _sel: str = "body", **_kw) -> str:
        return self.visible_text()

    def text_content(self, _sel: str = "body", **_kw) -> str:
        return self.visible_text()

    def content(self) -> str:
        return f"<html><body>{self.visible_text()}</body></html>"

    def title(self) -> str:
        return "Campaign"

    def wait_for_load_state(self, *_a, **_k) -> None:
        return None

    def wait_for_timeout(self, *_a, **_k) -> None:
        return None

    def screenshot(self, path: str | Path | None = None, **_kw) -> bytes:
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")
        return b"\x89PNG\r\n\x1a\n"

    def evaluate(self, script: str, arg: Any = None) -> Any:
        return _FakeLocator(self, "page").evaluate(script, arg)


def _install_fake_clipster(monkeypatch, calls: list[dict[str, Any]]) -> None:
    def fake_submit_clipster(conn, cfg, *, post, campaign, client=None):
        pid = int(post["id"]) if hasattr(post, "__getitem__") else int(getattr(post, "id", post))
        calls.append({"post_id": pid, "campaign_id": campaign.id})
        return db.insert_submission(
            conn,
            post_id=pid,
            campaign_id=campaign.id,
            status="submitted",
            marketplace_ref=f"clipster-ref-{pid}",
        )

    monkeypatch.setattr(clipstermod, "submit_clipster", fake_submit_clipster)
    monkeypatch.setattr(submitmod, "submit_clipster", fake_submit_clipster)


def _sub_row(conn, post_id: int) -> dict[str, Any] | None:
    r = conn.execute(
        "SELECT id, post_id, campaign_id, status, marketplace_ref FROM submissions WHERE post_id=?",
        (post_id,),
    ).fetchone()
    return dict(r) if r else None


def _all_post_urls(conn) -> dict[int, tuple[str, str]]:
    return {
        int(r["id"]): (str(r["status"]), str(r["post_url"]))
        for r in conn.execute("SELECT id, status, post_url FROM posts").fetchall()
    }


def _failure_counts(conn) -> dict[str, Any]:
    kv = conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE 'consec_fail:%' OR key LIKE 'fail:%' ORDER BY key"
    ).fetchall()
    sigs = conn.execute("SELECT sig FROM fix_signatures").fetchall()
    return {"kv": [tuple(r) for r in kv], "fix_signatures": [tuple(r) for r in sigs]}



_OPEN_CLIENTS: list[RecordingPoliteClient] = []


def _new_client(port: int) -> RecordingPoliteClient:
    c = RecordingPoliteClient(server_port=port)
    _OPEN_CLIENTS.append(c)
    return c


@pytest.fixture(autouse=True)
def _close_clients():
    yield
    while _OPEN_CLIENTS:
        try:
            _OPEN_CLIENTS.pop().close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def shared_server():
    """Reuse one local loopback HTTP server across tests in this module for speed."""
    srv = CampaignPageServer(FakeClock(NOW)).start()
    try:
        yield srv
    finally:
        if srv._httpd is not None:
            srv._httpd.server_close()
            srv._httpd = None


def _reset_server(server: CampaignPageServer, clock: FakeClock) -> None:
    server.clock = clock
    with server._lock:
        server._routes.clear()
        server.hits.clear()


def _seed_standard_campaigns(env, browser: MultiCampaignBrowser) -> dict[str, Any]:
    camps = {
        "open_a": make_campaign(
            id=CID_A,
            source="contentrewards",
            url=f"https://www.contentrewards.example/c/{CID_A}",
            title="CR Open Alpha",
            platforms=["instagram", "youtube", "tiktok"],
            ends_at=FAR_END,
        ),
        "closed_b": make_campaign(
            id=CID_B,
            source="contentrewards",
            url=f"https://www.contentrewards.example/c/{CID_B}",
            title="CR Closed Beta",
            platforms=["instagram", "youtube", "tiktok"],
            ends_at=FAR_END,
        ),
        "closed_c": make_campaign(
            id=CID_C,
            source="contentrewards",
            url=f"https://www.contentrewards.example/c/{CID_C}",
            title="CR Closed Gamma",
            platforms=["instagram", "youtube", "tiktok"],
            ends_at=FAR_END,
        ),
        "open_d": make_campaign(
            id=CID_D,
            source="contentrewards",
            url=f"https://www.contentrewards.example/c/{CID_D}",
            title="CR Open Delta",
            platforms=["instagram", "youtube", "tiktok"],
            ends_at=FAR_END,
        ),
        "clipster": make_campaign(
            id=CID_CLIPSTER,
            source="clipster",
            url=f"https://www.clipster.com/campaign/{CID_CLIPSTER}",
            title="Clipster No Deadline",
            platforms=["instagram", "youtube", "tiktok"],
            ends_at=FAR_END,
        ),
    }
    for camp in camps.values():
        pick_campaign(env, camp, status="joined")

    browser.set_url(camps["open_a"].url, text="Submitted", button=True)
    browser.set_url(camps["open_d"].url, text="Submitted", button=True)
    browser.set_url(camps["closed_b"].url, text="Currently not accepting submissions", button=False)
    browser.set_url(camps["closed_c"].url, text="Not accepting clips", button=False)
    return camps


@pytest.mark.parametrize(
    "due_kind",
    [
        "fresh_open",
        "due_closed",
        "near_deadline_closed",
        "window_ends_this_minute_open",
        "no_deadline_clipster",
    ],
)
@pytest.mark.parametrize("placement", ["first", "middle", "last"])
def test_submit_stage_one_pass_mixed_posts_every_placement(
    make_env, monkeypatch, due_kind, placement
):
    """In ONE single submit_stage pass with non-due background posts (waiting for recheck,
    already submitted, already unknown, already expired, inactive account), every post's
    outcome depends solely on its own state regardless of first, middle, or last placement."""
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW, inactive_ids={"ig3"}))
    browser = MultiCampaignBrowser(monkeypatch)
    clipster_calls: list[dict[str, Any]] = []
    _install_fake_clipster(monkeypatch, clipster_calls)
    camps = _seed_standard_campaigns(env, browser)

    due_specs = {
        "fresh_open": ("ig1", "instagram", CID_A, NOW - timedelta(minutes=5), None, None),
        "due_closed": (
            "tt1",
            "tiktok",
            CID_B,
            NOW - timedelta(minutes=12),
            None,
            (NOW - timedelta(minutes=4), "Currently not accepting submissions"),
        ),
        "near_deadline_closed": (
            "ig2",
            "instagram",
            CID_C,
            NOW - timedelta(minutes=27, seconds=30),
            None,
            None,
        ),
        "window_ends_this_minute_open": (
            "yt3",
            "youtube",
            CID_D,
            NOW - timedelta(minutes=29, seconds=30),
            None,
            None,
        ),
        "no_deadline_clipster": (
            "ig1",
            "instagram",
            CID_CLIPSTER,
            NOW - timedelta(minutes=120),
            None,
            None,
        ),
    }

    background = [
        (
            "waiting_not_due",
            "yt1",
            "youtube",
            CID_A,
            NOW - timedelta(minutes=10),
            None,
            (NOW - timedelta(minutes=1), "Currently not accepting submissions"),
        ),
        ("already_submitted", "yt2", "youtube", CID_A, NOW - timedelta(minutes=8), "submitted", None),
        ("already_unknown", "tt2", "tiktok", CID_A, NOW - timedelta(minutes=9), "unknown", None),
        ("already_expired", "ig2", "instagram", CID_B, NOW - timedelta(minutes=45), "expired", None),
        ("inactive_account_open", "ig3", "instagram", CID_D, NOW - timedelta(minutes=6), None, None),
    ]

    due_entry = (due_kind, *due_specs[due_kind])
    seq = list(background)
    if placement == "first":
        seq.insert(0, due_entry)
    elif placement == "middle":
        seq.insert(len(seq) // 2, due_entry)
    else:
        seq.append(due_entry)

    pids: dict[str, int] = {}
    for idx, (name, acct, plat, cid, pat, sub_status, hold_info) in enumerate(seq):
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=pat,
            token=f"ONE{idx}{name[:5].upper()}",
            sub_status=sub_status,
        )
        pids[name] = pid
        if hold_info is not None:
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, hold_info[1], hold_info[0])

    urls_before = _all_post_urls(env.conn)
    loop.submit_stage(env.conn, env.cfg, now=clock.now())
    urls_after = _all_post_urls(env.conn)

    # LI5: public posts are never deleted or altered.
    assert urls_after == urls_before
    # LI4: zero failures / self-heal triggered.
    assert _failure_counts(env.conn) == {"kv": [], "fix_signatures": []}
    # LI3: never click a disabled button.
    assert browser.disabled_clicks_for(camps["closed_b"].url) == []
    assert browser.disabled_clicks_for(camps["closed_c"].url) == []

    # Background posts must have identical independent outcomes in every placement.
    assert _sub_row(env.conn, pids["waiting_not_due"]) is None
    assert windowmod.intake_hold(env.conn, pids["waiting_not_due"])[0] == NOW + timedelta(minutes=2)

    assert _sub_row(env.conn, pids["already_submitted"])["marketplace_ref"] == "mk-existing"
    assert _sub_row(env.conn, pids["already_unknown"])["marketplace_ref"] == "mk-existing"
    assert _sub_row(env.conn, pids["already_expired"])["marketplace_ref"] == "mk-existing"
    assert _sub_row(env.conn, pids["inactive_account_open"]) is None

    # Active due post outcome depends strictly on its own state.
    due_pid = pids[due_kind]
    if due_kind in ("fresh_open", "window_ends_this_minute_open"):
        assert _sub_row(env.conn, due_pid)["status"] == "submitted"
        assert windowmod.intake_hold(env.conn, due_pid) is None
    elif due_kind == "no_deadline_clipster":
        assert _sub_row(env.conn, due_pid)["status"] == "submitted"
        assert any(c["post_id"] == due_pid for c in clipster_calls)
    elif due_kind == "due_closed":
        assert _sub_row(env.conn, due_pid) is None
        assert windowmod.intake_hold(env.conn, due_pid)[0] == NOW + timedelta(minutes=3)
    elif due_kind == "near_deadline_closed":
        assert _sub_row(env.conn, due_pid) is None
        expected_cap = NOW - timedelta(minutes=27, seconds=30) + timedelta(minutes=29)
        assert windowmod.intake_hold(env.conn, due_pid)[0] == expected_cap


@pytest.mark.parametrize("stale_position", ["first", "middle", "last"])
def test_submit_stage_one_pass_expires_stale_post_regardless_of_order(
    make_env, monkeypatch, stale_position
):
    """LI5 + order independence: in a single submit_stage pass containing an open due post
    and an already-expired Content Rewards post with an outstanding intake wait, the expired
    post must receive its expired row and owner notice in that pass whether it sits first,
    middle, or last."""
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW))
    browser = MultiCampaignBrowser(monkeypatch)
    _seed_standard_campaigns(env, browser)

    others = [
        ("fresh_open", "ig1", "instagram", CID_A, NOW - timedelta(minutes=5), None, None),
        (
            "waiting_not_due",
            "yt1",
            "youtube",
            CID_A,
            NOW - timedelta(minutes=10),
            None,
            (NOW - timedelta(minutes=1), "Currently not accepting submissions"),
        ),
    ]
    stale = (
        "expired_now",
        "tt3",
        "tiktok",
        CID_B,
        NOW - timedelta(minutes=30, seconds=1),
        None,
        (NOW - timedelta(minutes=4), "Submissions closed"),
    )
    seq = list(others)
    if stale_position == "first":
        seq.insert(0, stale)
    elif stale_position == "middle":
        seq.insert(1, stale)
    else:
        seq.append(stale)

    pids: dict[str, int] = {}
    for idx, (name, acct, plat, cid, pat, st, hold_info) in enumerate(seq):
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=pat,
            token=f"STALE{idx}{name[:4].upper()}",
            sub_status=st,
        )
        pids[name] = pid
        if hold_info is not None:
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, hold_info[1], hold_info[0])

    urls = _all_post_urls(env.conn)
    loop.submit_stage(env.conn, env.cfg, now=clock.now())

    assert _sub_row(env.conn, pids["fresh_open"])["status"] == "submitted"
    exp_row = _sub_row(env.conn, pids["expired_now"])
    assert exp_row is not None and exp_row["status"] == "expired"
    assert "submissions closed" in (exp_row["marketplace_ref"] or "").lower()
    assert "30" in (exp_row["marketplace_ref"] or "").lower()
    assert f"Post {pids['expired_now']} " in needs_you_text(env.cfg)


def test_submit_stage_many_due_posts_all_rotations_converge_identically(make_env, monkeypatch):
    """When several due posts (open, closed, near-deadline, clipster, expired, waiting,
    already-submitted, inactive) coexist across 9 accounts and 5 campaigns, draining submit_stage
    passes produces the exact same per-post state across every insertion rotation."""
    base_names = [
        "fresh_open",
        "waiting_not_due",
        "due_closed",
        "near_deadline_closed",
        "already_submitted",
        "already_unknown",
        "window_expired_this_minute",
        "no_deadline_clipster",
        "inactive_account_open",
    ]
    orders = [
        list(base_names),
        list(reversed(base_names)),
        base_names[3:] + base_names[:3],
        base_names[6:] + base_names[:6],
    ]

    snapshots: list[dict[str, tuple[str | None, str | None, bool]]] = []
    for idx, order in enumerate(orders):
        clock = FakeClock(NOW).install(monkeypatch)
        env = make_env(accounts=nine_accounts(NOW, inactive_ids={"ig3"}), home_name=f"rot-{idx}")
        browser = MultiCampaignBrowser(monkeypatch)
        clipster_calls: list[dict[str, Any]] = []
        _install_fake_clipster(monkeypatch, clipster_calls)
        _seed_standard_campaigns(env, browser)

        specs = {
            "fresh_open": ("ig1", "instagram", CID_A, NOW - timedelta(minutes=4), None, None),
            "waiting_not_due": (
                "yt1",
                "youtube",
                CID_A,
                NOW - timedelta(minutes=10),
                None,
                (NOW - timedelta(minutes=1), "Currently not accepting submissions"),
            ),
            "due_closed": (
                "tt1",
                "tiktok",
                CID_B,
                NOW - timedelta(minutes=12),
                None,
                (NOW - timedelta(minutes=4), "Currently not accepting submissions"),
            ),
            "near_deadline_closed": (
                "ig2",
                "instagram",
                CID_C,
                NOW - timedelta(minutes=27, seconds=30),
                None,
                None,
            ),
            "already_submitted": ("yt2", "youtube", CID_A, NOW - timedelta(minutes=8), "submitted", None),
            "already_unknown": ("tt2", "tiktok", CID_A, NOW - timedelta(minutes=9), "unknown", None),
            "window_expired_this_minute": (
                "tt3",
                "tiktok",
                CID_B,
                NOW - timedelta(minutes=30, seconds=1),
                None,
                (NOW - timedelta(minutes=4), "Submissions closed"),
            ),
            "no_deadline_clipster": ("ig1", "instagram", CID_CLIPSTER, NOW - timedelta(minutes=120), None, None),
            "inactive_account_open": ("ig3", "instagram", CID_D, NOW - timedelta(minutes=6), None, None),
        }

        pids: dict[str, int] = {}
        for i, name in enumerate(order):
            acct, plat, cid, pat, st, hold_info = specs[name]
            pid = _insert_published_post(
                env,
                account_id=acct,
                platform=plat,
                campaign_id=cid,
                posted_at=pat,
                token=f"ROT{idx}_{i}_{name[:4].upper()}",
                sub_status=st,
            )
            pids[name] = pid
            if hold_info is not None:
                row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
                windowmod.note_intake_hold(env.conn, row, hold_info[1], hold_info[0])

        for _ in range(len(order)):
            out = loop.submit_stage(env.conn, env.cfg, now=clock.now())
            if not out:
                break
            env.conn.execute("DELETE FROM kv WHERE key='last:submit'")
            env.conn.commit()

        assert _failure_counts(env.conn) == {"kv": [], "fix_signatures": []}
        notices = needs_you_text(env.cfg)
        urls = _all_post_urls(env.conn)
        snap: dict[str, tuple[str | None, str | None, bool]] = {}
        for name in base_names:
            pid = pids[name]
            sub = _sub_row(env.conn, pid)
            hold = windowmod.intake_hold(env.conn, pid)
            snap[name] = (
                sub["status"] if sub else None,
                hold[0].isoformat() if hold else None,
                f"Post {pid} " in notices,
            )
        snapshots.append(snap)
        env.conn.close()

    for idx, snap in enumerate(snapshots[1:], start=1):
        assert snap == snapshots[0], f"Rotation #{idx} diverged:\nexpected={snapshots[0]}\ngot={snap}"


@pytest.mark.parametrize(
    "order",
    [
        ["fresh", "waiting", "near_deadline", "expired", "already_submitted"],
        ["already_submitted", "expired", "near_deadline", "waiting", "fresh"],
        ["waiting", "near_deadline", "fresh", "already_submitted", "expired"],
        ["expired", "fresh", "already_submitted", "waiting", "near_deadline"],
    ],
)
def test_submit_stage_same_campaign_many_posts_isolated(make_env, monkeypatch, order):
    """Multiple posts on the SAME Content Rewards campaign keep independent holds and recoveries."""
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW))
    browser = MultiCampaignBrowser(monkeypatch)

    camp = make_campaign(
        id=CID_A,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_A}",
        title="Shared Campaign",
        platforms=["instagram", "youtube", "tiktok"],
        ends_at=FAR_END,
    )
    pick_campaign(env, camp, status="joined")
    browser.set_url(camp.url, text="No longer accepting submissions", button=False)

    specs = {
        "fresh": ("ig1", "instagram", NOW - timedelta(minutes=5), None, None),
        "waiting": (
            "yt1",
            "youtube",
            NOW - timedelta(minutes=10),
            None,
            (NOW - timedelta(minutes=1), "No longer accepting submissions"),
        ),
        "near_deadline": ("tt1", "tiktok", NOW - timedelta(minutes=27, seconds=30), None, None),
        "expired": (
            "ig2",
            "instagram",
            NOW - timedelta(minutes=30, seconds=5),
            None,
            (NOW - timedelta(minutes=4), "Submissions closed"),
        ),
        "already_submitted": ("yt2", "youtube", NOW - timedelta(minutes=7), "submitted", None),
    }

    pids: dict[str, int] = {}
    for idx, name in enumerate(order):
        acct, plat, posted_at, sub_status, hold_info = specs[name]
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=CID_A,
            posted_at=posted_at,
            token=f"SAME{idx}{name[:4].upper()}",
            sub_status=sub_status,
        )
        pids[name] = pid
        if hold_info is not None:
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, hold_info[1], hold_info[0])

    # Phase 1: campaign is closed. Closed checks do NOT set last:submit.
    for _ in range(4):
        if not loop.submit_stage(env.conn, env.cfg, now=clock.now()):
            break

    assert _sub_row(env.conn, pids["fresh"]) is None
    assert windowmod.intake_hold(env.conn, pids["fresh"])[0] == NOW + timedelta(minutes=3)

    assert _sub_row(env.conn, pids["waiting"]) is None
    assert windowmod.intake_hold(env.conn, pids["waiting"])[0] == NOW + timedelta(minutes=2)

    assert _sub_row(env.conn, pids["near_deadline"]) is None
    assert windowmod.intake_hold(env.conn, pids["near_deadline"])[0] == (
        NOW - timedelta(minutes=27, seconds=30) + timedelta(minutes=29)
    )

    exp_sub = _sub_row(env.conn, pids["expired"])
    assert exp_sub is not None and exp_sub["status"] == "expired"
    assert _sub_row(env.conn, pids["already_submitted"])["marketplace_ref"] == "mk-existing"

    # Phase 2: +2 minutes, campaign reopens. Only waiting (+2m) and near_deadline (+1m30s) are due.
    clock.advance(timedelta(minutes=2))
    browser.set_url(camp.url, text="Submitted", button=True)
    notices_before_p2 = needs_you_text(env.cfg)
    for _ in range(3):
        out = loop.submit_stage(env.conn, env.cfg, now=clock.now())
        if not out:
            break
        env.conn.execute("DELETE FROM kv WHERE key='last:submit'")
        env.conn.commit()

    assert _sub_row(env.conn, pids["waiting"])["status"] == "submitted"
    assert windowmod.intake_hold(env.conn, pids["waiting"]) is None

    assert _sub_row(env.conn, pids["near_deadline"])["status"] == "submitted"
    assert windowmod.intake_hold(env.conn, pids["near_deadline"]) is None

    assert _sub_row(env.conn, pids["fresh"]) is None
    assert windowmod.intake_hold(env.conn, pids["fresh"])[0] == NOW + timedelta(minutes=3)

    assert _sub_row(env.conn, pids["expired"])["id"] == exp_sub["id"]
    assert needs_you_text(env.cfg) == notices_before_p2

    # Phase 3: +1 more minute (+3m total). fresh is now due and submits cleanly.
    clock.advance(timedelta(minutes=1))
    loop.submit_stage(env.conn, env.cfg, now=clock.now())
    assert _sub_row(env.conn, pids["fresh"])["status"] == "submitted"
    assert windowmod.intake_hold(env.conn, pids["fresh"]) is None
    assert _failure_counts(env.conn) == {"kv": [], "fix_signatures": []}


@pytest.mark.parametrize("position", ["first", "middle", "last"])
@pytest.mark.parametrize("target_account", ["ig1", "yt1", "tt1"])
def test_post_stage_li4_wait_blocks_first_middle_or_last(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, position, target_account
):
    """LI4: posting pass does not begin another upload when ONE active post has an intake wait
    inside its deadline, whether that post is first, middle, or last, across all 3 platforms."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Open Campaign A", 9.0)
    world.campaign(CID_B, "Waiting Campaign B", 8.0)
    world.campaign(CID_CLIPSTER, "Clipster Open", 7.0, source="clipster", url="https://www.clipster.com/c/1")
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)

    plat_for = {"ig1": "instagram", "yt1": "youtube", "tt1": "tiktok"}[target_account]
    clip_id = world.clip(CID_A, "ready-a", score=90.0, platform=plat_for)

    others = [
        ("unheld_fresh", "tt3", "tiktok", CID_A, NOW - timedelta(minutes=22), None),
        ("submitted", "ig3", "instagram", CID_A, NOW - timedelta(minutes=180), "submitted"),
        ("expired", "yt2", "youtube", CID_A, NOW - timedelta(minutes=190), "expired"),
        ("clipster", "tt2", "tiktok", CID_CLIPSTER, NOW - timedelta(minutes=200), None),
        ("unknown", "yt3", "youtube", CID_A, NOW - timedelta(minutes=210), "unknown"),
    ]
    # Single waiting post belongs to ig2 (outside machine-wide gap, inside 30m deadline),
    # so ig1, yt1, and tt1 have no per-account gap and isolate the LI4 intake wait cleanly.
    waiting_spec = ("waiting", "ig2", "instagram", CID_B, NOW - timedelta(minutes=20), None)

    if position == "first":
        seq = [waiting_spec] + others
    elif position == "middle":
        seq = others[:2] + [waiting_spec] + others[2:]
    else:
        seq = others + [waiting_spec]

    waiting_pid = -1
    for idx, (tag, acct, plat, cid, posted_at, sub_status) in enumerate(seq):
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=posted_at,
            token=f"WAIT{idx}{tag[:4].upper()}",
            sub_status=sub_status,
        )
        if tag == "waiting":
            waiting_pid = pid
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, "Not accepting submissions", NOW - timedelta(minutes=1))

    # With the single waiting post inside its 30m deadline, post_stage MUST skip for intake wait.
    res = world.post_stage(target_account)
    assert res["action"] == "skip"
    assert "intake" in str(res.get("reason", "")).lower()
    assert world.upload_entries == []
    assert world.publish_clicks == []
    assert world.clip_status(clip_id) == "ready"
    assert world.failure_snapshot()["fix_signatures"] == []

    # Once the wait clears (submitted), posting resumes immediately without sticking.
    windowmod.clear_intake_hold(env.conn, waiting_pid)
    env.seed.submission(waiting_pid, CID_B, status="submitted", ref="mk-ok")
    res2 = world.post_stage(target_account)
    assert res2.get("status") == "published", f"expected publish after clearing wait, got {res2}"
    assert len(world.publish_clicks) == 1
    assert world.posted_campaigns()[-1] == CID_A


@pytest.mark.parametrize("position", ["first", "middle", "last"])
def test_post_stage_li4_wait_window_ends_this_minute(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, position
):
    """LI4 waiting gate holds at p + 29m59s and p + 30m00s, and releases at p + 30m01s."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Open A", 9.0)
    world.campaign(CID_B, "Wait B", 8.0)
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)
    clip_id = world.clip(CID_A, "clip-a", score=90.0, platform="youtube")

    posted_at = NOW - timedelta(minutes=29, seconds=59)
    others = [
        ("ig2", "instagram", CID_A, NOW - timedelta(minutes=180), "expired"),
        ("tt2", "tiktok", CID_A, NOW - timedelta(minutes=170), "submitted"),
    ]
    entries = list(others)
    if position == "first":
        entries.insert(0, ("ig1", "instagram", CID_B, posted_at, None))
    elif position == "middle":
        entries.insert(1, ("ig1", "instagram", CID_B, posted_at, None))
    else:
        entries.append(("ig1", "instagram", CID_B, posted_at, None))

    for idx, (acct, plat, cid, pat, st) in enumerate(entries):
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=pat,
            token=f"BND{idx}",
            sub_status=st,
        )
        if st is None:
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, "Submissions closed", NOW - timedelta(minutes=1))

    # At p + 29m59s: inside deadline -> blocked by intake wait.
    r1 = world.post_stage("yt1")
    assert r1["action"] == "skip" and "intake" in str(r1.get("reason", "")).lower()
    assert world.upload_entries == []
    assert world.clip_status(clip_id) == "ready"

    # At exact p + 30m00s: still inside deadline (now <= p + 30m) -> blocked by intake wait.
    clock.advance(timedelta(seconds=1))
    r2 = world.post_stage("yt1")
    assert r2["action"] == "skip" and "intake" in str(r2.get("reason", "")).lower()
    assert world.upload_entries == []
    assert world.clip_status(clip_id) == "ready"

    # At p + 30m01s: past deadline -> posting proceeds cleanly.
    clock.advance(timedelta(seconds=1))
    r3 = world.post_stage("yt1")
    assert r3.get("status") == "published", f"expected publish past deadline, got {r3}"
    assert len(world.publish_clicks) == 1
    assert world.posted_campaigns()[-1] == CID_A


@pytest.mark.parametrize("position", ["first", "middle", "last"])
def test_post_stage_li4_inactive_account_posts_do_not_mask_or_block(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, position
):
    """Inactive accounts cannot publish, their intake waits do not block active accounts,
    and their non-waiting posts never mask an active account's intake wait."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW, inactive_ids={"ig3", "tt3"}))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)
    marketplace_page("Submitted")

    world.campaign(CID_A, "Open A", 9.0)
    world.campaign(CID_B, "Wait B", 8.0)
    shared_server.set_open(CID_A)
    shared_server.set_open(CID_B)
    clip_active = world.clip(CID_A, "active-clip", score=90.0, platform="youtube")
    clip_inactive = world.clip(CID_A, "inactive-clip", score=90.0, platform="instagram")

    # Inactive account itself never publishes.
    world.post_stage("ig3")
    assert world.upload_entries == []
    assert world.clip_status(clip_inactive) == "ready"

    # Inactive account's wait sits alongside active wait and inactive submitted/expired posts.
    inactive_wait_pid = _insert_published_post(
        env,
        account_id="ig3",
        platform="instagram",
        campaign_id=CID_B,
        posted_at=NOW - timedelta(minutes=20),
        token="INWAIT0",
    )
    row_iw = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (inactive_wait_pid,)).fetchone())
    windowmod.note_intake_hold(env.conn, row_iw, "Not accepting posts", NOW - timedelta(minutes=1))

    inactive_posts = [
        ("ig3", "instagram", CID_A, NOW - timedelta(minutes=180), "submitted"),
        ("tt3", "tiktok", CID_A, NOW - timedelta(minutes=190), "expired"),
    ]
    active_wait = ("ig1", "instagram", CID_B, NOW - timedelta(minutes=20), None)
    seq = list(inactive_posts)
    if position == "first":
        seq.insert(0, active_wait)
    elif position == "middle":
        seq.insert(1, active_wait)
    else:
        seq.append(active_wait)

    active_wait_pid = -1
    for idx, (acct, plat, cid, pat, st) in enumerate(seq):
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=pat,
            token=f"INACT{idx}",
            sub_status=st,
        )
        if st is None:
            active_wait_pid = pid
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, "Not accepting posts", NOW - timedelta(minutes=1))

    r_blocked = world.post_stage("yt1")
    assert r_blocked["action"] == "skip" and "intake" in str(r_blocked.get("reason", "")).lower()
    assert world.upload_entries == []
    assert world.clip_status(clip_active) == "ready"

    # Clear ONLY the active wait; inactive account's wait remains, and active yt1 publishes.
    windowmod.clear_intake_hold(env.conn, active_wait_pid)
    env.seed.submission(active_wait_pid, CID_B, status="submitted", ref="mk-done")
    r_ok = world.post_stage("yt1")
    assert r_ok.get("status") == "published", f"expected publish with only inactive wait left, got {r_ok}"
    assert len(world.publish_clicks) == 1


@pytest.mark.parametrize("open_position", ["first", "middle", "last"])
def test_post_stage_many_campaigns_every_order_fallthrough_and_backoff_isolation(
    make_env, tmp_path, monkeypatch, marketplace_page, shared_server, open_position
):
    """LI1 + LI2: across multiple campaigns in one pass (closed, 503, sign-in, wrong-campaign, open),
    every ordering selects the open campaign, leaves held clips ready with zero failures charged
    to held clips, preserves stored readings on unknown, and isolates 15-minute backoff per campaign."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)

    bad_cids = [CID_A, CID_B, CID_C, CID_D]
    if open_position == "first":
        ranked = [CID_E] + bad_cids
    elif open_position == "middle":
        ranked = bad_cids[:2] + [CID_E] + bad_cids[2:]
    else:
        ranked = bad_cids + [CID_E]

    scores = {cid: float(10 - i) for i, cid in enumerate(ranked)}
    for cid in ranked:
        world.campaign(cid, f"Camp {cid[:4]}", scores[cid])

    shared_server.set_closed(CID_A, status_line="Not accepting submissions")
    shared_server.set_http_error(CID_B, code=503)
    shared_server.set_signin(CID_C)
    shared_server.set_wrong_campaign(CID_D, other_cid=CID_OTHER_PAGE)
    shared_server.set_open(CID_E)
    marketplace_page("Submitted")

    for unknown_cid in (CID_B, CID_C, CID_D):
        world.store_reading(unknown_cid, True, age_seconds=120, reason="Prior open reading")

    clips: dict[str, str] = {}
    for cid in ranked:
        clips[cid] = world.clip(cid, f"c-{cid[:4]}", score=scores[cid] * 10.0, platform="instagram")

    # Dry run must perform ZERO Content Rewards HTTP reads (LI1).
    world.post_stage("ig1", dry_run=True)
    assert shared_server.hits == []

    # Real pass: regardless of where open CID_E sits, it must be published in the same pass.
    res = world.post_stage("ig1")
    assert res.get("status") == "published"
    assert len(world.publish_clicks) == 1
    assert world.posted_campaigns() == [CID_E]
    assert world.clip_status(clips[CID_E]) != "ready"
    for bad in bad_cids:
        assert world.clip_status(clips[bad]) == "ready"

    # Zero failures/self-heal, and NO post_attempts charged for any held clip!
    snap = world.failure_snapshot()
    assert snap["fix_signatures"] == []
    assert snap["account_events"] == []
    kv_map = dict(snap["kv"])
    assert kv_map.get("consec_fail:ig1", "0") == "0"
    for bad in bad_cids:
        assert f"post_attempts:{clips[bad]}:ig1" not in kv_map

    # Stored readings on unknown campaigns must remain untouched (LI2).
    for unknown_cid in (CID_B, CID_C, CID_D):
        prior = cs.latest(env.conn, unknown_cid)
        assert prior is not None and prior.accepting is True
        assert prior.reason == "Prior open reading"

    # Per-campaign 15-minute backoff isolation (LI2): CID_B holds without another request at +5m
    # while another campaign CID_F reads freely.
    hits_b_after_p1 = len(shared_server.hits_for(CID_B))
    if hits_b_after_p1 > 0:
        world.campaign(CID_F, "Fresh Open F", 1.0)
        shared_server.set_open(CID_F)
        clock.advance(timedelta(minutes=5))
        camp_b = db.get_campaign(env.conn, CID_B)
        camp_f = db.get_campaign(env.conn, CID_F)
        with cs.use_client(client):
            hold_b = cs.check_posting_intake(env.conn, env.cfg, camp_b, clock.now())
            hold_f = cs.check_posting_intake(env.conn, env.cfg, camp_f, clock.now())
        assert hold_b is not None
        assert len(shared_server.hits_for(CID_B)) == hits_b_after_p1
        assert hold_f is None
        assert len(shared_server.hits_for(CID_F)) == 1


def test_post_stage_clipster_only_performs_no_cr_reads(
    make_env, tmp_path, monkeypatch, shared_server
):
    """LI1: other marketplaces perform no Content Rewards posting read."""
    clock = FakeClock(NOW).install(monkeypatch)
    _reset_server(shared_server, clock)
    client = _new_client(shared_server.port)
    env = make_env(accounts=nine_accounts(NOW))
    world = LiveIntakeWorld(env, tmp_path, shared_server, clock, client, monkeypatch)

    import hashlib
    import json
    from autoclip import clipsterbrief
    from autoclip.scout import clipster as scout_clipster

    c_cl = world.campaign(
        CID_CLIPSTER,
        "Clipster High",
        10.0,
        source="clipster",
        url="https://www.clipster.com/campaign/high",
        score_factors={"clipster_brief": clipsterbrief.snapshot([], complete=True)},
    )
    monkeypatch.setattr(scout_clipster, "reread", lambda c, _now_iso: c)
    world.campaign(CID_A, "CR Lower", 5.0)
    shared_server.set_open(CID_A)
    clip_id = world.clip(CID_CLIPSTER, "cl-high", score=95.0, platform="tiktok")
    mp4 = Path(world.env.rows("SELECT path FROM clips WHERE id=?", (clip_id,))[0][0])
    ev = {
        "clipster_brief_revision": clipsterbrief.revision(c_cl),
        "clip_sha256": hashlib.sha256(mp4.read_bytes()).hexdigest(),
    }
    mp4.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    world.clip(CID_A, "cr-low", score=50.0, platform="tiktok")
    _install_fake_clipster(monkeypatch, [])

    world.post_stage("tt1")
    assert world.posted_campaigns() == [CID_CLIPSTER]
    assert shared_server.hits == []


@pytest.mark.parametrize("reverse_order", [False, True])
def test_submit_stage_li3_and_li5_browser_mixed_campaigns(make_env, monkeypatch, reverse_order):
    """Real submit_stage -> submit.submit -> contentrewards.submit_post across 4 campaigns:
    1) Open campaign whose brief mentions pause/budget/refund -> proceeds and submits (LI3).
    2) Disabled Submit with 'No longer accepting clips' -> campaign_not_accepting, 0 clicks, sets hold (LI3/LI4).
    3) Disabled Submit with NO recognized reason -> 0 clicks on disabled control (LI3).
    4) Open campaign where clock crosses p + 30m while preparing form -> 0 confirm clicks (LI5).
    """
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW))
    browser = MultiCampaignBrowser(monkeypatch)

    c_brief = make_campaign(
        id=CID_A,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_A}",
        title="Open Brief Mentions Pause",
        platforms=["instagram", "youtube", "tiktok"],
        ends_at=FAR_END,
    )
    c_closed = make_campaign(
        id=CID_B,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_B}",
        title="Closed Clips",
        platforms=["instagram", "youtube", "tiktok"],
        ends_at=FAR_END,
    )
    c_disabled_plain = make_campaign(
        id=CID_C,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_C}",
        title="Disabled Plain",
        platforms=["instagram", "youtube", "tiktok"],
        ends_at=FAR_END,
    )
    c_late_form = make_campaign(
        id=CID_D,
        source="contentrewards",
        url=f"https://www.contentrewards.example/c/{CID_D}",
        title="Crosses Deadline In Form",
        platforms=["instagram", "youtube", "tiktok"],
        ends_at=FAR_END,
    )
    for camp in (c_brief, c_closed, c_disabled_plain, c_late_form):
        pick_campaign(env, camp, status="joined")

    browser.set_url(
        c_brief.url,
        text="Submitted",
        button=True,
        brief_text="Note: brands may pause campaigns or issue budget refunds after review.",
    )
    browser.set_url(c_closed.url, text="No longer accepting clips", button=False)
    browser.set_url(c_disabled_plain.url, text="Campaign overview and payout terms", button=False)

    late_posted_at = NOW - timedelta(minutes=29, seconds=50)
    browser.set_url(
        c_late_form.url,
        text="Submitted",
        button=True,
        on_fill=lambda: clock.advance(timedelta(seconds=20)),
    )

    items = [
        ("brief_open", "ig1", "instagram", CID_A, NOW - timedelta(minutes=5)),
        ("closed_clips", "yt1", "youtube", CID_B, NOW - timedelta(minutes=6)),
        ("disabled_plain", "tt1", "tiktok", CID_C, NOW - timedelta(minutes=7)),
        ("late_form", "ig2", "instagram", CID_D, late_posted_at),
    ]
    if reverse_order:
        items.reverse()

    pids: dict[str, int] = {}
    for idx, (tag, acct, plat, cid, pat) in enumerate(items):
        pids[tag] = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=pat,
            token=f"LI3M{idx}",
        )

    for tag, _acct, _plat, _cid, _pat in items:
        loop.submit_stage(env.conn, env.cfg, now=clock.now(), post_id=pids[tag])
        env.conn.execute("DELETE FROM kv WHERE key='last:submit'")
        env.conn.commit()

    # 1) Brief mentions pause/budget/refund on an open enabled page -> proceeds and submits.
    assert _sub_row(env.conn, pids["brief_open"])["status"] == "submitted"

    # 2) Closed campaign -> 0 clicks on disabled control or confirm, no final row, hold set.
    assert browser.clicks_for(c_closed.url) == []
    assert _sub_row(env.conn, pids["closed_clips"]) is None
    assert windowmod.intake_hold(env.conn, pids["closed_clips"]) is not None

    # 3) Disabled without recognized reason -> 0 clicks on disabled control.
    assert browser.disabled_clicks_for(c_disabled_plain.url) == []
    plain_sub = _sub_row(env.conn, pids["disabled_plain"])
    assert plain_sub is None or plain_sub["status"] != "submitted"

    # 4) Clock crossed p + 30m while preparing form -> NO confirm click, NOT submitted (LI5).
    assert browser.confirm_clicks_for(c_late_form.url) == []
    late_sub = _sub_row(env.conn, pids["late_form"])
    assert late_sub is None or late_sub["status"] != "submitted"


@pytest.mark.parametrize("clipster_position", ["first", "last"])
def test_clipster_old_post_submits_and_never_expires_alongside_cr_posts(
    make_env, monkeypatch, clipster_position
):
    """A Clipster post older than 30 minutes has no 30-minute deadline: it is never
    expired and submits cleanly whether ordered before or after Content Rewards posts."""
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env(accounts=nine_accounts(NOW))
    browser = MultiCampaignBrowser(monkeypatch)
    clipster_calls: list[dict[str, Any]] = []
    _install_fake_clipster(monkeypatch, clipster_calls)
    _seed_standard_campaigns(env, browser)

    cr_spec = ("cr_waiting", "ig1", "instagram", CID_B, NOW - timedelta(minutes=10))
    cl_spec = ("clipster_old", "yt1", "youtube", CID_CLIPSTER, NOW - timedelta(minutes=95))
    seq = [cl_spec, cr_spec] if clipster_position == "first" else [cr_spec, cl_spec]

    pids: dict[str, int] = {}
    for idx, (name, acct, plat, cid, pat) in enumerate(seq):
        pid = _insert_published_post(
            env,
            account_id=acct,
            platform=plat,
            campaign_id=cid,
            posted_at=pat,
            token=f"CLOLD{idx}{name[:3].upper()}",
        )
        pids[name] = pid
        if name == "cr_waiting":
            row = dict(env.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())
            windowmod.note_intake_hold(env.conn, row, "Submissions closed", NOW - timedelta(minutes=1))

    loop.submit_stage(env.conn, env.cfg, now=clock.now())
    cl_row = _sub_row(env.conn, pids["clipster_old"])
    assert cl_row is not None and cl_row["status"] == "submitted", (
        f"Old clipster post was expired or skipped ({clipster_position}): {cl_row}"
    )
    assert len(clipster_calls) == 1
    assert _sub_row(env.conn, pids["cr_waiting"]) is None
