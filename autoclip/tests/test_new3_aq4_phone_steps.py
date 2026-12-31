"""Specification-derived tests for AQ4 waiting cards on campaigns needing a person's phone steps.

Sources: autoclip/docs/INVARIANTS.md (AQ4 Waiting stock, CB2/TS5 person steps).
Fixed Hypothesis seed: 20261228.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import approval_policy, approvals, clipsterbrief, config, db, loop, rulelinks
from autoclip.scout import clipster
from autoclip.types import Campaign, ClipRecord

SEED = 20261228
BASE_UTC = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)


def _utc(offset_s: int = 0) -> datetime:
    return BASE_UTC + timedelta(seconds=offset_s)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _setup_home(root: Path, *, accounts: list[dict] | None = None) -> tuple[config.Config, Path]:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    accts = accounts or [
        {"id": "tt1", "platform": "tiktok", "handle": "tt_creator", "niche": "gaming", "active": True, "posting": True},
        {"id": "yt1", "platform": "youtube", "handle": "yt_creator", "niche": "gaming", "active": True, "posting": True},
    ]
    lines = ["accounts:"]
    for a in accts:
        lines.append(f"  - id: {a['id']}")
        lines.append(f"    platform: {a['platform']}")
        lines.append(f"    handle: \"{a['handle']}\"")
        lines.append(f"    niche: \"{a.get('niche', 'general')}\"")
        lines.append(f"    active: {'true' if a.get('active', True) else 'false'}")
        lines.append(f"    posting: {'true' if a.get('posting', True) else 'false'}")
    (home / "accounts.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.close()
    return cfg, home


def _set_marketplace_mode(conn, source: str, mode: str) -> None:
    key = approval_policy.source_key(source)
    db.kv_set(conn, f"approval_mode:{key}", mode)
    conn.commit()


def _make_clipster_campaign(
    conn,
    cid: str,
    *,
    allowed_platforms: list[str] | None = None,
    require_sound_usage: bool = False,
    first_comment: bool = False,
    other_blocker: bool = False,
    ends_at: str | None = None,
) -> Campaign:
    plats = allowed_platforms or ["TIKTOK"]
    guidelines: list[dict[str, str]] = []
    if first_comment:
        guidelines.append({"content": "Comment 'LINK' and like your own comment after posting."})
    if other_blocker:
        guidelines.append({"content": "You must put our logo watermark in the top corner of every clip."})
    sounds = (
        [{"platform": plats[0], "title": "Official Track", "url": "https://www.tiktok.com/music/Official-Track-12345"}]
        if require_sound_usage
        else []
    )
    raw = {
        "id": cid,
        "title": f"Campaign {cid}",
        "category": "ENTERTAINMENT",
        "reward_per_1k_views": 2.5,
        "budget_total": 10000.0,
        "budget_spent": 100.0,
        "max_earnings_per_submission": 100.0,
        "minimum_views_for_earnings": 1000,
        "minimum_submission_views": 1000,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": 0,
        "allowed_platforms": plats,
        "require_sound_usage": require_sound_usage,
        "sounds": sounds,
        "description": "Clip the best highlights cleanly.",
        "guidelines": guidelines,
        "asset_links": [],
        "caption_requirements": {"hashtags": [], "mentions": []},
        "post_examples": [],
        "geo_rules": {},
        "ends_at": ends_at or "2027-02-01T00:00:00+00:00",
    }
    camp = clipster.campaign_from_api(raw, _iso(BASE_UTC))
    db.save_campaign(conn, camp, status="picked")
    db.kv_set(
        conn,
        rulelinks._key(camp.id),
        json.dumps(
            {
                clipsterbrief.GENERAL_RULES: {
                    "status": "ok",
                    "strict": True,
                    "text": "General campaign rules.",
                    "fetched_at": _iso(BASE_UTC),
                }
            }
        ),
    )
    conn.commit()
    return camp


def _make_cr_campaign(
    conn,
    cid: str,
    *,
    platforms: list[str] | None = None,
    must_use_provided_sound: bool = False,
    brief_text: str = "Clip the best highlights cleanly.",
    requires_watermark: bool = False,
    ends_at: str | None = None,
) -> Campaign:
    plats = platforms or ["tiktok"]
    camp = Campaign(
        id=cid,
        source="contentrewards",
        url=f"https://example.invalid/c/{cid}",
        title=f"Campaign {cid}",
        kind="clipping",
        platforms=plats,
        cpm_by_platform={p: 2.5 for p in plats},
        min_views=1000,
        max_payout_per_clip=100.0,
        brief_text=brief_text,
        must_use_provided_sound=must_use_provided_sound,
        requires_watermark=requires_watermark,
        ends_at=ends_at,
    )
    db.save_campaign(conn, camp, status="picked")
    conn.commit()
    return camp


def _seed_ready_clip(
    conn,
    home: Path,
    camp: Campaign,
    *,
    clip_id: str,
    platform: str = "tiktok",
    created_at: datetime | None = None,
) -> tuple[ClipRecord, Path]:
    vdir = home / "clips"
    vdir.mkdir(parents=True, exist_ok=True)
    vpath = vdir / f"{clip_id}.mp4"
    vpath.write_bytes(b"\x00\x00\x00\x18ftypmp42" + clip_id.encode("utf-8") + b"\x00" * 4096)
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256=f"sha_{clip_id}",
        path=str(vpath),
        duration_s=24.0,
        score=0.92,
        best_platform=platform,
        originality=["context_card"],
        caption_text="Clean highlight clip #ad",
        hashtags=["#ad"],
        caption_preset="clean",
        card_style="none",
        phash=f"{abs(hash(clip_id)):016x}"[:16],
        title=f"Clip {clip_id}",
    )
    db.save_clip(conn, rec, status="ready")
    if created_at is not None:
        conn.execute("UPDATE clips SET created_at = ? WHERE id = ?", (_iso(created_at), clip_id))
    conn.commit()
    if clipsterbrief.applies(camp):
        ev = {
            "clipster_brief_revision": clipsterbrief.revision(camp, loop._extra_rules(conn, camp)),
            "clip_sha256": approvals.file_sha256(vpath),
        }
        vpath.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    return rec, vpath


# ---------------------------------------------------------------------------
# 1. Automatic & Ask-first modes: required sound & required first comment
# ---------------------------------------------------------------------------


def test_AQ4_automatic_mode_sound_and_first_comment_get_manual_cards_and_never_auto_post(tmp_path):
    """AQ4: Even when marketplace mode is automatic, a ready clip whose campaign needs a person's
    phone steps (required sound or required first comment) gets a manual waiting card with steps,
    is never auto-posted (approvals.allowed is False), and is excluded from loop._ready_clip_count."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)
    assert approval_policy.mode(conn, "clipster") == approval_policy.AUTO

    c_sound = _make_clipster_campaign(conn, "cs-sound", allowed_platforms=["TIKTOK"], require_sound_usage=True)
    c_comment = _make_clipster_campaign(conn, "cs-cmt", allowed_platforms=["TIKTOK"], first_comment=True)

    rec_s, _ = _seed_ready_clip(conn, home, c_sound, clip_id="clip_sound", platform="tiktok", created_at=_utc(-60))
    rec_c, _ = _seed_ready_clip(conn, home, c_comment, clip_id="clip_cmt", platform="tiktok", created_at=_utc(-30))

    now = _utc(0)
    acct_tt = cfg.account("tt1")
    assert acct_tt is not None

    # Loop must never auto-post phone-step clips
    assert approvals.allowed(conn, rec_s, c_sound, acct_tt, now) is False
    assert approvals.allowed(conn, rec_c, c_comment, acct_tt, now) is False

    approvals.prepare(conn, cfg, now)
    cards = approvals.listing(conn, cfg, now)["clips"]
    by_id = {c["id"]: c for c in cards}

    assert set(by_id.keys()) == {"clip_sound", "clip_cmt"}
    for cid in ("clip_sound", "clip_cmt"):
        card = by_id[cid]
        assert card["state"] == "waiting"
        assert card["manual"] is True
        assert card["platform"] == "tiktok"
        assert card["account"] == "tt_creator"
        assert card["needs_you"] and card["needs_you"].startswith("needs you: ")
        assert isinstance(card["manual_steps"], list) and len(card["manual_steps"]) >= 1

    # Still never auto-posted after prepare
    assert approvals.allowed(conn, rec_s, c_sound, acct_tt, now) is False
    assert approvals.allowed(conn, rec_c, c_comment, acct_tt, now) is False

    # Waiting cards must NOT count as ready stock for automatic posting
    assert loop._ready_clip_count(conn, now) == 0
    conn.close()


