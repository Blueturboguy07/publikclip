"""Rules AD1 to AD25 of docs/INVARIANTS.md: the numbers the status file publishes for the desktop app.

Written from the rule text and the public functions only. The database is a real one built through the package's
schema; the status is built by `appdata.preview` or by a whole remote tick. See appdatakit.py for the rules stated
over the tables.
"""
from __future__ import annotations

import copy
import faulthandler
import json
import math
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from hypothesis import HealthCheck, Phase, given, seed, settings
from hypothesis import strategies as st

import appdatakit as kit
from appdatakit import NOW, iso, parse, round2
from test_remote import Desk

from autoclip import appdata, campaignstatus, db, exactcaption, loop, payout, remote, unpaid
from autoclip.post import pacing

SEED = 20261224
ESTIMATE_5000 = 13.5  # 5000 views at $3, less the 10% fee track.estimate_usd takes off


def prop(n=25):
    def wrap(fn):
        how = {"phases": [Phase.explicit, Phase.generate]} if os.environ.get("MUTATION_RUN") else {}  # no shrinking there
        return seed(SEED)(settings(max_examples=n, deadline=None, database=None,
                                   suppress_health_check=list(HealthCheck), **how)(fn))
    return wrap


@pytest.fixture
def d(make_env, tmp_path):
    return kit.Db(make_env(accounts=kit.ACCOUNTS), tmp_path)


def by_id(rows, key="id"):
    return {r[key]: r for r in rows}


def both_lists(status):
    return [("posts", e) for e in status["posts"]] + [("recent_posts", e) for e in status["recent_posts"]]


def posts_of(t):
    return {p["id"]: p for p in t.posts}


def small(d, **sub):
    """One published paid post with one reading of 5000 views on a $3 campaign that needs 1000."""
    d.campaign("cr-1", min_views=1000)
    d.clip("clip0", "cr-1", "posted", title="A title")
    d.post(1, "clip0", posted=NOW - timedelta(days=1))
    if sub is not None:
        d.sub(1, **sub)
    d.metric(1, 5000)


def test_ad8_a_reading_that_does_not_exist_still_leaves_the_earnings_fields(d):
    """A view count that is not a number is no reading (AD1, notation). The new fields must still be there."""
    small(d, cr_status="pending")
    d.metric(1, "lots", at=NOW)
    s = d.status()
    assert s["posts"][0]["views"] == 5000
    assert {"est_payable_usd", "est_payable_posts", "views_with_warmups"} <= set(s["earnings"]), s["errors"]


# ---- AD1 ------------------------------------------------------------------------------------------------------------
def capture(d, monkeypatch):
    """The status before and after `add`."""
    seen = {}
    real = appdata.add

    def spy(status, *a):
        seen["before"] = copy.deepcopy(status)
        real(status, *a)
        seen["after"] = status

    monkeypatch.setattr(appdata, "add", spy)
    d.status()
    monkeypatch.setattr(appdata, "add", real)
    return seen["before"], seen["after"]


def unchanged(before, after, path=""):
    if path in (".clips.ready", ".clips.unpostable") or re.fullmatch(r"\.campaigns\[\d+\]\.ready", path):
        return
    assert type(before) is type(after), path
    if isinstance(before, dict):
        for k, v in before.items():
            assert k in after, f"{path}.{k}"
            unchanged(v, after[k], f"{path}.{k}")
    elif isinstance(before, list):
        assert len(before) == len(after), path
        for i, (a, b) in enumerate(zip(before, after)):
            unchanged(a, b, f"{path}[{i}]")
    else:
        assert before == after, path


@prop()
@given(w=kit.worlds)
def test_ad1_property_additive_and_harmless(d, monkeypatch, w):
    kit.build(d, w)
    dump = d.dump()
    before, after = capture(d, monkeypatch)
    unchanged(before, after)
    assert d.dump() == dump
    text = appdata.encode(after)
    assert text.count("\n") <= 1 and '": ' not in text
    assert json.loads(text) == json.loads(json.dumps(after, default=str))


@pytest.mark.parametrize("table, nulls", [
    ("submissions", ["money"]),
    ("posts", ["posts", "accounts", "stored_clips"]),
    ("clips", ["stored_clips"]),
])
def test_ad1_a_missing_table_gives_null_and_nothing_raises(d, table, nulls):
    small(d, cr_status="approved", accrued_net_usd=4.0)
    d.x(f"DROP TABLE {table}")
    s = d.status()
    if table == "submissions":
        assert set(s["money"].values()) == {None}
        nulls = []
    for field in nulls:
        assert s[field] is None, field


@pytest.mark.parametrize("sql", [
    "UPDATE campaigns SET json='{not json'",
    "UPDATE clips SET json='[1,2]'",
    "UPDATE posts SET posted_at='yesterday', post_url=NULL, account_id=NULL",
    "UPDATE metrics SET views='many'",
    "UPDATE submissions SET cr_views='x', accrued_net_usd='x', paid_usd='x', rejection_note=x'ff00'",
    "UPDATE submissions SET cr_status=x'ff', status=x'00'",
    "DELETE FROM campaigns",
    "DELETE FROM clips",
])
def test_ad1_a_broken_row_never_raises(d, sql):
    small(d, cr_status="approved", accrued_net_usd=4.0)
    d.x(sql)
    s = d.status()
    assert s["money"] is not None
    assert [p["id"] for p in s["posts"]] == [1], "the broken post row must still be listed (AD7)"


def test_ad1_a_database_that_cannot_be_copied_gives_null_fields(d):
    dead = sqlite3.connect(":memory:")
    dead.close()
    status = {"schema": 1, "recent_posts": [], "earnings": {}, "campaigns": [], "post_plan": [], "muted": [],
              "clips": {}}
    appdata.add(status, dead, d.env.cfg, NOW, [])
    for field in ("money", "posts", "accounts", "research", "stored_clips"):
        assert status[field] is None, field


def test_ad1_empty_database(d):
    s = d.status()
    assert s["money"] == {"approved_net_usd": None, "approved_posts": 0, "approved_posts_read": 0,
                          "pending_net_usd": None, "pending_posts": 0, "pending_posts_read": 0, "synced_at": None}
    assert s["posts"] == [] and s["stored_clips"] == []
    assert s["research"] == {"references": [], "learned": [], "changes": [], "measure": "views_mean"}
    assert s["needs_you"] == []
    assert s["earnings"]["est_payable_usd"] is None and s["earnings"]["est_payable_posts"] == 0
    assert s["earnings"]["views_with_warmups"] is None
    assert [a["account"] for a in s["accounts"]] == kit.CONFIGURED
    for a in s["accounts"]:
        assert (a["posts"], a["views_read"], a["views"], a["views_at"]) == (0, 0, None, None)
    assert s["posts_omitted"] == 0 and s["stored_clips_omitted"] == 0


# ---- AD2, AD3, AD4 ---------------------------------------------------------------------------------------------------
_amount = st.sampled_from([None, -1.0, 0.0, 0.004, 1.239, 7.5, 250.0, float("inf")])
_sub = st.fixed_dictionaries({
    "cr_status": st.sampled_from([None, "approved", " APPROVED ", "pending", "Pending", "rejected", ""]),
    "payout_status": st.sampled_from([None, "", "Paid", "complete", "completed", "processing"]),
    "accrued_net_usd": _amount, "paid_usd": st.sampled_from([None, 0.0, 2.555]),
    "cr_views": st.sampled_from([None, None, 0, 10]), "views_to_min": st.sampled_from([None, None, 0]),
    "rejection_note": st.sampled_from([None, None, ""]),
    "campaign_id": st.sampled_from(["cr-1", "clipster-9", "vyro-3", "gone", ""]),
})
_times = st.sampled_from([None, "junk", 1, 2, 3])
_money_world = st.tuples(st.lists(_sub, max_size=7), st.tuples(_times, _times, _times))


def build_money(d, w):
    subs, times = w
    d.reset()
    d.campaign("cr-1")
    d.campaign("clipster-9", source="clipster")
    d.campaign("vyro-3", source="vyro")
    d.clip("clip0", "cr-1", "posted")
    for n, s in enumerate(subs, 1):
        s = dict(s)
        d.post(n, "clip0", posted=NOW - timedelta(hours=n))
        d.sub(n, s.pop("campaign_id"), **s)
    for key, v in zip(("cr_sync:last_at", "sync_clipster:last_synced_at", "sync_vyro:last_synced_at"), times):
        if v is not None:
            d.kv(key, v if v == "junk" else iso(NOW - timedelta(hours=v)))


@prop(40)
@given(w=_money_world)
def test_ad2_property_an_unread_row_never_reports_a_default_zero(d, w):
    build_money(d, w)
    t = kit.Tables(d)
    for where, e in both_lists(d.status()):
        s = t.subs[e["id"]]
        if not kit.read(s):
            assert e["net_usd"] is None, (where, s)
            if where == "posts":
                assert e["paid_usd"] is None and e["market_views"] is None, s
        elif where == "posts":
            paid = s["paid_usd"]
            assert e["paid_usd"] == (None if paid is None else round2(paid)), s


@pytest.mark.parametrize("cols, is_read", [
    ({}, False), ({"accrued_net_usd": 0.0, "paid_usd": 0.0}, False), ({"cr_views": 0}, True), ({"views_to_min": 0}, True),
    ({"rejection_note": ""}, True), ({"payout_status": ""}, False), ({"payout_status": "processing"}, True),
    ({"accrued_net_usd": 0.01}, True), ({"paid_usd": 0.01}, True), ({"accrued_gross_usd": 5.0}, False),
])
def test_ad2_what_counts_as_read(d, cols, is_read):
    small(d, cr_status="approved", **cols)
    s = d.status()
    assert s["money"]["approved_posts"] == 1
    assert s["money"]["approved_posts_read"] == (1 if is_read else 0)
    if not is_read:
        assert s["money"]["approved_net_usd"] is None
        assert s["posts"][0]["net_usd"] is None and s["posts"][0]["paid_usd"] is None


def got_money(s):
    m = dict(s["money"])
    m["synced_at"] = parse(m["synced_at"])
    return m


@prop(60)
@given(w=_money_world)
def test_ad3_property_money_totals(d, w):
    build_money(d, w)
    want = kit.Tables(d).money()
    s = d.status()
    got = got_money(s)
    assert set(got) == set(want)
    for k in want:
        if k != "synced_at":
            assert got[k] == want[k] and type(got[k]) is type(want[k]), (k, got, want)
    # the totals agree with the posts they cover
    t = kit.Tables(d)
    nets = [e["net_usd"] for e in s["posts"] if e["net_usd"] is not None
            and kit.low(t.subs[e["id"]]["payout_status"]) not in ("complete", "completed", "paid")]
    assert len(nets) == got["approved_posts_read"]
    if nets:
        assert abs(sum(nets) - got["approved_net_usd"]) <= 0.005 * len(nets)


@prop(60)
@given(w=_money_world)
def test_ad4_property_age_of_the_money(d, w):
    build_money(d, w)
    want = kit.Tables(d).money()["synced_at"]
    assert got_money(d.status())["synced_at"] == want


@pytest.mark.parametrize("campaign, stored, want_hours", [
    ("cr-1", {"cr_sync:last_at": 5, "sync_clipster:last_synced_at": 1}, 5),
    ("clipster-9", {"cr_sync:last_at": 5, "sync_clipster:last_synced_at": 1}, 1),
    ("vyro-3", {"cr_sync:last_at": 5}, None),
    ("gone", {"cr_sync:last_at": 5, "sync_vyro:last_synced_at": 1}, 5),
])
def test_ad4_the_market_of_the_money_decides_its_age(d, campaign, stored, want_hours):
    build_money(d, ([], (None, None, None)))
    d.post(1, "clip0", posted=NOW)
    d.sub(1, campaign, cr_status="approved", accrued_net_usd=2.0)
    for k, h in stored.items():
        d.kv(k, iso(NOW - timedelta(hours=h)))
    want = None if want_hours is None else NOW - timedelta(hours=want_hours)
    assert got_money(d.status())["synced_at"] == want


def test_ad4_old_data_without_sync_times(d):
    small(d, cr_status="approved", accrued_net_usd=4.0)
    s = d.status()
    assert s["money"]["synced_at"] is None and s["money"]["approved_net_usd"] == 4.0
    assert s["money"]["pending_net_usd"] is None, "no sync time: an empty pending set is not known to be 0"


# ---- AD5, AD6 --------------------------------------------------------------------------------------------------------
@prop()
@given(w=kit.worlds)
def test_ad5_property_per_post(d, w):
    kit.build(d, w)
    t = kit.Tables(d)
    posts = posts_of(t)
    for where, e in both_lists(d.status()):
        p = posts[e["id"]]
        s = t.subs.get(p["id"])
        market = kit.low(s["cr_status"]) if s else ""
        want = {
            "net_usd": t.approved_amount(s),
            "market_status": market if market in ("pending", "approved", "rejected", "missing_on_cr") else None,
            "rejection_note": (s["rejection_note"] or None) if s else None,
            "warmup": p["clip_id"] in t.warm,
            "need": t.need(p),
        }
        assert {k: e[k] for k in want} == want, (where, p, s)


def test_ad5_note_is_cleaned_and_cut(d):
    note = "mail owner@example.com file /Users/someone/x.mp4 " + "word " * 100
    small(d, cr_status="rejected", rejection_note=note)
    for _where, e in both_lists(d.status()):
        out = e["rejection_note"]
        assert len(out) <= 300 and "owner@example.com" not in out and "someone" not in out


@prop()
@given(w=kit.worlds)
def test_ad6_property_campaign_key(d, w):
    kit.build(d, w)
    t = kit.Tables(d)
    posts = posts_of(t)
    s = d.status()
    for c in s["campaigns"]:
        assert c["key"] == kit.campaign_key(c["id"])
    for where, e in both_lists(s):
        assert e["campaign_key"] == kit.campaign_key(t.kappa(posts[e["id"]])), where


def test_ad6_keys_are_stable_and_match_their_campaign(d):
    small(d, cr_status="approved")
    s = d.status()
    assert s["campaigns"][0]["key"] == s["posts"][0]["campaign_key"] == kit.campaign_key("cr-1")
    assert re.fullmatch(r"c_[0-9a-f]{16}", s["posts"][0]["campaign_key"])


# ---- AD7, AD8, AD9 ---------------------------------------------------------------------------------------------------
@prop(40)
@given(w=kit.worlds)
def test_ad7_property_all_posts(d, w):
    kit.build(d, w)
    t = kit.Tables(d)
    posts = posts_of(t)
    status = d.status()
    assert [e["id"] for e in status["posts"]] == t.post_order()
    assert [e["id"] for e in status["recent_posts"]] == t.post_order()[:len(status["recent_posts"])]
    entries = by_id(status["posts"])
    for e in status["posts"]:
        p = posts[e["id"]]
        s = t.subs.get(p["id"])
        clip = t.clips.get(p["clip_id"]) or {}
        rec = json.loads(clip.get("json") or "{}")
        camp = t.campaigns.get(clip.get("campaign_id"))
        warm = t.warm.get(p["clip_id"])
        at, views = t.latest(p["id"])
        seen = s is not None and kit.read(s)
        history = [(a, v) for a, v in t.readings.get(p["id"], [])]
        want = {
            "account": p["account_id"], "platform": p["platform"], "status": p["status"], "url": p["post_url"],
            "posted_at": p["posted_at"], "error": p["error"],
            "campaign": f"warm-up: {warm['person']}" if warm else (camp.title if camp else None),
            "submission": s["status"] if s and s["status"] else ("not needed" if warm else "none"),
            "submission_ref": (s["marketplace_ref"] or "") if s else "",
            "min_views": camp.min_views if camp and camp.min_views > 0 else None,
            "views": views,
            "est_usd": t.est_usd(p),
            "paid_usd": round2(s["paid_usd"]) if seen and s["paid_usd"] is not None else None,
            "clip_id": p["clip_id"],
            "title": rec.get("title") or rec.get("caption_text") or None,
            "market_views": s["cr_views"] if seen else None,
            "payout_status": (kit.low(s["payout_status"]) or None) if s else None,
        }
        assert {k: e[k] for k in want} == want, (p, s)
        assert parse(e["views_at"]) == at
        got = None if e["history"] is None else [(parse(h["at"]), h["views"]) for h in e["history"]]
        assert got == (history or None)
    for r in status["recent_posts"]:
        e = entries[r["id"]]
        for k in set(r) & set(e):
            # recent_posts (unchanged) may rest on a reading whose time cannot be parsed; for posts[] there is none
            if r["views_at"] == "yesterday" and k in ("views", "views_at", "est_usd"):
                continue
            assert e[k] == r[k] or (e[k] is None and r[k] in ("", 0, 0.0)), (k, e[k], r[k])


