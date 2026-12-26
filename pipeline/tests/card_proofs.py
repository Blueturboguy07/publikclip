"""Gives the made-up model answers of the older tests what a card now needs (docs/INVARIANTS.md, CARD7 and CARD13).

A fake model that writes a card also has to say which words of the clip carry it, and it has to answer when the card of a
cut clip is asked for again. `proves_cards` adds both to a fake's `generate_json`: the proof is copied from the clip text in
the prompt, and the second asking gets back the card the fake planned. Nothing else of the fake's answers changes.
"""

from __future__ import annotations

import functools
import re

_ON_SCREEN = "the picture on screen"   # a proof for clips written from their frames (any that is not empty)


def _proof(prompt: str, index: int) -> str:
    """Up to eight words that stand together in the clip's block of the prompt."""
    parts = re.split(r"=== Clip (\d+)", prompt)
    block = next((parts[i + 1] for i in range(1, len(parts) - 1, 2) if int(parts[i]) == index), prompt)
    if "Every word of the clip:" in block:
        lines = [block.split("Every word of the clip:")[1].strip().split("\n")[0]]
    else:
        lines = re.findall(r"^\[\d+\] (.+)$", block.split("\n\nRules.")[0], re.M)
    words = " ".join(re.sub(r"\[pause [^\]]*\]", "", line) for line in lines).split()
    return " ".join(words[:8]) or _ON_SCREEN


def proves_cards(generate_json):
    @functools.wraps(generate_json)
    def wrapper(self, prompt, schema, images=None):
        props = (schema or {}).get("properties", {})
        items = ((props.get("clips") or {}).get("items") or {}).get("properties") or {}
        planned = self.__dict__.setdefault("_planned_cards", {})
        asked = [int(n) for n in re.findall(r"=== Clip (\d+)", prompt)]
        if "context_card" in items and "sendability" not in items:       # asked again for the cut (CARD13)
            return {"clips": [{"index": n, "context_card": planned.get(n, ""), "card_proof": _proof(prompt, n)}
                              for n in asked]}
        answer = generate_json(self, prompt, schema, images)
        if not isinstance(answer, dict):
            return answer
        if "context_card" in answer:
            entries = [(asked[0] if asked else 0, answer)]
        else:
            entries = [(e["index"], e) for e in answer.get("clips") or [] if isinstance(e, dict) and "context_card" in e]
        for index, entry in entries:
            planned[index] = entry["context_card"]
            if entry["context_card"]:
                entry.setdefault("card_proof", _proof(prompt, index))
        return answer

    return wrapper
