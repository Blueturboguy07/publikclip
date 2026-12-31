"""G20 and G21: draft_form_present on a real page (real patchright and headless Chrome through tests/realbrowser.py, as
test_contentrewards_submit_form.py does; the page is set from a string, no network).

Written from the coordinator's statements and the existing harness only; nothing here reads a function body under
autoclip/src. Call shape taken from the statements: `autoclip.submit.contentrewards.draft_form_present(page) -> bool`.
"""
from __future__ import annotations

import tempfile

import pytest

from realbrowser import real_patchright
from test_contentrewards_submit_form import guards  # noqa: F401  (fixture re-exported: lets the real browser start)


@pytest.fixture
def page(guards):
    real = real_patchright()["sync_api"]
    with real.sync_playwright() as pw, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        ctx = pw.chromium.launch_persistent_context(user_data_dir=profile, channel="chrome", headless=True)
        try:
            yield ctx.new_page()
        finally:
            ctx.close()


def present(page, body: str) -> bool:
    from autoclip.submit import contentrewards as sub

    page.set_content(f"<!doctype html><html><body><h1>Matchday FC Clips</h1>{body}</body></html>")
    return sub.draft_form_present(page)


@pytest.mark.parametrize("body", [
    "<h2>Submit a draft to Matchday FC for review</h2><button type='button'>Send</button>",
    "<button type='button'>Submit a draft</button>",
], ids=["heading", "button"])
def test_G20_the_phrase_alone_without_a_file_input_and_without_a_link_input_is_not_a_draft_form(page, body):
    assert present(page, body) is False


def test_G21_a_plain_paragraph_with_the_phrase_and_a_file_input_and_no_link_input_is_a_draft_form(page):
    body = ("<p>Submit a draft to Matchday FC for review</p>"
            "<input id='draftfile' type='file' name='draft' accept='video/*'><button type='button'>Send</button>")
    assert present(page, body) is True
