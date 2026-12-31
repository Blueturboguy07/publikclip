"""Read the rule pages a brief links to, before working a campaign (spec-rules.md, Part C).

Written from the spec and the public contract only: autoclip.rulelinks (links, fetch_text, stored, refresh, text,
unread, RULE_HOSTS), autoclip.requirements.unmet(campaign, extra_text=""), autoclip.loop.campaign_block,
autoclip.loop.refresh_rule_links, autoclip.loop.pick_heavy_job, autoclip.loop.post_stage, autoclip.remote.tick and the kv
key `rulelinks:<campaign id>`. Nothing here reads the implementation.

Every fetch goes through the injectable `get(url) -> (status_code, body)`; no test uses a socket (the suite blocks them).

Groups:
  1. rulelinks.links: hosts, words in the 80 character window, never hosts, footage urls, trailing punctuation, order, cap
  2. rulelinks.fetch_text: status, password wall, short pages, script and style, entities, whitespace, the 20000 cut,
     Google Docs export, raising get
  3. rulelinks.stored / refresh / text / unread: ages, dropped urls, kv json, no links
  4. requirements.unmet with extra_text
  5. loop.campaign_block: three outcomes, precedence, no network
  6. the heavy picker and the post stage honour the block
  7. loop.refresh_rule_links: order, limit, never raises, once per pass before heavy work
  8. remote status: `rule_links`, and the tick never fetches
  9. the joined-campaign notice and warn event for the new reason

Assumptions where the spec is open (marked ASSUMPTION where used):
  * the 80 character window is `brief[start - 80 : start]` where start is the first character of the url, so a word that
    begins exactly 80 characters before the url counts and one that begins 81 characters before does not;
  * a url whose host merely contains a rule host as a suffix of another label (notreachclipping.com) is not a rule host;
  * whitespace at the very ends of the fetched text may or may not be trimmed.
"""
from __future__ import annotations

import html as htmllib
import importlib
import json
import re
from datetime import datetime, timedelta

import pytest

from conftest import make_campaign
from loopkit import _patch_everywhere
from test_join_gate_nospeech import job_cid, use_settings
from test_remote_visibility import NOW, errors_of, world  # noqa: F401  (world is a pytest fixture)
from test_requirements_check import log_records, notice_texts, warn_events  # noqa: F401

EMIRU = "https://reachclipping.com/Emiru"
GAMING = "https://reachclipping.com/GAMINGCORE"
DOC = "https://docs.google.com/document/d/1AbC_dEf-123XyZ/edit?usp=sharing"
DOC_EXPORT = "https://docs.google.com/document/d/1AbC_dEf-123XyZ/export?format=txt"
BASE_BRIEF = "Clip the best moments of the podcast episode and add captions."
RULES_TEXT = ("Clipping rules for the Emiru campaign. Post your clips on Instagram Reels or YouTube Shorts. Every clip "
              "must be under 90 seconds and carry your own captions. Payments are made every Friday for approved "
              "clips. Do not repost clips made by other clippers and do not use footage older than 30 days.")
BAD_RULE = "Official sound at 100% volume."
CID = "cr-link"


def rl():
    return importlib.import_module("autoclip.rulelinks")


def camp(brief, footage=(), **over):
    return make_campaign(brief_text=brief, source_footage_urls=list(footage), **over)


def links_of(brief, footage=()):
    return rl().links(camp(brief, footage))


# ----------------------------------------------------------------------------------------------------------------
# fake pages and a fake get
# ----------------------------------------------------------------------------------------------------------------
def page(text: str = RULES_TEXT, title: str = "Emiru Clipping Campaign | Reach", head_extra: str = "",
         body_extra: str = "") -> str:
    """A whole page: doctype, head with meta, style and script blocks, nav, footer, the rule text in paragraphs."""
    paragraphs = "".join(f"<p>{part.strip()}.</p>\n" for part in text.split(". ") if part.strip().rstrip("."))
    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"UTF-8\">\n"
        f"<title>{title}</title>\n<meta name=\"description\" content=\"META-ONLY-MARKER\">\n"
        "<style>\n  body { font-family: Inter, sans-serif; }\n  .hidden-style-text { color: red }\n</style>\n"
        f"{head_extra}"
        "<script>window.dataLayer = window.dataLayer || []; function track() { return 'SCRIPT-ONLY-MARKER'; }</script>\n"
        "</head>\n<body>\n<nav><a href=\"/\">Home</a> <a href=\"/faq\">FAQ</a></nav>\n"
        f"<main>\n<h1>Campaign rules</h1>\n{paragraphs}{body_extra}</main>\n"
        "<footer>&copy; Reach</footer>\n"
        "<script>console.log('SECOND-SCRIPT-MARKER')</script>\n</body>\n</html>\n")


LOGIN_WALL = (
    "<!DOCTYPE html><html><head><title>Sign in</title><style>.x{}</style></head><body><h1>Sign in to see the rules</h1>"
    "<form action=\"/login\" method=\"post\"><label>Email <input type=\"text\" name=\"email\"></label>"
    "<label>Password <input type=\"password\" name=\"pw\"></label><button>Sign in</button></form>"
    f"<p>{RULES_TEXT}</p></body></html>")


class FakeGet:
    """get(url) -> (status, body). `pages` maps the url that is REQUESTED to a (status, body) pair or an exception."""

    def __init__(self, pages=None, default=None) -> None:
        self.pages = dict(pages or {})
        self.default = default
        self.calls: list[str] = []

    def __call__(self, url):
        self.calls.append(url)
        got = self.pages.get(url, self.default)
        if isinstance(got, BaseException):
            raise got
        if got is None:
            return 404, "<html><body><h1>404</h1><p>Not found</p></body></html>"
        return got


def ok_get(**pages) -> FakeGet:
    return FakeGet({url: (200, body) for url, body in pages.items()})


# ================================================================================================================
# 1. rulelinks.links
# ================================================================================================================
def test_the_rule_hosts_constant_names_the_four_hosts():
    assert set(rl().RULE_HOSTS) == {"reachclipping.com", "docs.google.com", "notion.so", "notion.site"}


@pytest.mark.parametrize("url", [
    EMIRU, "https://www.reachclipping.com/Emiru", "http://reachclipping.com/Emiru",
    DOC, "https://docs.google.com/document/d/ABC123/edit", "https://docs.google.com/spreadsheets/d/XYZ/edit#gid=0",
    "https://www.notion.so/Clipper-Guide-8f3a2b", "https://notion.so/Guide-1", "https://notion.site/Guide-1",
    "https://www.notion.site/Guide-1",
])
def test_a_url_on_a_rule_host_is_a_rule_page_without_any_word_near_it(url):
    assert links_of(f"Clip the podcast and post it. {url} Thanks.") == [url]


@pytest.mark.parametrize("url", [
    "https://notreachclipping.com/Emiru", "https://reachclipping.com.example.org/Emiru",
    "https://example.com/reachclipping.com", "https://reachclipping.org/Emiru", "https://example.com/page",
    "https://docs.google.org/document/d/1/edit",
])
def test_a_url_that_only_looks_like_a_rule_host_is_not_one(url):
    assert links_of(f"Clip the podcast and post it. {url} Thanks.") == []


@pytest.mark.parametrize("word", ["rules", "requirements", "guidelines", "brief", "details", "instructions"])
def test_each_of_the_six_words_makes_a_nearby_ordinary_url_a_rule_page(word):
    url = "https://example.com/clippers"
    assert links_of(f"Clip the podcast. See the {word}: {url}") == [url]
    assert links_of(f"Clip the podcast. See the {word.upper()}: {url}") == [url]
    assert links_of(f"Clip the podcast. See the {word.capitalize()} here {url}") == [url]


def test_an_ordinary_url_without_one_of_the_words_is_not_a_rule_page():
    assert links_of("Clip the podcast. Watch the episode here: https://example.com/episode and post it.") == []
    assert links_of("Clip the podcast. Sign up here https://example.com/signup") == []


def test_a_word_after_the_url_does_not_count():
    assert links_of("Clip the podcast: https://example.com/clippers rules are on that page.") == []


def test_the_80_character_window_boundary():
    url = "https://example.com/clippers"
    inside = "Rules" + "~" * 74 + " "                     # the word starts exactly 80 characters before the url
    outside = "Rules" + "~" * 75 + " "                    # 81 characters before: only the tail "ules" is in the window
    assert len(inside) == 80 and len(outside) == 81
    assert links_of(inside + url) == [url]
    assert links_of(outside + url) == []
    assert links_of("Clip the podcast. " + inside + url) == [url], "the window is measured from the url, not the text start"
    assert links_of("Clip the podcast. " + outside + url) == []


def test_the_window_holds_a_word_that_lies_well_inside_it_and_ignores_one_far_away():
    url = "https://example.com/clippers"
    near = "Requirements: read them, then post. " + url
    far = "Requirements: read them, then post. " + "Clip the podcast and keep it short. " * 4 + url
    assert len(far) - len(url) > 80
    assert links_of(near) == [url]
    assert links_of(far) == []


def test_a_word_before_an_earlier_url_can_still_cover_a_later_one_inside_the_window():
    a, b = "https://reachclipping.com/Emiru", "https://example.com/more"
    assert links_of(f"Rules: {a} and {b}") == [a, b]
    assert links_of(f"Clip the podcast. {a} and {b}") == [a], "no word in reach of b"


# ---- the 80 character window: both ends, every word (L3)
RULE_WORDS = ["rules", "requirements", "guidelines", "brief", "details", "instructions"]
ORDINARY = "https://example.com/clippers"


def prefix_at(word: str, distance: int) -> str:
    """Text whose first character starts `word` and whose length is `distance`: the url starts `distance` characters
    after the first character of the word. Filler is '~', the last character is a space."""
    assert distance >= len(word) + 1
    return word + "~" * (distance - len(word) - 1) + " "


@pytest.mark.parametrize("word", RULE_WORDS)
@pytest.mark.parametrize("case", [str, str.upper, str.capitalize], ids=["lower", "upper", "cap"])
def test_window_a_word_that_starts_exactly_80_characters_before_the_url_counts(word, case):
    assert links_of(prefix_at(case(word), 80) + ORDINARY) == [ORDINARY]
    assert links_of("Clip the podcast. " + prefix_at(case(word), 80) + ORDINARY) == [ORDINARY]


@pytest.mark.parametrize("word", RULE_WORDS)
@pytest.mark.parametrize("case", [str, str.upper], ids=["lower", "upper"])
def test_window_a_word_straddling_the_start_of_the_window_does_not_count_at_any_offset(word, case):
    w = case(word)
    for distance in range(81, 80 + len(w) + 1):             # 1 .. len(word) characters of it fall outside the window
        got = links_of(prefix_at(w, distance) + ORDINARY)
        assert got == [], (w, distance, "starts", distance - 80, "characters before the window")


@pytest.mark.parametrize("word", RULE_WORDS)
def test_window_a_word_wholly_before_the_window_does_not_count(word):
    for distance in (80 + len(word) + 1, 80 + len(word) + 20, 200):
        assert links_of(prefix_at(word, distance) + ORDINARY) == [], (word, distance)


@pytest.mark.parametrize("word", RULE_WORDS)
def test_window_a_word_right_before_the_url_counts_with_or_without_a_space_or_colon(word):
    for glue in (" ", ": ", ":", " - ", "\n"):
        assert links_of(f"Clip it. {word}{glue}{ORDINARY}") == [ORDINARY], (word, glue)


@pytest.mark.parametrize("word", RULE_WORDS)
def test_window_a_word_only_after_the_url_does_not_count(word):
    for tail in (f" {word}", f"\n{word} below", f" ({word})", f", {word}.", " " * 10 + word):
        assert links_of(f"Clip the podcast: {ORDINARY}{tail}") == [], (word, tail)
    assert links_of(f"Clip the podcast: {ORDINARY} {word}") == []
    assert links_of(f"{word} are below. Clip the podcast: {ORDINARY} {word}") == [ORDINARY], "control: one before it counts"


