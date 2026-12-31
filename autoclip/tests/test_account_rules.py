"""Rules about the ACCOUNT that posts (branding, allowed platforms) and two demands the bot cannot meet."""
from __future__ import annotations

import pytest

from autoclip import compliance, requirements
from autoclip.config import Account
from autoclip.types import Campaign

PEBBLO = ("Only clip Pebblo's videos!\nYour account must be branded around Pebblo, including your @, display name, "
           "and profile picture.")


def camp(brief, platforms=("instagram", "youtube")):
    return Campaign(id="c", source="contentrewards", url="u", title="T", platforms=list(platforms), brief_text=brief,
                    platform_rates_usd={p: 1.0 for p in platforms}, status="joined")


def acct(handle, platform="youtube"):
    return Account(id="a", platform=platform, handle=handle, profile_dir="p", niche="gaming")


@pytest.mark.parametrize("handle, ok", [("pebblomomentslab", True), ("Pebblo.Clips", True), ("dailyclips-x1", False),
                                        ("clipstation", False), ("", False)])
def test_a_campaign_branded_around_one_creator_goes_only_to_a_matching_account(handle, ok):
    got = compliance.check_campaign_for_account(camp(PEBBLO), acct(handle))
    assert got == ([] if ok else ["account_not_branded:pebblo"])


@pytest.mark.parametrize("text, names", [
    ("❌ Accounts that aren't branded around Pebblo", ["pebblo"]),
    ("all from your one Pebblo-branded account on each platform", ["pebblo"]),
    ("Page must be branded to Harry Stebbings and post daily", ["harrystebbings"]),
    ("You must run a fan page for Nic Vans.", ["nicvans"]),
    ("❌ Accounts that aren't branded around Pebblo ❌ Posts on platforms other than TikTok", ["pebblo"]),
    ("You need to have a dedicated and new fan page for this campaign to participate.", [""]),
    ("Your account must be branded around the creator.", [""]),
    ("Your account does not need to be branded around Pebblo.", []),
    ("No Dedicated Page Needed. Clip the best branded moments.", []),
    ("Post on your account. We love well made clips.", []),
])
def test_the_name_in_the_branding_rule_is_read(text, names):
    assert requirements.branded_around(text) == names


def test_a_branding_rule_without_a_readable_name_matches_no_account():
    assert compliance.check_campaign_for_account(camp("Your account must be branded around the creator."), acct("creatorclips")) \
        == ["account_not_branded:unknown"]


def test_the_rule_is_also_read_from_the_linked_rule_page():
    c = camp("Clip the podcast.")
    assert compliance.check_campaign_for_account(c, acct("x1")) == []
    assert compliance.check_campaign_for_account(c, acct("x1"), rules_text=PEBBLO) == ["account_not_branded:pebblo"]


@pytest.mark.parametrize("text, plats", [
    ("* Post on TikTok or Instagram. * Use only these 3 videos", {"tiktok", "instagram"}),
    ("Post to TikTok, Instagram Reels, YouTube Shorts, and X. Submit", {"tiktok", "instagram", "youtube", "x"}),
    ("You can post on TikTok or Instagram.", set()), ("Post on time.", set()),
])
def test_the_platforms_the_rules_allow(text, plats):
    assert requirements.post_platforms(text) == plats


def test_an_account_on_a_platform_the_rules_leave_out_is_refused():
    rules = "Post on TikTok or Instagram."
    assert compliance.check_campaign_for_account(camp("Clip it."), acct("h"), rules_text=rules) == ["platform_not_allowed_by_rules:youtube"]
    assert compliance.check_campaign_for_account(camp("Clip it."), acct("h", "instagram"), rules_text=rules) == []


