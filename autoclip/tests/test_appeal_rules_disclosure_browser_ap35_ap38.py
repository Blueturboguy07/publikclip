"""Independent blind rule tests for AP35 (saved post disclosure) and AP38 (shared browser opener)."""
from __future__ import annotations

import json
import random
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import appeal, db, exactcaption, post as post_mod
from autoclip.config import Config, load as load_cfg
from autoclip.post import browser as browser_mod
from autoclip.types import Campaign


NOW = datetime(2026, 12, 28, 3, 55, 0, tzinfo=timezone.utc)


def _setup_home(tmp_path: Path) -> Config:
    home = tmp_path / "home"
    data_dir = tmp_path / "data"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    yt_prof = home / "profiles" / "yt_ap35"
    ig_prof = home / "profiles" / "ig_ap35"
    for d in (home, data_dir, cr_prof, yt_prof, ig_prof):
        d.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "accounts": [
            {
                "id": "yt_ap35",
                "platform": "youtube",
                "handle": "@ytap35",
                "channel_id": "UCap351234567890abcd",
                "niche": "gaming",
                "active": True,
                "posting": True,
            },
            {
                "id": "ig_ap35",
                "platform": "instagram",
                "handle": "@igap35",
                "niche": "gaming",
                "active": True,
                "posting": True,
            },
        ],
        "data_dir": str(data_dir),
        "settings": {
            "llm": "gemini",
            "appeals": {"mode": "auto", "record_video": False},
            "marketplace_profile_dir": str(cr_prof),
        },
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(yaml_data, sort_keys=False), encoding="utf-8")
    cfg = load_cfg(home)
    cfg.ensure_dirs()
    return cfg


def _seed_prior_sent(conn: sqlite3.Connection) -> None:
    ts = (NOW - timedelta(days=5)).isoformat()
    conn.execute(
        "INSERT INTO appeals(submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior_35", "camp_prior", "yt_ap35", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_disclosure_rejection(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str,
    platform: str = "youtube",
    clip_caption: str = "Clip stored caption #ad",
    clip_title: str = "Clip stored title #ad",
    clip_hashtags: list[str] | None = None,
    handed_pair: tuple[str, str] | None = None,
    exact_pair: tuple[str, str] | None = None,
    adlabel_state: str | None = None,
) -> str:
    account_id = "yt_ap35" if platform == "youtube" else "ig_ap35"
    camp = Campaign(
        id="camp_35",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_35",
        title="Disclosure Campaign",
        cpm_by_platform={platform: 3.0},
        brief_text="Include paid promotion disclosure #ad.",
        score_factors={"inputs": {"org_verified": False}},
        status="joined",
        platforms=[platform],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{sub_id}"
    idem_key = f"idem-{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (
            clip_id,
            "camp_35",
            f"{clip_id}.mp4",
            json.dumps(
                {
                    "caption": clip_caption,
                    "title": clip_title,
                    "hashtags": list(clip_hashtags if clip_hashtags is not None else ["#ad"]),
                }
            ),
            "posted",
        ),
    )
    post_url = (
        f"https://www.youtube.com/shorts/D35{sub_id[-7:]:0<7}"
        if platform == "youtube"
        else f"https://www.instagram.com/reel/D35{sub_id[-7:]:0<7}/"
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, account_id, platform, idem_key, post_url, "published", (NOW - timedelta(days=4)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            sub_id,
            f"35{sub_id[-6:]:0<6}-1111-2222-3333-444455556666",
            post_id,
            "camp_35",
            "submitted",
            "rejected",
            "Missing paid promotion disclosure (#ad)",
            (NOW - timedelta(days=2)).isoformat(),
        ),
    )
    if handed_pair is not None:
        db.kv_set(conn, f"{post_mod.HANDED_PREFIX}{idem_key}", json.dumps([handed_pair[0], handed_pair[1]]))
    if exact_pair is not None:
        db.kv_set(conn, f"{exactcaption.KEY_PREFIX}{clip_id}", json.dumps([exact_pair[0], exact_pair[1]]))
    if adlabel_state is not None:
        db.kv_set(conn, f"adlabel:{platform}:{idem_key}", adlabel_state)
    conn.commit()
    return idem_key


def _gather_for(conn: sqlite3.Connection, cfg: Config, sub_id: str) -> dict[str, Any]:
    appeal.discover_rejections(conn, cfg, now=NOW)
    return appeal.gather_evidence(
        conn,
        cfg,
        sub_id,
        now=NOW,
        metrics_reader=lambda *_a, **_k: {"views": 18000, "likes": 150, "comments": 9},
        studio_reader=lambda *_a, **_k: {
            "views": 18000,
            "engaged_views": 9500,
            "stayed_to_watch_pct": 72.0,
            "avg_view_duration_s": 21,
            "organic_share_pct": 90.0,
            "external_plus_direct_pct": 2.0,
            "traffic_sources": {"shorts_feed": 90.0, "external": 2.0},
        },
        all_clips_studio_reader=lambda *_a, **_k: [],
        recorder=lambda *_a, **_k: None,
    )


