"""Rule CR16 (docs/INVARIANTS.md): staying online is our conduct, not something a video shows.

Written from CR16 and the public contract `clipsterbrief.checklist`, `clipsterbrief.blocking_row`,
`briefjudge.checklist/guidance/review`. No network, no real browser.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import briefjudge, clipsterbrief, db
from conftest import make_campaign
from test_clipster_brief import CAMP_ID_A, _fresh_env, _install_mock_llm_for_briefjudge


def _camp(rows):
    snap = clipsterbrief.snapshot([clipsterbrief.row(kind, text) for kind, text in rows], complete=True)
    return make_campaign(id=CAMP_ID_A, source="clipster", platforms=["instagram", "youtube"],
                         cpm_by_platform={"instagram": 2.0, "youtube": 2.0}, min_views=0,
                         score_factors={"clipster_brief": snap})


def _row(kind, text):
    rows = clipsterbrief.checklist(_camp([(kind, text)]))
    mine = [r for r in rows if r["quote"] == text]
    assert len(mine) == 1, rows
    return rows, mine[0]


def _assert_stay_online(kind, text):
    rows, r = _row(kind, text)
    assert r["category"] == "construction", r
    assert r["number"] not in [x["number"] for x in briefjudge.guidance(rows, "instagram")], r
    assert r["number"] not in [x["number"] for x in briefjudge.guidance(rows)], r
    assert clipsterbrief.blocking_row(rows) is None, r


RULE_EXAMPLES = [
    "Keep the post up for at least 30 days",
    "Posts must stay live until the campaign ends",
    "Do not delete your posts",
]

VARIANTS = [
    "Keep your post up for at least 30 days.",
    "Keep posts live for 14 days",
    "Videos must stay up for at least 60 days",
    "Posts must remain live until the campaign ends.",
    "Your video must remain public for at least 30 days",
    "Do not delete your videos",
    "Don't delete the post",
    "Posts must not be deleted",
    "Do not remove your posts before the campaign ends",
    "Keep the video online for 3 months",
]


@pytest.mark.parametrize("kind", ["do", "dont"])
@pytest.mark.parametrize("text", RULE_EXAMPLES)
def test_cr16_rule_examples(kind, text):
    _assert_stay_online(kind, text)


@pytest.mark.parametrize("text", VARIANTS)
def test_cr16_wording_variants(text):
    _assert_stay_online("do", text)


@pytest.mark.parametrize("text", [
    "Deleting your post before the campaign ends",
    "Delete posts within 30 days",
    "Removing or archiving your video",
])
def test_cr16_dont_list_entries(text):
    _assert_stay_online("dont", text)


NEAR_MISSES = [
    # length limits
    "Keep the video up to 30 seconds",
    "Videos must be at least 15 seconds long",
    # logos and watermarks
    "Keep the logo up for the whole video",
    "Keep the watermark on screen for at least 5 seconds",
    "Do not remove the watermark",
    "Do not delete the logo from the footage",
    # hiding stats
    "Do not hide your like count",
    "Keep view counts visible on your posts",
    # mixed sentences
    "Keep the post up for 30 days and tag @x",
    "Do not delete your posts and do not use music",
    "Posts must stay live until the campaign ends and show the product on screen",
    "Keep the post up for 30 days, with the logo visible",
    "Do not delete your posts or add competitor watermarks",
]


@pytest.mark.parametrize("kind", ["do", "dont"])
@pytest.mark.parametrize("text", NEAR_MISSES)
def test_cr16_near_misses_are_not_stay_online(kind, text):
    rows, r = _row(kind, text)
    reviewed = r["number"] in [x["number"] for x in briefjudge.guidance(rows, "instagram")]
    blocks = clipsterbrief.blocking_row(rows) is not None
    assert r["category"] != "construction" or reviewed, r
    if kind == "dont":
        assert reviewed or blocks, r


@pytest.mark.parametrize("kind", ["do", "dont"])
@seed(20261229)
@settings(max_examples=60, deadline=None, database=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    form=st.sampled_from([
        "Keep the post up for at least {n} {unit}",
        "Keep your posts up for {n} {unit}",
        "Posts must stay live for at least {n} {unit}",
        "Do not delete your posts for {n} {unit}",
    ]),
    n=st.integers(min_value=2, max_value=120),
    unit=st.sampled_from(["days", "weeks", "months"]),
    stop=st.sampled_from(["", "."]),
    extra=st.sampled_from(["", " and tag @x", " and keep the logo visible", " and do not add music"]),
)
def test_cr16_property_only_pure_stay_online_rows_leave_the_review(kind, form, n, unit, stop, extra):
    text = form.format(n=n, unit=unit) + extra + stop
    if not extra:
        _assert_stay_online(kind, text)
        return
    rows, r = _row(kind, text)
    reviewed = r["number"] in [x["number"] for x in briefjudge.guidance(rows, "instagram")]
    assert r["category"] != "construction" or reviewed, r


@pytest.mark.parametrize("kind,stay", [("do", RULE_EXAMPLES[0]), ("dont", RULE_EXAMPLES[2])])
def test_cr16_flow_stay_online_row_never_reaches_or_blocks_the_video_review(tmp_path: Path, monkeypatch, kind, stay):
    cfg, conn, root = _fresh_env(tmp_path, "cr16-")
    try:
        shown = "Show the product on screen during the reveal"
        camp = _camp([("do", shown), (kind, stay)])
        db.save_campaign(conn, camp, status="joined")
        rows = briefjudge.checklist(conn, camp, "", unread=[], has_visual=False)
        assert clipsterbrief.blocking_row(rows) is None, rows
        sent = briefjudge.guidance(rows, "instagram")
        assert [r["quote"] for r in sent] == [shown]

        clip = root / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42cr16-video")
        sha = hashlib.sha256(clip.read_bytes()).hexdigest()

        def _fake_ffmpeg(cmd, *_a, **_k):
            Path(cmd[-1]).write_bytes(clip.read_bytes())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_ffmpeg)
        # A reviewer that cannot prove anything about staying online: it only vouches for row 1.
        calls = _install_mock_llm_for_briefjudge(
            monkeypatch, cfg, lambda _b, _n: {"rows": [{"number": sent[0]["number"], "result": "pass"}]})
        token, err = briefjudge.review(cfg, sent, clip, sha, "Caption", "Title",
                                       "https://example.com/source", "instagram")
        assert err is None and token
        assert len(calls) == 1
        body = json.dumps(calls[0])
        assert shown in body and stay not in body
    finally:
        conn.close()
