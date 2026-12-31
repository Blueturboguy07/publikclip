"""Fixed-seed property tests for per-clip posting approval rules AQ1 to AQ6.

Generates random sequences of edits, skips, undos, restarts, mode changes,
expiry jumps, and pasted links against real SQLite databases.
"""
from __future__ import annotations

import hashlib
import json
import random
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, approval_policy, approvals, clipsterbrief, db, loop, post as postmod, submit as submod
from autoclip.submit import vyro as vyromod
from autoclip.types import Submission
from conftest import iso, make_campaign
from loopkit import install_post_spy, neutralize_stages, pick_campaign, seed_ready_clip, utcnow


FIXED_SEED = 20261228


def _make_accounts():
    created = (utcnow() - timedelta(days=14)).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        {"id": "ig1", "platform": "instagram", "handle": "prop_ig", "niche": "podcasts", "created_at": iso(created)},
        {"id": "tt1", "platform": "tiktok", "handle": "prop_tt", "niche": "podcasts", "created_at": iso(created)},
    ]


def _seed_clip(env, base_dir: Path, *, source: str, campaign_id: str, idx: int, platform: str = "instagram", now=None):
    now = now or utcnow()
    key = approval_policy.source_key(source)
    url_map = {
        "vyro": f"https://app.vyro.com/campaigns/{campaign_id}",
        "promotefun": f"https://promote.fun/campaigns/{campaign_id}",
    }
    camp_url = url_map.get(key, f"https://clipster.gg/campaigns/{campaign_id}")
    if campaign_id not in env.seed._campaigns:
        sf = {"clipster_brief": clipsterbrief.snapshot([], complete=True)} if key == "clipster" else {}
        c = make_campaign(
            id=campaign_id,
            source=source,
            title=f"Prop Campaign {campaign_id}",
            url=camp_url,
            platforms=[platform],
            cpm_by_platform={platform: 3.0},
            brief_text="Clip the best moments of the podcast episode.",
            ends_at=iso(now + timedelta(days=4)),
            score_factors=sf,
        )
        pick_campaign(env, c, status="picked")
        if key == "vyro":
            vyromod.note_linked(env.conn, {"data": [
                {"platform": "instagram", "handle": "prop_ig", "status": {"id": "active"}},
                {"platform": "tiktok", "handle": "prop_tt", "status": {"id": "active"}},
            ]})
    vpath = base_dir / f"prop_{campaign_id}_{idx}.mp4"
    vpath.write_bytes(b"\x00\x00\x00\x18ftypmp42" + f"prop-{campaign_id}-{idx}".encode() + b"\x00" * 4096)
    cid = seed_ready_clip(env, campaign_id=campaign_id, path=vpath, platform=platform)
    row = env.conn.execute("SELECT json FROM clips WHERE id=?", (str(cid),)).fetchone()
    payload = json.loads(row["json"])
    payload["id"] = str(cid)
    env.conn.execute("UPDATE clips SET json=?, created_at=? WHERE id=?", (json.dumps(payload), iso(now), str(cid)))
    env.conn.commit()
    camp = db.get_campaign(env.conn, campaign_id)
    if camp is not None and clipsterbrief.applies(camp):
        ev_path = vpath.with_suffix(".evidence.json")
        ev_data = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.is_file() else {}
        ev_data["clipster_brief_revision"] = clipsterbrief.revision(camp)
        ev_data["clip_sha256"] = hashlib.sha256(vpath.read_bytes()).hexdigest()
        ev_path.write_text(json.dumps(ev_data), encoding="utf-8")
    return str(cid), vpath


