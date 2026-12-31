"""YouTube channel guard (post/youtube.py ensure_channel): nothing is uploaded unless Studio is on the account's channel.

A fake Studio page stands in for the browser: `routes` says where each navigation lands. The test stops the upload flow
right after the file was handed over (`FileHandedOver`), so "uploaded" means exactly "set_input_files was called".
"""
from __future__ import annotations

import contextlib

import pytest

from autoclip.post import browser as B
from autoclip.post import youtube as yt

PERSONAL = "UCpersonalabcdef0000-_AA"
CLIPS2 = "UCclipsTwoClipsTwo0-_BB"
PEBBLO = "UCbrandThreeBrand30-_CC"
STUDIO = "https://studio.youtube.com"
OOPS = "Oops, you don't have permission to view this page"


def dash(cid):
    return (f"{STUDIO}/channel/{cid}/videos/upload?d=ud", "Channel content - YouTube Studio", "Channel content")


def oops(cid, body=OOPS, title="Oops"):
    return (f"{STUDIO}/channel/{cid}", title, body)


class FileHandedOver(Exception):
    pass


class FakeLocator:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    def count(self):
        return 0

    def inner_text(self, timeout=None):
        return self.page.body if self.sel == "body" else ""

    def wait_for(self, state=None, timeout=None):
        if "file" in self.sel and self.page.before_upload is not None:
            self.page.show(self.page.before_upload)

    def set_input_files(self, path):
        self.page.uploads.append(path)
        raise FileHandedOver


class FakePage:
    """routes: url -> one landing (always) or a list of landings (one per visit). A landing is (url, title, body)."""

    def __init__(self, routes, before_upload=None, late=None, goto_error=None):
        self.routes = {k: list(v) if isinstance(v, list) else v for k, v in routes.items()}
        self.before_upload, self.late, self.goto_error = before_upload, late, goto_error
        self.url, self.body, self._title = "about:blank", "", ""
        self.gotos, self.uploads, self.waits = [], [], 0

    def show(self, landing):
        self.url, self._title, self.body = landing

    def goto(self, url, **_kw):
        self.gotos.append(url)
        r = self.routes[url]
        self.show(r.pop(0) if isinstance(r, list) else r)
        if self.goto_error and len(self.gotos) > 1:
            raise self.goto_error

    def title(self):
        return self._title

    def locator(self, sel):
        return FakeLocator(self, sel)

    def wait_for_timeout(self, _ms):
        self.waits += 1
        if self.late and self.waits >= self.late[0]:
            self.show(self.late[1])

    def on(self, *_a):
        pass

    remove_listener = on


@pytest.fixture(autouse=True)
def no_human_pauses(monkeypatch):
    monkeypatch.setattr(B, "presence", lambda *a, **k: None)
    monkeypatch.setattr(B, "pause", lambda *a, **k: None)


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "clip.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256)
    return p


def upload(page, video, **kw):
    marks = []
    try:
        yt.upload_short(None, page, video=video, title="t", description="", cover=None, evidence_dir=None,
                        mark_unknown=lambda: marks.append(1), **kw)
    finally:
        assert marks == [], "the publish step was reached"


def assert_uploads(page, video, **kw):
    with pytest.raises(FileHandedOver):
        upload(page, video, **kw)
    assert page.uploads == [str(video.resolve())]


def assert_aborts(page, video, **kw):
    with pytest.raises(yt.WrongYouTubeChannelError) as ei:
        upload(page, video, **kw)
    assert page.uploads == [], "a file was handed to the wrong channel"
    return ei.value


