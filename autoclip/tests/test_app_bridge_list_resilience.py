"""List-reading resilience tests across all bridge verbs and janitor (written from docs/INVARIANTS.md).

With many rows where some are broken (corrupt JSON, non-dict JSON []/null, empty/folder/unreadable
paths, bad timestamps, bad metrics/submissions, bad ingest.json) and placed first, middle, or last,
verifies one broken row never crashes, hides, or changes valid rows (compared against a clean baseline)
across:
- accounts (verb_status accounts[] and desk.accounts[])
- clips (verb_status desk.stored_clips[])
- posts (verb_status desk.posts[] and desk.recent_posts[])
- schedule (verb_status desk.post_plan[])
- campaigns (verb_status desk.campaigns[] + AD26/AD27 errors)
- janitor (janitor.sweep across mixed valid/broken jobs, clips, sources, posts)
"""
from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from ab_editable_kit import (
    NOW,
    seed_clip_row,
    seed_job_folder,
)
from conftest import make_campaign


def _write_blob(path: Path, size: int = 2048) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"X" * size)
    return path


def _set_tree_mtime(root: Path, ts: float) -> None:
    for p in sorted(root.rglob("*"), reverse=True):
        os.utime(p, (ts, ts))
    os.utime(root, (ts, ts))


def _seed_multi_account_home(home: Path, pk: Path, *, keep_editable: bool = True, editable_max_gb: float = 50.0):
    from autoclip import config

    home.mkdir(parents=True, exist_ok=True)
    pk.mkdir(parents=True, exist_ok=True)
    doc = {
        "settings": {
            "publikclip_home": str(pk),
            "clips": {"keep_editable": keep_editable, "editable_max_gb": editable_max_gb},
            "schedule": {"max_posts_per_day_per_account": 3},
        },
        "accounts": [
            {
                "id": "acct_ig",
                "platform": "instagram",
                "handle": "alpha_ig",
                "niche": "podcasts",
                "profile_dir": "profiles/acct_ig",
                "active": True,
                "posting": True,
                "active_hours": "00:00-23:59",
                "created_at": "2026-11-01",
            },
            {
                "id": "acct_yt",
                "platform": "youtube",
                "handle": "beta_yt",
                "niche": "podcasts",
                "profile_dir": "profiles/acct_yt",
                "active": True,
                "posting": True,
                "active_hours": "00:00-23:59",
                "created_at": "2026-11-01",
            },
            {
                "id": "acct_tt",
                "platform": "tiktok",
                "handle": "gamma_tt",
                "niche": "podcasts",
                "profile_dir": "profiles/acct_tt",
                "active": True,
                "posting": False,
                "active_hours": "00:00-23:59",
                "created_at": "2026-11-01",
            },
        ],
    }
    (home / "accounts.yaml").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return config.load(home)


def _place_items(valids: list, brokens: list, pos: str) -> list:
    if pos == "clean":
        return list(valids)
    if pos == "first":
        return list(brokens) + list(valids)
    if pos == "middle":
        mid = len(valids) // 2
        return list(valids[:mid]) + list(brokens) + list(valids[mid:])
    if pos == "last":
        return list(valids) + list(brokens)
    raise ValueError(pos)


# ===========================================================================
# 1. Accounts list resilience
# ===========================================================================

