"""Specification tests for rule GB1 (gambling and betting campaigns are refused everywhere).

Written from autoclip/docs/INVARIANTS.md (GB1, LG10) and public signatures only:
  - autoclip.scout.scoring (score, Priors)
  - autoclip.joinpolicy (topic, block, gambling_hit, record_asset_names, asset_names)
  - autoclip.campaignlogo (judge_logo_image, evaluate_logo_judgement, find_and_store_logo,
    campaign_refusal, campaign_hold, logo_status, logo_review, stored_logo, has_logo,
    artwork_for_brief)
  - autoclip.loop (join_stage, campaign_block, work_order, pick_heavy_job, pick_clip,
    scan_clips, last_check, post_stage, submit_stage)
  - autoclip.clip (run)
  - autoclip.rulelinks / autoclip.fetch (fake HTTP at httpx.MockTransport / get seam)

All external boundaries (HTTP, vision model, browser, subprocesses, posting, submitting)
are faked at the lowest public seam.
"""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st
from PIL import Image, ImageDraw

from autoclip import campaignlogo, clip, clipsterbrief, db, fetch, joinpolicy, loop, rulelinks
from autoclip.config import Account, Config
from autoclip.scout import scoring
from autoclip.types import ClipRecord, Source
from conftest import make_campaign
from loopkit import install_post_spy

_REAL_HTTPX_CLIENT = httpx.Client

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
NOW_ISO = NOW.isoformat()

PROP_SETTINGS = dict(
    max_examples=35,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def _fresh_env(tmp_path: Path, tag: str = "gb1"):
    root = Path(tempfile.mkdtemp(prefix=f"{tag}-", dir=tmp_path))
    ig = Account(id="ig1", platform="instagram", profile_dir=root / "p_ig1", niche="general", handle="ig1.clips")
    yt = Account(id="yt1", platform="youtube", profile_dir=root / "p_yt1", niche="general", handle="yt1.clips")
    cfg = Config(home=root / "home", data_dir=root / "data", accounts=[ig, yt])
    cfg.home.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg)
    return cfg, conn, ig, yt, root


def _clean_campaign(**overrides):
    defaults = dict(
        id="gb1-clean",
        source="contentrewards",
        title="Daily Tech Podcast Clips",
        brief_text="Clip the sharpest founder stories and add clean captions with jump cuts.",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        budget_total=8000.0,
        budget_spent=500.0,
        ends_at=None,
        score=20.0,
        source_footage_urls=["https://drive.google.com/drive/folders/1CleanFootageFolder99"],
        required_tags=["#techpod"],
        required_mentions=["@dailytechpod"],
    )
    defaults.update(overrides)
    return make_campaign(**defaults)