@pytest.mark.parametrize("word", RULE_WORDS)
@pytest.mark.parametrize("where", ["path", "path-hyphen", "path-segment", "host", "subdomain", "query", "fragment"])
def test_window_a_word_only_inside_the_url_itself_does_not_make_it_a_rule_page(word, where):
    urls = {
        "path": f"https://example.com/{word}",
        "path-hyphen": f"https://brand.com/campaign-{word}",
        "path-segment": f"https://brand.com/{word}/page-1",
        "host": f"https://{word}.example.com/x",
        "subdomain": f"https://www.{word}-hub.example.org/x",
        "query": f"https://example.com/x?type={word}",
        "fragment": f"https://example.com/x#{word}",
    }
    url = urls[where]
    assert links_of(f"Clip the podcast and post it: {url}") == [], (word, where)
    assert links_of(f"Clip the podcast and post it: {url}.") == [], (word, where, "with a full stop")
    assert links_of(f"Clip the podcast and post it. {word}: {url}") == [url], "control: a real word before it counts"


def test_window_the_first_character_of_the_url_is_where_the_window_ends():
    # a word inside the url is "after the start", so it can never count, even for the second of two urls
    a, b = "https://example.com/first", "https://example.com/rules"
    assert links_of(f"Clip the podcast: {a} and {b}") == []
    assert links_of(f"Rules: {a} and {b}") == [a, b], "the word is within 80 characters before both"


def test_window_it_is_measured_per_url_so_a_word_can_reach_the_first_but_not_a_far_second():
    a, b = "https://example.com/first", "https://example.com/second"
    gap = " clip the podcast and keep each video short and punchy for the feed." * 2
    assert links_of(f"Rules: {a}{gap} {b}") == [a]


@pytest.mark.parametrize("word", RULE_WORDS)
def test_window_a_rule_host_url_needs_no_word_and_a_word_does_not_change_it(word):
    for prefix in ("", "Clip it. ", prefix_at(word, 200), prefix_at(word, 80)):
        assert links_of(prefix + EMIRU) == [EMIRU], (word, prefix[:20])


NEVER_HOSTS = [
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "instagram.com",
    "www.instagram.com", "l.instagram.com", "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "twitch.tv",
    "www.twitch.tv", "clips.twitch.tv", "kick.com", "www.kick.com", "x.com", "twitter.com", "mobile.twitter.com",
    "facebook.com", "www.facebook.com", "discord.gg", "discord.com", "drive.google.com", "dropbox.com",
    "www.dropbox.com", "t.me",
]


@pytest.mark.parametrize("host", NEVER_HOSTS)
def test_a_url_on_a_never_host_is_never_a_rule_page_whatever_the_words_around_it(host):
    url = f"https://{host}/something/else"
    brief = f"Rules and requirements, guidelines, brief, details, instructions: {url}"
    assert links_of(brief) == [], host
    # near twin: the same sentence with an ordinary host is a rule page, so the words are what the host overrode
    twin = "https://example.com/something/else"
    assert links_of(f"Rules and requirements, guidelines, brief, details, instructions: {twin}") == [twin]


@pytest.mark.parametrize("host", ["notyoutube.com", "youtube.com.example.org", "myinstagram.com", "t.me.example.org",
                                  "docs.google.net"])
def test_a_host_that_only_ends_or_starts_like_a_never_host_is_not_one(host):
    url = f"https://{host}/clippers"
    assert links_of(f"See the rules: {url}") == [url], host


def test_drive_google_com_is_never_but_docs_google_com_is_always():
    drive, docs = "https://drive.google.com/file/d/1/view", "https://docs.google.com/document/d/1/edit"
    assert links_of(f"Rules: {drive} and {docs}") == [docs]
    assert links_of(f"Footage and clipping stuff here {drive} and {docs}") == [docs]


# L1 (Clarification 2): the scout stores every url of the brief in source_footage_urls, so being listed there has no
# effect on whether a url is a rule page. Only the rule hosts, the never hosts and the word window decide.
def test_l1_listing_a_url_in_source_footage_urls_changes_nothing_either_way():
    foot = "https://example.com/episode-1"
    assert links_of(f"Rules: {foot}", footage=[foot]) == [foot], "next to a word: still a rule page when listed"
    assert links_of(f"Rules: {foot}", footage=[]) == [foot]
    assert links_of(f"Watch the stream here: {foot}", footage=[foot]) == [], "no word, not a rule host: not one when listed"
    assert links_of(f"Watch the stream here: {foot}", footage=[]) == []
    docs = "https://docs.google.com/document/d/FOOT/edit"
    assert links_of(f"Clip the podcast {docs}", footage=[docs]) == [docs], "a rule host stays one when listed"
    assert links_of(f"Clip the podcast {docs}") == [docs]
    assert links_of(f"Clip the podcast {EMIRU}", footage=[EMIRU]) == [EMIRU]


def test_l1_a_never_host_url_stays_never_even_when_the_words_are_right_next_to_it():
    yt = "https://www.youtube.com/watch?v=abc123"
    assert links_of(f"Rules and requirements: {yt}", footage=[yt]) == []
    assert links_of(f"Rules and requirements: {yt}", footage=[]) == []


def test_l1_a_listed_url_with_trailing_punctuation_in_the_brief_is_still_judged_by_host_and_words():
    foot = "https://example.com/episode-1"
    assert links_of(f"Rules: ({foot}).", footage=[foot]) == [foot]
    assert links_of(f"Watch ({foot}).", footage=[foot]) == []


def test_l1_footage_urls_do_not_use_up_the_three_nor_reorder_the_links():
    urls = [f"https://reachclipping.com/C{i}" for i in range(4)]
    assert links_of("Rules " + " ".join(urls), footage=urls) == urls[:3]
    assert links_of("Rules " + " ".join(urls), footage=[urls[0]]) == urls[:3], "the first one is not skipped"


SCOUTED_BRIEF = (
    "Get paid to clip Emiru! Watch the stream here https://example.com/emiru-stream and clip the best parts. "
    "Footage: https://www.youtube.com/watch?v=abc123 and https://www.twitch.tv/emiru. "
    "Rules & Requirements: https://reachclipping.com/Emiru. Join the community: https://discord.gg/abc123. "
    "Post on Reels, Shorts or TikTok."
)


def scouted_urls(brief: str) -> list[str]:
    """What the real scout stores: every url of the brief, in order, trailing punctuation stripped."""
    return [u.rstrip(".,;:)]!?") for u in re.findall(r"https?://\S+", brief)]


def test_l1_a_real_scouted_campaign_still_has_its_rule_link_and_not_the_footage_ones():
    foot = scouted_urls(SCOUTED_BRIEF)
    assert EMIRU in foot and "https://www.youtube.com/watch?v=abc123" in foot, "setup: every url of the brief is listed"
    c = make_campaign(brief_text=SCOUTED_BRIEF, source_footage_urls=foot)
    assert rl().links(c) == [EMIRU]


def test_l1_a_scouted_campaign_with_a_word_window_link_keeps_both_rule_links():
    brief = SCOUTED_BRIEF + " Clipper details here: https://example.com/clipper-details"
    c = make_campaign(brief_text=brief, source_footage_urls=scouted_urls(brief))
    assert rl().links(c) == [EMIRU, "https://example.com/clipper-details"]


def scouted(world, brief: str = SCOUTED_BRIEF, cid: str = CID, status: str = "picked"):
    return put_campaign(world, brief, cid=cid, status=status, source_footage_urls=scouted_urls(brief))


def test_l1_an_unread_rule_link_of_a_scouted_campaign_blocks_it(world, loop):
    scouted(world)
    assert stored_campaign(world).source_footage_urls == scouted_urls(SCOUTED_BRIEF), "setup: stored like the scout does"
    assert rl().unread(world.env.conn, stored_campaign(world)) == [EMIRU]
    assert block(world, loop) == f"rules link not read: {EMIRU}"


def test_l1_after_a_refresh_the_scouted_campaigns_rule_page_is_stored_and_shown_in_the_status(world, loop):
    scouted(world)
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == [{"url": EMIRU, "status": "unread"}] and e["blocked"] == f"rules link not read: {EMIRU}"
    get = FakeGet(default=(200, page()))
    out = rl().refresh(world.env.conn, stored_campaign(world), NOW, get=get)
    assert get.calls == [EMIRU], "only the rule page is fetched, not the youtube, twitch or discord footage"
    assert set(out) == {EMIRU} and out[EMIRU]["status"] == "ok"
    assert set(rl().stored(world.env.conn, CID)) == {EMIRU}
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == [{"url": EMIRU, "status": "ok"}] and e["blocked"] == ""
    assert block(world, loop) is None


def test_l1_the_loop_refresh_reads_a_scouted_campaigns_rule_page(world):
    scouted(world, status="open")
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 1
    assert get.calls == [EMIRU]


def test_l1_a_scouted_campaigns_linked_page_with_an_unmeetable_rule_blocks_it(world, loop):
    scouted(world)
    rl().refresh(world.env.conn, stored_campaign(world), NOW, get=FakeGet(default=(200, page(text=RULES_TEXT + " " + BAD_RULE))))
    assert block(world, loop) == "requirements: required_sound"


@pytest.mark.parametrize("punct", list(".,;:)]!?"))
def test_trailing_punctuation_is_not_part_of_the_url(punct):
    assert links_of(f"Read the full rules here: {EMIRU}{punct}") == [EMIRU]
    assert links_of(f"Read the full rules here: {EMIRU}{punct} Then clip.") == [EMIRU]


TRAILING = list(".,;:)]!?")
URL_KINDS = {
    "rule host": EMIRU, "docs": "https://docs.google.com/document/d/ABC123/edit", "www rule host": "https://www.notion.so/Guide-1",
    "word window": "https://example.com/clippers",
}


@pytest.mark.parametrize("kind", list(URL_KINDS))
@pytest.mark.parametrize("punct", TRAILING)
def test_each_trailing_character_of_the_set_is_dropped_on_its_own_for_every_kind_of_rule_url(kind, punct):
    url = URL_KINDS[kind]
    assert links_of(f"Read the rules here: {url}{punct}") == [url], (kind, punct)
    assert links_of(f"Read the rules here: {url}{punct}\nThen clip it.") == [url], (kind, punct)
    assert links_of(f"Read the rules here: {url}{punct} Then clip it.") == [url], (kind, punct)
    assert links_of(f"Read the rules here: {url}{punct}") != [url + punct]


@pytest.mark.parametrize("punct", TRAILING)
def test_each_character_of_the_set_stays_when_it_is_inside_the_url(punct):
    for url in (f"https://reachclipping.com/a{punct}b", f"https://reachclipping.com/Emiru?x=1{punct}y=2"):
        assert links_of(f"Rules: {url}") == [url], (punct, url)
        assert links_of(f"Rules: {url}{punct}") == [url], (punct, url, "the last one is dropped, the inner one stays")


@pytest.mark.parametrize("keep", list("/-_=~%+&"))
def test_a_trailing_character_that_is_not_in_the_set_stays_part_of_the_url(keep):
    url = f"https://reachclipping.com/Emiru{keep}"
    assert links_of(f"Rules: {url}") == [url], keep
    assert links_of(f"Rules: {url} next") == [url], keep


def test_the_set_is_stripped_character_after_character_from_the_end_only():
    assert links_of(f"Rules: {EMIRU}.).") == [EMIRU]
    assert links_of(f"Rules: ({EMIRU}).") == [EMIRU]
    assert links_of(f"Rules: [{EMIRU}]!") == [EMIRU]
    assert links_of(f"Rules: {EMIRU},;:") == [EMIRU]
    assert links_of(f"Rules: {EMIRU}/.") == [EMIRU + "/"]


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5])
def test_the_cap_of_three_both_sides(n):
    urls = [f"https://reachclipping.com/C{i}" for i in range(n)]
    got = links_of("Rules " + " ".join(urls))
    assert got == urls[:3] and len(got) == min(n, 3)