@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_accounts_with_broken_kv_posts_and_metrics(tmp_path, broken_pos):
    """AB2 + AD10 + AD26: broken acct_check kv JSON (corrupt / list / null), malformed post rows,
    and broken metrics rows placed first, middle, or last never hide or alter valid accounts."""
    from autoclip import appbridge, db

    def _run(sub: Path, pos: str) -> dict:
        cfg = _seed_multi_account_home(sub / "home", sub / "pk")
        conn = db.connect(cfg)
        try:
            db.save_campaign(conn, make_campaign(id="cr-a1", platforms=["instagram", "youtube", "tiktok"]), status="joined")
            db.kv_set(conn, "appbridge:acct_check:acct_ig", json.dumps({
                "state": "connected", "handle_seen": "alpha_ig", "checked_at": NOW.isoformat(),
            }))
            if pos != "clean":
                db.kv_set(conn, "appbridge:acct_check:acct_yt", "{not valid json")
                db.kv_set(conn, "appbridge:acct_check:acct_tt", json.dumps(["wrong", "type"]))

            src = _write_blob(cfg.sources_dir / "s.mp4")
            c1 = _write_blob(cfg.clips_dir / "c1.mp4")
            c2 = _write_blob(cfg.clips_dir / "c2.mp4")
            seed_clip_row(conn, cfg, clip_id="c1", campaign_id="cr-a1", source_path=src, source_sha="s1", clip_path=c1, status="posted")
            seed_clip_row(conn, cfg, clip_id="c2", campaign_id="cr-a1", source_path=src, source_sha="s1", clip_path=c2, status="posted")

            valid_posts = [
                ("c1", "acct_ig", "instagram", "ik-ig-1", "published", "https://instagram.com/reel/ok1", NOW.isoformat(), 1200),
                ("c2", "acct_yt", "youtube", "ik-yt-1", "published", "https://youtube.com/shorts/ok2", NOW.isoformat(), 3400),
            ]
            broken_posts = [
                ("orphan-clip", "acct_ghost", "instagram", "ik-br-1", "published", None, "not-a-timestamp", -50),
                ("c1", "acct_ig", "instagram", "ik-br-2", "failed", None, "", "bad-views"),
            ]
            for idx, (cid, aid, plat, ik, st_, url, pat, views) in enumerate(_place_items(valid_posts, broken_posts, pos), start=1):
                cur = conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (cid, aid, plat, f"{ik}-{idx}", st_, url, pat),
                )
                pid = cur.lastrowid
                ts_val = "not-a-time" if views == -50 else NOW.isoformat()
                conn.execute(
                    "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,0,0,'t')",
                    (pid, ts_val, views),
                )
            conn.commit()
        finally:
            conn.close()
        return appbridge.verb_status(cfg)

    clean = _run(tmp_path / "clean", "clean")
    messy = _run(tmp_path / "messy", broken_pos)
    assert clean["ok"] is True and messy["ok"] is True

    assert [a["id"] for a in messy["accounts"]] == ["acct_ig", "acct_yt", "acct_tt"]
    by_clean = {a["id"]: a for a in clean["accounts"]}
    by_messy = {a["id"]: a for a in messy["accounts"]}
    for aid in ("acct_ig", "acct_yt", "acct_tt"):
        for k in ("platform", "handle", "state", "active", "posting", "views"):
            assert by_messy[aid][k] == by_clean[aid][k], f"Account {aid}.{k} changed by broken rows ({broken_pos})"

    desk_accts = messy["desk"]["accounts"]
    assert desk_accts is not None
    desk_ids = [a["account"] for a in desk_accts]
    assert desk_ids[:3] == ["acct_ig", "acct_yt", "acct_tt"]
    assert "acct_ghost" in desk_ids
    errs = messy["desk"].get("errors") or []
    assert any("unreadable data: metrics:" in e for e in errs), errs


# ===========================================================================
# 2. Clips list resilience (desk.stored_clips)
# ===========================================================================