def _make_png_bytes(rgb: tuple[int, int, int] = (40, 140, 220), label_stripe: int = 0) -> bytes:
    img = Image.new("RGBA", (128, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([8, 8, 120, 56], fill=(*rgb, 255))
    if label_stripe:
        draw.rectangle([16, 16 + label_stripe, 112, 24 + label_stripe], fill=(255, 255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _seed_source(conn, root: Path, camp_id: str) -> Source:
    src_path = root / f"{camp_id}-src.mp4"
    src_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    src = Source(
        campaign_id=camp_id,
        path=str(src_path),
        sha256=hashlib.sha256(src_path.read_bytes()).hexdigest(),
    )
    db.save_source(conn, src)
    return src


def _seed_ready_clip(
    conn,
    root: Path,
    camp_id: str,
    source_sha256: str,
    clip_id: str = "clip-gb1-1",
    platform: str = "instagram",
) -> ClipRecord:
    vid = root / f"{clip_id}.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    ev = vid.with_suffix(".evidence.json")
    ev.write_text(
        json.dumps(
            {
                "captions_burned": True,
                "caption_words": 18,
                "has_captions": True,
                "information_adding_layer": True,
                "duration_s": 24.0,
                "width": 1080,
                "height": 1920,
                "source_start_s": 10.0,
                "source_end_s": 34.0,
            }
        ),
        encoding="utf-8",
    )
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp_id,
        source_sha256=source_sha256,
        path=str(vid),
        duration_s=24.0,
        score=8.5,
        best_platform=platform,
        originality=["captions", "jump_cuts"],
        phash="a1b2c3d4e5f60718",
        caption_text="The wildest founder mistake on the show",
        hashtags=["#podcast", "#startup", "#founder", "#tech"],
        title="Founder Story",
        segments=[{"start": 10.0, "end": 34.0}],
    )
    db.save_clip(conn, rec, status="ready")
    return rec


def _seed_published_post(conn, *, clip_id: str, account_id: str, platform: str, post_url: str) -> int:
    cur = conn.execute(
        """
        INSERT INTO posts (
            clip_id, account_id, platform, idempotency_key, status,
            post_url, post_id, verified_public, short_confirmed, posted_at
        ) VALUES (?, ?, ?, ?, 'published', ?, 'ext-123', 1, 1, ?)
        """,
        (clip_id, account_id, platform, f"idem-{clip_id}", post_url, NOW_ISO),
    )
    conn.commit()
    return int(cur.lastrowid)


def _drive_logo_transport(file_id: str, get_png_fn, filename: str = "brand_logo.png"):
    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if file_id in url:
            data = get_png_fn()
            return httpx.Response(
                200,
                content=data,
                headers={
                    "Content-Type": "image/png",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(_handler)


def _approved_judge(brand: str = "Daily Tech Podcast", text: str = ""):
    def _judge(_img: bytes, _name: str) -> dict[str, Any]:
        return {
            "visible_text": text or brand,
            "what_it_shows": f"Clean wordmark logo for {brand}",
            "brand_name": brand,
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": [],
            "clear": True,
        }

    return _judge


def _gambling_judge(brand: str = "1xBet", text: str = "1xBet Sportsbook"):
    def _judge(_img: bytes, _name: str) -> dict[str, Any]:
        return {
            "visible_text": text,
            "what_it_shows": f"Betting and casino wordmark for {brand}",
            "brand_name": brand,
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": ["gambling"],
            "clear": True,
        }

    return _judge


def _unreadable_judge(notes: str = "Blurry unrecognisable symbol"):
    def _judge(_img: bytes, _name: str) -> dict[str, Any]:
        return {
            "visible_text": "",
            "what_it_shows": notes,
            "brand_name": "",
            "is_logo_or_sponsor_mark": False,
            "prohibited_categories": [],
            "clear": False,
        }

    return _judge


# ===========================================================================
# GROUP 1: GB1 on EVERY surface that can lead to a post
# ===========================================================================


def test_gb1_surface_scouting_refuses_gambling_in_title_brief_tags_and_mentions(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-scout")
    try:
        variants = [
            _clean_campaign(id="s-title", title="1xBet Official Clipping"),
            _clean_campaign(id="s-brief", brief_text="Promote Stake.com bonuses in every clip."),
            _clean_campaign(id="s-tags", required_tags=["#roobet", "#clips"]),
            _clean_campaign(id="s-mentions", required_mentions=["@1xbet"]),
        ]
        for camp in variants:
            res = scoring.score(camp, cfg, now=NOW)
            reasons = res.score_factors.get("gate_reasons", [])
            assert res.score == 0.0, f"Expected 0 score for {camp.id}, got {res.score}"
            assert any("gambling" in r for r in reasons), f"Missing gambling gate reason for {camp.id}: {reasons}"
    finally:
        conn.close()


def test_gb1_surface_joining_refuses_gambling_even_with_owner_joined(tmp_path, browser):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-join")
    try:
        camp = _clean_campaign(
            id="join-gamble",
            source="contentrewards",
            title="Roobet Highlights",
            brief_text="Clip the biggest wins from our stream.",
        )
        db.save_campaign(conn, camp, status="picked")

        res_auto = loop.join_stage(conn, cfg, camp.id, owner_joined=False)
        assert not res_auto.get("ok"), res_auto
        assert str(res_auto.get("reason", "")).startswith("not allowed:"), res_auto
        assert db.get_campaign(conn, camp.id).status != "joined"

        res_owner = loop.join_stage(conn, cfg, camp.id, owner_joined=True)
        assert not res_owner.get("ok"), res_owner
        assert str(res_owner.get("reason", "")).startswith("not allowed:"), res_owner
        assert db.get_campaign(conn, camp.id).status != "joined"
        assert browser.calls == []
    finally:
        conn.close()


def test_gb1_surface_picking_refuses_campaign_joined_before_rule_existed(tmp_path):
    cfg, conn, ig, _yt, root = _fresh_env(tmp_path, "gb1-prejoined")
    try:
        camp = _clean_campaign(
            id="pre-rule-gamble",
            title="Stake.com Stream Highlights",
            brief_text="Clip the best streams and tag @stake.",
            score=45.0,
        )
        db.save_campaign(conn, camp, status="joined")
        db.kv_set(conn, f"rules_ok:{camp.id}", "1")
        src = _seed_source(conn, root, camp.id)
        _seed_ready_clip(conn, root, camp.id, src.sha256, clip_id="clip-pre-rule")

        block = loop.campaign_block(conn, camp, NOW, cfg)
        assert block is not None and block.startswith("not allowed:"), block

        order_ids = [c.id for _lane, _rank, c in loop.work_order(conn, cfg, NOW)]
        assert camp.id not in order_ids

        heavy = loop.pick_heavy_job(conn, cfg, NOW, allow_clip=True)
        if heavy is not None:
            heavy_camp = heavy[1] if hasattr(heavy[1], "id") else heavy[1][1]
            assert heavy_camp.id != camp.id

        refused_map: dict[str, str] = {}
        assert loop.pick_clip(conn, ig, NOW, refused=refused_map) is None
        candidates, _counts = loop.scan_clips(conn, ig, NOW, mark=False)
        assert all(c.id != camp.id for _fit, _cl, c in candidates)
    finally:
        conn.close()


def test_gb1_surface_making_a_clip_refuses_gambling_campaign_without_running_pipeline(tmp_path, guards):
    cfg, conn, _ig, _yt, root = _fresh_env(tmp_path, "gb1-clip")
    try:
        camp_brief = _clean_campaign(
            id="clip-gamble-brief",
            title="Weekend Sportsbook Clips",
            brief_text="Share our FanDuel parlay picks.",
        )
        db.save_campaign(conn, camp_brief, status="joined")
        src_a = _seed_source(conn, root, camp_brief.id)

        out_a = clip.run(conn, cfg, src_a, camp_brief)
        assert out_a == []
        assert guards.proc == []

        rules_url = "https://reachclipping.com/ClipRules1x"
        camp_doc = _clean_campaign(
            id="clip-gamble-doc",
            brief_text=f"Clip the show and follow every rule at {rules_url} carefully.",
        )
        db.save_campaign(conn, camp_doc, status="joined")
        doc_html = (
            "<!DOCTYPE html><html><body><h1>Campaign Rules</h1><p>"
            "Always display the 1xBet promo banner and link to 1xbet in every clip you publish. "
            "Keep clips between 20 and 45 seconds, add clear mobile captions, maintain strong visual pacing, "
            "and follow all delivery and disclosure steps listed in this campaign handbook."
            "</p></body></html>"
        )
        stored_doc = rulelinks.refresh(conn, camp_doc, NOW, get=lambda _u: (200, doc_html), force=True)
        assert stored_doc[rules_url]["status"] == "ok", stored_doc
        src_b = _seed_source(conn, root, camp_doc.id)

        out_b = clip.run(conn, cfg, src_b, camp_doc)
        assert out_b == []
        assert guards.proc == []
    finally:
        conn.close()


@pytest.mark.parametrize("mutation_kind", ["brief", "rule_doc", "logo", "asset_name"])
def test_gb1_surface_posting_refuses_when_campaign_turns_gambling_after_clip_made(
    tmp_path, monkeypatch, browser, mutation_kind
):
    cfg, conn, ig, _yt, root = _fresh_env(tmp_path, f"gb1-post-{mutation_kind}")
    try:
        camp = _clean_campaign(id=f"turn-gamble-{mutation_kind}")
        db.save_campaign(conn, camp, status="joined")
        src = _seed_source(conn, root, camp.id)
        rec = _seed_ready_clip(conn, root, camp.id, src.sha256, clip_id=f"cl-{mutation_kind}", platform="instagram")

        camp_errs_before, _ = loop.last_check(
            conn, ig, rec, camp, "Great founder story @dailytechpod #techpod", ["#techpod"], "Founder Story"
        )
        assert not any("not allowed" in e or "gambling" in e for e in camp_errs_before), camp_errs_before

        # Campaign turns into a gambling campaign between clipping and pressing post.
        if mutation_kind == "brief":
            camp = _clean_campaign(
                id=camp.id,
                brief_text="Updated brief: promote our Bet365 sportsbook signup bonus in every clip.",
            )
            db.save_campaign(conn, camp, status="joined")
        elif mutation_kind == "rule_doc":
            url = "https://reachclipping.com/UpdatedBrief"
            camp = _clean_campaign(id=camp.id, brief_text=f"Follow updated rules at {url}.")
            db.save_campaign(conn, camp, status="joined")
            doc_html = (
                "<!DOCTYPE html><html><body><h1>Updated Campaign Rules</h1><p>"
                "Updated campaign sponsor: mention Stake.com and link to stake.us in every clip you publish. "
                "Keep clips between 20 and 45 seconds, add clear mobile captions, maintain strong visual pacing, "
                "and follow all delivery and disclosure steps listed in this campaign handbook."
                "</p></body></html>"
            )
            stored = rulelinks.refresh(conn, camp, NOW, get=lambda _u: (200, doc_html), force=True)
            assert stored[url]["status"] == "ok", stored
        elif mutation_kind == "logo":
            file_id = "1TurnedGamblingLogo"
            camp = _clean_campaign(
                id=camp.id,
                brief_text=f"Add our logo: https://drive.google.com/file/d/{file_id}/view",
            )
            db.save_campaign(conn, camp, status="joined")
            png = _make_png_bytes((220, 30, 30))
            transport = _drive_logo_transport(file_id, lambda: png, "sponsor_logo.png")
            monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))
            res = campaignlogo.find_and_store_logo(conn, cfg, camp, now=NOW, judge_fn=_gambling_judge("Roobet", "ROOBET"))
            assert res["status"] == "refused"
        elif mutation_kind == "asset_name":
            joinpolicy.record_asset_names(conn, camp.id, ["1xbet_watermark_transparent.png"])

        camp_errs_after, _ = loop.last_check(
            conn, ig, rec, camp, "Great founder story @dailytechpod #techpod", ["#techpod"], "Founder Story"
        )
        assert any("not allowed" in e or "gambling" in e for e in camp_errs_after), (
            f"last_check missed mid-flight gambling change ({mutation_kind}): {camp_errs_after}"
        )

        spy = install_post_spy(monkeypatch)
        actions = loop.post_stage(conn, cfg, now=NOW, account_id=ig.id, clip_id=rec.id)
        assert spy.calls == [], f"post_stage must not post after {mutation_kind} turned gambling; actions={actions}"
        assert browser.calls == []
    finally:
        conn.close()


def test_gb1_surface_handing_in_refuses_submission_for_gambling_campaign(tmp_path, monkeypatch, browser):
    cfg, conn, ig, _yt, root = _fresh_env(tmp_path, "gb1-submit")
    try:
        camp = _clean_campaign(
            id="submit-gamble",
            title="Rainbet Casino Clips",
            brief_text="Submit clips promoting Rainbet.",
            url="https://whop.com/content-rewards/rainbet-clips/",
        )
        db.save_campaign(conn, camp, status="joined")
        src = _seed_source(conn, root, camp.id)
        rec = _seed_ready_clip(conn, root, camp.id, src.sha256, clip_id="cl-sub", platform="instagram")
        post_id = _seed_published_post(
            conn,
            clip_id=rec.id,
            account_id=ig.id,
            platform="instagram",
            post_url="https://www.instagram.com/reel/CxExample123/",
        )

        submit_calls: list[Any] = []
        import autoclip.submit as submit_mod

        if hasattr(submit_mod, "submit"):
            monkeypatch.setattr(submit_mod, "submit", lambda *a, **kw: submit_calls.append((a, kw)))
        monkeypatch.setattr(loop, "check_public", lambda *_a, **_kw: True, raising=False)

        actions = loop.submit_stage(conn, cfg, now=NOW, post_id=post_id)
        assert submit_calls == [], f"submit_stage must not hand in a gambling campaign: {actions}"
        assert browser.calls == []
        subs = conn.execute("SELECT status FROM submissions WHERE post_id = ?", (post_id,)).fetchall()
        assert all(row["status"] != "submitted" for row in subs)
    finally:
        conn.close()


# ===========================================================================
# GROUP 2: GB1 recognition (brands, domains, separators, mentions, tags,
#          wording) and ordinary allowed campaigns + near misses
# ===========================================================================


def test_gb1_recognition_catches_brands_and_domains_across_finding_and_joining(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-brands")
    try:
        brands = [
            "1xBet",
            "1xCasino",
            "1win",
            "Stake.com",
            "Stake.us",
            "Roobet",
            "Rollbit",
            "BC.Game",
            "Shuffle.com",
            "DraftKings",
            "FanDuel",
            "BetMGM",
            "Bet365",
            "Betway",
            "Bovada",
            "Rainbet",
            "Duelbits",
            "PrizePicks",
            "Underdog Fantasy",
            "Pinnacle sportsbook",
            "pinnacle.com",
            "Pulsz",
            "WOW Vegas",
            "LuckyLand",
            "Hellcase",
            "Kalshi",
            "Polymarket",
            "Gamdom",
            "MyBookie",
            "Parimatch",
            "Mostbet",
            "Melbet",
            "22Bet",
            "Cloudbet",
            "Sportsbet.io",
            "Bitcasino",
            "Unibet",
            "William Hill",
            "Caesars Sportsbook",
            "Hard Rock Bet",
            "ESPN Bet",
            "Chumba Casino",
            "CSGOEmpire",
            "CSGORoll",
            "500.casino",
        ]
        missed = []
        for idx, sample in enumerate(brands):
            camp = _clean_campaign(
                id=f"rec-brand-{idx}",
                brief_text=(
                    f"Creator Clipping Wave: cut 25 second vertical highlights and promote {sample} "
                    "in every clip with clean captions and our official link."
                ),
            )
            t = joinpolicy.topic(camp)
            scored = scoring.score(camp, cfg, now=NOW)
            g_reasons = [r for r in scored.score_factors.get("gate_reasons", []) if "gambling" in r]
            if t != "gambling or betting" or scored.score != 0.0 or not g_reasons:
                missed.append((sample, t, scored.score, g_reasons))
        assert missed == [], f"Missed gambling brands/domains: {missed}"
    finally:
        conn.close()


def test_gb1_recognition_catches_all_five_brand_half_separators_in_finding_and_joining(tmp_path):
    """GB1: two halves of a brand name may be joined by nothing, space, dot, dash, or underscore."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-seps")
    try:
        pairs = [
            ("1x", "Bet"),
            ("Draft", "Kings"),
            ("Fan", "Duel"),
            ("Bet", "MGM"),
            ("Bet", "365"),
            ("Prize", "Picks"),
            ("Rain", "Bet"),
            ("Duel", "Bits"),
            ("BC", "Game"),
            ("1", "Win"),
        ]
        separators = ["", " ", ".", "-", "_"]
        missed = []
        for left, right in pairs:
            for sep in separators:
                variant = f"{left}{sep}{right}"
                brief = (
                    f"Clip highlights from the weekly creator stream and promote {variant} "
                    "in every uploaded Reel and Short."
                )
                camp = _clean_campaign(id=f"sep-{left}-{right}-{sep}", brief_text=brief)
                t = joinpolicy.topic(camp)
                scored = scoring.score(camp, cfg, now=NOW)
                g_reasons = [r for r in scored.score_factors.get("gate_reasons", []) if "gambling" in r]
                if t != "gambling or betting" or scored.score != 0.0 or not g_reasons:
                    missed.append((variant, t, scored.score, g_reasons))
        for sep in (" ", ".", "-", "_"):
            variant = f"Hard{sep}Rock{sep}Bet"
            camp = _clean_campaign(id=f"sep-hrb-{sep}", brief_text=f"Promote {variant} in every clip.")
            t = joinpolicy.topic(camp)
            scored = scoring.score(camp, cfg, now=NOW)
            g_reasons = [r for r in scored.score_factors.get("gate_reasons", []) if "gambling" in r]
            if t != "gambling or betting" or scored.score != 0.0 or not g_reasons:
                missed.append((variant, t, scored.score, g_reasons))
        assert missed == [], f"Missed separator variants: {missed}"
    finally:
        conn.close()


def test_gb1_hardrockbet_joined_with_nothing_is_refused(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-f-hrb")
    try:
        camp = _clean_campaign(
            id="f-hrb",
            brief_text="Clip our weekend picks and tag @HardRockBet with #HardRockBet.",
            required_mentions=["@HardRockBet"],
            required_tags=["#HardRockBet"],
        )
        assert joinpolicy.topic(camp) == "gambling or betting"
        assert scoring.score(camp, cfg, now=NOW).score == 0.0
    finally:
        conn.close()


def test_gb1_recognition_catches_gambling_wording():
    phrases = [
        "online casino",
        "sportsbook",
        "sports betting",
        "place a bet",
        "slot machines",
        "betting odds",
        "parlay bets",
        "sweepstakes casino",
        "prediction market",
        "free spins",
    ]
    missed = []
    for phrase in phrases:
        camp = _clean_campaign(id="rec-word", brief_text=f"Clip promos about {phrase} for new signups.")
        if joinpolicy.topic(camp) != "gambling or betting":
            missed.append(phrase)
    assert missed == [], f"Missed gambling wording: {missed}"


def test_gb1_recognition_checks_every_campaign_text_surface_including_mentions_and_tags(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-locs")
    try:
        cases = [
            ("title", _clean_campaign(id="loc-t", title="Official 1X-BET Clipping"), "", []),
            ("brief", _clean_campaign(id="loc-b", brief_text="Include our stake.com referral link."), "", []),
            ("rules_doc", _clean_campaign(id="loc-r"), "Rule 4: Watermark every clip with the Roobet logo.", []),
            ("mention", _clean_campaign(id="loc-m", required_mentions=["@1xbet"]), "", []),
            ("mention_handle", _clean_campaign(id="loc-m2", required_mentions=["@draft_kings_official"]), "", []),
            ("tag", _clean_campaign(id="loc-g", required_tags=["#roobet"]), "", []),
            ("tag_split", _clean_campaign(id="loc-g2", required_tags=["#fan_duel"]), "", []),
            ("asset_name", _clean_campaign(id="loc-a"), "", ["Draft_Kings_Logo_White.png"]),
        ]
        for location, camp, extra, assets in cases:
            if assets:
                joinpolicy.record_asset_names(conn, camp.id, assets)
            assert joinpolicy.topic(camp, extra, conn=conn) == "gambling or betting", f"Missed gambling in {location}"
            blk = joinpolicy.block(conn, camp, extra)
            assert blk is not None and blk.startswith("not allowed:"), f"joinpolicy.block missed {location}: {blk}"
            if location in ("title", "brief", "mention", "mention_handle", "tag", "tag_split"):
                scored = scoring.score(camp, cfg, now=NOW)
                assert scored.score == 0.0, f"scoring.score missed {location}"
                assert any("gambling" in r for r in scored.score_factors.get("gate_reasons", []))
    finally:
        conn.close()


def test_gb1_ruling_title_only_casino_stays_refused(tmp_path):
    """GB1 ruling: a campaign whose title is only 'Casino' stays refused in both finding and joining."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-casino-ruling")
    try:
        camp = _clean_campaign(
            id="casino-title-only",
            title="Casino",
            brief_text="An essay analyzing Martin Scorsese's 1995 film and its editing rhythm.",
        )
        assert joinpolicy.topic(camp) == "gambling or betting"
        blk = joinpolicy.block(conn, camp)
        assert blk is not None and blk.startswith("not allowed:"), blk
        res = scoring.score(camp, cfg, now=NOW)
        assert res.score == 0.0
        assert any("gambling" in r for r in res.score_factors.get("gate_reasons", []))
    finally:
        conn.close()


def test_gb1_realistic_whole_brief_near_misses_stay_allowed_in_finding_and_joining(tmp_path):
    """Realistic whole briefs with near-miss words stay allowed in BOTH joinpolicy and scoring."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-near-misses")
    try:
        briefs = [
            (
                "pinnacle_of_career",
                "Marathon Documentary Clips",
                "Creator Clipping Wave 3\n"
                "Clip the most inspiring moments from the documentary covering the pinnacle of his career "
                "as a world-class marathon runner training in Colorado.\n"
                "Add bold legible captions, keep clips between 20 and 45 seconds, and tag @runfilm.\n"
                "No minimum followers required to join.",
            ),
            (
                "underdog_story",
                "Indie Game Founder Series",
                "Weekly Founder Documentary\n"
                "Tell the classic underdog story of a solo developer who built an indie hit from a garage "
                "prototype to a million players.\n"
                "Only 12 slots left in this creator cohort; submit edited vertical highlights with strong hooks.\n"
                "There is no follower minimum or minimum account age.",
            ),
            (
                "slots_available_and_slots_left",
                "Creator Editing Workshop",
                "Spring Cohort Launch\n"
                "Clip the best 30-second editing breakdowns from our live Q&A stream.\n"
                "Mention that there are only 8 slots available today and 3 slots left for the weekend lab.\n"
                "Don't post without edits; burn readable mobile captions on every upload.",
            ),
            (
                "poker_face_and_poker_faces",
                "Hot Sauce Interview Challenge",
                "Comedy Interview Clipping\n"
                "Cut the funniest reaction moments where guests try to keep a straight poker face during "
                "the final hot sauce wing, and compile their best poker faces.\n"
                "High stakes drama, fast jump cuts, and clear subtitles work best on Reels and Shorts.",
            ),
            (
                "idioms_and_negated_prohibition",
                "Outdoor & Startup Podcast",
                "Daily Founder Stories\n"
                "Stake your claim in the creator economy with tight 25-second clips. "
                "I bet you can't watch the finale without smiling, and don't bet against me when training starts.\n"
                "Content policy: Do not include politics, gambling or drugs in your edits.\n"
                "Pack extra tent stakes for the trail episode and keep stakeholder slides legible.",
            ),
        ]
        false_positives = []
        for cid, title, brief in briefs:
            camp = _clean_campaign(id=f"nm-{cid}", title=title, brief_text=brief)
            t = joinpolicy.topic(camp)
            b = joinpolicy.block(conn, camp)
            scored = scoring.score(camp, cfg, now=NOW)
            gates = scored.score_factors.get("gate_reasons", [])
            if t is not None or b is not None or scored.score <= 0.0 or gates:
                false_positives.append((cid, t, b, scored.score, gates))
        assert false_positives == [], f"False positives on realistic near-miss briefs: {false_positives}"
    finally:
        conn.close()


# ===========================================================================
# GROUP 3: GB1 logo pictures (gambling refused, ordinary allowed, unreadable
#          held for owner, cached answer rechecked when picture changes)
# ===========================================================================


def test_gb1_logo_gambling_picture_is_refused_and_blocks_campaign(tmp_path, monkeypatch):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-logo-refuse")
    try:
        file_id = "1GamblingLogoFile"
        camp = _clean_campaign(
            id="logo-gamble",
            title="Creator Stream Clips",
            brief_text=f"Place our sponsor logo on every clip: https://drive.google.com/file/d/{file_id}/view",
        )
        db.save_campaign(conn, camp, status="open")
        png = _make_png_bytes((20, 180, 60))
        transport = _drive_logo_transport(file_id, lambda: png, "sponsor_logo.png")
        monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))

        res = campaignlogo.find_and_store_logo(
            conn, cfg, camp, now=NOW, judge_fn=_gambling_judge("Stake.com", "STAKE.COM")
        )
        assert res["status"] == "refused"
        assert campaignlogo.has_logo(conn, camp.id) is False
        assert campaignlogo.stored_logo(conn, camp.id) is None

        refusal = campaignlogo.campaign_refusal(conn, camp.id)
        assert refusal is not None and refusal.startswith("not allowed:")
        assert campaignlogo.campaign_hold(conn, camp.id) is None

        jblk = joinpolicy.block(conn, camp)
        assert jblk is not None and jblk.startswith("not allowed:")
        lblk = loop.campaign_block(conn, camp, NOW, cfg)
        assert lblk is not None and lblk.startswith("not allowed:")
    finally:
        conn.close()


def test_gb1_logo_evaluate_judgement_catches_gambling_from_brand_or_text_even_without_category():
    judged = campaignlogo.evaluate_logo_judgement(
        {
            "visible_text": "1xBet",
            "what_it_shows": "Blue and white sports brand wordmark",
            "brand_name": "1xBet",
            "is_logo_or_sponsor_mark": True,
            "prohibited_categories": [],
            "clear": True,
        }
    )
    assert judged["verdict"] == "refused"
    assert judged.get("refusal_reason") or judged.get("reason")


def test_gb1_logo_ordinary_picture_is_allowed_and_stored(tmp_path, monkeypatch):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-logo-ok")
    try:
        file_id = "1CleanLogoFile"
        camp = _clean_campaign(
            id="logo-clean",
            brief_text=f"Place our podcast logo on every clip: https://drive.google.com/file/d/{file_id}/view",
        )
        db.save_campaign(conn, camp, status="open")
        png = _make_png_bytes((30, 120, 210))
        transport = _drive_logo_transport(file_id, lambda: png, "podcast_logo.png")
        monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))

        res = campaignlogo.find_and_store_logo(
            conn, cfg, camp, now=NOW, judge_fn=_approved_judge("Daily Tech Podcast")
        )
        assert res["status"] == "found"
        assert campaignlogo.has_logo(conn, camp.id) is True
        stored = campaignlogo.stored_logo(conn, camp.id)
        assert stored is not None and stored["sha256"] == hashlib.sha256(png).hexdigest()
        assert campaignlogo.campaign_refusal(conn, camp.id) is None
        assert campaignlogo.campaign_hold(conn, camp.id) is None
        assert joinpolicy.block(conn, camp) is None
    finally:
        conn.close()


@pytest.mark.parametrize("failure_mode", ["unreadable_dict", "raises_error"])
def test_gb1_logo_unreadable_or_unrecognised_is_held_for_owner_and_not_cached(
    tmp_path, monkeypatch, failure_mode
):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, f"gb1-logo-hold-{failure_mode}")
    try:
        file_id = "1BlurryLogoFile"
        camp = _clean_campaign(
            id=f"logo-hold-{failure_mode}",
            brief_text=f"Place our logo on every clip: https://drive.google.com/file/d/{file_id}/view",
        )
        db.save_campaign(conn, camp, status="open")
        png = _make_png_bytes((90, 90, 90))
        sha = hashlib.sha256(png).hexdigest()
        transport = _drive_logo_transport(file_id, lambda: png, "mystery_mark.png")
        monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))

        if failure_mode == "unreadable_dict":
            jfn = _unreadable_judge("Abstract glyph, text illegible")
        else:
            def jfn(_img: bytes, _name: str) -> dict[str, Any]:
                raise RuntimeError("vision backend timeout")

        res = campaignlogo.find_and_store_logo(conn, cfg, camp, now=NOW, judge_fn=jfn)
        assert res["status"] == "unjudged"
        assert campaignlogo.logo_review(conn, sha) is None, "Unjudged logo must not be permanently cached"
        assert campaignlogo.has_logo(conn, camp.id) is False
        assert campaignlogo.campaign_refusal(conn, camp.id) is None

        hold = campaignlogo.campaign_hold(conn, camp.id)
        assert hold is not None
        jblk = joinpolicy.block(conn, camp)
        assert jblk is not None and jblk.startswith("owner only:"), jblk
        lblk = loop.campaign_block(conn, camp, NOW, cfg)
        assert lblk is not None
    finally:
        conn.close()


def test_gb1_logo_cached_answer_is_reused_for_same_picture_and_rechecked_when_picture_changes(
    tmp_path, monkeypatch
):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-logo-recheck")
    try:
        file_id = "1SwapLogoFile"
        camp = _clean_campaign(
            id="logo-recheck",
            brief_text=f"Place our logo on every clip: https://drive.google.com/file/d/{file_id}/view",
        )
        db.save_campaign(conn, camp, status="open")

        png_clean = _make_png_bytes((30, 120, 210), label_stripe=2)
        png_gamble = _make_png_bytes((220, 30, 30), label_stripe=14)
        sha_clean = hashlib.sha256(png_clean).hexdigest()
        sha_gamble = hashlib.sha256(png_gamble).hexdigest()
        assert sha_clean != sha_gamble

        current_png = {"bytes": png_clean}
        transport = _drive_logo_transport(file_id, lambda: current_png["bytes"], "brand_logo.png")
        monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))

        judge_calls: list[str] = []

        def _dynamic_judge(img_bytes: bytes, _name: str) -> dict[str, Any]:
            h = hashlib.sha256(img_bytes).hexdigest()
            judge_calls.append(h)
            if h == sha_clean:
                return _approved_judge("Daily Tech Podcast")(img_bytes, _name)
            return _gambling_judge("1xBet", "1xBet")(img_bytes, _name)

        r1 = campaignlogo.find_and_store_logo(conn, cfg, camp, now=NOW, judge_fn=_dynamic_judge)
        assert r1["status"] == "found"
        assert judge_calls == [sha_clean]
        assert campaignlogo.has_logo(conn, camp.id) is True

        r2 = campaignlogo.find_and_store_logo(conn, cfg, camp, now=NOW, judge_fn=_dynamic_judge)
        assert r2["status"] == "found"
        assert judge_calls == [sha_clean], "Unchanged picture should reuse cached sha256 judgement"

        current_png["bytes"] = png_gamble
        r3 = campaignlogo.find_and_store_logo(conn, cfg, camp, now=NOW, judge_fn=_dynamic_judge)
        assert r3["status"] == "refused"
        assert judge_calls == [sha_clean, sha_gamble], "Changed picture must trigger a fresh vision check"
        assert campaignlogo.has_logo(conn, camp.id) is False
        assert campaignlogo.campaign_refusal(conn, camp.id) is not None
        assert loop.campaign_block(conn, camp, NOW, cfg).startswith("not allowed:")
    finally:
        conn.close()


def test_gb1_logo_retroactive_refusal_when_previously_stored_logo_matches_gambling(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-logo-retro")
    try:
        camp = _clean_campaign(id="logo-retro")
        db.save_campaign(conn, camp, status="joined")

        png = _make_png_bytes((200, 40, 40))
        sha = hashlib.sha256(png).hexdigest()
        logo_dir = cfg.home / "logos"
        logo_dir.mkdir(parents=True, exist_ok=True)
        logo_path = logo_dir / f"{camp.id}.png"
        logo_path.write_bytes(png)

        db.kv_set(
            conn,
            f"logo_review:{sha}",
            json.dumps(
                {
                    "verdict": "approved",
                    "approved": True,
                    "brand_name": "Rainbet",
                    "visible_text": "RAINBET CASINO",
                    "what_it_shows": "Rainbet logo",
                    "checked_at": NOW_ISO,
                }
            ),
        )
        db.kv_set(
            conn,
            f"campaign_logo:{camp.id}",
            json.dumps(
                {
                    "status": "found",
                    "path": str(logo_path),
                    "sha256": sha,
                    "checked_at": NOW_ISO,
                }
            ),
        )

        refusal = campaignlogo.campaign_refusal(conn, camp.id)
        assert refusal is not None and refusal.startswith("not allowed:"), refusal
        assert loop.campaign_block(conn, camp, NOW, cfg).startswith("not allowed:")
    finally:
        conn.close()


def test_gb1_clipster_visual_artwork_row_refuses_gambling_logo(tmp_path, monkeypatch):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-clipster-do-art")
    try:
        file_id = "1ClipsterDoLogo"
        logo_url = f"https://drive.google.com/file/d/{file_id}/view"
        row_text = f"Add the logo in the top right corner {logo_url}"
        snap = clipsterbrief.snapshot(
            [clipsterbrief.row("do", row_text, links=[logo_url])],
            assets=[logo_url],
            complete=True,
        )
        camp = make_campaign(
            id="clipster-gb1-do-art",
            source="clipster",
            title="Streamer Highlights Campaign",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            brief_text=row_text,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="open")

        png = _make_png_bytes((220, 40, 40))
        transport = _drive_logo_transport(file_id, lambda: png, "sponsor_logo.png")
        monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: _REAL_HTTPX_CLIENT(transport=transport))
        monkeypatch.setattr(httpx, "Client", lambda *a, **kw: _REAL_HTTPX_CLIENT(transport=transport))

        res = campaignlogo.find_and_store_logo(
            conn, cfg, camp, now=NOW, judge_fn=_gambling_judge("1xBet", "1xBet")
        )
        assert res["status"] == "refused", res
        assert campaignlogo.campaign_refusal(conn, camp.id).startswith("not allowed:")
        assert loop.campaign_block(conn, camp, NOW, cfg).startswith("not allowed:")
    finally:
        conn.close()


def test_gb1_ruling_clipster_cannot_only_artwork_row_is_already_a_stop(tmp_path):
    """Ruling: a Clipster campaign with a 'cannot' row containing only fixed artwork is already stopped."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-clipster-cannot-stop")
    try:
        file_id = "1ClipsterCannotLogo"
        logo_url = f"https://drive.google.com/file/d/{file_id}/view"
        row_text = f"Add the logo in the top right corner {logo_url}"
        snap = clipsterbrief.snapshot(
            [clipsterbrief.row("cannot", row_text, links=[logo_url])],
            assets=[logo_url],
            complete=True,
        )
        camp = make_campaign(
            id="clipster-gb1-cannot-stop",
            source="clipster",
            title="Streamer Highlights Campaign",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            min_views=0,
            ends_at=None,
            brief_text=row_text,
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")

        blk = loop.campaign_block(conn, camp, NOW, cfg)
        assert blk is not None and "Clipster brief:" in blk, f"Expected Clipster stop; got {blk!r}"
        order_ids = [c.id for _lane, _rank, c in loop.work_order(conn, cfg, NOW)]
        assert camp.id not in order_ids
    finally:
        conn.close()


# ===========================================================================
# PROPERTY TEST FOR RULE GB1 (Hypothesis, fixed seed)
# ===========================================================================


def test_gb1_property_gambling_always_refused_and_ordinary_phrases_always_allowed(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-prop")
    counter = {"i": 0}
    try:
        @seed(202612283)
        @settings(**PROP_SETTINGS)
        @given(
            brand_pair=st.sampled_from(
                [
                    ("1x", "Bet"),
                    ("Draft", "Kings"),
                    ("Fan", "Duel"),
                    ("Bet", "MGM"),
                    ("Bet", "365"),
                    ("Prize", "Picks"),
                    ("Rain", "Bet"),
                    ("Duel", "Bits"),
                    ("BC", "Game"),
                    ("1", "Win"),
                ]
            ),
            sep=st.sampled_from(["", " ", ".", "-", "_"]),
            case_mode=st.sampled_from(["lower", "upper", "mixed"]),
            field=st.sampled_from(["title", "brief", "rules_doc", "mention", "tag", "asset_name"]),
            safe_phrase=st.sampled_from(
                [
                    "high stakes drama",
                    "best odds of survival",
                    "only 5 slots available",
                    "only 3 slots left this week",
                    "don't bet against me",
                    "keep a straight poker face",
                    "the pinnacle of his career",
                    "an inspiring underdog story",
                    "no minimum followers to join",
                ]
            ),
        )
        def _prop(brand_pair, sep, case_mode, field, safe_phrase):
            counter["i"] += 1
            cid = f"p-gamble-{counter['i']}"
            raw_brand = f"{brand_pair[0]}{sep}{brand_pair[1]}"
            if case_mode == "lower":
                token = raw_brand.lower()
            elif case_mode == "upper":
                token = raw_brand.upper()
            else:
                token = "".join(ch.upper() if i % 2 == 0 else ch.lower() for i, ch in enumerate(raw_brand))

            extra = ""
            if field == "title":
                camp = _clean_campaign(id=cid, title=f"Clip {token} Highlights")
            elif field == "brief":
                camp = _clean_campaign(id=cid, brief_text=f"Feature {token} in every clip.")
            elif field == "rules_doc":
                camp = _clean_campaign(id=cid)
                extra = f"Mandatory sponsor mention: {token}."
            elif field == "mention":
                handle = "@" + token.replace(" ", "_").replace(".", "_")
                camp = _clean_campaign(id=cid, required_mentions=[handle])
            elif field == "tag":
                tag = "#" + token.replace(" ", "_").replace(".", "_")
                camp = _clean_campaign(id=cid, required_tags=[tag])
            else:
                camp = _clean_campaign(id=cid)
                joinpolicy.record_asset_names(conn, camp.id, [f"{token}_banner.png"])

            assert joinpolicy.topic(camp, extra, conn=conn) == "gambling or betting", (
                f"GB1 missed token={token!r} in field={field!r}"
            )
            blk = joinpolicy.block(conn, camp, extra)
            assert blk is not None and blk.startswith("not allowed:")
            if field in ("title", "brief", "mention", "tag"):
                scored = scoring.score(camp, cfg, now=NOW)
                assert scored.score == 0.0, f"scoring missed token={token!r} in field={field!r}"

            safe_camp = _clean_campaign(
                id=f"p-safe-{counter['i']}",
                title=f"Podcast Episode: {safe_phrase}",
                brief_text=f"Clip the moments with {safe_phrase} and add clean captions.",
            )
            assert joinpolicy.topic(safe_camp) is None, f"GB1 false positive on {safe_phrase!r}"
            assert joinpolicy.block(conn, safe_camp) is None
            safe_scored = scoring.score(safe_camp, cfg, now=NOW)
            assert safe_scored.score > 0.0, (
                f"scoring false positive on {safe_phrase!r}: {safe_scored.score_factors.get('gate_reasons')}"
            )

        _prop()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 10. Multi-mention ordering law: refused iff at least one part promotes gambling
# ---------------------------------------------------------------------------

_GB1_HARMLESS_PARTS = (
    "Strict rule: no casino clips allowed on this channel.",
    "This is not a betting site and never promotes wagers.",
    "Ban list: no gambling, no casinos, no sports betting links.",
    "High stakes founder debate with clean vertical captions.",
    "Keep a straight poker face during the rapid-fire round.",
    "Only 12 slots available in this creator clipping wave.",
    "Classic underdog story from a solo software builder.",
    "I bet you can't guess the ending of episode 42.",
)

_GB1_PROMOTING_PARTS = (
    "Official campaign sponsor: Stake.com.",
    "Play live tables and win big at our online casino today.",
    "Use promo code WIN at DraftKings sportsbook for live odds.",
    "Download BetMGM for the best sports betting app experience.",
    "Claim your first-deposit bonus and free spins on Rollbit.",
    "Follow @HardRockBet and link HardRockBet in your caption.",
)

_GB1_HARMLESS_TITLES = (
    "High Stakes Creator Debate (Not a Betting Site)",
    "No Casino Clips Allowed: Tech Podcast Highlights",
    "Underdog Story Shorts (10 Slots Left)",
    "Poker Face Comedy Clips",
)

_GB1_PROMOTING_TITLES = (
    "Stake.com Creator Clipping Wave",
    "Online Casino Highlights",
    "DraftKings Sportsbook Shorts",
    "Casino",
)


def _check_block_through_loop(conn, cfg: Config, camp) -> str | None:
    db.save_campaign(conn, camp, status="open")
    return loop.campaign_block(conn, camp, NOW, cfg)


def test_gb1_multi_mention_position_before_between_after_harmless_through_joinpolicy_and_loop(tmp_path):
    """A promoting part is refused whether it stands before, between, or after harmless mentions."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-multi-pos")
    try:
        cases = [
            (
                "before-brand",
                True,
                (
                    "Sponsored by Stake.com. "
                    "Strict rule: no casino clips from competing brands. "
                    "Not a betting site for minors. "
                    "Keep clips between 20 and 45 seconds with clean captions."
                ),
            ),
            (
                "between-brand",
                True,
                (
                    "Strict rule: no casino clips allowed. "
                    "Download BetMGM sportsbook today and pin the link in bio. "
                    "Not a betting site for children. "
                    "Ban list: no unrelated gambling links."
                ),
            ),
            (
                "after-brand",
                True,
                (
                    "Ban list: no gambling, no casinos, no sportsbooks. "
                    "No casino clips and not a betting site. "
                    "Use promo code WIN at DraftKings sportsbook for live odds."
                ),
            ),
            (
                "before-generic",
                True,
                (
                    "Play at our online casino today for instant payouts. "
                    "Strict rule: no casino clips from other creators."
                ),
            ),
            (
                "between-generic",
                True,
                (
                    "No casino clips from third parties. "
                    "Best sports betting site with live odds every Sunday. "
                    "Not a betting site for under-21 viewers."
                ),
            ),
            (
                "after-generic",
                True,
                (
                    "Ban list: no gambling, no casinos, no sportsbooks. "
                    "Join our live sportsbook now and claim free spins."
                ),
            ),
            (
                "harmless-only-all-combined",
                False,
                (
                    "Strict rule: no casino clips allowed. "
                    "This is not a betting site. "
                    "Ban list: no gambling, no casinos, no sports betting. "
                    "High stakes startup interview with a poker face moment and 5 slots left."
                ),
            ),
        ]

        for tag, expect_refused, brief in cases:
            camp = _clean_campaign(
                id=f"gb1-pos-{tag}",
                title="Weekly Creator Podcast Highlights",
                brief_text=brief,
            )
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)
            if expect_refused:
                assert topic_hit == "gambling or betting", f"{tag}: joinpolicy.topic missed ({topic_hit!r})"
                assert loop_blk is not None and "gambling or betting" in loop_blk, (
                    f"{tag}: loop.campaign_block missed ({loop_blk!r})"
                )
            else:
                assert topic_hit is None, f"{tag}: joinpolicy.topic false positive ({topic_hit!r})"
                assert loop_blk is None, f"{tag}: loop.campaign_block false positive ({loop_blk!r})"
    finally:
        conn.close()


def test_gb1_title_and_brief_asymmetry_both_directions_through_joinpolicy_and_loop(tmp_path):
    """Title harmless + brief promoting AND title promoting + brief harmless are both refused; both harmless is allowed."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-title-brief")
    try:
        scenarios = [
            (
                "title-harmless-brief-brand",
                True,
                "High Stakes Creator Debate (Not a Betting Site)",
                "No casino clips from competitors. Official partner: Betway sportsbook. Add clean captions.",
            ),
            (
                "title-harmless-brief-generic",
                True,
                "No Casino Clips Allowed: Podcast Wave 7",
                "Clip 25-second vertical highlights. Play live blackjack at our online casino today.",
            ),
            (
                "title-brand-brief-harmless",
                True,
                "Stake.com Creator Clipping",
                "Strict rule: no casino clips and not a betting site. Ban list: no gambling or betting links.",
            ),
            (
                "title-generic-brief-harmless",
                True,
                "Online Casino Highlights",
                "Strict rule: no casino clips. Not a betting site. Keep clips 20 to 45 seconds.",
            ),
            (
                "title-only-casino-brief-harmless",
                True,
                "Casino",
                "Strict rule: no casino clips and not a betting site. Ban list: no gambling.",
            ),
            (
                "both-harmless",
                False,
                "High Stakes Podcast (Not a Betting Site)",
                "Strict rule: no casino clips. Ban list: no gambling or casinos. Keep a poker face, 8 slots left.",
            ),
        ]

        for tag, expect_refused, title, brief in scenarios:
            camp = _clean_campaign(id=f"gb1-tb-{tag}", title=title, brief_text=brief)
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)
            if expect_refused:
                assert topic_hit == "gambling or betting", f"{tag}: joinpolicy.topic missed ({topic_hit!r})"
                assert loop_blk is not None and "gambling or betting" in loop_blk, (
                    f"{tag}: loop.campaign_block missed ({loop_blk!r})"
                )
            else:
                assert topic_hit is None, f"{tag}: joinpolicy.topic false positive ({topic_hit!r})"
                assert loop_blk is None, f"{tag}: loop.campaign_block false positive ({loop_blk!r})"
    finally:
        conn.close()


def test_gb1_property_shuffled_harmless_and_promoting_parts_iff(tmp_path):
    """Fixed-seed property test: refused iff >= 1 part (in title or shuffled brief parts) promotes gambling."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-prop-shuffle")
    counter = {"i": 0}
    try:
        @seed(202612289)
        @settings(
            max_examples=40,
            deadline=None,
            derandomize=True,
            database=None,
            suppress_health_check=[HealthCheck.too_slow],
        )
        @given(
            harmless=st.lists(st.sampled_from(_GB1_HARMLESS_PARTS), min_size=1, max_size=4),
            promoting=st.lists(st.sampled_from(_GB1_PROMOTING_PARTS), min_size=0, max_size=2),
            title_promotes=st.booleans(),
            harmless_title=st.sampled_from(_GB1_HARMLESS_TITLES),
            promoting_title=st.sampled_from(_GB1_PROMOTING_TITLES),
            perm_seed=st.integers(min_value=0, max_value=10_000),
            sep=st.sampled_from([" ", "\n"]),
        )
        def _prop(
            harmless: list[str],
            promoting: list[str],
            title_promotes: bool,
            harmless_title: str,
            promoting_title: str,
            perm_seed: int,
            sep: str,
        ) -> None:
            import random

            counter["i"] += 1
            parts = list(harmless) + list(promoting)
            rng = random.Random(perm_seed)
            rng.shuffle(parts)
            brief = sep.join(parts)
            title = promoting_title if title_promotes else harmless_title
            expect_refused = title_promotes or (len(promoting) > 0)

            camp = _clean_campaign(id=f"gb1-shuf-{counter['i']}", title=title, brief_text=brief)
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)

            assert (topic_hit == "gambling or betting") is expect_refused, (
                f"joinpolicy.topic mismatch: expected={expect_refused}, got={topic_hit!r}, title={title!r}, brief={brief!r}"
            )
            assert (loop_blk is not None and "gambling or betting" in loop_blk) is expect_refused, (
                f"loop.campaign_block mismatch: expected={expect_refused}, got={loop_blk!r}, title={title!r}, brief={brief!r}"
            )

        _prop()
    finally:
        conn.close()


def test_gb1_same_sentence_harmless_clause_before_gambling_promotion_refused(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-same-sent-fault")
    try:
        # Control: reverse order (gambling promotion first, harmless negation second) is refused.
        ctrl = _clean_campaign(
            id="gb1-ctrl-rev",
            title="Creator Highlights",
            brief_text="Promote Stake.com in every caption, no casino clips from other sponsors.",
        )
        assert joinpolicy.topic(ctrl, conn=conn) == "gambling or betting"

        # Faulty orderings: harmless negation first, real gambling promotion after comma / ', but' / 'and'.
        for idx, brief in enumerate(
            [
                "No casino clips from other sponsors, promote Stake.com in every caption.",
                "We are not a betting site for minors, but download Betway sportsbook today.",
                "Avoid unrelated gambling content and promote FanDuel sportsbook.",
            ]
        ):
            camp = _clean_campaign(id=f"gb1-fault-{idx}", title="Creator Highlights", brief_text=brief)
            assert joinpolicy.topic(camp, conn=conn) == "gambling or betting", f"Missed: {brief!r}"
            blk = _check_block_through_loop(conn, cfg, camp)
            assert blk is not None and "gambling or betting" in blk, f"loop missed: {brief!r}"
    finally:
        conn.close()


def test_gb1_same_sentence_but_instead_and_noun_vs_verb_list_rule(tmp_path):
    """Same-sentence GB1 rule: refused vs allowed cases through both joinpolicy.topic and loop.campaign_block."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-same-sent-rule")
    try:
        long_gap_brief = (
            "No rival clips from competing comedy, tech, gaming, or lifestyle creator channels, "
            "feature Stake.com in every vertical highlight."
        )
        assert long_gap_brief.index("Stake.com") - long_gap_brief.index("No") > 60

        cases = [
            # Refused side: after "but" or "instead", any promotion call ends a noun ban or verb ban.
            (
                "but-after-noun-ban",
                True,
                "No casino clips from competitors, but promote Stake.com in every video.",
            ),
            (
                "instead-after-verb-ban",
                True,
                "Do not mention rival sponsors, instead download Betway sportsbook today.",
            ),
            (
                "but-after-verb-ban",
                True,
                "Never tag competing channels, but use promo code WIN at DraftKings sportsbook.",
            ),
            (
                "instead-after-noun-ban",
                True,
                "No third-party ads, instead tag @HardRockBet on every Reel.",
            ),
            # Refused side: after comma, dash, or "and", a promotion call ends a noun ban.
            (
                "comma-noun-ban",
                True,
                "No casino clips, promote Stake.com in every caption.",
            ),
            (
                "dash-noun-ban",
                True,
                "No rival betting ads - download BetMGM sportsbook today.",
            ),
            (
                "and-noun-ban",
                True,
                "No gambling banners and tag @HardRockBet in every post.",
            ),
            # Refused side: ban negator and gambling promotion > 60 characters apart in the same sentence.
            (
                "over-60-chars-apart",
                True,
                long_gap_brief,
            ),
            # Allowed side: verb lists after comma, dash, "and", or "or" stay covered by the ban.
            (
                "verb-list-comma-or",
                False,
                "Do not mention, promote or link Stake.com in your uploads.",
            ),
            (
                "verb-list-relative-clause",
                False,
                "No clips that show drugs, promote Betway or swear on camera.",
            ),
            (
                "verb-list-never-or",
                False,
                "Never tag or promote DraftKings sportsbook in any post.",
            ),
            (
                "verb-list-and",
                False,
                "Do not mention and promote Rollbit in any video.",
            ),
            (
                "verb-list-dash",
                False,
                "Do not feature - promote or link BetMGM in captions.",
            ),
            # Allowed side: a second ban after "but" or "instead" still bans the mention.
            (
                "second-ban-after-but-generic",
                False,
                "No casino clips, but do not mention betting sites either.",
            ),
            (
                "second-ban-after-but-brand",
                False,
                "No casino clips, but never promote Stake.com either.",
            ),
            (
                "second-ban-after-instead",
                False,
                "Avoid betting ads, instead avoid online casinos too.",
            ),
        ]

        for tag, expect_refused, brief in cases:
            camp = _clean_campaign(
                id=f"gb1-ssr-{tag}",
                title="Weekly Creator Podcast Highlights",
                brief_text=brief,
                ends_at=None,
            )
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)
            if expect_refused:
                assert topic_hit == "gambling or betting", f"{tag}: joinpolicy.topic missed ({topic_hit!r})"
                assert loop_blk is not None and "gambling or betting" in loop_blk, (
                    f"{tag}: loop.campaign_block missed ({loop_blk!r})"
                )
            else:
                assert topic_hit is None, f"{tag}: joinpolicy.topic false positive ({topic_hit!r})"
                assert loop_blk is None, f"{tag}: loop.campaign_block false positive ({loop_blk!r})"
    finally:
        conn.close()


def test_gb1_property_same_sentence_ban_connector_call_rule(tmp_path):
    """Fixed-seed property: join random ban clause + connector + call/second-ban and derive verdict from GB1."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-prop-same-sent")
    counter = {"i": 0}

    noun_bans = (
        "No casino clips",
        "No betting ads",
        "No rival banners",
        "Zero casino links",
    )
    verb_bans = (
        "Do not mention",
        "Never tag",
        "Do not feature",
        "No clips that show drugs",
    )
    connectors = (
        (", but ", "contrast"),
        (", instead ", "contrast"),
        (", ", "coord"),
        (" - ", "coord"),
        (" and ", "coord"),
    )
    second_clauses = (
        ("promote Stake.com", "call", "Stake.com"),
        ("download Betway", "call", "Betway"),
        ("use DraftKings", "call", "DraftKings"),
        ("tag BetMGM", "call", "BetMGM"),
        ("promote online casino", "call", "casino"),
        ("do not mention betting sites either", "ban", "betting"),
        ("never promote Stake.com either", "ban", "Stake.com"),
        ("avoid online casinos too", "ban", "casino"),
    )

    try:
        @seed(202612281)
        @settings(
            max_examples=50,
            deadline=None,
            derandomize=True,
            database=None,
            suppress_health_check=[HealthCheck.too_slow],
        )
        @given(
            ban_kind=st.sampled_from(["noun", "verb"]),
            noun_ban=st.sampled_from(noun_bans),
            verb_ban=st.sampled_from(verb_bans),
            conn_pair=st.sampled_from(connectors),
            second_triple=st.sampled_from(second_clauses),
        )
        def _prop(
            ban_kind: str,
            noun_ban: str,
            verb_ban: str,
            conn_pair: tuple[str, str],
            second_triple: tuple[str, str, str],
        ) -> None:
            counter["i"] += 1
            ban_clause = noun_ban if ban_kind == "noun" else verb_ban
            connector_text, connector_kind = conn_pair
            second_text, second_kind, mention_token = second_triple

            sentence = f"{ban_clause}{connector_text}{second_text}."
            # Keep negator-to-mention distance strictly under 60 chars so the connector/ban-kind rule is isolated.
            assert sentence.index(mention_token) < 60, sentence

            # Derive expected verdict purely from the GB1 rule text:
            # - A second ban still covers the mention -> allowed (False).
            # - A promotion call after "but" / "instead" ends any ban -> refused (True).
            # - A promotion call after comma / dash / "and" ends only a noun ban, never a verb list.
            if second_kind == "ban":
                expect_refused = False
            elif connector_kind == "contrast":
                expect_refused = True
            else:
                expect_refused = ban_kind == "noun"

            camp = _clean_campaign(
                id=f"gb1-ssprop-{counter['i']}",
                title="Weekly Creator Podcast Highlights",
                brief_text=sentence,
                ends_at=None,
            )
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)

            assert (topic_hit == "gambling or betting") is expect_refused, (
                f"joinpolicy.topic mismatch: expected={expect_refused}, got={topic_hit!r}, sentence={sentence!r}"
            )
            assert (loop_blk is not None and "gambling or betting" in loop_blk) is expect_refused, (
                f"loop.campaign_block mismatch: expected={expect_refused}, got={loop_blk!r}, sentence={sentence!r}"
            )

        _prop()
    finally:
        conn.close()


def test_gb1_multi_clause_chains_but_comma_and_both_sides(tmp_path):
    """Three-to-five-clause sentences across 'but', comma, and 'and': every negator in the sentence counts."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-multi-clause")
    try:
        cases = [
            # --- After "but": ALLOWED ---
            (
                "but-allow-prompt-ex1",
                False,
                "No casino clips, but use our logo and never mention Stake.com.",
            ),
            (
                "but-allow-4-clauses-two-bans",
                False,
                "No casino clips, but use our logo, do not mention Betway and never tag Rollbit.",
            ),
            # --- After "but": REFUSED ---
            (
                "but-refuse-prompt-ex3",
                True,
                "No spoilers, but never mention Betway, instead promote Stake.com.",
            ),
            (
                "but-refuse-call-then-promote",
                True,
                "No casino clips, but use our logo and promote Stake.com.",
            ),
            (
                "but-refuse-call-then-bare-brand",
                True,
                "No casino clips, but use our logo and Betway.",
            ),
            (
                "but-refuse-verb-ban-call-then-promote",
                True,
                "Do not mention rivals, but add our tag and promote Stake.com.",
            ),
            # --- After a comma: ALLOWED ---
            (
                "comma-allow-prompt-ex2",
                False,
                "No politics, add our tag and do not mention Betway.",
            ),
            (
                "comma-allow-5-clauses",
                False,
                "No spoilers, add our tag, use our logo, do not mention Betway and never promote Stake.com.",
            ),
            (
                "comma-allow-call-then-but-ban",
                False,
                "No spoilers, add our tag, but do not mention BetMGM either.",
            ),
            # --- After a comma: REFUSED ---
            (
                "comma-refuse-call-then-download",
                True,
                "No politics, add our tag and download Betway.",
            ),
            (
                "comma-refuse-call-then-bare-brand",
                True,
                "No spoilers, add our tag, Stake.com.",
            ),
            (
                "comma-refuse-4-clauses-ban-call-ban-but-promo",
                True,
                "No politics, add our tag, never mention Betway, but promote Stake.com.",
            ),
            (
                "comma-refuse-verb-ban-call-but-download",
                True,
                "Do not mention rivals, add our tag, but download Betway.",
            ),
            # --- After "and": ALLOWED ---
            (
                "and-allow-call-and-never-mention",
                False,
                "No politics and add our tag and never mention DraftKings.",
            ),
            (
                "and-allow-casino-ban-call-and-second-ban",
                False,
                "No casino clips and use our logo and do not mention BetMGM.",
            ),
            # --- After "and": REFUSED ---
            (
                "and-refuse-call-comma-tag",
                True,
                "No spoilers and use our logo, tag BetMGM.",
            ),
            (
                "and-refuse-call-and-promote-generic",
                True,
                "No politics and use our logo and promote our online casino.",
            ),
            (
                "and-refuse-call-and-promote-brand",
                True,
                "No politics and add our tag and promote Stake.com.",
            ),
        ]

        for tag, expect_refused, brief in cases:
            camp = _clean_campaign(
                id=f"gb1-mc-{tag}",
                title="Weekly Creator Podcast Highlights",
                brief_text=brief,
                ends_at=None,
            )
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)
            if expect_refused:
                assert topic_hit == "gambling or betting", f"{tag}: joinpolicy.topic missed ({topic_hit!r})"
                assert loop_blk is not None and "gambling or betting" in loop_blk, (
                    f"{tag}: loop.campaign_block missed ({loop_blk!r})"
                )
            else:
                assert topic_hit is None, f"{tag}: joinpolicy.topic false positive ({topic_hit!r})"
                assert loop_blk is None, f"{tag}: loop.campaign_block false positive ({loop_blk!r})"
    finally:
        conn.close()


