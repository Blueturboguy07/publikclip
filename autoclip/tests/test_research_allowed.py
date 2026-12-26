"""Allowed sources (RESEARCH.md 6.2): which videos a campaign permits clips from. AC-7, AC-10, E1, E2, E3, E5.

The channel A of the fixtures is The Tour Podcast (the creator of the campaign), channel B is Reaction Hub, a larger
account whose videos are faster. A campaign that allows only A must never allow B.
"""
from __future__ import annotations

import pytest

from conftest import make_campaign
from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (HUB_URL, TOUR_URL, FakeExtractor, add_tour_world, attr, load_fixture, video_meta, watch_url)


@pytest.fixture
def world(renv_factory):
    env = renv_factory()
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    hub = load_fixture("channel_reaction_hub")
    return env, fx, doc, hub


def tour_video(doc, key="a1"):
    return video_meta(doc["details"][doc["ids"][key]])


def hub_video(hub, n=0):
    vid = hub["videos_tab"][n]["id"]
    return video_meta(hub["details"][vid])


def resolve(env, fx, camp):
    from autoclip.research.allowed import resolve_allowed

    return resolve_allowed(camp, env.cfg, fx)


def campaign(urls=(), brief="", **kw):
    return make_campaign(id="cr-1", title="Clip the Tour Podcast", source_footage_urls=list(urls), brief_text=brief, **kw)


# ---------------------------------------------------------------------------------------------------------------
# AC-7: the channel is the boundary
# ---------------------------------------------------------------------------------------------------------------
def test_channel_entry_allows_its_videos_and_not_another_channels(world):
    env, fx, doc, hub = world
    allowed = resolve(env, fx, campaign([TOUR_URL]))
    assert allowed.contains(tour_video(doc, "a1"))
    assert allowed.contains(tour_video(doc, "a3"))
    for n in range(5):
        assert not allowed.contains(hub_video(hub, n)), "channel B is faster but was never allowed"


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/@TheTourPodcast",
    "https://www.youtube.com/@THETOURPODCAST",
    "https://www.youtube.com/@thetourpodcast/videos",
    "https://youtube.com/@TheTourPodcast/streams",
])
def test_handle_urls_are_matched_case_insensitively(world, url):
    env, fx, doc, _hub = world
    assert resolve(env, fx, campaign([url])).contains(tour_video(doc, "a1"))


def test_channel_id_c_and_user_urls_are_channel_entries(world):
    env, fx, doc, hub = world
    chan = doc["channel"]
    fx.channels["c/thetourpodcast"] = fx.channels["@thetourpodcast"]
    fx.channels["user/thetourpodcast"] = fx.channels["@thetourpodcast"]
    for url in (f"https://www.youtube.com/channel/{chan['id']}", "https://www.youtube.com/c/TheTourPodcast",
                "https://www.youtube.com/user/TheTourPodcast"):
        allowed = resolve(env, fx, campaign([url]))
        assert allowed.contains(tour_video(doc, "a1")), url
        assert not allowed.contains(hub_video(hub)), url


def test_video_entry_allows_only_that_video_not_its_channel(world):
    env, fx, doc, _hub = world
    a1 = doc["ids"]["a1"]
    for url in (watch_url(a1), f"https://youtu.be/{a1}?t=30", f"https://www.youtube.com/shorts/{a1}"):
        allowed = resolve(env, fx, campaign([url]))
        assert allowed.contains(tour_video(doc, "a1")), url
        assert not allowed.contains(tour_video(doc, "a3")), f"{url}: a video entry does not allow the rest of its channel"
        assert not allowed.contains(tour_video(doc, "vod"))


def test_playlist_entry_allows_only_the_videos_in_the_playlist(world):
    env, fx, doc, _hub = world
    ids = doc["ids"]
    fx.add_playlist("PLx9tNq2LrV4kPw8", [ids["a1"], ids["a3"]])
    allowed = resolve(env, fx, campaign(["https://www.youtube.com/playlist?list=PLx9tNq2LrV4kPw8"]))
    assert allowed.contains(tour_video(doc, "a1"))
    assert allowed.contains(tour_video(doc, "a3"))
    assert not allowed.contains(tour_video(doc, "vod")), "same channel, not in the playlist"


def test_a_video_that_only_looks_like_the_channel_by_name_is_not_allowed(world):
    """No fuzzy matching: a video whose channel display name equals the allowed channel's name but whose channel id differs."""
    env, fx, doc, hub = world
    imposter = hub_video(hub, 0)
    imposter.channel = doc["channel"]["name"]
    imposter.title = "The Tour Podcast"
    assert not resolve(env, fx, campaign([TOUR_URL])).contains(imposter)


def test_entries_that_fail_to_resolve_contribute_nothing(world):
    env, fx, doc, _hub = world
    fx.channels["@thetourpodcast"].state = "gone"
    allowed = resolve(env, fx, campaign([TOUR_URL]))
    assert not allowed.contains(tour_video(doc, "a1")), "a deleted channel cannot be matched by a stale id"