def test_AQ4_ask_first_mode_phone_steps_creates_manual_waiting_card(tmp_path):
    """AQ4: In ask-first mode, a ready clip with phone steps gets a waiting card marked manual
    with steps, is never auto-posted, and does not count as ready stock."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", approval_policy.ASK)
    assert approval_policy.mode(conn, "clipster") == approval_policy.ASK

    c_sound = _make_clipster_campaign(conn, "cs-ask-sound", allowed_platforms=["TIKTOK"], require_sound_usage=True)
    rec, _ = _seed_ready_clip(conn, home, c_sound, clip_id="clip_ask_s", platform="tiktok", created_at=_utc(-60))

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    cards = approvals.listing(conn, cfg, now)["clips"]
    assert len(cards) == 1
    card = cards[0]
    assert card["id"] == "clip_ask_s"
    assert card["state"] == "waiting"
    assert card["manual"] is True
    assert card["needs_you"] and card["needs_you"].startswith("needs you: ")
    assert len(card["manual_steps"]) >= 1

    acct_tt = cfg.account("tt1")
    assert approvals.allowed(conn, rec, c_sound, acct_tt, now) is False
    assert loop._ready_clip_count(conn, now) == 0
    conn.close()


# ---------------------------------------------------------------------------
# 2. Per-platform scoping (steps apply only to one platform's account)
# ---------------------------------------------------------------------------


def test_AQ4_per_platform_steps_only_create_card_for_affected_platform_account(tmp_path, monkeypatch):
    """AQ4: When a campaign's phone steps apply only to one platform (TikTok) and marketplace mode
    is automatic, ONLY that platform's account receives a manual waiting card; the other platform's
    account gets no card and keeps its clip in automatic ready stock."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)

    camp = _make_clipster_campaign(
        conn, "cs-plat-one", allowed_platforms=["TIKTOK", "YOUTUBE"], require_sound_usage=True
    )
    rec_tt, _ = _seed_ready_clip(conn, home, camp, clip_id="clip_tt_step", platform="tiktok", created_at=_utc(-60))
    rec_yt, _ = _seed_ready_clip(conn, home, camp, clip_id="clip_yt_auto", platform="youtube", created_at=_utc(-60))

    from autoclip import requirements

    orig_actions = requirements.needs_you_actions

    def fake_actions(c, extra_text="", *, platform=""):
        if c.id == camp.id:
            return ["attach the official sound"] if platform == "tiktok" else []
        return orig_actions(c, extra_text, platform=platform)

    monkeypatch.setattr(requirements, "needs_you_actions", fake_actions)

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    cards = approvals.listing(conn, cfg, now)["clips"]

    assert [c["id"] for c in cards] == ["clip_tt_step"]
    assert cards[0]["platform"] == "tiktok"
    assert cards[0]["account"] == "tt_creator"
    assert cards[0]["manual"] is True
    assert "TikTok" in (cards[0]["needs_you"] or "")
    assert len(cards[0]["manual_steps"]) >= 1

    acct_tt = cfg.account("tt1")
    acct_yt = cfg.account("yt1")
    assert approvals.allowed(conn, rec_tt, camp, acct_tt, now) is False
    assert approvals.allowed(conn, rec_yt, camp, acct_yt, now) is True
    # Only the un-carded YouTube clip counts as automatic ready stock (not the waiting TikTok card)
    assert loop._ready_clip_count(conn, now) == 1
    conn.close()


