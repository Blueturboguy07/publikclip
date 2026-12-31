"""Captions and hashtags for music video clips (spec: musiccap-spec.md).

Written from the spec and the public contract only:
  * autoclip.clip.caption_for_entry(entry, clip_score, campaign, platform, niche="") -> {"caption","hashtags","title"}
  * autoclip.clip._topical_from(entry, clip_score, campaign) -> (hook, tags)
  * autoclip.clip.build_caption(campaign, hook, tags, platform, niche="") -> {"caption","hashtags","title"}
  * autoclip.loop.build_caption(clip, camp, platform, niche="") -> (caption, hashtags, title)
  * autoclip.clip.write_evidence(clip_path, rec, source, entry) -> Path

The live case: the first Instagram reel of "Nova Wolf Music Clipping" went out captioned with the
internal placeholder "Music moment: the most intense stretch of the song." and podcast hashtags.
"""
from __future__ import annotations

import json
import re

import pytest

from conftest import make_campaign

PLACEHOLDER = "Music moment: the most intense stretch of the song."
PLACEHOLDER_TITLE = "Music moment: the most intense stretch of the song"
STORED_TAGS = ["#music", "#podcast", "#podcastclips", "#livemusic", "#newmusic"]

NOVA_TITLE = "Nova Wolf Music Clipping | Music Video | $2.5 CPM"
NOVA_BRIEF = "Make clips of Nova Wolf's Set Me Free music video and get paid $2.5 per 1k views."
NOVA_LABEL = "Nova Wolf · Set Me Free"
NOVA_OVERLAY = "THE PART OF SET ME FREE EVERYONE REPLAYS"
NOVA_LINE = "The part of Set Me Free everyone replays. Nova Wolf · Set Me Free"

NORMAL_SUMMARY = "He explains why most startups fail in year one"


# ------------------------------------------------------------------ helpers
def nova(**over):
    base = dict(
        title=NOVA_TITLE, brief_text=NOVA_BRIEF, kind="music",
        platforms=["instagram", "tiktok"],
        cpm_by_platform={"instagram": 2.5, "tiktok": 2.5},
        required_tags=[], required_mentions=[],
    )
    base.update(over)
    return make_campaign(**base)


def music_entry(label=None, overlay=None):
    layers = []
    if label is not None:
        layers.append({"role": "track_card", "text": label})
    return {
        "layers": layers,
        "hook_overlay": ({"text": overlay, "archetype": "curiosity_gap"} if overlay is not None else None),
    }


def music_score(**over):
    d = {"summary": PLACEHOLDER, "mode": "music"}
    d.update(over)
    return d


def clip_stage(entry, clip_score, campaign, platform="instagram", niche="music"):
    """The single clip-time path: caption_for_entry (the clip stage uses it)."""
    import autoclip.clip as clipmod

    return clipmod.caption_for_entry(entry, clip_score, campaign, platform, niche)


def first_line(caption: str) -> str:
    label, _, hook = caption.split("\n", 1)[0].partition(" ")
    assert label.lower() == "#ad"
    return hook.strip()


def names(hashtags) -> list[str]:
    return [h.lstrip("#").lower() for h in hashtags]


def podcasty(hashtags) -> list[str]:
    return [n for n in names(hashtags) if "podcast" in n or "interview" in n]


def inline_tags(caption: str) -> list[str]:
    return [t.lower() for t in re.findall(r"#(\w+)", caption)]


def topical(out_hashtags, campaign) -> list[str]:
    required = {t.lstrip("#").lower() for t in campaign.required_tags}
    return [n for n in names(out_hashtags) if n not in required | {"ad", "advertisement", "sponsored"}]


def assert_never_placeholder(*texts):
    for t in texts:
        assert "music moment" not in t.lower(), t


def stored_clip(tmp_path, caption_text=PLACEHOLDER, title=PLACEHOLDER_TITLE, hashtags=None, name="clip1"):
    from autoclip.types import ClipRecord

    path = tmp_path / f"{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 256)
    return ClipRecord(
        id=name, campaign_id="cr-1", source_sha256="s" * 8, path=str(path),
        caption_text=caption_text, title=title,
        hashtags=list(STORED_TAGS if hashtags is None else hashtags),
    )


def put_evidence(clip, payload):
    from pathlib import Path

    p = Path(clip.path).with_suffix(".evidence.json")
    if isinstance(payload, (bytes, bytearray)):
        p.write_bytes(bytes(payload))
    elif isinstance(payload, str):
        p.write_text(payload)
    else:
        p.write_text(json.dumps(payload))
    return p


def post_time(clip, campaign, platform="instagram", niche="music"):
    import autoclip.loop as loop

    caption, hashtags, title = loop.build_caption(clip, campaign, platform, niche)
    return caption, hashtags, title


# ------------------------------------------------------------------ the live case
@pytest.mark.parametrize("platform", ["instagram", "tiktok"])
def test_the_live_nova_wolf_clip_gets_the_overlay_and_track_caption(platform):
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, platform)
    assert first_line(out["caption"]) == NOVA_LINE
    assert_never_placeholder(out["caption"], out["title"])


