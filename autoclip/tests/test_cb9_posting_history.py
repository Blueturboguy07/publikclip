"""CB9 posting history checks through the public posting entry point."""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import clipsterbrief, db, loop
from autoclip.config import Account, Config
from autoclip.post import browser as post_browser
from autoclip.post import instagram as ig_mod
from autoclip.post.browser import Outcome
from autoclip.scout import clipster as scout_clipster
from autoclip.types import ClipRecord
from conftest import make_campaign
from test_clipster_brief import _fresh_env

RULE = "Use a different video for every post you submit"
CAMP_ID = "clipster-cb9-post-history"
CLIP_ID = "cb9-video"
POST_KEY = "cb9-video:ig1"


def _campaign(with_rule: bool = True):
    rows = [clipsterbrief.row("do", RULE)] if with_rule else [clipsterbrief.row("do", "Keep captions readable")]
    snap = clipsterbrief.snapshot(rows, complete=True)
    return make_campaign(
        id=CAMP_ID,
        source="clipster",
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 2.0, "youtube": 2.0},
        min_views=0,
        required_tags=[],
        required_mentions=[],
        score_factors={"clipster_brief": snap},
    )


def _save_ready_clip(conn, camp, path: Path, clip_id: str = CLIP_ID):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42cb9-video")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    rec = ClipRecord(
        id=clip_id,
        campaign_id=camp.id,
        source_sha256="a" * 64,
        path=str(path),
        duration_s=24.0,
        score=0.9,
        best_platform="instagram",
        caption_text="A clean clip",
        title="A clip",
    )
    db.save_clip(conn, rec, status="ready")
    evidence = {
        "clipster_brief_revision": clipsterbrief.revision(camp, ""),
        "clip_sha256": sha,
        "layers": [],
    }
    path.with_suffix(".evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
    return rec


def _insert_history(conn, *, clip_id: str, key: str, status: str, url: str | None,
                    account_id: str = "ig2", platform: str = "youtube", post_id: int = 1):
    conn.execute(
        "INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status,post_url,post_id,posted_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (post_id, clip_id, account_id, platform, key, status, url, f"old-{post_id}", "2026-12-20T00:00:00+00:00"),
    )
    conn.commit()


def _install_browser(monkeypatch):
    calls: dict[str, list[Any]] = {"open": [], "upload": []}

    @contextmanager
    def locks(_home, _account):
        yield

    @contextmanager
    def profile(profile_dir, proxy=None, cfg=None):
        calls["open"].append(str(profile_dir))
        yield object(), object()

    @contextmanager
    def identity(_stored, _save):
        yield

    def upload(_ctx, _page, **kw):
        calls["upload"].append(kw)
        return Outcome(post_url="https://www.instagram.com/reel/CB9OK/", post_id="CB9OK", notes=[])

    monkeypatch.setattr(post_browser, "browser_locks", locks)
    monkeypatch.setattr(post_browser, "open_profile", profile)
    monkeypatch.setattr(ig_mod, "account_identity", identity)
    monkeypatch.setattr(ig_mod, "upload_reel", upload)
    monkeypatch.setattr("autoclip.post.public_check_detail", lambda _url: (True, "ok"))
    return calls


def _prompt_reviewer(monkeypatch, cfg):
    """Read the prompt text and apply the campaign's different-video rule."""
    from autoclip import briefjudge

    calls: list[str] = []

    def model(_cfg, prompt: str, fields: dict[str, Any], *, video=None):
        del _cfg, video
        calls.append(prompt)
        if "result" in fields:
            if RULE.lower() not in prompt.lower():
                answer = "pass"
            elif re.search(r"never been posted before", prompt, re.I):
                answer = "pass"
            elif re.search(r"already posted [1-9]\d* time", prompt, re.I):
                answer = "fail"
            else:
                answer = "unclear"
            numbers = [int(x) for x in re.findall(r'"number":\s*(\d+)', prompt)]
            return {"rows": [{"number": n, "result": answer} for n in dict.fromkeys(numbers)]}
        numbers = [int(x) for x in re.findall(r'"number":\s*(\d+)', prompt)]
        return {"rows": [{"number": n, "category": "guidance", "reason": ""}
                         for n in dict.fromkeys(numbers)]}

    monkeypatch.setattr(briefjudge, "_call", model)
    return calls


def _setup(tmp_path: Path, monkeypatch, *, with_rule=True):
    cfg, conn, root = _fresh_env(tmp_path, "cb9-")
    camp = _campaign(with_rule)
    db.save_campaign(conn, camp, status="joined")
    rec = _save_ready_clip(conn, camp, root / "video.mp4")
    conn.execute(
        "INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status) VALUES(?,?,?,?,?,'pending')",
        (9000, CLIP_ID, "ig1", "instagram", POST_KEY),
    )
    conn.commit()
    monkeypatch.setattr(scout_clipster, "reread", lambda current, _n: current)
    browser_calls = _install_browser(monkeypatch)
    model_calls = _prompt_reviewer(monkeypatch, cfg)
    return cfg, conn, root, camp, rec, browser_calls, model_calls


def _post(cfg, rec, key=POST_KEY):
    from autoclip import post as postmod

    return postmod.post(cfg, "instagram", "ig1", Path(rec.path), "A clean clip", [], None, key)


@pytest.mark.parametrize("count", [0, 1, 3])
def test_cb9_post_flow_prompt_counts_history_and_gates_browser(tmp_path, monkeypatch, count):
    cfg, conn, _root, _camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch)
    try:
        for i in range(count):
            _insert_history(conn, clip_id=CLIP_ID, key=f"prior-{i}", status="published", url=f"https://old/{i}", post_id=i + 1)
        result = _post(cfg, rec)
        prompt = json.dumps(model_calls, ensure_ascii=False).lower()
        if count:
            assert result.status != "published", result
            assert "use a different video" in str(result.error).lower()
            assert not browser["open"] and not browser["upload"]
            assert re.search(rf"already posted {count} time(?:s)? before", prompt), prompt
        else:
            assert result.status == "published", result
            assert browser["open"] and browser["upload"]
            assert "never been posted before" in prompt
    finally:
        conn.close()