def test_ad7_the_estimate_uses_the_campaign_of_the_submission(d):
    """The clip was made for cr-1 ($3) and submitted to cr-2 ($10)."""
    d.campaign("cr-1", cpm_by_platform={"instagram": 3.0})
    d.campaign("cr-2", cpm_by_platform={"instagram": 10.0})
    d.clip("clip0", "cr-1", "posted")
    d.post(1, "clip0", posted=NOW)
    d.sub(1, "cr-2")
    d.metric(1, 10000)
    from autoclip import track

    want = round2(track.estimate_usd(db.get_campaign(d.conn, "cr-2"), "instagram", 10000))
    assert d.status()["posts"][0]["est_usd"] == want


def test_ad7_title_prefers_the_stored_exact_caption_title(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready", title="A title")
    exactcaption.set(d.conn, "clip0", "the caption #acme @acmepod #ad", "The exact title")
    d.post(1, "clip0", posted=NOW)
    assert d.status()["posts"][0]["title"] == "The exact title"


def test_ad7_recent_posts_are_capped_but_posts_are_not(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "posted")
    for n in range(1, 121):
        d.post(n, "clip0", posted=NOW - timedelta(minutes=n))
    s = d.status()
    assert [p["id"] for p in s["posts"]] == list(range(1, 121))
    assert s["posts_omitted"] == 0


@prop(40)
@given(w=kit.worlds)
def test_ad8_property_payable_estimate(d, w):
    kit.build(d, w)
    t = kit.Tables(d)
    status = d.status()
    posts = posts_of(t)
    for where, e in both_lists(status):
        assert e["est_payable_usd"] == t.payable(posts[e["id"]]), (where, posts[e["id"]], t.subs.get(e["id"]))
    q = [t.payable(p) for p in t.posts if p["post_url"] and p["clip_id"] not in t.warm]
    q = [v for v in q if v is not None]
    assert status["earnings"]["est_payable_posts"] == len(q)
    assert status["earnings"]["est_payable_usd"] == (round2(sum(q)) if q else None)


@pytest.mark.parametrize("views, rate, sub, want", [
    (999, 3.0, "submitted", 0.0), (1000, 3.0, "submitted", 3.0), (5000, 3.0, "submitted", 15.0),
    (5000, 3.0, "rejected", 0.0), (5000, 3.0, None, 0.0), (None, 3.0, "submitted", None),
])
def test_ad8_cases(d, views, rate, sub, want):
    d.campaign("cr-1", min_views=1000, cpm_by_platform={"instagram": rate})
    d.clip("clip0", "cr-1", "posted")
    d.post(1, "clip0", posted=NOW)
    if sub:
        d.sub(1, "cr-1", status=sub)
    if views is not None:
        d.metric(1, views)
    from autoclip import track

    if want:
        want = round2(track.estimate_usd(db.get_campaign(d.conn, "cr-1"), "instagram", views))
    s = d.status()
    assert s["posts"][0]["est_payable_usd"] == want
    assert s["earnings"]["est_payable_usd"] == want
    assert s["earnings"]["est_payable_posts"] == (0 if want is None else 1)


@prop()
@given(w=kit.worlds)
def test_ad9_property_what_is_not_stored_is_null(d, w):
    kit.build(d, w)
    s = d.status()
    for e in s["posts"]:
        assert (e["job_id"], e["clip_index"], e["thumb_url"]) == (None, None, None)
    for e in s["recent_posts"]:
        assert [e.get(k) for k in ("job_id", "clip_index", "thumb_url")] == [None, None, None]


def test_ad9_even_when_the_clip_record_holds_them(d):
    small(d, cr_status="pending")
    d.x("UPDATE clips SET json=?", (json.dumps({"job_id": "j1", "clip_index": 2, "thumb_url": "https://x.com/a"}),))
    e = d.status()["posts"][0]
    assert (e["job_id"], e["clip_index"], e["thumb_url"]) == ("j1", 2, None)


# ---- AD10, AD18 ------------------------------------------------------------------------------------------------------
def account_rows(t):
    others = sorted({p["account_id"] for p in t.posts} - set(kit.CONFIGURED))
    out = []
    for a in kit.CONFIGURED + others:
        mine = [p for p in t.posts if p["account_id"] == a and p["post_url"]]
        got = [t.latest(p["id"]) for p in mine]
        got = [(at, v) for at, v in got if v is not None]
        out.append((a, len(mine), len(got), sum(v for _a, v in got) if got else None,
                    max(at for at, _v in got) if got else None))
    return out


def got_accounts(s):
    return [(a["account"], a["posts"], a["views_read"], a["views"], parse(a["views_at"])) for a in s["accounts"]]


@prop(40)
@given(w=kit.worlds)
def test_ad10_property_accounts(d, w):
    kit.build(d, w)
    assert got_accounts(d.status()) == account_rows(kit.Tables(d))


@pytest.mark.parametrize("platform, handle, channel, want_handle, want_url", [
    ("youtube", "@my.channel", None, "my.channel", "https://www.youtube.com/@my.channel"),
    ("youtube", None, "UC" + "x" * 22, None, "https://www.youtube.com/channel/UC" + "x" * 22),
    ("youtube", None, "UC" + "x" * 21, None, None),
    ("youtube", "bad handle", None, None, None),
    ("instagram", "a_b-1", None, "a_b-1", "https://www.instagram.com/a_b-1/"),
    ("instagram", None, "UC" + "x" * 22, None, None),
    ("tiktok", "@tt", None, "tt", "https://www.tiktok.com/@tt"),
    ("instagram", "x" * 61, None, None, None),
    ("instagram", "a/../b", None, None, None),
])
def test_ad10_handle_and_address(make_env, tmp_path, platform, handle, channel, want_handle, want_url):
    acct = {"id": "a1", "platform": platform, "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00"}
    if handle is not None:
        acct["handle"] = handle
    if channel is not None:
        acct["channel_id"] = channel
    db_ = kit.Db(make_env(accounts=[acct]), tmp_path)
    a = db_.status()["accounts"][0]
    assert (a["handle"], a["url"]) == (want_handle, want_url)


@prop()
@given(w=kit.worlds)
def test_ad18_property_views_with_warmups(d, w):
    kit.build(d, w)
    s = d.status()
    views = [row[3] for row in account_rows(kit.Tables(d)) if row[3] is not None]
    assert s["earnings"]["views_with_warmups"] == (sum(views) if views else None)


def test_ad18_warmup_views_count_here_and_not_in_views(d):
    small(d, cr_status="pending")
    d.clip("w", "", "posted")
    d.warm("w")
    d.post(2, "w", posted=NOW)
    d.metric(2, 700)
    s = d.status()
    assert s["earnings"]["views_with_warmups"] == 5700 and s["earnings"]["views"] == 5000


# ---- AD11 ------------------------------------------------------------------------------------------------------------
def copy_of(conn):
    c = sqlite3.connect(":memory:")
    conn.backup(c)
    c.row_factory = sqlite3.Row
    return c


def pacing_keys(conn):
    return conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'pacing:%'").fetchone()[0]


def plan_entries(s):
    return {e["account"]: e for e in s["post_plan"]}


_wait = st.one_of(st.none(), st.integers(-3600, 90000))


@prop()
@given(prepared=st.booleans(), cooldown=_wait, retry=_wait, unknown=st.booleans(), paused=st.booleans(),
       done=st.integers(0, 3), at=st.integers(0, 86399))
def test_ad11_property_next_slot(d, prepared, cooldown, retry, unknown, paused, done, at):
    now = NOW + timedelta(seconds=at)
    d.reset()
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready")
    d.clip("old", "cr-1", "posted")
    for n in range(done):
        d.post(10 + n, "old", posted=now - timedelta(minutes=5 + n * 40))
    if unknown:
        d.post(1, "old", status="unknown", url="", posted=now - timedelta(hours=1))
    if prepared:
        for a in ("ig1", "yt1", "off1"):
            pacing.explain_next_slot(d.conn, d.env.cfg, a, now)
        d.conn.commit()
    for key, secs in (("cooldown", cooldown), ("retry_after", retry)):
        if secs is not None:
            d.kv(f"{key}:ig1", iso(now + timedelta(seconds=secs)))
    flag = d.env.home / "PAUSE"
    flag.unlink(missing_ok=True)
    if paused:
        flag.write_text("")
    try:
        dump = d.dump()
        first, second = d.status(now), d.status(now)
        assert d.dump() == dump
        a, b = plan_entries(first), plan_entries(second)
        assert {k: v["next_slot_at"] for k, v in a.items()} == {k: v["next_slot_at"] for k, v in b.items()}
        for acct, e in a.items():
            got = parse(e["next_slot_at"])
            probe = copy_of(d.conn)
            keys = pacing_keys(probe)
            slot, _why = pacing.explain_next_slot(probe, d.env.cfg, acct, now)
            drew = pacing_keys(probe) != keys
            if paused or acct == "off1" or (unknown and acct == "ig1") or slot is None or drew:
                assert got is None, (acct, e)
                continue
            if got is None:
                continue  # a used up or not yet drawn day plan; covered by the examples
            floor = slot.astimezone(timezone.utc)
            for key in ("cooldown", "retry_after"):
                t = db.kv_time(d.conn, f"{key}:{acct}")
                floor = max(floor, t) if t else floor
            assert got >= floor.replace(microsecond=0), (acct, got, floor)
    finally:
        flag.unlink(missing_ok=True)


def test_ad11_no_plan_yet_is_null_and_a_later_cooldown_is_named(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready")
    slot, _why = pacing.explain_next_slot(d.conn, d.env.cfg, "ig1", NOW)
    d.conn.commit()
    assert slot == NOW
    assert plan_entries(d.status())["ig1"]["next_slot_at"] is None, "the day plan not drawn yet may hold it back"
    until = NOW + timedelta(days=3, hours=1)
    d.kv("cooldown:ig1", iso(until))
    assert parse(plan_entries(d.status())["ig1"]["next_slot_at"]) == until
    d.kv("retry_after:ig1", iso(until + timedelta(hours=2)))
    assert parse(plan_entries(d.status())["ig1"]["next_slot_at"]) == until + timedelta(hours=2)


def test_ad11_a_fresh_database_names_the_same_time_twice_and_stores_nothing(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready")
    dump = d.dump()
    one = [e["next_slot_at"] for e in d.status()["post_plan"]]
    two = [e["next_slot_at"] for e in d.status()["post_plan"]]
    assert one == two and d.dump() == dump


# ---- AD12 ------------------------------------------------------------------------------------------------------------
HOSTS = ("contentrewards.com", "clipster.com", "vyro.com")
SECRET = {"token", "key", "sig", "signature", "code", "access_token", "session", "sessionid", "sid", "fb_dtsg", "lsd",
          "password", "passwd", "secret", "cookie", "email"}


def safe(u, hosts):
    if not isinstance(u, str) or not u or len(u) > 600 or any(not 33 <= ord(c) <= 126 for c in u):
        return None
    parts = urlsplit(u)
    try:
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.username is not None or parts.password is not None or port not in (None, 443):
        return None
    if not any(host == h or host.endswith("." + h) for h in hosts):
        return None
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        k = k.lower()
        if k in SECRET or k.startswith(("csrf", "auth")):
            return None
        if "/Users/" in v or "/home/" in v:
            return None
    if re.search(r"[^/\s@?=&#]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}", u.replace("%40", "@")):
        return None
    out = u.split("#")[0]
    if port == 443:
        head, netloc, tail = out.partition(parts.netloc)
        out = head + netloc.removesuffix(":443") + tail
    return out


_urls = st.builds(
    lambda scheme, user, host, port, path, query, frag: f"{scheme}://{user}{host}{port}{path}{query}{frag}",
    st.sampled_from(["https", "https", "http"]), st.sampled_from(["", "", "bob@", "a:b@"]),
    st.sampled_from(["www.contentrewards.com", "contentrewards.com", "clipster.com", "app.vyro.com",
                     "evilclipster.com", "clipster.com.evil.net", "youtube.com"]),
    st.sampled_from(["", "", ":443", ":8443"]),
    st.sampled_from(["/c/1", "/campaign/0f8fad5b-d9cb-469f-a165-70867728950e", "/a b", "/é", "/c/" + "a" * 600,
                     "/mail/x@y.com"]),
    st.sampled_from(["", "", "?ref=1", "?token=1", "?Key=1", "?csrf_x=1", "?authuser=0", "?e=a%40b.com",
                     "?p=/Users/bob/x", "?page=2&sig=3"]),
    st.sampled_from(["", "#top"]))


@prop(120)
@given(url=_urls)
def test_ad12_property_only_safe_addresses_are_published(d, url):
    d.reset()
    d.campaign("cr-1", url=url)
    assert d.status()["campaigns"][0]["url"] == safe(url, HOSTS), url


def test_ad12_the_default_port_is_dropped_from_the_address(d):
    url = "https://www.contentrewards.com:443/c/1#top"
    d.campaign("cr-1", url=url)
    assert d.status()["campaigns"][0]["url"] == "https://www.contentrewards.com/c/1"


_camp = st.fixed_dictionaries({
    "source": st.sampled_from(["contentrewards", "Content Rewards", "clipster", "vyro"]),
    "status": st.sampled_from(["open", "picked", "joined", "gated", "done", "rejected"]),
    "reading": st.sampled_from([None, (True, ""), (False, ""), (False, "budget used up for bob@example.com")]),
    "flag": st.sampled_from([None, "", "paused by the site"]),
    "gates": st.sampled_from([None, [], ["low rate"], ["low rate", "topic"]]),
    "total": st.sampled_from([None, -1.0, 0.0, 100.129, float("inf")]),
    "ends": st.sampled_from([None, "", "junk", "2027-01-02T03:04:05+00:00", "2027-01-02T03:04:05+05:00"]),
    "tail": st.sampled_from(["abc", "9f8e7d6c5b4a39281706f5e4d3c2b1a0ffeeddcc", "a b", "x" * 81]),
})


@prop(60)
@given(specs=st.lists(_camp, min_size=1, max_size=3))
def test_ad12_property_campaigns(d, specs):
    d.reset()
    ids = {}
    for i, c in enumerate(specs):
        src = c["source"]
        prefix = src + "-" if src in ("clipster", "vyro") else ""
        cid = f"{prefix}{i}{c['tail']}"
        ids[cid] = c
        factors = {} if c["gates"] is None else {"gate_reasons": c["gates"]}
        d.campaign(cid, source=src, status=c["status"], budget_total=c["total"], budget_spent=c["total"],
                   ends_at=c["ends"], score_factors=factors, url=f"https://www.contentrewards.com/c/{i}")
        d.clip(f"clip{i}", cid, "ready")
        if c["reading"] is not None:
            campaignstatus.record(d.conn, cid, campaignstatus.Reading(*c["reading"], NOW - timedelta(hours=1)))
        if c["flag"] is not None:
            db.set_paused_flag(d.conn, cid, c["flag"], NOW - timedelta(hours=2))
    d.conn.commit()
    keys = {kit.campaign_key(c): c for c in ids}
    for e in d.status()["campaigns"]:
        assert e["key"] in keys, e
        cid = keys[e["key"]]
        spec, c = ids[cid], db.get_campaign(d.conn, cid)
        cr = re.sub(r"[^a-z0-9]", "", spec["source"].lower()) == "contentrewards"
        known = cr and (spec["reading"] is not None or (c.status == "joined" and spec["flag"] is not None))
        reason = loop.campaign_paused(d.conn, c, NOW)
        assert e["paused"] == (None if not known else reason is not None), spec
        if e["paused"] is True:
            assert e["paused_why"] and len(e["paused_why"]) <= 150 and "bob@" not in e["paused_why"]
        else:
            assert e["paused_why"] is None
        assert e["closed"] == (c.status not in ("open", "picked", "joined", "gated"))
        gates = spec["gates"]
        assert e["gated_why"] == (", ".join(gates) if c.status == "gated" and gates else None)
        market = cid
        for p in ("clipster", "vyro"):
            if spec["source"] == p and cid.startswith(p + "-"):
                market = cid[len(p) + 1:]
        assert e["market_id"] == (market if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", market) else None)
        assert e["need"] == payout.needs(c)
        assert e["key"] == kit.campaign_key(cid)
        money = spec["total"]
        money = round2(money) if money is not None and math.isfinite(money) and money >= 0 else None
        assert (e["budget_total"], e["budget_spent"]) == (money, money), spec
        ends = parse(spec["ends"])
        assert parse(e["ends_at"]) == ends
        if ends:
            assert parse(e["ends_at"]).utcoffset() == timedelta(0), "times are UTC"


# ---- AD13 ------------------------------------------------------------------------------------------------------------
VIDEO = ("youtube.com", "youtu.be", "instagram.com", "tiktok.com", "x.com", "twitter.com")
PICTURE = ("ytimg.com", "ggpht.com", "cdninstagram.com", "fbcdn.net", "tiktokcdn.com", "tiktokcdn-us.com")
_ref = st.fixed_dictionaries({
    "kind": st.sampled_from(["reference", "reference", "reference", "source"]),
    "url": st.sampled_from(["https://www.youtube.com/watch?v=abc", "https://youtu.be/abc", "https://x.com/a/status/1",
                            "http://youtube.com/watch?v=abc", "https://evil.com/v", "https://youtube.com/w?token=1"]),
    "thumb": st.sampled_from(["", "https://i.ytimg.com/vi/a/0.jpg", "https://evil.com/a.jpg",
                              "https://scontent.cdninstagram.com/a.jpg"]),
    "score": st.sampled_from([0.0, 1.5, 9.0]),
    "age": st.integers(0, 5),
    "title": st.sampled_from(["T", "mail bob@example.com", "/Users/bob/secret.mp4", "see /home/bob/x"]),
})


def add_ref(d, n, r, metrics=None):
    d.x("INSERT INTO research_suggestions(id,campaign_id,kind,source_url,platform,title,channel_name,thumbnail,score,"
        "reason,metrics_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"r{n}", "cr-1", r["kind"], r["url"] + ("&" if "?" in r["url"] else "?") + f"n={n}", "youtube", r["title"],
         "chan " + r["title"], r["thumb"], r["score"], "why " + r["title"],
         json.dumps(metrics or {"views": 5, "note": r["title"], "token": "s3cr3t"}), "new",
         iso(NOW - timedelta(days=r["age"])), iso(NOW)))


@prop(40)
@given(refs=st.lists(_ref, max_size=8))
def test_ad13_property_references(d, refs):
    d.reset()
    for n, r in enumerate(refs):
        add_ref(d, n, r)
    got = d.status()["research"]["references"]
    rows = d.rows("SELECT * FROM research_suggestions")
    want = [r for r in rows if r["kind"] == "reference" and safe(r["source_url"], VIDEO)]
    want.sort(key=lambda r: (r["created_at"], r["score"]), reverse=True)
    assert sorted(g["url"] for g in got) == sorted(safe(r["source_url"], VIDEO) for r in want)
    assert [(parse(g["created_at"]), g["score"]) for g in got] == [(parse(r["created_at"]), r["score"]) for r in want]
    by_url = {safe(r["source_url"], VIDEO): r for r in want}
    for g in got:
        r = by_url[g["url"]]
        assert set(g) == {"url", "title", "channel", "platform", "thumbnail", "score", "reason", "metrics", "status",
                          "stale", "created_at"}
        assert g["thumbnail"] == safe(r["thumbnail"], PICTURE)
        assert "token" not in g["metrics"] and g["metrics"]["views"] == 5
        text = json.dumps(g)
        assert "bob@example.com" not in text and "/Users/bob" not in text and "/home/bob" not in text
        assert "s3cr3t" not in text


def test_ad13_limits_and_order(d):
    for n in range(105):
        add_ref(d, n, {"kind": "reference", "url": "https://youtu.be/a", "thumb": "", "score": float(n), "age": 0,
                       "title": "t"})
    for n in range(205):
        d.x("INSERT INTO learn_arms(dimension,arm,n,value_mean_usd,share,updated_at) VALUES(?,?,?,?,?,?)",
            ("hook", f"a{n:03}", n, None, 0.1, iso(NOW)))
    for n in range(55):
        d.x("INSERT INTO learn_changes(ts,dimension,line,n_obs) VALUES(?,?,?,?)",
            (iso(NOW - timedelta(minutes=n)), "hook", f"line {n}", n))
    r = d.status()["research"]
    assert [g["score"] for g in r["references"]] == [float(n) for n in range(104, 4, -1)]
    assert len(r["learned"]) == 200 and set(r["learned"][0]) == {"dimension", "arm", "n", "views_mean", "value_mean_usd",
                                                                 "share", "updated_at"}
    assert r["learned"][0]["views_mean"] is None and r["measure"] == "views_mean"
    assert r["learned"][0]["value_mean_usd"] is None
    assert [c["line"] for c in r["changes"]] == [f"line {n}" for n in range(50)]
    assert set(r["changes"][0]) == {"ts", "dimension", "line", "n_obs"}


def test_ad13_a_missing_table_is_null_and_the_others_stay(d):
    d.x("DROP TABLE learn_arms")
    r = d.status()["research"]
    assert r["learned"] is None and r["references"] == [] and r["changes"] == []


# ---- AD14 ------------------------------------------------------------------------------------------------------------
def size(status):
    return len(appdata.encode(status).encode("utf-8"))


_history = st.lists(st.integers(0, 3), max_size=30).map(
    lambda v: [{"at": iso(NOW + timedelta(hours=i)), "views": x} for i, x in enumerate(v)] or None)
_sized = st.lists(st.tuples(_history, st.integers(0, 40)), max_size=25)


@prop(150)
@given(rows=_sized, limit=st.integers(100, 6000))
def test_ad14_property_the_text_fits(rows, limit):
    status = {"schema": 1, "keep": "x" * 50,
              "posts": [{"id": i, "history": h, "title": "t" * n} for i, (h, n) in enumerate(rows)]}
    was = copy.deepcopy(status)
    floor = size({**was, "posts": [], "posts_omitted": len(rows)})
    over = size({**was, "posts_omitted": 0}) > limit
    appdata.fit(status, limit)
    out, total = status["posts"], len(rows)
    if floor <= limit:
        assert size(status) <= limit
    assert [p["id"] for p in out] == list(range(len(out))), "a prefix of the newest-first order"
    assert status["posts_omitted"] == total - len(out)
    assert status["keep"] == was["keep"]
    for p in out:
        orig = was["posts"][p["id"]]["history"]
        h = p["history"]
        assert p["title"] == was["posts"][p["id"]]["title"]
        if h is None:
            continue
        it = iter(orig)
        assert all(x in it for x in h), "points are kept in order"
        assert h[-1] == orig[-1]
        if len(h) > 1:
            assert h[0] == orig[0]
        if not over:
            assert h == orig or len(orig) > 2
    if total and len(out) < total:
        assert all(p["history"] is None for p in out), "histories go first, then posts"
        one_more = copy.deepcopy(was)
        one_more["posts"] = [{**p, "history": None} for p in was["posts"][: len(out) + 1]]
        one_more["posts_omitted"] = total - len(out) - 1
        assert size(one_more) > limit, "no more posts dropped than needed"


def test_ad14_flat_points_go_before_others():
    pts = [{"at": iso(NOW + timedelta(hours=i)), "views": v} for i, v in enumerate([1, 1, 1, 1, 1, 2, 3, 4])]
    status = {"posts": [{"id": 1, "history": pts}]}
    full = size({**status, "posts_omitted": 0})
    appdata.fit(status, full - 40)
    assert [p["views"] for p in status["posts"][0]["history"]] == [1, 1, 2, 3, 4]


@pytest.mark.parametrize("cap", [48, 24, 12, 6, 2])
def test_ad14_the_largest_cap_that_fits_is_used(cap):
    pts = [{"at": iso(NOW + timedelta(hours=i)), "views": i} for i in range(300)]
    status = {"posts": [{"id": i, "history": list(pts)} for i in range(3)]}
    roomy = {"posts": [{"id": i, "history": pts[-cap:]} for i in range(3)], "posts_omitted": 0}
    appdata.fit(status, size(roomy) + 5)
    for p in status["posts"]:
        h = p["history"]
        assert len(h) == cap and h[0] == pts[0] and h[-1] == pts[-1]
        steps = [b["views"] - a["views"] for a, b in zip(h, h[1:])]
        assert max(steps) - min(steps) <= 1, "evenly spaced"


def test_ad14_a_large_real_database_stays_under_a_megabyte_and_totals_cover_all(d):
    d.campaign("cr-1", min_views=1)
    d.clip("clip0", "cr-1", "posted", title="T" * 150)
    n = 2500
    for i in range(1, n + 1):
        d.conn.execute("INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status,post_url,error,"
                       "posted_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (i, "clip0", "ig1", "instagram", f"k{i}", "published",
                        f"https://www.instagram.com/reel/P{i}/", "", iso(NOW - timedelta(minutes=i))))
        d.conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES(?,?,?,0,0,'t')",
                       (i, iso(NOW), 10))
    d.conn.commit()
    s = d.status()
    assert size(s) <= 1_000_000
    assert s["posts_omitted"] > 0 and s["posts_omitted"] == n - len(s["posts"])
    assert [p["id"] for p in s["posts"]] == list(range(1, len(s["posts"]) + 1))
    assert s["accounts"][0]["posts"] == n and s["accounts"][0]["views"] == 10 * n
    assert s["earnings"]["est_payable_posts"] == n and s["earnings"]["views_with_warmups"] == 10 * n


# ---- AD15, AD17 ------------------------------------------------------------------------------------------------------
def clip_states(d, t, now=NOW):
    """AD15: {clip id: state} of every listed clip."""
    gone = {p["clip_id"] for p in t.posts if p["status"] in ("published", "unknown", "pending", "lost")}
    out = {}
    for cid, c in t.clips.items():
        if cid in gone:
            continue
        st_ = c["status"]
        camp = t.campaigns.get(c["campaign_id"])
        has_file = bool(c["path"]) and __import__("pathlib").Path(c["path"]).is_file()
        if st_ in ("excluded", "failed"):
            if not has_file:
                continue
            if st_ == "excluded" and db.kv_get(d.conn, f"clip_hold:{cid}") is not None:
                out[cid] = "held"
            else:
                out[cid] = "blocked"
        elif st_ != "ready":
            continue
        elif cid in t.warm:
            out[cid] = "held" if db.kv_get(d.conn, f"warmup:hold:{t.warm[cid]['account_id']}") else "ready"
        elif camp is None or camp.status not in ("open", "picked", "joined") or loop.campaign_block(d.conn, camp, now) \
                or loop.campaign_paused(d.conn, camp, now) is not None:
            out[cid] = "blocked"
        else:
            out[cid] = "ready"
    return out


def check_stored(d, status):
    t = kit.Tables(d)
    want = clip_states(d, t)
    rows = status["stored_clips"]
    assert {r["clip_id"]: r["state"] for r in rows} == want
    assert len(rows) == len(want) and status["stored_clips_omitted"] == 0
    named = {e["clip"]: e["account"] for e in status["post_plan"] if e.get("clip")}
    platforms = {a["id"]: a["platform"] for a in kit.ACCOUNTS}
    for r in rows:
        c = t.clips[r["clip_id"]]
        warm = t.warm.get(c["id"])
        rec = json.loads(c["json"])
        account = warm["account_id"] if warm else named.get(c["id"])
        assert r["account"] == account
        assert r["platform"] == (platforms.get(account) or rec.get("best_platform") or None)
        assert r["title"] == (rec.get("title") or rec.get("caption_text") or None)
        assert r["warmup"] is (warm is not None)
        assert parse(r["made_at"]) == parse(c["created_at"])
        assert (r["job_id"], r["clip_index"], r["thumb_url"]) == (None, None, None)
        camp = t.campaigns.get(c["campaign_id"])
        if camp:
            assert r["campaign_key"] == kit.campaign_key(c["campaign_id"])
        if r["state"] == "ready":
            assert r["why"] is None
        if r["state"] == "held":
            assert r["why"]
            if c["status"] == "excluded":
                assert r["why"].startswith("Held by hand") and "owner looks first" in r["why"]
    order = [("ready", "held", "blocked").index(r["state"]) for r in rows]
    assert order == sorted(order)
    for state in ("ready", "held", "blocked"):
        made = [r["made_at"] for r in rows if r["state"] == state]
        assert made == sorted(made, reverse=True)
    return rows


@prop(40)
@given(w=kit.worlds, warm_hold=st.booleans())
def test_ad15_property_stored_clips(d, w, warm_hold):
    kit.build(d, w)
    if warm_hold:
        d.kv("warmup:hold:ig1", "checking")
    check_stored(d, d.status())


@prop(40)
@given(w=kit.worlds, warm_hold=st.booleans())
def test_ad17_property_ready_clips_agree(d, w, warm_hold):
    kit.build(d, w)
    if warm_hold:
        d.kv("warmup:hold:ig1", "checking")
    s = d.status()
    ready = sum(v == "ready" for v in clip_states(d, kit.Tables(d)).values())
    assert s["clips"]["ready"] == ready
    assert s["clips"]["unpostable"] == max(0, s["clips"]["by_status"].get("ready", 0) - ready)


def test_ad15_one_clip_of_each_state(d):
    d.campaign("cr-1")
    d.campaign("cr-2", status="done")
    d.clip("ready", "cr-1")
    d.clip("posted-already", "cr-1")
    d.post(1, "posted-already", status="pending", url="", posted=NOW)
    d.clip("safe-fail", "cr-1")
    d.post(2, "safe-fail", status="failed_safe", url="", posted=NOW)
    d.clip("held", "cr-1", "excluded")
    d.kv("clip_hold:held", json.dumps({"ts": iso(NOW), "reason": "owner looks first"}))
    d.clip("held-no-file", "cr-1", "excluded", file=False)
    d.kv("clip_hold:held-no-file", json.dumps({"reason": "x"}))
    d.clip("failed", "cr-1", "failed")
    d.clip("failed-no-file", "cr-1", "failed", file=False)
    d.clip("excluded", "cr-1", "excluded")
    d.clip("posting", "cr-1", "posting")
    d.clip("done-campaign", "cr-2")
    d.clip("no-campaign", "nowhere")
    rows = by_id(check_stored(d, d.status()), "clip_id")
    assert {k: v["state"] for k, v in rows.items()} == {
        "ready": "ready", "safe-fail": "ready", "held": "held", "failed": "blocked", "excluded": "blocked",
        "done-campaign": "blocked", "no-campaign": "blocked"}
    assert rows["excluded"]["why"] is None, "no stored reason"
    assert rows["done-campaign"]["why"] and rows["no-campaign"]["why"]


def test_ad15_only_200_are_listed_and_ad17_counts_all(d):
    d.campaign("cr-1")
    for i in range(205):
        d.clip(f"c{i:03}", "cr-1", "ready", NOW - timedelta(minutes=i))
    s = d.status()
    assert len(s["stored_clips"]) == 200 and s["stored_clips_omitted"] == 5
    assert [r["clip_id"] for r in s["stored_clips"]] == [f"c{i:03}" for i in range(200)]
    assert s["clips"]["ready"] == 205 and s["clips"]["unpostable"] == 0


def test_ad17_unreadable_posts_keeps_the_counts(d, monkeypatch):
    d.campaign("cr-1")
    d.clip("a", "cr-1")
    d.x("DROP TABLE posts")
    before, after = capture(d, monkeypatch)
    assert after["stored_clips"] is None
    for k in ("ready", "unpostable"):
        assert after["clips"].get(k) == before["clips"].get(k)


# ---- AD16 ------------------------------------------------------------------------------------------------------------
STATUSES = ["needs_owner", "muted", "fixing", "ready", "fix_failed", "promoted", "open", "weird"]
FIXED_TEXT = {"muted": "the fault is repaired", "fixing": "the repair that is being made is installed",
              "ready": "the repair is installed", "promoted": "the repair is installed",
              "fix_failed": "another repair attempt works"}


def stop_want(d, sig, status, t, auto):
    hand_rule = getattr(__import__("autoclip.selfheal", fromlist=["x"]), "hand_stop", None)
    if t is None:
        on_purpose = None
    elif hand_rule:
        on_purpose = bool(hand_rule(d.conn, sig, t, NOW))
    else:
        on_purpose = t > NOW + timedelta(hours=1)
    if hand_rule and on_purpose:
        return on_purpose, "its end time comes, or someone lifts it by hand", t
    if status == "needs_owner" and auto:
        return on_purpose, "someone lifts it by hand, or a day has passed since the last automatic tries", None
    if status == "needs_owner" and t is not None:
        return on_purpose, "new bot code is installed, or at the latest at its end time", t + timedelta(hours=6)
    if status == "needs_owner":
        return on_purpose, "new bot code is installed, or a few hours have passed", None
    return on_purpose, FIXED_TEXT.get(status), None


@prop(100)
@given(status=st.sampled_from(STATUSES),
       offset=st.one_of(st.none(), st.sampled_from([3599, 3600, 3601]), st.integers(-400000, 4000000)),
       auto=st.booleans(), bad=st.booleans())
def test_ad16_property_stops(d, status, offset, auto, bad):
    t = None if offset is None else NOW + timedelta(seconds=offset)
    raw = ("junk" if bad else None) if t is None else iso(t)
    entry = {"sig": "s1", "lane": "render", "status": status, "count": 3, "muted_at": raw, "error": "Error: x"}
    if auto:
        entry["auto_unmute"] = {"tries": 1}
    out = {"muted": [entry], "post_plan": [], "campaigns": [], "recent_posts": []}
    d.reset()
    appdata.add(out, d.conn, d.env.cfg, NOW, [])
    e = out["muted"][0]
    on_purpose, until, at = stop_want(d, "s1", status, t, auto)
    assert (e["on_purpose"], e["until"], parse(e["until_at"])) == (on_purpose, until, at)
    assert e["until"] is None or not re.search(r"\d", e["until"])


def test_ad16_a_hand_stop_in_a_real_tick(make_env, tmp_path, monkeypatch):
    env = make_env()
    desk = Desk(env, tmp_path, monkeypatch)
    end = datetime(2027, 1, 15, tzinfo=timezone.utc)
    desk.mute("abc123", status="needs_owner", now=NOW, age=NOW - end)
    e = desk.tick()["muted"][0]
    assert e["on_purpose"] is True and e["until"] and parse(e["until_at"]) >= end


@prop()
@given(w=kit.worlds)
def test_ad16_property_clip_title(d, w):
    kit.build(d, w)
    t = kit.Tables(d)
    for e in d.status()["post_plan"]:
        want = None
        if e["action"] == "would_post" and e["clip"]:
            rec = json.loads(t.clips[e["clip"]]["json"])
            want = rec.get("title") or rec.get("caption_text") or None
        assert e["clip_title"] == want, e


# ---- whole tick ------------------------------------------------------------------------------------------------------
def test_ad1_the_published_status_file_of_a_tick_carries_the_fields(make_env, tmp_path, monkeypatch):
    env = make_env(accounts=kit.ACCOUNTS)
    desk = Desk(env, tmp_path, monkeypatch)
    d = kit.Db(env, tmp_path)
    small(d, cr_status="approved", accrued_net_usd=4.0)
    out = desk.tick()
    on_disk = json.loads(desk.status_file.read_text(encoding="utf-8"))
    for s in (out, on_disk):
        assert s["money"]["approved_net_usd"] == 4.0
        assert s["posts"][0]["est_payable_usd"] == s["posts"][0]["est_usd"] == ESTIMATE_5000
        assert s["accounts"][0]["views"] == 5000
        assert s["stored_clips"] == [] and s["campaigns"][0]["key"] == kit.campaign_key("cr-1")
    sent = []

    def git(args, cwd):
        """Keeps the text of status.json as the publish step leaves it for the push."""
        if args[0] == "push":
            sent.append((Path(cwd) / "status.json").read_text(encoding="utf-8"))
        return 0, "https://example.invalid/ops.git\n", ""

    ok, note = remote.publish_status(out, tmp_path, git)
    assert ok, note
    text = sent[0]
    assert text.count("\n") <= 1 and '": ' not in text, "compact JSON"
    assert json.loads(text) == json.loads(json.dumps(out, default=str))


def test_ad4_with_two_markets_the_older_sync_dates_the_money(d):
    build_money(d, ([], (None, None, None)))
    for n, cid in ((1, "cr-1"), (2, "clipster-9")):
        d.post(n, "clip0", posted=NOW)
        d.sub(n, cid, cr_status="approved", accrued_net_usd=2.0)
    d.kv("cr_sync:last_at", iso(NOW - timedelta(hours=5)))
    d.kv("sync_clipster:last_synced_at", iso(NOW - timedelta(hours=1)))
    assert got_money(d.status())["synced_at"] == NOW - timedelta(hours=5)


def test_ad8_below_what_the_campaign_needs_nothing_is_payable(d):
    """The campaign needs 2000 views although its min_views says 1000 (RS10): 1500 views pay nothing yet."""
    d.campaign("cr-1", min_views=1000, score_factors={"inputs": {"min_clip_views": 2000}})
    d.clip("clip0", "cr-1", "posted")
    d.post(1, "clip0", posted=NOW)
    d.sub(1, "cr-1")
    d.metric(1, 1500)
    s = d.status()
    assert s["posts"][0]["need"] == 2000
    assert s["posts"][0]["est_payable_usd"] == 0.0 and s["earnings"]["est_payable_usd"] == 0.0


def test_ad15_a_ready_clip_of_a_paused_campaign_is_blocked(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready")
    campaignstatus.record(d.conn, "cr-1", campaignstatus.Reading(False, "budget used up", NOW - timedelta(hours=1)))
    d.conn.commit()
    s = d.status()
    assert [(r["state"], bool(r["why"])) for r in s["stored_clips"]] == [("blocked", True)]
    assert s["clips"]["ready"] == 0 and s["clips"]["unpostable"] == 1


def test_ad16_no_clip_title_unless_the_plan_would_post(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready", title="A title")
    plan = [{"account": "ig1", "action": action, "clip": "clip0"} for action in ("would_post", "skip")]
    out = {"post_plan": plan, "muted": [], "campaigns": [], "recent_posts": []}
    appdata.add(out, d.conn, d.env.cfg, NOW, [])
    assert [e["clip_title"] for e in out["post_plan"]] == ["A title", None]


# ======================================================================================================================
# The rules added or changed for the second round: AD6, AD11, AD14, AD15, AD17 and AD19 to AD25.


def paused(d, cid):
    campaignstatus.record(d.conn, cid, campaignstatus.Reading(False, "budget used up", NOW - timedelta(hours=1)))
    d.conn.commit()


def test_ad11_an_entry_that_does_not_post_never_says_now_or_the_past(d):
    """No clip at all, so no entry would post: any published slot lies strictly after now."""
    d.campaign("cr-1")
    plan = d.status()["post_plan"]
    out = {"post_plan": plan, "muted": [], "campaigns": [], "recent_posts": []}
    out["post_plan"] = [{"account": a, "action": "skip", "clip": ""} for a in ("ig1", "yt1")]
    appdata.add(out, d.conn, d.env.cfg, NOW, [])
    for e in out["post_plan"]:
        assert e["next_slot_at"] is None or parse(e["next_slot_at"]) > NOW, e


@prop(40)
@given(action=st.sampled_from(["skip", "wait", "would_post"]), back=st.integers(-3 * 86400, 3 * 86400),
       key=st.sampled_from(["cooldown:ig1", "retry_after:ig1"]))
def test_ad11_property_not_after_now_is_null_unless_posting(d, action, back, key):
    d.reset()
    d.kv(key, iso(NOW + timedelta(seconds=back)))
    out = {"post_plan": [{"account": "ig1", "action": action, "clip": ""}], "muted": [], "campaigns": [],
           "recent_posts": []}
    appdata.add(out, d.conn, d.env.cfg, NOW, [])
    got = parse(out["post_plan"][0]["next_slot_at"])
    if action != "would_post":
        assert got is None or got > NOW


# ---- AD14, the campaigns step ---------------------------------------------------------------------------------------
def some_campaigns(d, n, joined, posted):
    for i in range(n):
        cid = f"cr-{i:05}"
        d.campaign(cid, status="joined" if i in joined else "open", title="T" * 150)
        d.clip(f"clip{i}", cid, "posted" if i in posted else "ready")  # a clip on disk lists its campaign
        if i in posted:
            d.post(i + 1, f"clip{i}", posted=NOW - timedelta(days=1))


def split(before, after, keep):
    ids, left = [c["id"] for c in before], [c["id"] for c in after]
    assert keep <= set(left), "joined and posted-on campaigns stay"
    assert left == [i for i in ids if i in set(left)], "order kept"
    optional = [i for i in ids if i not in keep]
    kept = [i for i in left if i not in keep]
    assert kept == optional[: len(kept)], "dropped from the end"
    return kept, optional


def test_ad14_campaigns_nobody_joined_or_posted_on_are_dropped_from_the_end(d):
    some_campaigns(d, 30, {0, 29}, {28})
    full = d.status()
    assert len(full["campaigns"]) == 30
    out = copy.deepcopy(full)
    for p in out["posts"]:
        p["history"] = None
    limit = size(out) - 3000
    appdata.fit(out, limit)
    kept, optional = split(full["campaigns"], out["campaigns"], {"cr-00000", "cr-00028", "cr-00029"})
    assert size(out) <= limit and 0 < len(kept) < len(optional)
    assert len(out["posts"]) == 1 and out["posts_omitted"] == 0, "campaigns go before posts"


def test_ad14_in_a_large_database_those_campaigns_go_before_any_post(d):
    some_campaigns(d, 30, {0, 29}, {28})
    for n in range(100, 2600):
        d.conn.execute("INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status,post_url,error,"
                       "posted_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (n, "clip28", "ig1", "instagram", f"k{n}", "published",
                        f"https://www.instagram.com/reel/P{n}/", "", iso(NOW - timedelta(minutes=n))))
    d.conn.commit()
    s = d.status()
    assert size(s) <= 1_000_000 and s["posts_omitted"] > 0
    assert {c["id"] for c in s["campaigns"]} == {"cr-00000", "cr-00028", "cr-00029"}


# ---- AD15 account of a platform, AD17 -------------------------------------------------------------------------------
def test_ad15_a_platform_nobody_has_an_account_on_blocks_the_clip(d):
    d.campaign("cr-1", platforms=["tiktok"], cpm_by_platform={"tiktok": 3.0})
    d.clip("clip0", "cr-1", "ready")
    s = d.status()
    (row,) = s["stored_clips"]
    assert row["state"] == "blocked"
    assert row["why"].startswith("We have no account on a platform this campaign takes")
    assert row["why_code"] == "no_account"
    assert s["clips"]["ready"] == 0


def test_ad15_the_best_platform_alone_never_blocks(d):
    d.campaign("cr-1", platforms=["instagram"])
    d.clip("clip0", "cr-1", "ready", best_platform="tiktok")
    assert [r["state"] for r in d.status()["stored_clips"]] == ["ready"]


@prop(40)
@given(takes=st.lists(st.sampled_from(["instagram", "youtube", "tiktok"]), unique=True, max_size=3),
       best=st.sampled_from(["", "tiktok", "shorts", "reels"]))
def test_ad15_property_no_account_blocks(d, takes, best):
    d.reset()
    d.campaign("cr-1", platforms=takes)
    d.clip("clip0", "cr-1", "ready", best_platform=best)
    (row,) = d.status()["stored_clips"]
    none = bool(takes) and not set(takes) & {"instagram", "youtube"}  # the active accounts of the fixture
    assert (row["state"], row["why_code"]) == (("blocked", "no_account") if none else ("ready", None))


@prop(40)
@given(specs=st.lists(st.tuples(st.booleans(), st.integers(0, 3)), min_size=1, max_size=3))
def test_ad17_property_a_paused_campaign_counts_no_ready_clips(d, specs):
    d.reset()
    for i, (stop, n) in enumerate(specs):
        d.campaign(f"cr-{i}")
        for j in range(n):
            d.clip(f"c{i}x{j}", f"cr-{i}", "ready")
        if stop:
            paused(d, f"cr-{i}")
    s = d.status()
    for e in s["campaigns"]:
        stop, n = specs[int(e["id"][3:])]
        assert e["paused"] is (True if stop else e["paused"])
        assert e["ready"] == (0 if stop else n), (e["id"], e["paused"])
    assert s["clips"]["ready"] == sum(n for stop, n in specs if not stop)


# ---- AD19 ids and references ----------------------------------------------------------------------------------------
UUID = "3f2b8c1e-9a4d-4e6f-8b2a-1c5d7e9f0a3b"
_hex = st.text("0123456789abcdef", min_size=8, max_size=8)
_uuid = st.uuids().map(str)
_ascii = "abcdefghijXYZ0123456789"
_slug = st.lists(st.text(_ascii, min_size=1, max_size=30), min_size=2, max_size=21).map("-".join)
_kept_ids = st.one_of(_uuid, st.tuples(st.sampled_from(["cr-", "clipster-", "vyro-"]), _uuid).map("".join),
                      st.text("0123456789abcdef", min_size=12, max_size=12),
                      st.tuples(st.sampled_from(["clipster-", "vyro-"]), _slug).map("".join))


@pytest.mark.parametrize("cid", [UUID, "cr-" + UUID, "clipster-" + UUID, "vyro-" + UUID, "0123456789ab",
                                 "clipster-the-very-long-podcast-clipping-campaign-number-204857301"])
def test_ad19_an_id_of_a_documented_form_is_published_unchanged(d, cid):
    d.campaign(cid)
    d.clip("clip0", cid, "ready")
    s = d.status()
    assert [c["id"] for c in s["campaigns"]] == [cid]
    assert s["campaigns"][0]["key"] == kit.campaign_key(cid)


@prop(50)
@given(cid=_kept_ids)
def test_ad19_property_ids_of_the_documented_forms_are_unchanged(d, cid):
    d.reset()
    d.campaign(cid)
    d.clip("clip0", cid, "ready")
    assert [c["id"] for c in d.status()["campaigns"]] == [cid]


def slug(n, length, prefix="vyro-"):
    letters = "abcdefghij0123456789" * 3
    return prefix + "-".join(letters[i % 7:][:length] for i in range(n))


def published_id(d, cid):
    d.campaign(cid)
    d.clip("clip0", cid, "ready")
    s = d.status()
    (entry,) = s["campaigns"]
    return entry["id"]


@pytest.mark.parametrize("prefix", ["clipster-", "vyro-"])
@pytest.mark.parametrize("n, length", [(2, 1), (2, 29), (2, 30), (20, 30), (21, 1), (21, 29), (21, 30)])
def test_ad19_at_and_below_the_limits_the_slug_is_unchanged(d, prefix, n, length):
    assert published_id(d, slug(n, length, prefix)) == slug(n, length, prefix)


@pytest.mark.parametrize("cid, long_run", [
    (slug(2, 31), slug(2, 31)[5:36]),                                  # both parts one over
    ("clipster-short-" + "k" * 31, "k" * 31),                          # one part one over
    ("vyro-" + "q7" * 18 + "-tail", "q7" * 18),                        # well over
    (slug(22, 3), slug(22, 3)[5:]),                                    # one part too many
    ("clipster-" + "a1b2c3d4e5" * 3, "a1b2c3d4e5" * 3),                # only one part
    ("vyro-" + "\u00e9" * 31 + "-x", "\u00e9" * 31),                     # not ASCII letters
], ids=["31-31", "31", "36", "22-parts", "1-part", "not-ascii"])
def test_ad19_above_the_limits_the_id_is_redacted(d, cid, long_run):
    got = published_id(d, cid)
    assert got != cid and long_run not in got, got


@prop(40)
@given(n=st.integers(2, 21), over=st.integers(31, 60), where=st.integers(0, 20), prefix=st.sampled_from(
    ["clipster-", "vyro-"]))
def test_ad19_property_one_long_part_is_redacted(d, n, over, where, prefix):
    d.reset()
    parts = ["ab1"] * n
    parts[where % n] = ("z9Qk7" * 12)[:over]
    cid = prefix + "-".join(parts)
    got = published_id(d, cid)
    assert got != cid and parts[where % n] not in got, got


def test_ad19_an_id_of_another_form_is_redacted(d):
    d.campaign("cr-owner@example.com")
    d.clip("clip0", "cr-owner@example.com", "ready")
    assert "owner@example.com" not in appdata.encode(d.status())


PAGE = "https://www.contentrewards.com/c/summer-campaign"
_posted = st.sampled_from(["https://www.youtube.com/shorts/dQw4w9WgXcQ", "https://www.instagram.com/reel/C9abcDEF123/",
                           "https://www.tiktok.com/@some.name/video/7301234567890123456"])
_pages = st.one_of(st.just(PAGE), _uuid.map("https://contentrewards.com/c/campaigns/{}".format))
_good_ref = st.one_of(_uuid.map("cr:{}".format), st.tuples(_pages, _posted).map(lambda t: f"{t[0]}#post={t[1]}"))
_bad_ref = st.sampled_from([
    "owner@example.com", "Bearer sk-live-0123456789abcdefghijklmnop", "cr:" + UUID + " owner@example.com",
    "https://evil.example/c/x#post=https://owner@example.com/",
    f"{PAGE}#post=https://www.youtube.com/shorts/abc?token=sk-live-0123456789abcdefghijklmnop",
    f"{PAGE}#post=https://www.youtube.com/shorts/{'a' * 220} owner@example.com",
])


def refs(d, ref):
    small(d, marketplace_ref=ref)
    s = d.status()
    return [e["submission_ref"] for _w, e in both_lists(s)], appdata.encode(s)


@prop(50)
@given(ref=_good_ref)
def test_ad19_property_a_documented_reference_is_unchanged(d, ref):
    d.reset()
    got, _text = refs(d, ref)
    assert got == [ref, ref]


def test_ad19_a_campaign_page_address_with_www_is_a_contentrewards_address(d):
    ref = f"https://www.contentrewards.com/c/campaigns/{UUID}#post=https://www.youtube.com/shorts/dQw4w9WgXcQ"
    got, _text = refs(d, ref)
    assert got == [ref, ref]


@prop(20)
@given(ref=_bad_ref)
def test_ad19_property_any_other_reference_is_redacted(d, ref):
    d.reset()
    _got, text = refs(d, ref)
    assert "owner@example.com" not in text and "sk-live-0123456789abcdefghij" not in text


@pytest.mark.parametrize("cid, bad_part, kept_part, expect_token", [
    ("other-" + "a" * 31 + "-tail", "a" * 31, "tail", True),
    ("other-" + "a" * 30 + "-tail", None, "a" * 30, False),
    ("other-" + "\u00e9" * 31 + "-tail", "\u00e9" * 31, "tail", True),
    ("other-" + "\u0430" * 31 + "-tail", "\u0430" * 31, "tail", True),
    ("other-" + "a" * 20 + "-" + "b" * 20, None, "a" * 20, False),
    ("other-" + "a" * 31 + "-" + "b" * 31, "a" * 31, None, True),
], ids=["lower31", "lower30", "latin31", "cyrillic31", "hyphen_split_20", "two_runs_31"])
def test_ad19_non_matching_campaign_id_masks_runs_over_30_including_lower_and_non_ascii(
    d, cid, bad_part, kept_part, expect_token
):
    got = published_id(d, cid)
    if expect_token:
        assert "<token>" in got, (cid, got)
        assert bad_part not in got, (cid, got)
        if cid.count("b" * 31):
            assert got.count("<token>") == 2 and "b" * 31 not in got, (cid, got)
    else:
        assert "<token>" not in got, (cid, got)
    if kept_part:
        assert kept_part in got, (cid, got)


@pytest.mark.parametrize("path, leak", [
    ("bad-/Users/alice/private/camp", "alice"),
    ("bad-/home/bob/private/camp", "bob"),
    ("bad-C:\\Users\\carol\\private\\camp", "carol"),
], ids=["mac_home", "linux_home", "win_home"])
def test_ad19_home_folder_path_is_replaced_in_non_matching_campaign_id(d, path, leak):
    got = published_id(d, path)
    assert leak not in got, (path, got)


def test_ad19_submission_ref_host_and_home_path_rules(d):
    uid = "3f2b8c1e-9a4d-4e6f-8b2a-1c5d7e9f0a3b"
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "posted")
    # Another subdomain of contentrewards.com is NOT exempt ("no other host"), even with an otherwise valid post URL.
    other_host = f"https://app.contentrewards.com/c/campaigns/{uid}#post=https://www.youtube.com/shorts/dQw4w9WgXcQ"
    d.post(1, "clip0", posted=NOW)
    d.sub(1, "cr-1", marketplace_ref=other_host)
    for where, e in both_lists(d.status()):
        assert e["submission_ref"] != other_host and uid not in e["submission_ref"], (where, e["submission_ref"])

    # Home folder paths in submission_ref are replaced.
    for idx, (ref, leak) in enumerate([
        ("/Users/alice/clips/sub.txt", "alice"),
        ("/home/bob/clips/sub.txt", "bob"),
        ("C:\\Users\\carol\\clips\\sub.txt", "carol"),
    ], start=2):
        d.reset()
        d.campaign("cr-1")
        d.clip("clip0", "cr-1", "posted")
        d.post(idx, "clip0", posted=NOW)
        d.sub(idx, "cr-1", marketplace_ref=ref)
        for e in d.status()["posts"]:
            assert leak not in e["submission_ref"], (ref, e["submission_ref"])


# ---- AD20 least views that pay ---------------------------------------------------------------------------------------
def own_least(usd):
    """The stored campaign's own smallest payment, where `payout.need` reads it."""
    return {"inputs": {"min_payout_usd_by_platform": {"instagram": usd}}}


def stated_reading(d, cid, stated):
    campaignstatus.record(d.conn, cid, campaignstatus.Reading(True, "", NOW - timedelta(hours=1), stated))
    d.conn.commit()


def needs(s):
    return (s["campaigns"][0]["need"].get("instagram"), s["posts"][0]["need"], s["recent_posts"][0]["need"])


def test_ad20_the_smallest_payment_the_page_states_counts(d):
    """$3 per 1000 views, the page says nothing under $6 is paid: 2000 views, everywhere the number is shown."""
    small(d, cr_status="pending")
    stated_reading(d, "cr-1", {"instagram": 6.0})
    assert needs(d.status()) == (2000, 2000, 2000)
    assert d.status()["posts"][0]["est_payable_usd"] == ESTIMATE_5000


def test_ad20_the_stored_campaigns_own_smallest_payment_wins(d):
    d.campaign("cr-1", min_views=1000, score_factors=own_least(9.0))
    d.clip("clip0", "cr-1", "posted")
    d.post(1, "clip0", posted=NOW)
    d.sub(1)
    stated_reading(d, "cr-1", {"instagram": 30.0})
    assert needs(d.status()) == (3000, 3000, 3000)


def test_ad20_the_marketplaces_own_count_counts_when_no_smallest_payment_is_known(d):
    small(d, cr_views=800, views_to_min=1700)
    assert needs(d.status()) == (2500, 2500, 2500)


def test_ad20_the_marketplaces_count_is_ignored_when_a_smallest_payment_is_known(d):
    small(d, cr_views=800, views_to_min=1700)
    stated_reading(d, "cr-1", {"instagram": 6.0})
    assert needs(d.status()) == (2000, 2000, 2000)


def test_ad20_nothing_known_is_null_never_zero(d):
    d.campaign("cr-1", min_views=0, cpm_by_platform={"instagram": 0.0, "youtube": 0.0})
    d.clip("clip0", "cr-1", "posted")
    d.post(1, "clip0", posted=NOW)
    d.sub(1)
    s = d.status()
    assert needs(s) == (None, None, None) and s["posts"][0]["est_payable_usd"] is None


def test_ad20_a_count_without_the_views_so_far_is_not_a_view_count(d):
    """cr_views unknown: cr_views + views_to_min is unknown, so the submission says nothing and need stays min_views."""
    d.campaign("cr-1", min_views=0, cpm_by_platform={"instagram": 0.0})
    d.clip("clip0", "cr-1", "posted")
    d.post(1, "clip0", posted=NOW)
    d.sub(1, views_to_min=100, cr_views=None)
    assert d.status()["posts"][0]["need"] is None


@prop(60)
@given(rate=st.sampled_from([0.0, 3.0]), least=st.sampled_from([0, 1000, 5000]),
       stored=st.sampled_from([None, 9.0]), stated=st.sampled_from([None, 6.0, 30.0]),
       subs=st.lists(st.sampled_from([None, (0, 700), (800, 1700), (50000, 1), (900, 0)]), min_size=1, max_size=4))
def test_ad20_property_need(d, rate, least, stored, stated, subs):
    d.reset()
    d.campaign("cr-1", min_views=least, cpm_by_platform={"instagram": rate},
               score_factors=own_least(stored) if stored else {})
    d.clip("clip0", "cr-1", "posted")
    for n, said in enumerate(subs, start=1):
        d.post(n, "clip0", posted=NOW - timedelta(days=n))
        if said is not None:
            d.sub(n, cr_views=said[0], views_to_min=said[1])
    if stated:
        stated_reading(d, "cr-1", {"instagram": stated})
    t = kit.Tables(d)
    s = d.status()
    assert s["campaigns"][0]["need"].get("instagram") == t.need_of("cr-1", "instagram")
    for where, e in both_lists(s):
        assert e["need"] == t.need(posts_of(t)[e["id"]]), where
        assert e["need"] != 0


# ---- AD21 unpaid posts (AD6: no campaign key) -----------------------------------------------------------------------
def test_ad21_an_unpaid_post_is_known_to_pay_nothing(d):
    d.clip("clip0", unpaid.CAMPAIGN_ID, "posted")
    d.post(1, "clip0", posted=NOW)
    d.metric(1, 5000)
    s = d.status()
    for where, e in both_lists(s):
        assert (e["unpaid"], e["campaign_key"], e["est_payable_usd"]) == (True, None, 0.0), where
        assert not e["campaign"], "no campaign title"


@prop(40)
@given(posts=st.lists(st.tuples(st.sampled_from(["cr-1", "unpaid", "warm"]), st.booleans(), st.booleans()),
                      min_size=1, max_size=5))
def test_ad21_property_unpaid(d, posts):
    d.reset()
    d.campaign("cr-1")
    for n, (kind, has_sub, read_) in enumerate(posts, start=1):
        d.clip(f"clip{n}", {"cr-1": "cr-1", "unpaid": unpaid.CAMPAIGN_ID, "warm": ""}[kind], "posted")
        if kind == "warm":
            d.warm(f"clip{n}")
        d.post(n, f"clip{n}", posted=NOW - timedelta(days=n))
        if has_sub and kind == "cr-1":
            d.sub(n)
        if read_:
            d.metric(n, 4000)
    for where, e in both_lists(d.status()):
        kind, has_sub, _ = posts[e["id"] - 1]
        assert e["unpaid"] is (kind == "unpaid"), where
        if kind == "unpaid":
            assert e["campaign_key"] is None and not e["campaign"], where
            has_views = posts[e["id"] - 1][2]
            assert e["est_payable_usd"] == 0.0, (where, has_views)
            if where == "posts":
                assert e["est_usd"] == (0.0 if has_views else None), (where, has_views)


def test_ad21_an_unpaid_post_pays_nothing_even_before_its_first_reading(d):
    """AD21: no submission, so known to pay nothing. No view count is stored yet."""
    d.clip("clip0", unpaid.CAMPAIGN_ID, "posted")
    d.post(1, "clip0", posted=NOW)
    s = d.status()
    assert [e["est_payable_usd"] for _w, e in both_lists(s)] == [0.0, 0.0]
    assert s["posts"][0]["est_usd"] is None, "AD21: est_usd still follows AD7 when views were never read"
    assert s["earnings"]["est_payable_usd"] == 0.0
    assert s["earnings"]["est_payable_posts"] == 1


def test_ad8_ad21_unpaid_boundary_cases(d):
    # Without post_url: post entry still has est_payable_usd == 0.0, but earnings Q excludes posts without url.
    d.clip("u0", unpaid.CAMPAIGN_ID, "posted")
    d.post(1, "u0", posted=NOW, url="")
    s = d.status()
    assert s["posts"][0]["est_payable_usd"] == 0.0
    assert s["posts"][0]["est_usd"] is None
    assert s["earnings"]["est_payable_posts"] == 0 and s["earnings"]["est_payable_usd"] is None

    # Unpaid post WITH a submission and unread views: not "without a submission", so AD8 applies -> null.
    d.reset()
    d.campaign("cr-1", min_views=1000, cpm_by_platform={"instagram": 3.0})
    d.clip("u1", unpaid.CAMPAIGN_ID, "posted")
    d.post(1, "u1", posted=NOW)
    d.sub(1, "cr-1", status="submitted")
    s = d.status()
    assert s["posts"][0]["unpaid"] is True
    assert s["posts"][0]["est_payable_usd"] is None
    assert s["earnings"]["est_payable_posts"] == 0 and s["earnings"]["est_payable_usd"] is None

    # When Warm table is unreadable, AD8 sets earnings.est_payable_usd and earnings.est_payable_posts to null.
    d.reset()
    d.clip("u2", unpaid.CAMPAIGN_ID, "posted")
    d.post(1, "u2", posted=NOW)
    d.x("DROP TABLE warmups")
    st_warm = {"schema": 1, "recent_posts": [], "earnings": {"posts": 1}, "campaigns": [], "post_plan": [],
               "muted": [], "clips": {}}
    appdata.add(st_warm, d.conn, d.env.cfg, NOW, [])
    assert st_warm["earnings"]["est_payable_usd"] is None
    assert st_warm["earnings"]["est_payable_posts"] is None

    # When Sub table is unreadable, AD8 says pe(p) = null even for an unpaid post without a submission.
    d.conn.executescript(db.SCHEMA)
    d.conn.commit()
    d.reset()
    d.clip("u3", unpaid.CAMPAIGN_ID, "posted")
    d.post(1, "u3", posted=NOW)
    d.x("DROP TABLE submissions")
    s = d.status()
    assert s["posts"][0]["est_payable_usd"] is None
    assert s["earnings"] == {}


def test_ad21_unpaid_is_null_when_clips_cannot_be_read(d):
    small(d)
    d.x("DROP TABLE clips")
    assert [e["unpaid"] for e in d.status()["posts"]] == [None]


# ---- AD22 two clip counts --------------------------------------------------------------------------------------------
@prop(40)
@given(clips=st.lists(st.tuples(st.sampled_from(["ready", "excluded", "failed", "posted"]), st.booleans(),
                                st.booleans()), max_size=8))
def test_ad22_property_clip_counts(d, clips):
    d.reset()
    d.campaign("cr-1")
    for i, (status, held, file) in enumerate(clips):
        d.clip(f"clip{i}", "cr-1", status, file=file)
        if held:
            d.kv(f"clip_hold:clip{i}", json.dumps({"ts": iso(NOW), "reason": "owner looks first"}))
    s = d.status()
    assert s["clips"]["blocked"] == sum(st_ in ("excluded", "failed") for st_, _h, _f in clips)
    assert s["clips"]["held"] == sum(st_ == "excluded" and h for st_, h, _f in clips)
    assert s["clips"]["held"] <= s["clips"]["blocked"]
    listed = {r["clip_id"]: r["state"] for r in s["stored_clips"]}
    for i, (status, _h, file) in enumerate(clips):
        if not file and status in ("excluded", "failed"):
            assert f"clip{i}" not in listed


def test_ad22_a_clip_without_its_file_is_counted_but_not_listed(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "excluded", file=False)
    d.kv("clip_hold:clip0", json.dumps({"ts": iso(NOW), "reason": "x"}))
    s = d.status()
    assert (s["clips"]["blocked"], s["clips"]["held"], s["stored_clips"]) == (1, 1, [])


# ---- AD23 reason codes -----------------------------------------------------------------------------------------------
# AD23 as ruled: the words are tried in this order, wherever they stand in the reason
WORDS = [("released for", "waits_for_slot"), ("waiting for the campaign", "waits_for_campaign"),
         ("not checked", "waits_for_check"), ("waiting for the last check", "waits_for_check"),
         ("rule:", "campaign_rule"), ("decision", "held_by_decision"), ("kept for", "waits_for_slot")]


def hold(d, clip_id, reason, ts):
    d.kv(f"clip_hold:{clip_id}", json.dumps({"ts": iso(ts), "reason": reason}))


@prop(60)
@given(words=st.lists(st.sampled_from(WORDS), max_size=3), upper=st.booleans(), age=st.integers(0, 10**6))
def test_ad23_property_held_codes(d, words, upper, age):
    d.reset()
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "excluded")
    said = "; ".join(["look first"] + [w for w, _ in words])
    said = said.upper() if upper else said
    hold(d, "clip0", said, NOW - timedelta(seconds=age))
    (row,) = d.status()["stored_clips"]
    found = {w for w, _ in words}
    want = next((code for word, code in WORDS if word in found), "held")
    assert (row["state"], row["why_code"]) == ("held", want), said
    assert said in row["why"] or row["why"] in said or said.lower() in row["why"].lower(), "the stored words stay"
    assert parse(row["held_at"]) == NOW - timedelta(seconds=age)