# ---------------------------------------------------------------------------
# 3. Required sound alone does NOT block card, while another broken rule DOES
# ---------------------------------------------------------------------------


def test_AQ4_required_sound_alone_allows_card_while_other_broken_rule_blocks_it(tmp_path):
    """AQ4: A campaign whose only special demand is a required sound creates a waiting card;
    adding another broken campaign rule (e.g. logo watermark) blocks card creation."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)

    c_sound_only = _make_clipster_campaign(conn, "cs-sound-ok", allowed_platforms=["TIKTOK"], require_sound_usage=True)
    c_sound_plus_wm = _make_clipster_campaign(
        conn, "cs-sound-wm", allowed_platforms=["TIKTOK"], require_sound_usage=True, other_blocker=True
    )

    _seed_ready_clip(conn, home, c_sound_only, clip_id="clip_ok_sound", platform="tiktok", created_at=_utc(-60))
    _seed_ready_clip(conn, home, c_sound_plus_wm, clip_id="clip_bad_rule", platform="tiktok", created_at=_utc(-60))

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    cards = approvals.listing(conn, cfg, now)["clips"]
    assert [c["id"] for c in cards] == ["clip_ok_sound"]
    assert cards[0]["manual"] is True
    conn.close()


# ---------------------------------------------------------------------------
# 4. Five-card limit, no duplicate card on next tick, ordinary auto gets no card
# ---------------------------------------------------------------------------


def test_AQ4_five_card_limit_no_second_card_on_next_tick_and_ordinary_auto_gets_no_card(tmp_path):
    """AQ4: At most 5 live waiting cards per account; a subsequent prepare tick creates no second
    card for existing clips; ordinary automatic campaigns create 0 cards and count as ready stock."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)
    _set_marketplace_mode(conn, "contentrewards", approval_policy.AUTO)

    c_steps = _make_clipster_campaign(conn, "cs-lim", allowed_platforms=["TIKTOK"], require_sound_usage=True)
    c_plain = _make_cr_campaign(conn, "cr-plain", platforms=["youtube"], must_use_provided_sound=False)

    for i in range(7):
        _seed_ready_clip(conn, home, c_steps, clip_id=f"cs_{i}", platform="tiktok", created_at=_utc(-700 + i * 10))
    _seed_ready_clip(conn, home, c_plain, clip_id="plain_yt_1", platform="youtube", created_at=_utc(-500))

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    cards_t1 = approvals.listing(conn, cfg, now)["clips"]
    tt_cards_t1 = [c for c in cards_t1 if c["platform"] == "tiktok"]
    yt_cards_t1 = [c for c in cards_t1 if c["platform"] == "youtube"]

    assert len(tt_cards_t1) == approvals.LIMIT == 5
    assert yt_cards_t1 == []

    # Next tick 5 minutes later: NO second card for any existing clip, still exactly 5 live cards
    approvals.prepare(conn, cfg, _utc(300))
    cards_t2 = approvals.listing(conn, cfg, _utc(300))["clips"]
    tt_ids_t2 = [c["id"] for c in cards_t2 if c["platform"] == "tiktok"]
    assert len(tt_ids_t2) == 5
    assert len(set(tt_ids_t2)) == 5
    assert set(tt_ids_t2) == {c["id"] for c in tt_cards_t1}

    # DB review table has at most 1 row per clip_id
    dup_rows = conn.execute("SELECT clip_id, COUNT(*) AS n FROM clip_reviews GROUP BY clip_id HAVING n > 1").fetchall()
    assert dup_rows == []

    # 8 total ready clips seeded; 5 are waiting cards and MUST be excluded from _ready_clip_count (<= 3)
    ready_stock = loop._ready_clip_count(conn, _utc(300))
    assert ready_stock <= 3
    assert ready_stock >= 1  # plain_yt_1 is still ready automatic stock
    conn.close()


