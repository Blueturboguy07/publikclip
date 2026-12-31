"""Payment explanations and total thresholds through the offline status and database surfaces."""

from datetime import timedelta
from fractions import Fraction
import json
import re

import pytest
from hypothesis import HealthCheck, example, given, seed, settings
from hypothesis import strategies as st

import appdatakit as kit
from autoclip import db, profit, unpaid
from test_remote import Desk


CID = "cr-1"
SEED = 20261229


@pytest.fixture
def d(make_env, tmp_path):
    return kit.Db(make_env(accounts=kit.ACCOUNTS), tmp_path)


def payment_property(test):
    return seed(SEED)(settings(max_examples=40, deadline=None, database=None,
                               suppress_health_check=[HealthCheck.function_scoped_fixture])(test))


def post(d, pid=1, *, cid=CID, sub=None, views=None, likes=0, comments=0,
         warm=False, known_clip=True, platform="instagram", **post_fields):
    clip = f"payment-clip-{pid}"
    if known_clip:
        d.clip(clip, cid, "posted")
    if warm:
        d.warm(clip)
    d.post(pid, clip, posted=kit.NOW - timedelta(days=2), platform=platform, **post_fields)
    if sub is not None:
        d.sub(pid, cid, **sub)
    if views is not None:
        d.metric(pid, views + 1, at=kit.NOW - timedelta(hours=2))
        d.x("INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES(?, ?, ?, ?, ?, 't')",
            (pid, kit.iso(kit.NOW - timedelta(hours=1)), views, likes, comments))


def entries(status, pid):
    for key in ("posts", "recent_posts"):
        entry = next((p for p in status[key] or [] if p["id"] == pid), None)
        assert entry is not None, (f"post {pid} missing from {key}", status[key], status["errors"])
        yield key, entry


def reason(status, code, *, pid=1, have=None, need=None, also=(), text=None):
    for key, entry in entries(status, pid):
        got = entry["pay_reason"]
        assert set(got) == {"code", "text", "have", "need", "also"}, (key, got)
        assert (got["code"], got["have"], got["need"], got["also"]) == (code, have, need, list(also)), (key, got)
        assert isinstance(got["text"], str) and got["text"].strip(), (key, got)
        if text:
            assert text(got["text"]), (key, got)


def states_lower_bound(value):
    return "lower bound" in value.lower() or "at least" in value.lower()


def test_ad30_pebblo_total_in_published_json(d, tmp_path, monkeypatch):
    d.campaign(CID, title="Pebblo", status="joined", min_views=0)
    post(d, sub={"cr_status": "Pending", "cr_views": 5000, "views_to_min": 6667}, views=6667)
    desk = Desk(d.env, tmp_path / "desk", monkeypatch)
    desk.tick(now=kit.NOW)
    status = json.loads(desk.status_file.read_text(encoding="utf-8"))
    reason(status, "below_min_views", have=5000, need=6667, also=["waiting_review"],
           text=lambda value: value == "5,000 of 6,667 views needed")
    assert next(c for c in status["campaigns"] if c["id"] == CID)["need"]["instagram"] == 6667


def test_ad30_foltyn_rejected_before_missing_views(d):
    d.campaign(CID, title="Foltyn", status="joined", min_views=0)
    post(d, sub={"cr_status": " Rejected ", "cr_views": 1243, "views_to_min": 25000,
                 "rejection_note": "Clip does not follow the brief"}, views=30000)
    reason(d.status(), "rejected", also=["below_min_views"],
           text=lambda value: "Clip does not follow the brief" in value)


@pytest.mark.parametrize("comments,expected", [(5, 0.25), (None, 0.2)])
def test_ad30_vw10_vw11_engagement_rejection(d, comments, expected):
    d.campaign(CID, min_views=0, min_engagement_pct=0.5, brief_text="Minimum engagement rate: 0.75%.")
    post(d, sub={"cr_status": "Rejected", "cr_views": 11000, "views_to_min": 6000,
                 "rejection_note": "Engagement is way too low"}, views=10000, likes=20, comments=comments)

    def wording(value):
        percentages = {float(pct) for pct in re.findall(r"(\d+(?:\.\d+)?)\s*%", value)}
        return ("Engagement is way too low" in value and {0.75, expected} <= percentages
                and (comments is not None or states_lower_bound(value)))

    reason(d.status(), "rejected", have=expected, need=0.75, text=wording)


