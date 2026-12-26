"""EC5: without an exact caption, and with at most one disclosure tag required, nothing changes.

The expected texts are in fixtures/exact_caption_ec5.json, recorded from the code before the change. These tests pass on
that code and must keep passing.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from exactkit import (ACCOUNT_OF, EC5_CAMPAIGNS, EC5_CLIPS, ec5_cases, ec5_outputs, make_world, post_until_tried)

FROZEN = json.loads((Path(__file__).parent / "fixtures" / "exact_caption_ec5.json").read_text(encoding="utf-8"))
CASES = {c["id"]: c for c in ec5_cases()}


def test_ec5_every_recorded_case_is_written_as_before():
    assert set(FROZEN) == set(CASES), "the case list and the recording do not match"
    wrong = {i: (FROZEN[i], got) for i, c in CASES.items() if (got := ec5_outputs(c)) != FROZEN[i]}
    assert not wrong, f"{len(wrong)} of {len(CASES)} changed, first: {next(iter(wrong.items()))}"


@seed(20261223)
@settings(max_examples=200, deadline=None, database=None)
@given(case_id=st.sampled_from(sorted(CASES)), times=st.integers(1, 3))
def test_ec5_property_recorded_texts_whatever_was_built_before(case_id, times):
    """Any case, asked for any number of times in any order, gives its recorded caption, hashtags and title."""
    for _ in range(times):
        assert ec5_outputs(CASES[case_id]) == FROZEN[case_id]


E2E = ["instagram|gaming|2|0", "instagram|gaming|3|1", "instagram|podcasts|1|0", "instagram|gaming|4|0",
       "youtube|gaming|2|0", "youtube|gaming|3|1", "youtube|podcasts|1|0", "youtube|podcasts|7|0"]


@pytest.mark.parametrize("case_id", E2E)
def test_ec5_the_typed_text_is_the_recorded_one(make_env, monkeypatch, tmp_path, case_id):
    """The same through the post stage down to the upload driver."""
    case, want = CASES[case_id], FROZEN[case_id]
    w = make_world(make_env, monkeypatch, tmp_path, niche=case["niche"])
    camp, spec = EC5_CAMPAIGNS[case["campaign"]], EC5_CLIPS[case["clip"]]
    cid = w.add_paid("e2e", case["platform"], campaign="ec5", hook=spec["hook"], **camp)
    payload = json.loads(w.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
    payload.update(hashtags=spec["candidates"], title="A moment worth seeing")
    w.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), cid))
    w.conn.commit()

    tries = post_until_tried(w, cid)
    assert tries, f"not posted on {ACCOUNT_OF[case['platform']]}: {w.rows('SELECT status, json FROM clips')}"
    if case["platform"] == "instagram":
        assert tries[0]["text"] == want["typed"]
    else:
        assert tries[0]["text"] == want["youtube_description"]
        assert tries[0]["title"] == want["youtube_title"]


OWN = json.loads((Path(__file__).parent / "fixtures" / "exact_caption_ec5_own_tags.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", OWN, ids=lambda c: f"{c['platform']}-{c['own']}-{len(c['required'])}")
def test_ec5_the_clips_own_disclosure_tag_stays_when_the_campaign_requires_none(case):
    """Recorded at commit 0e54802 by fixtures/record_exact_caption_ec5_own_tags.py."""
    from conftest import make_campaign

    from autoclip import loop
    from autoclip.types import ClipRecord

    camp = make_campaign(id="ec5", platforms=[case["platform"]], required_tags=case["required"], required_mentions=[])
    clip = ClipRecord(id="7", campaign_id="ec5", source_sha256="s", path="/nonexistent/ec5.mp4", duration_s=32.0,
                      caption_text="Two enemies and one bullet left.", hashtags=[case["own"], "#podcast", "#startup"],
                      title="A moment worth seeing")
    caption, tags, title = loop.build_caption(clip, camp, case["platform"], "podcasts")
    assert [caption, list(tags), title] == case["expected"]
