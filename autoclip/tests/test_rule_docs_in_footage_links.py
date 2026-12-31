"""Rule documents listed among source_footage_urls (SPEC.md, Part 1).

Written from SPEC.md and the public contract only: autoclip.rulelinks (links, refresh, text, unread, RULE_HOSTS,
NOT_RULE_HOSTS, MAX_LINKS), autoclip.requirements, autoclip.loop.campaign_block and autoclip.db. Nothing here reads
the implementation.

Groups:
  1. rulelinks.links: document pages on rule hosts in source_footage_urls (Google Docs documents, Reach, Notion),
     order of appearance, mixes of brief and footage links, deduplication, and the MAX_LINKS cap (1.1)
  2. rulelinks.links: excluded hosts (Drive, Dropbox, social, ordinary hosts even with "rules" in the URL,
     lookalikes), non-document Google Docs paths, and odd or malformed entries in source_footage_urls (1.2)
  3. End-to-end consequence through loop.campaign_block with a real temp database (1.3)
"""
from __future__ import annotations

import importlib

import pytest

from conftest import make_campaign
from test_remote_visibility import NOW, world  # noqa: F401  (world is a pytest fixture)
from test_rule_links import FakeGet, ok_get, page

FAR_END = "2030-06-30T00:00:00+00:00"
CID = "cr-bropacks"

BASE_BRIEF = "Clip the best moments of the podcast episode and add captions. Post on Instagram Reels or YouTube Shorts."
DRIVE_FOLDER = "https://drive.google.com/drive/folders/1BroPacksFolderXYZ"
DRIVE_FILE = "https://drive.google.com/file/d/1BroPacksIntroVideo/view?usp=sharing"
BROPACKS_DOC = "https://docs.google.com/document/d/1BroPacksRulesDoc123/edit?usp=sharing"
BROPACKS_DOC_EXPORT = "https://docs.google.com/document/d/1BroPacksRulesDoc123/export?format=txt"

DOC_A = "https://docs.google.com/document/d/1DocAlpha_111/edit?usp=sharing"
DOC_B = "https://docs.google.com/document/d/1DocBeta_222/view"
DOC_C = "https://docs.google.com/document/d/1DocGamma_333/edit"
DOC_D = "https://docs.google.com/document/d/1DocDelta_444/edit"

REACH_A = "https://reachclipping.com/BroPacks"
REACH_B = "https://www.reachclipping.com/Emiru"
NOTION_SO = "https://www.notion.so/BroPacks-Rules-8f3a2b"
NOTION_SITE = "https://notion.site/Campaign-Rules-1"

CLEAN_DOC_TEXT = (
    "Campaign rules for BroPacks clipping. Use the clips from the Google Drive folder, add clean subtitles, "
    "and keep every video between 15 and 60 seconds. Post on Instagram Reels or YouTube Shorts. "
    "Payouts are processed weekly for approved clips that meet the view threshold."
)
LIVE_DOC_TEXT = (
    "BroPacks - Discover Games on Eneba campaign guidelines. Please read everything before submitting a clip."
    + "\n\n"
    + "Original, manually edited content only. No AI-generated videos and no automated clipping."
    + "\n\n"
    + "Every clip must add creator footage: facecam, reaction, voiceover, gameplay or B-roll."
    + "\n\n"
    + "Submit your published Reels or Shorts link on Content Rewards to be reviewed for payout."
)


def rl():
    return importlib.import_module("autoclip.rulelinks")


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


def camp(brief: str | None = BASE_BRIEF, footage=(), **over):
    return make_campaign(brief_text=brief, source_footage_urls=list(footage), ends_at=FAR_END, **over)


def links_of(brief: str | None = BASE_BRIEF, footage=()):
    return rl().links(camp(brief=brief, footage=footage))


