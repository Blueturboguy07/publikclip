"""A Clipster clip only goes to an account that is linked on Clipster: elsewhere its post could never be submitted."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from autoclip import clipsterbrief, db, loop
from autoclip.config import Account, Config
from autoclip.submit import clipster
from autoclip.types import ClipRecord
from conftest import make_campaign

NOW = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    cfg = Config(home=tmp_path / "h", data_dir=tmp_path / "d")
    cfg.home.mkdir(parents=True, exist_ok=True)
    c = db.connect(cfg)
    yield c
    c.close()


def test_the_account_list_is_remembered(conn):
    assert clipster.linked(conn, "anyone"), "nothing read yet: no say"
    clipster._note_linked(conn, {"data": {"accounts": [{"username": "@Music.One", "oauth_connected": False}, {"username": "game"}]}})
    assert clipster.linked(conn, "music.one") and clipster.linked(conn, "@game")
    assert not clipster.linked(conn, "general")
    clipster._note_linked(conn, {"data": {"accounts": []}})
    assert not clipster.linked(conn, "general"), "an empty answer does not wipe the list"


def test_only_a_linked_account_is_offered_the_clip(conn, tmp_path):
    p = tmp_path / "c.mp4"
    p.write_bytes(b"x")
    clip_sha = hashlib.sha256(p.read_bytes()).hexdigest()
    db.kv_set(conn, clipster.LINKED_KEY, json.dumps(["one"]))
    a = Account(id="yt1", platform="youtube", profile_dir=tmp_path, niche="general", handle="one")
    for source in ("clipster", "contentrewards"):
        sf = {"clipster_brief": clipsterbrief.snapshot([], complete=True)} if source == "clipster" else {}
        camp = make_campaign(id="k", source=source, ends_at=None, score=5.0, status="open", platforms=["youtube"],
                             cpm_by_platform={"youtube": 2.0}, score_factors=sf)
        db.save_campaign(conn, camp, status="open")
        ev = p.with_suffix(".evidence.json")
        if source == "clipster":
            ev.write_text(json.dumps({
                "clipster_brief_revision": clipsterbrief.revision(camp),
                "clip_sha256": clip_sha,
            }), encoding="utf-8")
        elif ev.exists():
            ev.unlink()
        c = ClipRecord(id="c", campaign_id="k", source_sha256="s", path=str(p), score=50.0, caption_text="t", originality=["card"])
        conn.execute("INSERT OR REPLACE INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at) "
                     "VALUES('c','k','s',?,?,50,'ready','2026-12-22T00:00:00+00:00')", (c.path, c.to_json()))
        conn.commit()
        got = [len(loop.scan_clips(conn, x, NOW, mark=False)[0]) for x in (a, replace(a, id="yt2", handle="two"))]
        assert got == ([1, 0] if source == "clipster" else [1, 1]), source
