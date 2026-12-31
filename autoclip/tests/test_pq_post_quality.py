"""Post quality loop, example tests (docs/POST_QUALITY.md, rules PQ1 to PQ11 and the four rounds of rulings of 2026-12-30).

Every expected value is worked out from the rule text. The builder's module is not read. The browser is the
conftest tripwire and Studio is a fake reader.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

import pqkit as K
from conftest import iso, make_campaign
from loopkit import install_post_spy, neutralize_stages, pick_campaign, seed_ready_clip
from pqkit import NOW, add_post, pq, reading, rec, rows


@pytest.fixture
def env(make_env):
    e = make_env(K.ACCOUNTS)
    K.campaign(e.conn)
    for a in K.ACCOUNTS:
        assert not post_due(e, a["id"])[0], "setup: no planned post is near at NOW"
    return e


def post_due(e, account="yt1", now=NOW):
    """The existing public answer to "is a post planned within 15 minutes"."""
    from autoclip import appealread

    return appealread.post_due_within(e.conn, e.cfg, account, now)


def due(env, now=NOW):
    return pq().due_reads(env.conn, env.cfg, now)


# ---- PQ1 when to read ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("age_h, is_due", [(47, False), (48, True), (167, True), (168, True), (1440, True),
                                           (1441, False)])
def test_pq1_a_youtube_post_is_due_only_inside_the_two_windows(env, age_h, is_due):
    pid = add_post(env.conn, age_h=age_h)
    assert (pid in due(env)) is is_due


def test_pq1_only_published_paid_youtube_posts_are_read(env):
    good = add_post(env.conn, age_h=60)
    add_post(env.conn, age_h=60, platform="instagram")
    add_post(env.conn, age_h=60, status="unknown")
    add_post(env.conn, age_h=60, warmup=True)
    assert due(env) == [good]


def test_pq1_one_good_read_ends_the_window_and_the_next_window_opens_at_a_week(env):
    pid = add_post(env.conn, age_h=72)
    rec(env.conn, pid, NOW, stayed=75, viewed=90)
    assert pid not in due(env, NOW + timedelta(hours=7))
    assert pid not in due(env, NOW + timedelta(hours=95))  # age 167 h, still the first window
    assert pid in due(env, NOW + timedelta(hours=96))  # age 168 h


def test_pq1_after_a_failure_it_waits_six_hours_and_gives_up_after_three(env):
    pid = add_post(env.conn, age_h=60)
    fail = {"error": "Studio unreachable"}
    pq().record_read(env.conn, pid, fail, NOW)
    assert pid not in due(env, NOW + timedelta(hours=5, minutes=59))
    assert pid in due(env, NOW + timedelta(hours=6))
    pq().record_read(env.conn, pid, fail, NOW + timedelta(hours=6))
    assert pid in due(env, NOW + timedelta(hours=12))
    pq().record_read(env.conn, pid, fail, NOW + timedelta(hours=12))
    assert pid not in due(env, NOW + timedelta(hours=60))
    assert pid in due(env, NOW + timedelta(hours=108))  # the second window has its own three tries


def test_pq1_newest_first_and_no_more_than_forty_a_day(env):
    ids = [add_post(env.conn, age_h=50 + i) for i in range(45)]  # ids[0] is the newest
    first = due(env)
    assert first == ids[:40]
    for pid in first:
        rec(env.conn, pid, NOW, stayed=75, viewed=90)
    assert due(env, NOW + timedelta(minutes=5)) == []


def test_pq1_studio_unreachable_is_recorded_and_the_other_post_is_still_read(env):
    broken = add_post(env.conn, age_h=60)
    fine = add_post(env.conn, age_h=90)
    asked = []

    def studio(account_id, post_url):
        asked.append((account_id, post_url))
        if post_url.endswith(f"s{broken}"):
            raise ConnectionError("Studio unreachable")
        return reading(stayed=72, viewed=88)

    pq().run(env.conn, env.cfg, NOW, reader=studio)
    assert ("yt1", f"https://www.youtube.com/shorts/s{fine}") in asked and len(asked) == 2
    bad = rows(env.conn, broken)
    assert len(bad) == 1 and bad[0]["error"]
    assert bad[0]["shown"] is None and bad[0]["stayed_pct"] is None and bad[0]["avg_viewed_pct"] is None
    good = rows(env.conn, fine)
    assert len(good) == 1 and not good[0]["error"]
    assert good[0]["stayed_pct"] == 72 and good[0]["avg_viewed_pct"] == 88
    assert good[0]["age_h"] == pytest.approx(90, abs=0.01)


def test_pq1_a_page_with_no_numbers_and_no_error_is_a_failed_try(env):
    pid = add_post(env.conn, age_h=60)
    empty = reading(shown=None)
    pq().record_read(env.conn, pid, empty, NOW)
    assert pid not in due(env, NOW + timedelta(hours=5))
    assert pid in due(env, NOW + timedelta(hours=6)), "nothing was read, so it is tried again"
    pq().record_read(env.conn, pid, empty, NOW + timedelta(hours=6))
    pq().record_read(env.conn, pid, empty, NOW + timedelta(hours=12))
    assert pid not in due(env, NOW + timedelta(hours=60)), "three tries in the window"


def test_pq1_one_number_is_enough_for_a_good_read(env):
    pid = add_post(env.conn, age_h=60)
    pq().record_read(env.conn, pid, {"avg_viewed_pct": 55.0}, NOW)
    assert pid not in due(env, NOW + timedelta(hours=30))


def test_pq1_a_read_whose_only_numbers_are_out_of_range_is_a_failed_try(env):
    pid = add_post(env.conn, age_h=60)
    junk = reading(stayed=150, viewed=1500, shown=None)
    pq().record_read(env.conn, pid, junk, NOW)
    assert pid not in due(env, NOW + timedelta(hours=5))
    assert pid in due(env, NOW + timedelta(hours=6))
    pq().record_read(env.conn, pid, junk, NOW + timedelta(hours=6))
    pq().record_read(env.conn, pid, junk, NOW + timedelta(hours=12))
    assert pid not in due(env, NOW + timedelta(hours=60))


def test_pq1_99_views_and_nothing_else_is_a_good_read(env):
    pid = add_post(env.conn, age_h=60)
    pq().record_read(env.conn, pid, {"views": 99}, NOW)
    assert not rows(env.conn, pid)[0]["error"]
    assert pid not in due(env, NOW + timedelta(hours=6)), "too few viewers to have numbers: the window is done"
    assert pid not in due(env, NOW + timedelta(hours=95))
    assert pid in due(env, NOW + timedelta(hours=108))


def test_pq1_100_views_and_nothing_else_is_a_failed_try(env):
    pid = add_post(env.conn, age_h=60)
    pq().record_read(env.conn, pid, {"views": 100}, NOW)
    assert pid not in due(env, NOW + timedelta(hours=5))
    assert pid in due(env, NOW + timedelta(hours=6)), "the page should have had numbers, so it is read again"
    pq().record_read(env.conn, pid, {"views": 100}, NOW + timedelta(hours=6))
    pq().record_read(env.conn, pid, {"views": 100}, NOW + timedelta(hours=12))
    assert pid not in due(env, NOW + timedelta(hours=60)), "three tries in the window"


def test_pq1_failed_tries_count_toward_forty_in_any_24_hours(env):
    for i in range(45):
        add_post(env.conn, age_h=50 + i)
    for n, pid in enumerate(due(env)):
        body = {"error": "Studio unreachable"} if n % 2 else reading(shown=None)
        pq().record_read(env.conn, pid, body, NOW)
    assert due(env, NOW + timedelta(hours=7)) == []
    assert due(env, NOW + timedelta(hours=23)) == []
    assert len(due(env, NOW + timedelta(hours=25))) == 40


def test_pq1_only_what_is_left_of_the_forty_is_due(env):
    ids = [add_post(env.conn, age_h=50 + i) for i in range(45)]
    for pid in ids[:37]:
        rec(env.conn, pid, NOW - timedelta(hours=2), stayed=75, viewed=90)
    assert due(env) == ids[37:40]


def test_pq1_nothing_is_read_just_before_a_planned_post_of_that_account(make_env):
    env = make_env([K.ACCOUNTS[0], {**K.ACCOUNTS[1], "active_hours": [20, 22]}])  # yt2 posts in the evening
    K.campaign(env.conn)
    mine = add_post(env.conn, account="yt1", age_h=60)
    pid2 = add_post(env.conn, account="yt2", age_h=61)
    _, slot, reason = post_due(env)  # yt1 posts when its window opens, this afternoon
    assert slot is not None and slot > NOW + timedelta(hours=1), reason
    just_before = slot - timedelta(minutes=10)
    assert post_due(env, "yt1", just_before)[0] and not post_due(env, "yt2", just_before)[0]
    asked = []

    def studio(account_id, post_url):
        asked.append(post_url)
        return reading(stayed=72, viewed=88)

    pq().run(env.conn, env.cfg, just_before, reader=studio)
    assert asked == [f"https://www.youtube.com/shorts/s{pid2}"]
    assert rows(env.conn, mine) == [], "a skipped post is not a failed try"
    well_before = slot - timedelta(minutes=45)
    assert not post_due(env, "yt1", well_before)[0]
    pq().run(env.conn, env.cfg, well_before, reader=studio)
    assert asked[1:] == [f"https://www.youtube.com/shorts/s{mine}"]


def test_pq1_a_busy_browser_lock_is_not_waited_for(env):
    """Someone else holds the browser. No fake reader: the module's own reading path runs, and gives up."""
    import threading

    from autoclip import db
    from autoclip.post.browser import browser_locks

    pid = add_post(env.conn, age_h=60)
    done = threading.Event()

    def loop_pass():
        conn = db.connect(env.cfg)
        try:
            pq().run(conn, env.cfg, NOW)
        finally:
            conn.close()
            done.set()

    with browser_locks(env.home, "someone-else"):
        threading.Thread(target=loop_pass, daemon=True).start()
        finished = done.wait(25)  # the rule allows 10 s of waiting
    assert finished, "the stage was still waiting for the browser after 25 s"
    assert all(r["error"] for r in rows(env.conn, pid)), "nothing can have been read while the browser was taken"


