"""No YouTube upload without a channel to check against, and the guard's way to a channel that is not the default one."""

from __future__ import annotations

import pytest

from autoclip.post import browser as B
from autoclip.post import youtube as yt

from tests.test_youtube_channel_guard import (CLIPS2, PERSONAL, STUDIO, FakePage, account, assert_aborts, assert_uploads,
                                              dash, run_post)
from tests.test_youtube_channel_guard import no_human_pauses, video  # noqa: F401  (fixtures)

OWN_UPLOAD = f"{STUDIO}/channel/{CLIPS2}/videos/upload?d=ud"


def test_an_account_without_channel_id_never_opens_the_browser(make_env, monkeypatch, video):  # noqa: F811
    page = FakePage({yt.UPLOAD_URL: dash(CLIPS2)})
    _env, res, row = run_post(make_env, monkeypatch, video, page, account())
    assert res.status == "failed_safe" and "channel_id" in res.error
    assert page.gotos == [] and page.uploads == [] and row is None


def test_the_channels_own_upload_page_is_used_when_the_general_one_opens_the_default_channel(video):  # noqa: F811
    page = FakePage({yt.UPLOAD_URL: dash(PERSONAL), f"{STUDIO}/channel/{CLIPS2}": dash(CLIPS2), OWN_UPLOAD: dash(CLIPS2)})
    assert_uploads(page, video, expected_channel_id=CLIPS2)
    assert page.gotos == [yt.UPLOAD_URL, f"{STUDIO}/channel/{CLIPS2}", yt.UPLOAD_URL, OWN_UPLOAD]


def test_the_own_upload_page_is_checked_too(video):  # noqa: F811
    page = FakePage({yt.UPLOAD_URL: dash(PERSONAL), f"{STUDIO}/channel/{CLIPS2}": dash(CLIPS2), OWN_UPLOAD: dash(PERSONAL)})
    assert assert_aborts(page, video, expected_channel_id=CLIPS2).actual_channel_id == PERSONAL


@pytest.mark.parametrize("landing", [PERSONAL, CLIPS2])
def test_the_recheck_reads_only_the_expected_channels_list(monkeypatch, landing):
    monkeypatch.setattr(B, "ensure_clear", lambda *a, **k: None)
    opened = []

    class Rows:
        def count(self):
            return 0

    class Page:
        url = ""

        def goto(self, url, **_k):
            opened.append(url)
            self.url = f"{STUDIO}/channel/{landing}"

        def wait_for_timeout(self, _ms):
            pass

        def locator(self, _sel):
            return Rows()

    assert yt.find_recent_post(None, Page(), title="t", evidence_dir=None, expected_channel_id=CLIPS2) is None
    assert opened[0] == f"{STUDIO}/channel/{CLIPS2}"
    assert len(opened) == (2 if landing == CLIPS2 else 1)
