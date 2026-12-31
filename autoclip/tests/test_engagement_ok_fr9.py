"""Behavioural and property tests for FR9 (small engagement minimum) in docs/INVARIANTS.md.

Written strictly from the FR1-FR9 specification and public signatures without reading product code.
Uses temporary SQLite databases and real entry points without touching the network or ~/.autoclip.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from autoclip import appbridge, db, fairrules, loop, memberrules, rulelinks
from conftest import make_campaign
from loopkit import loop_accounts

USES_MEMBER_RULES = True

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
FAR = "2028-06-30T00:00:00+00:00"
RULE_URL = "https://reachclipping.com/FR9RulesTest"
CLEAN_BRIEF = (
    "Clip the best moments from the podcast stream, add clean captions, and keep clips under 60 seconds. "
    "No bots or purchased views. Payouts are processed weekly."
)
MEMBER_CLEAN = (
    "Member campaign instructions: post original edits from the approved footage folder, keep captions legible, "
    "and submit your link within 30 minutes of posting."
)

PROP = settings(
    derandomize=True,
    max_examples=80,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


def _kv_clear(conn, key: str) -> None:
    conn.execute("DELETE FROM kv WHERE key=?", (key,))
    conn.commit()


def _html_page(body: str) -> tuple[int, str]:
    pad = (
        "Clipping rules for this campaign. Post your clips on Instagram Reels or YouTube Shorts. "
        "Every clip must be under 90 seconds and carry your own captions. Payments are made every Friday "
        "for approved clips. Do not repost clips made by other clippers and keep edits clean. "
    )
    return 200, f"<html><body><main><p>{pad}{body}</p></main></body></html>"


def _seed_campaign(
    env,
    cid: str,
    *,
    source: str = "contentrewards",
    status: str = "open",
    title: str = "Daily Podcast Highlights",
    brief_text: str = CLEAN_BRIEF,
    score: float = 6.0,
    min_engagement_pct: float | None = None,
    member_text: str | None = MEMBER_CLEAN,
):
    c = make_campaign(
        id=cid,
        source=source,
        title=title,
        brief_text=brief_text,
        status=status,
        score=score,
        platforms=["instagram", "youtube"],
        min_engagement_pct=min_engagement_pct,
        ends_at=FAR,
    )
    db.save_campaign(env.conn, c, status=status)
    if status == "joined" and source == "contentrewards" and member_text is not None:
        memberrules.store(env.conn, cid, member_text, NOW)
    return db.get_campaign(env.conn, cid)


@pytest.fixture
def env(make_env):
    return make_env(loop_accounts())


# ---------------------------------------------------------------------------
# 1. Realistic brand brief sentences: plain and HTML, formats, word orders,
#    headings with next-line figures, ranges, multi-sentence briefs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected_max",
    [
        # Plain text: number after words, different percentage formats
        ("Minimum engagement: 0.2% required for approval.", 0.2),
        ("Minimum engagement: 0.20% engagement or higher is always required for approval.", 0.2),
        ("Engagement rate must be at least 0,2 % to qualify for payout.", 0.2),
        ("Minimum engagement rate of 0.2 percent applies to all clips.", 0.2),
        ("Reach an engagement rate above 0.25% of views.", 0.25),
        ("Videos with less than 0,35 % engagement will be refused.", 0.35),
        ("All clips must keep at least 0.5 percent engagement to be approved.", 0.5),
        # Plain text: number before words
        ("0.2% minimum engagement rate required.", 0.2),
        ("0,2 % minimum engagement is required for payout.", 0.2),
        ("0.2 percent minimum engagement rate.", 0.2),
        ("At least 0.15% engagement rate required for approval.", 0.15),
        ("0.3% minimum engagement rate applies.", 0.3),
        ("0,4 % minimum engagement required on Reels.", 0.4),
        ("0.5 percent minimum engagement for payout.", 0.5),
        # HTML formatting
        ("<p>ALL CLIPS MUST REACH MINIMUM <strong>0.2%</strong> Engagement to be Approved.</p>", 0.2),
        ("<ul><li>Keep at least a 0,2 % engagement rate.</li></ul>", 0.2),
        ("<div>Minimum engagement: 0.2 percent<br/>Submit within 24 hours.</div>", 0.2),
        ("<p>All clips require <strong>0.35%</strong> minimum engagement rate.</p>", 0.35),
        ("<ul><li>Minimum engagement rate of 0,5 % required for payout.</li></ul>", 0.5),
        ("<div><span>0.4 percent minimum engagement applies.</span></div>", 0.4),
    ],
)
def test_fr9_realistic_single_figure_sentences_plain_and_html(text: str, expected_max: float):
    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n{text}")
    expected_default = ["engagement_minimum"] if expected_max > 0.2 else []
    assert fairrules.traps(c) == expected_default, (text, expected_max)
    assert fairrules.traps(c, limit=expected_max) == [], (text, expected_max)
    assert fairrules.traps(c, limit=max(0.0, expected_max - 0.01)) == ["engagement_minimum"], (text, expected_max)
    assert fairrules.traps(c, limit=0.0) == ["engagement_minimum"], text


@pytest.mark.parametrize(
    "text,expected_max",
    [
        ("Minimum engagement\n0.2%", 0.2),
        ("Minimum engagement:\n0.20% required for approval", 0.2),
        ("Minimum Engagement Rate\n0,2 %", 0.2),
        ("Minimum engagement\n0.2 percent", 0.2),
        ("Minimum engagement\n0.5%", 0.5),
        ("<h3>Minimum engagement</h3>\n<p>0.2%</p>", 0.2),
        ("<h3>Minimum engagement</h3>\n<p>0.5%</p>", 0.5),
        ("<strong>Minimum engagement</strong><br/>0.2%", 0.2),
        ("<strong>Minimum engagement</strong><br/>0.4%", 0.4),
    ],
)
def test_fr9_heading_with_figure_on_next_line(text: str, expected_max: float):
    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n\n{text}")
    expected_default = ["engagement_minimum"] if expected_max > 0.2 else []
    assert fairrules.traps(c) == expected_default, (text, expected_max)
    assert fairrules.traps(c, limit=expected_max) == [], (text, expected_max)
    assert fairrules.traps(c, limit=max(0.0, expected_max - 0.05)) == ["engagement_minimum"], (text, expected_max)
    assert fairrules.traps(c, limit=0.0) == ["engagement_minimum"], text


@pytest.mark.parametrize(
    "text,expected_max",
    [
        ("Minimum engagement: 0.1%-0.2% depending on platform.", 0.2),
        ("Keep engagement between 0.05% and 0.2% for approval.", 0.2),
        ("Minimum engagement rate of 0.1% to 0.5% required for payout.", 0.5),
        ("Must reach 0.1% - 0.35% engagement to qualify.", 0.35),
        ("Minimum engagement is 0.1% on YouTube Shorts and 0.5% on Instagram Reels.", 0.5),
        ("Minimum engagement is 0.5% on TikTok and 0.1% on YouTube Shorts.", 0.5),
        ("<p>Minimum engagement: 0,1 % to 0,4 % across platforms.</p>", 0.4),
        ("<li>Keep at least 0.1 percent to 0.2 percent engagement rate.</li>", 0.2),
    ],
)
def test_fr9_ranges_and_multiple_figures_in_one_sentence_use_max(text: str, expected_max: float):
    c = make_campaign(brief_text=f"{CLEAN_BRIEF}\n{text}")
    expected_default = ["engagement_minimum"] if expected_max > 0.2 else []
    assert fairrules.traps(c) == expected_default, (text, expected_max)
    assert fairrules.traps(c, limit=expected_max) == [], (text, expected_max)
    assert fairrules.traps(c, limit=max(0.0, expected_max - 0.05)) == ["engagement_minimum"], (text, expected_max)


@pytest.mark.parametrize(
    "cid,text,held",
    [
        ("cr-fr9-heading-range", "Minimum engagement:\n0.2% to 3%", True),
        ("cr-fr9-likes-comments", "min 0.2% likes and 3% comments engagement", True),
        ("cr-fr9-heading-no-fig", "Minimum engagement\nPost 3 clips. 20% bonus", True),
        (
            "cr-fr9-bonus-not-demand",
            "Pays $1.50 per 1,000. 5% bonus. Great engagement helps you reach more",
            False,
        ),
    ],
)
def test_fr9_heading_ranges_multi_metric_and_bonus_sentences(env, cid: str, text: str, held: bool):
    c = _seed_campaign(env, cid, brief_text=f"{CLEAN_BRIEF}\n{text}", min_engagement_pct=None)
    expected_traps = ["engagement_minimum"] if held else []
    expected_block = "unfair rules: engagement_minimum" if held else None
    assert fairrules.traps(c) == expected_traps, text
    assert fairrules.block(env.conn, c) == expected_block, text
    assert loop.campaign_block(env.conn, c, NOW) == expected_block, text
    if not held:
        assert fairrules.traps(c, limit=0.0) == [], text


def test_fr9_two_sentences_with_different_figures_in_either_order(env):
    low_then_high = (
        f"{CLEAN_BRIEF}\n"
        "YouTube Shorts requires a 0.1% minimum engagement rate. "
        "Instagram Reels requires a 0.5% minimum engagement rate."
    )
    high_then_low = (
        f"{CLEAN_BRIEF}\n"
        "Instagram Reels requires a 0.5% minimum engagement rate. "
        "YouTube Shorts requires a 0.1% minimum engagement rate."
    )
    both_low = (
        f"{CLEAN_BRIEF}\n"
        "YouTube Shorts requires a 0.1% minimum engagement rate. "
        "Instagram Reels requires a 0.2% minimum engagement rate."
    )

    for text in (low_then_high, high_then_low):
        c = make_campaign(brief_text=text)
        assert fairrules.traps(c) == ["engagement_minimum"]
        assert fairrules.traps(c, limit=0.2) == ["engagement_minimum"]
        assert fairrules.traps(c, limit=0.49) == ["engagement_minimum"]
        assert fairrules.traps(c, limit=0.5) == []

    c_both = make_campaign(brief_text=both_low)
    assert fairrules.traps(c_both) == []
    assert fairrules.traps(c_both, limit=0.2) == []
    assert fairrules.traps(c_both, limit=0.15) == ["engagement_minimum"]
    assert fairrules.traps(c_both, limit=0.05) == ["engagement_minimum"]

    # Prove through loop.campaign_block as well
    camp_lh = _seed_campaign(env, "cr-fr9-lh", brief_text=low_then_high)
    camp_ok = _seed_campaign(env, "cr-fr9-ok2", brief_text=both_low)
    assert loop.campaign_block(env.conn, camp_lh, NOW) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, camp_ok, NOW) is None


# ---------------------------------------------------------------------------
# 2. Linked rule document via extra_text and rulelinks + loop.campaign_block
# ---------------------------------------------------------------------------

def test_fr9_linked_rule_document_via_extra_text_and_campaign_block(env):
    clean = make_campaign(brief_text=CLEAN_BRIEF)
    extra_ok = "<p>Official rules: minimum engagement is 0.2% for all submissions.</p>"
    extra_high = "<p>Official rules: minimum engagement is 0.45% for all submissions.</p>"

    assert fairrules.traps(clean, extra_text=extra_ok) == []
    assert fairrules.traps(clean, extra_text=extra_ok, limit=0.19) == ["engagement_minimum"]
    assert fairrules.traps(clean, extra_text=extra_high) == ["engagement_minimum"]
    assert fairrules.traps(clean, extra_text=extra_high, limit=0.5) == []

    assert fairrules.block(env.conn, clean, extra_text=extra_ok) is None
    assert fairrules.block(env.conn, clean, extra_text=extra_high) == "unfair rules: engagement_minimum"

    # Real rulelinks page through loop.campaign_block
    c_ok = _seed_campaign(env, "cr-fr9-link-ok", brief_text=f"{CLEAN_BRIEF} Rules: {RULE_URL}")
    rulelinks.refresh(
        env.conn,
        c_ok,
        NOW,
        get=lambda _u: _html_page("Minimum engagement: 0.20% engagement or higher is required."),
        force=True,
    )
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_ok.id), NOW) is None

    db.kv_set(env.conn, "engagement_ok_pct", "0.1")
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_ok.id), NOW) == "unfair rules: engagement_minimum"

    _kv_clear(env.conn, "engagement_ok_pct")
    c_hi = _seed_campaign(env, "cr-fr9-link-hi", brief_text=f"{CLEAN_BRIEF} Rules: {RULE_URL}")
    rulelinks.refresh(
        env.conn,
        c_hi,
        NOW,
        get=lambda _u: _html_page("Minimum engagement: 0.6% engagement or higher is required."),
        force=True,
    )
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_hi.id), NOW) == "unfair rules: engagement_minimum"
    db.kv_set(env.conn, "engagement_ok_pct", "1")
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_hi.id), NOW) is None


# ---------------------------------------------------------------------------
# 3. Field and text disagreeing, unnumbered text demands, limits on both sides
# ---------------------------------------------------------------------------

def test_fr9_field_and_text_disagreement_and_unnumbered_demand(env):
    # Field <= limit, text > limit -> MUST block (field never overrides higher figure in text)
    c_field_low_text_high = make_campaign(
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.5% required for approval.",
        min_engagement_pct=0.1,
    )
    assert fairrules.traps(c_field_low_text_high, limit=0.2) == ["engagement_minimum"]
    assert fairrules.traps(c_field_low_text_high, limit=0.5) == []

    # Field > limit, text <= limit -> MUST block (field alone triggers when r_f > L)
    c_field_high_text_low = make_campaign(
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.1% required for approval.",
        min_engagement_pct=0.5,
    )
    assert fairrules.traps(c_field_high_text_low, limit=0.2) == ["engagement_minimum"]
    assert fairrules.traps(c_field_high_text_low, limit=0.5) == []

    # Field alone, no text demand
    c_field_eq = make_campaign(brief_text=CLEAN_BRIEF, min_engagement_pct=0.2)
    assert fairrules.traps(c_field_eq, limit=0.2) == []
    assert fairrules.traps(c_field_eq, limit=0.19) == ["engagement_minimum"]
    assert fairrules.traps(c_field_eq, limit=0.0) == ["engagement_minimum"]

    # Unnumbered text demand (P(d) is empty): allowed iff 0 < r_f <= L
    unnumbered = f"{CLEAN_BRIEF}\nMinimum engagement applies for payout approval."
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=None), limit=0.2) == [
        "engagement_minimum"
    ]
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=None), limit=100.0) == [
        "engagement_minimum"
    ]
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=0.0), limit=0.2) == [
        "engagement_minimum"
    ]
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=0.2), limit=0.2) == []
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=0.2), limit=0.19) == [
        "engagement_minimum"
    ]
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=0.5), limit=0.2) == [
        "engagement_minimum"
    ]
    assert fairrules.traps(make_campaign(brief_text=unnumbered, min_engagement_pct=0.5), limit=0.5) == []

    # Prove field vs text disagreement through loop.campaign_block
    c_db_1 = _seed_campaign(
        env,
        "cr-fr9-disagree-1",
        brief_text=f"{CLEAN_BRIEF}\nKeep at least a 0.6% engagement rate.",
        min_engagement_pct=0.15,
    )
    c_db_2 = _seed_campaign(
        env,
        "cr-fr9-disagree-2",
        brief_text=f"{CLEAN_BRIEF}\nKeep at least a 0.15% engagement rate.",
        min_engagement_pct=0.6,
    )
    c_db_3 = _seed_campaign(
        env,
        "cr-fr9-agree-ok",
        brief_text=f"{CLEAN_BRIEF}\nKeep at least a 0.2% engagement rate.",
        min_engagement_pct=0.2,
    )
    assert loop.campaign_block(env.conn, c_db_1, NOW) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, c_db_2, NOW) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, c_db_3, NOW) is None


@pytest.mark.parametrize("limit", [0.0, 0.05, 0.1, 0.19, 0.2, 0.21, 0.5, 1.0, 5.0, 100.0])
def test_fr9_limits_on_both_sides_of_zero_point_two(limit: float):
    for figure in (0.1, 0.2, 0.21, 0.5, 1.0, 5.0, 100.0):
        c_text = make_campaign(brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: {figure}% required.")
        c_field = make_campaign(brief_text=CLEAN_BRIEF, min_engagement_pct=figure)
        expected = ["engagement_minimum"] if figure > limit else []
        assert fairrules.traps(c_text, limit=limit) == expected, (limit, figure, "text")
        assert fairrules.traps(c_field, limit=limit) == expected, (limit, figure, "field")


# ---------------------------------------------------------------------------
# 4. Stored kv engagement_ok_pct values: unset, 0, 1, 100, and invalid values
# ---------------------------------------------------------------------------

def test_fr9_stored_kv_valid_and_unset_values_through_block_and_campaign_block(env):
    c_01 = _seed_campaign(env, "cr-fr9-kv-01", brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.1% required.")
    c_02 = _seed_campaign(env, "cr-fr9-kv-02", brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.2% required.")
    c_05 = _seed_campaign(env, "cr-fr9-kv-05", brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.5% required.")
    c_10 = _seed_campaign(env, "cr-fr9-kv-10", brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 1.0% required.")
    c_15 = _seed_campaign(env, "cr-fr9-kv-15", brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 1.5% required.")

    # Unset -> 0.2
    assert db.kv_get(env.conn, "engagement_ok_pct") is None
    assert fairrules.engagement_ok_pct(env.conn) == pytest.approx(0.2)
    assert fairrules.block(env.conn, c_02) is None
    assert loop.campaign_block(env.conn, c_02, NOW) is None
    assert fairrules.block(env.conn, c_05) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, c_05, NOW) == "unfair rules: engagement_minimum"

    # Stored "0" -> 0.0 (FR1 unchanged)
    db.kv_set(env.conn, "engagement_ok_pct", "0")
    assert fairrules.engagement_ok_pct(env.conn) == 0.0
    assert fairrules.block(env.conn, c_01) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, c_01, NOW) == "unfair rules: engagement_minimum"
    assert fairrules.block(env.conn, c_02) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, c_02, NOW) == "unfair rules: engagement_minimum"

    # Stored "1" -> 1.0
    db.kv_set(env.conn, "engagement_ok_pct", "1")
    assert fairrules.engagement_ok_pct(env.conn) == pytest.approx(1.0)
    assert fairrules.block(env.conn, c_05) is None
    assert loop.campaign_block(env.conn, c_05, NOW) is None
    assert fairrules.block(env.conn, c_10) is None
    assert loop.campaign_block(env.conn, c_10, NOW) is None
    assert fairrules.block(env.conn, c_15) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, c_15, NOW) == "unfair rules: engagement_minimum"

    # Stored "100" -> 100.0
    db.kv_set(env.conn, "engagement_ok_pct", "100")
    assert fairrules.engagement_ok_pct(env.conn) == pytest.approx(100.0)
    assert loop.campaign_block(env.conn, c_15, NOW) is None


@pytest.mark.parametrize(
    "bad_raw",
    [
        "not-a-number",
        "",
        "   ",
        "0.2%",
        "none",
        "-0.01",
        "-0.2",
        "-5",
        "inf",
        "+inf",
        "-inf",
        "infinity",
        "nan",
        "NaN",
        "100.01",
        "101",
        "999",
    ],
)
def test_fr9_invalid_stored_kv_values_collapse_to_zero_never_default(env, bad_raw: str):
    db.kv_set(env.conn, "engagement_ok_pct", bad_raw)
    assert fairrules.engagement_ok_pct(env.conn) == 0.0, bad_raw

    c_small = _seed_campaign(
        env,
        "cr-fr9-bad-kv",
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.1% required.",
        min_engagement_pct=0.1,
    )
    c_02 = _seed_campaign(
        env,
        "cr-fr9-bad-kv-02",
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.2% required.",
    )
    assert fairrules.block(env.conn, c_small) == "unfair rules: engagement_minimum", bad_raw
    assert loop.campaign_block(env.conn, c_small, NOW) == "unfair rules: engagement_minimum", bad_raw
    assert fairrules.block(env.conn, c_02) == "unfair rules: engagement_minimum", bad_raw
    assert loop.campaign_block(env.conn, c_02, NOW) == "unfair rules: engagement_minimum", bad_raw


# ---------------------------------------------------------------------------
# 5. Low engagement ban and audience demand never depend on L
# ---------------------------------------------------------------------------

def test_fr9_low_engagement_ban_and_audience_demand_never_depend_on_limit(env):
    c_low = _seed_campaign(
        env,
        "cr-fr9-low-ban",
        brief_text=(
            f"{CLEAN_BRIEF}\n"
            "Minimum engagement: 0.2% required for approval. "
            "DO NOT post to accounts with low engagement."
        ),
    )
    c_aud = _seed_campaign(
        env,
        "cr-fr9-aud-dem",
        brief_text=(
            f"{CLEAN_BRIEF}\n"
            "Minimum engagement: 0.15% required for approval. "
            "Mandatory 50% US Audience."
        ),
    )
    c_both = _seed_campaign(
        env,
        "cr-fr9-both-traps",
        brief_text=(
            f"{CLEAN_BRIEF}\n"
            "Minimum engagement: 0.2% required. "
            "DO NOT post to accounts with low engagement. "
            "T1 audience required."
        ),
    )

    for lim in (0.2, 1.0, 100.0):
        assert fairrules.traps(c_low, limit=lim) == ["low_engagement_ban"]
        assert fairrules.traps(c_aud, limit=lim) == ["audience_demand"]
        assert fairrules.traps(c_both, limit=lim) == ["low_engagement_ban", "audience_demand"]

    # At limit=0, engagement_minimum comes back in canonical order
    assert fairrules.traps(c_both, limit=0.0) == [
        "engagement_minimum",
        "low_engagement_ban",
        "audience_demand",
    ]

    # Through block and loop.campaign_block with default 0.2 and high limit 100
    for kv_val in (None, "1", "100"):
        if kv_val is None:
            _kv_clear(env.conn, "engagement_ok_pct")
        else:
            db.kv_set(env.conn, "engagement_ok_pct", kv_val)
        assert fairrules.block(env.conn, c_low) == "unfair rules: low_engagement_ban"
        assert loop.campaign_block(env.conn, c_low, NOW) == "unfair rules: low_engagement_ban"
        assert fairrules.block(env.conn, c_aud) == "unfair rules: audience_demand"
        assert loop.campaign_block(env.conn, c_aud, NOW) == "unfair rules: audience_demand"
        assert loop.campaign_block(env.conn, c_both, NOW) == "unfair rules: low_engagement_ban, audience_demand"


# ---------------------------------------------------------------------------
# 6. Already-joined campaigns and campaign-set app verb
# ---------------------------------------------------------------------------

def test_fr9_already_joined_campaign_respects_limit_and_member_rules(env):
    joined_ok = _seed_campaign(
        env,
        "cr-fr9-joined-ok",
        status="joined",
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.2% required for payout.",
    )
    joined_hi = _seed_campaign(
        env,
        "cr-fr9-joined-hi",
        status="joined",
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.5% required for payout.",
    )
    joined_member_ok = _seed_campaign(
        env,
        "cr-fr9-joined-mem-ok",
        status="joined",
        brief_text=CLEAN_BRIEF,
        member_text=f"{MEMBER_CLEAN}\nMinimum engagement rate of 0.2% applies.",
    )
    joined_member_hi = _seed_campaign(
        env,
        "cr-fr9-joined-mem-hi",
        status="joined",
        brief_text=CLEAN_BRIEF,
        member_text=f"{MEMBER_CLEAN}\nMinimum engagement rate of 0.6% applies.",
    )

    # Default L = 0.2
    assert loop.campaign_block(env.conn, joined_ok, NOW) is None
    assert loop.campaign_block(env.conn, joined_hi, NOW) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, joined_member_ok, NOW) is None
    assert loop.campaign_block(env.conn, joined_member_hi, NOW) == "unfair rules: engagement_minimum"

    # Lower L to 0.1 -> joined 0.2% campaigns are now blocked too (FR2 holds for campaigns joined before)
    db.kv_set(env.conn, "engagement_ok_pct", "0.1")
    assert loop.campaign_block(env.conn, joined_ok, NOW) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, joined_member_ok, NOW) == "unfair rules: engagement_minimum"

    # Raise L to 1.0 -> all four joined campaigns become unblocked
    db.kv_set(env.conn, "engagement_ok_pct", "1")
    assert loop.campaign_block(env.conn, joined_ok, NOW) is None
    assert loop.campaign_block(env.conn, joined_hi, NOW) is None
    assert loop.campaign_block(env.conn, joined_member_ok, NOW) is None
    assert loop.campaign_block(env.conn, joined_member_hi, NOW) is None


def test_fr9_campaign_set_verb_follows_fr4_and_fr9_limit(env):
    c_ok = _seed_campaign(
        env,
        "cr-fr9-set-ok",
        status="open",
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.2% required.",
    )
    c_hi = _seed_campaign(
        env,
        "cr-fr9-set-hi",
        status="open",
        brief_text=f"{CLEAN_BRIEF}\nMinimum engagement: 0.5% required.",
    )

    # At default L = 0.2: c_ok has empty trap -> campaign-set work must NOT store rules_ok
    r_ok = appbridge.dispatch(env.cfg, ["campaign-set", "--id", c_ok.id, "--action", "work"])
    assert r_ok["ok"] is True
    assert db.kv_get(env.conn, f"rules_ok:{c_ok.id}") is None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_ok.id), NOW) is None

    # c_hi has engagement_minimum trap -> campaign-set work stores rules_ok and lifts block; skip reblocks
    assert loop.campaign_block(env.conn, c_hi, NOW) == "unfair rules: engagement_minimum"
    r_hi_work = appbridge.dispatch(env.cfg, ["campaign-set", "--id", c_hi.id, "--action", "work"])
    assert r_hi_work["ok"] is True
    assert db.kv_get(env.conn, f"rules_ok:{c_hi.id}") is not None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_hi.id), NOW) is None

    r_hi_skip = appbridge.dispatch(env.cfg, ["campaign-set", "--id", c_hi.id, "--action", "skip"])
    assert r_hi_skip["ok"] is True
    assert db.kv_get(env.conn, f"rules_ok:{c_hi.id}") is None
    assert fairrules.block(env.conn, db.get_campaign(env.conn, c_hi.id)) == "unfair rules: engagement_minimum"
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_hi.id), NOW) is not None

    # Raising engagement_ok_pct to 1 makes c_hi trap empty -> work clears skip and does NOT store rules_ok
    db.kv_set(env.conn, "engagement_ok_pct", "1")
    r_hi_work2 = appbridge.dispatch(env.cfg, ["campaign-set", "--id", c_hi.id, "--action", "work"])
    assert r_hi_work2["ok"] is True
    assert db.kv_get(env.conn, f"rules_ok:{c_hi.id}") is None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_hi.id), NOW) is None

    # Setting engagement_ok_pct to 0 makes c_ok trapped -> work DOES store rules_ok and lifts block
    db.kv_set(env.conn, "engagement_ok_pct", "0")
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_ok.id), NOW) == "unfair rules: engagement_minimum"
    r_ok_work0 = appbridge.dispatch(env.cfg, ["campaign-set", "--id", c_ok.id, "--action", "work"])
    assert r_ok_work0["ok"] is True
    assert db.kv_get(env.conn, f"rules_ok:{c_ok.id}") is not None
    assert loop.campaign_block(env.conn, db.get_campaign(env.conn, c_ok.id), NOW) is None


# ---------------------------------------------------------------------------
# 7. FR9 Hypothesis property test (fixed seed) comparing against the rule formula
# ---------------------------------------------------------------------------

_PCT_VALS = st.sampled_from([0.05, 0.1, 0.19, 0.2, 0.21, 0.35, 0.5, 1.0, 2.5, 10.0, 50.0, 100.0])
_LIMIT_VALS = st.sampled_from([0.0, 0.05, 0.1, 0.19, 0.2, 0.21, 0.35, 0.5, 1.0, 5.0, 50.0, 100.0])
_PCT_SYM_STYLE = st.sampled_from(["dot_pct", "dot_space_pct", "comma_space_pct"])
_ALL_FMT_STYLE = st.sampled_from(["dot_pct", "dot_space_pct", "comma_space_pct", "dot_percent"])
_WRAP_STYLE = st.sampled_from(["plain", "p", "li", "strong"])


def _fmt_pct(val: float, fmt: str) -> str:
    raw = f"{val:g}"
    if fmt == "dot_pct":
        return f"{raw}%"
    if fmt == "dot_space_pct":
        return f"{raw} %"
    if fmt == "comma_space_pct":
        return f"{raw.replace('.', ',')} %"
    return f"{raw} percent"


def _wrap(text: str, wrap: str) -> str:
    if wrap == "p":
        return f"<p>{text}</p>"
    if wrap == "li":
        return f"<ul><li>{text}</li></ul>"
    if wrap == "strong":
        return f"<strong>{text}</strong>"
    return text


_MIN_ENG_TPLS = st.sampled_from([
    "Minimum engagement: {p} required for approval.",
    "{p} minimum engagement rate required.",
])

_OTHER_SINGLE_TPLS = st.sampled_from([
    "Keep at least a {p} engagement rate.",
    "Engagement rate must be above {p} of views.",
    "Videos with less than {p} engagement will be rejected.",
])

_RANGE_TPLS = st.sampled_from([
    "Minimum engagement: {p1} to {p2} depending on platform.",
    "Keep engagement between {p1} and {p2} for payout.",
    "Minimum engagement is {p1} on YouTube and {p2} on Instagram.",
])

_UNNUMBERED_TPLS = st.sampled_from([
    "Minimum engagement applies for approval.",
    "Minimum engagement rate is enforced on all clips.",
])


def _demand_strategy() -> st.SearchStrategy[tuple[str, tuple[float, ...]]]:
    single_min = st.builds(
        lambda tpl, r, fmt, wrap: (_wrap(tpl.format(p=_fmt_pct(r, fmt)), wrap), (r,)),
        _MIN_ENG_TPLS,
        _PCT_VALS,
        _ALL_FMT_STYLE,
        _WRAP_STYLE,
    )
    single_other = st.builds(
        lambda tpl, r, fmt, wrap: (_wrap(tpl.format(p=_fmt_pct(r, fmt)), wrap), (r,)),
        _OTHER_SINGLE_TPLS,
        _PCT_VALS,
        _PCT_SYM_STYLE,
        _WRAP_STYLE,
    )
    pair = st.builds(
        lambda tpl, r1, r2, fmt1, fmt2, wrap: (
            _wrap(tpl.format(p1=_fmt_pct(r1, fmt1), p2=_fmt_pct(r2, fmt2)), wrap),
            (r1, r2),
        ),
        _RANGE_TPLS,
        _PCT_VALS,
        _PCT_VALS,
        _PCT_SYM_STYLE,
        _PCT_SYM_STYLE,
        _WRAP_STYLE,
    )
    unnumbered = st.builds(
        lambda tpl, wrap: (_wrap(tpl, wrap), ()),
        _UNNUMBERED_TPLS,
        _WRAP_STYLE,
    )
    return st.one_of(single_min, single_other, pair, unnumbered)


@PROP
@given(
    limit=_LIMIT_VALS,
    demands=st.lists(_demand_strategy(), min_size=0, max_size=2),
    field_pct=st.one_of(st.none(), st.just(0.0), _PCT_VALS),
    with_low=st.booleans(),
    with_aud=st.booleans(),
    place_in_extra=st.booleans(),
)
def test_fr9_property_traps_matches_rule_formula(
    limit: float,
    demands: list[tuple[str, tuple[float, ...]]],
    field_pct: float | None,
    with_low: bool,
    with_aud: bool,
    place_in_extra: bool,
):
    """FR9 formula:
    - A demand d puts engagement_minimum in trap(c) iff
        (P(d) non-empty and max(P(d)) > L) or (P(d) empty and not (0 < r_f <= L)).
    - The field alone does so iff r_f > L.
    - low_engagement_ban and audience_demand never depend on L.
    """
    parts = [CLEAN_BRIEF]
    for sentence, _pcts in demands:
        parts.append(sentence)
    if with_low:
        parts.append("DO NOT post to accounts with low engagement.")
    if with_aud:
        parts.append("Mandatory 50% US Audience.")

    body = "\n".join(parts)
    if place_in_extra:
        c = make_campaign(brief_text=CLEAN_BRIEF, min_engagement_pct=field_pct)
        got = fairrules.traps(c, extra_text=body, limit=limit)
    else:
        c = make_campaign(brief_text=body, min_engagement_pct=field_pct)
        got = fairrules.traps(c, limit=limit)

    field_ok_positive = field_pct is not None and 0.0 < field_pct <= limit
    field_triggers = field_pct is not None and field_pct > limit
    demand_triggers = any(
        (len(pcts) > 0 and max(pcts) > limit) or (len(pcts) == 0 and not field_ok_positive)
        for _sentence, pcts in demands
    )

    expected: list[str] = []
    if field_triggers or demand_triggers:
        expected.append("engagement_minimum")
    if with_low:
        expected.append("low_engagement_ban")
    if with_aud:
        expected.append("audience_demand")

    assert got == expected, {
        "limit": limit,
        "field_pct": field_pct,
        "demands": demands,
        "with_low": with_low,
        "with_aud": with_aud,
        "place_in_extra": place_in_extra,
        "got": got,
        "expected": expected,
    }