def test_the_cap_counts_links_of_every_class_in_order_of_appearance():
    word = "https://example.com/clippers"
    rule, docs = EMIRU, "https://docs.google.com/document/d/ABC/edit"
    never = "https://www.youtube.com/watch?v=abc"
    brief = f"Clip it. Rules: {never} {word} then {rule} and {docs} and https://notion.so/Late"
    assert links_of(brief) == [word, rule, docs], "the never host is skipped, the fourth rule link is cut"


REACH_LOOKALIKES = ["notreachclipping.com", "xreachclipping.com", "reachclipping.com.evil.example", "reachclipping.comx",
                    "reachclipping.co", "reachclipping.org", "www.reachclipping.com.au", "evil-reachclipping.com"]
OTHER_RULE_LOOKALIKES = ["mynotion.so", "notion.so.evil.example", "notion.sox", "notion.si", "xnotion.site",
                         "notion.site.evil.example", "mydocs.google.com", "docs.google.com.evil.example",
                         "docs.google.net", "doc.google.com", "dvdocs.google.com"]


@pytest.mark.parametrize("host", REACH_LOOKALIKES + OTHER_RULE_LOOKALIKES)
def test_a_lookalike_of_a_rule_host_is_not_one_on_either_side_of_the_name(host):
    url = f"https://{host}/Emiru"
    assert links_of(f"Clip the podcast and post it. {url} Thanks.") == [], host
    assert links_of(f"Rules: {url}") == [url], "control: with a word in the window it is a rule page"


@pytest.mark.parametrize("host", ["reachclipping.com", "www.reachclipping.com", "notion.so", "www.notion.so", "notion.site",
                                  "www.notion.site", "docs.google.com", "www.docs.google.com"])
def test_the_real_rule_hosts_and_their_www_form_count_without_a_word(host):
    url = f"https://{host}/Emiru"
    assert links_of(f"Clip the podcast and post it. {url} Thanks.") == [url], host


NEVER_BASES = ["youtube.com", "youtu.be", "instagram.com", "tiktok.com", "twitch.tv", "kick.com", "x.com", "twitter.com",
               "facebook.com", "discord.gg", "discord.com", "drive.google.com", "dropbox.com", "t.me"]


@pytest.mark.parametrize("base", NEVER_BASES)
def test_a_lookalike_of_a_never_host_is_not_one_on_either_side_of_the_name(base):
    for host in (f"not{base}", f"my-{base}", f"{base}.evil.example", f"{base}x", f"x{base}".replace(".", "") + ".example.org"):
        url = f"https://{host}/clippers"
        assert links_of(f"See the rules: {url}") == [url], host
    # the real host, its www form and a subdomain are never rule pages
    for host in (base, f"www.{base}", f"clips.{base}"):
        assert links_of(f"See the rules: https://{host}/clippers") == [], host


@pytest.mark.parametrize("host", ["fox.com", "max.com", "box.com", "cat.me", "get.me", "mytiktok.com", "kick.comx"])
def test_a_host_that_merely_ends_with_a_never_hosts_letters_is_not_one(host):
    url = f"https://{host}/clippers"
    assert links_of(f"See the rules: {url}") == [url], host


def test_several_trailing_punctuation_marks_are_all_dropped():
    assert links_of(f"Full rules: {EMIRU}?!") == [EMIRU]
    assert links_of(f"Full rules (see {EMIRU}).") == [EMIRU]
    assert links_of(f"Full rules [{EMIRU}]") == [EMIRU]
    assert links_of(f"Full rules: {EMIRU}.)") == [EMIRU]


def test_punctuation_inside_a_url_is_kept():
    for url in ("https://reachclipping.com/Emiru?ref=a.b&x=1#top", "https://docs.google.com/document/d/AB-c_1/edit?usp=sharing",
                "https://www.notion.so/Clipper-Guide-8f3a2b?pvs=4", "https://reachclipping.com/a.b/c,d"):
        assert links_of(f"Rules: {url}.") == [url], url


def test_a_url_ends_at_whitespace_and_line_breaks():
    brief = f"Clip the podcast.\nRules & Requirements:\n{EMIRU}\nThen post it."
    assert links_of(brief) == [EMIRU]
    assert links_of(f"Rules:\t{EMIRU}\t{GAMING}") == [EMIRU, GAMING]


def test_urls_come_in_order_of_appearance_without_duplicates():
    a, b, c = EMIRU, DOC, "https://notion.so/Guide-1"
    assert links_of(f"{b} first, then {a}, then {c}.") == [b, a, c]
    assert links_of(f"Rules {a} and again {a} and {b} and {a} then {c}") == [a, b, c]
    assert links_of(f"Rules {a}. More rules {a}!") == [a], "the same url with different punctuation is one url"


def test_at_most_three_links_are_returned_the_first_three():
    urls = [f"https://reachclipping.com/C{i}" for i in range(5)]
    assert links_of("Rules " + " ".join(urls)) == urls[:3]
    assert links_of("Rules " + " ".join([urls[0], urls[0], urls[1], urls[1], urls[2], urls[3]])) == urls[:3], \
        "duplicates do not use up the three"
    assert links_of("Rules " + " ".join(urls[:3])) == urls[:3] and len(links_of("Rules " + " ".join(urls[:2]))) == 2


def test_never_hosts_do_not_use_up_the_three():
    never = "https://youtube.com/watch?v=abc"
    urls = [f"https://reachclipping.com/C{i}" for i in range(3)]
    assert links_of(f"Rules {never} " + " ".join(urls)) == urls


def test_a_brief_without_urls_or_without_text_has_no_links():
    assert links_of("") == [] and links_of(BASE_BRIEF) == []
    assert rl().links(make_campaign(brief_text=None)) == []
    assert isinstance(rl().links(camp(f"Rules {EMIRU}")), list)


def test_only_the_brief_is_read_not_the_title_or_other_fields():
    c = make_campaign(title=f"Rules {EMIRU}", brief_text=BASE_BRIEF, url=EMIRU, required_tags=[EMIRU])
    assert rl().links(c) == []


def test_links_is_pure(guards):
    c = camp(f"Rules: {EMIRU} and {DOC}")
    before = (c.brief_text, list(c.source_footage_urls))
    first = rl().links(c)
    first.append("tampered")
    assert rl().links(c) == [EMIRU, DOC]
    assert (c.brief_text, list(c.source_footage_urls)) == before
    assert guards.net == [] and guards.proc == []


def test_a_realistic_brief_with_footage_social_links_and_one_rules_page():
    brief = ("Get paid to clip Emiru's streams! $2 per 1,000 views. Source footage: https://www.twitch.tv/emiru and "
             "https://youtu.be/dQw4w9WgXcQ. Join our Discord (https://discord.gg/abc123) for updates. "
             "Rules & Requirements: https://reachclipping.com/Emiru. Post on Reels, Shorts or TikTok.")
    assert links_of(brief, footage=["https://www.twitch.tv/emiru"]) == [EMIRU]


# ================================================================================================================
# 2. rulelinks.fetch_text
# ================================================================================================================
def test_a_normal_page_is_read_as_its_visible_text():
    get = ok_get(**{EMIRU: page()})
    text = rl().fetch_text(EMIRU, get=get)
    assert get.calls == [EMIRU], "one request, for the url itself"
    assert isinstance(text, str)
    for piece in ("Clipping rules for the Emiru campaign", "under 90 seconds", "Payments are made every Friday",
                  "Campaign rules", "Emiru Clipping Campaign"):
        assert piece in text, piece


def test_script_and_style_blocks_are_removed_with_their_content():
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: page()}))
    for marker in ("SCRIPT-ONLY-MARKER", "SECOND-SCRIPT-MARKER", "dataLayer", "font-family", "hidden-style-text",
                   "console.log", "color: red"):
        assert marker not in text, marker


def test_the_content_of_an_attribute_is_not_visible_text():
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: page()}))
    assert "META-ONLY-MARKER" not in text
    assert "href" not in text and "<" not in text.replace("<now>", "") and ">" not in text


def test_script_and_style_with_attributes_and_uppercase_tags_are_removed_too():
    body = page(head_extra="<STYLE type=\"text/css\">.q{content:'UPPER-STYLE-MARKER'}</STYLE>\n"
                          "<SCRIPT type=\"text/javascript\" src=\"/a.js\">var u = 'UPPER-SCRIPT-MARKER';</SCRIPT>\n")
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert "UPPER-STYLE-MARKER" not in text and "UPPER-SCRIPT-MARKER" not in text
    assert "Clipping rules for the Emiru campaign" in text


def test_a_script_that_holds_a_less_than_sign_does_not_leak_into_the_text():
    body = page(body_extra="<script>if (a < b) { document.write('<p>LEAK-MARKER</p>'); }</script>\n")
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert "LEAK-MARKER" not in text and "document.write" not in text


def test_entities_are_decoded_after_the_tags_are_removed():
    body = page(body_extra="<p>Q&amp;A: clippers&#39; pay &lt;now&gt; &quot;go&quot; it&rsquo;s fine</p>")
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert "Q&A: clippers' pay" in text
    assert "<now>" in text, "an encoded tag is text, not a tag"
    assert '"go"' in text and "it" + chr(0x2019) + "s fine" in text
    assert "&amp;" not in text and "&#39;" not in text and "&quot;" not in text and "&rsquo;" not in text
    assert "(c) Reach" in text or "© Reach" in text, "&copy; in the footer is decoded"


def test_whitespace_is_collapsed_to_single_spaces():
    body = page(body_extra="<p>Line one\n\n\n   line\ttwo \r\n   line three</p>")
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert "Line one line two line three" in text
    assert "\n" not in text and "\r" not in text and "\t" not in text and "  " not in text


def test_the_text_is_cut_to_20000_characters():
    words = ("Clip rule number %d says post it today. " % i for i in range(1, 2000))
    body = "<html><body><h1>Rules</h1><p>" + " ".join(words) + "</p></body></html>"
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert text is not None and 19999 <= len(text) <= 20000, len(text)
    assert text.lstrip().startswith("Rules Clip rule number 1 says")


def test_a_page_just_under_the_cut_is_returned_whole():
    chunk = "Rule text goes here. " * 800                 # about 16.8k characters
    body = f"<html><body><p>{chunk}</p></body></html>"
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert text is not None and text.strip() == " ".join(chunk.split()), "nothing is lost under the cut"


def test_the_200_character_minimum_is_on_the_visible_text():
    def body(n):
        return f"<html><head><style>.a{{}}</style></head><body><p>{'a' * n}</p></body></html>"

    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body(199)})) is None
    got = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body(200)}))
    assert got is not None and "a" * 200 in got


def test_a_page_with_a_huge_script_and_little_text_is_too_short():
    body = ("<html><head><script>" + "var filler = 1; " * 600 + "</script><style>" + ".x{color:red} " * 600 +
            "</style></head><body><p>Join now. Rules soon.</p></body></html>")
    assert len(body) > 5000
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body})) is None


def test_a_short_or_empty_body_is_unreadable():
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: "<html><body><p>Coming soon</p></body></html>"})) is None
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: ""})) is None
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: "   \n\n  "})) is None


@pytest.mark.parametrize("status", [404, 403, 401, 410, 429, 500, 502, 503, 301, 302, 204])
def test_only_status_200_is_readable(status):
    get = FakeGet({EMIRU: (status, page())})
    assert rl().fetch_text(EMIRU, get=get) is None, status
    ok = FakeGet({EMIRU: (200, page())})
    assert rl().fetch_text(EMIRU, get=ok) is not None, "control: the same body with status 200"


def test_a_real_looking_404_page_is_unreadable():
    body = page(text="Page not found. The page you are looking for does not exist or was moved. " * 4,
                title="404 Not Found")
    assert rl().fetch_text(EMIRU, get=FakeGet({EMIRU: (404, body)})) is None