# ---- PQ2 missing is missing ----------------------------------------------------------------------------------
def test_pq2_a_number_that_is_not_on_the_page_stays_empty(env):
    pid = add_post(env.conn)
    pq().record_read(env.conn, pid, {"avg_viewed_pct": 81.0, "source": "studio"}, NOW)
    r = rows(env.conn, pid)[0]
    assert r["avg_viewed_pct"] == 81.0
    assert r["shown"] is None and r["stayed_pct"] is None and r["avg_view_s"] is None and r["curve_json"] is None


@pytest.mark.parametrize("stayed, viewed, want_stayed, want_viewed", [
    (0, 0, 0, 0), (100, 1000, 100, 1000), (-1, -0.5, None, None), (100.5, 1001, None, None), (101, 140, None, 140)])
def test_pq2_percentages_outside_their_range_are_not_stored(env, stayed, viewed, want_stayed, want_viewed):
    pid = add_post(env.conn)
    rec(env.conn, pid, stayed=stayed, viewed=viewed)
    r = rows(env.conn, pid)[0]
    assert (r["stayed_pct"], r["avg_viewed_pct"]) == (want_stayed, want_viewed)


def test_pq2_views_are_stored_and_stay_empty_when_not_read(env):
    a, b = add_post(env.conn), add_post(env.conn)
    rec(env.conn, a, stayed=80, views=4)
    rec(env.conn, b, stayed=80)
    assert rows(env.conn, a)[0]["views"] == 4
    assert rows(env.conn, b)[0]["views"] is None


