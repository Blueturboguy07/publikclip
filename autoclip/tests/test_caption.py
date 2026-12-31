"""Clip caption rules (SPEC sections 3 and 4).

The contract does not name the function that assembles a caption, so the tests
locate it through `resolve_caption_fn()` (ASSUMPTIONS.md A10, G2) and bind
arguments by parameter name. Rules under test:
  * campaign-required tags and mentions are present;
  * 3 to 5 topical hashtags, never #fyp, #reels, #explore (any case);
  * YouTube title under 70 characters;
  * no duplicated tags, no em dash in anything we publish.
"""
from __future__ import annotations

import importlib
import inspect
import re

import pytest

from conftest import make_campaign

BANNED = {"fyp", "reels", "explore"}
CANDIDATE_MODULES = ("autoclip.clip", "autoclip.clip.caption", "autoclip.clip.captions", "autoclip.caption")
CANDIDATE_NAMES = (
    "build_caption", "make_caption", "compose_caption", "caption_for", "build_post_caption",
    "finalize_caption", "build_caption_text", "write_caption", "format_caption", "assemble_caption",
)
HOOK_PARAMS = {"hook", "hook_line", "line", "text", "hook_text", "headline", "body", "caption_hook"}
TAG_PARAMS = {
    "hashtags", "tags", "topical_tags", "topical_hashtags", "topics", "candidate_tags",
    "candidate_hashtags", "topical", "topic_tags", "hashtag_candidates",
}
CAMPAIGN_PARAMS = {"campaign", "camp", "c"}
PLATFORM_PARAMS = {"platform"}


def resolve_caption_fn():
    tried = []
    for mod_name in CANDIDATE_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        for name in CANDIDATE_NAMES:
            fn = getattr(mod, name, None)
            if callable(fn) and not inspect.isclass(fn):
                return fn
        tried.append(mod_name)
    pytest.fail(
        "contract gap G2: no caption builder found. Expected one of "
        f"{CANDIDATE_NAMES} in {CANDIDATE_MODULES} taking (campaign, hook, topical tags, platform). "
        "See tests/ASSUMPTIONS.md."
    )


def build(campaign, hook, topical, platform="instagram"):
    fn = resolve_caption_fn()
    kwargs = {}
    for pname, param in inspect.signature(fn).parameters.items():
        low = pname.lower()
        if low in CAMPAIGN_PARAMS:
            kwargs[pname] = campaign
        elif low in HOOK_PARAMS:
            kwargs[pname] = hook
        elif low in TAG_PARAMS:
            kwargs[pname] = list(topical)
        elif low in PLATFORM_PARAMS:
            kwargs[pname] = platform
        elif param.default is inspect.Parameter.empty and param.kind in (
            param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY
        ):
            pytest.fail(f"contract gap G2: cannot bind required parameter {pname!r} of {fn.__name__}")
    return normalize(fn(**kwargs))


class Out:
    def __init__(self, caption_text: str, hashtags: list[str], title: str):
        self.caption_text, self.hashtags, self.title = caption_text or "", list(hashtags or []), title or ""

    @property
    def tags(self) -> set[str]:
        inline = set(re.findall(r"#(\w+)", self.caption_text.lower()))
        return {t.lstrip("#").lower() for t in self.hashtags} | inline


def normalize(raw) -> Out:
    if isinstance(raw, dict):
        return Out(raw.get("caption_text", raw.get("caption")), raw.get("hashtags"), raw.get("title"))
    if isinstance(raw, (tuple, list)) and len(raw) == 3:
        return Out(*raw)
    caption = getattr(raw, "caption_text", None)
    if caption is None:
        caption = getattr(raw, "caption", "")
    return Out(caption, getattr(raw, "hashtags", []), getattr(raw, "title", ""))


def topical_count(out: Out, campaign) -> int:
    required = {t.lstrip("#").lower() for t in campaign.required_tags}
    return len(out.tags - required - {"ad", "advertisement", "sponsored"})


GOOD_TAGS = ["#podcast", "#startup", "#founder", "#entrepreneur", "#mindset", "#business", "#motivation"]
HOOK = "He quit a six figure job for this one idea"


# ---------------------------------------------------------------- required tags and mentions
def test_required_tags_and_mentions_are_present():
    c = make_campaign(required_tags=["#acme", "#ad"], required_mentions=["@acmepod", "@acme_official"])
    out = build(c, HOOK, GOOD_TAGS[:4])
    assert {"acme", "ad"} <= out.tags
    low = out.caption_text.lower()
    assert "@acmepod" in low and "@acme_official" in low