@pytest.mark.parametrize("note", ["Too few likes", "Too few comments", "Too few interactions"])
def test_ad30_engagement_note_keywords_keep_known_requirement(d, note):
    d.campaign(CID, min_engagement_pct=0.75)
    post(d, sub={"cr_status": "rejected", "rejection_note": note})
    reason(d.status(), "rejected", need=0.75, text=lambda value: note in value and "0.75%" in value)


@pytest.mark.parametrize("market_views,public_views,code,have,need,also", [
    (6666, 6667, "below_min_views", 6666, 6667, ["waiting_review"]),
    (6667, 6666, "waiting_review", None, None, []),
    (None, 6666, "below_min_views", 6666, 6667, ["waiting_review"]),
    (0, 6667, "below_min_views", 0, 6667, ["waiting_review"]),
    (None, None, "waiting_review", None, None, []),
])
def test_ad30_view_count_boundary_and_fallback(d, market_views, public_views, code, have, need, also):
    d.campaign(CID, min_views=0)
    post(d, sub={"cr_status": " PENDING ", "views_to_min": 6667, "cr_views": market_views}, views=public_views)
    reason(d.status(), code, have=have, need=need, also=also)


@pytest.mark.parametrize("sub,code,also", [
    ({"status": " REJECTED "}, "rejected", ["below_min_views"]),
    ({"status": "Approved", "cr_status": " "}, "below_min_views", ["approved_waiting_payout"]),
    ({"status": " Submitted "}, "below_min_views", []),
    ({"cr_status": " APPROVED ", "cr_views": 6667}, "approved_waiting_payout", []),
    ({"cr_status": "missing_on_cr", "status": "rejected"}, "unknown", []),
    ({"cr_status": "unrecognized", "status": "approved"}, "unknown", []),
])
def test_ad30_local_status_fallback_only_without_marketplace_status(d, sub, code, also):
    d.campaign(CID, min_views=0)
    post(d, sub={"views_to_min": 6667, **sub}, views=5000)
    amounts = {"have": 5000, "need": 6667} if code == "below_min_views" else {}
    reason(d.status(), code, also=also, **amounts)


@pytest.mark.parametrize("paid", [
    {"paid_usd": 0.004}, {"payout_status": " Paid "}, {"payout_status": " COMPLETE "},
    {"payout_status": " Completed "}, {"cr_status": " PAID "}, {"status": " pAiD "},
])
def test_ad30_each_paid_signal_wins(d, paid):
    d.campaign(CID, min_views=0, min_engagement_pct=0.75)
    post(d, sub={"cr_status": "Pending", "cr_views": 5000, "views_to_min": 6667,
                 "paid_usd": 0, **paid}, views=5000)
    reason(d.status(), "paid", text=lambda value: "paid" in value.lower())


@pytest.mark.parametrize("case,code", [
    ("published", "not_handed_in"), ("no_url", "unknown"), ("failed", "unknown"),
    ("unknown_campaign", "unknown"), ("unpaid", "unknown"), ("warm", "unknown"),
    ("unknown_clip", "unknown"), ("unreadable_submissions", "unknown"),
])
def test_ad30_not_handed_in_requires_every_precondition(d, case, code):
    d.campaign(CID, min_views=0)
    cid = {"unpaid": unpaid.CAMPAIGN_ID, "unknown_campaign": "missing"}.get(case, CID)
    post(d, cid=cid, warm=case == "warm", known_clip=case != "unknown_clip",
         status="failed" if case == "failed" else "published",
         url="" if case == "no_url" else "https://www.instagram.com/reel/P1/")
    if case == "unreadable_submissions":
        d.x("DROP TABLE submissions")
    status = d.status()
    reason(status, code)
    if case == "unpaid":
        for _, entry in entries(status, 1):
            assert (entry["unpaid"], entry["views"], entry["est_payable_usd"]) == (True, None, 0.0)