@pytest.mark.parametrize("duration, avg_view_s, given, want", [
    (22.0, 11.0, None, 50.0),
    (22.0, 33.0, None, 150.0),  # it loops
    (22.0, 11.0, 81.0, 81.0),  # the page's own number wins
    (22.0, None, None, None),
    (0.0, 11.0, None, None),
    (2.0, 21.0, None, None),  # 1050 percent
])
def test_pq2_average_viewed_is_worked_out_from_the_clip_length(env, duration, avg_view_s, given, want):
    pid = add_post(env.conn, duration=duration)
    rec(env.conn, pid, stayed=80, viewed=given, avg_view_s=avg_view_s)
    got = rows(env.conn, pid)[0]["avg_viewed_pct"]
    assert got is None if want is None else got == pytest.approx(want)


def test_pq2_the_curve_is_stored_as_studio_gives_it(env):
    pid = add_post(env.conn)
    curve = [[0, 164.5], [1, 130], [2, 101], [3, 100.5], [21, 31]]
    pq().record_read(env.conn, pid, {"stayed_pct": 80, "curve": curve}, NOW)
    assert json.loads(rows(env.conn, pid)[0]["curve_json"]) == curve


# ---- PQ3 diagnosis -------------------------------------------------------------------------------------------
def flat(n=30, level=80):
    return [level] * (n + 1)


def cliff(at, fall, n=30):
    """Flat, then `fall` points lost evenly over the three seconds that start at `at`, then flat."""
    return [90 - fall * min(max(t - at, 0), 3) / 3 for t in range(n + 1)]


def test_pq3_a_post_that_95_percent_swiped_away_is_a_hook_problem(env):
    d = pq().diagnose(reading(stayed=5, viewed=12), 30)
    assert d["code"] == "hook" and re.search(r"\b5\b|\b5(\.0)?%", d["text"])
    assert "\n" not in d["text"]


def test_pq3_a_sharp_fall_at_second_eleven_is_named_with_its_second(env):
    d = pq().diagnose(reading(stayed=82, viewed=75, curve=cliff(11, 21)), 30)
    assert d["code"] == "drop" and d["second"] == 11
    assert re.search(r"\d", d["text"])


def test_pq3_one_step_cliff_reports_the_latest_of_the_equal_spans(env):
    curve = [90] * 12 + [65] * 19  # falls between second 11 and 12; spans from 9, 10 and 11 hold it
    d = pq().diagnose(reading(stayed=82, viewed=75, curve=curve), 30)
    assert (d["code"], d["second"]) == ("drop", 11)


def test_pq3_the_curve_is_read_linearly_between_samples(env):
    # 5 points a second are lost from second 8 to second 16: every span from 8 to 13 falls 15
    r = reading(stayed=82, viewed=75)
    r["curve"] = [[0, 100], [8, 100], [16, 60], [32, 60]]
    d = pq().diagnose(r, 32)
    assert (d["code"], d["second"]) == ("drop", 13)


@pytest.mark.parametrize("kw, code", [
    (dict(stayed=82, viewed=95, shown=99), "not_enough_data"),
    (dict(stayed=None, viewed=None, shown=5000), "not_enough_data"),
    (dict(stayed=40, viewed=30, shown=100), "hook"),
    (dict(stayed=40, viewed=30, shown=None), "hook"),
    (dict(stayed=69.9, viewed=95), "hook"),
    (dict(stayed=40, viewed=40, curve=cliff(11, 30)), "hook"),  # hook wins over drop and pacing
    (dict(stayed=82, viewed=40, curve=cliff(11, 30)), "drop"),  # drop wins over pacing
    (dict(stayed=70, viewed=69), "pacing"),
    (dict(stayed=70, viewed=70), "good"),
    (dict(stayed=82, viewed=75, curve=cliff(11, 14.7)), "good"),
    (dict(stayed=82, viewed=75, curve=cliff(3, 15)), "drop"),
    (dict(stayed=82, viewed=75, curve=[100, 80, 60] + [60] * 28), "good"),  # the fall is before second 3
    (dict(stayed=None, viewed=60), "pacing"),
])
def test_pq3_first_match_wins(env, kw, code):
    d = pq().diagnose(reading(**kw), 30)
    assert d["code"] == code
    if code != "drop":
        assert d["second"] is None


def diagnosed(samples, **kw):
    r = reading(stayed=kw.pop("stayed", 82), viewed=kw.pop("viewed", 75), **kw)
    r["curve"] = samples
    d = pq().diagnose(r, samples[-1][0])
    return d["code"], d["second"]


def test_pq3_a_steady_steep_fall_is_no_drop(env):
    steady = [[0, 180], [30, 0]]  # 18 points every 3 seconds, the same all the way
    assert diagnosed(steady) == ("good", None)
    assert diagnosed(steady, viewed=60) == ("pacing", None)


def test_pq3_a_cliff_inside_a_steady_fall_is_a_drop(env):
    assert diagnosed([[0, 120], [10, 110], [13, 80], [30, 63]]) == ("drop", 10)


def test_pq3_a_curve_that_starts_above_100_is_read_as_it_is(env):
    assert diagnosed([[0, 160], [3, 140], [12, 135], [15, 105], [30, 90]]) == ("drop", 12)


def test_pq3_the_real_22_second_curve_drops_at_second_4(env):
    """The retention curve of one of our own Shorts, as Studio answered it on 2026-12-30 (branch studio-samples)."""
    curve = json.loads((Path(__file__).parent / "pq_real_curve.json").read_text())
    assert curve[0][1] > 100 and curve[-1][0] == 22, "setup: the real shape, loops included"
    # the page showed 61.8 stayed, which alone is a hook problem
    assert diagnosed(curve, stayed=61.8, views=1400, shown=None) == ("hook", None)
    assert diagnosed(curve, stayed=82, views=1400, shown=None) == ("drop", 4)


@pytest.mark.parametrize("after_cliff, want", [
    (112, ("good", None)),  # falls 18: over 15, under twice the clip's usual 10
    (110, ("drop", 10)),  # falls 20: exactly twice
    (109, ("drop", 10)),
])
def test_pq3_a_drop_needs_twice_the_clips_own_usual_fall(env, after_cliff, want):
    # from 150 to 50 over 30 s: the usual fall in 3 s is 10
    assert diagnosed([[0, 150], [10, 130], [13, after_cliff], [30, 50]]) == want