def test_required_tags_given_without_hash_still_appear_as_hashtags():
    c = make_campaign(required_tags=["acme"], required_mentions=[])
    out = build(c, HOOK, GOOD_TAGS[:4])
    assert "acme" in out.tags


def test_required_tag_is_not_duplicated_when_topical_list_repeats_it():
    c = make_campaign(required_tags=["#acme"], required_mentions=[])
    out = build(c, HOOK, ["#Acme", "#podcast", "#startup", "#founder"])
    lowered = [t.lstrip("#").lower() for t in out.hashtags]
    assert lowered.count("acme") <= 1
    assert out.caption_text.lower().count("#acme") <= 1 or "acme" not in lowered


def test_campaign_without_requirements_still_gets_a_clean_caption():
    c = make_campaign(required_tags=[], required_mentions=[])
    out = build(c, HOOK, GOOD_TAGS[:5])
    assert out.caption_text.strip()
    assert 3 <= topical_count(out, c) <= 5


# ---------------------------------------------------------------- 3 to 5 topical hashtags
@pytest.mark.parametrize("n_candidates", [3, 4, 5, 6, 7])
def test_topical_hashtag_count_is_three_to_five(n_candidates):
    c = make_campaign(required_tags=["#acme"])
    out = build(c, HOOK, GOOD_TAGS[:n_candidates])
    assert 3 <= topical_count(out, c) <= 5


def test_many_required_tags_leave_room_for_two_topical_tags_on_instagram():
    c = make_campaign(required_tags=["#acme", "#ad", "#sponsored", "#acmepod"])
    out = build(c, HOOK, GOOD_TAGS[:6])
    assert {"acme", "acmepod"} <= out.tags
    assert [t for t in ("ad", "advertisement", "sponsored") if t in out.tags] == ["ad"]  # EC4: one disclosure
    assert topical_count(out, c) == 2
    assert len(out.tags) == 5


# ---------------------------------------------------------------- banned tags
@pytest.mark.parametrize("banned", ["#fyp", "#reels", "#explore", "#FYP", "#Reels", "#Explore"])
def test_banned_hashtags_are_removed_in_any_case(banned):
    c = make_campaign()
    out = build(c, HOOK, [banned] + GOOD_TAGS[:5])
    assert not (out.tags & BANNED)
    assert 3 <= topical_count(out, c) <= 5


def test_all_banned_tags_together_are_removed_and_good_ones_kept():
    c = make_campaign()
    out = build(c, HOOK, ["#fyp", "#reels", "#explore", "#FYP"] + GOOD_TAGS[:4])
    assert not (out.tags & BANNED)
    assert not re.search(r"#(fyp|reels|explore)\b", out.caption_text, re.I)
    assert {"podcast", "startup", "founder"} <= out.tags


def test_no_duplicate_tags_case_insensitive():
    c = make_campaign(required_tags=[])
    out = build(c, HOOK, ["#podcast", "#Podcast", "#PODCAST", "#startup", "#founder", "#mindset"])
    lowered = [t.lstrip("#").lower() for t in out.hashtags]
    assert len(lowered) == len(set(lowered))


# ---------------------------------------------------------------- title (YouTube)
@pytest.mark.parametrize("length", [69, 70, 71, 150, 400])
def test_title_is_always_under_70_characters(length):
    c = make_campaign(platforms=["youtube"], cpm_by_platform={"youtube": 3.0})
    hook = ("word " * 100)[:length].strip()
    out = build(c, hook, GOOD_TAGS[:4], platform="youtube")
    assert out.title
    assert len(out.title) < 70


def test_short_title_is_kept_whole():
    c = make_campaign(platforms=["youtube"], cpm_by_platform={"youtube": 3.0})
    out = build(c, HOOK, GOOD_TAGS[:4], platform="youtube")
    assert HOOK.lower() in out.title.lower()


def test_caption_carries_the_hook_line():
    c = make_campaign()
    out = build(c, HOOK, GOOD_TAGS[:4])
    assert HOOK.lower() in out.caption_text.lower()


# ---------------------------------------------------------------- house style
def test_no_em_dash_in_anything_we_publish():
    dash = chr(0x2014)  # built at runtime so this file itself has no em dash
    c = make_campaign()
    out = build(c, f"He quit his job {dash} and never looked back", GOOD_TAGS[:4])
    assert dash not in out.caption_text
    assert dash not in out.title
    assert all(dash not in t for t in out.hashtags)