@pytest.mark.parametrize("first, second", [(a, b) for i, a in enumerate(WORDS) for b in WORDS[i + 1:]],
                         ids=lambda w: w[0])
def test_ad23_every_pair_takes_the_word_listed_first_wherever_it_stands(d, first, second):
    d.campaign("cr-1")
    for clip_id, said in (("a", f"{first[0]} x, {second[0]} y"), ("b", f"{second[0]} y, {first[0]} x")):
        d.clip(clip_id, "cr-1", "excluded")
        hold(d, clip_id, said, NOW)
    assert {r["clip_id"]: r["why_code"] for r in d.status()["stored_clips"]} == {"a": first[1], "b": first[1]}


def test_ad23_every_blocked_case_has_its_code(d):
    d.campaign("cr-1")
    d.campaign("cr-done", status="done")
    d.campaign("cr-paused")
    paused(d, "cr-paused")
    d.campaign("cr-tt", platforms=["tiktok"])
    for clip_id, cid, status in (("failed", "cr-1", "failed"), ("excluded", "cr-1", "excluded"),
                                 ("unknown", "gone", "ready"), ("paused", "cr-paused", "ready"),
                                 ("done", "cr-done", "ready"), ("tiktok", "cr-tt", "ready"), ("fine", "cr-1", "ready")):
        d.clip(clip_id, cid, status)
    d.clip("warm", "", "ready")
    d.warm("warm")
    d.kv("warmup:hold:ig1", "warm-ups held by hand")
    got = {r["clip_id"]: (r["state"], r["why_code"], r["held_at"]) for r in d.status()["stored_clips"]}
    assert got.pop("warm")[:2] == ("held", "warmups_held")
    assert got == {"failed": ("blocked", "post_failed", None), "excluded": ("blocked", "rejected_by_check", None),
                   "unknown": ("blocked", "campaign_unknown", None), "paused": ("blocked", "campaign_paused", None),
                   "done": ("blocked", "campaign_closed", None), "tiktok": ("blocked", "no_account", None),
                   "fine": ("ready", None, None)}