@pytest.mark.parametrize("platform", ["instagram", "tiktok"])
def test_the_live_nova_wolf_clip_carries_no_podcast_tags(platform):
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, platform)
    assert not podcasty(out["hashtags"]), out["hashtags"]
    assert not podcasty(inline_tags(out["caption"]))


def test_the_live_nova_wolf_clip_leads_with_the_artist_and_song_tags():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, "instagram")
    assert names(out["hashtags"])[:2] == ["novawolf", "setmefree"], out["hashtags"]
    assert "#novawolf" in out["caption"] and "#setmefree" in out["caption"]


def test_the_live_nova_wolf_clip_keeps_instagram_to_five_hashtags_with_three_topical():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, "instagram")
    assert len(out["hashtags"]) <= 5, out["hashtags"]
    assert len(topical(out["hashtags"], c)) >= 3, out["hashtags"]
    assert len(set(names(out["hashtags"]))) == len(out["hashtags"])


def test_the_live_nova_wolf_clip_has_the_music_defaults_after_the_artist_and_song_tags():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, "instagram")
    assert names(out["hashtags"])[:2] == ["novawolf", "setmefree"], out["hashtags"]
    rest = names(out["hashtags"])[2:]
    assert rest, out["hashtags"]
    assert "music" in rest or "newmusic" in rest or "musicclips" in rest or "livemusic" in rest


def test_the_live_caption_has_the_line_first_and_the_hashtags_after_it():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, "instagram")
    cap = out["caption"]
    assert cap.startswith(f"#ad {NOVA_LINE}")
    assert cap.index("#novawolf") > len(f"#ad {NOVA_LINE}") - 1


# ------------------------------------------------------------------ rule 2: caption line
def test_with_only_a_track_label_the_caption_line_is_the_label():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, None), music_score(), c)
    assert first_line(out["caption"]) == NOVA_LABEL
    assert_never_placeholder(out["caption"], out["title"])


def test_with_only_an_overlay_line_the_caption_line_is_that_line_in_sentence_case():
    c = nova()
    out = clip_stage(music_entry(None, NOVA_OVERLAY), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "The part of set me free everyone replays"
    assert_never_placeholder(out["caption"], out["title"])


def test_with_neither_label_nor_overlay_the_caption_line_is_the_cleaned_campaign_title():
    c = nova()
    out = clip_stage(music_entry(None, None), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "Nova Wolf Music"
    assert_never_placeholder(out["caption"], out["title"])


@pytest.mark.parametrize("title, expected", [
    ("Luna Rey Clips | $3 CPM", "Luna Rey"),
    ("Nova Wolf Music Clipping", "Nova Wolf Music"),
    ("Kid Orchid Video Campaign | Reels | $4 CPM", "Kid Orchid Video"),
])
def test_the_title_cleaning_takes_the_part_before_the_first_bar_and_drops_trailing_filler_words(title, expected):
    c = nova(title=title)
    out = clip_stage(music_entry(None, None), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == expected


@pytest.mark.parametrize("title", ["", "Clipping | $2 CPM", "Clips", "Campaign | Music Video | $2 CPM"])
def test_when_the_cleaned_title_is_empty_the_caption_line_is_new_music(title):
    c = nova(title=title)
    out = clip_stage(music_entry(None, None), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "New music"
    assert_never_placeholder(out["caption"], out["title"])


def test_a_clip_with_no_track_and_no_overlay_gets_no_artist_or_song_tags_and_no_podcast_tags():
    c = nova()
    out = clip_stage(music_entry(None, None), music_score(), c)
    assert not podcasty(out["hashtags"])
    assert "novawolf" not in names(out["hashtags"]) and "setmefree" not in names(out["hashtags"])
    assert len(topical(out["hashtags"], c)) >= 3
    assert len(out["hashtags"]) <= 5


def test_an_overlay_only_clip_gets_no_artist_or_song_tags():
    c = nova()
    out = clip_stage(music_entry(None, NOVA_OVERLAY), music_score(), c)
    assert not podcasty(out["hashtags"])
    assert "novawolf" not in names(out["hashtags"])
    assert len(topical(out["hashtags"], c)) >= 3


# ------------------------------------------------------------------ sentence casing
def test_sentence_casing_keeps_the_song_name_from_the_label_and_lowercases_the_rest():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, "THE PART OF SET ME FREE EVERYONE REPLAYS"), music_score(), c)
    line = first_line(out["caption"])
    assert line.startswith("The part of Set Me Free everyone replays")
    assert "SET ME FREE" not in line and "set me free everyone" not in line


def test_sentence_casing_keeps_the_artist_name_from_the_label_mid_sentence():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, "EVERYONE WAITS FOR NOVA WOLF TO HIT THAT NOTE"), music_score(), c)
    line = first_line(out["caption"])
    assert line == "Everyone waits for Nova Wolf to hit that note. Nova Wolf · Set Me Free"


def test_sentence_casing_lowercases_everything_that_is_not_a_name_from_the_label():
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, "NOBODY EXPECTED THIS DROP"), music_score(), c)
    assert first_line(out["caption"]) == "Nobody expected this drop. Nova Wolf · Set Me Free"


