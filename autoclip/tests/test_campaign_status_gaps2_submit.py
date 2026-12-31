"""One more submit page rule of the paused-campaign work (statement F1), from the behaviour statement and the public
names only. Nothing here reads a function body under autoclip/src.

F1: a 250 character page line gives a closure text of exactly 200 characters, in the stored reading and in the
submission ref after its prefix (the older caps test only says "at most 200").

It lives in its own file because it needs the submit harness `env` fixture (a real headless Chrome and a fake
contentrewards.com), which has the same name as the loop world `env` fixture of test_campaign_paused.py.
"""
from __future__ import annotations

from test_campaign_paused import cs
from test_campaign_status_gaps_submit import PAUSE_PREFIX, PausedSite, closing_reasons, go  # noqa: F401
from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    env,
    guards,
    make_post,
    run_submit,
    sub_rows,
)


def test_F1_a_250_character_page_line_gives_a_closure_text_of_exactly_200_characters(env, run_submit, make_post):
    line = "Paused by the brand " + "z" * 230       # no space near the cut, so a trimmed cut cannot be 199 characters
    assert len(line) == 250
    pid, result, calls = go(env, run_submit, make_post, PausedSite(lines=(line,), button="absent"))
    assert sub_rows(env, pid) == [] and str(result.status).lower() == "campaign_not_accepting"  # LI3, LI4
    ref = str(result.marketplace_ref or "")
    assert ref.startswith(PAUSE_PREFIX), ref  # LI3
    text = ref[len(PAUSE_PREFIX):]
    assert len(text) == 200, len(text)
    assert line.startswith(text)
    reading = cs.latest(env.conn, "cr-1")
    assert reading is not None and reading.accepting is False
    assert len(reading.reason) == 200, len(reading.reason)
    assert line.startswith(reading.reason)