def test_private_video_entry_contributes_nothing(world):
    env, fx, doc, _hub = world
    fx.private_ids.add(doc["ids"]["a1"])
    assert not resolve(env, fx, campaign([watch_url(doc["ids"]["a1"])])).contains(tour_video(doc, "a1"))


def test_mixed_entries_allow_the_union(world):
    env, fx, doc, hub = world
    allowed = resolve(env, fx, campaign([TOUR_URL, watch_url(hub["videos_tab"][0]["id"])]))
    assert allowed.contains(tour_video(doc, "a3"))
    assert allowed.contains(hub_video(hub, 0))
    assert not allowed.contains(hub_video(hub, 1)), "the hub video entry allows that video only"


# ---------------------------------------------------------------------------------------------------------------
# origins: override, footage_urls, brief, none (6.2) and authority (AC-10, E3)
# ---------------------------------------------------------------------------------------------------------------
def test_footage_urls_are_authoritative(world):
    env, fx, doc, _hub = world
    allowed = resolve(env, fx, campaign([TOUR_URL]))
    assert allowed.origin == "footage_urls"
    assert allowed.authoritative is True


def test_override_beats_footage_urls_and_is_authoritative(renv_factory):
    env = renv_factory(research={"allowed_sources": {"cr-1": [TOUR_URL]}})
    fx = FakeExtractor(env.vt)
    doc = add_tour_world(fx)
    hub = load_fixture("channel_reaction_hub")
    from autoclip.research.allowed import resolve_allowed

    allowed = resolve_allowed(campaign([HUB_URL]), env.cfg, fx)
    assert allowed.origin == "override" and allowed.authoritative is True
    assert allowed.contains(tour_video(doc, "a1"))
    assert not allowed.contains(hub_video(hub)), "footage_urls are ignored while an override exists"


def test_override_for_another_campaign_does_not_apply(renv_factory):
    env = renv_factory(research={"allowed_sources": {"cr-other": [TOUR_URL]}})
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    from autoclip.research.allowed import resolve_allowed

    allowed = resolve_allowed(campaign([HUB_URL]), env.cfg, fx)
    assert allowed.origin == "footage_urls"


def test_empty_override_falls_through_to_footage_urls(renv_factory):
    env = renv_factory(research={"allowed_sources": {"cr-1": []}})
    fx = FakeExtractor(env.vt)
    add_tour_world(fx)
    from autoclip.research.allowed import resolve_allowed

    assert resolve_allowed(campaign([TOUR_URL]), env.cfg, fx).origin == "footage_urls"


def test_brief_urls_are_not_authoritative(world):
    env, fx, doc, hub = world
    brief = (f"Use the full episodes from {TOUR_URL} (not the shorts). Questions? Read https://example.com/faq first. "
             "Credit the host in every caption.")
    allowed = resolve(env, fx, campaign([], brief=brief))
    assert allowed.origin == "brief"
    assert allowed.authoritative is False
    assert allowed.contains(tour_video(doc, "a1")), "the brief names the channel, so its videos are allowed (with requires_join)"
    assert not allowed.contains(hub_video(hub))


def test_footage_urls_win_over_the_brief(world):
    env, fx, doc, hub = world
    allowed = resolve(env, fx, campaign([TOUR_URL], brief=f"Clips from {HUB_URL} please"))
    assert allowed.origin == "footage_urls"
    assert allowed.contains(tour_video(doc, "a1"))
    assert not allowed.contains(hub_video(hub))


def test_no_urls_means_origin_none_and_nothing_is_guessed_from_words(world):
    """E1: never derive a channel from a campaign title or brief wording. No request is made."""
    env, fx, doc, hub = world
    camp = campaign([], brief="Clip the best moments of The Tour Podcast on YouTube, any episode, any channel named The Tour Podcast.")
    allowed = resolve(env, fx, camp)
    assert allowed.origin == "none"
    assert fx.total == 0
    assert not allowed.contains(tour_video(doc, "a1"))
    assert not allowed.contains(hub_video(hub))


@pytest.mark.parametrize("urls", [
    ["https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view?usp=sharing"],
    ["https://www.dropbox.com/s/abc123def456/episode-212.mp4?dl=0"],
    ["https://cdn.example.com/media/episode-212.mp4"],
    ["/Users/alex/footage/episode-212.mp4"],
    ["https://drive.google.com/drive/folders/1Zx", "/Users/alex/footage/ep1.mp4"],
])
def test_opaque_entries_never_allow_anything(world, urls):
    """E2: Drive, Dropbox, direct media files and local paths cannot be ranked."""
    env, fx, doc, hub = world
    allowed = resolve(env, fx, campaign(urls))
    assert not allowed.contains(tour_video(doc, "a1"))
    assert not allowed.contains(hub_video(hub))
    assert fx.total == 0, "an opaque entry needs no request"


def test_contains_makes_no_request(world):
    env, fx, doc, _hub = world
    allowed = resolve(env, fx, campaign([TOUR_URL]))
    before = fx.total
    for _ in range(3):
        allowed.contains(tour_video(doc, "a1"))
    assert fx.total == before