# ---- reading the page -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url, cid", [
    (f"{STUDIO}/channel/{CLIPS2}", CLIPS2),
    (f"{STUDIO}/channel/{PERSONAL}/videos/upload?d=ud", PERSONAL),
    (f"{STUDIO}/channel/{PEBBLO}?x=1#top", PEBBLO),
    (f"{STUDIO}/", None),
    (f"{STUDIO}/channel/UC/content?d=ud", None),
    (f"{STUDIO}/channel/", None),
    (f"https://www.youtube.com/channel/{CLIPS2}", None),
    (f"https://www.youtube.com/signin_prompt?next={STUDIO}/channel/{CLIPS2}", None),
    (f"https://studio.youtube.com.evil.example/channel/{CLIPS2}", None),
    ("", None),
])
def test_channel_id_comes_from_the_path_of_a_studio_url_only(url, cid):
    assert yt.studio_channel_id(url) == cid


@pytest.mark.parametrize("title, body, denied", [
    ("Oops", "", True),
    ("YouTube Studio", OOPS, True),
    ("YouTube Studio", OOPS.replace("'", "\u2019"), True),
    ("YouTube Studio", "You don't have permission to access this page.", True),
    ("Channel dashboard - YouTube Studio", "Your channel Example Channel Dashboard", False),
    ("Channel content - YouTube Studio", "Oops I did it again (official video)", False),
])
def test_the_permission_screen_is_recognised(title, body, denied):
    page = FakePage({})
    page.show((f"{STUDIO}/channel/{PERSONAL}", title, body))
    assert yt.studio_permission_denied(page) is denied


# ---- matching channel -------------------------------------------------------------------------------------------
def test_the_expected_channel_uploads_without_any_extra_navigation(video):
    page = FakePage({yt.UPLOAD_URL: dash(CLIPS2)})
    assert_uploads(page, video, expected_channel_id=CLIPS2)
    assert page.gotos == [yt.UPLOAD_URL]


def test_a_slow_redirect_to_the_expected_channel_is_waited_for(video):
    page = FakePage({yt.UPLOAD_URL: (f"{STUDIO}/", "YouTube Creator Studio", "")}, late=(5, dash(CLIPS2)))
    assert_uploads(page, video, expected_channel_id=CLIPS2)
    assert page.gotos == [yt.UPLOAD_URL]


# ---- wrong channel ----------------------------------------------------------------------------------------------
def test_the_personal_channel_aborts_before_the_upload_with_both_ids(video):
    page = FakePage({yt.UPLOAD_URL: dash(PERSONAL), f"{STUDIO}/channel/{CLIPS2}": dash(PERSONAL)})
    e = assert_aborts(page, video, expected_channel_id=CLIPS2)
    assert page.gotos == [yt.UPLOAD_URL, f"{STUDIO}/channel/{CLIPS2}"], "exactly one recovery"
    assert (e.expected_channel_id, e.actual_channel_id, e.permission_denied) == (CLIPS2, PERSONAL, False)
    assert e.url == page.url and isinstance(e, B.StepError)
    for part in ("wrong YouTube channel", CLIPS2, PERSONAL, page.url):
        assert part in str(e)


def test_a_wrong_channel_that_recovers_reopens_the_upload_page_and_uploads(video):
    page = FakePage({yt.UPLOAD_URL: [dash(PERSONAL), dash(CLIPS2)], f"{STUDIO}/channel/{CLIPS2}": dash(CLIPS2)})
    assert_uploads(page, video, expected_channel_id=CLIPS2)
    assert page.gotos == [yt.UPLOAD_URL, f"{STUDIO}/channel/{CLIPS2}", yt.UPLOAD_URL]


def test_recovery_does_not_help_when_the_upload_page_falls_back_to_the_wrong_channel(video):
    page = FakePage({yt.UPLOAD_URL: dash(PERSONAL), f"{STUDIO}/channel/{CLIPS2}": dash(CLIPS2)})
    e = assert_aborts(page, video, expected_channel_id=CLIPS2)
    assert e.actual_channel_id == PERSONAL


def test_a_page_without_any_channel_is_not_the_expected_channel(video):
    nowhere = (f"{STUDIO}/", "YouTube Studio", "")
    page = FakePage({yt.UPLOAD_URL: nowhere, f"{STUDIO}/channel/{CLIPS2}": nowhere})
    e = assert_aborts(page, video, expected_channel_id=CLIPS2)
    assert e.actual_channel_id is None


