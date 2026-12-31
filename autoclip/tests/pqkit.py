"""Helpers for the post quality loop tests (docs/POST_QUALITY.md, PQ1 to PQ11).

Written from the spec, its three rounds of rulings (2026-12-30) and the public contract only. `autoclip.postquality` is imported
when a test runs, not at collection time.

A reading dict uses the column names of the `post_quality` table; `reading["curve"]` is [[second, percent], ...].

The accounts post between 14:00 and 16:00, so at NOW (12:00) none of them has a planned post within 15 minutes
(PQ1: nothing is read just before a post). A test that wants posting overrides `active_hours`.
"""
from __future__ import annotations

import importlib
import json
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from conftest import iso, make_campaign

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
ACCOUNTS = [
    {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": "2026-06-01T00:00:00+00:00",
     "active_hours": [14, 16]},
    {"id": "yt2", "platform": "youtube", "niche": "podcasts", "created_at": "2026-06-01T00:00:00+00:00",
     "active_hours": [14, 16]},
]


def pq():
    return importlib.import_module("autoclip.postquality")


@contextmanager
def world():
    """A private home and database, for one Hypothesis example. Nothing is shared between examples."""
    from autoclip import config, db

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        accounts = [{**a, "profile_dir": str(home / "profiles" / a["id"])} for a in ACCOUNTS]
        (home / "accounts.yaml").write_text(json.dumps({"accounts": accounts}))
        cfg = config.load(home)
        conn = db.connect(cfg)
        try:
            assert [a.id for a in cfg.accounts] == [a["id"] for a in ACCOUNTS]
            yield SimpleNamespace(home=home, cfg=cfg, conn=conn)
        finally:
            conn.close()


def campaign(conn, cid="cr-1", *, source="contentrewards", ends_at="2026-12-31T00:00:00+00:00", payout_type="cpm"):
    from autoclip import db

    c = make_campaign(id=cid, source=source, url=f"https://{source}.example/c/{cid}", platforms=["youtube"],
                      cpm_by_platform={"youtube": 3.0}, min_views=0, score=7.0, status="open", ends_at=ends_at,
                      score_factors={"inputs": {"payout_type": payout_type}, "niche": "general"})
    db.upsert_campaign(conn, c, status="joined")
    return c


_SEQ = [0]


def add_post(conn, *, account="yt1", age_h=240.0, at=None, now=NOW, platform="youtube", status="published",
             hook="bold_claim", caption="beast", duration=32.0, title="He sold the company for 12 million dollars",
             campaign_id="cr-1", warmup=False, views=None) -> int:
    """One clip and its post. `hook=None` records no hook. `views` is a number (one metrics row) or a list of
    (hours after posting, views)."""
    _SEQ[0] += 1
    n = 5000 + _SEQ[0]
    posted = at or now - timedelta(hours=age_h)
    cid = f"clip-{n}"
    meta = {"id": cid, "campaign_id": "" if warmup else campaign_id, "source_sha256": f"sha-{n}",
            "path": f"/tmp/{cid}.mp4", "duration_s": duration, "title": title}
    if hook is not None:
        meta["hook_archetype"] = hook
    if caption is not None:
        meta["caption_preset"] = caption
    conn.execute("INSERT INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at) "
                 "VALUES (?,?,?,?,?,?,?,?)",
                 (cid, meta["campaign_id"], meta["source_sha256"], meta["path"], json.dumps(meta), 80.0, "posted",
                  iso(posted)))
    conn.execute("INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status,post_url,post_id,"
                 "verified_public,short_confirmed,posted_at) VALUES (?,?,?,?,?,?,?,?,1,1,?)",
                 (n, cid, account, platform, f"key-{n}", status, f"https://www.youtube.com/shorts/s{n}", f"s{n}",
                  iso(posted)))
    if warmup:
        conn.execute("INSERT INTO warmups(clip_id,account_id,item_key,person,source_url,moment_json,permission_url,"
                     "permission_quote,why,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (cid, account, f"item-{n}", "someone", "https://example.com/v", "{}", "https://example.com/p",
                      "yes", "", iso(posted)))
    rows = [] if views is None else ([(1.0, views)] if isinstance(views, (int, float)) else list(views))
    for hours_after, v in rows:
        conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES (?,?,?,?,?,?)",
                     (n, iso(posted + timedelta(hours=hours_after)), int(v), 0, 0, "public"))
    conn.commit()
    return n


def reading(stayed=None, viewed=None, *, shown=5000, views=None, curve=None, avg_view_s=None, **more) -> dict:
    out = {"shown": shown, "stayed_pct": stayed, "avg_view_s": avg_view_s, "avg_viewed_pct": viewed,
           "source": "studio", **more}
    if views is not None:
        out["views"] = views
    if curve is not None:
        out["curve"] = [[s, v] for s, v in enumerate(curve)]
    return out


def rec(conn, post_id, when=None, **kw) -> None:
    pq().record_read(conn, post_id, reading(**kw), when or NOW - timedelta(hours=1))


def rows(conn, post_id):
    return conn.execute("SELECT * FROM post_quality WHERE post_id=? ORDER BY read_at", (post_id,)).fetchall()


def clip_record(conn, cid, *, hook="bold_claim", caption="beast", duration=32.0,
                title="He sold the company for 12 million dollars", campaign_id="cr-1", score=80.0):
    from autoclip import db
    from autoclip.types import ClipRecord

    c = ClipRecord(id=cid, campaign_id=campaign_id, source_sha256=f"sha-{cid}", path=f"/tmp/{cid}.mp4",
                   duration_s=duration, score=score, hook_archetype=hook, caption_preset=caption, title=title)
    db.save_clip(conn, c)
    return c


def reference(followers, views, *, name="ref", score=50.0, campaign_id="cr-1"):
    """A reference suggestion as research stores it: follower and view counts live in `metrics`."""
    from autoclip.research.models import Suggestion

    ts = NOW.isoformat()
    return Suggestion(id=f"id-{name}", campaign_id=campaign_id, kind="reference",
                      source_url=f"https://www.youtube.com/shorts/{name}", title=name, score=score,
                      metrics={"followers": followers, "views": views}, created_at=ts, updated_at=ts)
