"""Behaviours a mutation run left unpinned in the cover, title, draft and unreachable-page code (statements G1 to G19, G22).
G20 and G21 need a real browser page and are in test_all4_gaps_draft_form.py.

Written from the behaviour statements and the call shapes of the existing tests only (test_post_cover.py, test_title_lines.py,
test_draft_approval.py, test_campaign_unreachable.py, test_campaign_status_gaps_read.py). Nothing here reads a function
body under autoclip/src.

Call shapes taken from the coordinator's statements because no existing test shows them:
  * `autoclip.scout.contentrewards.parse_pre_approval(detail, campaign_id, html=None) -> bool`
  * `autoclip.submit.contentrewards.draft_form_present(page) -> bool`
  * `autoclip.campaignstatus.limited_reads(attempts=1, timeout_s=...)` as a context manager
  * `contains_text(text, needle)` (argument order as written in G6), looked up by name in the modules the brief lists,
    because its module is not named anywhere in the existing tests.
"""
from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import MIDDAY, make_campaign
from test_campaign_status_gaps_read import FakeClient, campaign, decoder, detail_page  # noqa: F401
from test_draft_approval import escaped
from test_post_cover import FakeRun, FakeTime, Status, JPEG, cover_mod, video, wait, youtube_mod  # noqa: F401

NOW = MIDDAY
SCRIPTS_CAMPAIGN_STATUS = True  # conftest: G16 to G18 call the real campaignstatus.read_public


def lines():
    return importlib.import_module("autoclip.post.lines")


def captions():
    return importlib.import_module("autoclip.post.captions")


def cs():
    return importlib.import_module("autoclip.campaignstatus")


def cr_scout():
    return importlib.import_module("autoclip.scout.contentrewards")


# ================================================================================================================
# G1 to G3: make_cover
# ================================================================================================================
def test_G1_an_ffmpeg_that_writes_a_file_but_returns_minus_9_gives_none(video):
    run = FakeRun(rc=-9, write="nonempty")
    assert cover_mod().make_cover(video, 12.0, run=run) is None
    assert len(run.calls) == 1


def test_G2_the_argument_after_ss_is_0_061_for_a_0_123_second_clip(video):
    run = FakeRun()
    cover_mod().make_cover(video, 0.123, run=run)
    argv = [str(a) for a in run.calls[0]]
    assert "-ss" in argv
    assert argv[argv.index("-ss") + 1] == "0.061", argv


def test_G3_the_element_after_frames_v_is_1(video):
    run = FakeRun()
    cover_mod().make_cover(video, 12.0, run=run)
    argv = [str(a) for a in run.calls[0]]
    assert "-frames:v" in argv
    assert argv[argv.index("-frames:v") + 1] == "1", argv


# ================================================================================================================
# G4: wait_processing
# ================================================================================================================
def test_G4_a_limit_of_10_seconds_and_a_video_still_processing_sleeps_5_and_5_and_notes_both_states(tmp_path):
    notes, ft, status, _ = wait(["Processing up to HD ... 5 minutes left"], tmp_path, limit=10)
    assert ft.sleeps == [5, 5], ft.sleeps
    assert notes == ["published before processing finished (processing)", "processing at publish: processing"], notes


# ================================================================================================================
# G5 to G9: lines and titles
# ================================================================================================================
def test_G5_a_dangling_hyphen_is_removed_from_the_end_of_a_line():
    assert lines().complete_line("Big drop-") == "Big drop"


def contains_text_fn():
    for name in ("autoclip.post.lines", "autoclip.post.captions", "autoclip.post.youtube", "autoclip.post.cover",
                 "autoclip.campaignstatus", "autoclip.scout.contentrewards", "autoclip.submit.contentrewards"):
        mod = importlib.import_module(name)
        if hasattr(mod, "contains_text"):
            return mod.contains_text
    pytest.fail("contains_text is in none of the modules the brief lists", pytrace=False)


def test_G6_an_empty_needle_and_a_needle_of_punctuation_only_are_never_contained():
    fn = contains_text_fn()
    assert fn("a b", "") is False
    assert fn("a b", "!!") is False


def test_G7_a_cut_at_a_question_mark_keeps_the_mark():
    text = "Nobody saw it coming at all. Why does everyone replay this part? Wow"
    assert lines().clause_cut(text, 66) == "Nobody saw it coming at all. Why does everyone replay this part?"


def test_G8_a_cut_at_a_sentence_end_keeps_the_mark():
    text = "Nobody saw it coming at all! Then the crowd sang along. And more words follow here"
    assert lines().clause_cut(text, 60) == "Nobody saw it coming at all! Then the crowd sang along."


def test_G9_a_youtube_title_drops_the_hashtags():
    assert captions().youtube_title("Big drop tonight #music #newmusic") == "Big drop tonight"


# ================================================================================================================
# G10, G11: classify
# ================================================================================================================
def test_G10_only_the_value_true_means_draft_approval():
    assert cs().classify("active", "Accepting clips", pre_approval=1) == (True, "accepting")