@pytest.mark.parametrize("text, code", [
    ('Requirement 1 : You must Pin the first comment on your video stating "Watch Live @X"', "pinned_comment"),
    ("Turn on the paid partnership label on Instagram.", "paid_label"),
    ("Creator shows their face on camera", "creator_footage"),
    ("Must add the game link to your channel description/bio and encourage viewers.", "bio_setup"),
    ("1. Set username + bio to a health identity, add a profile photo", "bio_setup"),
    ("Include an analytics screenshot showing majority-USA audience", "analytics_proof"),
    ("Name CoreAgeRx at the end of your video (verbal, on-screen text, or end card)", "brand_end_card"),
])
def test_demands_the_bot_cannot_meet_block_the_campaign(text, code):
    assert requirements.blocking(camp("Clip it."), text) == [code]
    assert requirements.describe(code) != code


@pytest.mark.parametrize("text", ["A pinned comment is optional.", "You do not need a paid partnership label.",
                                  "Put the link in the description or a pinned comment.",
                                  "No link in your bio needed.", "Check your analytics before you post.",
                                  "Never block hosts' faces.", "A face, a scream, a silence that says it all."])
def test_mentions_that_demand_nothing_do_not_block(text):
    assert requirements.blocking(camp("Clip it."), text) == []


# ---- rules about the source video and the caption ------------------------------------------------

@pytest.mark.parametrize("text, days", [
    ("Use only Pebblo videos uploaded in the last 30 days.", 30),
    ("that were uploaded within the last 30 days of when you post", 30),
    ("❌ Pebblo videos uploaded more than 14 days before your post", 14),
    ("videos older than 30 days won't be approved", 30),
    ("Post must stay live for 30 days minimum. Submit within the last 7 days.", None),
])
def test_the_source_age_limit_is_read(text, days):
    assert requirements.source_max_age_days(text) == days


@pytest.mark.parametrize("text, tags", [
    ("MUST INCLUDE: Every clip must include #Pebblo. YOUR CHOICE", ["#Pebblo"]),
    ("❌ Clips without #Pebblo ❌ Accounts", ["#Pebblo"]),
    ("Captions must include #One, #Two and #Three.", ["#One", "#Two", "#Three"]),
    ("Nice tags are #fun and #games. Rule #1: be kind.", []),
])
def test_demanded_hashtags_are_read(text, tags):
    assert requirements.rule_tags(text) == tags


def test_source_age_fails_closed_and_reads_each_video_once(tmp_path):
    from datetime import datetime, timezone

    from autoclip import db, sourceage
    from autoclip.config import Config

    conn = db.connect(Config(home=tmp_path))
    now, calls = datetime(2026, 12, 22, 12, tzinfo=timezone.utc), []

    def read(vid):
        calls.append(vid)
        return {"aaaaaaaaaaa": "20261215", "bbbbbbbbbbb": "20201201"}.get(vid)

    def v(name, days=30):
        return sourceage.verdict(conn, name, days, now, read=read)

    assert v("D:/x/youtube_aaaaaaaaaaa.mp4") == v("https://youtu.be/aaaaaaaaaaa") == "ok"
    assert v("youtube_bbbbbbbbbbb.mp4") == "old"
    assert v("youtube_ccccccccccc.mp4") == v("footage.mp4") == "unknown"
    assert v("youtube_bbbbbbbbbbb.mp4", None) == "ok"
    assert v("youtube_ccccccccccc.mp4") == "unknown"
    assert calls == ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]  # a failed read waits before the next try


def test_the_loop_adds_the_rule_pages_demands_to_the_campaign(monkeypatch):
    from autoclip import loop

    c = camp("Clip it.")
    monkeypatch.setattr(loop, "_extra_rules", lambda conn, campaign: "Every clip must include #Pebblo. Clips must be 15-60 seconds long.")
    got = loop.with_rules(None, c)
    assert got.required_tags == ["#Pebblo"] and (got.min_length_s, got.max_length_s) == (15.0, 60.0)
    assert c.required_tags == [] and c.min_length_s is None  # the stored campaign is not touched
    monkeypatch.setattr(loop, "_extra_rules", lambda conn, campaign: "Hook in 1-3 seconds. Clips of 8 to 10 seconds work best.")
    assert loop.with_rules(None, c).max_length_s is None