def test_an_overlay_without_a_label_is_plain_sentence_case():
    c = nova()
    out = clip_stage(music_entry(None, "NOBODY EXPECTED THIS DROP"), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "Nobody expected this drop"


def test_an_overlay_that_is_already_mixed_case_still_comes_out_in_sentence_case():
    c = nova()
    out = clip_stage(music_entry(None, "This Chorus Hits Different"), music_score(), c)
    assert first_line(out["caption"]).rstrip(".") == "This chorus hits different"


# ------------------------------------------------------------------ artist and song tags
def test_slashes_and_dots_in_names_reduce_to_plain_letters_for_the_tags():
    c = nova(title="AC/DC Clipping | $2 CPM", brief_text="Clip the AC/DC T.N.T. video.")
    out = clip_stage(music_entry("AC/DC · T.N.T.", "THE RIFF THAT STARTS EVERY PARTY"), music_score(), c)
    assert names(out["hashtags"])[:2] == ["acdc", "tnt"], out["hashtags"]
    assert first_line(out["caption"]) == "The riff that starts every party. AC/DC · T.N.T."


def test_hyphens_and_digits_in_names_reduce_to_letters_and_digits_for_the_tags():
    c = nova(title="blink-182 Clipping | $2 CPM", brief_text="Clip the blink-182 video.")
    out = clip_stage(music_entry("blink-182 · All the Small Things", "EVERYONE KNOWS THE WORDS"),
                     music_score(), c)
    assert names(out["hashtags"])[:2] == ["blink182", "allthesmallthings"], out["hashtags"]
    assert first_line(out["caption"]) == "Everyone knows the words. blink-182 · All the Small Things"


def test_every_generated_tag_is_lowercase_letters_and_digits_only():
    c = nova(title="AC/DC Clipping | $2 CPM", brief_text="Clip the AC/DC T.N.T. video.")
    out = clip_stage(music_entry("AC/DC · T.N.T.", None), music_score(), c)
    for h in out["hashtags"][:2]:
        assert re.fullmatch(r"#[a-z0-9]+", h), h


def test_an_artist_name_under_three_characters_gives_no_artist_tag_but_the_song_tag_stays_first():
    c = nova(title="U2 Clipping | $2 CPM", brief_text="Clip the U2 video.")
    out = clip_stage(music_entry("U2 · Where the Streets Have No Name", "THE INTRO EVERYONE KNOWS"),
                     music_score(), c)
    got = names(out["hashtags"])
    assert "u2" not in got
    assert got[0] == "wherethestreetshavenoname", out["hashtags"]
    assert first_line(out["caption"]) == "The intro everyone knows. U2 · Where the Streets Have No Name"


def test_a_song_name_under_three_characters_gives_no_song_tag_but_the_artist_tag_stays_first():
    c = nova(title="Nova Wolf Clipping | $2 CPM")
    out = clip_stage(music_entry("Nova Wolf · Up", None), music_score(), c)
    got = names(out["hashtags"])
    assert "up" not in got
    assert got[0] == "novawolf", out["hashtags"]


def test_when_both_names_are_under_three_characters_neither_gets_a_tag_and_topical_tags_are_still_filled():
    c = nova(title="U2 Clipping | $2 CPM")
    out = clip_stage(music_entry("U2 · Up", None), music_score(), c)
    got = names(out["hashtags"])
    assert "u2" not in got and "up" not in got
    assert len(topical(out["hashtags"], c)) >= 3
    assert not podcasty(out["hashtags"])


def test_a_name_made_only_of_symbols_gives_no_tag_and_never_an_empty_hashtag():
    c = nova()
    out = clip_stage(music_entry("!!! · Set Me Free", None), music_score(), c)
    assert all(re.fullmatch(r"#[a-z0-9]{3,}", h) for h in out["hashtags"] if h != "#ad"), out["hashtags"]
    assert names(out["hashtags"])[0] == "setmefree"


# ------------------------------------------------------------------ podcast campaigns and non-music clips
@pytest.mark.parametrize("title, brief", [
    ("It's Personal Podcast Clipping Campaign", "Clip the best moments of the show."),
    ("Nova Wolf Clipping | $2 CPM", "Clip moments from the Nova Wolf podcast episodes."),
])
def test_a_podcast_campaign_in_the_music_lane_may_still_use_podcast_tags(title, brief):
    c = nova(title=title, brief_text=brief, kind="clipping")
    out = clip_stage(music_entry(None, None), music_score(), c)
    assert podcasty(out["hashtags"]), out["hashtags"]
    assert_never_placeholder(out["caption"], out["title"])


def test_a_podcast_campaign_with_a_music_mode_clip_follows_rule_two_for_the_line_but_has_no_artist_or_song_tags():
    c = nova(title="It's Personal Podcast Clipping Campaign", brief_text="Clip the show.", kind="clipping")
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    assert first_line(out["caption"]) == NOVA_LINE
    assert podcasty(out["hashtags"]), out["hashtags"]
    assert "novawolf" not in names(out["hashtags"]) and "setmefree" not in names(out["hashtags"])
    assert_never_placeholder(out["caption"], out["title"])


def test_a_non_music_podcast_clip_uses_spoken_podcast_hashtags_never_music_tags():
    c = make_campaign(title="Clip the Daily Podcast", platforms=["instagram", "youtube"],
                      required_tags=[], required_mentions=[])
    entry = {"layers": [], "hook_overlay": None}
    out = clip_stage(entry, {"summary": NORMAL_SUMMARY}, c, "instagram", "music")
    assert out["caption"] == (
        "#ad He explains why most startups fail in year one\n\n#podcast #podcastclips #interview #founder")
    assert out["hashtags"] == ["#podcast", "#podcastclips", "#interview", "#founder", "#ad"]
    assert out["title"] == "He explains why most startups fail in year one"


def test_a_non_music_clip_on_a_music_campaign_still_leads_with_its_own_summary_line():
    c = nova()
    out = clip_stage({"layers": [], "hook_overlay": None}, {"summary": NORMAL_SUMMARY}, c)
    assert first_line(out["caption"]) == NORMAL_SUMMARY


def test_a_clip_without_the_music_mode_gets_no_artist_or_song_tags_even_if_its_entry_has_a_track_card():
    c = nova()
    entry = music_entry(NOVA_LABEL, None)
    out = clip_stage(entry, {"summary": NORMAL_SUMMARY}, c)
    assert "novawolf" not in names(out["hashtags"]) and "setmefree" not in names(out["hashtags"])
    assert first_line(out["caption"]) == NORMAL_SUMMARY


def test_a_non_music_clip_separates_podcast_tags_from_music_campaign_tags():
    plain = make_campaign(title="Clip the Daily Podcast", platforms=["instagram"], required_tags=[],
                          required_mentions=[])
    musical = nova(platforms=["instagram"], cpm_by_platform={"instagram": 2.5})
    entry = {"layers": [], "hook_overlay": None}
    a = clip_stage(entry, {"summary": NORMAL_SUMMARY, "mode": "podcast"}, plain)
    b = clip_stage(entry, {"summary": NORMAL_SUMMARY, "mode": "podcast"}, musical)
    assert a["hashtags"] == ["#podcast", "#podcastclips", "#interview", "#founder", "#ad"]
    assert {"#music", "#livemusic", "#newmusic"} & set(a["hashtags"]) == set()
    assert "#music" in b["hashtags"]
    assert first_line(a["caption"]) == first_line(b["caption"]) == NORMAL_SUMMARY


# ------------------------------------------------------------------ required tags and mentions
def disclosures(hashtags) -> list:
    """EC4: of the ways to say "this is an ad" the caption holds exactly one, #ad when the campaign lists it."""
    return [t for t in names(hashtags) if t in ("ad", "advertisement", "sponsored")]


def test_required_tags_and_mentions_on_a_music_campaign_are_all_kept():
    c = nova(required_tags=["#ad", "#sponsored", "#novawolfmusic", "#clipper"], required_mentions=["@novawolf"])
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    assert {"novawolfmusic", "clipper"} <= set(names(out["hashtags"]))
    assert disclosures(out["hashtags"]) == ["ad"]
    assert "@novawolf" in out["caption"]
    assert first_line(out["caption"]) == NOVA_LINE


def test_the_music_clip_keeps_two_topical_tags_at_the_instagram_cap():
    c = nova(required_tags=["#ad", "#sponsored", "#novawolfmusic", "#clipper"], required_mentions=["@novawolf"])
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    top = topical(out["hashtags"], c)
    assert len(top) == 2, out["hashtags"]
    assert not podcasty(out["hashtags"])
    assert top[:2] == ["novawolf", "setmefree"], out["hashtags"]


def test_a_required_tag_that_equals_the_artist_tag_appears_once():
    c = nova(required_tags=["#NovaWolf"], required_mentions=[])
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    got = names(out["hashtags"])
    assert got.count("novawolf") == 1
    assert "setmefree" in got
    assert len(got) == len(set(got))
    assert len(topical(out["hashtags"], c)) >= 3


def test_required_tags_are_kept_on_a_music_clip_with_no_track_info():
    c = nova(required_tags=["#ad", "#sponsored"], required_mentions=["@novawolf"])
    out = clip_stage(music_entry(None, None), music_score(), c)
    assert disclosures(out["hashtags"]) == ["ad"]
    assert "@novawolf" in out["caption"]
    assert not podcasty(out["hashtags"])


@pytest.mark.parametrize("banned", ["fyp", "reels", "explore"])
def test_banned_tags_never_show_up_on_a_music_clip(banned):
    c = nova()
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    assert banned not in set(names(out["hashtags"]))
    assert not re.search(rf"#{banned}\b", out["caption"], re.I)


# ------------------------------------------------------------------ YouTube
YT = dict(platforms=["youtube"], cpm_by_platform={"youtube": 2.5})


def test_the_youtube_title_follows_the_caption_line_and_has_no_hashtags_or_placeholder():
    c = nova(**YT)
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, "youtube")
    assert out["title"].rstrip(".") == NOVA_LINE.rstrip(".")
    assert "#" not in out["title"]
    assert len(out["title"]) <= 70
    assert_never_placeholder(out["caption"], out["title"])