def put_campaign(world, brief: str = BASE_BRIEF, footage=(), cid: str = CID, status: str = "joined", **over):
    world.podcast(
        cid,
        f"BroPacks {cid}",
        status=status,
        brief=brief,
        ends_at=FAR_END,
        source_footage_urls=list(footage),
        **over,
    )
    from autoclip import db

    return db.get_campaign(world.env.conn, cid)


def stored_campaign(world, cid: str = CID):
    from autoclip import db

    return db.get_campaign(world.env.conn, cid)


def block(world, loop, cid: str = CID):
    return loop.campaign_block(world.env.conn, stored_campaign(world, cid), NOW)


# ================================================================================================================
# 1. Part 1.1: document pages on rule hosts in source_footage_urls, mixes, duplicates, cap
# ================================================================================================================
def test_constants_exist_and_max_links_is_positive():
    assert set(rl().RULE_HOSTS) == {"reachclipping.com", "docs.google.com", "notion.so", "notion.site"}
    assert isinstance(rl().MAX_LINKS, int) and rl().MAX_LINKS >= 3


@pytest.mark.parametrize("url", [
    "https://docs.google.com/document/d/1AbC_dEf-123XyZ/edit",
    "https://docs.google.com/document/d/1AbC_dEf-123XyZ/edit?usp=sharing",
    "https://docs.google.com/document/d/1AbC_dEf-123XyZ/edit?tab=t.0#heading=h.abc",
    "https://docs.google.com/document/d/1AbC_dEf-123XyZ/view",
    "https://docs.google.com/document/d/1AbC_dEf-123XyZ/",
    "https://docs.google.com/document/u/0/d/1AbC_dEf-123XyZ/edit",
    "https://docs.google.com/document/d/e/2PACX-1vSomePublishedId/pub",
    "http://docs.google.com/document/d/1AbC_dEf-123XyZ/edit",
    "https://www.docs.google.com/document/d/1AbC_dEf-123XyZ/edit",
    "https://DOCS.GOOGLE.COM/document/d/1AbC_dEf-123XyZ/edit",
])
def test_google_docs_document_urls_in_footage_links_are_returned(url):
    assert links_of(BASE_BRIEF, footage=[DRIVE_FOLDER, url, DRIVE_FILE]) == [url]


@pytest.mark.parametrize("url", [
    "https://reachclipping.com/BroPacks",
    "https://www.reachclipping.com/Emiru",
    "http://reachclipping.com/Guide",
    "https://notion.so/BroPacks-Rules-8f3a2b",
    "https://www.notion.so/Clipper-Guide-1234?pvs=4",
    "https://notion.site/Campaign-Rules-1",
    "https://www.notion.site/Campaign-Rules-1",
    "https://REACHCLIPPING.COM/BroPacks",
])
def test_other_rule_hosts_in_footage_links_are_returned(url):
    assert links_of(BASE_BRIEF, footage=[DRIVE_FOLDER, url]) == [url]


def test_bropacks_live_shape_returns_only_the_google_doc():
    got = links_of(
        "Clip the best moments from BroPacks and post on Reels or Shorts.",
        footage=[DRIVE_FOLDER, DRIVE_FILE, BROPACKS_DOC],
    )
    assert got == [BROPACKS_DOC]


@pytest.mark.parametrize("brief", ["", None, "   " + chr(10) + "  "])
def test_footage_rule_docs_are_returned_even_when_brief_text_is_empty_or_none(brief):
    assert links_of(brief, footage=[DRIVE_FOLDER, BROPACKS_DOC, NOTION_SO]) == [BROPACKS_DOC, NOTION_SO]


def test_footage_rule_docs_preserve_order_of_appearance():
    assert links_of(BASE_BRIEF, footage=[NOTION_SO, DRIVE_FOLDER, DOC_A, REACH_A]) == [NOTION_SO, DOC_A, REACH_A]
    assert links_of(BASE_BRIEF, footage=[REACH_A, DOC_A, NOTION_SO]) == [REACH_A, DOC_A, NOTION_SO]