@seed(FIXED_SEED)
@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    vyro_vals=st.lists(
        st.sampled_from([None, "ask_first", "automatic", "", "AUTO", "AUTOMATIC", " automatic ", "yes", "1"]),
        min_size=1,
        max_size=6,
    ),
    pf_vals=st.lists(
        st.sampled_from([None, "ask_first", "automatic", "AUTO", ""]),
        min_size=1,
        max_size=4,
    ),
    vyro_spelling=st.sampled_from(["vyro", "Vyro", "VYRO", "vy-ro", "vy_ro", " vyro "]),
    pf_spelling=st.sampled_from(["promotefun", "Promote.fun", "PROMOTE-FUN", "promote_fun", "Promote Fun"]),
)
def test_aq1_property_mode_policy_restricted_marketplaces(
    make_env, tmp_path, vyro_vals, pf_vals, vyro_spelling, pf_spelling
):
    """AQ1 property: Promote.fun is always person-led; Vyro is person-led iff S(vyro) != exact 'automatic'."""
    sub = tmp_path / f"run_{random.Random(FIXED_SEED).randint(1, 999999)}"
    sub.mkdir(exist_ok=True)
    env = make_env(_make_accounts(), home_name=f"h_{len(vyro_vals)}_{len(pf_vals)}_{abs(hash((vyro_spelling, pf_spelling))) % 10000}")

    for v in vyro_vals:
        if v is None:
            env.conn.execute("DELETE FROM kv WHERE key='approval_mode:vyro'")
            env.conn.commit()
        else:
            db.kv_set(env.conn, "approval_mode:vyro", v)
        if v == "automatic":
            assert approval_policy.manual_reason(env.conn, vyro_spelling) == ""
            assert approval_policy.mode(env.conn, vyro_spelling) == approval_policy.AUTO
        else:
            assert approval_policy.manual_reason(env.conn, vyro_spelling) != ""
            assert approval_policy.mode(env.conn, vyro_spelling) == approval_policy.ASK
        # terms_note is always non-empty for Vyro in both modes
        assert approval_policy.terms_note(vyro_spelling) != ""

    for pv in pf_vals:
        if pv is None:
            env.conn.execute("DELETE FROM kv WHERE key='approval_mode:promotefun'")
            env.conn.commit()
        else:
            db.kv_set(env.conn, "approval_mode:promotefun", pv)
        assert approval_policy.terms_note(pf_spelling) == ""
        assert approval_policy.manual_reason(env.conn, pf_spelling) != ""
        assert approval_policy.mode(env.conn, pf_spelling) == approval_policy.ASK