def test_a_long_overlay_makes_a_youtube_title_of_at_most_70_characters_that_starts_like_the_line():
    c = nova(**YT)
    overlay = "THE PART OF SET ME FREE WHERE THE WHOLE CROWD SCREAMS EVERY SINGLE WORD BACK AT THE STAGE"
    out = clip_stage(music_entry(NOVA_LABEL, overlay), music_score(), c, "youtube")
    assert out["title"]
    assert len(out["title"]) <= 70
    assert out["title"].startswith("The part of Set Me Free where the whole crowd")
    assert "#" not in out["title"]


@pytest.mark.parametrize("label, overlay, expected", [
    (NOVA_LABEL, None, NOVA_LABEL),
    (None, NOVA_OVERLAY, "The part of set me free everyone replays"),
    (None, None, "Nova Wolf Music"),
])
def test_the_youtube_title_uses_the_same_fallbacks_as_the_caption_line(label, overlay, expected):
    c = nova(**YT)
    out = clip_stage(music_entry(label, overlay), music_score(), c, "youtube")
    assert out["title"].rstrip(".") == expected
    assert "#" not in out["title"]


def test_the_youtube_title_is_new_music_when_nothing_is_known_and_the_title_is_empty():
    c = nova(title="Clips | $2 CPM", **YT)
    out = clip_stage(music_entry(None, None), music_score(), c, "youtube")
    assert out["title"].rstrip(".") == "New music"