def test_brief_links_always_come_before_footage_rule_docs():
    brief = f"Clip the podcast. Rules: https://example.com/brief-rules and {REACH_B}"
    got = links_of(brief, footage=[DOC_A, DRIVE_FOLDER])
    assert got == ["https://example.com/brief-rules", REACH_B, DOC_A]


def test_mix_of_brief_links_and_footage_links_keeps_brief_rules_unchanged():
    sheet = "https://docs.google.com/spreadsheets/d/1BriefSheet/edit#gid=0"
    brief = f"Clip the podcast. See {sheet} for tracking."
    got = links_of(brief, footage=[DRIVE_FOLDER, DOC_A, NOTION_SITE])
    assert got == [sheet, DOC_A, NOTION_SITE]


def test_duplicates_inside_footage_links_are_dropped_keeping_first_position():
    got = links_of(BASE_BRIEF, footage=[DOC_A, NOTION_SO, DOC_A, REACH_A, NOTION_SO])
    assert got == [DOC_A, NOTION_SO, REACH_A]


def test_a_footage_link_already_in_the_brief_is_not_duplicated_and_keeps_its_brief_position():
    brief = f"Full rules here: {DOC_A} and {REACH_A}"
    got = links_of(brief, footage=[NOTION_SO, DOC_A, REACH_A])
    assert got == [DOC_A, REACH_A, NOTION_SO]


def test_duplicates_and_non_rule_footage_urls_do_not_consume_max_links_slots():
    cap = rl().MAX_LINKS
    docs = [f"https://docs.google.com/document/d/1Doc_{i}/edit" for i in range(cap + 2)]
    footage = [
        DRIVE_FOLDER,
        DRIVE_FILE,
        "https://www.youtube.com/watch?v=abc",
        docs[0],
        docs[0],
        "https://docs.google.com/spreadsheets/d/1Sheet/edit",
        docs[1],
        docs[1],
        *docs[2:],
    ]
    assert links_of(BASE_BRIEF, footage=footage) == docs[:cap]


def test_duplicate_of_brief_link_in_footage_does_not_consume_a_max_links_slot():
    cap = rl().MAX_LINKS
    brief_url = REACH_A
    extra = [f"https://docs.google.com/document/d/1Extra_{i}/edit" for i in range(cap)]
    got = links_of(f"Rules: {brief_url}", footage=[brief_url, brief_url, *extra])
    assert got == [brief_url, *extra[: cap - 1]]
    assert len(got) == cap


def test_max_links_cap_when_brief_already_fills_the_cap():
    cap = rl().MAX_LINKS
    brief_urls = [f"https://reachclipping.com/Brief{i}" for i in range(cap)]
    got = links_of(" ".join(brief_urls), footage=[DOC_A, NOTION_SO, REACH_A])
    assert got == brief_urls
    assert len(got) == cap


def test_max_links_cap_when_brief_partially_fills_the_cap():
    cap = rl().MAX_LINKS
    brief_urls = [f"https://reachclipping.com/Brief{i}" for i in range(cap - 1)]
    got = links_of(" ".join(brief_urls), footage=[DRIVE_FOLDER, DOC_A, DOC_B, DOC_C])
    assert got == [*brief_urls, DOC_A]
    assert len(got) == cap


def test_max_links_cap_when_all_links_come_from_footage():
    cap = rl().MAX_LINKS
    footage = [f"https://docs.google.com/document/d/1DocCap_{i}/edit" for i in range(cap + 3)]
    got = links_of(BASE_BRIEF, footage=footage)
    assert got == footage[:cap]
    assert len(got) == cap


def test_links_is_pure_and_does_not_mutate_footage_urls(guards):
    footage = [DRIVE_FOLDER, BROPACKS_DOC, NOTION_SO]
    c = camp(BASE_BRIEF, footage=footage)
    first = rl().links(c)
    first.append("https://reachclipping.com/Tampered")
    assert rl().links(c) == [BROPACKS_DOC, NOTION_SO]
    assert c.source_footage_urls == footage
    assert guards.net == [] and guards.proc == []


