"""Platform fee in estimated earnings and multi-source visibility in the remote report (spec-cl2.md, Parts 5 and 6).

Written from the spec and the existing test helpers only (no source under autoclip/src was read).

Covers:
  Part 5: track.estimate_usd uses campaign.score_factors["inputs"]["fee"] when a number in [0, 1), defaulting to
          0.10 otherwise (a top-level score_factors["fee"] is ignored); boundaries (0, 0.999, 1, negative, text,
          None); min_views and max_payout_per_clip unchanged; integration with remote status earnings.
  Part 6:
    6.1 campaigns entries include lowercased `source`.
    6.2 top-level `sources` dict keyed by source name for every source with at least one campaign row:
        {"live", "joined", "ready_clips", "posted"}.
    6.3 campaigns list reserves at least remote.MIN_PER_SOURCE (6) live campaigns (best score first, or all if
        fewer) per source after worked campaigns before filling remaining slots up to remote.MAX_CAMPAIGNS.
    6.4 format_status puts all sources on one `sources:` line naming every source with its four counts (omitted
        when there are no sources), and each campaign line shows its source.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest

from conftest import make_campaign
from test_remote_visibility import NOW, fmt, lines_of, overlay, world  # noqa: F401
from test_report_earnings import metric, post as seed_post, row_of, submit as seed_submit

FAR = "2030-06-30T00:00:00+00:00"
BOTH = ["instagram", "youtube"]
EM_DASH = chr(0x2014)
SOURCE_COUNTS_KEYS = {"live", "joined", "ready_clips", "posted"}


def camp(world, cid: str, *, source: str = "contentrewards", status: str = "open", title: str | None = None,
         score: float = 50.0, platforms=None, min_views: int = 0, max_payout: float | None = 500.0,
         cpm: float = 1.0, score_factors: dict | None = None, **over):
    from autoclip import db

    plats = list(platforms or BOTH)
    kw = dict(
        id=cid,
        source=source,
        title=title or f"Podcast {cid}",
        url=f"https://www.{source.lower()}.example/c/{cid}",
        kind="clipping",
        platforms=plats,
        cpm_by_platform={p: cpm for p in plats},
        min_views=min_views,
        max_payout_per_clip=max_payout,
        ends_at=FAR,
        brief_text="Clip the best podcast moments and add captions.",
        score=score,
        score_factors={} if score_factors is None else score_factors,
    )
    kw.update(over)
    c = make_campaign(**kw)
    db.save_campaign(world.env.conn, c, status=status)
    return db.get_campaign(world.env.conn, cid)


def _fee_campaign(score_factors: dict, *, cpm: float = 1.0, min_views: int = 0,
                  max_payout: float | None = 500.0, source: str = "clipster"):
    return make_campaign(
        id="fee-test",
        source=source,
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": cpm, "youtube": cpm * 2},
        min_views=min_views,
        max_payout_per_clip=max_payout,
        ends_at=FAR,
        score_factors=score_factors,
    )


def _has_number(text: str, value: int) -> bool:
    cands = {str(value), f"{value:,}"}
    return any(re.search(r"(?<![\d.,])" + re.escape(c) + r"(?![\d])", text) for c in cands)


# ================================================================================================================
# Part 5: platform fee in estimated earnings
# ================================================================================================================
def test_5_1_estimate_usd_uses_stored_fee_and_defaults_to_ten_percent():
    from autoclip import track

    # Exact examples from the spec: cpm 1.0, 10,000 views
    c_inputs = _fee_campaign({"inputs": {"fee": 0.05}}, cpm=1.0)
    c_default = _fee_campaign({}, cpm=1.0, source="contentrewards")
    c_top_only = _fee_campaign({"fee": 0.05}, cpm=1.0)
    c_both = _fee_campaign({"fee": 0.50, "inputs": {"fee": 0.05}}, cpm=1.0)

    assert track.estimate_usd(c_inputs, "instagram", 10_000) == pytest.approx(9.50)
    assert track.estimate_usd(c_default, "instagram", 10_000) == pytest.approx(9.00)
    assert track.estimate_usd(c_top_only, "instagram", 10_000) == pytest.approx(9.00)
    assert track.estimate_usd(c_both, "instagram", 10_000) == pytest.approx(9.50)


@pytest.mark.parametrize("fee, expected", [
    (0, 10.0),
    (0.0, 10.0),
    (0.05, 9.5),
    (0.25, 7.5),
    (0.999, 0.01),
])
def test_5_1_estimate_usd_valid_fee_boundaries_in_zero_to_one_open(fee, expected):
    from autoclip import track

    c = _fee_campaign({"inputs": {"fee": fee}}, cpm=1.0)
    assert track.estimate_usd(c, "instagram", 10_000) == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize("fee", [0, 0.0, 0.05, 0.25, 0.999])
def test_5_1_estimate_usd_ignores_top_level_fee(fee):
    from autoclip import track

    c = _fee_campaign({"fee": fee}, cpm=1.0)
    assert track.estimate_usd(c, "instagram", 10_000) == pytest.approx(9.00)


@pytest.mark.parametrize("bad_fee", [1, 1.0, 1.5, -0.001, -0.5, -1, "0.05", "five percent", "", None])
def test_5_1_estimate_usd_invalid_or_out_of_range_fee_falls_back_to_ten_percent(bad_fee):
    from autoclip import track

    c = _fee_campaign({"inputs": {"fee": bad_fee}}, cpm=1.0)
    assert track.estimate_usd(c, "instagram", 10_000) == pytest.approx(9.00)
    # Invalid inputs.fee must not fall back to a top-level fee either
    c_with_top = _fee_campaign({"fee": 0.05, "inputs": {"fee": bad_fee}}, cpm=1.0)
    assert track.estimate_usd(c_with_top, "instagram", 10_000) == pytest.approx(9.00)


def test_5_1_estimate_usd_handles_non_dict_inputs_cleanly():
    from autoclip import track

    for sf in ({"inputs": None}, {"inputs": "bad"}, {"inputs": []}, {}):
        c = _fee_campaign(sf, cpm=1.0)
        assert track.estimate_usd(c, "instagram", 10_000) == pytest.approx(9.00)


def test_5_1_estimate_usd_keeps_min_views_and_per_clip_cap():
    from autoclip import track

    c_min = _fee_campaign({"inputs": {"fee": 0.05}}, cpm=1.0, min_views=5000, max_payout=500.0)
    assert track.estimate_usd(c_min, "instagram", 4999) == 0.0
    assert track.estimate_usd(c_min, "instagram", 5000) == pytest.approx(4.75)

    # Zero fee: cap binds unambiguously at 50.0
    c_cap_zero = _fee_campaign({"inputs": {"fee": 0.0}}, cpm=2.0, min_views=0, max_payout=50.0)
    assert track.estimate_usd(c_cap_zero, "instagram", 1_000_000) == pytest.approx(50.0)

    # Non-zero fee: cap still bounds earnings well below uncapped 1900.0 and plateaus as views keep growing
    c_cap_five = _fee_campaign({"inputs": {"fee": 0.05}}, cpm=2.0, min_views=0, max_payout=50.0)
    at_1m = track.estimate_usd(c_cap_five, "instagram", 1_000_000)
    at_10m = track.estimate_usd(c_cap_five, "instagram", 10_000_000)
    assert 0 < at_1m <= 50.0 and at_1m == pytest.approx(at_10m)


def test_5_1_remote_report_earnings_reflect_each_sources_stored_fee(world):
    camp(world, "clipster-e", source="clipster", status="joined", cpm=1.0, score_factors={"inputs": {"fee": 0.05}})
    camp(world, "vyro-e", source="vyro", status="joined", cpm=1.0, score_factors={"inputs": {"fee": 0.0}})
    camp(world, "cr-e", source="contentrewards", status="joined", cpm=1.0, score_factors={})
    camp(world, "top-fee-e", source="clipster", status="joined", cpm=1.0, score_factors={"fee": 0.0})

    p_cl = seed_post(world, 3, cid="clipster-e")
    p_vy = seed_post(world, 4, cid="vyro-e")
    p_cr = seed_post(world, 5, cid="cr-e")
    p_top = seed_post(world, 6, cid="top-fee-e")
    for pid, cid in ((p_cl, "clipster-e"), (p_vy, "vyro-e"), (p_cr, "cr-e"), (p_top, "top-fee-e")):
        metric(world, pid, NOW - timedelta(hours=1), 10_000)
        seed_submit(world, pid, "submitted", cid=cid)

    st = world.tick()
    assert row_of(st, p_cl)["est_usd"] == pytest.approx(9.50)
    assert row_of(st, p_vy)["est_usd"] == pytest.approx(10.00)
    assert row_of(st, p_cr)["est_usd"] == pytest.approx(9.00)
    assert row_of(st, p_top)["est_usd"] == pytest.approx(9.00)
    assert st["earnings"]["est_usd"] == pytest.approx(37.50)


# ================================================================================================================
# Part 6.1: each campaign entry carries its lowercased source
# ================================================================================================================
def test_6_1_campaign_entries_include_lowercased_source_for_worked_and_live_campaigns(world):
    camp(world, "cr-1", source="contentrewards", status="picked", title="Podcast CR")
    camp(world, "cl-1", source="Clipster", status="open", title="Podcast Clipster")
    camp(world, "vy-1", source="VYRO", status="joined", title="Podcast Vyro")
    camp(world, "cl-closed", source="clipster", status="closed", title="Podcast Closed Worked")
    world.clip("cl-closed", "a")  # worked non-live campaign still appears

    st = world.tick()
    by_id = {e["id"]: e for e in st["campaigns"]}
    assert by_id["cr-1"]["source"] == "contentrewards"
    assert by_id["cl-1"]["source"] == "clipster"
    assert by_id["vy-1"]["source"] == "vyro"
    assert by_id["cl-closed"]["source"] == "clipster"

    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    disk_by_id = {e["id"]: e for e in on_disk["campaigns"]}
    assert disk_by_id["cl-1"]["source"] == "clipster"
    assert disk_by_id["vy-1"]["source"] == "vyro"


# ================================================================================================================
# Part 6.2: top-level `sources` breakdown
# ================================================================================================================
def test_6_2_sources_is_empty_dict_when_no_campaigns_exist(world):
    st = world.tick()
    assert "sources" in st and st["sources"] == {}


def test_6_2_sources_counts_live_joined_ready_clips_and_posted_per_source_without_mixing(world):
    # contentrewards: 1 open, 1 picked, 2 joined, 1 dropped, 1 closed -> live=4, joined=2
    camp(world, "cr-open", source="contentrewards", status="open")
    camp(world, "cr-picked", source="contentrewards", status="picked")
    camp(world, "cr-j1", source="contentrewards", status="joined")
    camp(world, "cr-j2", source="contentrewards", status="joined")
    camp(world, "cr-drop", source="contentrewards", status="dropped")
    camp(world, "cr-closed", source="contentrewards", status="closed")
    # 3 ready clips + 1 excluded + posted clips -> ready_clips=3
    world.clip("cr-j1", "r1")
    world.clip("cr-j1", "r2")
    world.clip("cr-picked", "r3")
    c_excl = world.clip("cr-j2", "ex")
    world.env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (c_excl,))
    world.env.conn.commit()
    # 2 published posts (one ig, one yt) + 1 failed_safe + 1 unknown -> posted=2
    world.published("ig1", NOW - timedelta(hours=5), "cr-j1", platform="instagram")
    world.published("yt1", NOW - timedelta(hours=4), "cr-j2", platform="youtube")
    p_fail = world.env.seed.post("ig1", NOW - timedelta(hours=3), campaign_id="cr-j1", status="failed_safe",
                                 post_url=None)
    p_unk = world.env.seed.post("ig1", NOW - timedelta(hours=2), campaign_id="cr-j1", status="unknown",
                                post_url=None)
    world.env.conn.execute(
        "UPDATE clips SET status='posted' WHERE id IN (SELECT clip_id FROM posts WHERE id IN (?, ?))",
        (p_fail, p_unk),
    )
    world.env.conn.commit()

    # clipster: 2 open, 1 joined, 1 new -> live=3, joined=1; 2 ready clips; 0 posted
    camp(world, "cl-o1", source="clipster", status="open")
    camp(world, "cl-o2", source="clipster", status="open")
    camp(world, "cl-j1", source="clipster", status="joined")
    camp(world, "cl-new", source="clipster", status="new")
    world.clip("cl-j1", "r1")
    world.clip("cl-j1", "r2")

    # vyro: only 1 dropped campaign -> STILL present with all zeros
    camp(world, "vy-drop", source="vyro", status="dropped")

    before = world.snapshot()
    st = world.tick()
    assert world.snapshot() == before, "building sources must be read-only"

    sources = st["sources"]
    assert set(sources) == {"contentrewards", "clipster", "vyro"}
    for name, counts in sources.items():
        assert set(counts) == SOURCE_COUNTS_KEYS, (name, counts)
        for k, v in counts.items():
            assert isinstance(v, int) and not isinstance(v, bool), (name, k, v)

    assert sources["contentrewards"] == {"live": 4, "joined": 2, "ready_clips": 3, "posted": 2}
    assert sources["clipster"] == {"live": 3, "joined": 1, "ready_clips": 2, "posted": 0}
    assert sources["vyro"] == {"live": 0, "joined": 0, "ready_clips": 0, "posted": 0}

    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert on_disk["sources"] == sources


def test_6_2_sources_omits_marketplaces_with_zero_campaign_rows(world):
    camp(world, "cl-only", source="clipster", status="open")
    st = world.tick()
    assert set(st["sources"]) == {"clipster"}
    assert "contentrewards" not in st["sources"] and "vyro" not in st["sources"]


# ================================================================================================================
# Part 6.3: per-source fair share in status["campaigns"]
# ================================================================================================================
def test_6_3_min_per_source_prevents_one_marketplace_crowding_out_others_and_picks_best_scores_first(world):
    from autoclip import remote

    assert remote.MIN_PER_SOURCE == 6
    max_c = remote.MAX_CAMPAIGNS

    # 55 Content Rewards campaigns named "00-CR-..." so they sort before everything alphabetically
    for i in range(max_c + 15):
        camp(world, f"cr-{i:02d}", source="contentrewards", status="open", title=f"00-CR-{i:02d}", score=50.0)

    # 10 Clipster campaigns: 4 low-scored with earlier titles, 6 high-scored with later titles
    for i in range(4):
        camp(world, f"cl-low-{i}", source="clipster", status="open", title=f"A-Clip-Low-{i}", score=5.0 + i)
    high_clipster = []
    for i in range(6):
        cid = f"cl-high-{i}"
        camp(world, cid, source="clipster", status="open", title=f"Z-Clip-High-{i}", score=90.0 + i)
        high_clipster.append(cid)

    # 10 Vyro campaigns: 4 low-scored with earlier titles, 6 high-scored with later titles
    for i in range(4):
        camp(world, f"vy-low-{i}", source="vyro", status="open", title=f"A-Vyro-Low-{i}", score=4.0 + i)
    high_vyro = []
    for i in range(6):
        cid = f"vy-high-{i}"
        camp(world, cid, source="vyro", status="open", title=f"Z-Vyro-High-{i}", score=80.0 + i)
        high_vyro.append(cid)

    entries = world.tick()["campaigns"]
    assert len(entries) == max_c
    assert len({e["id"] for e in entries}) == max_c, "no duplicate campaign entries"

    cl_ids = {e["id"] for e in entries if e["source"] == "clipster"}
    vy_ids = {e["id"] for e in entries if e["source"] == "vyro"}
    cr_ids = {e["id"] for e in entries if e["source"] == "contentrewards"}

    assert cl_ids == set(high_clipster), f"expected top {remote.MIN_PER_SOURCE} Clipster by score, got {cl_ids}"
    assert vy_ids == set(high_vyro), f"expected top {remote.MIN_PER_SOURCE} Vyro by score, got {vy_ids}"
    assert len(cr_ids) == max_c - 2 * remote.MIN_PER_SOURCE


def test_6_3_source_with_fewer_live_campaigns_than_min_per_source_gets_all_of_them(world):
    from autoclip import remote

    max_c = remote.MAX_CAMPAIGNS
    for i in range(max_c + 10):
        camp(world, f"cr-{i:02d}", source="contentrewards", status="open", title=f"00-CR-{i:02d}", score=50.0)
    # Vyro has only 2 live campaigns (fewer than MIN_PER_SOURCE=6) plus 5 dropped ones that must not appear
    camp(world, "vy-live-1", source="vyro", status="open", title="Z-Vyro-Live-1", score=30.0)
    camp(world, "vy-live-2", source="vyro", status="joined", title="Z-Vyro-Live-2", score=20.0)
    for i in range(5):
        camp(world, f"vy-drop-{i}", source="vyro", status="dropped", title=f"A-Vyro-Drop-{i}", score=99.0)
    # Clipster has 8 live campaigns
    for i in range(8):
        camp(world, f"cl-{i}", source="clipster", status="open", title=f"Z-Clip-{i}", score=40.0 + i)

    entries = world.tick()["campaigns"]
    assert len(entries) == max_c
    assert len({e["id"] for e in entries}) == max_c

    vy_ids = {e["id"] for e in entries if e["source"] == "vyro"}
    cl_ids = {e["id"] for e in entries if e["source"] == "clipster"}
    assert vy_ids == {"vy-live-1", "vy-live-2"}, "all live Vyro campaigns included and no dropped ones"
    assert len(cl_ids) >= remote.MIN_PER_SOURCE
    assert {f"cl-{i}" for i in range(2, 8)}.issubset(cl_ids), "top 6 Clipster campaigns by score must be included"


def test_6_3_worked_campaigns_come_first_and_never_get_cut_for_other_sources(world):
    from autoclip import remote

    max_c = remote.MAX_CAMPAIGNS
    # Case A: 5 worked Content Rewards + 50 unworked CR + 10 unworked Clipster
    worked_ids = []
    for i in range(5):
        cid = f"cr-worked-{i}"
        camp(world, cid, source="contentrewards", status="closed", title=f"Z-Worked-{i}", score=1.0)
        world.clip(cid, "a")
        worked_ids.append(cid)
    for i in range(max_c + 10):
        camp(world, f"cr-live-{i:02d}", source="contentrewards", status="open", title=f"00-CR-{i:02d}", score=50.0)
    for i in range(10):
        camp(world, f"cl-{i}", source="clipster", status="open", title=f"Z-Clip-{i}", score=10.0 + i)

    entries = world.tick()["campaigns"]
    assert len(entries) == max_c
    assert [e["id"] for e in entries[:5]] == sorted(worked_ids), "worked campaigns always come first"
    cl_ids = {e["id"] for e in entries if e["source"] == "clipster"}
    assert len(cl_ids) >= remote.MIN_PER_SOURCE, "Clipster still receives its fair share after worked campaigns"


def test_6_3_max_campaigns_worked_are_never_dropped_for_unworked_other_sources(world):
    from autoclip import remote

    max_c = remote.MAX_CAMPAIGNS
    worked_ids = set()
    for i in range(max_c):
        cid = f"cr-w-{i:02d}"
        camp(world, cid, source="contentrewards", status="picked", title=f"Worked {i:02d}", score=5.0)
        world.clip(cid, "a")
        worked_ids.add(cid)
    for i in range(10):
        camp(world, f"cl-u-{i}", source="clipster", status="open", title=f"A-Clip-{i}", score=99.0)

    entries = world.tick()["campaigns"]
    assert len(entries) == max_c
    assert {e["id"] for e in entries} == worked_ids


# ================================================================================================================
# Part 6.4: format_status shows `sources:` line and each campaign's source
# ================================================================================================================
def test_6_4_format_status_has_sources_line_with_each_source_and_four_counts_and_campaign_sources(world):
    # Use distinct numbers per source so we can verify every count unambiguously on the sources: line
    # contentrewards: live=3 (1 open, 1 picked, 1 joined), joined=1, ready_clips=2, posted=4
    camp(world, "cr-o", source="contentrewards", status="open", title="CR Open Show")
    camp(world, "cr-p", source="contentrewards", status="picked", title="CR Picked Show")
    camp(world, "cr-j", source="contentrewards", status="joined", title="CR Joined Show")
    world.clip("cr-j", "a")
    world.clip("cr-j", "b")
    for h in range(4):
        world.published("ig1", NOW - timedelta(hours=10 + h), "cr-j")

    # clipster: live=7 (5 open, 2 joined), joined=2, ready_clips=6, posted=0
    for i in range(5):
        camp(world, f"cl-o-{i}", source="clipster", status="open", title=f"Clipster Open {i}")
    camp(world, "cl-j-0", source="clipster", status="joined", title="Clipster Joined Zero")
    camp(world, "cl-j-1", source="clipster", status="joined", title="Clipster Joined One")
    for i in range(6):
        world.clip("cl-j-0", f"c{i}")

    # vyro: live=1 (1 open), joined=0, ready_clips=0, posted=0
    camp(world, "vy-o", source="vyro", status="open", title="Vyro Single Show")

    st = world.tick()
    text = fmt(st)
    assert EM_DASH not in text, "format_status output must never contain an em dash"
    out = lines_of(text)

    src_lines = [ln for ln in out if ln.startswith("sources:")]
    assert len(src_lines) == 1, "expected one line starting with 'sources:', got:\n" + text
    sline = src_lines[0]
    sidx = out.index(sline)
    assert sidx + 1 == len(out) or not out[sidx + 1].startswith("  "), (
        f"sources must be on a single line, not split onto indented lines:\n{text}"
    )
    for name, counts in st["sources"].items():
        assert name in sline.lower(), f"{name!r} missing from sources line: {sline!r}"
        for val in counts.values():
            assert _has_number(sline, val), f"count {val} for {name} missing from {sline!r}"

    # Every campaign line under campaigns: names its source
    camp_head = out.index(next(ln for ln in out if ln.startswith("campaigns:")))
    camp_lines = []
    for ln in out[camp_head + 1:]:
        if not ln.startswith("  "):
            break
        camp_lines.append(ln)
    assert camp_lines, "expected campaign lines under campaigns:"
    for entry in st["campaigns"]:
        matching = [ln for ln in camp_lines if entry["title"] in ln]
        assert matching, f"campaign {entry['title']!r} missing from campaigns section"
        assert entry["source"] in matching[0].lower(), f"source {entry['source']!r} missing from line: {matching[0]!r}"


def test_6_4_format_status_omits_sources_line_when_no_sources_exist(world):
    st = world.tick()
    assert st["sources"] == {}
    text = fmt(st)
    assert not any(ln.startswith("sources:") for ln in lines_of(text)), text


def test_6_4_format_status_handles_older_status_without_sources_or_campaign_source(world):
    world.baseline()
    st = dict(world.tick())
    st.pop("sources", None)
    st["campaigns"] = [{k: v for k, v in e.items() if k != "source"} for e in st["campaigns"]]
    text = fmt(st)
    assert not any(ln.startswith("sources:") for ln in lines_of(text))
    assert "campaigns:" in text