def test_a_youtube_music_clip_has_no_podcast_tags_and_keeps_three_to_five_topical_tags():
    c = nova(required_tags=["#ad"], **YT)
    out = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c, "youtube")
    assert not podcasty(out["hashtags"])
    assert 3 <= len(topical(out["hashtags"], c)) <= 5
    assert "ad" in names(out["hashtags"])


# ------------------------------------------------------------------ rule 4: clips already stored
FULL_STORED = PLACEHOLDER + "\n\n" + " ".join(STORED_TAGS)


@pytest.mark.parametrize("stored_text", [PLACEHOLDER, FULL_STORED, PLACEHOLDER.upper()])
def test_a_stored_placeholder_clip_with_a_full_evidence_file_gets_the_overlay_and_track_caption(tmp_path, stored_text):
    c = nova()
    clip = stored_clip(tmp_path, caption_text=stored_text)
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY, "clip_id": "clip1"})
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption) == NOVA_LINE
    assert names(hashtags)[:2] == ["novawolf", "setmefree"], hashtags
    assert not podcasty(hashtags)
    assert not podcasty(inline_tags(caption))
    assert len(hashtags) <= 5
    assert len(topical(hashtags, c)) >= 3
    assert_never_placeholder(caption, title)
    assert title.rstrip(".") == NOVA_LINE
    assert "#" not in title


def test_a_stored_placeholder_title_in_other_casing_is_also_replaced(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path, caption_text=PLACEHOLDER, title="MUSIC MOMENT: THE MOST INTENSE STRETCH OF THE SONG")
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY})
    caption, hashtags, title = post_time(clip, c)
    assert_never_placeholder(caption, title)
    assert first_line(caption) == NOVA_LINE


def test_a_stored_clip_whose_evidence_has_only_a_layers_list_uses_the_track_card_text(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"layers": [
        {"role": "context_card", "text": "Unrelated card"},
        {"role": "track_card", "text": NOVA_LABEL},
    ]})
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption) == NOVA_LABEL
    assert names(hashtags)[:2] == ["novawolf", "setmefree"]
    assert not podcasty(hashtags)
    assert title.rstrip(".") == NOVA_LABEL
    assert_never_placeholder(caption, title)


def test_a_stored_clip_with_a_layers_list_and_no_track_card_falls_back_to_the_campaign_title(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"layers": [{"role": "context_card", "text": "Unrelated card"}]})
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption).rstrip(".") == "Nova Wolf Music"
    assert not podcasty(hashtags)
    assert_never_placeholder(caption, title)


def test_a_stored_clip_with_only_the_overlay_text_in_evidence_gets_the_overlay_line(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": "", "hook_overlay_text": NOVA_OVERLAY})
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption).rstrip(".") == "The part of set me free everyone replays"
    assert not podcasty(hashtags)
    assert "novawolf" not in names(hashtags)
    assert_never_placeholder(caption, title)


def test_a_stored_clip_with_the_label_in_track_label_prefers_it_over_the_layers_list(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": "",
                        "layers": [{"role": "track_card", "text": "Other Artist · Other Song"}]})
    caption, hashtags, _title = post_time(clip, c)
    assert first_line(caption) == NOVA_LABEL
    assert names(hashtags)[:2] == ["novawolf", "setmefree"]


def test_a_stored_clip_with_no_evidence_file_gets_the_cleaned_campaign_title_and_no_podcast_tags(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption).rstrip(".") == "Nova Wolf Music"
    assert title.rstrip(".") == "Nova Wolf Music"
    assert not podcasty(hashtags)
    assert "setmefree" not in names(hashtags)
    assert 3 <= len(hashtags) <= 5
    assert_never_placeholder(caption, title)


