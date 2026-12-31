"""Posting safety rule PS9 (One submission per social video).

Written strictly from docs/INVARIANTS.md ("Posting safety", PS9) and public contracts
(`submit.sync_cr.normalize_post_key`, `submit.submit`, `submit.submit_url`).
Reuses `schedulekit` and conftest's `marketplace_page` / `public` / `browser` fixtures.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from hypothesis import given, seed, settings, strategies as st

from autoclip import db, submit
from autoclip.submit import sync_cr
from schedulekit import A, account, day, world

ALL_DAY = "00:00-23:59"

MIN = timedelta(minutes=1)


# ---------------------------------------------------------------------------
# PS9: normalize_post_key across platform URL aliases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "urls,expected_platform,expected_id",
    [
        (
            [
                "https://www.youtube.com/shorts/dQw4w9WgXcQ",
                "https://youtube.com/shorts/dQw4w9WgXcQ?feature=share&si=abc123#t=5",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&t=4s",
                "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
                "https://youtu.be/dQw4w9WgXcQ?si=xyz#frag",
            ],
            "youtube",
            "dQw4w9WgXcQ",
        ),
        (
            [
                "https://www.instagram.com/reel/Cx9AbCdEf12/",
                "https://instagram.com/reels/Cx9AbCdEf12/?igsh=abc#top",
                "https://www.instagram.com/p/Cx9AbCdEf12/",
                "https://www.instagram.com/tv/Cx9AbCdEf12/?utm_source=ig",
            ],
            "instagram",
            "Cx9AbCdEf12",
        ),
        (
            [
                "https://www.tiktok.com/@creator/video/7400123456789012345",
                "https://www.tiktok.com/@other/video/7400123456789012345?is_from_webapp=1",
            ],
            "tiktok",
            "7400123456789012345",
        ),
        (
            [
                "https://x.com/user1/status/1876543210987654321",
                "https://twitter.com/i/web/status/1876543210987654321?s=20",
            ],
            None,
            "1876543210987654321",
        ),
    ],
)
def test_ps9_normalize_post_key_unifies_platform_aliases(urls, expected_platform, expected_id):
    keys = [sync_cr.normalize_post_key(expected_platform, u) for u in urls]
    assert all(k is not None for k in keys), keys
    assert len(set(keys)) == 1, f"PS9: URL aliases produced different keys: {list(zip(urls, keys))}"
    plat, vid = keys[0]
    if expected_platform is not None:
        assert plat == expected_platform
    assert vid == expected_id


@pytest.mark.parametrize(
    "bad_yt_url",
    [
        "https://youtu.be/short10chr",
        "https://www.youtube.com/shorts/toolong12chr",
        "https://www.youtube.com/watch?v=bad!char123",
    ],
)
def test_ps9_normalize_post_key_rejects_invalid_youtube_ids(bad_yt_url):
    key = sync_cr.normalize_post_key("youtube", bad_yt_url)
    assert key is None or key[1].startswith("http"), f"PS9: extracted invalid YouTube id {key!r}"


# ---------------------------------------------------------------------------
# PS9: submit and submit_url deduplication across aliases, campaigns, warm-ups
# ---------------------------------------------------------------------------


def _count_submits(monkeypatch) -> list[int]:
    from autoclip.submit import contentrewards as cr_mod

    calls: list[int] = []
    orig = cr_mod._drive

    def spy(*args, **kwargs):
        calls.append(1)
        return orig(*args, **kwargs)

    monkeypatch.setattr(cr_mod, "_drive", spy)
    return calls


def _setup_world(tmp_path, marketplace_page, public):
    marketplace_page("Submitted")
    public.result = True
    bot = world(tmp_path, [account(active_hours=ALL_DAY)])
    return bot


def test_ps9_same_k_via_alias_same_campaign_returns_prior_and_other_campaign_returns_duplicate(
    tmp_path, marketplace_page, public, monkeypatch
):
    vid = "dQw4w9WgXcQ"
    sent = _count_submits(monkeypatch)
    with _setup_world(tmp_path, marketplace_page, public) as bot:
        bot.campaign("c1", platforms=["youtube"])
        bot.campaign("c2", platforms=["youtube"])
        bot.go(day(1), "12:00")

        cid = bot.add_paid("c1")
        pid = bot.already_posted(cid, A, bot.now - 5 * MIN, status="published")
        bot.conn.execute(
            "UPDATE posts SET post_url=?, post_id=? WHERE id=?",
            (f"https://www.youtube.com/shorts/{vid}", vid, pid),
        )
        bot.conn.commit()

        # First real submission on c1 succeeds.
        s1 = submit.submit(bot.conn, bot.cfg, pid, "c1")
        assert s1.status == "submitted", s1
        assert len(sent) == 1

        # Same K to SAME campaign via youtu.be alias -> returns prior submission, 0 new requests!
        s_same = submit.submit_url(bot.conn, bot.cfg, campaign_id="c1", post_url=f"https://youtu.be/{vid}?si=abc")
        assert s_same.status == "submitted" and s_same.id == s1.id, (s1, s_same)
        assert len(sent) == 1, f"PS9: alias re-submitted to same campaign ({len(sent)} sends)!"

        # Same K to DIFFERENT campaign via watch?v= alias -> duplicate, 0 new requests!
        s_other = submit.submit_url(
            bot.conn, bot.cfg, campaign_id="c2", post_url=f"https://www.youtube.com/watch?v={vid}&t=12"
        )
        assert s_other.status == "duplicate", s_other
        assert len(sent) == 1, f"PS9: alias submitted to second campaign ({len(sent)} sends)!"
        assert len(bot.submissions()) == 1


def test_ps9_direct_link_reuses_published_post_and_keys_new_manual_post_by_canonical_k(
    tmp_path, marketplace_page, public, monkeypatch
):
    vid1 = "AbCdEfGhIjK"
    vid2 = "ZzYyXxWwVvU"
    sent = _count_submits(monkeypatch)
    with _setup_world(tmp_path, marketplace_page, public) as bot:
        bot.campaign("c1", platforms=["youtube"])
        bot.campaign("c2", platforms=["youtube"])
        bot.go(day(1), "12:00")

        # 1. Existing published post with /shorts/<vid1> -> submit_url via youtu.be/<vid1> reuses that post row!
        cid = bot.add_paid("c1")
        pid = bot.already_posted(cid, A, bot.now - 5 * MIN, status="published")
        bot.conn.execute(
            "UPDATE posts SET post_url=?, post_id=? WHERE id=?",
            (f"https://www.youtube.com/shorts/{vid1}", vid1, pid),
        )
        bot.conn.commit()

        posts_before = bot.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        r1 = submit.submit_url(bot.conn, bot.cfg, campaign_id="c1", post_url=f"https://youtu.be/{vid1}?feature=share")
        assert r1.status == "submitted", r1
        assert str(r1.post_id) == str(pid)
        assert bot.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == posts_before

        # 2. Brand new external link with no existing post -> manual post idempotency_key uses canonical K!
        r2 = submit.submit_url(bot.conn, bot.cfg, campaign_id="c1", post_url=f"https://youtu.be/{vid2}?si=track123")
        assert r2.status == "submitted", r2
        idem = bot.conn.execute("SELECT idempotency_key FROM posts WHERE id=?", (r2.post_id,)).fetchone()[0]
        assert vid2 in idem and "c1" not in idem and "track123" not in idem, (
            f"PS9: manual post idempotency_key should use K, got {idem!r}"
        )

        # 3. Submitting an alias of vid2 to c2 returns duplicate with 0 extra submit requests!
        before_r3 = len(sent)
        r3 = submit.submit_url(bot.conn, bot.cfg, campaign_id="c2", post_url=f"https://www.youtube.com/shorts/{vid2}")
        assert r3.status == "duplicate", r3
        assert len(sent) == before_r3


def test_ps9_warmup_refused_via_alias_and_empty_stored_url(tmp_path, marketplace_page, public, monkeypatch):
    vid = "WmUp1234567"
    sent = _count_submits(monkeypatch)
    with _setup_world(tmp_path, marketplace_page, public) as bot:
        bot.campaign("c1", platforms=["youtube"])
        bot.go(day(1), "12:00")

        cid = bot.add_warmup()
        pid = bot.already_posted(cid, A, bot.now - 5 * MIN, status="published")
        bot.conn.execute("UPDATE posts SET post_url='', post_id=? WHERE id=?", (vid, pid))
        bot.conn.commit()

        for alias in (
            f"https://www.youtube.com/shorts/{vid}",
            f"https://youtu.be/{vid}?si=abc",
            f"https://www.youtube.com/watch?v={vid}",
        ):
            r = submit.submit_url(bot.conn, bot.cfg, campaign_id="c1", post_url=alias)
            assert r.status != "submitted", f"PS9: warm-up submitted via {alias}: {r!r}"
            assert len(sent) == 0


def test_ps9_concurrent_claim_on_same_k_aliases_returns_paused_and_sends_once(
    tmp_path, marketplace_page, public, monkeypatch
):
    vid = "CoNcUrR1234"
    marketplace_page("Submitted")
    public.result = True

    started = threading.Event()
    release = threading.Event()
    drive_calls: list[str] = []
    call_lock = threading.Lock()

    from autoclip.submit import contentrewards as cr_mod

    orig_drive = cr_mod._drive

    def slow_drive(*args, **kwargs):
        started.set()
        release.wait(timeout=5.0)
        with call_lock:
            drive_calls.append("drive")
        return orig_drive(*args, **kwargs)

    monkeypatch.setattr(cr_mod, "_drive", slow_drive)

    with world(tmp_path, [account(active_hours=ALL_DAY)]) as bot:
        bot.campaign("c1", platforms=["youtube"])
        bot.campaign("c2", platforms=["youtube"])
        bot.go(day(1), "12:00")

        def run_one(camp_id: str, url: str):
            c = db.connect(bot.cfg)
            try:
                return submit.submit_url(c, bot.cfg, campaign_id=camp_id, post_url=url)
            finally:
                c.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_one, "c1", f"https://www.youtube.com/shorts/{vid}")
            assert started.wait(timeout=5.0), "first submission did not reach _drive"
            f2 = pool.submit(run_one, "c2", f"https://youtu.be/{vid}?si=race")
            r2 = f2.result(timeout=5.0)
            release.set()
            r1 = f1.result(timeout=5.0)

        assert len(drive_calls) == 1, f"PS9: concurrent aliases sent {len(drive_calls)} times!"
        assert r1.status == "submitted", r1
        assert r2.status == "paused", f"PS9: concurrent claim contention must return paused, got {r2!r}"


@seed(2026122809)
@settings(max_examples=25, deadline=None, database=None)
@given(
    vid=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=11, max_size=11),
    query=st.sampled_from(["", "?si=abc", "?feature=share&t=5", "?utm_source=x#top"]),
)
def test_ps9_alias_dedup_property(vid, query):
    variants = [
        f"https://www.youtube.com/shorts/{vid}{query}",
        f"https://www.youtube.com/watch?v={vid}&list=PL1",
        f"https://m.youtube.com/watch?v={vid}",
        f"https://youtu.be/{vid}{query}",
    ]
    keys = [sync_cr.normalize_post_key("youtube", u) for u in variants]
    assert keys == [("youtube", vid)] * len(variants)


def test_ps9_submission_meta_direct_link_record_blocks_cross_campaign_alias(
    tmp_path, marketplace_page, public, monkeypatch
):
    import json

    vid = "MeTa1234567"
    sent = _count_submits(monkeypatch)
    with _setup_world(tmp_path, marketplace_page, public) as bot:
        bot.campaign("c1", platforms=["youtube"])
        bot.campaign("c2", platforms=["youtube"])
        bot.go(day(1), "12:00")

        # Seed a legacy direct-link submission whose URL is only stored in kv submission_meta:<id>.
        sub_id = "sub-meta-1"
        bot.conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, submitted_at) "
            "VALUES(?, NULL, ?, ?, ?, ?)",
            (sub_id, "c1", "submitted", "cr-meta-1", bot.now.isoformat()),
        )
        db.kv_set(
            bot.conn,
            f"submission_meta:{sub_id}",
            json.dumps({
                "url": f"https://www.youtube.com/watch?v={vid}&feature=share",
                "post_url": f"https://www.youtube.com/watch?v={vid}&feature=share",
                "platform": "youtube",
            }),
        )
        bot.conn.commit()

        r = submit.submit_url(bot.conn, bot.cfg, campaign_id="c2", post_url=f"https://youtu.be/{vid}?si=other")
        assert r.status == "duplicate", f"PS9: submission_meta alias was not blocked: {r!r}"
        assert len(sent) == 0