@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_stored_clips_with_broken_rows_first_middle_last(tmp_path, broken_pos):
    """AB15 + AD15: broken clip JSON (corrupt / list / null), empty/folder/deleted/unreadable paths,
    and corrupt/non-dict ingest.json placed first, middle, or last never hide or alter valid clips."""
    from autoclip import appbridge, db

    unreadable_paths: list[Path] = []

    def _run(sub: Path, pos: str) -> dict:
        cfg = _seed_multi_account_home(sub / "home", sub / "pk")
        pk = sub / "pk"
        src_ok = _write_blob(cfg.sources_dir / "src_ok.mp4")
        seed_job_folder(pk, "job-ok-1", source_path=src_ok)
        seed_job_folder(pk, "job-ok-2", source_path=src_ok)

        j_bad_ing = seed_job_folder(pk, "job-bad-ing", source_path=src_ok)
        (j_bad_ing / "ingest.json").write_text("{corrupt", encoding="utf-8")
        j_list_ing = seed_job_folder(pk, "job-list-ing", source_path=src_ok)
        (j_list_ing / "ingest.json").write_text("[1, 2]", encoding="utf-8")

        folder_as_clip = cfg.clips_dir / "clip_dir_entry"
        folder_as_clip.mkdir(parents=True, exist_ok=True)
        unreadable_clip = _write_blob(cfg.clips_dir / "clip_unreadable.mp4")
        os.chmod(unreadable_clip, 0o000)
        unreadable_paths.append(unreadable_clip)

        c_v1 = _write_blob(cfg.clips_dir / "c_valid_1.mp4")
        c_v2 = _write_blob(cfg.clips_dir / "c_valid_2.mp4")
        c_v3 = _write_blob(cfg.clips_dir / "c_valid_3.mp4")
        c_bi = _write_blob(cfg.clips_dir / "c_bad_ing.mp4")
        c_li = _write_blob(cfg.clips_dir / "c_list_ing.mp4")

        valid_specs = [
            ("c-valid-1", "ready", c_v1, "job-ok-1", 1, False),
            ("c-valid-2", "excluded", c_v2, "job-ok-2", 2, True),
            ("c-valid-3", "ready", c_v3, None, None, False),
        ]
        broken_specs = [
            ("c-bad-json", "raw_bad_json"),
            ("c-list-json", "raw_list_json"),
            ("c-null-json", "raw_null_json"),
            ("c-empty-path", "raw_empty_path"),
            ("c-folder-path", "raw_folder_path"),
            ("c-unreadable", "raw_unreadable"),
            ("c-bad-ingest", "raw_bad_ingest"),
            ("c-list-ingest", "raw_list_ingest"),
        ]

        conn = db.connect(cfg)
        try:
            db.save_campaign(conn, make_campaign(id="cr-cl", platforms=["instagram", "youtube"]), status="joined")
            for item in _place_items(valid_specs, broken_specs, pos):
                if len(item) == 6:
                    cid, st_, cp, jid, cidx, held = item
                    seed_clip_row(
                        conn, cfg, clip_id=cid, campaign_id="cr-cl",
                        source_path=src_ok, source_sha="sha-cl", clip_path=cp,
                        job_id=jid, clip_index=cidx, status=st_, held=held,
                    )
                else:
                    cid, bkind = item
                    if bkind == "raw_bad_json":
                        conn.execute(
                            "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (cid, "cr-cl", "sha-cl", str(c_v1), "ready", 50.0, "{not valid json", NOW.isoformat()),
                        )
                    elif bkind == "raw_list_json":
                        conn.execute(
                            "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (cid, "cr-cl", "sha-cl", str(c_v1), "ready", 50.0, "[1, 2, 3]", NOW.isoformat()),
                        )
                    elif bkind == "raw_null_json":
                        conn.execute(
                            "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (cid, "cr-cl", "sha-cl", str(c_v1), "ready", 50.0, "null", NOW.isoformat()),
                        )
                    elif bkind == "raw_empty_path":
                        conn.execute(
                            "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (cid, "cr-cl", "sha-cl", "", "ready", 50.0, json.dumps({"id": cid, "path": ""}), NOW.isoformat()),
                        )
                    elif bkind == "raw_folder_path":
                        conn.execute(
                            "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (cid, "cr-cl", "sha-cl", str(folder_as_clip), "ready", 50.0, json.dumps({"id": cid}), NOW.isoformat()),
                        )
                    elif bkind == "raw_unreadable":
                        conn.execute(
                            "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (cid, "cr-cl", "sha-cl", str(unreadable_clip), "ready", 50.0, json.dumps({"id": cid}), NOW.isoformat()),
                        )
                    elif bkind == "raw_bad_ingest":
                        seed_clip_row(
                            conn, cfg, clip_id=cid, campaign_id="cr-cl",
                            source_path=src_ok, source_sha="sha-cl", clip_path=c_bi,
                            job_id="job-bad-ing", clip_index=1, status="ready",
                        )
                    elif bkind == "raw_list_ingest":
                        seed_clip_row(
                            conn, cfg, clip_id=cid, campaign_id="cr-cl",
                            source_path=src_ok, source_sha="sha-cl", clip_path=c_li,
                            job_id="job-list-ing", clip_index=1, status="ready",
                        )
            conn.commit()
        finally:
            conn.close()
        return appbridge.verb_status(cfg)

    try:
        clean = _run(tmp_path / "clean", "clean")
        messy = _run(tmp_path / "messy", broken_pos)
        assert clean["ok"] is True and messy["ok"] is True

        c_by = {c["clip_id"]: c for c in clean["desk"]["stored_clips"]}
        m_by = {c["clip_id"]: c for c in messy["desk"]["stored_clips"]}
        for cid in ("c-valid-1", "c-valid-2", "c-valid-3"):
            assert cid in m_by, f"Valid clip {cid} hidden when broken_pos={broken_pos}"
            for k in ("state", "editable", "why_code", "job_id", "clip_index"):
                assert m_by[cid][k] == c_by[cid][k], f"Clip {cid}.{k} altered by broken rows ({broken_pos})"
        assert m_by["c-bad-ingest"]["editable"] is False
        assert m_by["c-list-ingest"]["editable"] is False
    finally:
        for p in unreadable_paths:
            try:
                os.chmod(p, 0o644)
            except OSError:
                pass


# ===========================================================================
# 3. Posts list resilience (desk.posts & desk.recent_posts)
# ===========================================================================

@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_posts_with_broken_rows_first_middle_last(tmp_path, broken_pos):
    """AD5 + AD7 + AD26 + AD27: broken clip JSON (corrupt & list), orphan clip_id, bad posted_at,
    bad metrics, and bad submissions paid_usd placed first, middle, or last never hide or alter valid posts."""
    from autoclip import appbridge, db

    def _run(sub: Path, pos: str) -> dict:
        cfg = _seed_multi_account_home(sub / "home", sub / "pk")
        src = _write_blob(cfg.sources_dir / "s.mp4")
        c_ok1 = _write_blob(cfg.clips_dir / "c_ok1.mp4")
        c_ok2 = _write_blob(cfg.clips_dir / "c_ok2.mp4")

        conn = db.connect(cfg)
        try:
            db.save_campaign(conn, make_campaign(id="cr-p1", platforms=["instagram", "youtube"]), status="joined")
            seed_clip_row(conn, cfg, clip_id="c-ok-1", campaign_id="cr-p1", source_path=src, source_sha="sp1", clip_path=c_ok1, job_id="j-p1", clip_index=1, status="posted")
            seed_clip_row(conn, cfg, clip_id="c-ok-2", campaign_id="cr-p1", source_path=src, source_sha="sp1", clip_path=c_ok2, job_id="j-p2", clip_index=2, status="posted")
            if pos != "clean":
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("c-broken-json", "cr-p1", "sp1", str(c_ok1), "posted", 50.0, "{broken json", NOW.isoformat()),
                )
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("c-list-json", "cr-p1", "sp1", str(c_ok1), "posted", 50.0, "[1, 2]", NOW.isoformat()),
                )

            valid_rows = [
                ("v1", "c-ok-1", "acct_ig", "instagram", "published", "https://instagram.com/reel/ok1", (NOW - timedelta(hours=1)).isoformat(), 2500),
                ("v2", "c-ok-2", "acct_yt", "youtube", "published", "https://youtube.com/shorts/ok2", (NOW - timedelta(hours=2)).isoformat(), 4100),
            ]
            broken_rows = [
                ("b1", "c-missing-clip", "acct_ig", "instagram", "published", "https://instagram.com/reel/orphan", (NOW - timedelta(hours=3)).isoformat(), None),
                ("b2", "c-broken-json", "acct_yt", "youtube", "published", "https://youtube.com/shorts/bjson", "not-a-date", None),
                ("b3", "c-list-json", "acct_ig", "instagram", "failed", None, "", None),
            ]
            for tag, cid, aid, plat, st_, url, pat, views in _place_items(valid_rows, broken_rows, pos):
                cur = conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, posted_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (cid, aid, plat, f"ik-post-{tag}", st_, url, pat),
                )
                pid = cur.lastrowid
                if views is not None:
                    conn.execute(
                        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,0,0,'t')",
                        (pid, NOW.isoformat(), views),
                    )
                if tag == "b1":
                    conn.execute(
                        "INSERT INTO metrics(post_id, ts, views, likes, comments, source) VALUES (?,?,?,0,0,'t')",
                        (pid, "bad-time", "nan"),
                    )

            if pos != "clean":
                conn.execute(
                    "INSERT INTO submissions(id, post_id, campaign_id, status, marketplace_ref, paid_usd) VALUES (?,?,?,?,?,?)",
                    ("sub-bad-1", 1, "cr-p1", "approved", "ref-bad-1", "not-a-number"),
                )
            conn.commit()
        finally:
            conn.close()
        return appbridge.verb_status(cfg)

    clean = _run(tmp_path / "clean", "clean")
    messy = _run(tmp_path / "messy", broken_pos)
    assert clean["ok"] is True and messy["ok"] is True

    posts = messy["desk"]["posts"]
    assert posts is not None and len(posts) == 5, f"AD7: expected 5 posts, got {len(posts) if posts else posts}"

    c_by_url = {p["url"]: p for p in clean["desk"]["posts"] if p.get("url")}
    m_by_url = {p["url"]: p for p in posts if p.get("url")}
    for url in ("https://instagram.com/reel/ok1", "https://youtube.com/shorts/ok2"):
        assert url in m_by_url, f"Valid post {url} missing when broken_pos={broken_pos}"
        for k in ("account", "platform", "status", "views", "job_id", "clip_index"):
            assert m_by_url[url][k] == c_by_url[url][k], f"Post {url}.{k} altered by broken rows ({broken_pos})"

    errs = messy["desk"].get("errors") or []
    assert any("unreadable data: metrics:" in e for e in errs), errs
    assert any("unreadable data: submissions:" in e for e in errs), errs