def test_a_stored_clip_with_no_evidence_file_and_an_empty_title_gets_new_music(tmp_path):
    c = nova(title="Clipping | $2 CPM")
    clip = stored_clip(tmp_path)
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption).rstrip(".") == "New music"
    assert title.rstrip(".") == "New music"
    assert not podcasty(hashtags)


@pytest.mark.parametrize("junk", [
    "{not json at all",
    "",
    "[]",
    "null",
    '"just a string"',
    '{"track_label": 5, "hook_overlay_text": ["x"], "layers": "nope"}',
    '{"layers": [null, 3, {"role": "track_card"}, {"text": "no role"}]}',
    b"\xff\xfe\x00\x01 binary garbage \x80",
])
def test_a_stored_clip_with_a_corrupt_evidence_file_never_raises_and_falls_back_to_the_title(tmp_path, junk):
    c = nova()
    clip = stored_clip(tmp_path)
    put_evidence(clip, junk)
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption).rstrip(".") == "Nova Wolf Music"
    assert title.rstrip(".") == "Nova Wolf Music"
    assert not podcasty(hashtags)
    assert_never_placeholder(caption, title)


def test_a_stored_clip_whose_evidence_path_is_a_directory_never_raises(tmp_path):
    from pathlib import Path

    c = nova()
    clip = stored_clip(tmp_path)
    Path(clip.path).with_suffix(".evidence.json").mkdir()
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption).rstrip(".") == "Nova Wolf Music"
    assert not podcasty(hashtags)
    assert_never_placeholder(caption, title)


@pytest.mark.parametrize("platform", ["instagram", "tiktok", "youtube"])
def test_a_stored_placeholder_clip_is_clean_on_every_platform(tmp_path, platform):
    c = nova(platforms=["instagram", "tiktok", "youtube"],
             cpm_by_platform={"instagram": 2.5, "tiktok": 2.5, "youtube": 2.5})
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY})
    caption, hashtags, title = post_time(clip, c, platform)
    assert first_line(caption) == NOVA_LINE
    assert not podcasty(hashtags)
    assert_never_placeholder(caption, title)
    assert "#" not in title


def test_a_stored_placeholder_clip_keeps_the_required_tags_and_mentions(tmp_path):
    c = nova(required_tags=["#ad", "#sponsored"], required_mentions=["@novawolf"])
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY})
    caption, hashtags, _title = post_time(clip, c)
    assert disclosures(hashtags) == ["ad"]
    assert "@novawolf" in caption
    assert not podcasty(hashtags)


def test_a_stored_placeholder_clip_on_a_podcast_campaign_never_shows_the_placeholder(tmp_path):
    c = nova(title="It's Personal Podcast Clipping Campaign", brief_text="Clip the show.", kind="clipping")
    clip = stored_clip(tmp_path)
    caption, hashtags, title = post_time(clip, c)
    assert_never_placeholder(caption, title)
    assert caption.strip() and title.strip()


NORMAL_TAGS = ["#startup", "#founder", "#podcast"]
NORMAL_STORED_RESULT = (
    "#ad He explains why most startups fail in year one\n\n#startup #founder #podcast #music",
    ["#startup", "#founder", "#podcast", "#music", "#ad"],
    "He explains why most startups fail in year one",
)


def normal_stored_clip(tmp_path, name="plain"):
    return stored_clip(tmp_path, caption_text=NORMAL_SUMMARY + "\n\n" + " ".join(NORMAL_TAGS),
                       title=NORMAL_SUMMARY, hashtags=NORMAL_TAGS, name=name)


@pytest.mark.parametrize("evidence", [
    {"track_label": "", "hook_overlay_text": "", "mode": ""},
    {"track_label": "", "hook_overlay_text": NOVA_OVERLAY, "mode": ""},
    {"track_label": "", "hook_overlay_text": ""},
    {"clip_id": "plain", "campaign_id": "cr-1"},
])
def test_a_normal_stored_clip_with_an_evidence_file_that_has_no_track_label_and_no_music_mode_is_unchanged(
        tmp_path, evidence):
    c = nova()
    bare = normal_stored_clip(tmp_path)
    before = post_time(bare, c)
    put_evidence(bare, evidence)
    after = post_time(bare, c)
    assert before == after
    assert after == NORMAL_STORED_RESULT


def test_a_normal_stored_clip_with_no_evidence_file_keeps_todays_result(tmp_path):
    c = nova()
    assert post_time(normal_stored_clip(tmp_path), c) == NORMAL_STORED_RESULT


