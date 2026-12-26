"""No raw speaker code of the transcript (S0, S1, SPEAKER_1) reaches a caption, title, hook or card."""
from __future__ import annotations

import pytest

from autoclip.compliance import SPEAKER_CODE_RE, check_clip_and_caption_compliance
from conftest import make_campaign


@pytest.mark.parametrize("text", [
    "S0 says he pivoted to meet everyone in crypto", "before S1 abruptly shifts to praising him", "S1's answer", "(S2) laughs",
    "SPEAKER_1 explains", "Speaker 0: hello", "speaker-03 agrees", "SPEAKER_00"])
def test_codes_are_found(text):
    assert SPEAKER_CODE_RE.search(text)


@pytest.mark.parametrize("text", [
    "Samsung Galaxy S9 hands on", "S2 finale", "S1E3 is out", "S1 E3 is out", "Season S2", "Galaxy S26 Ultra", "PS5 vs PS4",
    "the speakers 20 years on", "US1 highway", "#S1", "S3 trailer", "in the 1980s", "@s1"])
def test_ordinary_words_are_not(text):
    assert not SPEAKER_CODE_RE.search(text)


@pytest.mark.parametrize("where", ["caption", "second line", "title", "hook", "card"])
def test_every_surface_is_checked(where):
    meta = {"hook_overlay_text": "S0 is sure" if where == "hook" else "A clean hook",
            "layers": [{"type": "card", "text": "S1 founded it" if where == "card" else "A clean card"}]}
    bundle = {"caption": {"caption": "S0 says no", "second line": "Fine\n\nS1 says yes"}.get(where, "Fine"),
              "hashtags": [], "title": "S1 reacts" if where == "title" else "Fine"}
    camp = make_campaign(required_tags=[], required_mentions=[])
    got = check_clip_and_caption_compliance(camp, meta, bundle, "youtube")
    assert any(r.startswith("speaker_code:") for r in got), got