# ================================================================================================================
# 2. Part 1.2: excluded hosts, non-document Google links, and odd entries in source_footage_urls
# ================================================================================================================
EXCLUDED_FOOTAGE_HOSTS = [
    # Google Drive
    "https://drive.google.com/drive/folders/1AbCDef",
    "https://drive.google.com/drive/u/0/folders/1AbCDef",
    "https://drive.google.com/file/d/1AbCDef/view?usp=sharing",
    "https://drive.google.com/open?id=1AbCDef",
    "https://drive.google.com/uc?id=1AbCDef&export=download",
    # Dropbox
    "https://www.dropbox.com/sh/abc123/rules?dl=0",
    "https://dropbox.com/s/xyz789/campaign-rules.pdf",
    # Social and video platforms
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://www.tiktok.com/@creator/video/123456",
    "https://www.instagram.com/reel/AbCdEf/",
    "https://www.twitch.tv/streamer/clips",
    "https://kick.com/streamer",
    "https://x.com/creator/status/123",
    "https://twitter.com/creator/status/123",
    "https://www.facebook.com/creator/videos/123",
    "https://discord.gg/rules",
    "https://discord.com/channels/123/456",
    "https://t.me/clipping_rules",
    # Ordinary hosts outside RULE_HOSTS, even with "rules" / "requirements" / "brief" in the URL
    "https://example.com/rules",
    "https://example.com/campaign/requirements",
    "https://example.com/guidelines.pdf",
    "https://rules.example.com/instructions",
    "https://bropacks.gg/rules?brief=1#details",
    "https://cdn.example.org/docs.google.com/document/d/123/edit",
    "https://sites.google.com/view/campaign-rules",
    # Lookalikes of RULE_HOSTS
    "https://notreachclipping.com/BroPacks",
    "https://reachclipping.com.evil.example/BroPacks",
    "https://reachclipping.org/BroPacks",
    "https://mynotion.so/Rules",
    "https://notion.so.evil.example/Rules",
    "https://xnotion.site/Rules",
    "https://notion.site.evil.example/Rules",
    "https://mydocs.google.com/document/d/123/edit",
    "https://docs.google.com.evil.example/document/d/123/edit",
    "https://docs.google.org/document/d/123/edit",
    "https://doc.google.com/document/d/123/edit",
]


@pytest.mark.parametrize("url", EXCLUDED_FOOTAGE_HOSTS, ids=lambda u: u[:48])
def test_non_rule_hosts_in_source_footage_urls_are_excluded(url):
    assert links_of(BASE_BRIEF, footage=[url]) == []
    assert links_of(BASE_BRIEF, footage=[url, BROPACKS_DOC]) == [BROPACKS_DOC]


def test_every_not_rule_host_is_excluded_from_footage_urls():
    for host in rl().NOT_RULE_HOSTS:
        url = f"https://{host}/rules/document/d/123/edit"
        assert links_of(BASE_BRIEF, footage=[url]) == [], host


NON_DOCUMENT_GOOGLE_URLS = [
    "https://docs.google.com/spreadsheets/d/1XYZ123/edit#gid=0",
    "https://docs.google.com/spreadsheets/u/0/d/1XYZ123/edit",
    "https://docs.google.com/forms/d/e/1FAIpQLSeTestForm/viewform",
    "https://docs.google.com/forms/d/1FormId/edit",
    "https://docs.google.com/presentation/d/1SlidesId/edit#slide=id.p",
    "https://docs.google.com/presentation/d/1SlidesId/present",
    "https://docs.google.com/file/d/1FileId/view",
    "https://docs.google.com/file/d/1FileId/edit",
    "https://docs.google.com/drawings/d/1DrawId/edit",
    "https://docs.google.com/",
    "https://docs.google.com",
    "https://docs.google.com/documentary/123",
    "https://docs.google.com/documents/123",
    "https://www.docs.google.com/spreadsheets/d/1XYZ123/edit",
    "https://drive.google.com/drive/folders/1FolderId",
    "https://drive.google.com/file/d/1VideoId/view",
]