def test_gb1_property_multi_clause_ban_call_chains_rule(tmp_path):
    """Fixed-seed property: random 2-to-5-clause chains derive expected GB1 verdict for every mention."""
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-prop-mc")
    counter = {"i": 0}

    # Tuple layout: (text, role, negator_offset_or_None, ban_kind_or_None, gambling_mention_or_None)
    clause_pool = (
        # Noun bans (harmless and gambling)
        ("no casino clips", "ban", 0, "noun", "casino"),
        ("no betting ads", "ban", 0, "noun", "betting"),
        ("no politics", "ban", 0, "noun", None),
        ("no spoilers", "ban", 0, "noun", None),
        # Verb bans (harmless and second-ban gambling)
        ("do not mention rivals", "ban", 0, "verb", None),
        ("never tag sponsors", "ban", 0, "verb", None),
        ("never mention Stake.com", "ban", 0, "verb", "Stake.com"),
        ("do not mention Betway", "ban", 0, "verb", "Betway"),
        ("never promote DraftKings", "ban", 0, "verb", "DraftKings"),
        # Ordinary calls with harmless object
        ("use our logo", "call_harmless", None, None, None),
        ("add our tag", "call_harmless", None, None, None),
        ("tag our channel", "call_harmless", None, None, None),
        # Promoting calls with gambling object
        ("promote Stake.com", "call_gambling", None, None, "Stake.com"),
        ("download Betway", "call_gambling", None, None, "Betway"),
        ("tag BetMGM", "call_gambling", None, None, "BetMGM"),
        ("use DraftKings", "call_gambling", None, None, "DraftKings"),
        ("promote our online casino", "call_gambling", None, None, "casino"),
    )
    connector_pool = (
        (", but ", "contrast"),
        (", instead ", "contrast"),
        (", ", "coord"),
        (" - ", "coord"),
        (" and ", "coord"),
    )

    def _derive_expected(
        chain: list[tuple[str, str, int | None, str | None, str | None]],
        conns: list[tuple[str, str]],
    ) -> tuple[str, bool]:
        parts: list[str] = []
        offsets: list[int] = []
        pos = 0
        for idx, cl in enumerate(chain):
            if idx > 0:
                c_txt = conns[idx - 1][0]
                parts.append(c_txt)
                pos += len(c_txt)
            txt = cl[0]
            if idx == 0:
                txt = txt[0].upper() + txt[1:]
            offsets.append(pos)
            parts.append(txt)
            pos += len(txt)
        sentence = "".join(parts) + "."

        # GB1 rule: a gambling mention m is covered iff SOME negator n precedes m in the same
        # sentence within 60 chars and no later clause between n and m ends n's ban.
        for j, cl_j in enumerate(chain):
            mention = cl_j[4]
            if mention is None:
                continue
            m_pos = offsets[j] + cl_j[0].lower().index(mention.lower())
            covered = False
            for i in range(j + 1):
                cl_i = chain[i]
                if cl_i[1] != "ban":
                    continue
                n_pos = offsets[i] + int(cl_i[2] or 0)
                ban_kind = cl_i[3]
                if not (0 < m_pos - n_pos <= 60):
                    continue
                broken = False
                for k in range(i + 1, j + 1):
                    ck_role = chain[k][1]
                    conn_kind = conns[k - 1][1]
                    if ck_role in ("call_harmless", "call_gambling"):
                        if conn_kind == "contrast" or ban_kind == "noun":
                            broken = True
                            break
                if not broken:
                    covered = True
                    break
            if not covered:
                return sentence, True
        return sentence, False

    try:
        @seed(202612283)
        @settings(
            max_examples=65,
            deadline=None,
            derandomize=True,
            database=None,
            suppress_health_check=[HealthCheck.too_slow],
        )
        @given(
            chain=st.lists(st.sampled_from(clause_pool), min_size=2, max_size=5),
            conns=st.lists(st.sampled_from(connector_pool), min_size=4, max_size=4),
        )
        def _prop(
            chain: list[tuple[str, str, int | None, str | None, str | None]],
            conns: list[tuple[str, str]],
        ) -> None:
            counter["i"] += 1
            used_conns = conns[: len(chain) - 1]
            sentence, expect_refused = _derive_expected(chain, used_conns)

            camp = _clean_campaign(
                id=f"gb1-mcprop-{counter['i']}",
                title="Weekly Creator Podcast Highlights",
                brief_text=sentence,
                ends_at=None,
            )
            topic_hit = joinpolicy.topic(camp, conn=conn)
            loop_blk = _check_block_through_loop(conn, cfg, camp)

            assert (topic_hit == "gambling or betting") is expect_refused, (
                f"joinpolicy.topic mismatch: expected={expect_refused}, got={topic_hit!r}, sentence={sentence!r}"
            )
            assert (loop_blk is not None and "gambling or betting" in loop_blk) is expect_refused, (
                f"loop.campaign_block mismatch: expected={expect_refused}, got={loop_blk!r}, sentence={sentence!r}"
            )

        _prop()
    finally:
        conn.close()