@pytest.mark.parametrize("evidence", [
    {"track_label": "", "hook_overlay_text": "", "mode": "music"},
    {"mode": "music"},
    {"track_label": NOVA_LABEL, "hook_overlay_text": "", "mode": ""},
    {"track_label": NOVA_LABEL},
    {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY, "mode": "music"},
])
@pytest.mark.parametrize("platform", ["instagram", "tiktok", "youtube"])
def test_a_stored_music_clip_with_a_real_line_keeps_its_line_but_gets_no_podcast_tags(tmp_path, evidence, platform):
    c = nova(platforms=["instagram", "tiktok", "youtube"],
             cpm_by_platform={"instagram": 2.5, "tiktok": 2.5, "youtube": 2.5})
    clip = normal_stored_clip(tmp_path)
    put_evidence(clip, evidence)
    caption, hashtags, title = post_time(clip, c, platform)
    assert first_line(caption) == NORMAL_SUMMARY
    assert title == NORMAL_SUMMARY
    assert not podcasty(hashtags), hashtags
    assert not podcasty(inline_tags(caption))
    assert len(hashtags) >= 3
    assert len(names(hashtags)) == len(set(names(hashtags)))
    if platform == "instagram":
        assert len(hashtags) <= 5
    assert_never_placeholder(caption, title)


def test_a_stored_music_clip_with_a_real_line_and_a_podcast_campaign_keeps_podcast_tags(tmp_path):
    c = nova(title="It's Personal Podcast Clipping Campaign", brief_text="Clip the show.", kind="clipping")
    clip = normal_stored_clip(tmp_path)
    put_evidence(clip, {"track_label": "", "hook_overlay_text": "", "mode": "music"})
    caption, hashtags, _title = post_time(clip, c)
    assert first_line(caption) == NORMAL_SUMMARY
    assert "podcast" in names(hashtags)


# ------------------------------------------------------------------ determinism
def test_the_clip_stage_caption_is_identical_on_repeated_calls():
    c = nova()
    entry = music_entry(NOVA_LABEL, NOVA_OVERLAY)
    first = clip_stage(entry, music_score(), c)
    second = clip_stage(entry, music_score(), c)
    assert first == second


def test_the_clip_stage_caption_with_no_track_info_is_identical_on_repeated_calls():
    c = nova()
    a = clip_stage(music_entry(None, None), music_score(), c)
    b = clip_stage(music_entry(None, None), music_score(), c)
    assert a == b


def test_the_post_time_caption_is_identical_on_repeated_calls(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY})
    assert post_time(clip, c) == post_time(clip, c)


def test_the_post_time_caption_without_evidence_is_identical_on_repeated_calls(tmp_path):
    c = nova()
    clip = stored_clip(tmp_path)
    assert post_time(clip, c) == post_time(clip, c)


def test_the_post_time_caption_matches_the_clip_stage_caption_for_the_same_music_clip(tmp_path):
    c = nova()
    stage = clip_stage(music_entry(NOVA_LABEL, NOVA_OVERLAY), music_score(), c)
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": NOVA_LABEL, "hook_overlay_text": NOVA_OVERLAY})
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption) == first_line(stage["caption"])
    assert names(hashtags) == names(stage["hashtags"])


# ------------------------------------------------------------------ write_evidence
def _evidence_for(tmp_path, entry, name="ev1", **kw):
    from pathlib import Path

    from autoclip.clip import write_evidence
    from autoclip.types import Source

    clip = stored_clip(tmp_path, name=name)
    src = Source(campaign_id="cr-1", path=str(tmp_path / "src.mp4"), sha256="s" * 8)
    out = write_evidence(Path(clip.path), clip, src, entry, **kw)
    return out, json.loads(out.read_text())


def test_write_evidence_stores_the_track_label_and_the_hook_overlay_text(tmp_path):
    entry = dict(music_entry(NOVA_LABEL, NOVA_OVERLAY), evidence={})
    path, data = _evidence_for(tmp_path, entry)
    assert path.name == "ev1.evidence.json"
    assert data["track_label"] == NOVA_LABEL
    assert data["hook_overlay_text"] == NOVA_OVERLAY


def test_write_evidence_stores_empty_strings_when_nothing_is_known(tmp_path):
    entry = {"layers": [], "hook_overlay": None, "evidence": {}}
    _path, data = _evidence_for(tmp_path, entry)
    assert data["track_label"] == ""
    assert data["hook_overlay_text"] == ""


def test_write_evidence_stores_empty_strings_for_an_entry_with_no_layers_or_overlay_keys(tmp_path):
    _path, data = _evidence_for(tmp_path, {"evidence": {}})
    assert data["track_label"] == ""
    assert data["hook_overlay_text"] == ""


def test_write_evidence_stores_only_the_label_when_there_is_no_overlay(tmp_path):
    entry = dict(music_entry(NOVA_LABEL, None), evidence={})
    _path, data = _evidence_for(tmp_path, entry)
    assert data["track_label"] == NOVA_LABEL
    assert data["hook_overlay_text"] == ""


def test_write_evidence_stores_only_the_overlay_when_there_is_no_track_card(tmp_path):
    entry = dict(music_entry(None, NOVA_OVERLAY), evidence={})
    entry["layers"] = [{"role": "context_card", "text": "Something else"}]
    _path, data = _evidence_for(tmp_path, entry)
    assert data["track_label"] == ""
    assert data["hook_overlay_text"] == NOVA_OVERLAY


def test_write_evidence_keeps_the_existing_evidence_keys_next_to_the_new_ones(tmp_path):
    entry = dict(music_entry(NOVA_LABEL, NOVA_OVERLAY), evidence={"marker": "kept"})
    _path, data = _evidence_for(tmp_path, entry)
    assert data["marker"] == "kept"
    assert data["campaign_id"] == "cr-1"
    assert data["track_label"] == NOVA_LABEL


