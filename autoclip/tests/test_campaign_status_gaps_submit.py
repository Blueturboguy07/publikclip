"""Pause detection on the submit page: gaps found by mutation testing (ROUND-BEHAVIOURS.md statements 3, 4, 12, 13).

Written from the behaviour statements and the public names only (submit.submit, submit.contentrewards.submit_post and
paused_campaign_line, campaignstatus.latest). Nothing here reads a function body under autoclip/src.

Harness. The same as test_contentrewards_submit_form.py: the REAL patchright and Chrome (headless) through
tests/realbrowser.py, a fake contentrewards.com served from request interception (no network), the public
`autoclip.submit.submit` entry point. `PausedSite` is that module's `Site` with the lines of the marketplace page
under test added to the body, and with the "Submit clip" button (the one on the campaign page) enabled, disabled or
absent.
"""
from __future__ import annotations

import json
import re

import pytest

from test_campaign_paused import cs, notices, warning_events, world_text
from test_contentrewards_submit_form import (  # noqa: F401  (fixtures re-exported on purpose)
    CAMPAIGN_URL,
    POST_URL,
    Site,
    env,
    evidence_files,
    guards,
    make_post,
    run_submit,
    statuses,
    sub_rows,
)

OPEN_BUTTON = '<button id="open">Submit clip</button>'
PAUSE_PREFIX = "campaign paused: "


class PausedSite(Site):
    """The campaign page with extra visible lines (`lines`) and the page's Submit clip button as `button`:
    "enabled" (as the plain Site), "disabled" (present, disabled) or "absent" (not on the page at all)."""

    def __init__(self, lines: tuple[str, ...] = (), button: str = "enabled", **kw):
        super().__init__(**kw)
        self.lines, self.button = lines, button

    def html(self) -> str:
        html = super().html()
        if self.button == "disabled":
            assert OPEN_BUTTON in html
            html = html.replace(OPEN_BUTTON, '<button id="open" disabled>Submit clip</button>')
        elif self.button == "absent":
            assert OPEN_BUTTON in html
            html = html.replace(OPEN_BUTTON, '<span id="open"></span>')
        body = "".join(f"<p>{line}</p>" for line in self.lines)
        return html.replace("<h1>Clip the Daily Podcast</h1>", "<h1>Clip the Daily Podcast</h1>" + body, 1)


def closing_reasons(env) -> list[str]:
    """Every text value of the submission rows that starts with the pause closure prefix."""
    out: list[str] = []
    for row in env.conn.execute("SELECT * FROM submissions").fetchall():
        out += [str(v) for v in tuple(row) if isinstance(v, str) and v.startswith(PAUSE_PREFIX)]
    return out


def go(env, run_submit, make_post, site):
    pid = make_post()
    result, calls = run_submit(site, pid)
    return pid, result, calls


# ================================================================================================================
# paused_campaign_line (pure)
# ================================================================================================================
def line_of(text):
    from autoclip.submit import contentrewards as cr

    return cr.paused_campaign_line(text)


@pytest.mark.parametrize("text, expected", [
    ("Paused", "Paused"),
    ("Welcome\nPaused by the brand since Dec 15\nSubmit clip", "Paused by the brand since Dec 15"),
    ("Welcome\nOut of budget since Dec 7", "Out of budget since Dec 7"),
    ("Welcome\nThe brand requested a refund. Payouts are on hold", "The brand requested a refund. Payouts are on hold"),
    ("Welcome\nThis campaign was refunded by the brand", "This campaign was refunded by the brand"),
    ("Welcome\nPAUSED BY THE BRAND", "PAUSED BY THE BRAND"),
    ("welcome\nout of budget", "out of budget"),
    ("Welcome\nRefund", "Refund"),
    ("Welcome\nREFUNDED", "REFUNDED"),
])
def test_s3_paused_campaign_line_returns_the_line_that_mentions_the_pause(text, expected):
    assert line_of(text) == expected


def test_s3_a_bare_paused_label_and_an_out_of_budget_line_give_the_out_of_budget_line_in_either_order():
    # statement 3 bullet 2 (the reason uses the out of budget line, not the bare label, in either order); bullet 4 says
    # "the first line that mentions ...", which only differs from this when a bare label comes first (see the report)
    assert line_of("Welcome\nPaused\nOut of budget since Dec 7") == "Out of budget since Dec 7"
    assert line_of("Welcome\nOut of budget since Dec 7\nPaused") == "Out of budget since Dec 7"


@pytest.mark.parametrize("text", ["", None, "   ", "\n\n", "Welcome to the campaign\nSubmit your clip\nPayouts every Friday",
                                  "Accepting submissions", "budget is fine"])
def test_s3_paused_campaign_line_is_none_when_nothing_mentions_a_pause(text):
    assert line_of(text) is None


@pytest.mark.parametrize("n, expected_len", [(199, 199), (200, 200), (201, 200), (500, 200)])
def test_s3_paused_campaign_line_never_returns_more_than_200_characters(n, expected_len):
    line = "Paused " + "x" * (n - len("Paused "))
    assert len(line) == n
    got = line_of("Welcome\n" + line)
    assert got is not None and len(got) == expected_len
    assert got == line[:200]


