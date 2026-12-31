"""post(): kill switch and idempotency, with the browser layer replaced by a tripwire.

conftest.py swaps patchright/playwright for a recording fake before autoclip is
imported. "Untouched" means no call at all reached the fake browser; "no upload"
means no set_input_files / file chooser call reached it.
"""
from __future__ import annotations

import pytest

from conftest import DEFAULT_ACCOUNTS, at

STORED_IG_URL = "https://www.instagram.com/reel/ABC123xyz/"
STORED_YT_URL = "https://www.youtube.com/shorts/yt_stored_9"
YT_CHANNEL = "UCclipsTwoClipsTwo0-_BB"


@pytest.fixture
def env(make_env):
    """The stock accounts, the YouTube one with the channel it posts on. post() refuses a YouTube account that has no
    channel_id (test_youtube_channel_guard.py), and that refusal would hide what the tests here are about."""
    return make_env([{**a, "channel_id": YT_CHANNEL} if a["platform"] == "youtube" else a for a in DEFAULT_ACCOUNTS])


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "clip-001.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    return p


@pytest.fixture
def cover(tmp_path):
    p = tmp_path / "cover-001.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 256)
    return p


def call_post(env, video, cover, *, platform="instagram", account_id="ig1",
              key="key-fresh", caption="He quit his job for this #acme", hashtags=None):
    import autoclip.post as postmod

    return postmod.post(
        cfg=env.cfg,
        platform=platform,
        account_id=account_id,
        video_path=str(video),
        caption=caption,
        hashtags=hashtags if hashtags is not None else ["#podcast", "#startup", "#founder"],
        cover_path=str(cover),
        idempotency_key=key,
    )


def rows_for_key(env, key):
    return env.rows(
        "SELECT status, post_url, post_id, verified_public FROM posts WHERE idempotency_key=?", (key,)
    )


# ---------------------------------------------------------------- kill switch
def test_pause_file_blocks_posting_and_the_browser_is_never_touched(env, video, cover, browser, guards):
    env.touch_pause()
    result = call_post(env, video, cover, key="key-paused")
    assert not browser.touched
    assert browser.upload_calls == []
    assert guards.proc == [] and guards.net == []
    assert result.status == "failed_safe"
    assert "PAUSE" in result.error
    assert rows_for_key(env, "key-paused") == []


def test_pause_file_blocks_every_platform(env, video, cover, browser):
    env.touch_pause()
    for platform, account in (("instagram", "ig1"), ("youtube", "yt1")):
        result = call_post(env, video, cover, platform=platform, account_id=account, key=f"paused-{platform}")
        assert result.status == "failed_safe"
        assert "PAUSE" in result.error
    assert not browser.touched


def test_without_the_pause_file_posting_does_reach_the_browser_control(env, video, cover, browser):
    assert not (env.home / "PAUSE").exists()
    call_post(env, video, cover, key="key-control")
    assert browser.touched, "control: with no PAUSE file post() must drive the (fake) browser"


# ---------------------------------------------------------------- idempotency: published
@pytest.mark.parametrize(
    "platform, account, url, post_id",
    [
        ("instagram", "ig1", STORED_IG_URL, "ABC123xyz"),
        ("youtube", "yt1", STORED_YT_URL, "yt_stored_9"),
    ],
)
def test_published_key_returns_the_stored_result_without_touching_the_browser(
    env, video, cover, browser, guards, platform, account, url, post_id
):
    env.seed.post(
        account, at(5, 9), platform=platform, key="key-pub", post_url=url, post_id=post_id,
        verified_public=1, short_confirmed=1, evidence_dir="/evidence/key-pub",
    )
    result = call_post(env, video, cover, platform=platform, account_id=account, key="key-pub")

    assert result.status == "published"
    assert result.post_url == url
    assert str(result.post_id) == post_id
    assert bool(result.verified_public) is True
    assert bool(result.short_confirmed) is True
    assert str(result.evidence_dir) == "/evidence/key-pub"
    assert result.error in (None, "")
    assert not browser.touched
    assert browser.upload_calls == []
    assert guards.proc == [] and guards.net == []
    assert len(rows_for_key(env, "key-pub")) == 1