# ---------------------------------------------------------------------------
# 5. Expiry, skip, slot retention during undo window, and undo
# ---------------------------------------------------------------------------


def test_AQ4_expiry_skip_and_undo_lifecycle_for_phone_steps_card(tmp_path):
    """AQ4: Expiry honors min(created + 48h, campaign.ends_at); skipping holds the slot during the
    10-minute undo window; undo within 10m restores the waiting card; after 10m undo raises and
    the slot opens; after expiry the card drops out of live waiting stock."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)

    c_short = _make_clipster_campaign(
        conn,
        "cs-short",
        allowed_platforms=["TIKTOK"],
        require_sound_usage=True,
        ends_at=_iso(_utc(12 * 3600)),  # 12h < 48h -> caps expiry at ends_at
    )

    for i in range(6):
        _seed_ready_clip(conn, home, c_short, clip_id=f"life_{i}", platform="tiktok", created_at=_utc(0))

    now = _utc(60)
    approvals.prepare(conn, cfg, now)
    cards = approvals.listing(conn, cfg, now)["clips"]
    assert len(cards) == 5

    # Expiry capped at campaign.ends_at (12h) rather than 48h
    first_id = cards[0]["id"]
    rev = approvals.review(conn, first_id)
    assert rev["expires_at"][:19] == _iso(_utc(12 * 3600))[:19]

    # Skip first card -> holds its slot during the 10-minute undo window (6th clip does NOT enter yet)
    approvals.skip_or_undo(conn, cfg, _utc(120), first_id, undo=False)
    assert approvals.review(conn, first_id)["state"] == "skipped"
    approvals.prepare(conn, cfg, _utc(180))
    live_during_undo = [c for c in approvals.listing(conn, cfg, _utc(180))["clips"] if c["state"] == "waiting"]
    assert len(live_during_undo) == 4

    # Undo within 10 minutes restores the waiting card
    approvals.skip_or_undo(conn, cfg, _utc(300), first_id, undo=True)
    assert approvals.review(conn, first_id)["state"] == "waiting"

    # Skip again and advance past 10-minute undo window -> undo fails, and 6th clip fills the freed slot
    approvals.skip_or_undo(conn, cfg, _utc(360), first_id, undo=False)
    after_undo = _utc(360 + 11 * 60)
    with pytest.raises(ValueError):
        approvals.skip_or_undo(conn, cfg, after_undo, first_id, undo=True)
    approvals.prepare(conn, cfg, after_undo)
    waiting_after = [c for c in approvals.listing(conn, cfg, after_undo)["clips"] if c["state"] == "waiting"]
    assert len(waiting_after) == 5
    assert first_id not in {c["id"] for c in waiting_after}

    # Advance past campaign.ends_at (12h + 1m) -> all remaining waiting cards expire
    past_end = _utc(12 * 3600 + 60)
    approvals.prepare(conn, cfg, past_end)
    live_after_expiry = [c for c in approvals.listing(conn, cfg, past_end)["clips"] if c["state"] in ("waiting", "approved")]
    assert live_after_expiry == []
    conn.close()


# ---------------------------------------------------------------------------
# 6. Refusal outside Clipster vs complete Clipster brief (required sound / comment)
# ---------------------------------------------------------------------------


def test_AQ4_non_clipster_required_sound_refused_while_complete_clipster_brief_creates_card(tmp_path):
    """AQ4: Outside Clipster, a required sound is refused by loop.campaign_block with a readable
    reason and gets no review card (even in ask-first mode). The same requirement on a complete
    Clipster brief is not blocked and creates a manual waiting card with the person step."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "contentrewards", approval_policy.AUTO)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)

    c_cr_sound = _make_cr_campaign(
        conn,
        "cr-sound-only",
        platforms=["tiktok"],
        must_use_provided_sound=True,
        brief_text="Use the official TikTok sound: https://www.tiktok.com/music/Track-12345",
    )
    block = loop.campaign_block(conn, c_cr_sound)
    assert isinstance(block, str) and block.strip() != ""
    assert "required_sound" in block

    _seed_ready_clip(conn, home, c_cr_sound, clip_id="cl_cr_sound", platform="tiktok", created_at=_utc(-60))

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    assert [c["id"] for c in approvals.listing(conn, cfg, now)["clips"]] == []

    # Even in ask-first mode, a campaign refused by campaign_block gets no review card
    _set_marketplace_mode(conn, "contentrewards", approval_policy.ASK)
    approvals.prepare(conn, cfg, _utc(30))
    assert [c["id"] for c in approvals.listing(conn, cfg, _utc(30))["clips"]] == []

    # Same requirement on a complete Clipster brief creates the manual card with the person step
    c_cs_sound = _make_clipster_campaign(
        conn, "cs-sound-complete", allowed_platforms=["TIKTOK"], require_sound_usage=True
    )
    assert loop.campaign_block(conn, c_cs_sound) is None
    _seed_ready_clip(conn, home, c_cs_sound, clip_id="cl_cs_sound", platform="tiktok", created_at=_utc(-20))

    approvals.prepare(conn, cfg, _utc(60))
    cards = approvals.listing(conn, cfg, _utc(60))["clips"]
    conn.close()

    assert [c["id"] for c in cards] == ["cl_cs_sound"]
    assert cards[0]["state"] == "waiting"
    assert cards[0]["manual"] is True
    assert cards[0]["needs_you"] and cards[0]["needs_you"].startswith("needs you: ")
    assert "sound" in cards[0]["needs_you"].lower()
    assert isinstance(cards[0]["manual_steps"], list) and len(cards[0]["manual_steps"]) >= 1


