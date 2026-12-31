"""Scripted HS2 writer and checker for the speech fixtures."""

import re

ANGLES = ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")
LINE_FIELDS = {"index", "claim", "proof", "key", "against", "misheard", "named", "named_right",
               "verdict", "clear", "complete", "odd", "pull"}


def answer_headline(prompt, schema, line_for):
    """Use line_for(speech) -> (headline, who, proof, pull) for a known cut."""
    fields = set(schema["properties"])
    writer = fields == {"quotes", *ANGLES}
    checker = fields in ({"person", "lines"}, {"person", "lines", "about"})
    if not (writer or checker):
        raise AssertionError(f"Unknown headline question: {sorted(fields)}")

    _, label, tail = prompt.partition("=== The clip, every word ===\n")
    speech, end, _ = tail.partition("\n\n=== After the clip")
    assert label and end, "Headline prompt must identify the finished cut"
    text, who, proof, pull = line_for(speech)
    assert proof in speech and len(proof.split()) >= 3

    if writer:
        for angle in ANGLES:
            assert set(schema["properties"][angle]["properties"]) == {"text", "who", "basis"}
        return {**{angle: {"text": text, "who": who, "basis": proof} for angle in ANGLES}, "quotes": []}

    line_schema = schema["properties"]["lines"]["items"]
    assert set(line_schema["properties"]) == set(line_schema["required"]) == LINE_FIELDS
    _, label, tail = prompt.partition("=== Lines ===\n")
    assert label, "Headline checker must identify the lines it is asking about"
    asked = re.findall(r"^\[(\d+)\] (.+)$", tail, re.MULTILINE)
    assert asked and all(line == text for _, line in asked), asked
    return {"person": "", "lines": [
        {"index": int(index), "claim": text, "proof": [proof], "key": proof, "against": [],
         "misheard": "", "named": "", "named_right": True, "verdict": "true",
         "clear": True, "complete": True, "odd": True, "pull": pull}
        for index, _ in asked
    ]}


FRAME_LINE_FIELDS = LINE_FIELDS | {"shown_in", "wrong_in", "never_seen"}


def answer_frame_headline(prompt, schema, images, *, text, who, basis, pull=8.0):
    """Scripted HS2/HS11 planner and checker for a wordless clip written from its frames."""
    fields = set(schema["properties"])
    if "sendability" in fields and "hook_variants" in fields:
        assert images, "Frame-written plan must pass sampled frames"
        hv = schema["properties"]["hook_variants"]["properties"]
        for angle in ANGLES:
            assert set(hv[angle]["properties"]) == {"text", "who", "basis"}
        return {
            "sendability": 8,
            "niche_fit": 8,
            "payoff_complete": 8,
            "payoff_sentence": 0,
            "violates_brief": False,
            "violation_reason": "",
            "sponsor_read": False,
            "sensitive_topic": False,
            "vo_line": "",
            "vo_position": "hook",
            "hook_variants": {
                **{angle: {"text": text, "who": who, "basis": basis} for angle in ANGLES},
                "quotes": [],
            },
        }
    if fields in ({"person", "frames", "lines"}, {"person", "frames", "lines", "about"}):
        assert images, "Frame-written checker must pass sampled frames"
        line_schema = schema["properties"]["lines"]["items"]
        assert set(line_schema["properties"]) == set(line_schema["required"]) == FRAME_LINE_FIELDS
        _, label, tail = prompt.partition("=== Lines ===\n")
        assert label, "Headline checker must identify the lines it is asking about"
        asked = re.findall(r"^\[(\d+)\] (.+)$", tail, re.MULTILINE)
        assert asked and all(line == text for _, line in asked), asked
        shown = list(range(1, min(len(images), 4) + 1))
        return {
            "person": "",
            "frames": [basis for _ in images],
            "lines": [
                {"index": int(index), "claim": text, "proof": [], "key": "", "against": [],
                 "misheard": "", "named": "", "named_right": True,
                 "shown_in": shown, "wrong_in": [], "never_seen": "",
                 "verdict": "true", "clear": True, "complete": True, "odd": True, "pull": pull}
                for index, _ in asked
            ],
        }
    raise AssertionError(f"Unknown frame-headline question: {sorted(fields)}")