def test_write_evidence_stores_the_music_mode_when_given(tmp_path):
    entry = dict(music_entry(NOVA_LABEL, NOVA_OVERLAY), evidence={})
    _path, data = _evidence_for(tmp_path, entry, mode="music")
    assert data["mode"] == "music"


def test_write_evidence_stores_an_empty_mode_by_default(tmp_path):
    entry = dict(music_entry(NOVA_LABEL, NOVA_OVERLAY), evidence={})
    _path, data = _evidence_for(tmp_path, entry)
    assert data["mode"] == ""


def test_write_evidence_stores_an_empty_mode_for_a_normal_clip(tmp_path):
    _path, data = _evidence_for(tmp_path, {"layers": [], "hook_overlay": None, "evidence": {}}, mode="")
    assert data["mode"] == ""


def test_an_evidence_file_written_with_music_mode_keeps_podcast_tags_off_a_clip_with_a_real_line(tmp_path):
    from pathlib import Path

    from autoclip.clip import write_evidence
    from autoclip.types import Source

    c = nova()
    clip = normal_stored_clip(tmp_path, name="modeclip")
    src = Source(campaign_id="cr-1", path="/x.mp4", sha256="s" * 8)
    write_evidence(Path(clip.path), clip, src, {"layers": [], "hook_overlay": None, "evidence": {}}, mode="music")
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption) == NORMAL_SUMMARY
    assert not podcasty(hashtags)


def test_the_evidence_write_feeds_the_post_time_caption_end_to_end(tmp_path):
    c = nova()
    entry = dict(music_entry(NOVA_LABEL, NOVA_OVERLAY), evidence={})
    from autoclip.clip import write_evidence
    from autoclip.types import Source

    clip = stored_clip(tmp_path, name="e2e")
    from pathlib import Path

    write_evidence(Path(clip.path), clip, Source(campaign_id="cr-1", path="/x.mp4", sha256="s" * 8), entry)
    caption, hashtags, title = post_time(clip, c)
    assert first_line(caption) == NOVA_LINE
    assert names(hashtags)[:2] == ["novawolf", "setmefree"]
    assert not podcasty(hashtags)
    assert_never_placeholder(caption, title)


# ------------------------------------------------------------------ addendum A: names that are gaming or sports words
@pytest.mark.parametrize("niche", ["music", "music and podcasts"])
def test_an_artist_named_like_a_gaming_word_keeps_its_artist_and_song_tags_first(niche):
    c = nova(title="Gaming Wolf Clipping | Music Video | $2 CPM", brief_text="Clip the Gaming Wolf video.")
    out = clip_stage(music_entry("Gaming Wolf \u00b7 Esports Dream", "THE DROP EVERYONE REPLAYS"),
                     music_score(), c, "instagram", niche)
    assert names(out["hashtags"])[:2] == ["gamingwolf", "esportsdream"], out["hashtags"]
    assert first_line(out["caption"]) == "The drop everyone replays. Gaming Wolf \u00b7 Esports Dream"
    assert not podcasty(out["hashtags"])
    assert len(out["hashtags"]) <= 5


@pytest.mark.parametrize("niche", ["music", "music and podcasts"])
def test_an_artist_named_like_a_sports_word_keeps_its_artist_and_song_tags_first(niche):
    c = nova(title="Soccer Kid Clipping | $2 CPM", brief_text="Clip the Soccer Kid video.")
    out = clip_stage(music_entry("Soccer Kid \u00b7 Goal Rush", None), music_score(), c, "instagram", niche)
    assert names(out["hashtags"])[:2] == ["soccerkid", "goalrush"], out["hashtags"]
    assert not podcasty(out["hashtags"])


def test_the_gaming_word_artist_tags_are_still_subject_to_the_banned_list_and_the_cap():
    c = nova(title="Gaming Wolf Clipping | $2 CPM", brief_text="Clip it.", required_tags=["#ad", "#sponsored"])
    out = clip_stage(music_entry("Gaming Wolf \u00b7 Esports Dream", None), music_score(), c)
    got = names(out["hashtags"])
    assert {"gamingwolf", "esportsdream"} <= set(got)
    assert disclosures(out["hashtags"]) == ["ad"]
    assert not ({"fyp", "reels", "explore"} & set(got))
    assert len(topical(out["hashtags"], c)) <= 5


def test_a_stored_clip_with_a_gaming_word_artist_in_its_evidence_keeps_the_artist_tags(tmp_path):
    c = nova(title="Gaming Wolf Clipping | $2 CPM", brief_text="Clip it.")
    clip = stored_clip(tmp_path)
    put_evidence(clip, {"track_label": "Gaming Wolf \u00b7 Esports Dream", "hook_overlay_text": "", "mode": "music"})
    caption, hashtags, title = post_time(clip, c, "instagram", "music")
    assert names(hashtags)[:2] == ["gamingwolf", "esportsdream"], hashtags
    assert first_line(caption) == "Gaming Wolf \u00b7 Esports Dream"
    assert not podcasty(hashtags)