# ================================================================================================================
# statement 3: pause detection when the submit page is driven
# ================================================================================================================
def assert_closed_as_paused(env, pid, result, calls, text_after_prefix: str | None = None):
    rows = sub_rows(env, pid)
    assert rows == [], f"LI3/LI4: stopped intake inside 30m window writes no final row: {rows}"  # LI3, LI4
    assert str(result.status).lower() == "campaign_not_accepting", result  # LI3, LI4
    ref = str(result.marketplace_ref or "")
    assert ref.startswith(PAUSE_PREFIX), f"LI3: reason starts with {PAUSE_PREFIX!r}, got {ref!r}"  # LI3
    if text_after_prefix is not None:
        assert ref.startswith(PAUSE_PREFIX + text_after_prefix), ref  # LI3
    reading = cs.latest(env.conn, "cr-1")
    assert reading is not None and reading.accepting is False
    assert len(warning_events(env, "cr-1")) == 1, warning_events(env, "cr-1")
    assert len(notices(env)) == 1, notices(env)


def test_s3_an_absent_button_and_the_single_word_paused_closes_the_submission_in_one_try(env, run_submit, make_post):
    pid, result, calls = go(env, run_submit, make_post, PausedSite(lines=("Paused",), button="absent"))
    assert_closed_as_paused(env, pid, result, calls, "Paused")
    assert len(calls) == 1, "one try"


@pytest.mark.parametrize("order", [("Paused", "Out of budget since Dec 7"), ("Out of budget since Dec 7", "Paused")])
def test_s3_a_bare_paused_label_and_an_out_of_budget_line_use_the_out_of_budget_line_in_either_order(
        env, run_submit, make_post, order):
    pid, result, calls = go(env, run_submit, make_post, PausedSite(lines=order, button="absent"))
    assert_closed_as_paused(env, pid, result, calls)
    ref = str(result.marketplace_ref or "")
    assert ref.startswith(PAUSE_PREFIX + "Out of budget since Dec 7"), ref  # LI3, LI4
    assert ref != PAUSE_PREFIX + "Paused", "the bare label must not win"  # LI3, LI4


def test_s3_a_disabled_button_and_the_paused_by_the_brand_line_closes_exactly_like_an_absent_one(env, run_submit, make_post):
    pid, result, calls = go(env, run_submit, make_post,
                            PausedSite(lines=("Paused by the brand since Dec 15",), button="disabled"))
    assert_closed_as_paused(env, pid, result, calls, "Paused by the brand since Dec 15")
    assert len(calls) == 1, "one try"
    assert result.status == "campaign_not_accepting"  # LI3, LI4


def test_s3_a_paused_closure_is_not_retried_on_a_second_submit_call(env, run_submit, make_post):
    pid, result, calls = go(env, run_submit, make_post, PausedSite(lines=("Paused",), button="absent"))
    first_calls = len(calls)
    again, calls = run_submit(PausedSite(lines=("Paused",), button="absent"), pid)
    assert sub_rows(env, pid) == []  # LI4: no final row while inside 30m retry window
    assert str(again.status).lower() == "campaign_not_accepting"  # LI3, LI4
    assert len(warning_events(env, "cr-1")) == 1 and len(notices(env)) == 1, "no second warning or notice"
    assert first_calls == 1


# ================================================================================================================
# statement 4: an enabled button with incidental words is a normal submission
# ================================================================================================================
INCIDENTAL = (
    "Clips are refunded if the brand removes them.",
    "Your payout is paused while a clip is under review.",
    "If the campaign runs out of budget, remaining clips are not paid.",
)


def test_s4_an_enabled_button_with_incidental_words_submits_normally(env, run_submit, make_post):
    from datetime import datetime, timedelta, timezone

    ts = datetime.now(timezone.utc) - timedelta(minutes=10)
    cs.record(env.conn, "cr-1", cs.Reading(accepting=True, reason="accepting", ts=ts))
    pid, result, calls = go(env, run_submit, make_post, PausedSite(lines=INCIDENTAL, button="enabled"))
    assert statuses(env, pid) == ["submitted"], (statuses(env, pid), getattr(result, "marketplace_ref", None))
    assert str(result.status).lower() == "submitted"
    assert closing_reasons(env) == []
    assert "campaign paused" not in world_text(env, result)
    assert warning_events(env) == [] and notices(env) == []
    reading = cs.latest(env.conn, "cr-1")
    assert reading is not None and reading.accepting is True, "the stored reading is not turned into not accepting"


# ================================================================================================================
# statement 13: caps and evidence on the submit page
# ================================================================================================================
def test_s13_the_closure_text_after_the_prefix_is_at_most_200_characters(env, run_submit, make_post):
    long_line = "Paused by the brand " + "because of a very long explanation " * 20
    assert len(long_line) > 400
    pid, result, calls = go(env, run_submit, make_post, PausedSite(lines=(long_line,), button="absent"))
    assert sub_rows(env, pid) == [] and str(result.status).lower() == "campaign_not_accepting"  # LI3, LI4
    ref = str(result.marketplace_ref or "")
    assert ref.startswith(PAUSE_PREFIX), ref  # LI3
    assert len(ref[len(PAUSE_PREFIX):]) <= 200, len(ref)
    reading = cs.latest(env.conn, "cr-1")
    assert reading is not None and len(reading.reason) <= 200


def test_s13_a_paused_finding_saves_an_evidence_screenshot_labelled_paused(env, run_submit, make_post):
    pid, result, calls = go(env, run_submit, make_post,
                            PausedSite(lines=("Paused by the brand since Dec 15",), button="absent"))
    assert sub_rows(env, pid) == [] and str(result.status).lower() == "campaign_not_accepting"  # LI3, LI4
    shots = [p for p in evidence_files(env, "paused") if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
    assert shots, f"no screenshot with 'paused' in its name under {env.home}"
    assert all(p.stat().st_size > 0 for p in shots)