@seed(FIXED_SEED)
@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    ops=st.lists(
        st.sampled_from([
            "prepare",
            "approve",
            "edit_caption",
            "tamper_video",
            "skip",
            "undo",
            "tick_3m",
            "tick_11m",
            "tick_25h",
            "mode_toggle",
            "restart",
            "run_post",
        ]),
        min_size=8,
        max_size=24,
    )
)
def test_aq2_aq3_aq4_property_random_review_lifecycle_sequences(make_env, tmp_path, monkeypatch, ops):
    """AQ2/AQ3/AQ4 property: random sequences of edits, skips, undos, restarts, mode flips, and expiry
    never post without a matching approved snapshot, never exceed 5 live waiting/approved clips, and
    never post any (clip, account) pair more than once."""
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(approvals, "desktop_mark", lambda: True)
    post_spy = install_post_spy(monkeypatch)

    tag = abs(hash(tuple(ops))) % 100000
    env = make_env(_make_accounts()[:1], home_name=f"prop_{tag}")
    clip_dir = tmp_path / f"clips_{tag}"
    clip_dir.mkdir(exist_ok=True)
    db.kv_set(env.conn, "approval_mode:clipster", "ask_first")

    now = utcnow()
    cids: list[str] = []
    vpaths: dict[str, Path] = {}
    for i in range(7):
        cid, vp = _seed_clip(env, clip_dir, source="clipster", campaign_id="cs-prop", idx=i, now=now)
        cids.append(cid)
        vpaths[cid] = vp

    rng = random.Random(FIXED_SEED ^ tag)
    approved_snapshots: dict[str, tuple[str, str]] = {}  # cid -> (fingerprint, file_sha256)
    posted_keys: list[str] = []
    conn = env.conn

    try:
        for step_idx, op in enumerate(ops):
            if op == "prepare":
                approvals.prepare(conn, env.cfg, now)
                assert approvals.count(conn, "ig1", now) <= approvals.LIMIT

            elif op == "approve":
                cards = approvals.listing(conn, env.cfg, now)["clips"]
                waiting = [c for c in cards if c["state"] == "waiting"]
                if waiting:
                    chosen = rng.choice(waiting)
                    try:
                        res = approvals.approve(conn, env.cfg, now, chosen["id"], chosen["revision"])
                        if res.get("state") == "approved":
                            row = approvals.review(conn, chosen["id"])
                            approved_snapshots[chosen["id"]] = (row["fingerprint"], row["file_sha256"])
                    except ValueError:
                        pass

            elif op == "edit_caption":
                cards = approvals.listing(conn, env.cfg, now)["clips"]
                live = [c for c in cards if c["state"] in ("waiting", "approved")]
                if live:
                    chosen = rng.choice(live)
                    new_cap = chosen["caption"] + f" edit{step_idx}"
                    res = appbridge.dispatch(
                        env.cfg,
                        ["caption-set", "--id", chosen["id"], "--title", chosen["title"], "--caption", new_cap],
                    )
                    if res.get("ok"):
                        row = approvals.review(conn, chosen["id"])
                        assert row["state"] != "approved", "AQ2 violated: caption edit kept approval"
                        approved_snapshots.pop(chosen["id"], None)

            elif op == "tamper_video":
                cards = approvals.listing(conn, env.cfg, now)["clips"]
                approved_cards = [c for c in cards if c["state"] == "approved"]
                if approved_cards:
                    chosen = rng.choice(approved_cards)
                    vpaths[chosen["id"]].write_bytes(
                        b"\x00\x00\x00\x18ftypmp42" + f"tamper-{step_idx}".encode() + b"\x00" * 4096
                    )
                    approved_snapshots.pop(chosen["id"], None)

            elif op == "skip":
                cards = approvals.listing(conn, env.cfg, now)["clips"]
                live = [c for c in cards if c["state"] in ("waiting", "approved")]
                if live:
                    chosen = rng.choice(live)
                    try:
                        approvals.skip_or_undo(conn, env.cfg, now, chosen["id"], undo=False)
                        row = approvals.review(conn, chosen["id"])
                        assert row["state"] == "skipped"
                        assert row["fingerprint"] is None
                        approved_snapshots.pop(chosen["id"], None)
                    except ValueError:
                        pass

            elif op == "undo":
                skipped = conn.execute(
                    "SELECT clip_id, skipped_at, expires_at FROM clip_reviews WHERE state='skipped'"
                ).fetchall()
                if skipped:
                    pick = rng.choice(skipped)
                    too_late = (
                        pick["skipped_at"] <= iso(now - approvals.UNDO_WINDOW)
                        or pick["expires_at"] <= iso(now)
                    )
                    try:
                        approvals.skip_or_undo(conn, env.cfg, now, pick["clip_id"], undo=True)
                        assert not too_late, "AQ4 violated: undo succeeded past 10m window or expiry"
                        row = approvals.review(conn, pick["clip_id"])
                        assert row["state"] == "waiting"
                    except ValueError:
                        pass

            elif op == "tick_3m":
                now = now + timedelta(minutes=3)

            elif op == "tick_11m":
                now = now + timedelta(minutes=11)

            elif op == "tick_25h":
                now = now + timedelta(hours=25)

            elif op == "mode_toggle":
                cur_mode = approval_policy.mode(conn, "clipster")
                nxt = approval_policy.AUTO if cur_mode == approval_policy.ASK else approval_policy.ASK
                db.kv_set(conn, "approval_mode:clipster", nxt)

            elif op == "restart":
                if conn is not env.conn:
                    conn.close()
                conn = db.connect(env.cfg)

            elif op == "run_post":
                before_n = len(post_spy.calls)
                ask_mode = approval_policy.mode(conn, "clipster") == approval_policy.ASK
                loop.post_stage(conn, env.cfg, now=now)
                for call in post_spy.calls[before_n:]:
                    key = call["idempotency_key"]
                    assert key not in posted_keys, f"AQ3 violated: duplicate publish click for {key}"
                    posted_keys.append(key)
                    cid_posted = key.split(":")[1]
                    if ask_mode:
                        assert cid_posted in approved_snapshots, (
                            f"AQ2 violated: posted clip {cid_posted} in ask_first mode without valid approved snapshot"
                        )
                        exp_fp, exp_sha = approved_snapshots[cid_posted]
                        clip_obj = db.get_clip(conn, cid_posted)
                        camp_obj = db.get_campaign(conn, clip_obj.campaign_id)
                        acct_obj = env.cfg.account("ig1")
                        assert approvals.fingerprint(conn, clip_obj, camp_obj, acct_obj) == exp_fp
                        assert approvals.file_sha256(clip_obj.path) == exp_sha
    finally:
        if conn is not env.conn:
            conn.close()