@pytest.mark.parametrize(
    "account,platform,status,url,expected_count",
    [
        ("ig2", "instagram", "published", "https://old/1", 1),
        ("yt1", "youtube", "published", "https://old/2", 1),
        ("ig1", "instagram", "published", "https://old/3", 1),
        ("ig2", "youtube", "failed", None, 0),
        ("ig2", "youtube", "failed", "https://old/4", 1),
        ("ig2", "youtube", "pending", "https://old/5", 1),
        ("ig2", "youtube", "published", "https://old/6", 0),
    ],
)
def test_cb9_history_uses_clip_and_key_across_accounts_and_platforms(
    tmp_path, monkeypatch, account, platform, status, url, expected_count
):
    cfg, conn, _root, _camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch)
    try:
        history_clip = "other-clip" if url == "https://old/6" else CLIP_ID
        history_key = "other-clip-key" if url == "https://old/6" else "prior-key"
        _insert_history(conn, clip_id=history_clip, key=history_key, status=status, url=url,
                        account_id=account, platform=platform)
        result = _post(cfg, rec)
        text = json.dumps(model_calls, ensure_ascii=False).lower()
        if account != "ig1" and platform == "instagram" and status == "published" and history_clip == CLIP_ID:
            assert result.status != "published", result
            assert "same file already posted" in str(result.error).lower()
            assert model_calls == [] and not browser["open"]
            return
        if expected_count:
            assert result.status != "published", result
            assert re.search(rf"already posted {expected_count} time(?:s)? before", text), text
            assert "use a different video" in str(result.error).lower()
            assert not browser["open"]
        else:
            assert result.status == "published", result
            assert "never been posted before" in text
            assert browser["open"]
    finally:
        conn.close()


def test_cb9_same_key_excluded_but_other_clips_do_not_count(tmp_path, monkeypatch):
    cfg, conn, _root, _camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch)
    try:
        conn.execute("UPDATE posts SET post_url=? WHERE idempotency_key=?", ("https://self-key", POST_KEY))
        conn.commit()
        _insert_history(conn, clip_id="other", key="other-key", status="published", url="https://other", post_id=2)
        result = _post(cfg, rec)
        assert result.status == "published", result
        assert "never been posted before" in json.dumps(model_calls).lower()
        assert browser["open"]
    finally:
        conn.close()


def test_cb9_non_rule_campaign_rechecks_but_may_post_previously_used_clip(tmp_path, monkeypatch):
    cfg, conn, _root, _camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch, with_rule=False)
    try:
        _insert_history(conn, clip_id=CLIP_ID, key="prior", status="published", url="https://old")
        result = _post(cfg, rec)
        assert result.status == "published", result
        assert len(model_calls) >= 1
        assert browser["open"]
    finally:
        conn.close()


