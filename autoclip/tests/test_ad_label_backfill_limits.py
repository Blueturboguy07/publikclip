"""DL5: 10-per-run and 30-per-day backfill limits over multiple runs and across midnight in real headless Chromium."""
from __future__ import annotations

import pytest

from datetime import datetime, timezone

from autoclip import adlabel, db
from autoclip.post import PAID_PROMOTION_PREFIX
from test_ad_label_backfill_ops import _seed_yt_post, ops_env  # noqa: F401

def test_limits_ten_per_run_and_thirty_per_day_across_midnight(ops_env):
    env, srv, clock = ops_env
    originals = {}
    keys = {}
    total = 32
    for idx in range(1, total + 1):
        vid = f"LIMVID{idx:05d}"
        originals[vid] = dict(srv.add_video(vid, title=f"Title {idx}", description=f"Desc {idx}"))
        keys[vid] = _seed_yt_post(env, idx=idx, video_id=vid, title=f"Title {idx}", description=f"Desc {idx}")

    def count_updated() -> int:
        return sum(1 for vid in originals if srv.snapshot(vid)["paid_promotion"])

    # Run 1 (10:00 day 1): at most 10 updated.
    rep1 = adlabel.backfill(env.conn, env.cfg)
    assert sum(1 for r in rep1 if r["action"] == "verified") == 10
    assert count_updated() == 10

    # Run 2 (11:00 day 1): 10 more -> 20 total.
    clock[0] = datetime(2026, 12, 27, 11, 0, 0, tzinfo=timezone.utc)
    rep2 = adlabel.backfill(env.conn, env.cfg)
    assert sum(1 for r in rep2 if r["action"] == "verified") == 10
    assert count_updated() == 20

    # Run 3 (12:00 day 1): 10 more -> 30 total (daily limit reached).
    clock[0] = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    rep3 = adlabel.backfill(env.conn, env.cfg)
    assert sum(1 for r in rep3 if r["action"] == "verified") == 10
    assert count_updated() == 30

    # Run 4 (23:30 day 1, still same UTC/pacing day): stops at daily limit 30, 0 more updated.
    clock[0] = datetime(2026, 12, 27, 23, 30, 0, tzinfo=timezone.utc)
    rep4 = adlabel.backfill(env.conn, env.cfg)
    assert any(r["action"] == "stop" and "30" in r["reason"] for r in rep4), rep4
    assert count_updated() == 30

    # Run 5 (00:15 day 2, after midnight): daily counter resets, remaining 2 updated!
    clock[0] = datetime(2026, 12, 28, 0, 15, 0, tzinfo=timezone.utc)
    rep5 = adlabel.backfill(env.conn, env.cfg)
    assert sum(1 for r in rep5 if r["action"] == "verified") == 2
    assert count_updated() == total

    for vid, orig in originals.items():
        after = srv.snapshot(vid)
        assert after["paid_promotion"] is True
        assert after["description"] == f"#ad {orig['description']}"
        assert after["save_count"] == 1
        assert after["title"] == orig["title"]
        assert after["video_blob_sha256"] == orig["video_blob_sha256"]
        assert after["deleted"] is False
        assert db.kv_get(env.conn, f"{PAID_PROMOTION_PREFIX}{keys[vid]}") == "confirmed"


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: real headless Chromium needs subprocess and loopback sockets."""