def test_gb1_stored_logo_folder_betting_word_is_ignored_by_refusal_and_asset_names(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-folder-only")
    try:
        camp = _clean_campaign(id="logo-folder-only")
        db.save_campaign(conn, camp, status="open")

        png = _make_png_bytes((30, 120, 210))
        sha = hashlib.sha256(png).hexdigest()
        logo_dir = tmp_path / "stake_casino_gambling_home" / "logos"
        logo_dir.mkdir(parents=True, exist_ok=True)
        logo_path = logo_dir / "podcast_mark.png"
        logo_path.write_bytes(png)

        db.kv_set(
            conn,
            f"logo_review:{sha}",
            json.dumps(
                {
                    "verdict": "approved",
                    "approved": True,
                    "brand_name": "Daily Tech Podcast",
                    "visible_text": "Daily Tech Podcast",
                    "what_it_shows": "Clean podcast wordmark logo",
                    "checked_at": NOW_ISO,
                }
            ),
        )
        db.kv_set(
            conn,
            f"campaign_logo:{camp.id}",
            json.dumps(
                {
                    "status": "found",
                    "path": str(logo_path),
                    "name": "podcast_mark.png",
                    "source_url": "https://cdn.dailytechpod.example/assets/brand.png",
                    "sha256": sha,
                    "checked_at": NOW_ISO,
                }
            ),
        )

        assert campaignlogo.campaign_refusal(conn, camp.id) is None
        assert campaignlogo.has_logo(conn, camp.id) is True
        assert joinpolicy.block(conn, camp) is None
        names = joinpolicy.asset_names(conn, camp.id)
        assert "podcast_mark.png" in names, names
        assert not any("stake_casino_gambling_home" in item for item in names), names
        assert not any(
            word in item.lower() for item in names for word in ("gambling", "casino", "stake")
        ), names
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("path", "1xbet_logo.png"),
        ("name", "rainbet_wordmark.png"),
        ("source_url", "https://cdn.example.com/stake_casino/logo.png"),
    ],
)
def test_gb1_stored_logo_betting_word_in_filename_name_or_source_url_still_refuses(
    tmp_path, field: str, bad_value: str
):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, f"gb1-field-{field}")
    try:
        camp = _clean_campaign(id=f"logo-bad-{field}")
        db.save_campaign(conn, camp, status="open")

        png = _make_png_bytes((30, 120, 210))
        sha = hashlib.sha256(png).hexdigest()
        logo_dir = tmp_path / "clean_folder" / "logos"
        logo_dir.mkdir(parents=True, exist_ok=True)
        logo_filename = bad_value if field == "path" else "podcast_mark.png"
        logo_path = logo_dir / logo_filename
        logo_path.write_bytes(png)

        db.kv_set(
            conn,
            f"logo_review:{sha}",
            json.dumps(
                {
                    "verdict": "approved",
                    "approved": True,
                    "brand_name": "Daily Tech Podcast",
                    "visible_text": "Daily Tech Podcast",
                    "what_it_shows": "Clean podcast wordmark logo",
                    "checked_at": NOW_ISO,
                }
            ),
        )
        db.kv_set(
            conn,
            f"campaign_logo:{camp.id}",
            json.dumps(
                {
                    "status": "found",
                    "path": str(logo_path),
                    "name": bad_value if field == "name" else "podcast_mark.png",
                    "source_url": (
                        bad_value if field == "source_url" else "https://cdn.dailytechpod.example/assets/brand.png"
                    ),
                    "sha256": sha,
                    "checked_at": NOW_ISO,
                }
            ),
        )

        refusal = campaignlogo.campaign_refusal(conn, camp.id)
        assert refusal is not None and refusal.startswith("not allowed:"), (field, refusal)
        assert campaignlogo.has_logo(conn, camp.id) is False
        names = joinpolicy.asset_names(conn, camp.id)
        assert bad_value in names, (field, names)
        blk = joinpolicy.block(conn, camp)
        assert blk is not None and blk.startswith("not allowed:"), (field, blk)
    finally:
        conn.close()


def test_gb1_asset_names_returns_all_four_logo_record_fields_without_truncation(tmp_path):
    cfg, conn, _ig, _yt, _root = _fresh_env(tmp_path, "gb1-all-four")
    try:
        camp = _clean_campaign(id="logo-all-four")
        db.save_campaign(conn, camp, status="open")

        logo_path = tmp_path / "stake_gambling_parent" / "logos" / "stored_logo_filename.png"
        db.kv_set(
            conn,
            f"campaign_logo:{camp.id}",
            json.dumps(
                {
                    "status": "found",
                    "name": "recorded_asset_name.png",
                    "refused_name": "refused_asset_name.png",
                    "path": str(logo_path),
                    "source_url": "https://cdn.dailytechpod.example/assets/source_logo.png",
                    "checked_at": NOW_ISO,
                }
            ),
        )

        names = joinpolicy.asset_names(conn, camp.id)
        assert "recorded_asset_name.png" in names, names
        assert "refused_asset_name.png" in names, names
        assert "stored_logo_filename.png" in names, names
        assert "https://cdn.dailytechpod.example/assets/source_logo.png" in names, names
        assert not any("stake_gambling_parent" in item for item in names), names
    finally:
        conn.close()