def test_ad23_the_budget_carries_the_time_it_was_read(d):
    read_at = NOW - timedelta(days=3)
    d.campaign("cr-1", budget_total=100.0, budget_spent=40.0, fetched_at=iso(read_at))
    d.clip("clip0", "cr-1", "ready")
    assert parse(d.status()["campaigns"][0]["budget_read_at"]) == read_at


# ---- AD24 failed posts -----------------------------------------------------------------------------------------------
# error texts as the posting code stores them in posts.error
ERRORS = {"blocked: login_required: instagram shows logged-out state": "login_required",
          "blocked: challenge: instagram.com/challenge/": "security_check",
          "blocked: captcha: recaptcha frame": "security_check",
          "blocked: action_block: try again later": "action_blocked",
          "step failed: share button not found": "page_step_failed",
          "not published, copyright: claim found": "copyright"}
CODES = {"security_check", "login_required", "action_blocked", "copyright", "interrupted", "bot_fault",
         "page_step_failed", "other"}
ASKS = {"security_check", "login_required", "action_blocked"}
FAILED = ("failed_safe", "failed", "lost")


def failed_post(d, pid, account="ig1", status="failed_safe", error="", posted=None, evidence=None):
    d.post(pid, "clip0", account, status=status, posted=posted, error=error)
    if evidence:
        d.x("UPDATE posts SET evidence_dir=? WHERE id=?", (evidence, pid))