# ===========================================================================
# 4. Schedule / post_plan list resilience
# ===========================================================================

@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_schedule_post_plan_with_broken_rows_first_middle_last(tmp_path, broken_pos):
    """AD11 + AD26: broken campaign rows, broken clip JSON (corrupt & list), broken post_next kv,
    and malformed post timestamps placed first, middle, or last never alter valid post_plan entries."""
    from autoclip import appbridge, db

    def _run(sub: Path, pos: str) -> dict:
        cfg = _seed_multi_account_home(sub / "home", sub / "pk")
        src = _write_blob(cfg.sources_dir / "s.mp4")
        c_ok = _write_blob(cfg.clips_dir / "c_sched.mp4")

        conn = db.connect(cfg)
        try:
            valid_camps = [
                ("cr-s-ok", json.dumps(make_campaign(id="cr-s-ok", platforms=["instagram", "youtube"]).to_dict()), "joined"),
            ]
            broken_camps = [
                ("cr-s-bad1", "{corrupt campaign json", "joined"),
                ("cr-s-bad2", json.dumps({"id": "cr-s-bad2", "platforms": 999}), "joined"),
            ]
            for cid, jtxt, cst in _place_items(valid_camps, broken_camps, pos):
                conn.execute(
                    "INSERT INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,1.0,?,?)",
                    (cid, "contentrewards", f"https://example.com/{cid}", jtxt, cst, NOW.isoformat()),
                )

            seed_clip_row(conn, cfg, clip_id="c-sched-ok", campaign_id="cr-s-ok", source_path=src, source_sha="ss1", clip_path=c_ok, status="ready")
            if pos != "clean":
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("c-sched-bad1", "cr-s-ok", "ss1", str(c_ok), "ready", 50.0, "{broken", NOW.isoformat()),
                )
                conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                    "VALUES (?,?,?,?,?,?)",
                    ("c-sched-bad1", "acct_ig", "instagram", "ik-sched-bad", "failed", "not-a-timestamp"),
                )
            conn.commit()
        finally:
            conn.close()
        return appbridge.verb_status(cfg)

    clean = _run(tmp_path / "clean", "clean")
    messy = _run(tmp_path / "messy", broken_pos)
    assert clean["ok"] is True and messy["ok"] is True

    c_plan = {e["account"]: e for e in clean["desk"]["post_plan"]}
    m_plan = {e["account"]: e for e in messy["desk"]["post_plan"]}
    for aid in ("acct_ig", "acct_yt", "acct_tt"):
        assert aid in m_plan, f"{aid} missing from post_plan (pos={broken_pos})"
        assert m_plan[aid]["next_slot_at"] == c_plan[aid]["next_slot_at"], (
            f"post_plan[{aid}].next_slot_at changed by broken rows (pos={broken_pos})"
        )
    assert m_plan["acct_tt"]["next_slot_at"] is None