def test_G11_a_status_label_in_front_of_an_accepting_line_gives_accepting():
    assert cs().classify("active", "Status: Accepting clips") == (True, "accepting")


# ================================================================================================================
# G12 to G15: parse_pre_approval
# ================================================================================================================
def rec(cid="cr-1", value=True):
    return {"id": cid, "configuration": {"requirement": {"preApproval": value}}}


def test_G12_the_first_own_record_that_has_the_key_decides():
    detail = {"id": "cr-1", "x": [rec("cr-1", None), rec("cr-1", True)]}
    assert cr_scout().parse_pre_approval(detail, "cr-1") is False


def test_G13_the_own_record_nested_five_levels_deep_is_found():
    detail = {"id": "cr-1", "a": {"b": {"c": {"d": {"e": rec("cr-1", True)}}}}}
    assert cr_scout().parse_pre_approval(detail, "cr-1") is True


def test_G14_a_record_with_its_id_last_in_a_flight_data_chunk_is_found():
    flag = {"configuration": {"requirement": {"preApproval": True}}, "id": "cr-1"}
    html = f'<html><body><script>self.__next_f.push([1,"{escaped(flag)}"]);</script></body></html>'
    assert '\\"preApproval\\":true' in html, "setup: the chunk is escaped as the live page is"
    assert cr_scout().parse_pre_approval({"id": "cr-1", "title": "t"}, "cr-1", html) is True


def test_G15_a_record_in_a_plain_script_string_is_found_in_the_raw_page():
    html = (r'<script>var x = "{\"id\":\"cr-1\",\"configuration\":{\"requirement\":{\"preApproval\":true}}}";</script>')
    assert cr_scout().parse_pre_approval({"id": "cr-1", "title": "t"}, "cr-1", html) is True


# ================================================================================================================
# G16 to G18: limited_reads
# ================================================================================================================
_UNSET = object()


class KwClient:
    """Like the polite client, get_text names `retries` and `timeout`; it records which of them the caller passed."""

    def __init__(self, html: str) -> None:
        self.html, self.calls = html, []
        self.tripped = None
        self.request_count = 0

    def get_text(self, url, retries=_UNSET, timeout=_UNSET):
        kw = {k: v for k, v in (("retries", retries), ("timeout", timeout)) if v is not _UNSET}
        self.calls.append((url, kw))
        self.request_count += 1
        return self.html

    def close(self) -> None:
        return None


class OnlyTimeoutClient:
    """A client whose get_text takes (url, timeout=30.0) and nothing else."""

    def __init__(self, html: str) -> None:
        self.html, self.urls = html, []
        self.tripped = None
        self.request_count = 0

    def get_text(self, url, timeout=30.0):
        self.urls.append((url, timeout))
        self.request_count += 1
        return self.html


def page_html():
    return detail_page("cr-1", "active", "Accepting clips")


def test_G16_attempts_below_1_count_as_one_attempt_so_retries_is_0_and_the_timeout_is_passed(decoder):
    client = KwClient(page_html())
    with cs().use_client(client):
        with cs().limited_reads(attempts=0, timeout_s=5.0):
            cs().read_public(campaign("cr-1"))
    assert len(client.calls) == 1
    _url, kw = client.calls[0]
    assert kw.get("retries") == 0 and kw.get("timeout") == 5.0, kw


def test_G17_after_an_empty_limited_reads_block_a_read_passes_no_retries_or_timeout(decoder):
    client = KwClient(page_html())
    with cs().use_client(client):
        with cs().limited_reads():
            pass
        cs().read_public(campaign("cr-1"))
    assert len(client.calls) == 1
    _url, kw = client.calls[0]
    assert "retries" not in kw and "timeout" not in kw, kw


def test_G18_a_client_that_takes_only_a_timeout_is_read_inside_limited_reads_without_a_type_error(decoder):
    client = OnlyTimeoutClient(page_html())
    with cs().use_client(client):
        with cs().limited_reads():
            reading = cs().read_public(campaign("cr-1"))
    assert reading.accepting is True
    assert len(client.urls) == 1


# ================================================================================================================
# G19: unreachable_recently with a naive time
# ================================================================================================================
def test_G19_a_naive_time_is_read_as_utc(make_env):
    env = make_env()
    note = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    cs().note_unreachable(env.conn, "cr-1", note)
    assert cs().unreachable_recently(env.conn, "cr-1", datetime(2026, 12, 1, 12, 5)) is True


# ================================================================================================================
# G22: a page whose locator calls raise
# ================================================================================================================
class BrokenPage:
    """Every call on it raises, as a page whose browser went away would."""

    def __getattr__(self, name):
        def boom(*a, **k):
            raise RuntimeError(f"browser gone: {name}")

        return boom


def test_G22_a_page_whose_locator_calls_raise_has_no_draft_form():
    from autoclip.submit import contentrewards as sub

    assert sub.draft_form_present(BrokenPage()) is False