def posting(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready")


@pytest.mark.parametrize("error, code", ERRORS.items())
def test_ad24_the_bots_own_errors_have_their_code(d, error, code):
    posting(d)
    failed_post(d, 1, error=error, posted=NOW - timedelta(hours=2))
    s = d.status()
    (e,) = s["posts"]
    assert (e["failure_code"], e["needs_you"]) == (code, code in ASKS)
    want = [{"account": "ig1", "platform": "instagram", "code": code, "post_id": 1}] if code in ASKS else []
    assert [{k: x[k] for k in ("account", "platform", "code", "post_id")} for x in s["needs_you"]] == want
    assert all(parse(x["since"]) == NOW - timedelta(hours=2) for x in s["needs_you"])


def test_ad24_when_the_attempt_has_no_posting_time_its_evidence_folder_dates_it(d, tmp_path):
    posting(d)
    local = datetime(2026, 9, 14, 8, 30, 5)
    failed_post(d, 1, error="x", evidence=str(tmp_path / "evidence" / f"k1-{local:%Y%m%d-%H%M%S}"))
    failed_post(d, 2, error="x", evidence=str(tmp_path / "evidence" / "no-stamp"))
    got = {e["id"]: e["tried_at"] for e in d.status()["posts"]}
    assert parse(got[1]) == local.astimezone(timezone.utc) and got[2] is None


@pytest.mark.parametrize("after", ["published", "resumed"])
def test_ad24_a_later_success_or_resume_ends_the_call_for_the_owner(d, after):
    posting(d)
    failed_post(d, 1, error="blocked: login_required: x", posted=NOW - timedelta(hours=5))
    if after == "published":
        d.post(2, "clip0", "ig1", posted=NOW - timedelta(hours=1))
    else:
        db.record_event(d.conn, "ig1", "resumed")
        d.x("UPDATE account_events SET ts=?", (iso(NOW - timedelta(hours=1)),))
    s = d.status()
    assert s["needs_you"] == [] and {e["id"]: e["needs_you"] for e in s["posts"]}[1] is False


_failed = st.fixed_dictionaries({
    "account": st.sampled_from(["ig1", "yt1"]),
    "status": st.sampled_from(["published", "failed_safe", "failed", "lost", "pending", "unknown"]),
    "error": st.sampled_from(sorted(ERRORS) + ["", "something odd", "TypeError: boom", "in_progress"]),
})


@prop(80)
@given(posts=st.lists(_failed, max_size=7), resumed=st.lists(st.tuples(st.sampled_from(["ig1", "yt1"]),
                                                                       st.integers(0, 8)), max_size=2))
def test_ad24_property_failed_posts(d, posts, resumed):
    d.reset()
    posting(d)
    start = NOW - timedelta(days=2)
    at = {n: start + timedelta(hours=n) for n in range(1, len(posts) + 1)}
    for n, p in enumerate(posts, start=1):
        failed_post(d, n, p["account"], p["status"], p["error"], at[n])
    events = [(a, start + timedelta(hours=h, minutes=30)) for a, h in resumed]
    for a, ts in events:
        d.x("INSERT INTO account_events(account_id,ts,kind,detail) VALUES(?,?,'resumed','')", (a, iso(ts)))
    s = d.status()
    waiting = {}
    for e in s["posts"]:
        p = posts[e["id"] - 1]
        assert parse(e["tried_at"]) == at[e["id"]]
        if p["status"] not in FAILED:
            assert e["failure_code"] is None and e["needs_you"] is False
            continue
        assert e["failure_code"] in CODES
        if p["error"] in ERRORS:
            assert e["failure_code"] == ERRORS[p["error"]]
        later = any(q["status"] == "published" and q["account"] == p["account"] for q in posts[e["id"]:])
        ended = later or any(a == p["account"] and ts > at[e["id"]] for a, ts in events)
        want = e["failure_code"] in ASKS and not ended
        assert e["needs_you"] is want, (e["id"], p, events)
        if want:
            key = (p["account"], e["failure_code"])
            waiting[key] = max(waiting.get(key, 0), e["id"])
    assert {(x["account"], x["code"]): x["post_id"] for x in s["needs_you"]} == waiting
    assert len(s["needs_you"]) == len(waiting)


def test_ad24_needs_you_is_null_when_posts_cannot_be_read(d):
    d.x("DROP TABLE posts")
    assert d.status()["needs_you"] is None


# ---- AD25 joined campaigns are listed --------------------------------------------------------------------------------
_join = st.fixed_dictionaries({
    "status": st.sampled_from(["joined", "joined", "open", "done"]),
    "ended": st.booleans(), "paused": st.booleans(), "clip": st.booleans(),
    "platforms": st.sampled_from([["instagram"], ["tiktok"], []]),
    "spent": st.sampled_from([None, 0.0, 100.0]),
})


@prop(50)
@given(specs=st.lists(_join, max_size=4))
def test_ad25_property_every_joined_campaign_is_listed(d, specs):
    d.reset()
    for i, c in enumerate(specs):
        cid = f"cr-{i}"
        d.campaign(cid, status=c["status"], platforms=c["platforms"], budget_total=100.0, budget_spent=c["spent"],
                   ends_at=iso(NOW - timedelta(days=3) if c["ended"] else NOW + timedelta(days=3)))
        if c["clip"]:
            d.clip(f"clip{i}", cid, "ready")
        if c["paused"]:
            paused(d, cid)
    listed = [e["id"] for e in d.status()["campaigns"]]
    assert {f"cr-{i}" for i, c in enumerate(specs) if c["status"] == "joined"} <= set(listed)
    assert len(listed) == len(set(listed))


def test_ad25_joined_campaigns_beyond_the_usual_list_length_are_all_there(d):
    for i in range(60):
        d.campaign(f"cr-{i:03}", status="joined")
    assert {c["id"] for c in d.status()["campaigns"]} == {f"cr-{i:03}" for i in range(60)}


# ---- AD13, the mean of views -----------------------------------------------------------------------------------------
def learned(d, arms):
    """arms: {arm: [latest views of each post]} under the hook dimension."""
    pid = 0
    for arm, views in arms.items():
        d.x("INSERT INTO learn_arms(dimension,arm,n,value_mean_usd,share,updated_at) VALUES(?,?,?,?,?,?)",
            ("hook_archetype", arm, len(views), 1.0, 0.1, iso(NOW)))
        for v in views:
            pid += 1
            d.x("INSERT INTO learn_obs(post_id,posted_at,account_id,platform,hook_archetype,value_usd,reward,updated_at)"
                " VALUES(?,?,?,?,?,0,0,?)", (pid, iso(NOW), "ig1", "instagram", arm, iso(NOW)))
            d.metric(pid, 7, at=NOW - timedelta(days=1))
            d.metric(pid, v, at=NOW)


def test_ad13_views_mean_is_the_mean_of_the_latest_views(d):
    learned(d, {"low": [100, 200], "high": [1000, 2000, 3000], "none": []})
    r = d.status()["research"]
    assert [(g["arm"], g["views_mean"]) for g in r["learned"]] == [("high", 2000), ("low", 150), ("none", None)]
    assert r["measure"] == "views_mean"


@prop(40)
@given(arms=st.dictionaries(st.sampled_from("abcd"), st.lists(st.integers(0, 10**6), min_size=1, max_size=4),
                            min_size=1, max_size=4))
def test_ad13_property_views_mean(d, arms):
    d.reset()
    learned(d, arms)
    got = d.status()["research"]["learned"]
    assert {g["arm"] for g in got} == set(arms)
    for g in got:
        assert abs(g["views_mean"] - sum(arms[g["arm"]]) / len(arms[g["arm"]])) <= 0.5
    means = [g["views_mean"] for g in got]
    assert means == sorted(means, reverse=True)


# ---- AD26 one broken row takes no field with it ----------------------------------------------------------------------
def within(seconds, fn):
    """fn() in a second thread, so that a hang fails this test instead of stopping the run. Works on Windows too.
    Only for calls that open their own database connections."""
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as e:  # handed to the test's own thread
            out["error"] = e

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        pytest.fail(f"did not finish within {seconds} s")
    if "error" in out:
        raise out["error"]
    return out["value"]


def or_end_the_run(seconds, fn):
    """fn() in this thread, for calls that use this thread's database connection (a whole tick). A hang cannot be
    interrupted then, so the watchdog prints every stack and ends the test run with an error."""
    faulthandler.dump_traceback_later(seconds, exit=True)
    try:
        return fn()
    finally:
        faulthandler.cancel_dump_traceback_later()


BAD_TIMES = ["yesterday", "", None, "2026-13-45T00:00:00", "soon", 7]
BAD_VIEWS = ["lots", "12x", -1, -5, 1.5, float("inf"), float("-inf"), b"\x01"]
BAD_PAID = ["x", "", -1.0, -0.01, float("inf"), float("-inf"), b"\x01"]
BAD_CAMPAIGNS = ["{not json", "[1, 2]", "null", "7", "", {"id": 5}, {"id": None}, {"platforms": "instagram"},
                 {"platforms": 3}, {"score_factors": [1]}, {"score_factors": "high"}, {"title": 7}, {"url": ["x"]},
                 {"budget_total": float("inf")}, {"budget_spent": float("nan")}, {"min_views": "many"},
                 {"budget_total": "lots"}]


def campaign_document(d, how):
    """The stored text of a campaign that does not load."""
    if isinstance(how, str):
        return how
    base = json.loads(d.rows("SELECT json FROM campaigns WHERE id='cr-base'")[0]["json"])
    return json.dumps({**base, "id": "cr-bad", **how})


def break_rows(d, metrics, paid, camps):
    """Adds or damages rows of B. Returns the statements that turn D into D'."""
    d.campaign("cr-base", status="done")
    undo = []
    for pid, kind, v in metrics:
        views, ts = (v, iso(NOW)) if kind == "views" else (777, v)
        rowid = d.x("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES(?,?,?,0,0,'t')",
                    (pid, ts, views)).lastrowid
        undo.append(("DELETE FROM metrics WHERE rowid=?", (rowid,)))
    for pid, v in paid:
        if d.x("UPDATE submissions SET paid_usd=? WHERE post_id=?", (v, pid)).rowcount:
            undo.append(("UPDATE submissions SET paid_usd=NULL WHERE post_id=?", (pid,)))
    for i, (cid, how) in enumerate(camps):
        cid = cid or f"cr-bad{i}"
        text = campaign_document(d, how)
        d.x("INSERT INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES(?,?,?,?,1.0,'joined',?) "
            "ON CONFLICT(id) DO UPDATE SET json=excluded.json", (cid, "contentrewards", "", text, iso(NOW)))
        undo.append(("DELETE FROM campaigns WHERE id=?", (cid,)))
    return undo


def fields(status):
    return {k: v for k, v in json.loads(json.dumps(status, default=str)).items() if k not in ("errors", "time")}


def differs(a, b, path=""):
    """The first places where two statuses differ, for a readable failure."""
    if type(a) is type(b) and isinstance(a, dict):
        return [x for k in sorted(set(a) | set(b)) for x in differs(a.get(k, "<none>"), b.get(k, "<none>"),
                                                                    f"{path}.{k}")][:4]
    if type(a) is type(b) and isinstance(a, list) and len(a) == len(b):
        return [x for i, (p, q) in enumerate(zip(a, b)) for x in differs(p, q, f"{path}[{i}]")][:4]
    return [] if a == b and type(a) is type(b) else [(path, a, b)]


def check_ad26(d, metrics, paid, camps):
    undo = break_rows(d, metrics, paid, camps)
    dump = d.dump()
    first, second = within(60, d.status), within(60, d.status)
    assert d.dump() == dump, "the real database is unchanged"
    assert fields(first) == fields(second), differs(fields(first), fields(second))
    for sql, args in undo:
        d.x(sql, args)
    clean = d.status()
    assert fields(first) == fields(clean), differs(fields(first), fields(clean))


def ad26_base(d):
    for cid in ("cr-1", "cr-2"):
        d.campaign(cid, status="joined", min_views=1000)
    d.clip("clip0", "cr-1", "posted")
    d.clip("clip1", "cr-2", "ready")
    for n in (1, 2):
        d.post(n, "clip0", posted=NOW - timedelta(days=n))
        d.sub(n, cr_status="approved", accrued_net_usd=3.0, paid_usd=1.0)
        d.metric(n, 4000 * n)


@pytest.mark.parametrize("kind, value", [("views", v) for v in BAD_VIEWS] + [("time", v) for v in BAD_TIMES])
def test_ad26_a_broken_reading_takes_no_field_with_it(d, kind, value):
    ad26_base(d)
    check_ad26(d, [(1, kind, value)], [], [])


@pytest.mark.parametrize("value", BAD_PAID)
def test_ad26_a_broken_paid_amount_takes_no_field_with_it(d, value):
    ad26_base(d)
    check_ad26(d, [], [(1, value)], [])


@pytest.mark.parametrize("cid", [None, "cr-2"], ids=["another", "one-in-use"])
@pytest.mark.parametrize("how", BAD_CAMPAIGNS, ids=str)
def test_ad26_a_broken_campaign_takes_no_field_with_it(d, cid, how):
    ad26_base(d)
    check_ad26(d, [], [], [(cid, how)])


BAD_CAMPAIGN_FIELDS = [
    ("source_int", {"source": 123}),
    ("source_null", {"source": None}),
    ("kind_int", {"kind": 9}),
    ("brief_text_list", {"brief_text": ["not text"]}),
    ("ends_at_int", {"ends_at": 12345}),
    ("fetched_at_dict", {"fetched_at": {"at": "now"}}),
    ("platforms_int_elem", {"platforms": [1, 2]}),
    ("source_footage_urls_str", {"source_footage_urls": "https://example.com"}),
    ("source_footage_urls_int_elem", {"source_footage_urls": [123]}),
    ("required_tags_str", {"required_tags": "tag"}),
    ("required_tags_null_elem", {"required_tags": [None]}),
    ("required_mentions_int", {"required_mentions": 5}),
    ("required_mentions_bool_elem", {"required_mentions": [True]}),
    ("min_views_bool", {"min_views": True}),
    ("min_views_nan", {"min_views": float("nan")}),
    ("min_views_inf", {"min_views": float("inf")}),
    ("max_payout_str", {"max_payout_per_clip": "fifty"}),
    ("max_payout_inf", {"max_payout_per_clip": float("inf")}),
    ("max_payout_bool", {"max_payout_per_clip": True}),
    ("budget_total_bool", {"budget_total": True}),
    ("budget_total_ninf", {"budget_total": float("-inf")}),
    ("budget_spent_str", {"budget_spent": "zero"}),
    ("budget_spent_inf", {"budget_spent": float("inf")}),
    ("budget_spent_bool", {"budget_spent": False}),
    ("payout_delay_str", {"payout_delay_days": "seven"}),
    ("payout_delay_bool", {"payout_delay_days": True}),
    ("min_length_str", {"min_length_s": "ten"}),
    ("min_length_nan", {"min_length_s": float("nan")}),
    ("min_length_bool", {"min_length_s": True}),
    ("max_length_ninf", {"max_length_s": float("-inf")}),
    ("max_length_str", {"max_length_s": "sixty"}),
    ("min_followers_str", {"min_followers": "thousand"}),
    ("min_followers_inf", {"min_followers": float("inf")}),
    ("min_followers_bool", {"min_followers": True}),
    ("cpm_map_str", {"cpm_by_platform": "3.0"}),
    ("cpm_map_list", {"cpm_by_platform": [3.0]}),
    ("cpm_map_val_str", {"cpm_by_platform": {"instagram": "three"}}),
    ("cpm_map_val_nan", {"cpm_by_platform": {"instagram": float("nan")}}),
    ("cpm_map_val_inf", {"cpm_by_platform": {"instagram": float("inf")}}),
    ("cpm_map_val_bool", {"cpm_by_platform": {"instagram": True}}),
    ("cpm_map_val_null", {"cpm_by_platform": {"instagram": None}}),
    ("platform_rates_str", {"platform_rates_usd": "none"}),
    ("platform_rates_list", {"platform_rates_usd": [2.0]}),
    ("platform_rates_val_str", {"platform_rates_usd": {"youtube": "two"}}),
    ("platform_rates_val_inf", {"platform_rates_usd": {"youtube": float("inf")}}),
    ("platform_rates_val_bool", {"platform_rates_usd": {"youtube": True}}),
    ("platform_rates_val_null", {"platform_rates_usd": {"youtube": None}}),
]


@pytest.mark.parametrize("bad", [v for _, v in BAD_CAMPAIGN_FIELDS], ids=[k for k, _ in BAD_CAMPAIGN_FIELDS])
def test_ad26_every_campaign_field_type_and_non_finite_number_is_dropped(d, bad):
    ad26_base(d)
    check_ad26(d, [], [], [(None, bad)])
    d.reset()
    ad26_base(d)
    break_rows(d, [], [], [(None, bad)])
    assert any(e.startswith("unreadable data: campaigns: 1 rows left out") for e in d.status()["errors"])


@pytest.mark.parametrize("col_score, col_status, bad", [
    (None, "joined", {"score": "high"}),
    (None, "joined", {"score": float("nan")}),
    (None, "joined", {"score": float("inf")}),
    (None, "joined", {"score": True}),
    (1.0, "", {"status": 42}),
], ids=["score_str", "score_nan", "score_inf", "score_bool", "status_int"])
def test_ad26_broken_campaign_score_and_status_are_dropped(d, col_score, col_status, bad):
    ad26_base(d)
    clean = fields(d.status())
    base_json = json.loads(d.rows("SELECT json FROM campaigns WHERE id='cr-1'")[0]["json"])
    base_json.update(bad)
    base_json["id"] = "cr-bad-ss"
    d.x(
        "INSERT INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES(?,?,?,?,?,?,?)",
        ("cr-bad-ss", "contentrewards", "", json.dumps(base_json), col_score, col_status, iso(NOW)),
    )
    before = d.dump()
    got = d.status()
    assert d.dump() == before
    assert fields(got) == clean, differs(fields(got), clean)
    assert any(e.startswith("unreadable data: campaigns: 1 rows left out") for e in got["errors"])


_broken_metrics = st.lists(st.one_of(
    st.tuples(st.integers(1, 8), st.just("views"), st.sampled_from(BAD_VIEWS)),
    st.tuples(st.integers(1, 8), st.just("time"), st.sampled_from(BAD_TIMES))), max_size=4)
_broken_paid = st.lists(st.tuples(st.integers(1, 8), st.sampled_from(BAD_PAID)), max_size=3)
_broken_camps = st.lists(st.tuples(st.sampled_from([None, "cr-1", "cr-2", "clipster-9"]),
                                   st.sampled_from(BAD_CAMPAIGNS)), max_size=2, unique_by=lambda c: c[0])


@prop(60)
@given(w=kit.worlds, metrics=_broken_metrics, paid=_broken_paid, camps=_broken_camps)
def test_ad26_property_broken_rows_change_nothing(d, w, metrics, paid, camps):
    kit.build(d, w)
    d.x("DELETE FROM metrics WHERE ts='yesterday'")  # the generated world itself holds only good readings
    d.x("DELETE FROM metrics WHERE views < 0")
    check_ad26(d, metrics, paid, camps)


def test_ad26_two_whole_ticks_over_broken_rows_finish(d, tmp_path, monkeypatch):
    ad26_base(d)
    break_rows(d, [(1, "views", "lots"), (2, "time", "soon")], [(1, "x")], [(None, "{not json"), ("cr-2", {"id": 5})])
    desk = Desk(d.env, tmp_path, monkeypatch)
    or_end_the_run(120, desk.tick)
    or_end_the_run(120, desk.tick)
    assert desk.status_file.exists()
    out = json.loads(desk.status_file.read_text(encoding="utf-8"))
    assert all(out[k] is not None for k in ("money", "posts", "accounts", "earnings", "campaigns", "stored_clips"))


def entry_at(d, action, now):
    out = {"post_plan": [{"account": "ig1", "action": action, "clip": "clip0"}], "muted": [], "campaigns": [],
           "recent_posts": []}
    appdata.add(out, d.conn, d.env.cfg, now, [])
    return out["post_plan"][0]["next_slot_at"]


def test_ad11_without_a_drawn_day_plan_even_a_would_post_entry_names_no_time(d):
    d.campaign("cr-1")
    d.clip("clip0", "cr-1", "ready")
    pacing.explain_next_slot(d.conn, d.env.cfg, "ig1", NOW)
    d.conn.commit()
    assert entry_at(d, "would_post", NOW) is None


def _prepare_due_slot(d, account_id="ig1"):
    """Store a real day plan for account_id and return a UTC `due` time 1 minute after its first slot."""
    zone = pacing.zone(d.env.cfg)
    local = (NOW.astimezone(zone) if zone else NOW.astimezone()).replace(tzinfo=None)
    pacing.explain_next_slot(d.conn, d.env.cfg, account_id, NOW)
    slots = pacing.day_plan(d.conn, d.env.cfg, d.env.cfg.account(account_id), local.date(), local, [])
    d.conn.commit()
    first = slots[0]
    first_utc = (first.replace(tzinfo=zone) if zone else first.astimezone()).astimezone(timezone.utc)
    return first_utc + timedelta(minutes=1)


def test_ad11_due_slot_is_named_when_would_post_and_null_when_not_posting(d, tmp_path, monkeypatch):
    from loopkit import seed_ready_clip

    d.campaign("cr-1", status="picked")
    clip_file = tmp_path / "due-clip.mp4"
    clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(d.env, campaign_id="cr-1", path=clip_file, platform="instagram")
    d.x("UPDATE clips SET score=80.0 WHERE id=?", (cid,))
    due = _prepare_due_slot(d, "ig1")
    before = d.dump()

    # With an eligible clip: post_plan has action == "would_post" and next_slot_at is non-null (already due, <= now).
    prev1 = d.status(due)
    prev2 = d.status(due)
    desk = Desk(d.env, tmp_path / "tick1", monkeypatch)
    tick1 = desk.tick(now=due)
    assert d.dump() == before, "AD11: computing next_slot_at stores nothing in the database"

    for s in (prev1, prev2, tick1):
        e = plan_entries(s)["ig1"]
        assert e["action"] == "would_post", e
        assert e["next_slot_at"] is not None, e
        assert parse(e["next_slot_at"]) <= due, e
    assert plan_entries(prev1)["ig1"]["next_slot_at"] == plan_entries(prev2)["ig1"]["next_slot_at"]
    assert plan_entries(prev1)["ig1"]["next_slot_at"] == plan_entries(tick1)["ig1"]["next_slot_at"]

    # Past cooldown does not push the due slot into the future: still named when would_post.
    d.kv("cooldown:ig1", iso(due - timedelta(minutes=10)))
    e_past_cd = plan_entries(d.status(due))["ig1"]
    assert e_past_cd["action"] == "would_post" and e_past_cd["next_slot_at"] is not None
    assert parse(e_past_cd["next_slot_at"]) <= due

    # Without any eligible clip at the exact same due time: action != "would_post", so a due value (<= now) is null.
    d.x("DELETE FROM clips")
    before_skip = d.dump()
    prev_skip = d.status(due)
    desk2 = Desk(d.env, tmp_path / "tick2", monkeypatch)
    tick_skip = desk2.tick(now=due)
    assert d.dump() == before_skip
    for s in (prev_skip, tick_skip):
        e = plan_entries(s)["ig1"]
        assert e["action"] != "would_post", e
        assert e["next_slot_at"] is None, "AD11: with nothing to post, a due time (<= now) is null"

    # With nothing to post (action != "would_post"), a future cooldown strictly after now IS named.
    future_cd = due + timedelta(hours=2)
    d.kv("cooldown:ig1", iso(future_cd))
    e_future = plan_entries(d.status(due))["ig1"]
    assert e_future["action"] != "would_post"
    assert parse(e_future["next_slot_at"]) == future_cd.replace(microsecond=0)


def test_ad15_an_account_that_is_switched_off_is_no_account(make_env, tmp_path):
    off = {"id": "tt_off", "platform": "tiktok", "niche": "podcasts", "created_at": "2026-09-01T00:00:00+00:00",
           "active": False}
    d = kit.Db(make_env(accounts=[*kit.ACCOUNTS, off]), tmp_path)
    d.campaign("cr-1", platforms=["tiktok"], cpm_by_platform={"tiktok": 3.0})
    d.clip("clip0", "cr-1", "ready")
    assert [(r["state"], r["why_code"]) for r in d.status()["stored_clips"]] == [("blocked", "no_account")]


# ---- AD27 nothing is left out without saying so ---------------------------------------------------------------------
MARK = "zzmarkerzz"
KEY_LIKE = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0"
LABEL = {"metrics": "rows left out", "campaigns": "rows left out", "submissions": "paid_usd values blanked"}


def entry(table, names):
    return f"unreadable data: {table}: {len(names)} {LABEL[table]} (ids: {', '.join(str(n) for n in names[:5])})"


def unreadable(status):
    return [e for e in status["errors"] if e.startswith("unreadable data")]


def bad_reading(d, views=MARK, ts=None):
    """A reading in B. Returns its name: the rowid."""
    return d.x("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES(1,?,?,0,0,'t')",
               (ts or iso(NOW), views)).lastrowid


def bad_campaign(d, cid, text="{not json " + MARK):
    return d.x("INSERT INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES(?,?,?,?,1.0,'joined',?)",
               (cid, "contentrewards", "", text, iso(NOW))).lastrowid


def bad_paid(d, pid, sid, value=MARK):
    """A submission with a paid amount in B, on its own post. Returns its rowid."""
    d.post(pid, "clip0", posted=NOW - timedelta(days=3))
    return d.x("INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,paid_usd) "
               "VALUES(?,?,'cr-1','submitted','r',?)", (sid, pid, value)).lastrowid


def break_table(d, table, names):
    """One row of B per name, in this order. Returns the names the entry must give."""
    for i, name in enumerate(names):
        if table == "metrics":
            names[i] = bad_reading(d)
        elif table == "campaigns":
            bad_campaign(d, name)
        else:
            bad_paid(d, 100 + i, name)
    return names


def assert_no_broken_value(status):
    assert MARK not in json.dumps(status, default=str)


NAMES = {"metrics": [None] * 7, "campaigns": [f"cr-{c}" for c in "gbfaecd"],
         "submissions": [f"sub-{c}" for c in "gbfaecd"]}


def test_ad27_a_good_database_has_no_entry(d):
    ad26_base(d)
    assert unreadable(d.status()) == []


def test_ad26_a_reading_with_no_view_count_is_not_broken(d):
    ad26_base(d)
    bad_reading(d, views=None)
    assert unreadable(d.status()) == [], "views null is allowed, so nothing was left out"


@pytest.mark.parametrize("n", [1, 5, 6, 7])
@pytest.mark.parametrize("table", list(LABEL))
def test_ad27_one_table_gets_one_entry_with_the_first_five_in_rowid_order(d, table, n):
    ad26_base(d)
    names = break_table(d, table, list(NAMES[table][:n]))
    status = d.status()
    assert unreadable(status) == [entry(table, names)]
    assert_no_broken_value(status)


def test_ad27_three_broken_tables_get_three_entries(d):
    ad26_base(d)
    names = {t: break_table(d, t, list(NAMES[t][:n])) for t, n in zip(LABEL, (2, 6, 1))}
    before = d.dump()
    status = d.status()
    assert sorted(unreadable(status)) == sorted(entry(t, names[t]) for t in LABEL)
    assert d.dump() == before, "the real database is unchanged"
    assert_no_broken_value(status)


@pytest.mark.parametrize("value", [None, "", "   ", b"\x00" + MARK.encode()], ids=["null", "empty", "blank", "blob"])
@pytest.mark.parametrize("table", ["campaigns", "submissions"])
def test_ad27_a_row_without_a_usable_id_is_named_by_its_rowid(d, table, value):
    ad26_base(d)
    rowid = bad_campaign(d, value) if table == "campaigns" else bad_paid(d, 100, value)
    status = d.status()
    assert unreadable(status) == [entry(table, [rowid])]
    assert_no_broken_value(status)


@pytest.mark.parametrize("secret", [
    KEY_LIKE, f"vyro-{KEY_LIKE}", "someone@example.com",
    "a" * 35, "\u00e9" * 35, "/Users/alice/bad-row", "/home/bob/bad-row", "C:\\Users\\carol\\bad-row",
], ids=["key", "slug", "mail", "lower35", "nonascii35", "mac_home", "linux_home", "win_home"])
@pytest.mark.parametrize("table", ["campaigns", "submissions"])
def test_ad27_a_secret_looking_id_is_shown_as_a_campaign_id_would_be(d, table, secret):
    shown = published_id(d, secret)
    assert secret not in shown
    d.reset()
    ad26_base(d)
    bad_campaign(d, secret) if table == "campaigns" else bad_paid(d, 100, secret)
    status = d.status()
    assert unreadable(status) == [entry(table, [shown])]
    assert secret not in json.dumps(status, default=str)
    assert_no_broken_value(status)


@pytest.mark.parametrize("cid", ["3f2b8c1e-9a4d-4e6f-8b2a-1c5d7e9f0a3b", "cr-3f2b8c1e-9a4d-4e6f-8b2a-1c5d7e9f0a3b",
                                 "0123456789ab", "clipster-summer-drop-2"])
def test_ad27_an_id_that_has_the_shape_of_an_id_is_kept(d, cid):
    ad26_base(d)
    bad_campaign(d, cid)
    assert unreadable(d.status()) == [entry("campaigns", [cid])]


def test_ad27_the_published_status_and_the_preview_give_the_same_entries(d, tmp_path, monkeypatch):
    ad26_base(d)
    names = {t: break_table(d, t, list(NAMES[t][:n])) for t, n in zip(LABEL, (6, 2, 3))}
    preview = d.status()
    desk = Desk(d.env, tmp_path, monkeypatch)
    or_end_the_run(120, desk.tick)
    published = json.loads(desk.status_file.read_text(encoding="utf-8"))
    expected = sorted(entry(t, names[t]) for t in LABEL)
    assert sorted(unreadable(published)) == sorted(unreadable(preview)) == expected
    assert_no_broken_value(published)


class _NoCopyConn(sqlite3.Connection):
    """Real sqlite3.Connection whose backup fails so no readable copy can be made."""

    def backup(self, *args, **kwargs):
        raise OSError("no room for a copy")


def _open_no_copy(path):
    conn = sqlite3.connect(str(path), factory=_NoCopyConn)
    conn.row_factory = sqlite3.Row
    return conn


def test_ad27_no_readable_copy_builds_posts_lists_error_and_never_writes_db_in_tick(d, tmp_path, monkeypatch):
    ad26_base(d)
    d.clip("ready-c", "cr-1", "ready")
    d.post(3, "clip0", account="ig1", posted=NOW - timedelta(minutes=5))  # triggers a random pacing draw if called on real db
    before = d.dump()
    assert pacing_keys(d.conn) == 0

    desk = Desk(d.env, tmp_path / "nocopy-tick", monkeypatch)
    no_copy = _open_no_copy(d.env.cfg.db_path)
    try:
        out = remote.tick(
            no_copy, d.env.cfg, now=NOW,
            git=desk.git, runner=desk.runner, loop_alive=desk.alive,
            start_loop=desk.starter, publish=desk.publish,
        )
    finally:
        no_copy.close()

    on_disk = json.loads(desk.status_file.read_text(encoding="utf-8"))
    for status in (out, on_disk):
        assert status["posts"] is not None, "AD27: posts must still be built from the database itself"
        assert sorted(p["id"] for p in status["posts"]) == [1, 2, 3]
        assert {"cr-1", "cr-2"} <= {c["id"] for c in status["campaigns"]}
        assert [e for e in status["errors"] if e.startswith("status copy:")] == [
            "status copy: OSError: no room for a copy"
        ]
        assert unreadable(status) == []
    assert d.dump() == before, "AD27: the real database must never be written when no copy can be made"
    assert pacing_keys(d.conn) == 0


def test_ad27_no_readable_copy_builds_posts_lists_error_and_never_writes_db_in_preview(d, monkeypatch):
    ad26_base(d)
    d.clip("ready-c", "cr-1", "ready")
    before = d.dump()
    assert pacing_keys(d.conn) == 0

    real_connect = sqlite3.connect
    def connect_no_copy(database, *args, **kwargs):
        if str(database) != ":memory:" and "factory" not in kwargs:
            kwargs["factory"] = _NoCopyConn
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_no_copy)
    status = appdata.preview(d.env.cfg.db_path, d.env.home, NOW)

    assert status["posts"] is not None, "AD27: posts must still be built from the database itself"
    assert sorted(p["id"] for p in status["posts"]) == [1, 2]
    assert {"cr-1", "cr-2"} <= {c["id"] for c in status["campaigns"]}
    assert [e for e in status["errors"] if e.startswith("status copy:")] == [
        "status copy: OSError: no room for a copy"
    ]
    assert unreadable(status) == []
    assert d.dump() == before, "AD27: the real database must never be written when no copy can be made"
    assert pacing_keys(d.conn) == 0