@pytest.mark.parametrize("shown, views, enough", [
    (None, 4, False), (None, 99, False), (None, 100, True), (None, None, True), (5000, 4, True), (99, 5000, False)])
def test_pq3_too_few_views_is_not_enough_data(env, shown, views, enough):
    code = pq().diagnose(reading(stayed=100, shown=shown, views=views), 22)["code"]
    assert (code != "not_enough_data") is enough


def test_pq3_diagnose_does_not_work_out_average_viewed_itself(env):
    # 11 s of 22 would be 50 percent, a pacing problem, but only record_read works that out
    r = reading(stayed=80, viewed=None, avg_view_s=11.0)
    assert pq().diagnose(r, 22)["code"] == "good"
    assert pq().diagnose(reading(stayed=None, viewed=None, avg_view_s=11.0), 22)["code"] == "not_enough_data"


# ---- PQ4 quality ---------------------------------------------------------------------------------------------
def quality(env, pid):
    return pq().quality(env.conn, pid, NOW)


def test_pq4_one_29000_view_hit_does_not_crush_the_other_posts(env):
    add_post(env.conn, age_h=400, views=29000)
    for i in range(50):
        add_post(env.conn, age_h=200 + i, views=500 + 10 * i)  # 500, 510, ... 990
    p = add_post(env.conn, age_h=100, views=900)
    rec(env.conn, p, stayed=56, viewed=80)
    # other posts: 51. Below 900: 500..890 is 40 posts; one tie at 900 counts half.
    r = 40.5 / 51
    assert quality(env, p) == pytest.approx(0.5 * 0.8 + 0.3 * 0.8 + 0.2 * r, abs=1e-6)


def test_pq4_weights_are_renormalised_over_what_is_known(env):
    p = add_post(env.conn, age_h=100)  # no views at all
    rec(env.conn, p, stayed=35, viewed=None)
    assert quality(env, p) == pytest.approx(0.5, abs=1e-6)
    rec(env.conn, p, NOW, stayed=35, viewed=90)
    assert quality(env, p) == pytest.approx((0.5 * 0.5 + 0.3 * 0.9) / 0.8, abs=1e-6)


def test_pq4_parts_are_capped_at_one(env):
    p = add_post(env.conn, age_h=100)
    rec(env.conn, p, stayed=95, viewed=240)
    assert quality(env, p) == pytest.approx(1.0, abs=1e-9)


def test_pq4_needs_five_other_posts_with_views_on_the_same_account(env):
    p = add_post(env.conn, age_h=100, views=900)
    for i in range(4):
        add_post(env.conn, age_h=200 + i, views=10)
    for i in range(10):
        add_post(env.conn, account="yt2", age_h=200 + i, views=10)  # another account
        add_post(env.conn, age_h=1500 + i, views=10)  # older than 60 days
        add_post(env.conn, age_h=200 + i, views=10, warmup=True)
        add_post(env.conn, age_h=200 + i, views=None)  # no views yet
    assert quality(env, p) is None, "no reading and only four posts to compare with: nothing is known"
    add_post(env.conn, age_h=210, views=1200)
    assert quality(env, p) == pytest.approx(4 / 5, abs=1e-6)


def test_pq4_uses_the_latest_view_count(env):
    for i in range(5):
        add_post(env.conn, age_h=200 + i, views=1000)
    p = add_post(env.conn, age_h=100, views=[(1, 5000), (50, 400)])  # views were corrected down
    assert quality(env, p) == pytest.approx(0.0, abs=1e-9)


def test_pq4_nothing_before_48_hours(env):
    early = add_post(env.conn, age_h=47)
    ready = add_post(env.conn, age_h=48)
    for pid in (early, ready):
        rec(env.conn, pid, stayed=70, viewed=100)
    assert quality(env, early) is None
    assert quality(env, ready) == pytest.approx(1.0)


def test_pq4_a_failed_later_read_does_not_erase_the_numbers(env):
    p = add_post(env.conn, age_h=200)
    rec(env.conn, p, NOW - timedelta(hours=100), stayed=35, viewed=50)
    pq().record_read(env.conn, p, {"error": "Studio unreachable"}, NOW - timedelta(hours=1))
    assert quality(env, p) == pytest.approx(0.5, abs=1e-6)


def test_pq4_a_later_read_with_no_numbers_does_not_erase_them(env):
    p = add_post(env.conn, age_h=200)
    rec(env.conn, p, NOW - timedelta(hours=100), stayed=35, viewed=50)
    pq().record_read(env.conn, p, reading(shown=None), NOW - timedelta(hours=1))
    assert quality(env, p) == pytest.approx(0.5, abs=1e-6)


def test_pq4_a_stayed_number_from_4_views_does_not_count(env):
    p = add_post(env.conn, age_h=100, views=900)
    rec(env.conn, p, stayed=100, viewed=100, shown=None, views=4)
    assert quality(env, p) is None, "nothing to compare views with, and the reading says too little"
    for i in range(5):
        add_post(env.conn, age_h=200 + i, views=1000)
    assert quality(env, p) == pytest.approx(0.0, abs=1e-9), "only the rank by views is left"


def test_pq4_the_worked_out_average_viewed_counts(env):
    p = add_post(env.conn, age_h=100, duration=22.0)
    rec(env.conn, p, stayed=35, shown=None, views=500, avg_view_s=11.0)
    assert quality(env, p) == pytest.approx((0.5 * 0.5 + 0.3 * 0.5) / 0.8, abs=1e-6)


# ---- PQ5 every post teaches ----------------------------------------------------------------------------------
def teach(env, n, *, hook, stayed, viewed, **kw):
    ids = []
    for i in range(n):
        pid = add_post(env.conn, age_h=120 + i, hook=hook, views=1000, **kw)
        rec(env.conn, pid, stayed=stayed, viewed=viewed)
        ids.append(pid)
    return ids


def learned(env, key="hook_archetypes", platform="youtube"):
    from autoclip import learn

    res = learn.update(env.conn, env.cfg, NOW)
    assert "error" not in res, res
    return learn.option_overrides(env.conn, env.cfg, platform=platform).get(key)