@pytest.mark.parametrize("tag", [
    '<input type="password" name="pw">', "<input type='password' name='pw'>", '<INPUT TYPE="PASSWORD" name="pw">',
    '<input name="pw" type="Password" placeholder="Your password">', "<input type='PASSWORD'>",
])
def test_a_page_with_a_password_input_is_a_login_wall_however_much_text_it_has(tag):
    body = page(body_extra=f"<form>{tag}</form>")
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body})) is None, tag


def test_the_full_login_wall_page_is_unreadable():
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: LOGIN_WALL})) is None


# ---- L2: a private hub that answers 200 with a short page and no password input
WALL_PHRASES = ["access code", "password", "passcode", "is private", "restricted", "sign in", "log in", "login"]
HUB_TEXT = ("Reach \u00b7 $2,500 Marlon Clipping Campaign \u00b7 Restricted Reach This campaign hub is private. Enter the "
            "access code provided by your campaign manager to continue. Unlock campaign Need access? Reach out to your "
            "campaign manager on Discord .")
HUB_PAGE = (
    "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"UTF-8\">\n"
    "<title>Reach \u00b7 $2,500 Marlon Clipping Campaign \u00b7 Restricted</title>\n"
    "<style>body { margin: 0; font-family: Inter, sans-serif; }</style>\n"
    "<script>window.__HUB__ = {private: true};</script>\n</head>\n<body>\n"
    "<div class=\"logo\">Reach</div>\n<h1>This campaign hub is private.</h1>\n"
    "<p>Enter the access code provided by your campaign manager to continue.</p>\n"
    "<button>Unlock campaign</button>\n<p>Need access? Reach out to your campaign manager on\n<a href=\"https://discord.com/x\">Discord</a> .</p>\n"
    "</body>\n</html>\n")
FILLER = "abcd "


def exact_text_page(n: int, phrase: str | None = None, case=str) -> str:
    """A page whose VISIBLE text is exactly n characters (single spaces, no leading or trailing space), holding
    `phrase` (when given) near the start and otherwise only the neutral filler word 'abcd'."""
    head = "" if phrase is None else f"Please {case(phrase)} first."
    need = n - len(head) - (1 if head else 0)
    assert need > 0
    filler = (FILLER * (need // len(FILLER) + 2))[:need]
    if filler.endswith(" "):
        filler = filler[:-1] + "x"
    text = (head + " " + filler) if head else filler
    assert len(text) == n and text == " ".join(text.split()), "setup: exact collapsed length"
    return f"<!DOCTYPE html><html><head><title></title><style>.a{{}}</style></head><body><p>{text}</p></body></html>"


def test_l2_the_setup_quote_is_the_234_characters_of_the_spec_and_the_page_shows_exactly_that():
    assert len(HUB_TEXT) == 234
    visible = re.sub(r"(?is)<(script|style).*?</\1>", "", HUB_PAGE)
    visible = " ".join(re.sub(r"<[^>]+>", " ", visible).split())
    assert visible == HUB_TEXT, "the fake page is the live page: same visible text"


def test_l2_the_live_private_hub_page_is_not_readable():
    get = ok_get(**{EMIRU: HUB_PAGE})
    assert rl().fetch_text(EMIRU, get=get) is None
    assert get.calls == [EMIRU]


def test_l2_the_hub_page_without_the_markup_around_it_is_not_readable_either():
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: f"<html><body><p>{HUB_TEXT}</p></body></html>"})) is None


def test_l2_a_campaign_whose_only_rule_link_is_the_private_hub_stays_blocked(world, loop):
    c = put_campaign(world, f"Rules: {EMIRU}")
    out = rl().refresh(world.env.conn, c, NOW, get=ok_get(**{EMIRU: HUB_PAGE}))
    assert out[EMIRU]["status"] == "unreadable"
    assert block(world, loop) == f"rules link not read: {EMIRU}"
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == [{"url": EMIRU, "status": "unreadable"}]


def test_l2_a_private_hub_answer_after_a_good_read_is_a_failed_reread_not_a_block(world, loop):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=30))})
    out = rl().refresh(world.env.conn, c, NOW, get=ok_get(**{EMIRU: HUB_PAGE}))
    assert out[EMIRU]["status"] == "ok" and out[EMIRU]["text"] == "KEPT RULES TEXT" and "failed_at" in out[EMIRU]
    assert block(world, loop) is None


@pytest.mark.parametrize("phrase", WALL_PHRASES)
@pytest.mark.parametrize("case", [str, str.upper, str.title], ids=["lower", "upper", "title"])
@pytest.mark.parametrize("n", [200, 450, 999])
def test_l2_each_wall_phrase_on_a_short_page_makes_it_unreadable(phrase, case, n):
    body = exact_text_page(n, phrase, case)
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body})) is None, (phrase, n)


@pytest.mark.parametrize("phrase", WALL_PHRASES)
@pytest.mark.parametrize("case", [str, str.upper, str.title], ids=["lower", "upper", "title"])
@pytest.mark.parametrize("n", [1000, 1001, 3000])
def test_l2_the_same_phrase_on_a_page_of_1000_characters_or_more_is_readable(phrase, case, n):
    body = exact_text_page(n, phrase, case)
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert text is not None and phrase.lower() in text.lower(), (phrase, n)


@pytest.mark.parametrize("n", [200, 201, 500, 998, 999, 1000, 1001, 5000])
def test_l2_a_page_without_the_phrases_is_judged_only_by_the_200_character_minimum(n):
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: exact_text_page(n)}))
    assert text is not None and len(text.strip()) == n


@pytest.mark.parametrize("n", [0, 1, 150, 199])
def test_l2_below_200_characters_is_unreadable_with_or_without_the_phrases(n):
    if n:
        assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: exact_text_page(n)})) is None
    else:
        assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: "<html><body></body></html>"})) is None


def test_l2_the_999_and_1000_character_boundary_with_a_phrase_both_sides():
    for phrase in WALL_PHRASES:
        assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: exact_text_page(999, phrase)})) is None, phrase
        assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: exact_text_page(1000, phrase)})) is not None, phrase


def test_l2_the_length_that_counts_is_the_visible_text_not_the_html():
    # a short visible text inside a huge html page (script and style) is still short: the phrase makes it unreadable
    big = ("<html><head><style>" + ".x{color:red} " * 300 + "</style><script>" + "var a = 1; " * 300 + "</script></head>"
           f"<body><p>{exact_text_page(500, 'sign in').split('<p>')[1].split('</p>')[0]}</p></body></html>")
    assert len(big) > 1000
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: big})) is None


def test_l2_a_phrase_only_in_a_script_style_or_attribute_is_not_visible_text():
    body = exact_text_page(500).replace("<title></title>", "<title></title><meta name=\"description\" content=\"sign in with the access code\">")
    body = body.replace("<style>", "<style>.login{content:'password restricted'}</style><script>var s='sign in';</script><style>")
    body = body.replace("<p>", "<p title=\"log in is private\" data-x=\"passcode\">")
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert text is not None and len(text.strip()) == 500


@pytest.mark.parametrize("near", ["Please sign-up for the newsletter.", "No restrictions apply to this clip.",
                                  "Keep it a private matter between clippers.", "Use the access link on the page.",
                                  "Clip the log of the stream.", "Pass the code review."])
def test_l2_words_that_are_not_on_the_list_do_not_make_a_short_page_unreadable(near):
    head = near
    filler = ("abcd " * 100).strip()
    body = f"<html><body><p>{head} {filler}</p></body></html>"
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body})) is not None


def test_l2_a_password_input_still_blocks_a_long_page():
    long_text = " ".join(["Clip the best moments and post them."] * 40)
    body = page(text=long_text, body_extra="<form><input type=\"password\"></form>")
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body})) is None


def test_the_word_password_in_text_or_a_non_password_input_is_not_a_wall_on_a_page_of_1000_characters_or_more():
    long_text = " ".join(["Clip the best moments of the podcast and post them on Reels."] * 30)
    body = page(text=long_text, body_extra="<p>Never share your password with anyone.</p><input type=\"text\" name=\"password\">")
    text = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert text is not None and len(text) >= 1000 and "Never share your password" in text


def test_l2_the_same_password_sentence_on_a_short_page_is_a_wall():
    body = page(body_extra="<p>Never share your password with anyone.</p><input type=\"text\" name=\"password\">")
    assert len(rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: page()})) or "") < 1000, "setup: this page is short"
    assert rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body})) is None


@pytest.mark.parametrize("exc", [OSError("down"), TimeoutError("slow"), ValueError("bad"), RuntimeError("boom"),
                                 ConnectionError("reset"), KeyError("x")])
def test_any_exception_from_get_means_unreadable_never_a_raise(exc):
    assert rl().fetch_text(EMIRU, get=FakeGet({EMIRU: exc})) is None


def test_a_google_docs_document_is_requested_as_its_text_export():
    get = FakeGet({DOC_EXPORT: (200, RULES_TEXT + "\n\nBonus clips count too. " * 3)})
    text = rl().fetch_text(DOC, get=get)
    assert get.calls == [DOC_EXPORT], get.calls
    assert text is not None and "Clipping rules for the Emiru campaign" in text and "Bonus clips count too" in text


def test_a_google_docs_url_in_other_shapes_is_exported_the_same_way():
    for url in ("https://docs.google.com/document/d/1AbC_dEf-123XyZ/edit", "https://docs.google.com/document/d/1AbC_dEf-123XyZ/",
                "https://docs.google.com/document/d/1AbC_dEf-123XyZ/edit?usp=sharing#heading=h.abc",
                "https://docs.google.com/document/d/1AbC_dEf-123XyZ/view"):
        get = FakeGet({DOC_EXPORT: (200, RULES_TEXT)})
        assert rl().fetch_text(url, get=get) is not None, url
        assert get.calls == [DOC_EXPORT], (url, get.calls)


def test_a_google_docs_export_that_is_private_or_short_is_unreadable():
    assert rl().fetch_text(DOC, get=FakeGet({DOC_EXPORT: (401, RULES_TEXT)})) is None
    assert rl().fetch_text(DOC, get=FakeGet({DOC_EXPORT: (200, "Too short")})) is None
    assert rl().fetch_text(DOC, get=FakeGet({DOC_EXPORT: OSError("down")})) is None


def test_a_google_url_that_is_not_a_document_is_requested_as_it_is():
    sheet = "https://docs.google.com/spreadsheets/d/XYZ/edit#gid=0"
    get = FakeGet({sheet: (200, page())})
    assert rl().fetch_text(sheet, get=get) is not None
    assert get.calls == [sheet]


def test_a_url_that_is_not_google_docs_is_never_rewritten():
    for url in (EMIRU, "https://www.notion.so/Clipper-Guide-8f3a2b", "https://example.com/document/d/1/edit"):
        get = FakeGet({url: (200, page())})
        rl().fetch_text(url, get=get)
        assert get.calls == [url], url


def test_without_a_get_the_default_reader_fails_closed_when_the_network_is_down(guards):
    assert rl().fetch_text("https://reachclipping.com/Emiru") is None
    assert guards.proc == []


# ---- the C1 fetch boundaries, both sides
def plain_page(text: str) -> str:
    return f"<html><head><title></title></head><body><p>{text}</p></body></html>"