def test_ad27_no_readable_copy_with_broken_row_still_leaves_real_db_untouched(d, tmp_path, monkeypatch):
    ad26_base(d)
    bad_reading(d, views="not-a-number")
    before = d.dump()

    desk = Desk(d.env, tmp_path / "nocopy-broken", monkeypatch)
    no_copy = _open_no_copy(d.env.cfg.db_path)
    try:
        status = remote.tick(
            no_copy, d.env.cfg, now=NOW,
            git=desk.git, runner=desk.runner, loop_alive=desk.alive,
            start_loop=desk.starter, publish=desk.publish,
        )
    finally:
        no_copy.close()

    assert status["posts"] is not None
    assert sorted(p["id"] for p in status["posts"]) == [1, 2]
    assert [e for e in status["errors"] if e.startswith("status copy:")] == [
        "status copy: OSError: no room for a copy"
    ]
    assert unreadable(status) == []
    assert d.dump() == before, "AD27: broken rows in the real database must never be deleted when no copy can be made"


def test_ad27_appdata_add_without_copy_never_writes_pacing_draws_to_real_db(d):
    ad26_base(d)
    d.post(3, "clip0", account="ig1", posted=NOW - timedelta(minutes=5))
    before = d.dump()
    assert pacing_keys(d.conn) == 0

    status = {
        "schema": 1, "recent_posts": [], "earnings": {}, "campaigns": [],
        "post_plan": [{"account": "ig1", "action": "skip", "clip": None}],
        "muted": [], "clips": {},
    }
    no_copy = _open_no_copy(d.env.cfg.db_path)
    try:
        appdata.add(status, no_copy, d.env.cfg, NOW, [])
    finally:
        no_copy.close()

    assert status["posts"] is not None and sorted(p["id"] for p in status["posts"]) == [1, 2, 3]
    assert d.dump() == before, "AD27: appdata.add without a copy must never write pacing keys to the real db"
    assert pacing_keys(d.conn) == 0