MCOC = ("Post from a gaming account: most of your recent posts should be about games. Add #mcoc or #marvelcontestofchampions "
        "to the caption. Vertical 9:16. At least 15 seconds on TikTok and Instagram, 30 seconds on YouTube Shorts.")


def test_a_gaming_account_rule_and_a_length_rule_for_shorts_only(monkeypatch):
    from autoclip import loop

    c = camp("Clip it.")
    general = Account(id="a", platform="youtube", handle="h", profile_dir="p", niche="general")
    assert compliance.check_campaign_for_account(c, general, rules_text=MCOC) == ["account_topic_required:gaming"]
    assert compliance.check_campaign_for_account(c, acct("h"), rules_text=MCOC) == []
    esports = Account(id="b", platform="instagram", handle="h", profile_dir="p", niche="gaming and esports")
    assert compliance.check_campaign_for_account(c, esports, rules_text=MCOC) == []
    monkeypatch.setattr(loop, "_extra_rules", lambda conn, campaign: MCOC)
    assert loop.with_rules(None, c, "youtube").min_length_s == 30.0
    assert loop.with_rules(None, c, "instagram").min_length_s == 15.0
    assert loop.with_rules(None, c).required_tags == ["#mcoc", "#marvelcontestofchampions"]


def test_a_public_footage_page_is_downloaded_once_per_file(tmp_path, monkeypatch):
    import httpx

    from autoclip import fetch

    files = [{"id": "a", "name": "One.mp4", "kind": "video", "size": 3, "url": "o/a/One.mp4", "dur": 36},
             {"id": "b", "name": "One.mp4", "kind": "video", "size": 3, "url": "o/b/One.mp4", "dur": 36},
             {"id": "c", "name": "Ex.mp4", "kind": "video", "size": 4, "url": "o/c/Ex.mp4", "dur": 36},
             {"id": "d", "name": "Sting.mp4", "kind": "video", "size": 5, "url": "o/d/Sting.mp4", "dur": 3},
             {"id": "e", "name": "../x.exe", "kind": "video", "size": 6, "url": "o/e/x.exe", "dur": 30}]

    def handler(req):
        if req.url.path == "/camp/mcoc-campaign.json":
            return httpx.Response(200, json={"files": files, "refs": [{"file": "c"}]})
        return httpx.Response(200, content=b"abc")

    monkeypatch.setattr(fetch, "HTTP_CLIENT_FACTORY", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    url = "https://footage.bloxclips.com/mcoc-campaign"
    assert fetch.classify(url) == "bloxclips"
    got = fetch.default_downloader(url, tmp_path)
    assert [p.name for p in got] == ["bloxclips_a_One.mp4"] and got[0].read_bytes() == b"abc"


@pytest.mark.parametrize("text, names", [
    ("Tag @CoachRAC in every post. Make it clear.", ["@CoachRAC"]),
    ("Captions must tag @a.b and be short.", ["@a.b"]),
    ("Don't tag @marvelchampions. It makes the post look less organic.", []),
    ("Subscribe to @Pebblo on YouTube.", []),
])
def test_demanded_mentions_are_read(text, names):
    assert requirements.rule_mentions(text) == names


def test_a_demanded_logo_file_blocks_the_campaign():
    logo_rule = '-Clips must include include the "streamlogo" png'
    assert requirements.blocking(camp("Clip it."), logo_rule) == ["required_logo"]
    assert requirements.blocking(camp("Clip it."), logo_rule, has_logo=False) == ["required_logo"]
    assert requirements.blocking(camp("Clip it."), logo_rule, has_logo=True) == []

    overlay_rule = "Every clip must include a banner overlay."
    assert requirements.blocking(camp("Clip it."), overlay_rule) == ["required_overlay"]
    assert requirements.blocking(camp("Clip it."), overlay_rule, has_logo=True) == ["required_overlay"]