def exact(n: int, unit: str = "abcdef ") -> str:
    t = (unit * (n // len(unit) + 2))[:n]
    return t[:-1] + "x" if t.endswith(" ") else t


@pytest.mark.parametrize("n, readable", [(198, False), (199, False), (200, True), (201, True)])
def test_the_200_character_minimum_both_sides_with_markup_around(n, readable):
    body = ("<!DOCTYPE html><html><head><title></title><style>.a{}</style><script>var big = '" + "z" * 800 + "';</script>"
            f"</head><body><div><p>{exact(n)}</p></div><footer></footer></body></html>")
    got = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert (got is not None) is readable, (n, got)


@pytest.mark.parametrize("n, readable", [(199, False), (200, True)])
def test_the_200_character_minimum_counts_decoded_entities_and_collapsed_whitespace(n, readable):
    # 20 "&amp;" entities are 100 raw characters but 20 visible ones; runs of whitespace count once
    text = ("&amp; " * 20) + exact(n - 40 - 0)
    body = plain_page(text.replace(" ", "  \n  "))
    got = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: body}))
    assert (got is not None) is readable, (n, None if got is None else len(got))


@pytest.mark.parametrize("n, want", [(19998, 19998), (19999, 19999), (20000, 20000), (20001, 20000), (20002, 20000),
                                     (25000, 20000)])
def test_the_20000_character_cut_both_sides(n, want):
    text = exact(n, "abcdef ")
    got = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: plain_page(text)}))
    assert got is not None and len(got.strip()) == want, (n, len(got or ""))
    assert got.strip() == text[:want].strip() or got.strip() == text[:want], "the cut keeps the start of the page"


def test_the_cut_page_is_not_cut_again_by_the_wall_rule_or_the_minimum():
    text = "Please sign in. " + exact(30000)
    got = rl().fetch_text(EMIRU, get=ok_get(**{EMIRU: plain_page(text)}))
    assert got is not None and 19999 <= len(got) <= 20000


# ================================================================================================================
# 3. stored / refresh / text / unread
# ================================================================================================================
def kv_json(world, cid: str = CID):
    from autoclip import db

    raw = db.kv_get(world.env.conn, f"rulelinks:{cid}")
    return json.loads(raw) if raw else None


FAR_END = "2027-06-30T00:00:00+00:00"  # live well past the real clock too: tests that run loop.run use the wall clock


def assert_live(world, cid: str = CID) -> None:
    """Control: the campaign is live on the REAL clock (not ended, in a working status), so a pass would consider it."""
    from datetime import timezone

    c = stored_campaign(world, cid)
    ends = datetime.fromisoformat(c.ends_at)
    ends = ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)
    assert ends > datetime.now(timezone.utc), f"setup: {cid} ended {c.ends_at}"
    assert c.status in ("open", "picked", "joined"), f"setup: {cid} is {c.status}"


def put_campaign(world, brief: str, cid: str = CID, status: str = "picked", score: float | None = None, **over):
    over.setdefault("ends_at", FAR_END)
    c = world.podcast(cid, f"Podcast {cid}", status=status, brief=brief, **over)
    if score is not None:
        world.env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
        world.env.conn.commit()
    return c


def stored_campaign(world, cid: str = CID):
    from autoclip import db

    return db.get_campaign(world.env.conn, cid)


def set_stored(world, cid: str, entries: dict) -> None:
    from autoclip import db

    db.kv_set(world.env.conn, f"rulelinks:{cid}", json.dumps(entries))


def entry(status="ok", text=RULES_TEXT, age: timedelta = timedelta(hours=1)) -> dict:
    return {"status": status, "text": text, "fetched_at": (NOW - age).isoformat()}


def test_nothing_is_stored_for_a_campaign_that_was_never_refreshed(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    assert rl().stored(world.env.conn, c.id) == {}


def test_refresh_fetches_stores_and_returns_the_pages(world):
    c = put_campaign(world, f"Clip it. Rules: {EMIRU} and also {DOC}")
    get = FakeGet({EMIRU: (200, page()), DOC_EXPORT: (200, RULES_TEXT + " Docs bonus rule.")})
    out = rl().refresh(world.env.conn, c, NOW, get=get)
    assert set(out) == {EMIRU, DOC}, "stored under the url of the brief, not the export url"
    assert get.calls == [EMIRU, DOC_EXPORT]
    for url, e in out.items():
        assert e["status"] == "ok" and isinstance(e["text"], str) and e["text"]
        assert datetime.fromisoformat(e["fetched_at"]) == NOW
    assert "Docs bonus rule" in out[DOC]["text"]
    assert rl().stored(world.env.conn, c.id) == out
    assert kv_json(world) == out, "kept in kv under rulelinks:<campaign id> as JSON"


def test_an_unreadable_page_is_stored_as_unreadable(world):
    c = put_campaign(world, f"Rules: {EMIRU} {GAMING}")
    get = FakeGet({EMIRU: (200, page()), GAMING: (200, LOGIN_WALL)})
    out = rl().refresh(world.env.conn, c, NOW, get=get)
    assert out[EMIRU]["status"] == "ok" and out[GAMING]["status"] == "unreadable"
    assert isinstance(out[GAMING]["text"], str) and datetime.fromisoformat(out[GAMING]["fetched_at"]) == NOW


def test_a_get_that_raises_is_stored_as_unreadable_and_refresh_does_not_raise(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    out = rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: OSError("down")}))
    assert out[EMIRU]["status"] == "unreadable"


def test_a_campaign_without_rule_links_stores_nothing_and_returns_an_empty_dict(world):
    c = put_campaign(world, BASE_BRIEF)
    get = FakeGet()
    assert rl().refresh(world.env.conn, c, NOW, get=get) == {}
    assert get.calls == [] and kv_json(world) in (None, {}) and rl().stored(world.env.conn, c.id) == {}
    assert world.env.rows("SELECT key FROM kv WHERE key LIKE 'rulelinks:%'") in ([], [(f"rulelinks:{CID}",)])


def test_refresh_never_fetches_never_hosts_or_more_than_three_links_and_footage_listing_changes_nothing(world):
    urls = [f"https://reachclipping.com/C{i}" for i in range(5)]
    c = put_campaign(world, "Rules https://youtube.com/watch?v=a " + " ".join(urls),
                     source_footage_urls=[urls[0]])
    get = FakeGet(default=(200, page()))
    out = rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls == urls[:3] and list(out) == urls[:3], "the first three rule links; being listed as footage excludes none"


@pytest.mark.parametrize("status, age_h, refetched", [
    ("ok", 24 - 1 / 60, False), ("ok", 24 + 1 / 60, True), ("ok", 6 + 1, False), ("ok", 0.01, False),
    ("unreadable", 6 - 1 / 60, False), ("unreadable", 6 + 1 / 60, True), ("unreadable", 24 + 1, True),
    ("unreadable", 0.01, False),
])
def test_stored_results_are_refetched_by_age_24_hours_for_ok_and_6_for_unreadable(world, status, age_h, refetched):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: entry(status, text="OLD TEXT", age=timedelta(hours=age_h))})
    get = FakeGet({EMIRU: (200, page())})
    out = rl().refresh(world.env.conn, c, NOW, get=get)
    assert (get.calls == [EMIRU]) is refetched, (status, age_h, get.calls)
    if refetched:
        assert out[EMIRU]["status"] == "ok" and "OLD TEXT" not in out[EMIRU]["text"]
        assert datetime.fromisoformat(out[EMIRU]["fetched_at"]) == NOW
    else:
        assert out[EMIRU]["text"] == "OLD TEXT" and out[EMIRU]["status"] == status, "kept as it was"


# ---- K1: a failed re-read of a page that was read before
def ok_entry(text: str = "KEPT RULES TEXT", age: timedelta = timedelta(hours=30), failed_ago: timedelta | None = None) -> dict:
    e = entry("ok", text=text, age=age)
    if failed_ago is not None:
        e["failed_at"] = (NOW - failed_ago).isoformat()
    return e


FAILURES = {
    "http 500": (500, "oops"), "http 404": (404, "<html><body>Not found</body></html>"),
    "login wall": (200, LOGIN_WALL), "too short": (200, "<html><body><p>Coming soon</p></body></html>"),
    "raises": OSError("down"), "timeout": TimeoutError("slow"),
}


@pytest.mark.parametrize("failure", list(FAILURES), ids=list(FAILURES))
def test_k1_a_failed_reread_keeps_the_ok_status_text_and_fetched_at_and_sets_failed_at(world, failure):
    c = put_campaign(world, f"Rules: {EMIRU}")
    before = ok_entry(age=timedelta(hours=30))
    set_stored(world, CID, {EMIRU: before})
    get = FakeGet({EMIRU: FAILURES[failure]})
    out = rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls == [EMIRU], "30 hours old: it is fetched again"
    got = out[EMIRU]
    assert got["status"] == "ok" and got["text"] == "KEPT RULES TEXT"
    assert got["fetched_at"] == before["fetched_at"], "the time of the last good read stays"
    assert datetime.fromisoformat(got["failed_at"]) == NOW, "the failed attempt is marked"
    assert rl().stored(world.env.conn, CID) == out and kv_json(world) == out


def test_k1_an_entry_that_never_failed_has_no_failed_at(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    out = rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: (200, page())}))
    assert "failed_at" not in out[EMIRU]
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=30))})
    out = rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: (200, page())}))
    assert out[EMIRU]["status"] == "ok" and "failed_at" not in out[EMIRU], "a good re-read leaves no mark"


@pytest.mark.parametrize("since_failure_h, refetched", [
    (0.01, False), (5.0, False), (6 - 1 / 60, False), (6 + 1 / 60, True), (12, True)])
def test_k1_a_failed_read_is_tried_again_six_hours_after_failed_at_not_before(world, since_failure_h, refetched):
    c = put_campaign(world, f"Rules: {EMIRU}")
    # read 30 hours ago (so it is due), failed `since_failure_h` ago
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=30), failed_ago=timedelta(hours=since_failure_h))})
    get = FakeGet({EMIRU: (200, page())})
    rl().refresh(world.env.conn, c, NOW, get=get)
    assert (get.calls == [EMIRU]) is refetched, (since_failure_h, get.calls)


def test_k1_a_later_good_read_replaces_text_and_fetched_at_and_removes_failed_at(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=40), failed_ago=timedelta(hours=7))})
    out = rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: (200, page(text=RULES_TEXT + " Fresh addition."))}))
    got = out[EMIRU]
    assert got["status"] == "ok" and "Fresh addition" in got["text"] and "KEPT RULES TEXT" not in got["text"]
    assert datetime.fromisoformat(got["fetched_at"]) == NOW
    assert "failed_at" not in got
    assert "failed_at" not in rl().stored(world.env.conn, CID)[EMIRU] and "failed_at" not in kv_json(world)[EMIRU]


def test_k1_a_second_failure_moves_failed_at_and_still_keeps_the_text(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    first = NOW - timedelta(hours=7)
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=40), failed_ago=timedelta(hours=7))})
    out = rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: OSError("still down")}))
    got = out[EMIRU]
    assert got["status"] == "ok" and got["text"] == "KEPT RULES TEXT"
    assert datetime.fromisoformat(got["failed_at"]) == NOW and datetime.fromisoformat(got["failed_at"]) > first


@pytest.mark.parametrize("age, status", [
    (timedelta(days=7) - timedelta(hours=1), "ok"), (timedelta(days=7) + timedelta(hours=1), "unreadable"),
    (timedelta(days=3), "ok"), (timedelta(days=30), "unreadable")])
def test_k1_the_entry_becomes_unreadable_only_when_fetched_at_is_over_seven_days_old(world, age, status):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(age=age)})
    out = rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: (500, "oops")}))
    got = out[EMIRU]
    assert got["status"] == status, (age, got)
    if status == "unreadable":
        assert got["text"] == ""
    else:
        assert got["text"] == "KEPT RULES TEXT" and datetime.fromisoformat(got["failed_at"]) == NOW


