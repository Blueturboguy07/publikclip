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


def try_post(env, video, cover, **kw):
    """Call post(); swallow crashes caused by the junk fake browser, return (result, exc)."""
    try:
        return call_post(env, video, cover, **kw), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def rows_for_key(env, key):
    return env.rows(
        "SELECT status, post_url, post_id, verified_public FROM posts WHERE idempotency_key=?", (key,)
    )


def status_of(result):
    return None if result is None else getattr(result, "status", None)


# ---------------------------------------------------------------- kill switch
def test_pause_file_blocks_posting_and_the_browser_is_never_touched(env, video, cover, browser, guards):
    env.touch_pause()
    result, exc = try_post(env, video, cover, key="key-paused")
    assert not browser.touched
    assert browser.upload_calls == []
    assert guards.proc == [] and guards.net == []
    assert result is None or status_of(result) == "failed_safe"
    assert all(r[0] != "published" for r in rows_for_key(env, "key-paused"))


def test_pause_file_blocks_every_platform(env, video, cover, browser):
    env.touch_pause()
    for platform, account in (("instagram", "ig1"), ("youtube", "yt1")):
        try_post(env, video, cover, platform=platform, account_id=account, key=f"paused-{platform}")
    assert not browser.touched


def test_without_the_pause_file_posting_does_reach_the_browser_control(env, video, cover, browser):
    assert not (env.home / "PAUSE").exists()
    try_post(env, video, cover, key="key-control")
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
def test_unknown_key_is_rechecked_never_reuploaded(env, video, cover, browser, guards):
    env.seed.post(
        "ig1", at(5, 9), key="key-unk", status="unknown", post_url=None, post_id=None,
        verified_public=0, short_confirmed=0, error="upload clicked, no confirmation seen",
    )
    result, exc = try_post(env, video, cover, key="key-unk")

    assert browser.upload_calls == [], "an unknown post must never be uploaded again"
    assert guards.proc == []
    rows = rows_for_key(env, "key-unk")
    assert len(rows) == 1, "same idempotency key must keep exactly one row"
    if result is not None:
        assert status_of(result) in {"unknown", "published", "failed_safe"}


def test_unknown_key_never_reuploads_on_repeated_calls(env, video, cover, browser):
    env.seed.post(
        "ig1", at(5, 9), key="key-unk2", status="unknown", post_url=None, post_id=None,
        verified_public=0, short_confirmed=0,
    )
    for _ in range(3):
        try_post(env, video, cover, key="key-unk2")
    assert browser.upload_calls == []
    assert len(rows_for_key(env, "key-unk2")) == 1


def test_a_fresh_key_is_recorded_once_whatever_the_outcome(env, video, cover):
    result, exc = try_post(env, video, cover, key="key-brand-new")
    if exc is None:
        assert status_of(result) in {"published", "failed_safe", "unknown"}
        rows = rows_for_key(env, "key-brand-new")
        assert len(rows) == 1
        assert rows[0][0] == status_of(result)


# ---------------------------------------------------------------- never the same file twice
def test_same_file_is_refused_for_a_second_account_on_the_same_platform(env, video, cover, browser):
    env.seed.post("ig1", at(5, 9), key="first", video_path=str(video),
                  post_url=STORED_IG_URL, post_id="ABC123xyz")
    result, exc = try_post(env, video, cover, account_id="ig2", key="second")
    assert not browser.touched
    assert browser.upload_calls == []
    assert result is None or status_of(result) == "failed_safe" or exc is not None
    assert all(r[0] != "published" for r in rows_for_key(env, "second"))


def test_same_file_on_another_platform_is_not_blocked_control(env, video, cover, browser):
    env.seed.post("ig1", at(5, 9), key="first-ig", video_path=str(video),
                  post_url=STORED_IG_URL, post_id="ABC123xyz")
    try_post(env, video, cover, platform="youtube", account_id="yt1", key="yt-copy")
    assert browser.touched