def test_a_channel_change_after_the_check_still_aborts_before_the_file_is_set(video):
    page = FakePage({yt.UPLOAD_URL: dash(CLIPS2)}, before_upload=dash(PERSONAL))
    e = assert_aborts(page, video, expected_channel_id=CLIPS2)
    assert e.actual_channel_id == PERSONAL


# ---- permission screen ------------------------------------------------------------------------------------------
def test_the_permission_screen_recovers_onto_the_expected_channel(video):
    page = FakePage({yt.UPLOAD_URL: [oops(PERSONAL), dash(PEBBLO)], f"{STUDIO}/channel/{PEBBLO}": dash(PEBBLO)})
    assert_uploads(page, video, expected_channel_id=PEBBLO)
    assert page.gotos == [yt.UPLOAD_URL, f"{STUDIO}/channel/{PEBBLO}", yt.UPLOAD_URL]


def test_the_permission_screen_that_stays_aborts_even_on_the_expected_url(video):
    page = FakePage({yt.UPLOAD_URL: oops(PERSONAL), f"{STUDIO}/channel/{PEBBLO}": oops(PEBBLO)})
    e = assert_aborts(page, video, expected_channel_id=PEBBLO)
    assert e.permission_denied and e.actual_channel_id == PEBBLO and "permission denied: yes" in str(e)


def test_the_permission_screen_that_recovers_onto_another_channel_aborts(video):
    page = FakePage({yt.UPLOAD_URL: oops(PERSONAL), f"{STUDIO}/channel/{PEBBLO}": dash(CLIPS2)})
    e = assert_aborts(page, video, expected_channel_id=PEBBLO)
    assert (e.actual_channel_id, e.permission_denied) == (CLIPS2, False)


def test_a_recovery_navigation_superseded_by_studios_redirect_is_judged_by_where_it_landed(video):
    page = FakePage({yt.UPLOAD_URL: [oops(PERSONAL), dash(PEBBLO)], f"{STUDIO}/channel/{PEBBLO}": dash(PEBBLO)},
                    goto_error=RuntimeError("Page.goto: net::ERR_ABORTED at https://studio.youtube.com/"))
    assert_uploads(page, video, expected_channel_id=PEBBLO)


def test_any_other_navigation_error_in_the_recovery_is_not_swallowed(video):
    page = FakePage({yt.UPLOAD_URL: oops(PERSONAL), f"{STUDIO}/channel/{PEBBLO}": dash(PEBBLO)},
                    goto_error=RuntimeError("net::ERR_INTERNET_DISCONNECTED"))
    with pytest.raises(RuntimeError, match="DISCONNECTED"):
        upload(page, video, expected_channel_id=PEBBLO)
    assert page.uploads == []


def test_a_login_page_in_the_recovery_is_a_block_not_a_wrong_channel(video):
    login = ("https://accounts.google.com/v3/signin", "Sign in", "")
    page = FakePage({yt.UPLOAD_URL: oops(PERSONAL), f"{STUDIO}/channel/{PEBBLO}": login})
    with pytest.raises(B.BlockedError) as ei:
        upload(page, video, expected_channel_id=PEBBLO)
    assert ei.value.kind == "login_required" and page.uploads == []


# ---- no channel_id configured -----------------------------------------------------------------------------------
@pytest.mark.parametrize("kw", [{}, {"expected_channel_id": None}])
@pytest.mark.parametrize("landing", [dash(PERSONAL), (f"{STUDIO}/", "YouTube Studio", "")])
def test_without_a_channel_id_any_ordinary_page_uploads_as_before(video, kw, landing):
    page = FakePage({yt.UPLOAD_URL: landing})
    assert_uploads(page, video, **kw)
    assert page.gotos == [yt.UPLOAD_URL]


def test_without_a_channel_id_the_permission_screen_recovers_through_studio_home(video):
    page = FakePage({yt.UPLOAD_URL: [oops(PERSONAL), dash(CLIPS2)], f"{STUDIO}/": dash(CLIPS2)})
    assert_uploads(page, video)
    assert page.gotos == [yt.UPLOAD_URL, f"{STUDIO}/", yt.UPLOAD_URL]


