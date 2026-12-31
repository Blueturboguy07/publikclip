"""A joined campaign that left the marketplace list stays workable while its own page says it accepts clips, and a
document among the footage links counts as rules nobody has read."""
from datetime import timedelta

import pytest

from autoclip import campaignstatus, db, fetch, rulelinks
from test_scout_unseen_not_live import add, env, ids, loop, now, order  # noqa: F401

REAL_FETCH = fetch.run  # the env fixture replaces the stages


def unlist(env, cid):
    for _ in range(db.UNSEEN_NOT_LIVE):
        db.kv_incr(env.conn, f"unseen:{cid}")


def read(env, cid, accepting, at):
    campaignstatus.record(env.conn, cid, campaignstatus.Reading(accepting, "x", at))


def test_an_unlisted_joined_campaign_with_a_recent_open_page_is_worked(env, loop, now):
    for cid, status in (("cr-open-page", "joined"), ("cr-old", "joined"), ("cr-none", "joined"), ("cr-not-joined", "open")):
        add(env, loop, cid, 90.0, status=status, source="contentrewards")
        unlist(env, cid)
    read(env, "cr-open-page", True, now - timedelta(hours=7))
    read(env, "cr-old", True, now - timedelta(hours=13))
    read(env, "cr-not-joined", True, now)
    assert ids(order(env, loop, now)) == ["cr-open-page"]


def test_an_unlisted_campaign_whose_page_says_paused_stays_out(env, loop, now):
    add(env, loop, "cr-paused", 90.0, status="joined", source="contentrewards")
    unlist(env, "cr-paused")
    read(env, "cr-paused", False, now)
    assert ids(order(env, loop, now)) == []


def test_a_document_among_the_footage_links_blocks_until_it_is_read(env, loop, now, monkeypatch):
    add(env, loop, "cr-doc", 90.0, status="joined", source="contentrewards")
    camp = db.get_campaign(env.conn, "cr-doc")
    assert loop.campaign_block(env.conn, camp, now) is None
    url = "https://drive.google.com/file/d/abc123abc123abc123/view"

    def pdf(*_a, **_k):
        fetch._document.set("Requirements.pdf")
        return []

    monkeypatch.setattr(fetch, "_gdrive_direct", pdf)
    monkeypatch.setattr(fetch, "_download_ytdlp", lambda *a, **k: pytest.fail("a document is not a video page"))
    camp.source_footage_urls = [url]
    db.upsert_campaign(env.conn, camp)
    assert REAL_FETCH(env.conn, env.cfg, "cr-doc") == []
    assert db.kv_get(env.conn, f"{rulelinks.DOC_PREFIX}cr-doc") == url
    assert loop.campaign_block(env.conn, camp, now) == f"rules link not read: {url}"