@pytest.mark.parametrize("url", NON_DOCUMENT_GOOGLE_URLS, ids=lambda u: u[:52])
def test_non_document_google_links_in_source_footage_urls_are_excluded(url):
    assert links_of(BASE_BRIEF, footage=[url]) == []
    assert links_of(BASE_BRIEF, footage=[url, BROPACKS_DOC]) == [BROPACKS_DOC]


ODD_FOOTAGE_ENTRIES = [
    "",
    "   ",
    chr(9) + chr(10) + "  ",
    "not a url at all",
    "docs.google.com/document/d/1NoScheme/edit",
    "reachclipping.com/NoScheme",
    "http://",
    "https://",
    "ftp://docs.google.com/document/d/1FtpDoc/edit",
    "ftp://reachclipping.com/BroPacks",
    "file:///tmp/rules.txt",
    "javascript:alert(1)",
    "mailto:rules@reachclipping.com",
    "data:text/plain,rules",
    "https://[invalid-ipv6/document/d/1/edit",
    "https://docs.google.com:notaport/document/d/1/edit",
    None,
    123,
    {},
    [],
]


@pytest.mark.parametrize("entry", ODD_FOOTAGE_ENTRIES, ids=lambda e: repr(e)[:40])
def test_odd_entries_in_source_footage_urls_do_not_crash_and_are_ignored(entry):
    c = make_campaign(brief_text=BASE_BRIEF, source_footage_urls=[entry], ends_at=FAR_END)
    assert rl().links(c) == []
    c_with_valid = make_campaign(brief_text=BASE_BRIEF, source_footage_urls=[entry, BROPACKS_DOC], ends_at=FAR_END)
    assert rl().links(c_with_valid) == [BROPACKS_DOC]


def test_source_footage_urls_empty_or_none_does_not_crash():
    assert rl().links(make_campaign(brief_text=BASE_BRIEF, source_footage_urls=[], ends_at=FAR_END)) == []
    assert rl().links(make_campaign(brief_text=BASE_BRIEF, source_footage_urls=None, ends_at=FAR_END)) == []
    assert rl().links(make_campaign(brief_text=f"Rules: {REACH_A}", source_footage_urls=None, ends_at=FAR_END)) == [REACH_A]


# ================================================================================================================
# 3. Part 1.3: end-to-end consequence through loop.campaign_block with a real temp database
# ================================================================================================================
def test_e2e_footage_google_doc_blocks_before_refresh_then_blocks_on_live_doc_rules(world, loop, guards, browser):
    c = put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, DRIVE_FILE, BROPACKS_DOC])
    assert rl().links(c) == [BROPACKS_DOC]
    assert rl().unread(world.env.conn, c) == [BROPACKS_DOC]

    # Before refresh: blocked with "rules link not read: <doc url>"
    assert block(world, loop) == f"rules link not read: {BROPACKS_DOC}"

    # Refresh with fake get returning the live BroPacks doc text at the export URL
    get = FakeGet({BROPACKS_DOC_EXPORT: (200, LIVE_DOC_TEXT)})
    rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls == [BROPACKS_DOC_EXPORT], "only the Google Doc export URL is fetched, never Drive"
    assert rl().unread(world.env.conn, c) == []

    # After refresh: blocked by the unmeetable rules from the doc
    got = block(world, loop)
    assert got is not None and got.startswith("requirements: "), got
    codes = [part.strip() for part in got.removeprefix("requirements: ").split(",")]
    assert set(codes) == {"manual_only", "creator_footage"} and len(codes) == 2, got
    assert guards.net == [] and guards.proc == [] and not browser.touched