def test_AQ4_non_clipster_required_first_comment_refused_while_complete_clipster_brief_creates_card(tmp_path):
    """AQ4: Outside Clipster, a required first comment read from the brief is refused by
    loop.campaign_block with a readable reason and gets no review card (even in ask-first mode).
    The same requirement on a complete Clipster brief creates a manual waiting card with the
    person step."""
    cfg, home = _setup_home(tmp_path)
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "contentrewards", approval_policy.AUTO)
    _set_marketplace_mode(conn, "clipster", approval_policy.AUTO)

    c_cr_cmt = _make_cr_campaign(
        conn,
        "cr-cmt-only",
        platforms=["tiktok"],
        must_use_provided_sound=False,
        brief_text="Must post a pinned comment with the promo link as your first comment.",
    )
    block = loop.campaign_block(conn, c_cr_cmt)
    assert isinstance(block, str) and block.strip() != ""
    assert "pinned_comment" in block

    _seed_ready_clip(conn, home, c_cr_cmt, clip_id="cl_cr_cmt", platform="tiktok", created_at=_utc(-60))

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    assert [c["id"] for c in approvals.listing(conn, cfg, now)["clips"]] == []

    # Even in ask-first mode, a campaign refused by campaign_block gets no review card
    _set_marketplace_mode(conn, "contentrewards", approval_policy.ASK)
    approvals.prepare(conn, cfg, _utc(30))
    assert [c["id"] for c in approvals.listing(conn, cfg, _utc(30))["clips"]] == []

    # Same requirement on a complete Clipster brief creates the manual card with the person step
    c_cs_cmt = _make_clipster_campaign(
        conn, "cs-cmt-complete", allowed_platforms=["TIKTOK"], first_comment=True
    )
    assert loop.campaign_block(conn, c_cs_cmt) is None
    _seed_ready_clip(conn, home, c_cs_cmt, clip_id="cl_cs_cmt", platform="tiktok", created_at=_utc(-20))

    approvals.prepare(conn, cfg, _utc(60))
    cards = approvals.listing(conn, cfg, _utc(60))["clips"]
    conn.close()

    assert [c["id"] for c in cards] == ["cl_cs_cmt"]
    assert cards[0]["state"] == "waiting"
    assert cards[0]["manual"] is True
    assert cards[0]["needs_you"] and cards[0]["needs_you"].startswith("needs you: ")
    assert "comment" in cards[0]["needs_you"].lower()
    assert isinstance(cards[0]["manual_steps"], list) and len(cards[0]["manual_steps"]) >= 1