def test_k1_an_entry_that_kept_failing_turns_unreadable_at_the_first_failed_retry_past_seven_days(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    read_at = NOW - timedelta(days=7) + timedelta(hours=3)        # read just under 7 days ago
    set_stored(world, CID, {EMIRU: {"status": "ok", "text": "KEPT RULES TEXT", "fetched_at": read_at.isoformat()}})
    down = FakeGet({EMIRU: OSError("down")})
    out = rl().refresh(world.env.conn, c, NOW, get=down)
    assert out[EMIRU]["status"] == "ok", "still inside the 7 days"
    later = NOW + timedelta(hours=6, minutes=1)                    # the retry; fetched_at is now over 7 days old
    out = rl().refresh(world.env.conn, c, later, get=down)
    assert len(down.calls) == 2
    assert out[EMIRU]["status"] == "unreadable" and out[EMIRU]["text"] == ""


def test_k1_a_failed_reread_leaves_the_campaign_unblocked_meanwhile(world, loop):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=30))})
    assert block(world, loop) is None, "setup: read and clean"
    rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: OSError("hiccup")}))
    assert block(world, loop) is None
    assert rl().unread(world.env.conn, stored_campaign(world)) == []
    assert rl().text(world.env.conn, stored_campaign(world)) == "KEPT RULES TEXT"


def test_k1_the_kept_text_still_blocks_when_it_holds_an_unmeetable_rule(world, loop):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(text=RULES_TEXT + " " + BAD_RULE, age=timedelta(hours=30))})
    rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: OSError("hiccup")}))
    assert block(world, loop) == "requirements: required_sound"


def test_k1_once_unreadable_after_seven_days_the_campaign_is_blocked_again(world, loop):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(days=8))})
    rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: OSError("gone")}))
    assert block(world, loop) == f"rules link not read: {EMIRU}"


def test_k1_the_status_shows_a_failed_reread_as_ok(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: ok_entry(age=timedelta(hours=30))})
    rl().refresh(world.env.conn, c, NOW, get=FakeGet({EMIRU: OSError("hiccup")}))
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == [{"url": EMIRU, "status": "ok"}] and e["blocked"] == ""


def test_k1_the_loop_pass_waits_six_hours_after_a_failed_reread_then_tries_again(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="picked")
    set_stored(world, "cr-1", {url_for(1): ok_entry(age=timedelta(hours=30))})
    down = FakeGet({url_for(1): OSError("down")})
    assert refresh_links(world, down) == 1
    assert refresh_links(world, down, now=NOW + timedelta(hours=3)) == 0 and len(down.calls) == 1, "not before 6 h"
    up = FakeGet({url_for(1): (200, page())})
    assert refresh_links(world, up, now=NOW + timedelta(hours=6, minutes=5)) == 1 and up.calls == [url_for(1)]
    got = rl().stored(world.env.conn, "cr-1")[url_for(1)]
    assert got["status"] == "ok" and "failed_at" not in got


def test_only_the_urls_that_need_a_fetch_are_fetched(world):
    c = put_campaign(world, f"Rules: {EMIRU} {GAMING} {DOC}")
    set_stored(world, CID, {EMIRU: entry("ok", text="KEEP", age=timedelta(hours=2)),
                            GAMING: entry("ok", text="STALE", age=timedelta(hours=30))})
    get = FakeGet({GAMING: (200, page()), DOC_EXPORT: (200, RULES_TEXT)})
    out = rl().refresh(world.env.conn, c, NOW, get=get)
    assert get.calls == [GAMING, DOC_EXPORT], "the fresh one is not fetched, the stale and the missing one are"
    assert out[EMIRU]["text"] == "KEEP" and set(out) == {EMIRU, GAMING, DOC}, "the full stored dict is returned"


def test_urls_that_left_the_brief_are_dropped_from_the_stored_dict(world):
    c = put_campaign(world, f"Rules: {EMIRU} {GAMING}")
    rl().refresh(world.env.conn, c, NOW, get=FakeGet(default=(200, page())))
    assert set(rl().stored(world.env.conn, CID)) == {EMIRU, GAMING}
    edited = camp(f"Rules: {EMIRU}", id=CID, title=c.title)
    get = FakeGet(default=(200, page()))
    out = rl().refresh(world.env.conn, edited, NOW + timedelta(minutes=5), get=get)
    assert set(out) == {EMIRU} and get.calls == [], "dropped without any fetch"
    assert set(rl().stored(world.env.conn, CID)) == {EMIRU}
    assert set(kv_json(world)) == {EMIRU}


def test_a_new_url_is_fetched_while_an_unchanged_fresh_one_is_not(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    rl().refresh(world.env.conn, c, NOW, get=FakeGet(default=(200, page())))
    edited = camp(f"Rules: {EMIRU} {GAMING}", id=CID, title=c.title)
    get = FakeGet(default=(200, page()))
    out = rl().refresh(world.env.conn, edited, NOW + timedelta(hours=1), get=get)
    assert get.calls == [GAMING] and set(out) == {EMIRU, GAMING}


def test_a_brief_that_lost_every_link_empties_the_stored_dict(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    rl().refresh(world.env.conn, c, NOW, get=FakeGet(default=(200, page())))
    plain = camp(BASE_BRIEF, id=CID, title=c.title)
    assert rl().refresh(world.env.conn, plain, NOW, get=FakeGet()) == {}
    assert rl().stored(world.env.conn, CID) == {}


def test_each_campaign_has_its_own_stored_dict(world):
    a = put_campaign(world, f"Rules: {EMIRU}", cid="cr-a")
    b = put_campaign(world, f"Rules: {GAMING}", cid="cr-b")
    rl().refresh(world.env.conn, a, NOW, get=FakeGet(default=(200, page())))
    assert set(rl().stored(world.env.conn, "cr-a")) == {EMIRU}
    assert rl().stored(world.env.conn, "cr-b") == {}
    rl().refresh(world.env.conn, b, NOW, get=FakeGet(default=(200, page())))
    assert set(rl().stored(world.env.conn, "cr-b")) == {GAMING}


def test_stored_reads_what_is_in_kv(world):
    set_stored(world, "cr-x", {EMIRU: entry("ok", text="from kv")})
    got = rl().stored(world.env.conn, "cr-x")
    assert got == {EMIRU: {"status": "ok", "text": "from kv", "fetched_at": (NOW - timedelta(hours=1)).isoformat()}}


def test_refresh_changes_nothing_but_its_own_kv_key(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    before = world.snapshot()
    rl().refresh(world.env.conn, c, NOW, get=FakeGet(default=(200, page())))
    assert world.snapshot() == before
    assert [r[0] for r in world.env.rows("SELECT key FROM kv WHERE key LIKE 'rulelinks:%'")] == [f"rulelinks:{CID}"]


def test_text_joins_the_ok_pages_of_the_current_links_by_a_newline(world):
    c = put_campaign(world, f"Rules: {EMIRU} {GAMING} {DOC}")
    set_stored(world, CID, {
        GAMING: entry("ok", text="second page"), EMIRU: entry("ok", text="first page"),
        DOC: entry("unreadable", text=""), "https://reachclipping.com/Gone": entry("ok", text="a page that left")})
    assert rl().text(world.env.conn, c) == "first page\nsecond page", "order of the brief, ok only, current only"


def test_text_is_empty_when_nothing_is_ok_or_nothing_is_linked(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    assert rl().text(world.env.conn, c) == ""
    set_stored(world, CID, {EMIRU: entry("unreadable", text="")})
    assert rl().text(world.env.conn, c) == ""
    plain = put_campaign(world, BASE_BRIEF, cid="cr-plain")
    set_stored(world, "cr-plain", {EMIRU: entry("ok", text="stale leftover")})
    assert rl().text(world.env.conn, plain) == "", "no current links, so nothing"


def test_text_with_one_ok_page_is_just_that_page(world):
    c = put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: entry("ok", text="only page")})
    assert rl().text(world.env.conn, c) == "only page"


def test_unread_lists_the_current_links_with_no_result_or_an_unreadable_one(world):
    c = put_campaign(world, f"Rules: {EMIRU} {GAMING} {DOC}")
    assert rl().unread(world.env.conn, c) == [EMIRU, GAMING, DOC], "nothing stored: all unread, in brief order"
    set_stored(world, CID, {EMIRU: entry("ok"), GAMING: entry("unreadable", text="")})
    assert rl().unread(world.env.conn, c) == [GAMING, DOC]
    set_stored(world, CID, {EMIRU: entry("ok"), GAMING: entry("ok"), DOC: entry("ok"), "https://x.example/gone": entry("unreadable", text="")})
    assert rl().unread(world.env.conn, c) == [], "a stored url that left the brief is not unread"


def test_unread_is_empty_for_a_campaign_without_links(world):
    c = put_campaign(world, BASE_BRIEF)
    assert rl().unread(world.env.conn, c) == []


def test_unread_and_text_never_touch_the_network(world, guards, monkeypatch):
    c = put_campaign(world, f"Rules: {EMIRU}")

    def boom(*a, **k):
        raise AssertionError("fetch_text must not be called")

    monkeypatch.setattr(rl(), "fetch_text", boom)
    rl().unread(world.env.conn, c)
    rl().text(world.env.conn, c)
    rl().stored(world.env.conn, CID)
    assert guards.net == []


# ================================================================================================================
# 4. requirements.unmet(extra_text)
# ================================================================================================================
@pytest.fixture
def req():
    return importlib.import_module("autoclip.requirements")


def plain(**over):
    return make_campaign(title="Clip the Daily Podcast", brief_text=BASE_BRIEF, kind="clipping", **over)


def test_a_code_found_only_in_the_extra_text_is_reported(req):
    assert req.unmet(plain()) == [], "control: the campaign itself is clean"
    assert req.unmet(plain(), extra_text=BAD_RULE) == ["required_sound"]
    assert req.unmet(plain(), BAD_RULE) == ["required_sound"] or req.unmet(plain(), extra_text=BAD_RULE) == ["required_sound"]
    assert req.unmet(plain(), extra_text="Post on a dedicated account.") == ["dedicated_account"]
    assert req.unmet(plain(), extra_text="Creative AI videos where TapCap is the star of the story.") == ["ai_generated"]
    assert req.unmet(plain(), extra_text="60%+ Tier 1 audience.") == ["audience_requirement"]


def test_extra_text_uses_the_same_patterns_and_the_same_near_misses(req):
    for near in ("Turn the sound on for the best effect.", "Grow your account with every post.",
                 "No editing, cropping, captions or overlays allowed.", "Clip the demo of an AI that makes games."):
        assert req.unmet(plain(), extra_text=near) == [], near
    assert req.unmet(plain(), extra_text=RULES_TEXT) == [], "the linked page of the fixtures is clean"


def test_extra_text_is_matched_with_the_same_case_and_whitespace_tolerance(req):
    assert req.unmet(plain(), extra_text=BAD_RULE.upper()) == ["required_sound"]
    assert req.unmet(plain(), extra_text="  \n" + BAD_RULE.replace(" ", " \n  ") + "\n") == ["required_sound"]


def test_an_empty_extra_text_gives_exactly_the_old_result(req):
    cases = [
        plain(), make_campaign(brief_text=BAD_RULE), make_campaign(brief_text="Post on a dedicated account.", kind="music"),
        make_campaign(title="Foo Sound Campaign", brief_text=None),
        make_campaign(brief_text=" ".join([BAD_RULE, "Post on a dedicated account.", "60%+ Tier 1 audience."]), kind="music"),
    ]
    for c in cases:
        assert req.unmet(c, extra_text="") == req.unmet(c), c.brief_text
    assert req.unmet(cases[1], extra_text="") == ["required_sound"]


def test_codes_of_the_brief_and_of_the_extra_text_come_back_in_the_fixed_order_once_each(req):
    c = make_campaign(brief_text="Post on a dedicated account.")
    assert req.unmet(c, extra_text=BAD_RULE) == ["required_sound", "dedicated_account"]
    assert req.unmet(make_campaign(brief_text=BAD_RULE), extra_text=BAD_RULE + " Post on a dedicated account.") == \
        ["required_sound", "dedicated_account"]
    both = make_campaign(brief_text="60%+ Tier 1 audience.", kind="music")
    assert req.unmet(both, extra_text=BAD_RULE + " Post on a dedicated account.") == \
        ["required_sound", "music_campaign", "dedicated_account", "audience_requirement"]


def test_extra_text_does_not_change_the_campaign_and_the_module_stays_pure(req, guards):
    c = plain()
    before = (c.title, c.brief_text, c.kind)
    req.unmet(c, extra_text=BAD_RULE)
    assert (c.title, c.brief_text, c.kind) == before
    assert guards.net == [] and guards.proc == []


# ================================================================================================================
# 5. loop.campaign_block
# ================================================================================================================
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


def store_pages(world, cid: str = CID, **pages) -> None:
    """Refresh the stored campaign with a fake get, the way the loop would."""
    rl().refresh(world.env.conn, stored_campaign(world, cid), NOW, get=ok_get(**pages))


def block(world, loop, cid: str = CID):
    return loop.campaign_block(world.env.conn, stored_campaign(world, cid), NOW)


def test_a_campaign_with_a_rule_link_that_was_not_read_is_blocked_with_the_first_unread_url(world, loop):
    put_campaign(world, f"Rules: {EMIRU} and {DOC}")
    assert block(world, loop) == f"rules link not read: {EMIRU}"


def test_the_first_unread_url_skips_the_ones_already_read(world, loop):
    put_campaign(world, f"Rules: {EMIRU} {GAMING}")
    set_stored(world, CID, {EMIRU: entry("ok")})
    assert block(world, loop) == f"rules link not read: {GAMING}"
    set_stored(world, CID, {EMIRU: entry("ok"), GAMING: entry("ok")})
    assert block(world, loop) is None, "control: both read and clean"


def test_an_unreadable_link_blocks_like_an_unread_one(world, loop):
    put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: entry("unreadable", text="")})
    assert block(world, loop) == f"rules link not read: {EMIRU}"