@pytest.mark.parametrize("views,likes,comments,required,code,have", [
    (1000000, 7499, 0, 0.75, "low_engagement", 0.7499),
    (10000000, 74999, 0, 0.75, "low_engagement", 0.75),
    (10000, 50, 25, 0.75, "waiting_review", None),
    (10000, 75, None, 0.75, "waiting_review", None),
    (10000, 50, None, 0.75, "low_engagement", 0.5),
    (10000, 0, 0, 0.75, "low_engagement", 0.0),
    (10000, None, 4, 0.75, "waiting_review", None),
    (0, 0, 0, 0.75, "waiting_review", None),
    (None, 0, 0, 0.75, "waiting_review", None),
    (10000, 50, 0, None, "waiting_review", None),
])
def test_ad30_vw11_vw12_engagement_boundary_and_unknowns(d, views, likes, comments, required, code, have):
    d.campaign(CID, min_views=0, min_engagement_pct=required)
    post(d, sub={"cr_status": "Pending", "paid_usd": 0}, views=views, likes=likes, comments=comments)
    if code == "waiting_review":
        reason(d.status(), code)
    else:
        def wording(value):
            value = value.lower()
            if comments is None:
                return states_lower_bound(value) and "may" in value and "below" in value and "0.75%" in value
            return "likely" in value and "reject" in value

        reason(d.status(), code, have=have, need=required, also=["waiting_review"], text=wording)


@pytest.mark.parametrize("sub,also", [
    ({"cr_status": "pending"}, ["low_engagement", "waiting_review"]),
    ({"cr_status": "rejected"}, ["below_min_views"]),
    ({"cr_status": "approved"}, ["approved_waiting_payout"]),
])
def test_ad30_all_matching_reasons_are_in_priority_order(d, sub, also):
    d.campaign(CID, min_views=0, min_engagement_pct=0.75)
    post(d, sub={"views_to_min": 6667, **sub}, views=5000, likes=10)
    if sub["cr_status"] == "rejected":
        reason(d.status(), "rejected", also=also)
    else:
        reason(d.status(), "below_min_views", have=5000, need=6667, also=also)


@payment_property
@given(
    pair=st.sampled_from([
        (" PaId ", " submitted "), ("Rejected", "paid"), ("rejected", "submitted"),
        ("Pending", "rejected"), ("Approved", "submitted"), ("missing_on_cr", "rejected"),
        (None, " Approved "), ("", "rejected"), (None, "Submitted"), (None, "expired"),
    ]),
    market=st.one_of(st.none(), st.integers(0, 20000)),
    public=st.one_of(st.none(), st.integers(0, 20000)),
    total=st.one_of(st.none(), st.integers(1, 20000)),
    payout=st.sampled_from([None, "processing", " COMPLETE "]),
    amount=st.sampled_from([None, 0.0, 0.004, 2.5]),
    likes=st.one_of(st.none(), st.integers(0, 100)),
    comments=st.one_of(st.none(), st.integers(0, 30)),
)
@example(pair=("Pending", "submitted"), market=4999, public=5000, total=5000,
         payout=None, amount=0.0, likes=10, comments=0)
def test_ad30_property_reason_priority(d, pair, market, public, total, payout, amount, likes, comments):
    d.reset()
    d.campaign(CID, min_views=0, min_engagement_pct=0.75)
    review, local = pair
    post(d, sub={"cr_status": review, "status": local, "cr_views": market, "views_to_min": total,
                 "payout_status": payout, "paid_usd": amount}, views=public, likes=likes, comments=comments)
    m, s, q = map(kit.low, (review, local, payout))
    if (amount or 0) > 0 or q == "complete" or "paid" in (m, s):
        reason(d.status(), "paid")
        return
    effective = m or s
    have = market if market is not None else public
    ratio = Fraction(100 * (likes + (comments or 0)), public) if public and likes is not None else None
    conditions = [
        (effective == "rejected", "rejected", None, None),
        (effective in {"pending", "approved", "rejected", "submitted"}
         and have is not None and total is not None and have < total, "below_min_views", have, total),
        (m == "pending" and ratio is not None and ratio < Fraction(3, 4), "low_engagement",
         round(float(ratio), 4) if ratio is not None else None, 0.75),
        (m == "pending", "waiting_review", None, None),
        (effective == "approved", "approved_waiting_payout", None, None),
    ]
    expected = [case[1:] for case in conditions if case[0]]
    (code, have, need), *rest = expected or [("unknown", None, None)]
    reason(d.status(), code, have=have, need=need, also=[entry[0] for entry in rest])