def test_e2e_footage_google_doc_blocks_on_existing_unmeetable_rule(world, loop, guards, browser):
    c = put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, BROPACKS_DOC])
    assert block(world, loop) == f"rules link not read: {BROPACKS_DOC}"

    doc_with_sound = CLEAN_DOC_TEXT + " Official sound at 100% volume."
    get = FakeGet({BROPACKS_DOC_EXPORT: (200, doc_with_sound)})
    rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls == [BROPACKS_DOC_EXPORT]
    assert block(world, loop) == "requirements: required_sound"
    assert guards.net == [] and guards.proc == [] and not browser.touched


def test_e2e_footage_google_doc_unblocks_when_doc_is_clean(world, loop, guards, browser):
    c = put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, BROPACKS_DOC])
    assert block(world, loop) == f"rules link not read: {BROPACKS_DOC}"

    get = FakeGet({BROPACKS_DOC_EXPORT: (200, CLEAN_DOC_TEXT)})
    rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls == [BROPACKS_DOC_EXPORT]
    assert rl().unread(world.env.conn, c) == []
    assert block(world, loop) is None
    assert guards.net == [] and guards.proc == [] and not browser.touched


def test_e2e_unreadable_footage_google_doc_stays_blocked_as_unread(world, loop, guards):
    c = put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, BROPACKS_DOC])
    mobile = BROPACKS_DOC_EXPORT.replace("export?format=txt", "mobilebasic")
    get = FakeGet({BROPACKS_DOC_EXPORT: (401, "Sign in required"), mobile: (401, "Sign in required")})
    rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls[0] == BROPACKS_DOC_EXPORT
    assert get.calls[1:] in ([], [mobile]), "only the document's own public mobile page may be tried as well, never Drive"
    assert rl().unread(world.env.conn, c) == [BROPACKS_DOC]
    assert block(world, loop) == f"rules link not read: {BROPACKS_DOC}"
    assert guards.net == [] and guards.proc == []


def test_e2e_footage_reach_or_notion_link_blocks_then_resolves_after_refresh(world, loop, guards):
    c = put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, REACH_A], cid="cr-reach")
    assert block(world, loop, "cr-reach") == f"rules link not read: {REACH_A}"

    rl().refresh(world.env.conn, c, NOW, get=ok_get(**{REACH_A: page(text=CLEAN_DOC_TEXT + " No automated clipping.")}))
    assert block(world, loop, "cr-reach") == "requirements: manual_only"

    c2 = put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, NOTION_SO], cid="cr-notion")
    assert block(world, loop, "cr-notion") == f"rules link not read: {NOTION_SO}"
    rl().refresh(world.env.conn, c2, NOW, get=ok_get(**{NOTION_SO: page(text=CLEAN_DOC_TEXT)}))
    assert block(world, loop, "cr-notion") is None
    assert guards.net == [] and guards.proc == []


def test_e2e_control_drive_and_non_document_google_links_alone_do_not_block(world, loop, guards):
    put_campaign(
        world,
        brief=BASE_BRIEF,
        footage=[
            DRIVE_FOLDER,
            DRIVE_FILE,
            "https://docs.google.com/spreadsheets/d/1Sheet/edit#gid=0",
            "https://docs.google.com/forms/d/1Form/viewform",
            "https://www.youtube.com/watch?v=abc",
            "https://example.com/rules",
        ],
    )
    assert block(world, loop) is None
    assert guards.net == [] and guards.proc == []


@pytest.mark.parametrize("status", ["open", "picked", "joined"])
def test_e2e_footage_doc_block_applies_across_campaign_statuses(world, loop, status):
    put_campaign(world, brief=BASE_BRIEF, footage=[DRIVE_FOLDER, BROPACKS_DOC], cid=f"cr-{status}", status=status)
    assert block(world, loop, f"cr-{status}") == f"rules link not read: {BROPACKS_DOC}"
