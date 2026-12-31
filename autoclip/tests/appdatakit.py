"""Builds a real state database, builds the status from it, and states what rules AD1 to AD25 require.

The expectations here are the rule texts of docs/INVARIANTS.md written as code over the database tables. They share
no code with autoclip.appdata. Public functions the rules themselves name (payout.need, track.estimate_usd,
loop.campaign_paused, loop.campaign_block) are used where a rule is defined by them.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone

from hypothesis import strategies as st

from conftest import MIDDAY, make_campaign

NOW = MIDDAY
UTC = timezone.utc
LIVE = ("open", "picked", "joined")
ACCOUNTS = [
    {"id": "ig1", "platform": "instagram", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00",
     "handle": "@ig.one"},
    {"id": "yt1", "platform": "youtube", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00",
     "channel_id": "UC" + "a1B2-_" * 3 + "abcd"},
    {"id": "off1", "platform": "instagram", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00",
     "active": False},
]
CONFIGURED = [a["id"] for a in ACCOUNTS]


def iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def parse(v):
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


class Db:
    """Writes rows the way the bot and the marketplace sync leave them."""

    def __init__(self, env, tmp_path) -> None:
        self.env = env
        self.files = tmp_path / "clipfiles"
        self.files.mkdir(exist_ok=True)

    @property
    def conn(self):
        return self.env.conn

    def x(self, sql, args=()):
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur

    def rows(self, sql, args=()):
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def reset(self) -> None:
        for t in [r["name"] for r in self.rows("SELECT name FROM sqlite_master WHERE type='table'")]:
            if not t.startswith("sqlite_"):
                self.conn.execute(f"DELETE FROM {t}")
        self.conn.commit()
        for p in self.files.iterdir():
            p.unlink()

    def campaign(self, cid, source="contentrewards", status="open", **over):
        c = make_campaign(id=cid, source=source, title=over.pop("title", f"Podcast {cid}"),
                          url=over.pop("url", f"https://www.contentrewards.com/c/{cid}"),
                          ends_at=over.pop("ends_at", iso(NOW + timedelta(days=20))),
                          platforms=over.pop("platforms", ["instagram", "youtube"]),
                          cpm_by_platform=over.pop("cpm_by_platform", {"instagram": 3.0, "youtube": 2.0}), **over)
        self.x("INSERT INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES(?,?,?,?,?,?,?)",
               (cid, source, c.url, json.dumps(dataclasses.asdict(c), default=str), 1.0, status, iso(NOW)))
        return cid

    def clip(self, clip_id, campaign_id="cr-1", status="ready", created=None, file=True, **record):
        path = self.files / f"{clip_id}.mp4"
        if file:
            path.write_bytes(b"x")
        self.x("INSERT INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at) "
               "VALUES(?,?,?,?,?,?,?,?)", (clip_id, campaign_id, "sha-" + clip_id, str(path), json.dumps(record),
                                           50.0, status, iso(created or NOW - timedelta(days=2))))
        return clip_id

    def post(self, pid, clip_id, account="ig1", platform="instagram", status="published", url=None, posted=None,
             error=""):
        if url is None:
            url = f"https://www.instagram.com/reel/P{pid}/" if status == "published" else ""
        self.x("INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status,post_url,error,posted_at) "
               "VALUES(?,?,?,?,?,?,?,?,?)", (pid, clip_id, account, platform, f"k{pid}", status, url, error,
                                             iso(posted) if posted else ""))
        return pid

    def sub(self, post_id, campaign_id="cr-1", **cols):
        cols = {"id": f"s{post_id}", "post_id": post_id, "campaign_id": campaign_id, "status": "submitted",
                "marketplace_ref": f"ref{post_id}", **cols}
        self.x(f"INSERT INTO submissions({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))

    def metric(self, pid, views, at=None, ts=None):
        self.x("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES(?,?,?,0,0,'t')",
               (pid, ts if ts is not None else iso(at or NOW - timedelta(hours=1)), views))

    def warm(self, clip_id, account="ig1", person="Ada"):
        self.x("INSERT INTO warmups(clip_id,account_id,item_key,person,source_url,moment_json,permission_url,"
               "permission_quote,why,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
               (clip_id, account, "item-" + clip_id, person, "https://youtube.com/watch?v=1", "{}",
                "https://example.com/p", "yes", "", iso(NOW)))

    def kv(self, key, value):
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, value))

    def mute(self, sig, status, muted_at, lane="render"):
        self.x("INSERT INTO fix_signatures(sig,stage,lane,error_type,error_norm,top_frame,classification,repo,status,"
               "count,cycle,first_seen,last_seen,muted_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (sig, "render", lane, "Error", "boom", "", "unknown", "autoclip", status, 3, 1, iso(NOW), iso(NOW),
                muted_at))

    def status(self, now=NOW):
        from autoclip import appdata

        return appdata.preview(self.env.cfg.db_path, self.env.home, now)

    def dump(self):
        return list(self.conn.iterdump())


# ---- generated worlds ------------------------------------------------------------------------------------------
_money = st.sampled_from([None, 0.0, 0.004, 1.239, 7.5, 250.0])
_times = st.integers(0, 30 * 86400).map(lambda s: NOW - timedelta(seconds=s))
_subs = st.fixed_dictionaries({
    "campaign": st.sampled_from(["same", "", "other"]),
    "status": st.sampled_from(["submitted", "submitted", "rejected", "", None, "expired"]),
    "cr_status": st.sampled_from([None, "", "approved", " Approved ", "pending", "PENDING", "rejected",
                                  "missing_on_cr", "weird"]),
    "payout_status": st.sampled_from([None, "", "Paid", " complete ", "completed", "processing"]),
    "accrued_net_usd": _money, "paid_usd": _money,
    "cr_views": st.sampled_from([None, None, 0, 900, 50000]),
    "views_to_min": st.sampled_from([None, None, 0, 100]),
    "rejection_note": st.sampled_from([None, None, "", "too short"]),
    "marketplace_ref": st.sampled_from([None, "", "mk-1"]),
})
_readings = st.lists(st.tuples(st.sampled_from([0, 1, 999, 1000, 5000, 120000, -5]),
                               st.one_of(_times.map(iso), st.just("yesterday"))), max_size=4, unique_by=lambda r: r[1])
_posts = st.fixed_dictionaries({
    "clip": st.integers(0, 5),
    "account": st.sampled_from(["ig1", "yt1", "off1", "old_b", "old_a"]),
    "platform": st.sampled_from(["instagram", "youtube"]),
    "status": st.sampled_from(["published", "published", "unknown", "pending", "lost", "failed_safe"]),
    "url": st.booleans(),
    "posted": st.one_of(st.none(), _times),
    "sub": st.one_of(st.none(), _subs),
    "readings": _readings,
})
_clips = st.fixed_dictionaries({
    "campaign": st.sampled_from(["cr-1", "cr-2", "clipster-9", "gone", ""]),
    "status": st.sampled_from(["ready", "ready", "ready", "excluded", "failed", "posted", "posting"]),
    "file": st.booleans(),
    "warm": st.booleans(),
    "held": st.booleans(),
    "age": st.integers(0, 100000),
    "title": st.sampled_from(["", "A title"]),
    "caption": st.sampled_from(["", "A caption"]),
    "platform": st.sampled_from(["", "youtube"]),
})
_campaign_spec = st.fixed_dictionaries({
    "status": st.sampled_from(["open", "picked", "joined", "gated", "done"]),
    "min_views": st.sampled_from([0, 1000, 5000]),
    "rate": st.sampled_from([0.0, 3.0]),
})
worlds = st.fixed_dictionaries({
    "campaigns": st.tuples(_campaign_spec, _campaign_spec, _campaign_spec),
    "clips": st.lists(_clips, min_size=6, max_size=6),
    "posts": st.lists(_posts, max_size=8),
    "sync": st.fixed_dictionaries({k: st.sampled_from([None, "garbage", 1, 2, 3]) for k in
                                   ("cr_sync:last_at", "sync_clipster:last_synced_at", "sync_vyro:last_synced_at")}),
})


def build(d: Db, w: dict) -> None:
    d.reset()
    ids = ("cr-1", "cr-2", "clipster-9")
    for cid, spec in zip(ids, w["campaigns"]):
        d.campaign(cid, source="clipster" if cid.startswith("clipster") else "contentrewards", status=spec["status"],
                   min_views=spec["min_views"], cpm_by_platform={"instagram": spec["rate"], "youtube": 2.0})
    for i, c in enumerate(w["clips"]):
        clip_id = f"clip{i}"
        record = {"title": c["title"], "caption_text": c["caption"], "best_platform": c["platform"]}
        d.clip(clip_id, "" if c["warm"] else c["campaign"], c["status"], NOW - timedelta(seconds=c["age"]),
               c["file"], **record)
        if c["warm"]:
            d.warm(clip_id, "ig1")
        if c["held"]:
            d.kv(f"clip_hold:{clip_id}", json.dumps({"ts": iso(NOW), "reason": "owner looks first"}))
    for n, p in enumerate(w["posts"], start=1):
        clip_id = f"clip{p['clip']}"
        url = f"https://www.instagram.com/reel/P{n}/" if p["url"] else ""
        d.post(n, clip_id, p["account"], p["platform"], p["status"], url, p["posted"])
        s = p["sub"]
        if s is not None:
            s = dict(s)
            own = w["clips"][p["clip"]]["campaign"]
            where = s.pop("campaign")
            d.sub(n, own if where == "same" else "" if where == "" else "cr-2", **s)
        for views, ts in p["readings"]:
            d.metric(n, views, ts=ts)
    for key, v in w["sync"].items():
        if v is not None:
            d.kv(key, v if v == "garbage" else iso(NOW - timedelta(hours=v)))


# ---- the rules, stated over the tables ---------------------------------------------------------------------------
def low(x) -> str:
    return "" if x is None else str(x).strip().lower()


def round2(x):
    return round(float(x), 2)


def num(x):
    ok = isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0
    return float(x) if ok else None


def read(s) -> bool:
    """AD2."""
    if s is None:
        return False
    return (s["cr_views"] is not None or s["views_to_min"] is not None or s["rejection_note"] is not None
            or s["payout_status"] not in (None, "") or (num(s["accrued_net_usd"]) or 0) > 0
            or (num(s["paid_usd"]) or 0) > 0)


class Tables:
    def __init__(self, d: Db) -> None:
        from autoclip import db

        self.d = d
        self.posts = d.rows("SELECT * FROM posts")
        self.subs = {r["post_id"]: r for r in d.rows("SELECT * FROM submissions")}
        self.clips = {r["id"]: r for r in d.rows("SELECT * FROM clips")}
        self.warm = {r["clip_id"]: r for r in d.rows("SELECT * FROM warmups")}
        self.campaigns = {}
        for r in d.rows("SELECT id FROM campaigns"):
            self.campaigns[r["id"]] = db.get_campaign(d.conn, r["id"])
        self.readings = {}
        for r in d.rows("SELECT * FROM metrics"):
            at, views = parse(r["ts"]), r["views"]
            if at is not None and isinstance(views, int) and views >= 0:
                self.readings.setdefault(r["post_id"], []).append((at, views))
        for v in self.readings.values():
            v.sort()

    def latest(self, pid):
        got = self.readings.get(pid)
        return got[-1] if got else (None, None)

    def campaign_of_clip(self, p):
        clip = self.clips.get(p["clip_id"])
        return clip["campaign_id"] if clip else None

    def kappa(self, p):
        s = self.subs.get(p["id"])
        return (s or {}).get("campaign_id") or self.campaign_of_clip(p)

    def need(self, p):
        return self.need_of(self.kappa(p), p["platform"], p["id"])

    def said(self, s):
        """AD20: the stored total threshold is independent of the views so far."""
        total = s["views_to_min"] if s else None
        return total if isinstance(total, int) and total > 0 else None

    def need_of(self, cid, platform, pid=None):
        """AD20: need(c, p), for one post when pid is given."""
        from autoclip import campaignstatus, payout

        c = self.campaigns.get(cid)
        if c is None:
            return None
        inputs = dict((c.score_factors or {}).get("inputs") or {})
        stored = dict(inputs.get("min_payout_usd_by_platform") or {})
        stated = campaignstatus.stated_min_payout(self.d.conn, cid)
        factors = {**(c.score_factors or {}), "inputs": {**inputs, "min_payout_usd_by_platform": {**stated, **stored}}}
        base = payout.need(dataclasses.replace(c, score_factors=factors), platform)
        said = self.said(self.subs.get(pid))
        if said is None:
            others = [self.said(s) for q in self.posts if q["platform"] == platform
                      and (s := self.subs.get(q["id"])) is not None and s["campaign_id"] == cid]
            said = min([x for x in others if x is not None], default=None)
        if said is None:
            return base
        rate = payout.country_rate(c, platform)
        if rate is None:
            rate = c.cpm_by_platform.get(platform, c.platform_rates_usd.get(platform))
        if rate and rate > 0 and (platform in stored or platform in stated):
            return base
        return said if base is None else max(said, base)

    def est_usd(self, p):
        """AD7."""
        from autoclip import track

        views = self.latest(p["id"])[1]
        s = self.subs.get(p["id"])
        if views is None:
            return None
        if s is None or s["status"] is None or s["status"] == "rejected" or \
                low(s["cr_status"]) in ("rejected", "missing_on_cr"):
            return 0.0
        c = self.campaigns.get(s["campaign_id"])
        return round2(track.estimate_usd(c, p["platform"], views)) if c else None

    def payable(self, p):
        """AD8 + AD21."""
        from autoclip import payout, unpaid

        clip = self.clips.get(p["clip_id"])
        if clip and clip["campaign_id"] == unpaid.CAMPAIGN_ID and self.subs.get(p["id"]) is None:
            return 0.0
        views, need = self.latest(p["id"])[1], self.need(p)
        if views is None or need is None:
            return None
        rate = payout.country_rate(self.campaigns.get(self.kappa(p)), p["platform"])
        if views < need or rate == 0:
            return 0.0
        return self.est_usd(p)

    def approved_amount(self, s):
        """AD5 net_usd."""
        if s is None or low(s["cr_status"]) != "approved" or not read(s) or num(s["accrued_net_usd"]) is None:
            return None
        return round2(s["accrued_net_usd"])

    def post_order(self):
        rows = sorted(self.posts, key=lambda p: p["id"], reverse=True)
        rows.sort(key=lambda p: (bool(p["posted_at"]), p["posted_at"] or ""), reverse=True)
        return [p["id"] for p in rows]

    def money(self):
        """AD3 and AD4."""
        from autoclip import db

        out, markets = {}, set()
        picks = {
            "approved": [s for s in self.subs.values() if low(s["cr_status"]) == "approved"
                         and low(s["payout_status"]) not in ("complete", "completed", "paid")],
            "pending": [s for s in self.subs.values() if low(s["cr_status"]) == "pending"],
        }
        keys = {"contentrewards": "cr_sync:last_at", "clipster": "sync_clipster:last_synced_at",
                "vyro": "sync_vyro:last_synced_at"}
        times = {m: parse(db.kv_get(self.d.conn, k)) for m, k in keys.items()}
        stars = {}
        for x, rows in picks.items():
            stars[x] = [s for s in rows if read(s) and num(s["accrued_net_usd"]) is not None]
            for s in stars[x]:
                c = self.campaigns.get(s["campaign_id"])
                name = "".join(ch for ch in (c.source if c else "contentrewards").lower() if ch.isalnum())
                markets.add(name)
        if markets:
            got = [times.get(m) for m in markets]
            synced = None if any(t is None for t in got) else min(got)
        else:
            synced = max([t for t in times.values() if t is not None], default=None)
        for x, rows in picks.items():
            out[f"{x}_posts"] = len(rows)
            out[f"{x}_posts_read"] = len(stars[x])
            if stars[x]:
                out[f"{x}_net_usd"] = round2(sum(s["accrued_net_usd"] for s in stars[x]))
            else:
                out[f"{x}_net_usd"] = 0.0 if not rows and synced is not None else None
        out["synced_at"] = synced
        return out


def campaign_key(cid):
    """AD6."""
    return "c_" + hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16] if cid else None