def reopen_legacy(d):
    # These rows use the old semantics and predate the upgrade's bookkeeping.
    d.x("DELETE FROM kv")
    d.x("PRAGMA user_version = 0")
    reopen(d)


def reopen(d):
    d.conn.close()
    d.env.conn = db.connect(d.env.cfg)


def stored_thresholds(d):
    return {row["post_id"]: (row["cr_views"], row["views_to_min"])
            for row in d.rows("SELECT post_id, cr_views, views_to_min FROM submissions")}


def check_upgrade(d, expected):
    reopen_legacy(d)
    first = stored_thresholds(d)
    snapshot = d.dump()
    reopen(d)
    assert d.dump() == snapshot
    assert first == stored_thresholds(d) == expected


MARKETS = [("vyro", "vyro-gaming-test"), ("clipster", "clipster-gaming-test"), ("contentrewards", CID)]


@pytest.mark.parametrize("source,cid", MARKETS)
def test_ad20_legacy_upgrade_is_market_specific_and_idempotent(d, source, cid):
    d.campaign(cid, source=source, min_views=0)
    legacy = [(5000, 1667), (0, 100), (5000, 0), (None, 10), (123, None)]
    for pid, (views, threshold) in enumerate(legacy, 1):
        post(d, pid, cid=cid, views=20000, sub={"cr_views": views, "views_to_min": threshold})
    converted = [(5000, 6667), (0, 100), (5000, None), (None, None), (123, None)]
    check_upgrade(d, dict(enumerate(legacy if source == "contentrewards" else converted, 1)))


@payment_property
@given(
    rows=st.lists(st.tuples(st.sampled_from(MARKETS),
                           st.one_of(st.none(), st.integers(0, 100000)),
                           st.one_of(st.none(), st.integers(0, 100000))), min_size=1, max_size=5),
)
def test_ad20_property_legacy_conversion(d, rows):
    d.reset()
    for source, cid in MARKETS:
        d.campaign(cid, source=source, min_views=0)
    expected = {}
    for pid, ((source, cid), views, threshold) in enumerate(rows, 1):
        post(d, pid, cid=cid, sub={"cr_views": views, "views_to_min": threshold})
        if source != "contentrewards":
            threshold = views + threshold if views is not None and threshold else None
        expected[pid] = (views, threshold)
    check_upgrade(d, expected)


def test_ad5_ad7_ad8_ad20_pr3_thresholds_flow_to_status_and_profit(d):
    d.campaign(CID, status="joined", min_views=0, platforms=["instagram", "youtube"])
    post(d, 1, views=7000, sub={"views_to_min": 6667})
    post(d, 2, views=7000, sub={"views_to_min": 9000, "cr_views": 1234})
    post(d, 3, views=7000, sub={})
    post(d, 4, platform="youtube", views=7000, sub={"views_to_min": 4000})
    profit.update(d.conn, d.env.cfg, kit.NOW)
    status = d.status()
    campaign = next(c for c in status["campaigns"] if c["id"] == CID)
    assert campaign["need"] == {"instagram": 6667, "youtube": 4000}
    for pid, need in enumerate((6667, 9000, 6667, 4000), 1):
        for _, entry in entries(status, pid):
            assert entry["need"] == need
            if pid == 2:
                assert entry["est_payable_usd"] == 0.0
            else:
                assert entry["est_payable_usd"] == entry["est_usd"] > 0
    assert status["earnings"]["est_payable_posts"] == 4
    assert status["earnings"]["est_payable_usd"] == round(sum(p["est_usd"] for p in status["posts"] if p["id"] != 2), 2)
    rank = campaign["profit"]
    assert rank is not None
    assert rank["need"] == {"instagram": 6667, "youtube": 4000}[rank["platform"]]