# ---------------------------------------------------------------------------
# AP35: Saved post caption/title pair truth vs clip fallback & platform scope
# ---------------------------------------------------------------------------
def test_ap35_blank_saved_pair_blocks_clip_fallback_and_yields_do_not_appeal(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        # Clip stored fields and hashtags BOTH have #ad, AND exact_caption has #ad,
        # but the saved handed post pair is BLANK ["", ""]!
        _seed_disclosure_rejection(
            conn,
            cfg,
            sub_id="sub_blank_pair",
            platform="youtube",
            clip_caption="Stored clip #ad",
            clip_title="Stored title #ad",
            clip_hashtags=["#ad", "#sponsored"],
            handed_pair=("", ""),
            exact_pair=("Exact caption #ad", "Exact title #ad"),
            adlabel_state=None,
        )
        out = _gather_for(conn, cfg, "sub_blank_pair")
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_blank_pair'").fetchone())
        assert row["verdict"] == "do_not_appeal", (
            f"AP35 violated: blank saved post pair fell back to clip/exact fields and gave verdict={row['verdict']!r}"
        )
        # Verdict, field draft, and full letter must agree (no claim that #ad was present)
        assert not (row["draft"] or "").strip() or "#ad" not in (row["draft"] or "").lower()
        ev_doc = json.loads((Path(out["evidence_dir"]) / "evidence.json").read_text(encoding="utf-8"))
        ev = ev_doc.get("evidence") or {}
        letter = str(ev.get("full_letter") or "")
        assert "includes #ad" not in letter.lower()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "platform,handed_pair,adlabel_state,expect_strong",
    [
        # YouTube uses saved title for disclosure
        ("youtube", ("", 'Clutch highlight #ad "official"'), None, True),
        # Instagram does NOT use saved title for disclosure
        ("instagram", ("", "Clutch highlight #ad"), None, False),
        # Instagram uses saved caption for disclosure
        ("instagram", ("Clutch highlight #sponsored 🔥", ""), None, True),
        # Confirmed YouTube platform label proves disclosure even with blank saved pair (DL2/DL3)
        ("youtube", ("", ""), "confirmed", True),
        # Instagram has no supported platform switch (DL2), so a kv entry does not fabricate disclosure
        ("instagram", ("", ""), "confirmed", False),
        # Unconfirmed platform label does NOT prove disclosure
        ("youtube", ("", ""), "pending", False),
        ("instagram", ("", ""), "failed", False),
    ],
)
def test_ap35_saved_pair_platform_title_rule_and_confirmed_platform_label(
    tmp_path: Path,
    platform: str,
    handed_pair: tuple[str, str],
    adlabel_state: str | None,
    expect_strong: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        sub_id = f"sub_{platform}_{expect_strong}"
        _seed_disclosure_rejection(
            conn,
            cfg,
            sub_id=sub_id,
            platform=platform,
            clip_caption="Clip has #ad",
            clip_title="Clip title #ad",
            clip_hashtags=["#ad"],
            handed_pair=handed_pair,
            adlabel_state=adlabel_state,
        )
        out = _gather_for(conn, cfg, sub_id)
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
        if expect_strong:
            assert row["verdict"] == "strong", f"Expected strong for {platform} pair={handed_pair} label={adlabel_state}, got {row['verdict']!r}"
            assert (row["draft"] or "").strip()
            ev_doc = json.loads((Path(out["evidence_dir"]) / "evidence.json").read_text(encoding="utf-8"))
            letter = str((ev_doc.get("evidence") or {}).get("full_letter") or "")
            assert letter.strip()
        else:
            assert row["verdict"] == "do_not_appeal", (
                f"Expected do_not_appeal for {platform} pair={handed_pair} label={adlabel_state}, got {row['verdict']!r}"
            )
    finally:
        conn.close()


def test_ap35_no_saved_pair_falls_back_to_exact_caption_and_stored_clip(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        # Fallback 1: exact_caption present, clip lacks #ad -> strong
        _seed_disclosure_rejection(
            conn,
            cfg,
            sub_id="sub_fb_exact",
            platform="youtube",
            clip_caption="No tag here",
            clip_title="No tag",
            clip_hashtags=[],
            handed_pair=None,
            exact_pair=("Exact fallback caption #ad", "Exact title"),
        )
        _gather_for(conn, cfg, "sub_fb_exact")
        row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_fb_exact'").fetchone())
        assert row1["verdict"] == "strong"

        # Fallback 2: neither saved pair nor exact_caption -> stored clip #ad applies -> strong
        _seed_disclosure_rejection(
            conn,
            cfg,
            sub_id="sub_fb_clip",
            platform="youtube",
            clip_caption="Stored clip #ad",
            clip_title="Stored title",
            clip_hashtags=["#ad"],
            handed_pair=None,
            exact_pair=None,
        )
        _gather_for(conn, cfg, "sub_fb_clip")
        row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_fb_clip'").fetchone())
        assert row2["verdict"] == "strong"
    finally:
        conn.close()


def test_ap35_stale_queued_disclosure_appeal_refused_before_browser_and_returned_to_pending_evidence(
    tmp_path: Path,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        # First gather with #ad so a strong disclosure appeal + draft + PDF are queued
        idem_key = _seed_disclosure_rejection(
            conn,
            cfg,
            sub_id="sub_stale35",
            platform="youtube",
            clip_caption="No tag",
            clip_title="No tag",
            clip_hashtags=[],
            handed_pair=("Post had #ad disclosure", "Title"),
        )
        _gather_for(conn, cfg, "sub_stale35")
        pre = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_stale35'").fetchone())
        assert pre["verdict"] == "strong"
        assert pre["state"] in ("ready", "needs_review")

        # Now saved post evidence changes to blank pair with NO disclosure (conflict with queued strong appeal!)
        db.kv_set(conn, f"{post_mod.HANDED_PREFIX}{idem_key}", json.dumps(["No tag at all", "Plain title"]))
        conn.commit()

        sender_called = False

        def forbid_sender(*_a, **_k):
            nonlocal sender_called
            sender_called = True
            return {"ok": True, "clicked": True, "confirmed": True}

        res = appeal.send_appeal(conn, cfg, "sub_stale35", now=NOW + timedelta(minutes=10), sender=forbid_sender)
        assert res["ok"] is False, f"AP35 violated: stale disclosure appeal was not refused: {res}"
        assert sender_called is False, "AP35 violated: browser/sender opened for stale disclosure appeal!"
        assert res.get("reason") == "stale_disclosure", f"Expected reason='stale_disclosure', got {res}"

        post_row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_stale35'").fetchone())
        assert post_row["state"] == "pending_evidence", (
            f"AP35 requires stale disclosure appeal returned to pending_evidence, got {post_row['state']!r}"
        )
        assert post_row["send_attempted_at"] is None
        assert post_row["sent_at"] is None
    finally:
        conn.close()


def test_ap35_seeded_disclosure_truth(tmp_path: Path) -> None:
    rng = random.Random(3520261228)
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        for i in range(10):
            platform = rng.choice(["youtube", "instagram"])
            has_handed = rng.choice([True, False])
            cap_has_ad = rng.choice([True, False])
            title_has_ad = rng.choice([True, False])
            clip_has_ad = rng.choice([True, False])
            label_confirmed = rng.choice([True, False])

            handed_pair = (
                ("Caption #ad" if cap_has_ad else "Plain caption", "Title #ad" if title_has_ad else "Plain title")
                if has_handed
                else None
            )
            sub_id = f"sub_s35_{i}"
            _seed_disclosure_rejection(
                conn,
                cfg,
                sub_id=sub_id,
                platform=platform,
                clip_caption="Clip #ad" if clip_has_ad else "Clip plain",
                clip_title="Clip title",
                clip_hashtags=["#ad"] if clip_has_ad else [],
                handed_pair=handed_pair,
                adlabel_state="confirmed" if label_confirmed else None,
            )
            _gather_for(conn, cfg, sub_id)
            row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())

            # Independent AP35 + DL2 truth formula (only YouTube has a supported platform label)
            has_supported_label = label_confirmed and platform == "youtube"
            if has_handed:
                text_disclosed = cap_has_ad or (platform == "youtube" and title_has_ad)
                expected_disclosed = text_disclosed or has_supported_label
            else:
                expected_disclosed = clip_has_ad or has_supported_label

            expected_verdict = "strong" if expected_disclosed else "do_not_appeal"
            assert row["verdict"] == expected_verdict, (
                f"Seeded AP35 mismatch i={i} platform={platform} handed={handed_pair} clip_ad={clip_has_ad} "
                f"label={label_confirmed}: expected {expected_verdict}, got {row['verdict']}"
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AP38: Shared browser opener (post.browser.open_profile + resolve_browser)
# ---------------------------------------------------------------------------
def test_ap38_appeal_sender_uses_shared_open_profile_and_stops_when_no_supported_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        camp = Campaign(
            id="camp_38",
            source="contentrewards",
            url="https://contentrewards.com/c/camp_38",
            title="Browser Opener Campaign",
            cpm_by_platform={"youtube": 3.0},
            brief_text="Post gameplay highlights.",
            score_factors={"inputs": {"org_verified": False}},
            status="joined",
            platforms=["youtube"],
        )
        db.upsert_campaign(conn, camp)
        conn.execute(
            "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
            ("clip_38", "camp_38", "clip_38.mp4", json.dumps({"caption": "Clutch #ad", "title": "Clutch"}), "posted"),
        )
        cur = conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("clip_38", "yt_ap35", "youtube", "idem-38", "https://www.youtube.com/shorts/Br381234567", "published", (NOW - timedelta(days=4)).isoformat()),
        )
        post_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("sub_38", "38383838-1111-2222-3333-444455556666", post_id, "camp_38", "submitted", "rejected", "Suspected botted views", (NOW - timedelta(days=2)).isoformat()),
        )
        ev_dir = cfg.appeals_dir / "sub_38"
        ev_dir.mkdir(parents=True, exist_ok=True)
        pdf = ev_dir / "studio_proof.pdf"
        pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
        (ev_dir / "evidence.json").write_text(
            json.dumps(
                {
                    "evidence": {
                        "submission": {"category": "engagement", "platform": "youtube"},
                        "studio_analytics": {
                            "views": 29400,
                            "engaged_views": 14700,
                            "stayed_to_watch_pct": 74.3,
                            "avg_view_duration_s": 22,
                            "organic_share_pct": 94.2,
                            "external_plus_direct_pct": 1.2,
                            "traffic_sources": {"shorts_feed": 94.2, "external": 0.8},
                        },
                        "clip": {"caption": "Clutch #ad", "title": "Clutch", "hashtags": ["#ad"], "paid_label": False},
                    }
                }
            ),
            encoding="utf-8",
        )
        files = [{"kind": "studio_pdf", "path": str(pdf), "size_bytes": pdf.stat().st_size, "mime": "application/pdf"}]
        conn.execute(
            "INSERT INTO appeals("
            "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
            "rejection_note, category, rejected_at, deadline_at, org_verified, state, verdict, "
            "reasons_json, draft, draft_revision, evidence_dir, files_json, organic_proven, created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "sub_38",
                "38383838-1111-2222-3333-444455556666",
                post_id,
                "camp_38",
                "yt_ap35",
                "youtube",
                "Clutch Highlight",
                "Suspected botted views",
                "engagement",
                (NOW - timedelta(days=2)).isoformat(),
                (NOW + timedelta(days=28)).isoformat(),
                0,
                "ready",
                "strong",
                json.dumps(["Studio shows 94.2% organic traffic."]),
                "Organic Shorts views at 94.2%. Proof attached.",
                1,
                str(ev_dir),
                json.dumps(files),
                1,
                (NOW - timedelta(days=2)).isoformat(),
                (NOW - timedelta(days=2)).isoformat(),
            ),
        )
        conn.commit()

        # 1. With no supported browser (resolve_browser returns None), no appeal form is opened
        monkeypatch.setattr(browser_mod, "resolve_browser", lambda: None)
        res_none = appeal.send_appeal(conn, cfg, "sub_38", now=NOW)
        assert res_none["ok"] is False, f"AP38 violated: send succeeded with no supported browser: {res_none}"
        row_none = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_38'").fetchone())
        assert row_none["send_attempted_at"] is None
        assert row_none["sent_at"] is None

        # 2. Verify send_appeal routes through post.browser.open_profile with the configured CR profile dir
        open_calls: list[Path] = []
        expected_prof = Path(cfg.settings["marketplace_profile_dir"]).resolve()

        @contextmanager
        def spy_open_profile(profile_dir, **kwargs):
            open_calls.append(Path(profile_dir).resolve())
            raise RuntimeError("profile_open_observed")
            yield  # pragma: no cover

        monkeypatch.setattr(browser_mod, "open_profile", spy_open_profile)
        res_spy = appeal.send_appeal(conn, cfg, "sub_38", now=NOW + timedelta(minutes=2))
        assert res_spy["ok"] is False
        assert open_calls == [expected_prof], (
            f"AP38 violated: appeal sender did not open configured profile {expected_prof} via post.browser.open_profile; got {open_calls}"
        )
        row_spy = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_38'").fetchone())
        assert row_spy["send_attempted_at"] is None
        assert row_spy["sent_at"] is None
    finally:
        conn.close()
