"""Views and money in the remote status report (spec-rules.md, Part B).

Written from the spec and the public contract only (autoclip.remote.tick, autoclip.remote.format_status,
autoclip.track.estimate_usd, the metrics and submissions tables as the other suites seed them). Nothing here reads the
implementation.

What the spec fixes, and how each part is checked:
  B1. Each `recent_posts` row gains views (latest stored count by metrics.ts, else None), views_at (that ts, else ""),
      est_usd (track.estimate_usd(campaign, platform, views) rounded to 2 places when the post has a submission that is
      not "rejected" and has views, else 0.0) and paid_usd (the submission's paid amount, 2 places, 0.0 when none).
  B2. Top level `earnings` over ALL posts with a post url, not only the 15 recent ones: posts, tracked, views, est_usd,
      paid_usd, rejected, last_tracked.
  B3. A failure while building them never breaks the tick: the error goes to status["errors"], earnings is {}.
  B4. format_status prints one "earnings:" line and shows views on each recent post line when known.

Oracle for money: `autoclip.track.estimate_usd` itself, called with the stored campaign (db.get_campaign), the post's
platform and the stored views. The test never invents a fee or a cap.

Assumptions where the spec is open (marked ASSUMPTION where used):
  * the earnings total of est_usd is the sum of the per post est_usd, rounded to 2 places; whether each post is rounded
    first or only the sum is open, so either result is accepted;
  * "posts with a post url" are the posts the report calls published: posts with no url (failed, pending) are not in
    the totals.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest

from loopkit import neutralize_stages  # noqa: F401
from test_remote_visibility import NOW, errors_of, fmt, lines_of, overlay, world  # noqa: F401  (world is a fixture)

ROW_KEYS = ("views", "views_at", "est_usd", "paid_usd")
EARNINGS_KEYS = {"posts", "tracked", "views", "est_usd", "paid_usd", "rejected", "last_tracked",
                 "est_payable_usd", "est_payable_posts",  # AD8
                 "views_with_warmups"}  # AD18
CID = "cr-money"


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def iso(dt) -> str:
    return dt.isoformat()


def money_campaign(world, cid: str = CID, **over):
    """Instagram pays 3.0 and youtube 6.0 per 1,000 views, so a wrong platform in the estimate shows."""
    kw = dict(platforms=["instagram", "youtube"], cpm_by_platform={"instagram": 3.0, "youtube": 6.0})
    kw.update(over)
    return world.podcast(cid, f"Podcast {cid}", **kw)


def post(world, hours: float, *, cid: str = CID, account: str = "ig1", platform: str = "instagram",
         status: str = "published", url: str | None = None) -> int:
    kw = {}
    if url is not None:
        kw["post_url"] = url
    return world.env.seed.post(account, NOW - timedelta(hours=hours), platform=platform, campaign_id=cid,
                               status=status, **kw)


def metric(world, pid: int, when, views: int) -> str:
    ts = iso(when)
    world.env.conn.execute("INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,?,?,?)",
                           (pid, ts, views, 0, 0, "public"))
    world.env.conn.commit()
    return ts


def submit(world, pid: int, status: str = "submitted", paid: float | None = None, cid: str = CID) -> int:
    sid = world.env.seed.submission(pid, cid, status=status, ref=f"mk-{pid}")
    if paid is not None:
        world.env.conn.execute("UPDATE submissions SET paid_usd=? WHERE id=?", (paid, sid))
        world.env.conn.commit()
    return sid


def estimate(world, cid: str, platform: str, views: int) -> float:
    from autoclip import db, track

    return float(track.estimate_usd(db.get_campaign(world.env.conn, cid), platform, views))


def row_of(st: dict, pid: int) -> dict:
    (row,) = [r for r in st["recent_posts"] if r["id"] == pid]
    return row


def near_either(got: float, raw_values: list[float]) -> bool:
    """ASSUMPTION: the total is the sum of per post values rounded to 2 places, either rounded before or after."""
    a = round(sum(raw_values), 2)
    b = round(sum(round(v, 2) for v in raw_values), 2)
    return abs(got - a) < 1e-9 or abs(got - b) < 1e-9


# ================================================================================================================
# setup sanity
# ================================================================================================================
def test_setup_the_estimate_oracle_pays_something_and_differs_by_platform(world):
    money_campaign(world)
    ig, yt = estimate(world, CID, "instagram", 40000), estimate(world, CID, "youtube", 40000)
    assert ig > 0 and yt > 0 and ig != yt, (ig, yt)


# ================================================================================================================
# B1: the row keys
# ================================================================================================================
def test_every_recent_post_row_has_the_four_new_keys_with_their_types(world):
    money_campaign(world)
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), 40000)
    submit(world, pid, "approved", paid=3.5)
    row = row_of(world.tick(), pid)
    for key in ROW_KEYS:
        assert key in row, f"{key} missing from {row}"
    assert isinstance(row["views"], int) and not isinstance(row["views"], bool)
    assert isinstance(row["views_at"], str)
    assert isinstance(row["est_usd"], float) and isinstance(row["paid_usd"], float)


def test_a_post_with_no_metrics_has_null_views_empty_views_at_and_zero_money(world):
    money_campaign(world)
    pid = post(world, 5)
    row = row_of(world.tick(), pid)
    assert row["views"] is None and row["views_at"] == ""
    assert row["est_usd"] == 0.0 and row["paid_usd"] == 0.0
    assert isinstance(row["est_usd"], float) and isinstance(row["paid_usd"], float)


def test_a_post_with_a_submission_but_no_metrics_still_has_zero_estimate(world):
    money_campaign(world)
    pid = post(world, 5)
    submit(world, pid, "submitted")
    row = row_of(world.tick(), pid)
    assert row["views"] is None and row["est_usd"] == 0.0


def test_views_are_the_newest_snapshot_by_ts_not_by_insertion_order(world):
    money_campaign(world)
    pid = post(world, 30)
    newest = metric(world, pid, NOW - timedelta(hours=2), 31000)       # inserted first, newest by time
    metric(world, pid, NOW - timedelta(hours=20), 9000)                # older snapshots inserted later
    metric(world, pid, NOW - timedelta(hours=10), 20000)
    row = row_of(world.tick(), pid)
    assert row["views"] == 31000
    assert row["views_at"] == newest


def test_views_are_the_latest_count_not_the_sum_of_snapshots(world):
    money_campaign(world)
    pid = post(world, 30)
    metric(world, pid, NOW - timedelta(hours=20), 1000)
    metric(world, pid, NOW - timedelta(hours=2), 1500)
    assert row_of(world.tick(), pid)["views"] == 1500


def test_a_snapshot_with_zero_views_is_a_stored_count(world):
    money_campaign(world)
    pid = post(world, 5)
    ts = metric(world, pid, NOW - timedelta(hours=1), 0)
    row = row_of(world.tick(), pid)
    assert row["views"] == 0 and row["views_at"] == ts, "zero is stored, so it is not null"


def test_each_row_reads_only_its_own_metrics(world):
    money_campaign(world)
    a, b, c = post(world, 3), post(world, 6, account="yt1", platform="youtube"), post(world, 9)
    metric(world, a, NOW - timedelta(hours=1), 111)
    ts_b = metric(world, b, NOW - timedelta(hours=2), 222)
    st = world.tick()
    assert (row_of(st, a)["views"], row_of(st, b)["views"], row_of(st, c)["views"]) == (111, 222, None)
    assert row_of(st, b)["views_at"] == ts_b and row_of(st, c)["views_at"] == ""


@pytest.mark.parametrize("status", ["submitted", "approved", "paid", "pending", "expired"])
def test_the_estimate_is_the_track_estimate_rounded_for_a_post_with_a_submission_that_is_not_rejected(world, status):
    money_campaign(world)
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), 12347)
    submit(world, pid, status)
    want = round(estimate(world, CID, "instagram", 12347), 2)
    row = row_of(world.tick(), pid)
    assert want > 0, "setup"
    assert row["est_usd"] == want, (status, row)


def test_the_estimate_uses_the_posts_own_platform_rate(world):
    money_campaign(world)
    ig = post(world, 5)
    yt = post(world, 6, account="yt1", platform="youtube")
    for pid in (ig, yt):
        metric(world, pid, NOW - timedelta(hours=1), 40000)
        submit(world, pid, "submitted")
    st = world.tick()
    assert row_of(st, ig)["est_usd"] == round(estimate(world, CID, "instagram", 40000), 2)
    assert row_of(st, yt)["est_usd"] == round(estimate(world, CID, "youtube", 40000), 2)
    assert row_of(st, ig)["est_usd"] != row_of(st, yt)["est_usd"]


def test_the_estimate_uses_the_latest_views_not_an_older_snapshot(world):
    money_campaign(world)
    pid = post(world, 30)
    metric(world, pid, NOW - timedelta(hours=20), 5000)
    metric(world, pid, NOW - timedelta(hours=2), 40000)
    submit(world, pid)
    assert row_of(world.tick(), pid)["est_usd"] == round(estimate(world, CID, "instagram", 40000), 2)


def test_a_post_without_a_submission_earns_zero_even_with_views(world):
    money_campaign(world)
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), 40000)
    row = row_of(world.tick(), pid)
    assert row["views"] == 40000
    assert row["est_usd"] == 0.0


def test_a_rejected_submission_earns_zero_even_with_views(world):
    money_campaign(world)
    ok, bad = post(world, 5), post(world, 6)
    for pid in (ok, bad):
        metric(world, pid, NOW - timedelta(hours=1), 40000)
    submit(world, ok, "submitted")
    submit(world, bad, "rejected")
    st = world.tick()
    assert row_of(st, ok)["est_usd"] > 0, "control: the same post with a live submission earns"
    assert row_of(st, bad)["est_usd"] == 0.0 and row_of(st, bad)["views"] == 40000


def test_paid_usd_is_the_submissions_paid_amount_rounded_to_two_places(world):
    money_campaign(world)
    a, b, c = post(world, 3), post(world, 6), post(world, 9)
    submit(world, a, "paid", paid=4.2567)
    submit(world, b, "approved", paid=12.5)
    submit(world, c, "submitted")                      # nothing paid
    st = world.tick()
    assert row_of(st, a)["paid_usd"] == 4.26
    assert row_of(st, b)["paid_usd"] == 12.5
    assert row_of(st, c)["paid_usd"] == 0.0 and isinstance(row_of(st, c)["paid_usd"], float)


def test_a_post_without_a_submission_has_zero_paid(world):
    money_campaign(world)
    pid = post(world, 5)
    assert row_of(world.tick(), pid)["paid_usd"] == 0.0


def test_the_old_row_fields_are_untouched(world):
    money_campaign(world)
    pid = post(world, 5, url="https://www.instagram.com/reel/KEEP1/")
    submit(world, pid, "submitted")
    row = row_of(world.tick(), pid)
    assert row["url"] == "https://www.instagram.com/reel/KEEP1/" and row["submission"] == "submitted"
    assert row["status"] == "published" and row["account"] == "ig1" and row["platform"] == "instagram"
    assert row["submission_ref"] == f"mk-{pid}"


def test_a_post_that_failed_has_zero_money_and_still_a_row(world):
    money_campaign(world)
    pid = post(world, 5, status="failed", url=None)
    world.env.conn.execute("UPDATE posts SET post_url=NULL WHERE id=?", (pid,))
    world.env.conn.commit()
    row = row_of(world.tick(), pid)
    assert row["views"] is None and row["est_usd"] == 0.0 and row["paid_usd"] == 0.0


# ================================================================================================================
# B2: the earnings block
# ================================================================================================================
def test_with_no_posts_the_earnings_are_all_zero(world):
    money_campaign(world)
    st = world.tick()
    assert st["earnings"] == {"posts": 0, "tracked": 0, "views": 0, "est_usd": 0.0, "paid_usd": 0.0, "rejected": 0,
                              "last_tracked": "", "est_payable_usd": None, "est_payable_posts": 0,
                              "views_with_warmups": None}
    assert errors_of(st) == []


def test_the_earnings_block_has_exactly_the_documented_keys_and_types(world):
    money_campaign(world)
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), 40000)
    submit(world, pid, "paid", paid=2.0)
    e = world.tick()["earnings"]
    assert set(e) == EARNINGS_KEYS, e
    for key in ("posts", "tracked", "views", "rejected"):
        assert isinstance(e[key], int) and not isinstance(e[key], bool), (key, e[key])
    assert isinstance(e["est_usd"], float) and isinstance(e["paid_usd"], float)
    assert isinstance(e["last_tracked"], str)


class Shelf:
    """18 published posts (more than the 15 the report lists), a mix of tracked, untracked, rejected and paid ones, plus
    posts with no url. Everything the totals should be is worked out here from the oracle, not from the tick."""

    def __init__(self, world) -> None:
        money_campaign(world)
        self.world = world
        self.rows: list[dict] = []
        for i in range(18):
            platform, account = ("instagram", "ig1") if i % 2 == 0 else ("youtube", "yt1")
            pid = post(world, 400 - i * 10, account=account, platform=platform)
            row = dict(pid=pid, platform=platform, views=None, ts="", sub=None, paid=0.0, est_raw=0.0)
            if i % 2 == 0:  # tracked: two snapshots, the newer one is the count
                metric(world, pid, NOW - timedelta(hours=300 - i), 500 + i)
                row["ts"] = metric(world, pid, NOW - timedelta(hours=100 - i), 12347 + i * 1000)
                row["views"] = 12347 + i * 1000
            if i % 3 == 0:
                row["sub"] = "submitted"
            elif i % 3 == 1:
                row["sub"] = "rejected"
            if row["sub"]:
                paid = (1.234 + i) if i % 6 == 0 else None
                submit(world, pid, row["sub"], paid=paid)
                row["paid"] = paid or 0.0
            if row["sub"] and row["sub"] != "rejected" and row["views"] is not None:
                row["est_raw"] = estimate(world, CID, platform, row["views"])
            self.rows.append(row)
        # posts that are not published: no url, with a rejected submission and metrics that must not count
        for k in range(2):
            pid = post(world, 2 + k, status="failed")
            world.env.conn.execute("UPDATE posts SET post_url=NULL WHERE id=?", (pid,))
            world.env.conn.commit()
            metric(world, pid, NOW - timedelta(minutes=5), 999999)
            submit(world, pid, "rejected")

    @property
    def expected(self) -> dict:
        tracked = [r for r in self.rows if r["views"] is not None]
        return dict(
            posts=len(self.rows), tracked=len(tracked), views=sum(r["views"] for r in tracked),
            paid=round(sum(r["paid"] for r in self.rows), 2),
            rejected=sum(1 for r in self.rows if r["sub"] == "rejected"),
            last=max(r["ts"] for r in tracked), raw=[r["est_raw"] for r in self.rows])


def test_earnings_count_all_published_posts_not_only_the_fifteen_listed(world):
    shelf = Shelf(world)
    st = world.tick()
    assert len([r for r in st["recent_posts"]]) == 15, "setup: the list is cut at 15"
    e = st["earnings"]
    assert e["posts"] == shelf.expected["posts"] == 18, "all published posts, listed or not"


def test_tracked_is_the_number_of_posts_with_a_stored_view_count(world):
    shelf = Shelf(world)
    assert world.tick()["earnings"]["tracked"] == shelf.expected["tracked"] == 9


def test_views_are_the_sum_of_each_posts_latest_count(world):
    shelf = Shelf(world)
    assert world.tick()["earnings"]["views"] == shelf.expected["views"]


def test_est_usd_adds_up_the_estimates_of_non_rejected_submissions_with_views(world):
    shelf = Shelf(world)
    got = world.tick()["earnings"]["est_usd"]
    assert sum(1 for v in shelf.expected["raw"] if v > 0) >= 2, "setup: several posts earn"
    assert near_either(got, shelf.expected["raw"]), (got, shelf.expected["raw"])
    assert abs(got - round(got, 2)) < 1e-9, "rounded to 2 places"


def test_paid_usd_adds_up_every_posts_paid_amount_including_old_ones(world):
    shelf = Shelf(world)
    got = world.tick()["earnings"]["paid_usd"]
    raw = [r["paid"] for r in shelf.rows]
    assert near_either(got, raw) and got > 0, (got, raw)   # K2: the rounded sum or the sum of rounded rows
    oldest = shelf.rows[0]
    assert oldest["paid"] > 0, "setup: the oldest post (outside the 15 listed) is paid"
    assert oldest["pid"] not in [r["id"] for r in world.tick()["recent_posts"]]


def test_rejected_counts_the_rejected_submissions_of_published_posts_only(world):
    shelf = Shelf(world)
    # ASSUMPTION: submissions of posts without a url (the two failed posts) are outside the "posts with a post url" scope
    assert world.tick()["earnings"]["rejected"] == shelf.expected["rejected"] == 6


def test_last_tracked_is_the_newest_metrics_ts(world):
    shelf = Shelf(world)
    got = world.tick()["earnings"]["last_tracked"]
    assert got == shelf.expected["last"]
    newer = metric(world, shelf.rows[2]["pid"], NOW - timedelta(minutes=1), 20000)
    assert world.tick()["earnings"]["last_tracked"] == newer


def test_a_post_with_several_snapshots_counts_as_one_tracked_post_with_its_latest_views(world):
    money_campaign(world)
    pid = post(world, 40)
    for hours, v in ((30, 100), (20, 200), (10, 300)):
        metric(world, pid, NOW - timedelta(hours=hours), v)
    e = world.tick()["earnings"]
    assert e["posts"] == 1 and e["tracked"] == 1 and e["views"] == 300


def test_posts_without_a_url_are_not_counted_as_posts(world):
    money_campaign(world)
    ok = post(world, 5)
    bad = post(world, 6, status="failed")
    world.env.conn.execute("UPDATE posts SET post_url=NULL WHERE id=?", (bad,))
    world.env.conn.commit()
    metric(world, bad, NOW - timedelta(hours=1), 5000)
    e = world.tick()["earnings"]
    assert e["posts"] == 1 and e["tracked"] == 0 and e["views"] == 0, "the failed post is outside every total"
    metric(world, ok, NOW - timedelta(hours=1), 5000)
    assert world.tick()["earnings"]["tracked"] == 1


def test_a_rejected_post_adds_views_but_no_estimate_and_counts_in_rejected(world):
    money_campaign(world)
    good, bad = post(world, 5), post(world, 6)
    metric(world, good, NOW - timedelta(hours=1), 40000)
    metric(world, bad, NOW - timedelta(hours=1), 40000)
    submit(world, good, "submitted")
    submit(world, bad, "rejected")
    e = world.tick()["earnings"]
    assert e["views"] == 80000 and e["rejected"] == 1
    assert near_either(e["est_usd"], [estimate(world, CID, "instagram", 40000)]), "only the live submission earns"


def test_money_totals_are_rounded_to_two_places(world):
    money_campaign(world)
    a, b = post(world, 5), post(world, 6)
    for pid in (a, b):
        metric(world, pid, NOW - timedelta(hours=1), 12347)
        submit(world, pid, "paid", paid=1.116)
    e = world.tick()["earnings"]
    # 2 x 1.116 = 2.232: the rounded sum is 2.23, the sum of rounded rows 1.12 + 1.12 = 2.24 (K2: both are correct)
    assert near_either(e["paid_usd"], [1.116, 1.116]), e
    assert abs(e["paid_usd"] - round(e["paid_usd"], 2)) < 1e-9
    assert abs(e["est_usd"] - round(e["est_usd"], 2)) < 1e-9 and e["est_usd"] > 0


def test_the_earnings_of_the_tick_match_its_own_rows_when_everything_is_listed(world):
    money_campaign(world)
    pids = [post(world, 5 + i) for i in range(4)]
    for i, pid in enumerate(pids):
        metric(world, pid, NOW - timedelta(hours=1), 10000 * (i + 1))
        submit(world, pid, "submitted", paid=float(i))
    st = world.tick()
    rows = st["recent_posts"]
    assert st["earnings"]["views"] == sum(r["views"] for r in rows) == 100000
    assert st["earnings"]["paid_usd"] == round(sum(r["paid_usd"] for r in rows), 2) == 6.0
    assert near_either(st["earnings"]["est_usd"], [r["est_usd"] for r in rows])


def test_building_the_money_changes_nothing_in_the_database(world):
    Shelf(world)
    before = world.snapshot()
    metrics_before = world.env.rows("SELECT * FROM metrics ORDER BY 1,2")
    subs_before = world.env.rows("SELECT * FROM submissions ORDER BY 1")
    world.tick()
    assert world.snapshot() == before
    assert world.env.rows("SELECT * FROM metrics ORDER BY 1,2") == metrics_before
    assert world.env.rows("SELECT * FROM submissions ORDER BY 1") == subs_before


def test_the_earnings_are_written_to_the_status_file_as_json(world):
    money_campaign(world)
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), 40000)
    submit(world, pid, "paid", paid=2.5)
    st = world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert on_disk["earnings"] == st["earnings"]
    assert on_disk["recent_posts"][0]["views"] == 40000


def test_the_status_keeps_schema_one(world):
    money_campaign(world)
    assert world.tick()["schema"] == 1


# ================================================================================================================
# B3: failures never break the tick
# ================================================================================================================
def _populate(world):
    money_campaign(world)
    world.baseline()
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), 40000)
    submit(world, pid, "submitted", paid=1.0)
    return pid


def test_a_broken_metrics_table_leaves_empty_earnings_an_error_and_the_other_sections(world):
    _populate(world)
    healthy = world.tick()
    assert errors_of(healthy) == [] and healthy["earnings"]["posts"] == 1, "setup: a healthy tick"
    world.env.conn.execute("DROP TABLE metrics")
    world.env.conn.commit()
    st = world.tick()
    assert st["earnings"] == {}
    assert errors_of(st), "the failure becomes an entry in status['errors']"
    assert isinstance(st["recent_posts"], list)
    assert st["campaigns"] == healthy["campaigns"] and st["post_plan"] == healthy["post_plan"]
    assert st["schema"] == 1
    assert set(st) == set(healthy), "no key goes missing"


def test_a_broken_submissions_table_leaves_empty_earnings_and_an_error(world):
    _populate(world)
    healthy = world.tick()
    world.env.conn.execute("DROP TABLE submissions")
    world.env.conn.commit()
    st = world.tick()
    assert st["earnings"] == {}
    errs = errors_of(st)
    assert errs, "the failure becomes an entry in status['errors']"
    assert any("earnings" in str(e) and "submissions" in str(e) for e in errs), errs
    assert any("post plan" in str(e) and "submissions" in str(e) for e in errs), errs
    # the post plan also reads the submissions table (waiting for intake recheck / unsubmitted posts),
    # so dropping submissions takes the post plan down with earnings
    assert st["post_plan"] == [], "the post plan depends on the submissions table now"
    assert st["campaigns"] == healthy["campaigns"], "campaigns do not read submissions"
    assert st["schema"] == 1
    assert set(st) == set(healthy), "no key goes missing"


def test_a_failing_money_section_is_still_written_and_published(world):
    _populate(world)
    world.env.conn.execute("DROP TABLE metrics")
    world.env.conn.commit()
    world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert on_disk["earnings"] == {} and on_disk["errors"]
    assert len(world.desk.publish.calls) == 1


def test_commands_still_run_while_the_money_fails(world):
    _populate(world)
    world.env.conn.execute("DROP TABLE metrics")
    world.env.conn.commit()
    world.desk.send({"id": "g-1", "action": "clean", "args": []})
    st = world.tick()
    assert world.desk.runner.actions == ["clean"] and st["earnings"] == {}


# ================================================================================================================
# B4: format_status
# ================================================================================================================
EARN = {"posts": 12, "tracked": 7, "views": 34567, "est_usd": 123.45, "paid_usd": 67.89, "rejected": 3,
        "last_tracked": "2026-12-01T10:00:00+00:00"}


def earnings_lines(text: str) -> list[str]:
    return [ln for ln in lines_of(text) if ln.startswith("earnings:")]


def has_number(line: str, value) -> bool:
    cands = {str(value)}
    if isinstance(value, int):
        cands.add(f"{value:,}")
    else:
        cands |= {f"{value:.2f}", f"{value:g}"}
    return any(re.search(r"(?<![\d.,])" + re.escape(c) + r"(?![\d])", line) for c in cands)


def test_format_status_prints_exactly_one_earnings_line_with_every_number(world):
    st = overlay(world, earnings=dict(EARN))
    found = earnings_lines(fmt(st))
    assert len(found) == 1, found
    line = found[0]
    for key in ("posts", "tracked", "views", "est_usd", "paid_usd", "rejected"):
        assert has_number(line, EARN[key]), f"{key}={EARN[key]!r} missing from {line!r}"
    for word in ("posts", "tracked", "views", "rejected"):
        assert word in line.lower(), f"the line names {word}: {line!r}"
    assert "est" in line.lower() and "paid" in line.lower()


def test_the_earnings_line_follows_the_value_it_is_given(world):
    other = dict(EARN, posts=41, tracked=19, views=7, est_usd=0.5, paid_usd=1000.0, rejected=0)
    line = earnings_lines(fmt(overlay(world, earnings=other)))[0]
    for key in ("posts", "tracked", "views", "rejected"):
        assert has_number(line, other[key]), (key, line)
    assert has_number(line, 0.5) and has_number(line, 1000.0)
    assert not has_number(line, 12) and not has_number(line, 34567), "no stale numbers"


def test_a_status_without_earnings_or_with_empty_earnings_prints_no_earnings_line(world):
    st = overlay(world)
    st.pop("earnings", None)
    assert earnings_lines(fmt(st)) == []
    assert earnings_lines(fmt(overlay(world, earnings={}))) == [], "the failed section is not shown as zeros"


def test_an_older_status_with_old_style_rows_still_formats(world):
    base = {"campaign": "Podcast Alpha", "platform": "instagram", "error": ""}
    st = overlay(world, post_plan=[], campaigns=[], recent_posts=[
        dict(base, id=3, account="ig1", status="published", url="https://www.instagram.com/reel/ABC/",
             posted_at="2026-12-01T11:00:00+00:00", submission="submitted", submission_ref="mk-ref-1")])
    st.pop("earnings", None)
    out = lines_of(fmt(st))
    assert ("  2026-12-01T11:00:00+00:00 ig1 published, submission submitted (mk-ref-1) "
            "https://www.instagram.com/reel/ABC/") in out, "a row without the new keys prints as before"


def _row(**over):
    base = {"campaign": "Podcast Alpha", "platform": "instagram", "error": "", "id": 5, "account": "ig1",
            "status": "published", "url": "https://www.instagram.com/reel/V1/", "posted_at": "2026-12-01T11:00:00+00:00",
            "submission": "submitted", "submission_ref": "mk-1", "views": None, "views_at": "", "est_usd": 0.0,
            "paid_usd": 0.0}
    base.update(over)
    return base


def test_a_recent_post_line_shows_views_when_known(world):
    st = overlay(world, post_plan=[], campaigns=[], recent_posts=[
        _row(id=5, account="ig1", views=48213, views_at="2026-12-01T10:00:00+00:00", posted_at="2026-12-01T11:00:00+00:00"),
        _row(id=4, account="yt1", url="https://www.youtube.com/shorts/Q", posted_at="2026-12-01T09:00:00+00:00")])
    lines = {ln.split()[0]: ln for ln in lines_of(fmt(st)) if ln.startswith("  2026-12-01")}
    assert has_number(lines["2026-12-01T11:00:00+00:00"], 48213), lines
    assert "views" in lines["2026-12-01T11:00:00+00:00"].lower()
    # the near twin: views unknown, nothing is made up
    unknown = lines["2026-12-01T09:00:00+00:00"]
    assert "views" not in unknown.lower() and "None" not in unknown, unknown
    assert unknown == ("  2026-12-01T09:00:00+00:00 yt1 published, submission submitted (mk-1) "
                       "https://www.youtube.com/shorts/Q"), "a row with null views prints exactly as before"


def test_zero_views_are_known_and_shown(world):
    st = overlay(world, post_plan=[], campaigns=[], recent_posts=[
        _row(id=5, views=0, views_at="2026-12-01T10:00:00+00:00")])
    (line,) = [ln for ln in lines_of(fmt(st)) if ln.startswith("  2026-12-01T11")]
    assert "views" in line.lower() and has_number(line, 0), line


def test_the_summary_of_a_real_tick_shows_earnings_and_the_post_views(world):
    money_campaign(world)
    pid = post(world, 5, url="https://www.instagram.com/reel/REAL7/")
    metric(world, pid, NOW - timedelta(hours=1), 40000)
    submit(world, pid, "paid", paid=9.0)
    st = world.tick()
    text = fmt(st)
    (line,) = earnings_lines(text)
    assert has_number(line, 40000) and has_number(line, st["earnings"]["est_usd"]) and has_number(line, 9.0), line
    post_line = next(ln for ln in lines_of(text) if "REAL7" in ln)
    assert has_number(post_line, 40000), post_line


def test_the_summary_has_no_em_dash(world):
    st = overlay(world, earnings=dict(EARN))
    assert chr(0x2014) not in fmt(st)


# ================================================================================================================
# B5 and B6 (Amendment 2): payout terms in the report
# ================================================================================================================
def campaign_entry(st: dict, cid: str) -> dict:
    (e,) = [c for c in st["campaigns"] if c["id"] == cid]
    return e


def test_a_campaign_entry_reports_its_min_views_cpm_and_max_payout(world):
    money_campaign(world, min_views=5000, max_payout_per_clip=150.0)
    e = campaign_entry(world.tick(), CID)
    assert e["min_views"] == 5000 and isinstance(e["min_views"], int) and not isinstance(e["min_views"], bool)
    assert e["cpm"] == {"instagram": 3.0, "youtube": 6.0}
    assert e["max_payout"] == 150.0 and isinstance(e["max_payout"], float)


def test_the_cpm_dict_follows_the_campaign_not_a_default(world):
    money_campaign(world, "cr-a", cpm_by_platform={"instagram": 2.5}, platforms=["instagram"])
    money_campaign(world, "cr-b", cpm_by_platform={"youtube": 7.0, "instagram": 1.0})
    st = world.tick()
    assert campaign_entry(st, "cr-a")["cpm"] == {"instagram": 2.5}
    assert campaign_entry(st, "cr-b")["cpm"] == {"youtube": 7.0, "instagram": 1.0}


def test_a_campaign_with_no_cpm_reports_an_empty_dict(world):
    money_campaign(world, cpm_by_platform={})
    e = campaign_entry(world.tick(), CID)
    assert e["cpm"] == {} and isinstance(e["cpm"], dict)


@pytest.mark.parametrize("stored", [0, None])
def test_a_campaign_with_no_min_views_reports_zero_as_an_int(world, stored):
    money_campaign(world, min_views=stored)
    e = campaign_entry(world.tick(), CID)
    assert e["min_views"] == 0 and isinstance(e["min_views"], int)


def test_a_campaign_with_no_max_payout_reports_null(world):
    money_campaign(world, max_payout_per_clip=None)
    e = campaign_entry(world.tick(), CID)
    assert "max_payout" in e and e["max_payout"] is None


def test_max_payout_is_a_float_even_when_stored_as_a_whole_number(world):
    money_campaign(world, max_payout_per_clip=200)
    e = campaign_entry(world.tick(), CID)
    assert e["max_payout"] == 200.0 and isinstance(e["max_payout"], float)


def test_each_campaign_entry_carries_its_own_terms(world):
    money_campaign(world, "cr-a", min_views=100, max_payout_per_clip=50.0, cpm_by_platform={"instagram": 1.0})
    money_campaign(world, "cr-b", min_views=9000, max_payout_per_clip=None, cpm_by_platform={"youtube": 4.0})
    st = world.tick()
    a, b = campaign_entry(st, "cr-a"), campaign_entry(st, "cr-b")
    assert (a["min_views"], a["max_payout"], a["cpm"]) == (100, 50.0, {"instagram": 1.0})
    assert (b["min_views"], b["max_payout"], b["cpm"]) == (9000, None, {"youtube": 4.0})


def test_the_old_campaign_keys_are_still_there(world):
    money_campaign(world, min_views=100)
    e = campaign_entry(world.tick(), CID)
    for key in ("id", "title", "niche", "status", "platforms", "requires_sound", "ready", "posted", "posts",
                "requirements", "blocked"):
        assert key in e, key
    assert e["title"] == f"Podcast {CID}" and e["blocked"] == ""


def test_the_terms_are_written_to_the_status_file(world):
    money_campaign(world, min_views=5000, max_payout_per_clip=150.0)
    world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    e = [c for c in on_disk["campaigns"] if c["id"] == CID][0]
    assert (e["min_views"], e["max_payout"], e["cpm"]) == (5000, 150.0, {"instagram": 3.0, "youtube": 6.0})


def test_a_recent_post_row_carries_its_campaigns_min_views(world):
    money_campaign(world, "cr-a", min_views=5000)
    money_campaign(world, "cr-b", min_views=250)
    a, b = post(world, 5, cid="cr-a"), post(world, 6, cid="cr-b")
    st = world.tick()
    assert row_of(st, a)["min_views"] == 5000 and isinstance(row_of(st, a)["min_views"], int)
    assert row_of(st, b)["min_views"] == 250


def test_a_post_of_a_campaign_with_no_min_views_or_an_unknown_campaign_shows_zero(world):
    money_campaign(world, "cr-none", min_views=0)
    plain = post(world, 5, cid="cr-none")
    world.env.seed.campaign(__import__("conftest").make_campaign(id="cr-ghost"))  # a campaign row the report may not list
    ghost = post(world, 6, cid="cr-ghost")
    world.env.conn.execute("DELETE FROM campaigns WHERE id='cr-ghost'")
    world.env.conn.commit()
    st = world.tick()
    assert row_of(st, plain)["min_views"] == 0
    assert row_of(st, ghost)["min_views"] == 0, "unknown campaign: 0"
    assert isinstance(row_of(st, ghost)["min_views"], int)


MIN = 5000


def _min_views_world(world, views: int, status: str = "submitted"):
    money_campaign(world, min_views=MIN, max_payout_per_clip=5000.0)
    pid = post(world, 5)
    metric(world, pid, NOW - timedelta(hours=1), views)
    submit(world, pid, status)
    return pid


def test_setup_the_estimate_oracle_is_zero_below_min_views_and_positive_well_above(world):
    money_campaign(world, min_views=MIN, max_payout_per_clip=5000.0)
    assert estimate(world, CID, "instagram", MIN - 1) == 0, "setup: track pays nothing under the threshold"
    assert estimate(world, CID, "instagram", MIN * 10) > 0, "setup: and pays well above it"


@pytest.mark.parametrize("views", [0, 1, MIN // 2, MIN - 1])
def test_a_post_under_min_views_shows_zero_estimate_and_its_threshold(world, views):
    pid = _min_views_world(world, views)
    row = row_of(world.tick(), pid)
    assert row["views"] == views and row["min_views"] == MIN
    assert row["est_usd"] == 0.0 and isinstance(row["est_usd"], float)


def test_a_post_exactly_at_min_views_shows_what_track_says_at_the_threshold(world):
    pid = _min_views_world(world, MIN)
    row = row_of(world.tick(), pid)
    want = round(estimate(world, CID, "instagram", MIN), 2)
    assert row["views"] == MIN and row["est_usd"] == want, (row, want)


@pytest.mark.parametrize("views", [MIN + 1, MIN * 3, MIN * 10])
def test_a_post_above_min_views_shows_a_positive_estimate(world, views):
    pid = _min_views_world(world, views)
    row = row_of(world.tick(), pid)
    assert row["est_usd"] > 0, row
    assert row["est_usd"] == round(estimate(world, CID, "instagram", views), 2)


def test_the_threshold_is_crossed_by_a_new_snapshot_not_remembered(world):
    pid = _min_views_world(world, MIN - 1)
    assert row_of(world.tick(), pid)["est_usd"] == 0.0
    metric(world, pid, NOW - timedelta(minutes=5), MIN * 10)
    row = row_of(world.tick(), pid)
    assert row["views"] == MIN * 10 and row["est_usd"] > 0


def test_a_post_just_under_min_views_adds_views_but_no_estimate_to_the_earnings(world):
    money_campaign(world, min_views=MIN, max_payout_per_clip=5000.0)
    under, above = post(world, 5), post(world, 6)
    metric(world, under, NOW - timedelta(hours=1), MIN - 1)
    metric(world, above, NOW - timedelta(hours=1), MIN * 10)
    submit(world, under)
    submit(world, above)
    e = world.tick()["earnings"]
    assert e["views"] == (MIN - 1) + MIN * 10
    assert near_either(e["est_usd"], [estimate(world, CID, "instagram", MIN * 10)])
    assert e["est_usd"] > 0


def test_the_threshold_of_each_post_is_its_own_campaigns(world):
    money_campaign(world, "cr-low", min_views=100, max_payout_per_clip=5000.0)
    money_campaign(world, "cr-high", min_views=100000, max_payout_per_clip=5000.0)
    low, high = post(world, 5, cid="cr-low"), post(world, 6, cid="cr-high")
    for pid, cid in ((low, "cr-low"), (high, "cr-high")):
        metric(world, pid, NOW - timedelta(hours=1), 20000)
        submit(world, pid, cid=cid)
    st = world.tick()
    assert row_of(st, low)["est_usd"] > 0 and row_of(st, low)["min_views"] == 100
    assert row_of(st, high)["est_usd"] == 0.0 and row_of(st, high)["min_views"] == 100000