def test_pq5_unpaid_posts_teach_which_hook_keeps_people_watching(env):
    teach(env, 14, hook="bold_claim", stayed=88, viewed=105)
    teach(env, 14, hook="curiosity_gap", stayed=21, viewed=30)  # nobody was paid for any of these
    pool = learned(env)
    assert pool, "28 unpaid posts with a clear winner changed nothing"
    assert pool.count("bold_claim") > pool.count("curiosity_gap")


def test_pq5_a_post_with_no_hook_recorded_teaches_nothing_about_hooks(env):
    teach(env, 14, hook="curiosity_gap", stayed=21, viewed=30)
    teach(env, 30, hook=None, stayed=88, viewed=105)
    assert learned(env) is None, "only one hook is really known, so the hook mix must stay at its default"


def test_pq5_the_trace_does_not_invent_a_hook_or_a_caption_style(env):
    from autoclip import rsi_loop

    pid = add_post(env.conn, hook=None, caption=None, views=300)
    traces = [t for ts in rsi_loop.collect_traces(env.conn, env.cfg).values() for t in ts if t["post_id"] == pid]
    assert len(traces) == 1
    assert not traces[0].get("hook_archetype") and not traces[0].get("caption_preset")


def test_pq5_campaign_choice_still_follows_dollars(env):
    from autoclip import learn

    K.campaign(env.conn, "cr-paid")
    K.campaign(env.conn, "vy-loved", source="vyro")
    for i in range(14):
        paid = add_post(env.conn, age_h=120 + i, campaign_id="cr-paid")
        env.conn.execute("INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at,paid_usd) "
                         "VALUES (?,?,?,?,?,?,?)", (f"s{paid}", paid, "cr-paid", "paid", "r", iso(NOW), 9.0))
        rec(env.conn, paid, stayed=15, viewed=20)
        free = add_post(env.conn, age_h=120 + i, campaign_id="vy-loved")
        env.conn.execute("INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at,paid_usd) "
                         "VALUES (?,?,?,?,?,?,?)", (f"s{free}", free, "vy-loved", "paid", "r", iso(NOW), 0.1))
        rec(env.conn, free, stayed=95, viewed=120)
    env.conn.commit()
    learn.update(env.conn, env.cfg, NOW)
    paid_c = make_campaign(id="x", source="contentrewards", score_factors={"inputs": {"payout_type": "cpm"}})
    loved_c = make_campaign(id="y", source="vyro", score_factors={"inputs": {"payout_type": "cpm"}})
    assert learn.campaign_multiplier(env.conn, paid_c, env.cfg) > learn.campaign_multiplier(env.conn, loved_c, env.cfg)


# ---- PQ6 enough evidence -------------------------------------------------------------------------------------
def test_pq6_seven_posts_of_the_second_hook_are_not_enough(env):
    teach(env, 30, hook="bold_claim", stayed=88, viewed=105)
    teach(env, 7, hook="curiosity_gap", stayed=21, viewed=30)
    assert learned(env) is None


HOOKS = ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")
CAPTIONS = ("classic", "beast", "hormozi", "minimal", "karaoke-pop")
BUCKETS = ("15-25", "25-45", "45-75")


def test_pq6_eight_of_each_is_enough_and_every_value_keeps_a_tenth(env):
    teach(env, 14, hook="bold_claim", caption="beast", duration=32.0, stayed=88, viewed=105)
    teach(env, 8, hook="curiosity_gap", caption="classic", duration=60.0, stayed=21, viewed=30)
    pool = learned(env)
    assert pool
    for hook in HOOKS:  # five values: the floor is min(0.10, 1/10)
        assert pool.count(hook) / len(pool) >= 0.10, (hook, pool)
    caps = learned(env, "caption_presets")
    if caps is not None:
        for c in CAPTIONS:
            assert caps.count(c) / len(caps) >= 0.10, (c, caps)
    weights = learned(env, "bucket_weights")
    if weights is not None:  # three values: the floor is min(0.10, 1/6)
        for b in BUCKETS:
            assert weights.get(b, 0) / sum(weights.values()) >= 0.10 - 1e-9, (b, weights)


@pytest.fixture
def two_platforms(make_env):
    e = make_env(K.ACCOUNTS + [{"id": "ig1", "platform": "instagram", "niche": "podcasts",
                                "created_at": "2026-06-01T00:00:00+00:00", "active_hours": [14, 16]}])
    K.campaign(e.conn)
    return e


def test_pq6_what_youtube_viewers_did_does_not_move_the_instagram_mix(two_platforms):
    e = two_platforms
    teach(e, 14, hook="bold_claim", stayed=88, viewed=105)
    teach(e, 8, hook="curiosity_gap", stayed=21, viewed=30)
    youtube = learned(e, platform="youtube")
    assert youtube and youtube.count("bold_claim") > youtube.count("curiosity_gap")
    assert learned(e, platform="instagram") is None


def test_pq6_evidence_from_two_platforms_is_not_added_together(two_platforms):
    e = two_platforms
    teach(e, 14, hook="bold_claim", stayed=88, viewed=105)
    teach(e, 4, hook="curiosity_gap", stayed=21, viewed=30)
    teach(e, 4, hook="curiosity_gap", stayed=21, viewed=30, account="ig1", platform="instagram")
    assert learned(e, platform="youtube") is None
    assert learned(e, platform="instagram") is None


def test_pq6_without_a_platform_the_mixes_are_read_as_today(env):
    """The stored mixes come back unchanged, and nothing stored means no options (learn.py before this change)."""
    from autoclip import learn

    assert learn.option_overrides(env.conn, env.cfg) == {}
    stored = {"bucket_weights": {"15-25": 1.0, "25-45": 4.5, "45-75": 0.5},
              "hook_archetypes": ["curiosity_gap"] * 6 + ["bold_claim", "relatable_pain", "visual_shock"],
              "caption_presets": ["hormozi"] * 5 + ["classic", "beast", "minimal"]}
    for key, value in stored.items():
        env.conn.execute("INSERT INTO learn_policy(key,value,updated_at) VALUES (?,?,?)", (key, json.dumps(value), iso(NOW)))
    env.conn.commit()
    assert learn.option_overrides(env.conn, env.cfg) == stored