@seed(FIXED_SEED)
@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    links=st.lists(
        st.one_of(
            st.sampled_from([
                "https://www.instagram.com/reel/PROPAAA111/",
                "https://instagram.com/reel/PROPAAA111?igsh=abc",
                "https://www.instagram.com/reels/PROPBBB222/",
                "https://www.instagram.com/prop_ig/reel/PROPCCC333/",
                "https://www.instagram.com/other_person/reel/PROPDDD444/",
                "https://promote.fun/campaigns/pf-prop",
                "http://www.instagram.com/reel/INSECURE11/",
                "https://www.youtube.com/shorts/WRONGPLAT11",
                "garbage-not-a-link",
                "",
            ]),
        ),
        min_size=3,
        max_size=8,
    )
)
def test_aq5_property_manual_links_never_duplicate_or_confirm_submission(make_env, tmp_path, monkeypatch, links):
    """AQ5 property: arbitrary sequences of pasted links across multiple waiting clips never record
    duplicate canonical post URLs, never record a clip twice, and never create a confirmed submission."""
    monkeypatch.setattr(approvals, "desktop_mark", lambda: True)
    monkeypatch.setattr(postmod, "public_check_detail", lambda url, expected_author="": (True, "ok"))

    tag = abs(hash(tuple(links))) % 100000
    env = make_env(_make_accounts()[:1], home_name=f"aq5_{tag}")
    clip_dir = tmp_path / f"aq5_clips_{tag}"
    clip_dir.mkdir(exist_ok=True)
    now = utcnow()

    cids = []
    for i in range(4):
        cid, _ = _seed_clip(env, clip_dir, source="promotefun", campaign_id="pf-prop", idx=i, now=now)
        cids.append(cid)
    approvals.prepare(env.conn, env.cfg, now)
    cards = {c["id"]: c for c in approvals.listing(env.conn, env.cfg, now)["clips"]}

    rng = random.Random(FIXED_SEED ^ tag)
    for link in links:
        cid = rng.choice(cids)
        rev = cards[cid]["revision"]
        appbridge.dispatch(env.cfg, ["review-manual-record", "--id", cid, "--revision", rev, "--url", link])

    rows = env.conn.execute("SELECT clip_id, post_url FROM posts").fetchall()
    urls = [r["post_url"] for r in rows]
    clip_ids = [r["clip_id"] for r in rows]
    assert len(urls) == len(set(urls)), f"AQ5 violated: duplicate canonical post_url recorded: {urls}"
    assert len(clip_ids) == len(set(clip_ids)), f"AQ5 violated: duplicate clip_id recorded: {clip_ids}"
    assert env.conn.execute("SELECT COUNT(*) FROM submissions").fetchone()[0] == 0


@seed(FIXED_SEED)
@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    verb=st.sampled_from(["review-approve", "review-mode-set", "review-manual-post", "review-manual-record"]),
    env_val=st.sampled_from(["", "1", "true", "publikclip-review-v1", "desktop", "invalid"]),
)
def test_aq6_property_untrusted_channel_always_refused(make_env, tmp_path, monkeypatch, verb, env_val):
    """AQ6 property: any protected review verb from a non-desktop caller is always refused regardless of env."""
    tag = abs(hash((verb, env_val))) % 100000
    env = make_env(_make_accounts()[:1], home_name=f"aq6_{tag}")
    clip_dir = tmp_path / f"aq6_clips_{tag}"
    clip_dir.mkdir(exist_ok=True)
    db.kv_set(env.conn, "approval_mode:clipster", "ask_first")
    cid, _ = _seed_clip(env, clip_dir, source="clipster", campaign_id="cs-aq6p", idx=0)
    approvals.prepare(env.conn, env.cfg, utcnow())
    rev = approvals.listing(env.conn, env.cfg, utcnow())["clips"][0]["revision"]

    if env_val:
        monkeypatch.setenv("AUTOCLIP_REVIEW_GESTURE", env_val)
    else:
        monkeypatch.delenv("AUTOCLIP_REVIEW_GESTURE", raising=False)

    args_map = {
        "review-approve": ["review-approve", "--id", cid, "--revision", rev],
        "review-mode-set": ["review-mode-set", "--name", "vyro", "--mode", "automatic"],
        "review-manual-post": ["review-manual-post", "--id", cid, "--revision", rev],
        "review-manual-record": ["review-manual-record", "--id", cid, "--revision", rev, "--url", "https://www.instagram.com/reel/AQ6PROP1/"],
    }
    res = appbridge.dispatch(env.cfg, args_map[verb])
    assert res["ok"] is False
    assert res["code"] == "desktop_required"