@prop(40)
@given(n=st.fixed_dictionaries({t: st.integers(0, 8) for t in LABEL}), data=st.data())
def test_ad27_property_each_broken_table_is_reported_once(d, n, data):
    d.reset()
    ad26_base(d)
    names = {}
    for t in data.draw(st.permutations(list(LABEL))):
        ids = [None] * n[t] if t == "metrics" else data.draw(st.permutations(NAMES[t] + ["cr-z9"]))[:n[t]]
        names[t] = break_table(d, t, list(ids))
    status = d.status()
    assert sorted(unreadable(status)) == sorted(entry(t, names[t]) for t in LABEL if names[t])
    assert_no_broken_value(status)


# ---- AD28 failed checks send null ------------------------------------------------------------------------------------
AD28_TABLE = {"blocks": "account_events", "muted": "fix_signatures", "posts_today": "posts"}
AD28_PREFIX = {"blocks": "blocks: ", "muted": "muted lanes: ", "posts_today": "posts today: "}
AD28_EMPTY = {"blocks": [], "muted": [], "posts_today": {}}


def _ad28_seed(d, *, has_block=False, has_mute=False, has_post=False):
    if has_block:
        d.x(
            "INSERT INTO account_events(account_id,ts,kind,detail) VALUES(?,?,?,?)",
            ("ig1", iso(NOW - timedelta(hours=1)), "login_required", "sign in"),
        )
    if has_mute:
        d.x(
            "INSERT INTO fix_signatures(sig,stage,lane,error_type,error_norm,top_frame,classification,repo,"
            "status,count,cycle,first_seen,last_seen,muted_at,bundle_id,note) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("a1b2c3d4e5f6", "post", "post:ig", "RuntimeError", "boom", "post.py:1", "engine", "engine",
             "muted", 3, 1, iso(NOW - timedelta(hours=2)), iso(NOW - timedelta(hours=1)),
             iso(NOW - timedelta(hours=1)), None, ""),
        )
    if has_post:
        d.campaign("cr-1")
        d.clip("clip0", "cr-1", "posted")
        d.post(1, "clip0", account="ig1", platform="instagram", posted=NOW - timedelta(minutes=30))