# ---- PQ7 best first, never a block ---------------------------------------------------------------------------
def test_pq7_a_single_lucky_post_does_not_beat_thirty_good_ones(env):
    teach(env, 1, hook="relatable_pain", stayed=70, viewed=100)  # q 1.0
    teach(env, 30, hook="bold_claim", stayed=56, viewed=80)  # q 0.8
    teach(env, 30, hook="curiosity_gap", stayed=14, viewed=20)  # q 0.2
    a = K.clip_record(env.conn, "lucky", hook="relatable_pain")
    b = K.clip_record(env.conn, "proven", hook="bold_claim")
    c = K.clip_record(env.conn, "weak", hook="curiosity_gap")
    got = pq().choose(env.conn, env.cfg, "yt1", [c, a, b], NOW)
    # every post has the same views, so the rank part is 0.5: q is 0.9, 0.74 and 0.26. Account mean m = 0.508.
    # hook alone: lucky (0.9 + 5m)/6 = 0.573; proven (22.2 + 5m)/35 = 0.707; weak (7.8 + 5m)/35 = 0.295
    # the other known traits are shared by all clips, so they do not change the order
    assert [x.id for x in got] == ["proven", "lucky", "weak"]


def test_pq7_keeps_every_clip_including_the_one_with_a_deadline(env):
    K.campaign(env.conn, "ending", ends_at=iso(NOW + timedelta(hours=2)))
    teach(env, 10, hook="bold_claim", stayed=80, viewed=100)
    teach(env, 10, hook="curiosity_gap", stayed=10, viewed=20)
    clips = [K.clip_record(env.conn, "deadline", hook="curiosity_gap", campaign_id="ending"),
             K.clip_record(env.conn, "nohook", hook=""),
             K.clip_record(env.conn, "good", hook="bold_claim")]
    got = pq().choose(env.conn, env.cfg, "yt1", clips, NOW)
    assert sorted(x.id for x in got) == ["deadline", "good", "nohook"]
    assert [x.id for x in got].index("good") < [x.id for x in got].index("deadline")


def test_pq7_a_clip_with_no_known_trait_sits_at_the_account_mean(env):
    teach(env, 10, hook="bold_claim", stayed=70, viewed=100)
    teach(env, 10, hook="curiosity_gap", stayed=7, viewed=10)
    bad = K.clip_record(env.conn, "bad", hook="curiosity_gap")
    # no hook, caption, title or layout, and a length no post has had yet
    bare = K.clip_record(env.conn, "bare", hook="", caption="", title="", duration=60.0)
    good = K.clip_record(env.conn, "good", hook="bold_claim")
    got = pq().choose(env.conn, env.cfg, "yt1", [bad, bare, good], NOW)
    assert [x.id for x in got] == ["good", "bare", "bad"]


def test_pq7_with_no_history_the_existing_order_stays(env):
    clips = [K.clip_record(env.conn, n, hook=h) for n, h in
             (("z", "visual_shock"), ("a", "bold_claim"), ("m", "curiosity_gap"))]
    assert [x.id for x in pq().choose(env.conn, env.cfg, "yt1", clips, NOW)] == ["z", "a", "m"]


# ---- the real loop stage (PQ7, PQ11) -------------------------------------------------------------------------
@pytest.fixture
def loop_env(make_env, monkeypatch, public, tmp_path):
    public.result = False
    e = make_env([{**K.ACCOUNTS[0], "active_hours": [0, 23]}])
    neutralize_stages(monkeypatch)
    pick_campaign(e, make_campaign(platforms=["youtube"], cpm_by_platform={"youtube": 3.0}))
    paths = {}
    for name, hook, score in (("first", "curiosity_gap", 90.0), ("better", "bold_claim", 70.0)):
        video = tmp_path / f"{name}.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + name.encode() * 500)
        cid = seed_ready_clip(e, path=video, platform="youtube")
        meta = json.loads(e.conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
        meta.update(hook_archetype=hook, caption_preset="beast", score=score, title="He quit a six figure job")
        e.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(meta), score, cid))
        paths[name] = str(video)
    e.conn.commit()
    for hook, stayed, viewed in (("bold_claim", 85, 100), ("curiosity_gap", 15, 25)):
        for i in range(12):
            pid = add_post(e.conn, age_h=200 + 30 * i, hook=hook)
            rec(e.conn, pid, stayed=stayed, viewed=viewed)
    e.paths = paths
    return e


def post_once(e, monkeypatch):
    from autoclip import loop

    spy = install_post_spy(monkeypatch)
    loop.post_stage(e.conn, e.cfg, NOW)
    return [str(c["video_path"]) for c in spy.calls]


def set_quality(e, on: bool):
    """`quality.enabled` in the config file and in the loaded config."""
    f = e.home / "accounts.yaml"
    data = json.loads(f.read_text())
    data["settings"] = {**(data.get("settings") or {}), "quality": {"enabled": on}}
    f.write_text(json.dumps(data))
    e.cfg.settings = {**(e.cfg.settings or {}), "quality": {"enabled": on}}


def test_pq7_the_post_stage_posts_the_clip_whose_hook_holds_people(loop_env, monkeypatch):
    assert post_once(loop_env, monkeypatch) == [loop_env.paths["better"]]
    statuses = [r[0] for r in loop_env.conn.execute("SELECT status FROM clips WHERE path=?",
                                                    (loop_env.paths["first"],))]
    assert statuses == ["ready"], "the other clip is only later in line, never dropped or held"


def test_pq11_turned_off_in_the_config_the_old_order_is_used(loop_env, monkeypatch):
    set_quality(loop_env, False)
    assert post_once(loop_env, monkeypatch) == [loop_env.paths["first"]]