# ===========================================================================
# 5. Campaigns list resilience (AD12, AD25, AD26, AD27)
# ===========================================================================

@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_campaigns_with_broken_rows_first_middle_last(tmp_path, broken_pos):
    """AD12 + AD25 + AD26 + AD27: broken campaign rows placed first, middle, or last never hide
    or alter valid joined campaigns (verified against clean baseline) and are reported in errors."""
    from autoclip import appbridge, db

    valid_camps = [
        ("cr-111111111111", json.dumps(make_campaign(id="cr-111111111111", title="Valid One", platforms=["instagram"]).to_dict()), "joined"),
        ("cr-222222222222", json.dumps(make_campaign(id="cr-222222222222", title="Valid Two", platforms=["youtube", "tiktok"]).to_dict()), "joined"),
        ("cr-333333333333", json.dumps(make_campaign(id="cr-333333333333", title="Valid Three", platforms=["instagram", "youtube"]).to_dict()), "joined"),
    ]
    broken_camps = [
        ("cr-aaaaaaaaaaaa", "{not valid json", "joined"),
        ("cr-bbbbbbbbbbbb", json.dumps(["a", "list"]), "joined"),
        ("cr-cccccccccccc", json.dumps({"id": "cr-cccccccccccc", "platforms": "not-a-list"}), "joined"),
        ("cr-dddddddddddd", json.dumps({**make_campaign(id="cr-dddddddddddd").to_dict(), "cpm_by_platform": {"instagram": None}}), "joined"),
        ("cr-eeeeeeeeeeee", json.dumps({**make_campaign(id="cr-eeeeeeeeeeee").to_dict(), "min_views": "ten-thousand"}), "joined"),
        ("cr-ffffffffffff", json.dumps({**make_campaign(id="cr-ffffffffffff").to_dict(), "score_factors": ["not", "a", "map"]}), "joined"),
    ]

    def _run(sub: Path, pos: str) -> dict:
        cfg = _seed_multi_account_home(sub / "home", sub / "pk")
        conn = db.connect(cfg)
        try:
            for cid, jtxt, cst in _place_items(valid_camps, broken_camps, pos):
                conn.execute(
                    "INSERT INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,1.0,?,?)",
                    (cid, "contentrewards", f"https://example.com/{cid}", jtxt, cst, NOW.isoformat()),
                )
            conn.commit()
        finally:
            conn.close()
        return appbridge.verb_status(cfg)

    clean = _run(tmp_path / "clean", "clean")
    messy = _run(tmp_path / "messy", broken_pos)
    assert clean["ok"] is True and messy["ok"] is True

    c_by = {c["id"]: c for c in clean["desk"]["campaigns"]}
    m_by = {c["id"]: c for c in messy["desk"]["campaigns"]}
    assert set(m_by.keys()) == set(c_by.keys()), f"AD26: campaign set mismatch (pos={broken_pos})"
    for cid in c_by:
        assert m_by[cid] == c_by[cid], f"AD26: campaign {cid} changed by broken rows (pos={broken_pos})"

    errs = messy["desk"].get("errors") or []
    camp_errs = [e for e in errs if e.startswith("unreadable data: campaigns:")]
    assert len(camp_errs) == 1 and "6 rows left out" in camp_errs[0], errs


