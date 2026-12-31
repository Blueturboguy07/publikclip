from types import SimpleNamespace as NS

from autoclip import clip


def test_a_wordless_clip_is_captioned_with_the_words_written_from_its_frames():
    camp = NS(id="c", title="Baseball edits", brief_text="Make baseball edits.", kind="clipping", score_factors={},
              required_tags=[], required_mentions=[])
    entry = {"text_from_frames": True, "mode": "action", "hook_overlay": {"text": "Backflip catch at the wall"},
             "context_card": {"text": "Coach RAC plays outfield for the Savannah Bananas"}}
    score = {"mode": "action", "summary": "High-intensity gameplay action moment."}
    hook, _tags = clip._topical_from(entry, score, camp)
    assert hook == "Backflip catch at the wall. Coach RAC plays outfield for the Savannah Bananas"