def test_pq11_turned_off_nothing_is_read(env):
    add_post(env.conn, age_h=60)
    set_quality(env, False)
    asked = []
    pq().run(env.conn, env.cfg, NOW, reader=lambda *a: asked.append(a) or reading(stayed=80, viewed=90))
    assert asked == []


def test_pq11_a_crash_in_choose_leaves_the_post_stage_as_it_was(loop_env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("quality broke")

    monkeypatch.setattr(pq(), "choose", boom)
    assert post_once(loop_env, monkeypatch) == [loop_env.paths["first"]]


def tick(e):
    from autoclip import loop

    return loop.tick(e.conn, e.cfg, loop.State(), wait_heavy=True, now=NOW, check_updates=False)


def test_pq1_one_pass_of_the_loop_reads_the_due_posts(env, monkeypatch, public):
    public.result = False
    neutralize_stages(monkeypatch)
    install_post_spy(monkeypatch)
    module = pq()
    real = module.run
    asked = []

    def studio(account_id, post_url):
        asked.append(post_url)
        return reading(stayed=66, viewed=77)

    def run_with_fake_studio(conn, cfg, now=None, reader=None):
        return real(conn, cfg, now or NOW, reader=studio)

    monkeypatch.setattr(module, "run", run_with_fake_studio)
    pid = add_post(env.conn, age_h=60)
    tick(env)
    assert f"https://www.youtube.com/shorts/s{pid}" in asked
    assert [r["stayed_pct"] for r in rows(env.conn, pid)] == [66]


def test_pq11_a_crash_in_the_stage_does_not_stop_the_tick_from_posting(loop_env, monkeypatch):
    spy = install_post_spy(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("quality broke")

    monkeypatch.setattr(pq(), "run", boom)
    tick(loop_env)
    assert len(spy.calls) == 1


# ---- PQ8 true outliers ---------------------------------------------------------------------------------------
def test_pq8_the_small_channel_with_a_million_views_is_the_outlier(env):
    small = K.reference(9800, 1_200_000, name="small")
    big = K.reference(2_000_000, 5_000_000, name="big", score=99)
    got = [r.id for r in pq().outliers([big, small])]
    assert got == [small.id]


@pytest.mark.parametrize("followers, views, is_outlier", [
    (10_000, 1_000_000, True), (10_001, 1_000_000, False), (10_000, 999_999, False), (None, 50_000_000, False),
    (0, 1_000_000, True)])
def test_pq8_boundaries(env, followers, views, is_outlier):
    assert bool(pq().outliers([K.reference(followers, views)])) is is_outlier


def test_pq8_outliers_come_most_views_first(env):
    refs = [K.reference(500, 1_500_000, name="b", score=90), K.reference(9000, 4_000_000, name="a", score=10),
            K.reference(100, 2_500_000, name="c", score=50), K.reference(50, 900_000, name="d", score=99)]
    assert [r.title for r in pq().outliers(refs)] == ["a", "c", "b"]


def test_pq8_several_outliers_are_offered_most_views_first(env):
    from autoclip import research
    from autoclip.research import store

    for ref in (K.reference(500, 1_500_000, name="third", score=90),
                K.reference(9000, 4_000_000, name="first", score=10),
                K.reference(100, 2_500_000, name="second", score=50)):
        store.upsert(env.conn, ref, NOW, "run-1")
    assert research.reference_hooks(env.conn, "cr-1", limit=3) == ["first", "second", "third"]


def test_pq8_reference_hooks_offers_the_outlier_first_then_the_usual_order(env):
    from autoclip import research
    from autoclip.research import store

    for ref in (K.reference(2_000_000, 5_000_000, name="Big channel hook", score=99),
                K.reference(None, 9_000_000, name="Unknown size hook", score=80),
                K.reference(9800, 1_200_000, name="Small channel hook", score=5),
                K.reference(300, 1_000, name="Quiet hook", score=90)):
        store.upsert(env.conn, ref, NOW, "run-1")
    assert research.reference_hooks(env.conn, "cr-1", limit=1) == ["Small channel hook"]
    assert research.reference_hooks(env.conn, "cr-1", limit=4) == [
        "Small channel hook", "Big channel hook", "Quiet hook", "Unknown size hook"]


# ---- PQ9 titles that leave a question ------------------------------------------------------------------------
@pytest.mark.parametrize("title, kind", [
    ("", None),
    ("Why did he walk away from 12 million dollars?", "question"),
    ("He waited until when?", "question"),
    ("He opened the envelope...", "open_loop"),
    ("Nobody moved until the lawyer spoke", "open_loop"),
    ("Sold the company, THEN lost it", "open_loop"),
    ("Rich on paper, but broke", "open_loop"),
    ("Why the deal died", "open_loop"),
    ("How he got 12 million dollars", "open_loop"),
    ("Read this before you sign", "open_loop"),
    ("He chose the job instead", "open_loop"),
    ("He sold the company for 12 million dollars", "statement"),
    ("The butter show was thence a whyte affair", "statement"),  # none of the words stands on its own
])
def test_pq9_title_kind(env, title, kind):
    assert pq().traits(K.clip_record(env.conn, "t", title=title))["title_kind"] == kind


@pytest.mark.parametrize("stored, want", [
    ("split_screen", "split_screen"), ("blurred_background", "blurred_background"), ("full_frame", "full_frame"),
    ("picture_in_picture", None), (None, None)])
def test_pq9_layout_is_the_clips_metadata_field(env, stored, want):
    from autoclip import db

    K.clip_record(env.conn, "l")
    if stored is not None:
        meta = json.loads(env.conn.execute("SELECT json FROM clips WHERE id='l'").fetchone()[0])
        meta["layout"] = stored
        env.conn.execute("UPDATE clips SET json=? WHERE id='l'", (json.dumps(meta),))
        env.conn.commit()
    assert pq().traits(db.get_clip(env.conn, "l"))["layout"] == want


def test_pq5_traits_leave_unknown_values_empty(env):
    t = pq().traits(K.clip_record(env.conn, "bare", hook="", caption="", title=""))
    assert set(t) == {"hook_archetype", "caption_preset", "length_bucket", "layout", "title_kind"}
    assert t["hook_archetype"] is None and t["caption_preset"] is None and t["title_kind"] is None
    full = pq().traits(K.clip_record(env.conn, "full", duration=32.0))
    assert (full["hook_archetype"], full["caption_preset"], full["length_bucket"]) == ("bold_claim", "beast", "25-45")


# ---- PQ10 visible --------------------------------------------------------------------------------------------
def seed_report(env):
    for i, (stayed, viewed, hook) in enumerate(((40, 80, "curiosity_gap"), (60, 96, "curiosity_gap"),
                                                (70, 50, "bold_claim"), (90, 74, "bold_claim"))):
        pid = add_post(env.conn, age_h=100 + i, hook=hook)
        rec(env.conn, pid, stayed=stayed, viewed=viewed)


def account_summary(env, account="yt1", summary=None):
    data = summary if summary is not None else pq().summary(env.conn, env.cfg, NOW)
    return data["accounts"][account]


def nonzero(counts):
    return {k: v for k, v in counts.items() if v}


def test_pq10_the_summary_says_what_was_read_and_what_was_wrong(env):
    seed_report(env)
    add_post(env.conn, age_h=10)  # never read
    a = account_summary(env)
    assert a["posts_read"] == 4
    assert a["median_stayed_pct"] == pytest.approx(65)  # of 40, 60, 70, 90
    assert a["median_avg_viewed_pct"] == pytest.approx(77)  # of 50, 74, 80, 96
    assert nonzero(a["diagnoses"]) == {"hook": 2, "pacing": 1, "good": 1}
    assert a["best"] is None and a["weakest"] is None, "four posts with q are fewer than eight"
    assert "not enough data" in a["note"]


def test_pq10_with_enough_posts_it_names_the_best_and_the_weakest_trait(env):
    teach(env, 5, hook="bold_claim", stayed=70, viewed=100)  # q 0.9 (every post has the same views: rank 0.5)
    teach(env, 5, hook="bold_claim", stayed=35, viewed=50)  # q 0.5
    teach(env, 9, hook="curiosity_gap", stayed=14, viewed=20)  # q 0.26
    a = account_summary(env)
    best, weakest = a["best"], a["weakest"]
    assert (best["trait"], best["value"], best["posts"]) == ("hook_archetype", "bold_claim", 10)
    assert (weakest["trait"], weakest["value"], weakest["posts"]) == ("hook_archetype", "curiosity_gap", 9)
    assert best["quality"] == pytest.approx(0.7, abs=1e-3), "the plain mean over those posts"
    assert weakest["quality"] == pytest.approx(0.26, abs=1e-3)


def test_pq10_a_trait_value_with_seven_posts_is_not_named(env):
    teach(env, 9, hook="bold_claim", stayed=70, viewed=100)
    teach(env, 7, hook="curiosity_gap", stayed=14, viewed=20)
    a = account_summary(env)
    for side in (a["best"], a["weakest"]):
        assert side is not None and side["value"] != "curiosity_gap" and side["posts"] >= 8


def test_pq10_eight_posts_on_the_account_are_not_eight_per_value(env):
    teach(env, 4, hook="bold_claim", caption="beast", duration=32.0, stayed=70, viewed=100)
    teach(env, 4, hook="curiosity_gap", caption="classic", duration=60.0, title="Why did he leave?",
          stayed=14, viewed=20)
    a = account_summary(env)
    assert a["best"] is None and a["weakest"] is None and "not enough data" in a["note"]


def test_pq10_a_real_page_reading_shows_in_the_summary(env):
    pid = add_post(env.conn, age_h=100, duration=22.0)
    rec(env.conn, pid, stayed=80, shown=None, views=500, avg_view_s=11.0)
    little = add_post(env.conn, age_h=101, duration=22.0)
    rec(env.conn, little, stayed=100, shown=None, views=4)
    a = account_summary(env)
    assert a["posts_read"] == 2 and a["median_avg_viewed_pct"] == pytest.approx(50)
    assert nonzero(a["diagnoses"]) == {"pacing": 1, "not_enough_data": 1}


def test_pq10_only_the_last_ten_are_listed_newest_first(env):
    want = []
    for i in range(13):  # i = 0 is the newest
        stayed = 20 + 3 * i
        pid = add_post(env.conn, age_h=100 + 10 * i)
        rec(env.conn, pid, NOW - timedelta(minutes=i + 1), stayed=stayed, viewed=50)
        d = pq().diagnose(reading(stayed=stayed, viewed=50), 32.0)
        want.append({"post_id": pid, "code": "hook", "second": None, "text": d["text"]})
    recent = account_summary(env)["recent"]
    assert [{k: r[k] for k in ("post_id", "code", "second", "text")} for r in recent] == want[:10]


def test_pq10_an_account_with_no_readings_says_there_is_not_enough_data(env):
    add_post(env.conn, age_h=10)
    a = account_summary(env)
    assert a["posts_read"] == 0 and a["recent"] == [] and nonzero(a["diagnoses"]) == {}
    assert a["best"] is None and a["weakest"] is None
    assert "not enough data" in a["note"]


def test_pq10_status_json_carries_the_quality_block(env, tmp_path, monkeypatch):
    from test_remote import Desk

    seed_report(env)
    desk = Desk(env, tmp_path, monkeypatch)
    status = desk.tick(now=NOW)
    for st in (status, json.loads(desk.status_file.read_text())):
        a = account_summary(env, summary=st["quality"])
        assert a["median_stayed_pct"] == pytest.approx(65)
        assert nonzero(a["diagnoses"]) == {"hook": 2, "pacing": 1, "good": 1}


def test_pq11_a_crash_in_summary_does_not_lose_the_status(env, tmp_path, monkeypatch):
    from test_remote import Desk

    def boom(*a, **k):
        raise RuntimeError("quality broke")

    monkeypatch.setattr(pq(), "summary", boom)
    desk = Desk(env, tmp_path, monkeypatch)
    status = desk.tick(now=NOW)
    assert status["accounts"] is not None and status["recent_posts"] is not None
    assert desk.status_file.exists()