def test_without_a_channel_id_a_permission_screen_that_stays_aborts(video):
    page = FakePage({yt.UPLOAD_URL: oops(PERSONAL), f"{STUDIO}/": oops(PERSONAL)})
    e = assert_aborts(page, video)
    assert e.expected_channel_id is None and e.permission_denied and "no channel_id configured" in str(e)


# ---- wiring: accounts.yaml -> Account -> post() -----------------------------------------------------------------
def account(**over):
    return {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": "2026-01-01", **over}


@pytest.mark.parametrize("raw, want", [
    ({"channel_id": CLIPS2}, CLIPS2), ({"channel_id": f"  {CLIPS2} "}, CLIPS2),
    ({"channel_id": ""}, None), ({"channel_id": None}, None), ({}, None),
])
def test_config_reads_channel_id(tmp_path, raw, want):
    from autoclip.config import _parse_account

    assert _parse_account(account(**raw), tmp_path).channel_id == want


def run_post(make_env, monkeypatch, video, page, acct, opened=None):
    from autoclip import post as post_pkg

    @contextlib.contextmanager
    def fake_profile(*_a, **_k):
        if opened is not None:
            opened.append(_a)
        yield None, page

    monkeypatch.setattr(B, "open_profile", fake_profile)
    env = make_env([acct])
    res = post_pkg.post(env.cfg, "youtube", "yt1", video, "A title\n\nbody", ["#clips"], None, "k1")
    row = env.conn.execute("SELECT status, posted_at, error FROM posts WHERE idempotency_key='k1'").fetchone()
    return env, res, row


def test_post_reports_a_wrong_channel_as_failed_safe_and_retryable(make_env, monkeypatch, video):
    page = FakePage({yt.UPLOAD_URL: dash(PERSONAL), f"{STUDIO}/channel/{CLIPS2}": dash(PERSONAL)})
    env, res, row = run_post(make_env, monkeypatch, video, page, account(channel_id=CLIPS2))
    assert page.uploads == []
    assert res.status == row["status"] == "failed_safe" and row["posted_at"] is None
    for text in (res.error, row["error"]):
        assert "wrong YouTube channel" in text and CLIPS2 in text and PERSONAL in text
    assert env.conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'posted_sha:%'").fetchone()[0] == 0
    assert env.conn.execute("SELECT COUNT(*) FROM account_events").fetchone()[0] == 0


@pytest.mark.parametrize("acct", [account(channel_id=CLIPS2), account()])
def test_post_reaches_the_upload_on_the_right_channel_or_without_a_channel_id(make_env, monkeypatch, video, acct):
    """On the right channel the upload is reached. Owner decision: an account without a channel_id is refused before any
    browser opens, since the bot could not tell whose channel it would post on."""
    page = FakePage({yt.UPLOAD_URL: dash(CLIPS2)})
    opened = []
    env, res, row = run_post(make_env, monkeypatch, video, page, acct, opened)
    if "channel_id" in acct:
        assert page.uploads == [str(video.resolve())] and len(opened) == 1
        return
    assert opened == [] and page.gotos == [] and page.uploads == [], "refused before a browser opens"
    assert res.status == "failed_safe" and res.post_url is None and "channel_id" in res.error, "the reason names the setting"
    assert row is None or (row["status"] == "failed_safe" and row["posted_at"] is None), "nothing went out, it can be retried"
    assert env.conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'posted_sha:%'").fetchone()[0] == 0


def test_self_heal_treats_the_abort_as_a_verdict_not_as_a_code_fault():
    selfheal = pytest.importorskip("autoclip.selfheal")
    e = yt.WrongYouTubeChannelError(CLIPS2, PERSONAL, f"{STUDIO}/channel/{PERSONAL}", False)
    assert selfheal.is_verdict(f"step failed: {e}")
