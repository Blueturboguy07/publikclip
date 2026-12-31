"""Independent rule tests for appeal decisions and eligibility (AP1-AP5, AP9, AP12, AP13).

Every expectation is derived directly from autoclip/docs/INVARIANTS.md without computing
expected verdicts or thresholds through product functions.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from autoclip import appeal, compliance, db
from autoclip.config import Account, Config
from autoclip.types import Campaign, ClipRecord

NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def _cfg(tmp_path: Path, extra_settings: dict | None = None) -> Config:
    cfg = Config(
        home=tmp_path / "home",
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_main",
                platform="youtube",
                handle="@ytmain",
                profile_dir=tmp_path / "home" / "profiles" / "yt_main",
                niche="gaming",
                active=True,
            ),
        ],
        settings=extra_settings or {},
    )
    cfg.ensure_dirs()
    return cfg


def _seed_prior_sent_appeal(conn: sqlite3.Connection, *, sent_at: datetime, sub_id: str = "sub_prior") -> None:
    ts = sent_at.isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (sub_id, "camp_prior", "yt_main", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_rejection_db(
    conn: sqlite3.Connection,
    *,
    submission_id: str,
    campaign_id: str = "camp_dec",
    org_verified: bool = False,
    reviewed_at: datetime | None = None,
    rejection_note: str = "Low engagement / suspected botted views",
    brief_text: str = "Clip gameplay highlights.",
    linked_doc_text: str = "",
) -> None:
    doc_url = "https://docs.google.com/document/d/rule_doc_1"
    full_brief = f"{brief_text}\nMore rules: {doc_url}" if linked_doc_text else brief_text
    camp = Campaign(
        id=campaign_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{campaign_id}",
        title="Decision Test Campaign",
        brief_text=full_brief,
        score_factors={"inputs": {"org_verified": org_verified}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    if linked_doc_text:
        db.kv_set(
            conn,
            f"rulelinks:{campaign_id}",
            json.dumps({doc_url: {"status": "ok", "text": linked_doc_text, "fetched_at": NOW.isoformat()}}),
        )
    clip_id = f"clip_{submission_id}"
    conn.execute(
        "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, campaign_id, f"{clip_id}.mp4", json.dumps({"caption": "Great play #ad", "title": "Great play"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_main",
            "youtube",
            f"idem-{submission_id}",
            f"https://www.youtube.com/shorts/Vid{submission_id[-8:]:0<8}",
            "published",
            (NOW - timedelta(days=5)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, "
        "cr_views, cr_likes, cr_comments) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            submission_id,
            post_id,
            campaign_id,
            "submitted",
            "rejected",
            rejection_note,
            (reviewed_at or (NOW - timedelta(days=2))).isoformat(),
            15000,
            120,
            12,
        ),
    )
    conn.commit()


def _base_evidence(
    *,
    category: str,
    note: str,
    platform: str = "youtube",
    views: int | None = 20000,
    likes: int | None = 180,
    comments: int | None = 15,
    studio: dict | None = None,
    page_text: str = "Post gameplay clips from the main channel.",
    doc_text: str = "",
    rules: dict | None = None,
    caption: str | None = "Clean clip #ad",
    title: str | None = "Clean clip",
    hashtags: list[str] | None = None,
    paid_label: bool = False,
    duration_s: float | None = 30.0,
    account_followers: int | None = 5000,
) -> dict:
    pub: dict = {}
    if views is not None:
        pub["views"] = views
    if likes is not None:
        pub["likes"] = likes
    if comments is not None:
        pub["comments"] = comments
    if account_followers is not None:
        pub["account_followers"] = account_followers
    clip_d: dict = {
        "paid_label": paid_label,
    }
    if caption is not None:
        clip_d["caption"] = caption
    if title is not None:
        clip_d["title"] = title
    if hashtags is not None:
        clip_d["hashtags"] = hashtags
    elif caption and "#ad" in caption.lower():
        clip_d["hashtags"] = ["#ad"]
    else:
        clip_d["hashtags"] = []
    if duration_s is not None:
        clip_d["duration_s"] = duration_s
    return {
        "submission": {
            "category": category,
            "rejection_note": note,
            "platform": platform,
            "campaign_title": "Test Campaign",
        },
        "public_metrics": pub,
        "studio_analytics": dict(studio) if studio is not None else {},
        "rules": {
            "campaign_page_text": page_text,
            "linked_doc_text": doc_text,
            **(dict(rules) if rules is not None else {}),
        },
        "clip": clip_d,
    }


def _write_good_evidence(cfg: Config, sub_id: str) -> str:
    ev_dir = cfg.appeals_dir / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev = _base_evidence(
        category="engagement",
        note="Low engagement / suspected botted views",
        studio=_good_studio(),
    )
    (ev_dir / "evidence.json").write_text(json.dumps({"evidence": ev}), encoding="utf-8")
    return str(ev_dir)


def _good_studio(*, organic: float = 82.0, ext: float = 5.0, direct: float = 3.0) -> dict:
    return {
        "views": 20000,
        "engaged_views": 11000,
        "stayed_to_watch_pct": 72.5,
        "avg_view_duration_s": 21,
        "watch_time_hours": 110.2,
        "traffic_sources": {
            "shorts_feed": organic,
            "external": ext,
            "direct_or_unknown": direct,
        },
        "organic_share_pct": organic,
        "external_plus_direct_pct": round(ext + direct, 4),
    }


# ---------------------------------------------------------------------------
# AP3 & AP13: Engagement boundaries (below, equal, above) and missing traffic sources
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("organic", "ext_direct", "has_sources", "expected_verdict", "expected_organic_proven"),
    [
        # Organic threshold: 60.0% inclusive
        (59.9, 10.0, True, "weak", False),
        (60.0, 10.0, True, "strong", True),
        (60.1, 10.0, True, "strong", True),
        # External + direct threshold: strictly < 35.0%
        (65.0, 34.9, True, "strong", True),
        (65.0, 35.0, True, "weak", False),
        (64.9, 35.1, True, "weak", False),
        # Clear botted signal (ext_direct >= 60 or organic <= 20)
        (18.0, 72.0, True, "do_not_appeal", False),
        (20.0, 45.0, True, "do_not_appeal", False),
        (35.0, 60.0, True, "do_not_appeal", False),
        # AP13: Missing traffic_sources NEVER proves organic even if summary keys were stuffed in
        (92.0, 2.0, False, "weak", False),
    ],
)
def test_engagement_organic_and_external_exact_boundaries(
    organic: float,
    ext_direct: float,
    has_sources: bool,
    expected_verdict: str,
    expected_organic_proven: bool,
) -> None:
    studio: dict = {
        "views": 25000,
        "engaged_views": 12500,
        "stayed_to_watch_pct": 70.0,
        "avg_view_duration_s": 19,
        "organic_share_pct": organic,
        "external_plus_direct_pct": ext_direct,
    }
    if has_sources:
        studio["traffic_sources"] = {
            "shorts_feed": organic,
            "external": ext_direct,
        }
    ev = _base_evidence(
        category="engagement",
        note="Rejected due to low engagement / suspected botted views",
        studio=studio,
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == expected_verdict
    assert bool(res["organic_proven"]) is expected_organic_proven


def test_engagement_missing_analytics_or_missing_engagement_signals_never_strong() -> None:
    # 1. Completely empty Studio analytics -> never strong
    ev_empty = _base_evidence(
        category="engagement",
        note="Suspected botted views",
        studio={},
    )
    res_empty = appeal.decide_verdict(ev_empty)
    assert res_empty["verdict"] != "strong"
    assert res_empty["organic_proven"] is False

    # 2. Views + engaged views present, but NO traffic_sources -> AP13 forbids strong & organic_proven
    ev_no_ts = _base_evidence(
        category="engagement",
        note="Suspected fake views",
        studio={"views": 50000, "engaged_views": 30000, "stayed_to_watch_pct": 80.0, "avg_view_duration_s": 25},
    )
    res_no_ts = appeal.decide_verdict(ev_no_ts)
    assert res_no_ts["verdict"] != "strong"
    assert res_no_ts["organic_proven"] is False

    # 3. AP3: Traffic sources >= 60% organic, < 35% external, but ZERO engagement signals
    #    (no engaged_views, no stayed_to_watch_pct, no avg_view_duration_s, likes=0, comments=0)
    ev_no_signals = _base_evidence(
        category="engagement",
        note="Low engagement and botted views",
        views=20000,
        likes=0,
        comments=0,
        studio={
            "views": 20000,
            "traffic_sources": {"shorts_feed": 85.0, "external": 5.0},
            "organic_share_pct": 85.0,
            "external_plus_direct_pct": 5.0,
        },
    )
    res_no_signals = appeal.decide_verdict(ev_no_signals)
    assert res_no_signals["verdict"] != "strong", (
        "AP3 requires genuine engagement signals in addition to organic traffic share"
    )


# ---------------------------------------------------------------------------
# AP4: Paid-promotion disclosure always checked, even when brief is silent
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("category", ["engagement", "brief_rule", "follower_req", "disclosure", "no_reason", "other"])
@pytest.mark.parametrize("has_disclosure", [False, True])
def test_disclosure_always_checked_and_missing_adds_risk(category: str, has_disclosure: bool) -> None:
    caption = "Check out this clip #ad" if has_disclosure else "Check out this clip"
    note_by_cat = {
        "engagement": "Low engagement / botted views",
        "brief_rule": "Did not follow campaign brief requirements",
        "follower_req": "Account under minimum 5,000 followers",
        "disclosure": "Missing paid promotion disclosure",
        "no_reason": "Rejected",
        "other": "Off-topic clip",
    }
    ev = _base_evidence(
        category=category,
        note=note_by_cat[category],
        page_text="Clip moments from stream.",  # brief says NOTHING about disclosure
        caption=caption,
        hashtags=["#ad"] if has_disclosure else [],
        studio=_good_studio(),
    )
    res = appeal.decide_verdict(ev)
    assert res["disclosed"] is has_disclosure
    if not has_disclosure:
        assert any("disclosure" in r.lower() for r in res["risks"]), (
            f"Missing disclosure must always record a risk (category={category})"
        )
        if category == "disclosure":
            assert res["verdict"] == "do_not_appeal"
    else:
        assert not any("disclosure" in r.lower() for r in res["risks"])
        if category == "disclosure":
            assert res["verdict"] == "strong"


@pytest.mark.parametrize(
    ("caption", "hashtags", "paid_label", "expected"),
    [
        ("Awesome play #ad", [], False, True),
        ("Awesome play #Sponsored", [], False, True),
        ("Awesome play #advertisement", [], False, True),
        ("Awesome play", ["#AD"], False, True),
        ("Awesome play", [], True, True),
        ("Awesome play #advice", [], False, False),
        ("", [], False, False),
        (None, [], False, False),
    ],
)
def test_disclosure_variants_and_missing_caption(
    caption: str | None, hashtags: list[str], paid_label: bool, expected: bool
) -> None:
    ev = _base_evidence(
        category="disclosure",
        note="Missing #ad paid promotion label",
        caption=caption,
        title="" if not caption else "Title",
        hashtags=hashtags,
        paid_label=paid_label,
    )
    res = appeal.decide_verdict(ev)
    assert res["disclosed"] is expected
    assert res["verdict"] == ("strong" if expected else "do_not_appeal")


# ---------------------------------------------------------------------------
# AP5: All five rule types - on campaign page vs only in linked doc, plus boundaries
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("on_page", "in_doc", "likes", "comments", "views", "expected_verdict"),
    [
        # 3.0% minimum engagement threshold: 2.9% < 3.0%, 3.0% == 3.0%, 3.1% > 3.0%
        (False, True, 280, 10, 10000, "rule_not_on_campaign_page"),  # 2.9% broken, doc-only
        (True, False, 280, 10, 10000, "do_not_appeal"),              # 2.9% broken, on page
        (True, True, 280, 10, 10000, "do_not_appeal"),               # 2.9% broken, on BOTH -> on page
        (True, False, 290, 10, 10000, "strong"),                     # 3.0% equal -> meets rule
        (False, True, 290, 10, 10000, "strong"),                     # 3.0% equal -> meets rule
        (True, False, 300, 10, 10000, "strong"),                     # 3.1% above -> meets rule
    ],
)
def test_ap5_engagement_minimum_rule_location_and_boundaries(
    on_page: bool,
    in_doc: bool,
    likes: int,
    comments: int,
    views: int,
    expected_verdict: str,
) -> None:
    rule_line = "Clips must reach a minimum 3% engagement rate."
    ev = _base_evidence(
        category="engagement",
        note="Rejected: engagement below 3% minimum",
        views=views,
        likes=likes,
        comments=comments,
        studio=_good_studio(),
        page_text=f"Post gameplay clips. {rule_line}" if on_page else "Post gameplay clips.",
        doc_text=rule_line if in_doc else "",
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == expected_verdict


@pytest.mark.parametrize(
    ("on_page", "in_doc", "followers", "expected_verdict"),
    [
        (False, True, 4999, "rule_not_on_campaign_page"),
        (True, False, 4999, "do_not_appeal"),
        (True, True, 4999, "do_not_appeal"),
        (True, False, 5000, "strong"),
        (True, False, 5001, "strong"),
        (True, False, None, "weak"),  # Missing follower count NEVER read as strong (AP3)
    ],
)
def test_ap5_follower_minimum_rule_location_and_boundaries(
    on_page: bool, in_doc: bool, followers: int | None, expected_verdict: str
) -> None:
    rule_line = "Minimum 5,000 followers required to post."
    ev = _base_evidence(
        category="follower_req",
        note="Account does not meet minimum 5,000 followers requirement",
        page_text=f"Post gameplay clips. {rule_line}" if on_page else "Post gameplay clips.",
        doc_text=rule_line if in_doc else "",
        account_followers=followers,
        studio=_good_studio(),
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == expected_verdict


@pytest.mark.parametrize(
    ("on_page", "in_doc", "caption", "expected_verdict"),
    [
        (False, True, "Clutch highlight #ad", "rule_not_on_campaign_page"),
        (True, False, "Clutch highlight #ad", "do_not_appeal"),
        (True, True, "Clutch highlight #ad", "do_not_on_page_no"),  # overwritten below
        (True, False, "Clutch highlight #brand @creator #ad", "strong"),
        (False, True, "Clutch highlight #brand @creator #ad", "strong"),
    ],
)
def test_ap5_required_tag_and_mention_location(
    on_page: bool, in_doc: bool, caption: str, expected_verdict: str
) -> None:
    if expected_verdict == "do_not_on_page_no":
        expected_verdict = "do_not_appeal"
    rule_line = "Every clip must include #brand and @creator in the caption."
    ev = _base_evidence(
        category="brief_rule",
        note="Missing required hashtag #brand and mention @creator",
        page_text=f"Clip stream highlights. {rule_line}" if on_page else "Clip stream highlights.",
        doc_text=rule_line if in_doc else "",
        caption=caption,
        hashtags=["#ad"] + (["#brand"] if "#brand" in caption else []),
        studio=_good_studio(),
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == expected_verdict


def test_ap3_missing_caption_never_strong_even_when_structured_required_tags_present() -> None:
    # AP3: Missing caption/title MUST NOT upgrade verdict to strong when checking required tags!
    ev = _base_evidence(
        category="brief_rule",
        note="Missing required hashtag in caption",
        page_text="Post stream clips.",
        doc_text="",
        rules={"required_tags": ["#brand"], "required_mentions": ["@creator"]},
        caption="",
        title="",
        hashtags=[],
        studio=_good_studio(),
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] != "strong", (
        "Empty caption with structured required_tags must never be judged strong (AP3)"
    )


@pytest.mark.parametrize(
    ("on_page", "in_doc", "duration_s", "expected_verdict"),
    [
        # Range: 15 to 45 seconds
        (False, True, 14.0, "rule_not_on_campaign_page"),
        (True, False, 14.0, "do_not_appeal"),
        (True, False, 15.0, "strong"),
        (True, False, 30.0, "strong"),
        (True, False, 45.0, "strong"),
        (True, False, 46.0, "do_not_appeal"),
        (False, True, 46.0, "rule_not_on_campaign_page"),
        (True, False, None, "weak"),  # Missing duration never read as strong (AP3)
    ],
)
def test_ap5_clip_duration_rule_location_and_boundaries(
    on_page: bool, in_doc: bool, duration_s: float | None, expected_verdict: str
) -> None:
    rule_line = "Clips must be between 15 and 45 seconds."
    ev = _base_evidence(
        category="brief_rule",
        note="Clip duration violates length limit",
        page_text=f"Clip highlights. {rule_line}" if on_page else "Clip highlights.",
        doc_text=rule_line if in_doc else "",
        duration_s=duration_s,
        studio=_good_studio(),
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == expected_verdict


@pytest.mark.parametrize(
    ("on_page", "in_doc", "t1_pct", "expected_verdict"),
    [
        (False, True, 59.9, "rule_not_on_campaign_page"),
        (True, False, 59.9, "do_not_appeal"),
        (True, False, 60.0, "strong"),
        (True, False, 60.1, "strong"),
        (True, False, None, "weak"),  # Missing geography data never read as strong (AP3)
    ],
)
def test_ap5_tier1_audience_share_rule_location_and_boundaries(
    on_page: bool, in_doc: bool, t1_pct: float | None, expected_verdict: str
) -> None:
    rule_line = "Minimum 60% Tier-1 audience required."
    studio = _good_studio()
    if t1_pct is not None:
        studio["t1_share_pct"] = t1_pct
    ev = _base_evidence(
        category="brief_rule",
        note="Audience does not meet Tier-1 country requirement",
        page_text=f"Clip highlights. {rule_line}" if on_page else "Clip highlights.",
        doc_text=rule_line if in_doc else "",
        studio=studio,
    )
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == expected_verdict


# ---------------------------------------------------------------------------
# Generated rejections via Hypothesis: AP3, AP4, AP5, AP13 invariants over wide matrix
# ---------------------------------------------------------------------------
@settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    category=st.sampled_from(["engagement", "brief_rule", "follower_req", "disclosure", "no_reason", "other"]),
    on_page=st.booleans(),
    in_doc=st.booleans(),
    has_traffic_sources=st.booleans(),
    organic=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    ext=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    has_disclosure=st.booleans(),
    views=st.one_of(st.none(), st.integers(min_value=100, max_value=500000)),
    likes=st.one_of(st.none(), st.integers(min_value=0, max_value=20000)),
    comments=st.one_of(st.none(), st.integers(min_value=0, max_value=2000)),
    followers=st.one_of(st.none(), st.integers(min_value=0, max_value=50000)),
    duration_s=st.one_of(st.none(), st.floats(min_value=3.0, max_value=120.0, allow_nan=False, allow_infinity=False)),
    t1_pct=st.one_of(st.none(), st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False)),
    brief_kind=st.sampled_from(["tag", "duration", "t1", "generic"]),
)
def test_generated_rejections_preserve_all_decision_invariants(
    category: str,
    on_page: bool,
    in_doc: bool,
    has_traffic_sources: bool,
    organic: float,
    ext: float,
    has_disclosure: bool,
    views: int | None,
    likes: int | None,
    comments: int | None,
    followers: int | None,
    duration_s: float | None,
    t1_pct: float | None,
    brief_kind: str,
) -> None:
    ext_capped = min(ext, max(0.0, 100.0 - organic))
    studio: dict = {}
    if has_traffic_sources:
        studio = {
            "views": views if views is not None else 10000,
            "engaged_views": 5000,
            "stayed_to_watch_pct": 68.0,
            "avg_view_duration_s": 18,
            "traffic_sources": {"shorts_feed": organic, "external": ext_capped},
            "organic_share_pct": organic,
            "external_plus_direct_pct": ext_capped,
        }
    if t1_pct is not None:
        studio["t1_share_pct"] = t1_pct

    rule_line = ""
    note = "Rejected"
    if category == "engagement":
        rule_line = "Minimum 3% engagement required."
        note = "Low engagement / suspected botted views"
    elif category == "follower_req":
        rule_line = "Minimum 5,000 followers required."
        note = "Account under minimum 5,000 followers"
    elif category == "disclosure":
        note = "Missing paid promotion disclosure (#ad)"
    elif category == "brief_rule":
        if brief_kind == "tag":
            rule_line = "Must include #brand in caption."
            note = "Missing required hashtag #brand"
        elif brief_kind == "duration":
            rule_line = "Clips must be between 15 and 45 seconds."
            note = "Clip duration outside required length"
        elif brief_kind == "t1":
            rule_line = "Minimum 60% Tier-1 audience required."
            note = "Tier-1 country share below requirement"
        else:
            rule_line = "Follow brand guidelines."
            note = "Violated campaign brief"
    elif category == "other":
        note = "Duplicate clip"

    page_text = f"Main campaign rules. {rule_line}" if (on_page and rule_line) else "Main campaign rules."
    doc_text = rule_line if (in_doc and rule_line) else ""

    ev = _base_evidence(
        category=category,
        note=note,
        views=views,
        likes=likes,
        comments=comments,
        studio=studio,
        page_text=page_text,
        doc_text=doc_text,
        caption="Highlight clip #ad" if has_disclosure else "Highlight clip",
        hashtags=["#ad"] if has_disclosure else [],
        duration_s=duration_s,
        account_followers=followers,
    )
    res = appeal.decide_verdict(ev)

    # Verdict must always be one of the 4 defined values
    assert res["verdict"] in ("strong", "weak", "do_not_appeal", "rule_not_on_campaign_page")

    # AP4: Missing disclosure always recorded in risks; disclosure rejection without disclosure -> do_not_appeal
    if not has_disclosure:
        assert any("disclosure" in r.lower() for r in res["risks"])
        if category == "disclosure":
            assert res["verdict"] == "do_not_appeal"

    # AP13: organic_proven is impossible without real traffic_sources
    if not has_traffic_sources:
        assert res["organic_proven"] is False
        if category == "engagement" and not (in_doc and not on_page) and not on_page:
            assert res["verdict"] != "strong"

    # AP3: On engagement with traffic sources, organic_proven matches exact threshold (organic >= 60 and ext < 35)
    if has_traffic_sources:
        expected_org = (organic >= 60.0) and (ext_capped < 35.0)
        assert bool(res["organic_proven"]) is expected_org

    # AP5: rule_not_on_campaign_page can NEVER happen when the rule IS on the campaign page
    if on_page and rule_line:
        assert res["verdict"] != "rule_not_on_campaign_page"

    # AP3: Missing key measured field for rule being checked must NEVER produce strong
    if category == "follower_req" and followers is None:
        assert res["verdict"] != "strong"
    if category == "brief_rule" and brief_kind == "duration" and duration_s is None:
        assert res["verdict"] != "strong"
    if category == "brief_rule" and brief_kind == "t1" and t1_pct is None:
        assert res["verdict"] != "strong"
    if category in ("no_reason", "other"):
        assert res["verdict"] != "strong"


# ---------------------------------------------------------------------------
# AP1, AP2, AP9, AP13: DB uniqueness, 30-day deadline, verified org, auto-send gate
# ---------------------------------------------------------------------------
def test_ap1_unique_submission_id_and_exact_30_day_deadline_boundaries(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, extra_settings={"appeals": {"mode": "auto"}})
    conn = db.connect(cfg)
    try:
        _seed_prior_sent_appeal(conn, sent_at=NOW - timedelta(days=3))

        # 1. Exact uniqueness on appeals.submission_id
        _seed_rejection_db(conn, submission_id="sub_u1", reviewed_at=NOW - timedelta(days=2))
        assert len(appeal.discover_rejections(conn, cfg, now=NOW)) == 1
        assert len(appeal.discover_rejections(conn, cfg, now=NOW)) == 0
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO appeals(submission_id, state, created_at, updated_at) VALUES (?,?,?,?)",
                ("sub_u1", "pending_evidence", NOW.isoformat(), NOW.isoformat()),
            )

        # 2. Deadline boundary: 29d 23h 59m (inside) vs exact 30d (inside) vs 30d + 1s (expired)
        _seed_rejection_db(
            conn,
            submission_id="sub_in29",
            campaign_id="camp_in29",
            reviewed_at=NOW - timedelta(days=29, hours=23, minutes=59),
        )
        _seed_rejection_db(
            conn,
            submission_id="sub_eq30",
            campaign_id="camp_eq30",
            reviewed_at=NOW - timedelta(days=30),
        )
        _seed_rejection_db(
            conn,
            submission_id="sub_ov30",
            campaign_id="camp_ov30",
            reviewed_at=NOW - timedelta(days=30, seconds=1),
        )
        appeal.discover_rejections(conn, cfg, now=NOW)

        r_in29 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_in29'").fetchone())
        r_eq30 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_eq30'").fetchone())
        r_ov30 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_ov30'").fetchone())

        assert r_in29["state"] == "pending_evidence"
        assert r_eq30["state"] == "pending_evidence"
        assert r_ov30["deadline_at"] is not None

        for row in (r_in29, r_eq30):
            row["verdict"] = "strong"
            row["organic_proven"] = 1
            row["evidence_dir"] = _write_good_evidence(cfg, row["submission_id"])
            row["draft"] = "Measured Studio analytics show organic views."
            ok, _why = appeal.can_auto_send(conn, cfg, row, now=NOW)
            assert ok is True

        r_ov30["verdict"] = "strong"
        r_ov30["organic_proven"] = 1
        r_ov30["evidence_dir"] = _write_good_evidence(cfg, r_ov30["submission_id"])
        r_ov30["draft"] = "Measured Studio analytics show organic views."
        ok_ov, why_ov = appeal.can_auto_send(conn, cfg, r_ov30, now=NOW)
        assert ok_ov is False
        assert "deadline" in why_ov.lower() or "expired" in why_ov.lower()
        send_ov = appeal.send_appeal(conn, cfg, "sub_ov30", now=NOW)
        assert send_ov["ok"] is False
        assert "deadline" in send_ov["error"].lower()
        assert conn.execute("SELECT state FROM appeals WHERE submission_id='sub_ov30'").fetchone()["state"] == "expired"
    finally:
        conn.close()


def test_ap2_verified_org_and_ap9_verdict_auto_send_gate(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, extra_settings={"appeals": {"mode": "auto"}})
    conn = db.connect(cfg)
    try:
        _seed_prior_sent_appeal(conn, sent_at=NOW - timedelta(days=3))

        # AP2: Verified org sets org_verified=1 on discover and blocks auto-send
        _seed_rejection_db(conn, submission_id="sub_ver", campaign_id="camp_ver", org_verified=True)
        _seed_rejection_db(conn, submission_id="sub_unv", campaign_id="camp_unv", org_verified=False)
        appeal.discover_rejections(conn, cfg, now=NOW)

        r_ver = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_ver'").fetchone())
        r_unv = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_unv'").fetchone())
        assert r_ver["org_verified"] == 1
        assert r_unv["org_verified"] == 0

        r_ver["verdict"] = "strong"
        r_ver["organic_proven"] = 1
        r_ver["evidence_dir"] = _write_good_evidence(cfg, r_ver["submission_id"])
        r_ver["draft"] = "Measured Studio analytics show organic views."
        ok_v, reason_v = appeal.can_auto_send(conn, cfg, r_ver, now=NOW)
        assert ok_v is False
        assert "verified" in reason_v.lower()

        ev_unv_good = _write_good_evidence(cfg, r_unv["submission_id"])
        ev_unv_empty_dir = cfg.appeals_dir / f"{r_unv['submission_id']}_no_studio"
        ev_unv_empty_dir.mkdir(parents=True, exist_ok=True)
        (ev_unv_empty_dir / "evidence.json").write_text(
            json.dumps(
                {
                    "evidence": _base_evidence(
                        category="engagement",
                        note="Low engagement / suspected botted views",
                        studio={},
                    )
                }
            ),
            encoding="utf-8",
        )
        # AP9 & AP13: verdict gate matrix on unverified org
        cases = [
            ("strong", 1, True),
            ("rule_not_on_campaign_page", 1, True),
            ("rule_not_on_campaign_page", 0, False),
            ("weak", 1, False),
            ("weak", 0, False),
            ("do_not_appeal", 1, False),
            ("do_not_appeal", 0, False),
        ]
        for verdict, org_proven, expected in cases:
            candidate = dict(r_unv)
            candidate["verdict"] = verdict
            candidate["organic_proven"] = org_proven
            candidate["evidence_dir"] = ev_unv_good if org_proven else str(ev_unv_empty_dir)
            candidate["draft"] = "Measured Studio analytics show organic views."
            ok, _why = appeal.can_auto_send(conn, cfg, candidate, now=NOW)
            assert ok is expected, f"verdict={verdict}, organic_proven={org_proven} expected {expected}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AP12: Minimum engagement cutoff exact boundaries and missing metrics handling
# ---------------------------------------------------------------------------
def _seed_tracked_post(
    conn: sqlite3.Connection,
    *,
    idx: int,
    views: int,
    likes: int | None,
    comments: int | None,
    via_cr: bool = False,
) -> None:
    cid = f"camp_ap12_{idx}"
    if db.get_campaign(conn, cid) is None:
        db.upsert_campaign(
            conn,
            Campaign(
                id=cid,
                source="contentrewards",
                title=cid,
                url=f"https://contentrewards.com/c/{cid}",
                status="joined",
                platforms=["youtube"],
            ),
        )
    clip_id = f"clip_ap12_{idx}"
    db.save_clip(
        conn,
        ClipRecord(
            id=clip_id,
            campaign_id=cid,
            source_sha256="sha",
            path=f"{clip_id}.mp4",
            duration_s=20.0,
        ),
        status="posted",
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, status, post_url, posted_at) "
        "VALUES (?, 'yt_main', 'youtube', 'published', ?, '2026-12-01T12:00:00Z')",
        (clip_id, f"https://www.youtube.com/shorts/Ap12Vid{idx:04d}"),
    )
    pid = int(cur.lastrowid)
    if via_cr:
        conn.execute(
            "INSERT INTO submissions(id, post_id, campaign_id, status, cr_views, cr_likes, cr_comments) "
            "VALUES (?, ?, ?, 'pending', ?, ?, ?)",
            (f"sub_ap12_{idx}", pid, cid, views, likes, comments),
        )
    else:
        conn.execute(
            "INSERT INTO metrics(post_id, ts, views, likes, comments) VALUES (?, '2026-12-02T12:00:00Z', ?, ?, ?)",
            (pid, views, likes, comments),
        )
    conn.commit()


@pytest.mark.parametrize(
    ("clip_specs", "min_pct", "expect_blocked"),
    [
        # 4 clips, 5000 views, 1.0% < 3.0% -> NOT blocked (< 5 clips)
        ([(1250, 12, 0)] * 4, 3.0, False),
        # 5 clips, 4999 views, 1.0% < 3.0% -> NOT blocked (< 5000 views)
        ([(1000, 10, 0)] * 4 + [(999, 10, 0)], 3.0, False),
        # 5 clips, 5000 views, 2.98% < 3.0% -> BLOCKED
        ([(1000, 29, 0)] + [(1000, 30, 0)] * 4, 3.0, True),
        # 5 clips, 5000 views, exact 3.00% == 3.0% -> NOT blocked (strict <)
        ([(1000, 30, 0)] * 5, 3.0, False),
        # 5 clips, 5000 views, 3.02% > 3.0% -> NOT blocked
        ([(1000, 31, 0)] + [(1000, 30, 0)] * 4, 3.0, False),
        # 4 measured clips + 4 NULL-likes/NULL-comments clips (total 8 rows, 20000 views) -> NOT blocked!
        ([(1500, 10, 0)] * 4 + [(3500, None, None)] * 4, 3.0, False),
        # 5 measured clips with explicit 0 likes & 0 comments -> measured 0.0% < 2.0% -> BLOCKED
        ([(1000, 0, 0)] * 5, 2.0, True),
        # 5 measured clips with comments only (likes None, comments 10 -> 1.0% < 3.0%) -> BLOCKED
        ([(1000, None, 10)] * 5, 3.0, True),
    ],
)
def test_ap12_min_engagement_exact_boundaries_and_null_exclusion(
    tmp_path: Path,
    clip_specs: list[tuple[int, int | None, int | None]],
    min_pct: float,
    expect_blocked: bool,
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    try:
        for i, (v, lk, cm) in enumerate(clip_specs):
            _seed_tracked_post(conn, idx=i, views=v, likes=lk, comments=cm, via_cr=(i % 2 == 1))
        camp = Campaign(
            id="camp_target",
            source="contentrewards",
            title="Target",
            url="https://contentrewards.com/c/camp_target",
            status="joined",
            platforms=["youtube"],
            brief_text=f"Minimum {min_pct}% engagement rate required.",
            min_engagement_pct=min_pct,
        )
        violations = compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn)
        blocked = any(v.startswith("min_engagement_unmet:") for v in violations)
        assert blocked is expect_blocked, f"specs={clip_specs}, min_pct={min_pct}, violations={violations}"
    finally:
        conn.close()
