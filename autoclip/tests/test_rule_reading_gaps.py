"""Three ways a campaign's real rules were misread (live evidence 2026-12-22): a page whose source rules say "use the
provided footage" was taken for a sound campaign, Notion pages and Google documents with downloads switched off were
never read, and some bio link wordings were missed."""
from __future__ import annotations

import pytest

from autoclip import fetch, requirements, rulelinks
from autoclip.submit import contentrewards
from conftest import make_campaign


class Page:
    def __init__(self, html: str):
        self.html = html

    def content(self) -> str:
        return self.html

    def __getattr__(self, name):
        raise RuntimeError("no visible text in this fake")


def rules(sound: str, source: str, escaped: bool) -> str:
    t = ('{"rules":{"caption":{"text":["Modo Rips"]},"sound":{"keepOriginalAudio":false,"mustUseProvided":%s},'
         '"source":{"links":["https://www.dropbox.com/x"],"mustUseProvided":%s},"video":{"wellLit":false}}}' % (sound, source))
    return "<script>" + (t.replace('"', '\\"') if escaped else t) + "</script>"


@pytest.mark.parametrize("escaped", [False, True])
@pytest.mark.parametrize("sound,source,want", [("false", "true", False), ("true", "false", True),
                                               ("true", "true", True), ("false", "false", False)])
def test_only_the_sound_rules_make_a_sound_campaign(sound, source, want, escaped):
    assert contentrewards.page_requires_sound(Page(rules(sound, source, escaped))) is want


def test_the_key_without_a_group_still_counts_as_a_sound_rule():
    assert contentrewards.page_requires_sound(Page('{"mustUseProvided": true}')) is True


DOC = "https://docs.google.com/document/d/1Rules_Doc-1/edit?tab=t.0"
RULES = "Post on YouTube Shorts and Instagram Reels only. Keep every clip between 15 and 60 seconds. " * 4


def test_a_google_document_with_downloads_off_is_read_through_its_mobile_page():
    seen = []

    def get(url):
        seen.append(url)
        return (401, "no") if "export" in url else (200, f"<html><script>x()</script><p>{RULES}</p></html>")

    assert rulelinks.fetch_text(DOC, get) == RULES.strip()
    assert [u.rsplit("/", 1)[1] for u in seen] == ["export?format=txt", "mobilebasic"]


def test_a_private_google_document_stays_unread():
    assert rulelinks.fetch_text(DOC, lambda url: (401, "Sign in")) is None


NOTION = "https://app.notion.com/p/Rules-4288e33583238155a1d2f4c5e5c2fbe7?source=copy_link"


def block(text: str) -> dict:
    return {"value": {"properties": {"title": [[text]]}}}


def chunk(blocks: dict, more: bool) -> dict:
    return {"recordMap": {"block": blocks}, "cursor": {"stack": [["next"]] if more else []}}


def test_every_part_of_a_notion_page_is_read():
    parts = [chunk({"a": block("Rules"), "b": block(RULES)}, True), chunk({"c": block("Tag @brand in the caption")}, False)]
    text = rulelinks.fetch_text(NOTION, lambda url: (500, ""), post=lambda url, body: parts[body["chunkNumber"]])
    assert text.startswith("Rules. Post on YouTube Shorts") and text.endswith("Tag @brand in the caption.")


def test_a_notion_page_read_only_in_part_counts_as_unread():
    def post(url, body):
        if body["chunkNumber"]:
            raise RuntimeError("timeout")
        return chunk({"a": block(RULES)}, True)

    assert fetch.notion_text(NOTION, post) == ""
    assert rulelinks.fetch_text(NOTION, lambda url: (200, "<div id=app></div>"), post=post) is None


def test_an_app_notion_page_among_the_footage_links_is_a_rule_page():
    assert rulelinks.links(make_campaign(brief_text="Clip it.", source_footage_urls=[NOTION])) == [NOTION]


@pytest.mark.parametrize("text", [
    "Link rocode.app in your bio.",
    "Put the waiting room invite link (from our Discord) in your bio, and it must be the only link.",
    "To be paid you must link my telegram in bio.",
    "A tag to my main page must be in your bio.",
    "Your clipping page bio must include the following tag.",
])
def test_bio_wordings_that_were_missed(text):
    assert "bio_setup" in requirements.unmet(make_campaign(brief_text=text))


@pytest.mark.parametrize("text", ["No face, no link in bio.", "The link is in my bio.",
                                  "Biohacking clips for a fan page.", "You can link name.app in your bio if you want."])
def test_bio_words_that_ask_for_nothing(text):
    assert "bio_setup" not in requirements.unmet(make_campaign(brief_text=text))


@pytest.mark.parametrize("text", [
    "Submit video demographics when the clip hits min payout.",
    "Submit your video demographics when the clip hits min payout.",
    "Submit account / video demographics.",
    "Once you pass 2,000 views, submit your video analytics.",
    "Send a screen recording of the post's analytics.",
    "Analytics proof required.",
])
def test_viewer_stats_sent_by_hand_block(text):
    assert "analytics_proof" in requirements.unmet(make_campaign(brief_text=text))


@pytest.mark.parametrize("text", [
    "Analytics may be requested before approval.",
    "You can check this in your platform's audience analytics.",
    "Share analytics if we ask.",
    "Content Rewards pulls your views and analytics automatically.",
])
def test_stats_that_are_not_asked_for_every_time_do_not_block(text):
    assert "analytics_proof" not in requirements.unmet(make_campaign(brief_text=text))


def test_a_scout_refresh_keeps_what_was_read_after_joining(tmp_path):
    import sqlite3

    from autoclip import db, scout

    conn = sqlite3.connect(tmp_path / "s.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE campaigns(id TEXT PRIMARY KEY, source TEXT, url TEXT, json TEXT, score REAL, status TEXT, fetched_at TEXT)")
    for cid, status in (("a", "joined"), ("b", "open")):
        old = make_campaign(id=cid, score_factors={"niche": "music"}, min_length_s=10.0, max_length_s=60.0)
        conn.execute("INSERT INTO campaigns VALUES(?,?,?,?,?,?,?)", (cid, "clipster", "u", old.to_json(), 1.0, status, "t"))
        scout._upsert(conn, make_campaign(id=cid, score_factors={"inputs": {}}, min_length_s=None, max_length_s=None))
    a, b = db.get_campaign(conn, "a"), db.get_campaign(conn, "b")
    assert (a.score_factors.get("niche"), a.min_length_s, a.max_length_s) == ("music", 10.0, 60.0)
    assert (b.score_factors.get("niche"), b.min_length_s) == (None, None)


def test_the_clipster_music_category_names_the_music_lane():
    from autoclip import niche
    from autoclip.scout.clipster import campaign_from_api

    row = {"id": "x", "name": "Leon Thomas - Live in LA", "rate_per_one_thousand_views": "3"}
    assert niche.campaign_lane(campaign_from_api({**row, "category": "CAMPAIGN_CATEGORY_MUSIC"}, "2026-12-22T00:00:00+00:00")) == "music"
    assert niche.campaign_lane(campaign_from_api({**row, "category": "CAMPAIGN_CATEGORY_OTHER"}, "2026-12-22T00:00:00+00:00")) == "general"