def test_cb9_never_posted_clip_with_matching_finished_proof_skips_model(tmp_path, monkeypatch):
    from autoclip import briefjudge, post as postmod

    cfg, conn, _root, camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch)
    try:
        rules = loop._extra_rules(conn, camp)
        current = loop.with_rules(conn, camp, "instagram")
        full_caption, title = postmod.paid_text("instagram", "A clean clip", [], None, current, rules)
        rows = briefjudge.guidance(loop.campaign_checklist(conn, current), "instagram")
        evidence_path = Path(rec.path).with_suffix(".evidence.json")
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        evidence["clipster_review"] = {
            "instagram": briefjudge._proof_key(rows, evidence["clip_sha256"], full_caption, title,
                                                  evidence.get("source_origin_url", ""), "instagram")
        }
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        result = _post(cfg, rec)
        assert result.status == "published", result
        assert model_calls == []
        assert browser["open"]
    finally:
        conn.close()


def test_cb9_prior_post_invalidates_matching_finished_proof(tmp_path, monkeypatch):
    from autoclip import briefjudge, post as postmod

    cfg, conn, _root, camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch)
    try:
        rules = loop._extra_rules(conn, camp)
        current = loop.with_rules(conn, camp, "instagram")
        full_caption, title = postmod.paid_text("instagram", "A clean clip", [], None, current, rules)
        rows = briefjudge.guidance(loop.campaign_checklist(conn, current), "instagram")
        evidence_path = Path(rec.path).with_suffix(".evidence.json")
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        evidence["clipster_review"] = {
            "instagram": briefjudge._proof_key(rows, evidence["clip_sha256"], full_caption, title,
                                                  evidence.get("source_origin_url", ""), "instagram")
        }
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        _insert_history(conn, clip_id=CLIP_ID, key="prior", status="published", url="https://old")
        result = _post(cfg, rec)
        assert result.status != "published", result
        assert "use a different video" in str(result.error).lower()
        assert any("already posted 1 time" in prompt.lower() for prompt in model_calls)
        assert not browser["open"]
    finally:
        conn.close()


@seed(20261230)
@settings(max_examples=24, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(rows=st.lists(st.tuples(
    st.sampled_from(["ig1", "ig2", "yt1"]),
    st.sampled_from(["instagram", "youtube"]),
    st.sampled_from(["published", "failed", "pending", "unknown"]),
    st.sampled_from([None, "", "https://old.example/post"]),
    st.sampled_from([CLIP_ID, "other-clip"]),
    st.sampled_from([POST_KEY, "old-key"]),
), min_size=0, max_size=8))
def test_CB9_generated_post_rows_match_independent_u_model(tmp_path, monkeypatch, rows):
    cfg, conn, _root, _camp, rec, browser, model_calls = _setup(tmp_path, monkeypatch)
    try:
        distinct_rows = []
        seen_keys = set()
        for row in rows:
            if row[5] == POST_KEY:
                continue
            if row[5] not in seen_keys:
                distinct_rows.append(row)
                seen_keys.add(row[5])
        expected = sum(
            1 for account, platform, status, url, clip_id, key in distinct_rows
            if clip_id == CLIP_ID and key != POST_KEY and (status == "published" or bool(url))
        )
        duplicate_guard = any(
            account != "ig1" and platform == "instagram" and status in {"published", "unknown", "lost"}
            and clip_id == CLIP_ID
            for account, platform, status, url, clip_id, key in distinct_rows
        )
        for i, (account, platform, status, url, clip_id, key) in enumerate(distinct_rows, 1):
            _insert_history(conn, clip_id=clip_id, key=key, status=status, url=url,
                            account_id=account, platform=platform, post_id=i)
        result = _post(cfg, rec)
        prompt = json.dumps(model_calls, ensure_ascii=False).lower()
        if duplicate_guard:
            assert result.status != "published", (expected, result, rows)
            assert "same file already posted" in str(result.error).lower(), (result, rows)
            assert model_calls == [] and not browser["open"], rows
        elif expected:
            assert result.status != "published", (expected, result, rows)
            assert re.search(rf"already posted {expected} time(?:s)? before", prompt), (expected, prompt, rows)
            assert not browser["open"], rows
        else:
            assert result.status == "published", (expected, result, rows)
            assert "never been posted before" in prompt, (expected, prompt, rows)
            assert browser["open"], rows
    finally:
        conn.close()