def test_a_read_clean_page_does_not_block(world, loop):
    put_campaign(world, f"Rules: {EMIRU}")
    store_pages(world, **{EMIRU: page()})
    assert rl().unread(world.env.conn, stored_campaign(world)) == [], "setup: it is read"
    assert block(world, loop) is None


def test_a_code_found_only_in_the_linked_page_blocks_like_one_in_the_brief(world, loop):
    put_campaign(world, f"Rules: {EMIRU}")
    store_pages(world, **{EMIRU: page(text=RULES_TEXT + " " + BAD_RULE)})
    assert block(world, loop) == "requirements: required_sound"
    put_campaign(world, f"Rules: {GAMING}", cid="cr-two")
    store_pages(world, "cr-two", **{GAMING: page(text=RULES_TEXT + " Post on a dedicated account.")})
    assert block(world, loop, "cr-two") == "requirements: dedicated_account"


def test_codes_from_the_brief_and_the_page_are_listed_together_in_order(world, loop):
    put_campaign(world, f"Post on a dedicated account. Rules: {EMIRU}")
    store_pages(world, **{EMIRU: page(text=RULES_TEXT + " " + BAD_RULE + " 60%+ Tier 1 audience.")})
    assert block(world, loop) == "requirements: required_sound, dedicated_account", "the audience rule only warns"


def test_text_that_only_lives_in_a_script_or_style_block_blocks_nothing(world, loop):
    put_campaign(world, f"Rules: {EMIRU}")
    body = page(head_extra=f"<script>var rule = '{BAD_RULE}';</script><style>.r:after{{content:'{BAD_RULE}'}}</style>")
    store_pages(world, **{EMIRU: body})
    assert block(world, loop) is None


def test_requirements_win_over_an_unread_link(world, loop):
    put_campaign(world, f"Rules: {EMIRU} {GAMING}")
    set_stored(world, CID, {EMIRU: entry("ok", text=RULES_TEXT + " " + BAD_RULE)})   # GAMING stays unread
    assert block(world, loop) == "requirements: required_sound", "a rule we cannot meet outranks an unread page"


def test_a_requirement_of_the_brief_itself_wins_over_an_unread_link(world, loop):
    put_campaign(world, f"{BAD_RULE} Rules: {EMIRU}")
    assert block(world, loop) == "requirements: required_sound"


def test_an_unread_link_wins_over_the_live_sound_flag(world, loop):
    from autoclip import db
    from conftest import iso

    put_campaign(world, f"Rules: {EMIRU}")
    db.kv_set(world.env.conn, f"requires_sound:{CID}", iso(NOW - timedelta(hours=2)))
    assert block(world, loop) == f"rules link not read: {EMIRU}"
    store_pages(world, **{EMIRU: page()})
    assert block(world, loop) == "required sound", "once the rules are read the flag shows again"


def test_a_campaign_without_rule_links_is_blocked_exactly_as_before(world, loop):
    from autoclip import db
    from conftest import iso

    put_campaign(world, BASE_BRIEF)
    assert block(world, loop) is None
    db.kv_set(world.env.conn, f"requires_sound:{CID}", iso(NOW - timedelta(hours=2)))
    assert block(world, loop) == "required sound"
    put_campaign(world, BAD_RULE, cid="cr-req")
    assert block(world, loop, "cr-req") == "requirements: required_sound"


def test_never_host_links_do_not_block_but_a_listed_ordinary_link_next_to_a_word_does(world, loop):
    put_campaign(world, "Clip it. Rules: https://youtube.com/watch?v=abc and https://example.com/episode-1",
                 source_footage_urls=["https://example.com/episode-1", "https://youtube.com/watch?v=abc"])
    assert block(world, loop) == "rules link not read: https://example.com/episode-1", "L1: listing excludes nothing"
    put_campaign(world, "Clip it. Rules: https://youtube.com/watch?v=abc", cid="cr-yt",
                 source_footage_urls=["https://youtube.com/watch?v=abc"])
    assert block(world, loop, "cr-yt") is None, "control: a never host alone blocks nothing"


def test_campaign_block_never_touches_the_network_or_refetches_an_old_result(world, loop, guards, monkeypatch):
    put_campaign(world, f"Rules: {EMIRU}")
    set_stored(world, CID, {EMIRU: entry("ok", age=timedelta(days=5))})   # far older than 24 h

    def boom(*a, **k):
        raise AssertionError("campaign_block must not fetch")

    monkeypatch.setattr(rl(), "fetch_text", boom)
    monkeypatch.setattr(rl(), "refresh", boom)
    assert block(world, loop) is None, "an old ok result still counts: campaign_block does not refetch"
    set_stored(world, CID, {})
    assert block(world, loop) == f"rules link not read: {EMIRU}"
    assert guards.net == [] and guards.proc == []


def test_campaign_block_changes_nothing_with_rule_links(world, loop):
    put_campaign(world, f"Rules: {EMIRU}")
    before = (world.snapshot(), world.env.rows("SELECT key, value FROM kv WHERE key LIKE 'rulelinks:%' ORDER BY key"))
    block(world, loop)
    assert (world.snapshot(), world.env.rows("SELECT key, value FROM kv WHERE key LIKE 'rulelinks:%' ORDER BY key")) == before


@pytest.mark.parametrize("status", ["new", "open", "picked", "joined"])
def test_the_block_does_not_depend_on_the_status(world, loop, status):
    put_campaign(world, f"Rules: {EMIRU}", status=status)
    assert block(world, loop) == f"rules link not read: {EMIRU}"


# ================================================================================================================
# 6. a blocked campaign is not joined, fetched, clipped or posted
# ================================================================================================================
def test_an_open_campaign_with_an_unread_link_is_not_joined_while_another_one_is(world, loop):
    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    put_campaign(world, f"Rules: {EMIRU}", cid="cr-link", status="open", score=90.0)
    put_campaign(world, BASE_BRIEF, cid="cr-plain", status="open", score=40.0)
    job = loop.pick_heavy_job(world.env.conn, world.env.cfg, NOW)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-plain"
    store_pages(world, "cr-link", **{EMIRU: page()})
    job = loop.pick_heavy_job(world.env.conn, world.env.cfg, NOW)
    assert job_cid(job) == "cr-link", "control: once read and clean the higher ranked one is joined"


def test_an_open_campaign_whose_linked_rules_cannot_be_met_is_not_joined(world, loop):
    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    put_campaign(world, f"Rules: {EMIRU}", cid="cr-link", status="open", score=90.0)
    put_campaign(world, BASE_BRIEF, cid="cr-plain", status="open", score=40.0)
    store_pages(world, "cr-link", **{EMIRU: page(text=RULES_TEXT + " " + BAD_RULE)})
    assert job_cid(loop.pick_heavy_job(world.env.conn, world.env.cfg, NOW)) == "cr-plain"


def test_a_joined_campaign_with_an_unread_link_is_not_fetched_or_clipped(world, loop):
    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    put_campaign(world, f"Rules: {EMIRU}", cid="cr-link", status="joined", score=50.0)
    assert loop.pick_heavy_job(world.env.conn, world.env.cfg, NOW) is None, "nothing may be fetched for it"
    store_pages(world, "cr-link", **{EMIRU: page()})
    job = loop.pick_heavy_job(world.env.conn, world.env.cfg, NOW)
    assert job is not None and job_cid(job) == "cr-link", "control: read and clean, it is worked"


def test_a_ready_clip_of_a_campaign_with_an_unread_link_is_not_posted_then_is_once_read(world):
    put_campaign(world, f"Rules: {EMIRU}")
    clip = world.clip(CID, "a")
    assert world.stage("ig1")["action"] == "skip", "unread rules: nothing is posted"
    store_pages(world, **{EMIRU: page()})
    res = world.stage("ig1")
    assert res["action"] == "would_post" and int(res["clip"]) == clip, res


def test_a_ready_clip_of_a_campaign_whose_linked_rules_are_unmeetable_is_not_posted(world):
    put_campaign(world, f"Rules: {EMIRU}")
    world.clip(CID, "a")
    store_pages(world, **{EMIRU: page(text=RULES_TEXT + " " + BAD_RULE)})
    assert world.stage("ig1")["action"] == "skip"


# ================================================================================================================
# 7. loop.refresh_rule_links
# ================================================================================================================
def refresh_links(world, get, limit=10, now=NOW):
    from autoclip import loop

    return loop.refresh_rule_links(world.env.conn, world.env.cfg, now, get=get, limit=limit)


def url_for(i: int) -> str:
    return f"https://reachclipping.com/Camp{i}"


def test_it_reads_the_links_of_live_campaigns_and_returns_how_many_campaigns_it_fetched(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="open", score=10)
    put_campaign(world, f"Rules: {url_for(2)}", cid="cr-2", status="picked")
    put_campaign(world, f"Rules: {url_for(3)} {url_for(33)}", cid="cr-3", status="joined")
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 3, "campaigns, not links"
    assert sorted(get.calls) == sorted([url_for(1), url_for(2), url_for(3), url_for(33)])
    assert set(rl().stored(world.env.conn, "cr-3")) == {url_for(3), url_for(33)}


@pytest.mark.parametrize("status", ["new", "rejected", "done", "gated", "expired"])
def test_campaigns_that_are_not_live_are_not_read(world, status):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-dead", status=status)
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 0 and get.calls == []


@pytest.mark.parametrize("status", ["open", "picked", "joined"])
def test_each_live_status_is_read(world, status):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-live", status=status)
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 1 and get.calls == [url_for(1)]


def test_campaigns_without_rule_links_are_ignored_and_use_no_limit(world):
    put_campaign(world, BASE_BRIEF, cid="cr-plain", status="picked")
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-link", status="open")
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get, limit=1) == 1 and get.calls == [url_for(1)]


def test_worked_campaigns_come_first_then_open_ones_by_score_descending(world):
    for i, (status, score) in enumerate([("open", 80), ("open", 95), ("open", 20), ("picked", 1), ("joined", 2)], 1):
        put_campaign(world, f"Rules: {url_for(i)}", cid=f"cr-{i}", status=status, score=score)
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 5
    assert set(get.calls[:2]) == {url_for(4), url_for(5)}, "picked and joined first, whatever their score"
    assert get.calls[2:] == [url_for(2), url_for(1), url_for(3)], "then open ones, best score first"