def test_published_key_wins_even_if_the_caller_changes_file_and_caption(env, video, cover, browser, tmp_path):
    env.seed.post("ig1", at(5, 9), key="key-pub2", post_url=STORED_IG_URL, post_id="ABC123xyz")
    other = tmp_path / "different.mp4"
    other.write_bytes(b"different bytes" * 100)
    result = call_post(env, other, cover, key="key-pub2", caption="a totally new caption #new")
    assert result.status == "published" and result.post_url == STORED_IG_URL
    assert not browser.touched


def test_asking_twice_for_a_published_key_gives_the_same_answer(env, video, cover, browser):
    env.seed.post("ig1", at(5, 9), key="key-pub3", post_url=STORED_IG_URL, post_id="ABC123xyz")
    first = call_post(env, video, cover, key="key-pub3")
    second = call_post(env, video, cover, key="key-pub3")
    assert (first.status, first.post_url, str(first.post_id)) == (second.status, second.post_url, str(second.post_id))
    assert not browser.touched
    assert len(rows_for_key(env, "key-pub3")) == 1


# ---------------------------------------------------------------- idempotency: unknown
def test_error_after_share_stays_unknown_and_retry_only_checks_profile(
    env, video, cover, monkeypatch
):
    from autoclip.post import instagram

    handed_off = []

    def share_then_lose_confirmation(_context, _page, *, mark_unknown, **kwargs):
        mark_unknown()
        handed_off.append(kwargs["video"])
        raise RuntimeError("browser closed after Share")

    monkeypatch.setattr(instagram, "upload_reel", share_then_lose_confirmation)
    key = "key-unknown"
    first = call_post(env, video, cover, key=key)
    assert first.status == "unknown"
    assert handed_off == [video]
    assert rows_for_key(env, key) == [("unknown", None, None, 0)]

    # A second attempt sees the same account's pending outcome and may only
    # inspect the profile. Its clip is present and would upload if the gate fails.
    again = call_post(env, video, cover, key=key)
    assert again.status == "unknown"
    assert handed_off == [video]
    assert rows_for_key(env, key) == [("unknown", None, None, 0)]


def test_fresh_key_records_a_failed_upload_before_share(env, video, cover, monkeypatch):
    from autoclip.post import instagram

    def fail_before_share(*_args, **_kwargs):
        raise RuntimeError("browser closed before Share")

    monkeypatch.setattr(instagram, "upload_reel", fail_before_share)
    result = call_post(env, video, cover, key="key-brand-new")
    assert result.status == "failed_safe"
    assert "browser closed before Share" in result.error
    assert rows_for_key(env, "key-brand-new") == [("failed_safe", None, None, 0)]


# ---------------------------------------------------------------- never the same file twice
def test_same_file_is_refused_for_a_second_account_on_the_same_platform(env, video, cover, browser):
    env.seed.post("ig1", at(5, 9), key="first", video_path=str(video),
                  post_url=STORED_IG_URL, post_id="ABC123xyz")
    result = call_post(env, video, cover, account_id="ig2", key="second")
    assert not browser.touched
    assert browser.upload_calls == []
    assert result.status == "failed_safe"
    assert "same file" in result.error
    assert rows_for_key(env, "second") == []


def test_same_file_on_another_platform_is_not_blocked_control(env, video, cover, browser):
    env.seed.post("ig1", at(5, 9), key="first-ig", video_path=str(video),
                  post_url=STORED_IG_URL, post_id="ABC123xyz")
    call_post(env, video, cover, platform="youtube", account_id="yt1", key="yt-copy")
    assert browser.touched