def _ad28_run(d, tmp_path, monkeypatch, via, tag):
    if via == "preview":
        return appdata.preview(d.env.cfg.db_path, d.env.home, NOW), None
    desk = Desk(d.env, tmp_path / tag, monkeypatch)
    out = desk.tick(now=NOW)
    on_disk = json.loads(desk.status_file.read_text(encoding="utf-8"))
    return out, on_disk


def _ad28_assert_format_nulls(st, null_fields):
    text = remote.format_status(st, now=NOW)
    lines = text.splitlines()
    for field, needle in (("blocks", "block"), ("muted", "muted"), ("posts_today", "posts")):
        matching = [ln for ln in lines if needle in ln.lower() and "unknown" in ln.lower()]
        if field in null_fields:
            assert matching, f"AD28: expected `unknown` for null {field!r} in:\n{text}"
        else:
            assert not matching, f"AD28: unexpected `unknown` for non-null {field!r} in:\n{text}"


def test_ad28_success_with_nothing_found_gives_empty_collections(d, tmp_path, monkeypatch):
    for via in ("tick", "preview"):
        out, on_disk = _ad28_run(d, tmp_path, monkeypatch, via, f"empty-{via}")
        for st in [s for s in (out, on_disk) if s is not None]:
            assert st["blocks"] == []
            assert st["muted"] == []
            assert st["posts_today"] == {}
            for prefix in AD28_PREFIX.values():
                assert not any(e.startswith(prefix) for e in st["errors"]), (via, st["errors"])


@pytest.mark.parametrize("via", ["tick", "preview"])
@pytest.mark.parametrize("failing", [
    ("blocks",),
    ("muted",),
    ("posts_today",),
    ("blocks", "muted"),
    ("blocks", "posts_today"),
    ("muted", "posts_today"),
    ("blocks", "muted", "posts_today"),
], ids=["blocks", "muted", "posts_today", "blocks+muted", "blocks+posts", "muted+posts", "all_three"])
def test_ad28_failed_checks_send_null_alone_and_together(d, tmp_path, monkeypatch, via, failing):
    _ad28_seed(d, has_block=True, has_mute=True, has_post=True)
    for field in failing:
        d.x(f"DROP TABLE {AD28_TABLE[field]}")

    out, on_disk = _ad28_run(d, tmp_path, monkeypatch, via, f"fail-{via}-{'-'.join(failing)}")
    for st in [s for s in (out, on_disk) if s is not None]:
        for field, prefix in AD28_PREFIX.items():
            matched = [e for e in st["errors"] if e.startswith(prefix)]
            if field in failing:
                assert st[field] is None, (via, failing, field, st[field])
                assert matched, f"AD28: missing error line {prefix!r} in {st['errors']}"
            else:
                assert st[field] is not None and st[field], (via, failing, field, st[field])
                assert not matched, f"AD28: unexpected error line {prefix!r} in {st['errors']}"
        _ad28_assert_format_nulls(st, set(failing))


def test_ad28_appdata_add_leaves_null_muted_as_null(d):
    status = {"schema": 1, "recent_posts": [], "earnings": {}, "campaigns": [], "post_plan": [],
              "muted": None, "clips": {}}
    appdata.add(status, d.conn, d.env.cfg, NOW, [])
    assert status["muted"] is None


def test_ad28_format_status_with_null_missing_and_normal_values(d):
    base = {
        "schema": 1,
        "at": iso(NOW),
        "paused": False,
        "loop_alive": True,
        "loop_pids": [4242],
        "clips": {"ready": 1, "posted": 0, "unpostable": 0},
        "errors": [],
    }
    # 1. Missing keys: never raises, prints no `unknown` for those three fields.
    _ad28_assert_format_nulls(dict(base), set())

    # 2. Each key present as null alone and all three together: never raises, prints `unknown`.
    for combo in [("blocks",), ("muted",), ("posts_today",), ("blocks", "muted", "posts_today")]:
        st = dict(base)
        for k in combo:
            st[k] = None
        _ad28_assert_format_nulls(st, set(combo))

    # 3. Normal empty values: never raises, prints no `unknown` for those three fields.
    empty_st = dict(base, blocks=[], muted=[], posts_today={})
    _ad28_assert_format_nulls(empty_st, set())

    # 4. Normal populated values: never raises, prints the entries and no `unknown` for those three fields.
    normal_st = dict(
        base,
        blocks=[{"account": "ig1", "kind": "login_required", "detail": "sign in",
                 "at": iso(NOW - timedelta(hours=1)), "until": iso(NOW + timedelta(hours=47))}],
        muted=[{"lane": "post:ig", "sig": "a1b2c3d4e5f6", "status": "muted", "muted_at": iso(NOW)}],
        posts_today={"ig1": 2},
    )
    _ad28_assert_format_nulls(normal_st, set())
    normal_text = remote.format_status(normal_st, now=NOW)
    assert "login_required" in normal_text and "post:ig" in normal_text and "ig1" in normal_text


_ad28_counter = [0]


@prop(30)
@given(
    drop_blocks=st.booleans(),
    drop_muted=st.booleans(),
    drop_posts=st.booleans(),
    has_block=st.booleans(),
    has_mute=st.booleans(),
    has_post=st.booleans(),
    via=st.sampled_from(["tick", "preview"]),
)
def test_ad28_property_failed_checks_send_null(
    d, tmp_path, monkeypatch, drop_blocks, drop_muted, drop_posts, has_block, has_mute, has_post, via
):
    d.conn.executescript(db.SCHEMA)
    d.conn.commit()
    d.reset()
    _ad28_seed(d, has_block=has_block, has_mute=has_mute, has_post=has_post)

    dropped = set()
    for field, flag in (("blocks", drop_blocks), ("muted", drop_muted), ("posts_today", drop_posts)):
        if flag:
            d.x(f"DROP TABLE {AD28_TABLE[field]}")
            dropped.add(field)

    _ad28_counter[0] += 1
    out, on_disk = _ad28_run(d, tmp_path, monkeypatch, via, f"prop-{_ad28_counter[0]}")
    seeded = {"blocks": has_block, "muted": has_mute, "posts_today": has_post}

    for st in [s for s in (out, on_disk) if s is not None]:
        for field, prefix in AD28_PREFIX.items():
            matched = [e for e in st["errors"] if e.startswith(prefix)]
            if field in dropped:
                assert st[field] is None, (via, dropped, field, st[field])
                assert matched, (via, dropped, field, st["errors"])
            else:
                assert not matched, (via, dropped, field, st["errors"])
                if seeded[field]:
                    assert st[field] != AD28_EMPTY[field] and st[field] is not None, (via, field, st[field])
                else:
                    assert st[field] == AD28_EMPTY[field], (via, field, st[field])
        _ad28_assert_format_nulls(st, dropped)