def test_the_limit_stops_after_that_many_campaigns(world):
    for i, (status, score) in enumerate([("open", 80), ("open", 95), ("open", 20), ("picked", 1), ("joined", 2)], 1):
        put_campaign(world, f"Rules: {url_for(i)}", cid=f"cr-{i}", status=status, score=score)
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get, limit=3) == 3
    assert set(get.calls[:2]) == {url_for(4), url_for(5)} and get.calls[2:] == [url_for(2)], get.calls
    assert refresh_links(world, FakeGet(default=(200, page())), limit=0) == 0


def test_the_default_limit_is_ten_campaigns(world):
    for i in range(1, 14):
        put_campaign(world, f"Rules: {url_for(i)}", cid=f"cr-{i}", status="open", score=100 - i)
    get = FakeGet(default=(200, page()))
    from autoclip import loop

    assert loop.refresh_rule_links(world.env.conn, world.env.cfg, NOW, get=get) == 10
    assert get.calls == [url_for(i) for i in range(1, 11)], "the best ten, in order"


def test_the_limit_counts_campaigns_with_a_fetch_not_campaigns_that_were_fresh(world):
    for i in range(1, 4):
        put_campaign(world, f"Rules: {url_for(i)}", cid=f"cr-{i}", status="open", score=100 - i)
    for i in range(1, 4):                          # the three best are read and fresh
        set_stored(world, f"cr-{i}", {url_for(i): entry("ok", age=timedelta(hours=1))})
    put_campaign(world, f"Rules: {url_for(9)}", cid="cr-9", status="open", score=1)
    put_campaign(world, f"Rules: {url_for(10)}", cid="cr-10", status="open", score=0.5)
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get, limit=1) == 1
    assert get.calls == [url_for(9)], "the fresh campaigns are skipped and do not use the limit"


def test_a_campaign_whose_links_are_all_fresh_is_not_fetched_again(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="picked")
    set_stored(world, "cr-1", {url_for(1): entry("ok", age=timedelta(hours=23))})
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 0 and get.calls == []
    set_stored(world, "cr-1", {url_for(1): entry("ok", age=timedelta(hours=25))})
    assert refresh_links(world, get) == 1 and get.calls == [url_for(1)]


def test_an_unreadable_result_is_retried_after_six_hours_not_before(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="picked")
    set_stored(world, "cr-1", {url_for(1): entry("unreadable", text="", age=timedelta(hours=5))})
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 0
    set_stored(world, "cr-1", {url_for(1): entry("unreadable", text="", age=timedelta(hours=7))})
    assert refresh_links(world, get) == 1
    assert rl().stored(world.env.conn, "cr-1")[url_for(1)]["status"] == "ok"


def test_a_second_pass_straight_after_the_first_fetches_nothing(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="open")
    get = FakeGet(default=(200, page()))
    assert refresh_links(world, get) == 1
    assert refresh_links(world, get, now=NOW + timedelta(minutes=10)) == 0 and len(get.calls) == 1


def test_a_get_that_raises_is_stored_unreadable_and_the_pass_goes_on(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="picked")
    put_campaign(world, f"Rules: {url_for(2)}", cid="cr-2", status="joined")
    get = FakeGet({url_for(1): OSError("down"), url_for(2): (200, page())})
    assert refresh_links(world, get) == 2
    assert rl().stored(world.env.conn, "cr-1")[url_for(1)]["status"] == "unreadable"
    assert rl().stored(world.env.conn, "cr-2")[url_for(2)]["status"] == "ok"


def test_an_error_inside_the_pass_is_logged_as_a_warn_and_never_raised(world):
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="picked")
    world.env.conn.execute("DROP TABLE kv")
    world.env.conn.commit()
    got = refresh_links(world, FakeGet(default=(200, page())))
    assert isinstance(got, int) and got <= 1
    warns = [r for r in log_records(world.env) if str(r.get("level", "")).lower() in ("warn", "warning")]
    assert warns, "the error is logged as a warn event"


def test_an_error_ends_the_pass_the_campaigns_after_it_are_not_read(world, monkeypatch):
    for i in (1, 2, 3):
        put_campaign(world, f"Rules: {url_for(i)}", cid=f"cr-{i}", status="open", score=100 - i)
    real = rl().refresh
    seen: list[str] = []

    def flaky(conn, campaign, now, get=None):
        seen.append(campaign.id)
        if campaign.id == "cr-2":
            raise RuntimeError("exploded")
        return real(conn, campaign, now, get=get)

    _patch_everywhere(monkeypatch, real, flaky)
    got = refresh_links(world, FakeGet(default=(200, page())))
    assert seen == ["cr-1", "cr-2"], "the pass ended at the error"
    assert isinstance(got, int) and got <= 1
    assert rl().stored(world.env.conn, "cr-3") == {}
    assert [r for r in log_records(world.env) if str(r.get("level", "")).lower() in ("warn", "warning")]


def test_it_never_fetches_without_a_live_campaign_and_never_touches_the_network_with_a_get(world, guards):
    assert refresh_links(world, FakeGet(default=(200, page()))) == 0
    put_campaign(world, f"Rules: {url_for(1)}", cid="cr-1", status="picked")
    refresh_links(world, FakeGet(default=(200, page())))
    assert guards.net == [] and guards.proc == []


def test_main_loop_reads_new_campaigns_once_per_pass_before_it_picks_heavy_work(world, monkeypatch):
    from autoclip import loop

    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    put_campaign(world, f"Rules: {EMIRU}", cid="cr-new", status="open", score=70.0)
    assert_live(world, "cr-new")
    events: list[str] = []
    real_refresh, real_pick = loop.refresh_rule_links, loop.pick_heavy_job
    fetched: list[str] = []

    def spy_refresh(*a, **k):
        events.append("refresh")
        return real_refresh(*a, **k)

    def spy_pick(*a, **k):
        events.append("pick")
        return real_pick(*a, **k)

    def fake_fetch(url, get=None):
        fetched.append(url)
        return RULES_TEXT

    _patch_everywhere(monkeypatch, real_refresh, spy_refresh)
    _patch_everywhere(monkeypatch, real_pick, spy_pick)
    _patch_everywhere(monkeypatch, rl().fetch_text, fake_fetch)
    loop.run(world.env.cfg, once=True, sleep=lambda _s: None)
    assert events.count("refresh") == 1, f"once per pass: {events}"
    assert "pick" in events, "setup: the pass looked for heavy work"
    assert events.index("refresh") < events.index("pick"), f"read before heavy work is picked: {events}"
    assert fetched == [EMIRU], "the newly scouted campaign was read within the one pass"
    assert rl().stored(world.env.conn, "cr-new")[EMIRU]["status"] == "ok"


# ================================================================================================================
# 8. the remote status
# ================================================================================================================
def test_every_campaign_entry_has_rule_links_empty_when_there_are_none(world):
    put_campaign(world, BASE_BRIEF)
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == []


def test_rule_links_lists_the_current_links_with_ok_unreadable_or_unread(world):
    put_campaign(world, f"Rules: {EMIRU} {GAMING} {DOC}")
    set_stored(world, CID, {EMIRU: entry("ok"), GAMING: entry("unreadable", text=""),
                            "https://reachclipping.com/Gone": entry("ok")})
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == [{"url": EMIRU, "status": "ok"}, {"url": GAMING, "status": "unreadable"},
                               {"url": DOC, "status": "unread"}]
    assert all(set(x) == {"url", "status"} for x in e["rule_links"])


def test_a_campaign_with_all_links_read_shows_ok_and_is_not_blocked(world):
    put_campaign(world, f"Rules: {EMIRU}")
    store_pages(world, **{EMIRU: page()})
    (e,) = world.tick()["campaigns"]
    assert e["rule_links"] == [{"url": EMIRU, "status": "ok"}] and e["blocked"] == ""


def test_blocked_shows_the_new_reasons_with_no_further_change(world):
    put_campaign(world, f"Rules: {EMIRU}", cid="cr-unread")
    put_campaign(world, f"Rules: {GAMING}", cid="cr-bad")
    store_pages(world, "cr-bad", **{GAMING: page(text=RULES_TEXT + " " + BAD_RULE)})
    got = {e["id"]: e["blocked"] for e in world.tick()["campaigns"]}
    assert got == {"cr-unread": f"rules link not read: {EMIRU}", "cr-bad": "requirements: required_sound"}


def test_the_tick_never_fetches_a_rule_page(world, guards, monkeypatch):
    put_campaign(world, f"Rules: {EMIRU}")

    def boom(*a, **k):
        raise AssertionError("the tick must not fetch")

    monkeypatch.setattr(rl(), "fetch_text", boom)
    monkeypatch.setattr(rl(), "refresh", boom)
    st = world.tick()
    assert errors_of(st) == []
    assert st["campaigns"][0]["rule_links"] == [{"url": EMIRU, "status": "unread"}]
    assert guards.net == [] and guards.proc == []
    assert rl().stored(world.env.conn, CID) == {}, "and it stores nothing"


def test_the_old_campaign_keys_are_all_still_in_the_entry(world):
    put_campaign(world, f"Rules: {EMIRU}")
    (e,) = world.tick()["campaigns"]
    for key in ("id", "title", "niche", "status", "platforms", "requires_sound", "ready", "posted", "posts",
                "requirements", "blocked"):
        assert key in e, key


# ================================================================================================================
# 9. the joined-campaign notice and warn event now fire for the new reasons
# ================================================================================================================
def test_a_joined_campaign_that_becomes_blocked_by_an_unread_link_tells_the_owner_once(world, loop):
    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    c = put_campaign(world, f"Rules: {EMIRU}", status="joined", score=90.0)
    assert_live(world)
    assert notice_texts(world.env, c.title) == [] and warn_events(world.env, CID) == []
    loop.run(world.env.cfg, once=True, sleep=lambda _s: None)       # the real pass: the network is down, so unreadable
    reason = f"rules link not read: {EMIRU}"
    assert len(warn_events(world.env, CID)) == 1, warn_events(world.env, CID)
    assert warn_events(world.env, CID)[0].get("reason") == reason
    assert len(notice_texts(world.env, c.title)) == 1
    for _ in range(3):
        loop.run(world.env.cfg, once=True, sleep=lambda _s: None)
    assert len(warn_events(world.env, CID)) == 1 and len(notice_texts(world.env, c.title)) == 1, "later passes are silent"


def test_a_joined_campaign_with_a_clean_linked_page_gets_no_notice(world, loop, monkeypatch):
    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    c = put_campaign(world, f"Rules: {EMIRU}", status="joined", score=90.0)
    assert_live(world)
    _patch_everywhere(monkeypatch, rl().fetch_text, lambda url, get=None: RULES_TEXT)
    loop.run(world.env.cfg, once=True, sleep=lambda _s: None)
    assert rl().stored(world.env.conn, CID)[EMIRU]["status"] == "ok", "setup: the pass read the page"
    assert block(world, loop) is None and rl().unread(world.env.conn, stored_campaign(world)) == [], "control: read and clean"
    assert warn_events(world.env, CID) == [] and notice_texts(world.env, c.title) == []


def test_a_joined_campaign_blocked_by_a_requirement_of_its_linked_page_is_reported_with_that_reason(world, loop, monkeypatch):
    use_settings(world.env, top_n_campaigns=10, clip_buffer=8)
    c = put_campaign(world, f"Rules: {EMIRU}", status="joined", score=90.0)
    assert_live(world)
    _patch_everywhere(monkeypatch, rl().fetch_text, lambda url, get=None: RULES_TEXT + " " + BAD_RULE)
    loop.run(world.env.cfg, once=True, sleep=lambda _s: None)
    (event,) = warn_events(world.env, CID)
    assert event.get("reason") == "requirements: required_sound"
    assert len(notice_texts(world.env, c.title)) == 1