# ===========================================================================
# 6. Janitor list resilience (janitor.sweep)
# ===========================================================================

@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_janitor_sweep_with_broken_jobs_clips_and_posts(tmp_path, monkeypatch, broken_pos):
    """AB13 + AB14 + AB20: broken clip JSON (corrupt / list / null), corrupt & list ingest.json,
    directory/empty media_path, missing clips/ dir, and unparseable posts.posted_at placed first,
    middle, or last never crash janitor.sweep and never alter decisions for valid jobs."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    cfg = _seed_multi_account_home(home, pk, keep_editable=True, editable_max_gb=50.0)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    old_dt = NOW - timedelta(hours=120)
    old_ts = old_dt.timestamp()

    if broken_pos == "first":
        p_brk, p_keep, p_spent, p_user = "00-brk", "50-keep", "60-spent", "90-user"
    elif broken_pos == "middle":
        p_keep, p_brk, p_spent, p_user = "10-keep", "50-brk", "80-spent", "90-user"
    else:
        p_keep, p_spent, p_user, p_brk = "10-keep", "20-spent", "30-user", "90-brk"

    src_keep = _write_blob(cfg.sources_dir / "src_keep.mp4", 8000)
    src_spent = _write_blob(cfg.sources_dir / "src_spent.mp4", 8000)
    src_user = _write_blob(cfg.sources_dir / "src_user.mp4", 8000)
    for s in (src_keep, src_spent, src_user):
        os.utime(s, (old_ts, old_ts))

    j_keep = seed_job_folder(pk, p_keep, source_path=src_keep, payload_bytes=4000)
    j_spent = seed_job_folder(pk, p_spent, source_path=src_spent, payload_bytes=4000)
    j_user = seed_job_folder(pk, p_user, source_path=src_user, payload_bytes=4000)

    j_brk_ing = seed_job_folder(pk, f"{p_brk}-ing", source_path=src_keep, payload_bytes=2000)
    (j_brk_ing / "ingest.json").write_text("{broken ingest", encoding="utf-8")

    j_brk_ling = seed_job_folder(pk, f"{p_brk}-ling", source_path=src_keep, payload_bytes=2000)
    (j_brk_ling / "ingest.json").write_text("[1, 2]", encoding="utf-8")

    j_brk_mp = seed_job_folder(pk, f"{p_brk}-mpdir", source_path=cfg.sources_dir, payload_bytes=2000)
    j_brk_noclips = pk / "jobs" / f"{p_brk}-noclips"
    j_brk_noclips.mkdir(parents=True, exist_ok=True)
    (j_brk_noclips / "ingest.json").write_text(json.dumps({"media_path": ""}), encoding="utf-8")

    for jd in (j_keep, j_spent, j_user, j_brk_ing, j_brk_ling, j_brk_mp, j_brk_noclips):
        _set_tree_mtime(jd, old_ts)

    conn = db.connect(cfg)
    try:
        for jid in (p_keep, p_spent, f"{p_brk}-ing", f"{p_brk}-ling", f"{p_brk}-mpdir", f"{p_brk}-noclips"):
            db.record_bot_job(conn, jid)

        valid_ops = [("keep",), ("spent",)]
        broken_ops = [("bad_json_clip",), ("list_json_clip",), ("null_json_clip",), ("bad_posted_at",)]
        for op in _place_items(valid_ops, broken_ops, broken_pos):
            tag = op[0]
            if tag == "keep":
                seed_clip_row(
                    conn, cfg, clip_id="c-j-keep", campaign_id="cr-j",
                    source_path=src_keep, source_sha="sha-j-keep",
                    clip_path=_write_blob(cfg.clips_dir / "c-j-keep.mp4", 1024),
                    job_id=p_keep, clip_index=1, status="ready", created_at=old_dt,
                )
            elif tag == "spent":
                seed_clip_row(
                    conn, cfg, clip_id="c-j-spent", campaign_id="cr-j",
                    source_path=src_spent, source_sha="sha-j-spent",
                    clip_path=_write_blob(cfg.clips_dir / "c-j-spent.mp4", 1024),
                    job_id=p_spent, clip_index=1, status="posted", created_at=old_dt,
                )
                conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                    "VALUES (?,?,?,?,?,?)",
                    ("c-j-spent", "acct_ig", "instagram", "ik-j-spent", "published", (NOW - timedelta(hours=5)).isoformat()),
                )
            elif tag == "bad_json_clip":
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("c-j-bjson", "cr-j", "sha-b", "", "ready", 50.0, "{not json", old_dt.isoformat()),
                )
            elif tag == "list_json_clip":
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("c-j-ljson", "cr-j", "sha-b", "", "ready", 50.0, "[1, 2]", old_dt.isoformat()),
                )
            elif tag == "null_json_clip":
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ("c-j-njson", "cr-j", "sha-b", "", "ready", 50.0, "null", old_dt.isoformat()),
                )
            elif tag == "bad_posted_at":
                seed_clip_row(
                    conn, cfg, clip_id="c-j-brking", campaign_id="cr-j",
                    source_path=src_keep, source_sha="sha-j-brking",
                    clip_path=_write_blob(cfg.clips_dir / "c-j-brking.mp4", 1024),
                    job_id=f"{p_brk}-ing", clip_index=1, status="ready", created_at=old_dt,
                )
                seed_clip_row(
                    conn, cfg, clip_id="c-j-badts", campaign_id="cr-j",
                    source_path=src_spent, source_sha="sha-j-badts",
                    clip_path=_write_blob(cfg.clips_dir / "c-j-badts.mp4", 1024),
                    job_id=f"{p_brk}-mpdir", clip_index=1, status="posted", created_at=old_dt,
                )
                conn.execute(
                    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                    "VALUES (?,?,?,?,?,?)",
                    ("c-j-badts", "acct_ig", "instagram", "ik-j-badts", "published", "not-a-timestamp"),
                )
        conn.commit()

        janitor.sweep(conn, cfg, now=NOW)
    finally:
        conn.close()

    assert j_keep.exists(), f"AB13: valid editable job deleted when broken_pos={broken_pos}"
    assert src_keep.exists(), f"AB13: valid editable source deleted when broken_pos={broken_pos}"
    assert not j_spent.exists(), f"AB13: valid spent job not swept when broken_pos={broken_pos}"
    assert j_user.exists(), f"AB20: unowned Studio folder deleted when broken_pos={broken_pos}"
    assert src_user.exists(), f"AB20: unowned Studio source deleted when broken_pos={broken_pos}"


@pytest.mark.parametrize("bad_json", ["[1, 2]", "null"])
@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_schedule_post_plan_with_non_dict_clip_json(tmp_path, bad_json, broken_pos):
    """AD11 + AD26: a single ready clip whose json is valid non-dict JSON (list or null) placed
    first, middle, or last must not crash db.get_clip or wipe out desk.post_plan for valid accounts."""
    from autoclip import appbridge, db

    cfg = _seed_multi_account_home(tmp_path / "home", tmp_path / "pk")
    src = _write_blob(cfg.sources_dir / "s.mp4")
    c_ok1 = _write_blob(cfg.clips_dir / "c_ok1.mp4")
    c_ok2 = _write_blob(cfg.clips_dir / "c_ok2.mp4")

    conn = db.connect(cfg)
    try:
        db.save_campaign(conn, make_campaign(id="cr-nd", platforms=["instagram", "youtube"]), status="joined")
        valids = [("c-nd-ok1", c_ok1), ("c-nd-ok2", c_ok2)]
        brokens = [("c-nd-bad", bad_json)]
        for item in _place_items(valids, brokens, broken_pos):
            if isinstance(item[1], Path):
                seed_clip_row(conn, cfg, clip_id=item[0], campaign_id="cr-nd", source_path=src, source_sha="snd", clip_path=item[1], status="ready")
            else:
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (item[0], "cr-nd", "snd", str(c_ok1), "ready", 50.0, item[1], NOW.isoformat()),
                )
        conn.commit()
    finally:
        conn.close()

    res = appbridge.verb_status(cfg)
    assert res["ok"] is True, res
    plan = res["desk"].get("post_plan") or []
    plan_ids = [e["account"] for e in plan]
    for aid in ("acct_ig", "acct_yt", "acct_tt"):
        assert aid in plan_ids, (
            f"Non-dict clips.json={bad_json} (pos={broken_pos}) wiped out post_plan: "
            f"plan={plan!r}, errors={res['desk'].get('errors')!r}"
        )


@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_campaign_set_resolves_key_past_broken_rows(tmp_path, broken_pos):
    """AB11: verb_campaign_set resolving a valid campaign by public campaign_key succeeds even
    when broken campaign rows appear first, middle, or last in the campaigns table."""
    from autoclip import appbridge, appdata, db

    cfg = _seed_multi_account_home(tmp_path / "home", tmp_path / "pk")
    valids = [
        ("cr-good-1", json.dumps(make_campaign(id="cr-good-1", platforms=["instagram"]).to_dict())),
        ("cr-good-2", json.dumps(make_campaign(id="cr-good-2", platforms=["youtube"]).to_dict())),
    ]
    brokens = [
        ("cr-bad-1", "{not valid json"),
        ("cr-bad-2", "[1, 2, 3]"),
        ("cr-bad-3", "null"),
    ]
    conn = db.connect(cfg)
    try:
        for cid, jtxt in _place_items(valids, brokens, broken_pos):
            conn.execute(
                "INSERT INTO campaigns(id, source, url, json, score, status, fetched_at) VALUES (?,?,?,?,1.0,'joined',?)",
                (cid, "contentrewards", f"https://example.com/{cid}", jtxt, NOW.isoformat()),
            )
        conn.commit()
    finally:
        conn.close()

    key = appdata.campaign_key("cr-good-2")
    assert key is not None
    res = appbridge.verb_campaign_set(cfg, campaign_id=key, action="skip")
    assert res["ok"] is True and res["id"] == "cr-good-2" and res["state"] == "skipped", res


@pytest.mark.parametrize("broken_pos", ["first", "middle", "last"])
def test_list_resilience_janitor_cap_eviction_with_broken_rows(tmp_path, monkeypatch, broken_pos):
    """AB14: under editable_max_gb eviction, broken source paths (empty/folder/deleted) and a
    broken clip created_at timestamp placed first, middle, or last never crash janitor.sweep and
    oldest valid editable job is still evicted while newest valid editable job survives."""
    from autoclip import db, janitor

    home = tmp_path / "home"
    pk = tmp_path / "pk"
    # Tiny cap: 6000 bytes (0.000006 GB) so only one 4000-byte job fits, not two
    cfg = _seed_multi_account_home(home, pk, keep_editable=True, editable_max_gb=0.000006)
    monkeypatch.setattr(janitor, "free_gb", lambda _p: 500.0)
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])

    t_old = NOW - timedelta(hours=72)
    t_new = NOW - timedelta(hours=3)
    src_old = _write_blob(cfg.sources_dir / "s_old.mp4", 2000)
    src_new = _write_blob(cfg.sources_dir / "s_new.mp4", 2000)
    os.utime(src_old, (t_old.timestamp(), t_old.timestamp()))
    os.utime(src_new, (t_new.timestamp(), t_new.timestamp()))

    j_old = seed_job_folder(pk, "job-cap-old", source_path=src_old, payload_bytes=3000)
    j_new = seed_job_folder(pk, "job-cap-new", source_path=src_new, payload_bytes=3000)
    _set_tree_mtime(j_old, t_old.timestamp())
    _set_tree_mtime(j_new, t_new.timestamp())

    conn = db.connect(cfg)
    try:
        db.record_bot_job(conn, "job-cap-old")
        db.record_bot_job(conn, "job-cap-new")
        valids = [
            ("old", t_old, src_old, "sha-cap-old", "job-cap-old"),
            ("new", t_new, src_new, "sha-cap-new", "job-cap-new"),
        ]
        brokens = [
            ("brk_ts", "not-a-timestamp", str(cfg.sources_dir), "sha-cap-b1"),
            ("brk_empty", "", "", "sha-cap-b2"),
        ]
        for item in _place_items(valids, brokens, broken_pos):
            if len(item) == 5:
                tag, dt, sp, ssha, jid = item
                seed_clip_row(
                    conn, cfg, clip_id=f"c-cap-{tag}", campaign_id="cr-cap",
                    source_path=sp, source_sha=ssha,
                    clip_path=_write_blob(cfg.clips_dir / f"c-cap-{tag}.mp4", 512),
                    job_id=jid, clip_index=1, status="ready", created_at=dt,
                )
            else:
                tag, raw_ts, raw_sp, ssha = item
                conn.execute(
                    "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                    (ssha, "cr-cap", raw_sp, raw_ts),
                )
                conn.execute(
                    "INSERT INTO clips(id, campaign_id, source_sha256, path, status, score, json, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (f"c-cap-{tag}", "cr-cap", ssha, raw_sp, "ready", 50.0, "{broken", raw_ts),
                )
        conn.commit()
        janitor.sweep(conn, cfg, now=NOW)
    finally:
        conn.close()

    assert not j_old.exists(), f"AB14: oldest valid job not evicted under cap (broken_pos={broken_pos})"
    assert j_new.exists(), f"AB14: newest valid job unexpectedly evicted under cap (broken_pos={broken_pos})"