# ---------------------------------------------------------------------------
# 7. Fixed-seed Hypothesis property test for AQ4 phone-steps waiting stock
# ---------------------------------------------------------------------------


@seed(SEED)
@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    mode=st.sampled_from([approval_policy.AUTO, approval_policy.ASK]),
    has_sound=st.booleans(),
    has_first_comment=st.booleans(),
    has_other_blocker=st.booleans(),
    n_clips=st.integers(min_value=1, max_value=7),
)
def test_AQ4_property_seeded_phone_steps_waiting_stock_invariants(
    tmp_path_factory, mode, has_sound, has_first_comment, has_other_blocker, n_clips
):
    """AQ4 property: Across modes, phone-step flags, blocking rules, and clip counts, two
    consecutive prepare ticks obey the 5-card cap, never duplicate cards, create manual waiting
    cards iff ask-first or phone steps apply without another blocker, and exclude waiting cards
    from loop._ready_clip_count."""
    root = tmp_path_factory.mktemp("aq4_prop")
    cfg, home = _setup_home(
        root,
        accounts=[
            {"id": "tt1", "platform": "tiktok", "handle": "tt_prop", "niche": "gaming", "active": True, "posting": True},
        ],
    )
    conn = db.connect(cfg)
    _set_marketplace_mode(conn, "clipster", mode)

    camp = _make_clipster_campaign(
        conn,
        "cs-prop",
        allowed_platforms=["TIKTOK"],
        require_sound_usage=has_sound,
        first_comment=has_first_comment,
        other_blocker=has_other_blocker,
    )
    recs = [
        _seed_ready_clip(conn, home, camp, clip_id=f"p_{i}", platform="tiktok", created_at=_utc(-100 + i))[0]
        for i in range(n_clips)
    ]

    now = _utc(0)
    approvals.prepare(conn, cfg, now)
    cards_1 = approvals.listing(conn, cfg, now)["clips"]
    # Second tick must never duplicate cards
    approvals.prepare(conn, cfg, _utc(60))
    cards_2 = approvals.listing(conn, cfg, _utc(60))["clips"]

    assert [c["id"] for c in cards_1] == [c["id"] for c in cards_2]
    assert len(cards_1) <= approvals.LIMIT

    acct = cfg.account("tt1")
    needs_steps = has_sound or has_first_comment
    if has_other_blocker:
        assert cards_1 == []
    elif mode == approval_policy.ASK or needs_steps:
        assert len(cards_1) == min(n_clips, approvals.LIMIT)
        for c in cards_1:
            assert c["state"] == "waiting"
            if needs_steps:
                assert c["manual"] is True
                assert c["needs_you"] and c["needs_you"].startswith("needs you: ")
                assert len(c["manual_steps"]) >= 1
        if needs_steps:
            assert approvals.allowed(conn, recs[0], camp, acct, now) is False
        # Waiting cards must never be counted as automatic ready stock
        ready_stock = loop._ready_clip_count(conn, now)
        assert ready_stock <= max(0, n_clips - len(cards_1))
    else:
        assert cards_1 == []
        assert approvals.allowed(conn, recs[0], camp, acct, now) is True
        assert loop._ready_clip_count(conn, now) == n_clips
    conn.close()
