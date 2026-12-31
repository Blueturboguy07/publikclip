"""Derandomized Hypothesis property tests for rules TS1 through TS6.

Every rule TS1..TS6 has a dedicated generated-input property test with its
rule id in the function name, fixed @seed, and derandomized Hypothesis
settings. Includes the TS5 biconditional property over all campaign sources
proving the no-phone-step exception holds for exactly 'unpaid' and 'warmup'.
"""
from __future__ import annotations

import json
from typing import Any

from hypothesis import given, seed, settings, strategies as st
import pytest

from autoclip import approval_policy, clip, compliance, db, disclosure, fetch, requirements
from autoclip.scout import clipster
from autoclip.types import Campaign, Source


NOW_ISO = "2026-12-28T12:00:00+00:00"
EM_DASH = "\u2014"

_COMMON_SETTINGS = dict(derandomize=True, database=None, deadline=None, max_examples=30)

_ARTIST_ST = st.sampled_from([
    "Travis Scott",
    "Playboi Carti",
    "Kendrick Lamar",
    "Don Toliver",
    "Metro Boomin",
    "Future",
    "Bad Bunny",
    "Megan Thee Stallion",
])

_SONG_ST = st.sampled_from([
    "Burn This Shit Down",
    "Type Shit",
    "Not Like Us",
    "FE!N",
    "Bitch Don't Kill My Vibe",
    "Too Many Nights",
    "Like That",
    "Kill Bill",
])

_PLATFORM_RAW_ST = st.sampled_from([
    ("TIKTOK", "tiktok"),
    ("INSTAGRAM", "instagram"),
    ("YOUTUBE", "youtube"),
    ("SOCIAL_MEDIA_PLATFORM_TIKTOK", "tiktok"),
    ("SOCIAL_MEDIA_PLATFORM_INSTAGRAM", "instagram"),
    ("SOCIAL_MEDIA_PLATFORM_YOUTUBE", "youtube"),
])

_PAID_SOURCES = [
    "clipster",
    "contentrewards",
    "vyro",
    "promotefun",
    "tryshoot",
    "elev8or",
    "whop",
]


def _make_music_api_payload(
    *,
    artist: str,
    song: str,
    start_m: int,
    start_s: int,
    end_pair: tuple[int, int] | None,
    require_sound: bool,
    platforms: list[tuple[str, str]],
    like_own: bool,
    min_views: int,
    min_eng: float,
    category: str = "CAMPAIGN_CATEGORY_MUSIC",
    seed_mv: bool = True,
) -> dict[str, Any]:
    plat_raws = [p[0] for p in platforms]
    plat_norms = list(dict.fromkeys(p[1] for p in platforms))
    sounds = []
    if require_sound:
        for pn in plat_norms:
            if pn == "tiktok":
                sounds.append({
                    "sound_platform": "TIKTOK",
                    "sound_id": f"tt-{start_m}{start_s:02d}",
                    "sound_name": f"{song} - {artist}",
                    "sound_url": f"https://www.tiktok.com/music/track-{start_m}{start_s:02d}",
                    "audio_url": f"https://cdn.example.com/{start_m}_{start_s:02d}.mp3",
                })
            elif pn == "instagram":
                sounds.append({
                    "sound_platform": "INSTAGRAM",
                    "sound_id": f"ig-{start_m}{start_s:02d}",
                    "sound_name": f"{song} - {artist}",
                    "sound_url": f"https://www.instagram.com/reels/audio/{start_m}{start_s:02d}/",
                    "audio_url": f"https://cdn.example.com/ig_{start_m}_{start_s:02d}.mp3",
                })

    if end_pair is not None:
        em, es = end_pair
        seg_line = f"Use the song from {start_m}:{start_s:02d} to {em}:{es:02d}."
    else:
        seg_line = f"Use the song from {start_m}:{start_s:02d} onwards."

    comment_line = (
        f"Comment the song name + like your own comment: {song} - {artist}"
        if like_own
        else f"Comment the song name: {song} - {artist}"
    )

    guidelines = [
        {"kind": "DO", "content": seg_line},
        {"kind": "DO", "content": f"Focus on {artist.upper()} front and center."},
        {"kind": "DO", "content": comment_line},
        {"kind": "DO", "content": "All text on screen in English."},
        {"kind": "DO", "content": "Download clips from [Master Folder](https://f.io/propRaw123)."},
        {"kind": "DONT", "content": "No footage that isn't from the music video." if seed_mv else "No watermarks."},
        {"kind": "DONT", "content": f"No negative text about {artist} or the music video."},
    ]
    desc = (
        f"Content seed the music video for {song} by {artist}."
        if seed_mv
        else f"Clip commentary highlights about {artist}."
    )
    return {
        "id": f"cmp-prop-{start_m}-{start_s}",
        "title": f"{song} - {artist} [CLIPPING]",
        "category": category,
        "status": "ACTIVE",
        "rate_per_one_thousand_views": 2.5,
        "max_earnings": 10000.0,
        "budget_spent": 1000.0,
        "minimum_views_for_earnings": min_views,
        "minimum_submission_views": min_views,
        "minimum_submission_duration_seconds": 15,
        "minimum_engagement_percentage": min_eng,
        "allowed_platforms": plat_raws,
        "require_sound_usage": require_sound,
        "sounds": sounds,
        "description": desc,
        "guidelines": guidelines,
        "asset_links": ["https://f.io/propRaw123"],
        "caption_requirements": {"hashtags": ["#music"], "mentions": []},
        "post_examples": [],
        "geo_rules": {},
    }


@seed(2026122801)
@settings(**_COMMON_SETTINGS)
@given(
    artist=_ARTIST_ST,
    song=_SONG_ST,
    require_sound=st.booleans(),
    seed_mv=st.booleans(),
    is_music_cat=st.booleans(),
    platforms=st.lists(_PLATFORM_RAW_ST, min_size=1, max_size=3),
    min_views=st.integers(min_value=0, max_value=50000),
    min_eng=st.floats(min_value=0.0, max_value=25.0, allow_nan=False, allow_infinity=False),
)
def test_property_TS1_structured_guidelines_sounds_and_kind(
    artist: str,
    song: str,
    require_sound: bool,
    seed_mv: bool,
    is_music_cat: bool,
    platforms: list[tuple[str, str]],
    min_views: int,
    min_eng: float,
):
    """TS1: sound flags, per-platform official_sounds, clean URLs, and music kind assignment."""
    cat = "CAMPAIGN_CATEGORY_MUSIC" if is_music_cat else "CAMPAIGN_CATEGORY_CLIPPING"
    raw = _make_music_api_payload(
        artist=artist,
        song=song,
        start_m=0,
        start_s=30,
        end_pair=None,
        require_sound=require_sound,
        platforms=platforms,
        like_own=True,
        min_views=min_views,
        min_eng=round(min_eng, 2),
        category=cat,
        seed_mv=seed_mv,
    )
    camp = clipster.campaign_from_api(raw, NOW_ISO)

    expected_plats = set(p[1] for p in platforms)
    assert set(camp.platforms) == expected_plats
    assert camp.min_views == min_views
    if round(min_eng, 2) > 0:
        assert camp.min_engagement_pct == pytest.approx(round(min_eng, 2))

    # require_sound_usage propagates into must_use_provided_sound.
    assert camp.must_use_provided_sound is require_sound

    # Per-platform sounds extracted cleanly into score_factors["official_sounds"].
    expected_sound_plats = expected_plats & {"tiktok", "instagram"} if require_sound else set()
    if expected_sound_plats:
        sounds = camp.score_factors.get("official_sounds") or {}
        assert set(sounds.keys()) == expected_sound_plats
        for p in expected_sound_plats:
            assert sounds[p]["sound_name"] == f"{song} - {artist}"
            assert sounds[p]["sound_url"].startswith("https://")
            assert sounds[p]["sound_id"]
            assert sounds[p]["audio_url"].startswith("https://")
    else:
        assert not camp.score_factors.get("official_sounds")

    # Kind is "music" when music category requires seeding a music video or official sound.
    if is_music_cat and (seed_mv or require_sound):
        assert camp.kind == "music"
    elif not is_music_cat:
        assert camp.kind != "music"

    # Markdown-wrapped links never produce corrupted trailing punctuation in source_footage_urls.
    assert "https://f.io/propRaw123" in camp.source_footage_urls
    assert all(not u.endswith((")", "]")) for u in camp.source_footage_urls)


@seed(2026122802)
@settings(**_COMMON_SETTINGS)
@given(
    slide_nums=st.lists(st.integers(min_value=1, max_value=40), min_size=2, max_size=8, unique=True),
    trailer_count=st.integers(min_value=0, max_value=3),
    shuffle_perm=st.data(),
)
def test_property_TS2_frameio_natural_order_and_raw_before_trailer(
    tmp_path_factory,
    slide_nums: list[int],
    trailer_count: int,
    shuffle_perm,
):
    """TS2: Frame.io natural-sorts Slide N entries and puts full-length raw videos ahead of trailers."""
    raw_items = [
        {
            "id": f"raw-{n}",
            "name": f"Slide {n}.mp4",
            "type": "FILE",
            "fileSize": 2048,
            "media": {"duration": 120.0, "mimeType": "video/mp4"},
            "downloadUrl": f"https://cdn.frame.io/slide_{n}.mp4",
        }
        for n in slide_nums
    ]
    trailer_items = [
        {
            "id": f"trl-{i}",
            "name": f"A Trailer {i + 1}.mp4",
            "type": "FILE",
            "fileSize": 1024,
            "media": {"duration": 90.0, "mimeType": "video/mp4"},
            "downloadUrl": f"https://cdn.frame.io/trailer_{i + 1}.mp4",
        }
        for i in range(trailer_count)
    ]
    combined = shuffle_perm.draw(st.permutations(raw_items + trailer_items))

    class _Client:
        def get(self, url: str, **kw):
            return type("R", (), {"status_code": 200, "headers": {"location": "https://next.frame.io/share/22222222-3333-4444-5555-666666666666"}})()

        def post(self, url: str, **kw):
            data = {
                "data": {
                    "share": {
                        "id": "22222222-3333-4444-5555-666666666666",
                        "name": "Slides",
                        "access": "PUBLIC",
                        "downloadingEnabled": True,
                        "assets": {
                            "nodes": [
                                {
                                    "__typename": "VideoAsset",
                                    "id": x["id"],
                                    "name": x["name"],
                                    "media": {
                                        "duration": x["media"]["duration"],
                                        "mimeType": x["media"]["mimeType"],
                                        "filesize": x["fileSize"],
                                        "original": {
                                            "downloadUrl": x["downloadUrl"],
                                            "filesizeInBytes": x["fileSize"],
                                        },
                                    },
                                }
                                for x in combined
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    }
                }
            }
            return type("R", (), {"status_code": 200, "json": lambda self: data})()

        def stream(self, method: str, url: str, **kw):
            class _Resp:
                status_code = 200
                headers = {}
                def raise_for_status(self): pass
                def iter_bytes(self, chunk_size=65536):
                    yield b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024
                def __enter__(self): return self
                def __exit__(self, *exc): return False
            return _Resp()

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    orig_factory = fetch.HTTP_CLIENT_FACTORY
    orig_drop = fetch._drop_if_short
    dest = tmp_path_factory.mktemp("ts2_prop")
    try:
        fetch.HTTP_CLIENT_FACTORY = lambda: _Client()
        fetch._drop_if_short = lambda path, used=None, **kw: False
        paths = fetch._download_frameio(
            "https://next.frame.io/share/22222222-3333-4444-5555-666666666666",
            dest,
            max_items=len(combined),
        )
    finally:
        fetch.HTTP_CLIENT_FACTORY = orig_factory
        fetch._drop_if_short = orig_drop

    names = [p.name for p in paths]
    expected_raw_order = [f"Slide {n}.mp4" for n in sorted(slide_nums)]
    expected_trailer_order = [f"A Trailer {i + 1}.mp4" for i in range(trailer_count)]
    assert names == expected_raw_order + expected_trailer_order


@seed(2026122803)
@settings(**_COMMON_SETTINGS)
@given(
    artist=_ARTIST_ST,
    song=_SONG_ST,
    start_m=st.integers(min_value=0, max_value=3),
    start_s=st.integers(min_value=0, max_value=59),
    has_end=st.booleans(),
    delta_s=st.integers(min_value=5, max_value=120),
    like_own=st.booleans(),
)
def test_property_TS3_extract_campaign_rules_deterministic_and_complete(
    artist: str,
    song: str,
    start_m: int,
    start_s: int,
    has_end: bool,
    delta_s: int,
    like_own: bool,
):
    """TS3: deterministic extraction of every required machine-rule field."""
    start_total = start_m * 60 + start_s
    end_pair = None
    if has_end:
        end_total = start_total + delta_s
        end_pair = (end_total // 60, end_total % 60)

    raw = _make_music_api_payload(
        artist=artist,
        song=song,
        start_m=start_m,
        start_s=start_s,
        end_pair=end_pair,
        require_sound=True,
        platforms=[("TIKTOK", "tiktok"), ("INSTAGRAM", "instagram")],
        like_own=like_own,
        min_views=5000,
        min_eng=4.0,
    )
    camp = clipster.campaign_from_api(raw, NOW_ISO)
    r1 = compliance.extract_campaign_rules(camp)
    r2 = compliance.extract_campaign_rules(camp)

    assert r1 == r2
    assert r1["music_video"] is True
    assert r1["artist"] == artist
    assert r1["song_title"] == song
    assert r1["full_song_name"] == f"{song} - {artist}"
    assert r1["focus_segment"] is not None
    assert r1["focus_segment"]["start_s"] == pytest.approx(float(start_total))
    if end_pair is not None:
        assert r1["focus_segment"]["end_s"] == pytest.approx(float(start_total + delta_s))
    else:
        assert r1["focus_segment"]["end_s"] is None
    assert r1["required_comment"] == {"text": f"{song} - {artist}", "like_own": like_own}
    assert r1["no_foreign_footage"] is True
    assert r1["required_language"] == "en"
    assert r1["official_sound_required"] is True
    assert set(r1["official_sounds"].keys()) == {"tiktok", "instagram"}
    assert r1["positive_only"] is True
    assert any(artist.lower() == n.lower() for n in r1["no_negativity_about"])
    assert r1["focus_subject"] == artist
    assert song in r1["keep_exact"]
    assert f"{song} - {artist}" in r1["keep_exact"]


@seed(2026122804)
@settings(**_COMMON_SETTINGS)
@given(
    artist=_ARTIST_ST,
    song=_SONG_ST,
    start_m=st.integers(min_value=0, max_value=2),
    start_s=st.integers(min_value=0, max_value=59),
    platform=st.sampled_from(["instagram", "tiktok", "youtube"]),
)
def test_property_TS4_engine_options_and_unmasked_caption_propagation(
    tmp_path_factory,
    artist: str,
    song: str,
    start_m: int,
    start_s: int,
    platform: str,
):
    """TS4: build_options emits all TS3 rules into JSON config; build_caption keeps focus_subject and exact song titles."""
    from autoclip import config

    home = tmp_path_factory.mktemp("ts4_prop")
    (home / "profiles" / "tt1").mkdir(parents=True)
    (home / "accounts.yaml").write_text(
        json.dumps({"accounts": [{"id": "tt1", "platform": "tiktok", "handle": "music_tt", "niche": "music"}]}),
        encoding="utf-8",
    )
    cfg = config.load(home=home)
    conn = db.connect(cfg)
    try:
        raw = _make_music_api_payload(
            artist=artist,
            song=song,
            start_m=start_m,
            start_s=start_s,
            end_pair=None,
            require_sound=True,
            platforms=[("TIKTOK", "tiktok"), ("INSTAGRAM", "instagram")],
            like_own=True,
            min_views=1000,
            min_eng=2.0,
        )
        camp = clipster.campaign_from_api(raw, NOW_ISO)
        src_file = home / "src.mp4"
        src_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
        src = Source(
            campaign_id=camp.id,
            path=str(src_file),
            sha256="b" * 64,
        )
        opts = json.loads(json.dumps(clip.build_options(conn, cfg, camp, src)))

        assert opts["music_video"] is True
        assert opts["track_artist"] == artist
        assert opts["track_song"] == song
        assert opts["focus_start_s"] == pytest.approx(float(start_m * 60 + start_s))
        assert opts["positive_only"] is True
        assert opts["no_foreign_footage"] is True
        assert opts["beat_cut"] is True
        assert opts["preserve_source_fps"] is True
        assert opts["hook_must_contain"] == artist
        assert song in opts["keep_exact"]

        kept = disclosure.keep_exact_of(camp, platform)
        assert song in kept

        cap = clip.build_caption(
            hook=f"New drop {song} hits hard",
            tags=["#music"],
            campaign=camp,
            platform=platform,
            niche="music",
            music=True,
        )
        assert artist.lower() in cap["caption"].lower()
        assert song in cap["caption"]
    finally:
        conn.close()


@seed(2026122805)
@settings(**_COMMON_SETTINGS)
@given(
    artist=_ARTIST_ST,
    song=_SONG_ST,
    need_sound=st.booleans(),
    need_comment=st.booleans(),
    like_own=st.booleans(),
    platform=st.sampled_from(["instagram", "tiktok", "youtube"]),
)
def test_property_TS5_needs_you_and_auto_post_block(
    tmp_path_factory,
    artist: str,
    song: str,
    need_sound: bool,
    need_comment: bool,
    like_own: bool,
    platform: str,
):
    """TS5: phone-step requirement iff needs_you_flag non-empty and clip_manual_reason blocks auto-post."""
    from autoclip import config

    home = tmp_path_factory.mktemp("ts5_prop")
    cfg = config.load(home=home)
    conn = db.connect(cfg)
    try:
        brief_parts = ["Keep edits clean and punchy."]
        if need_comment:
            if like_own:
                brief_parts.append(f"Comment the song name + like your own comment: {song} - {artist}")
            else:
                brief_parts.append(f"Comment the song name: {song} - {artist}")
        camp = Campaign(
            id="cmp-ts5-prop",
            source="clipster",
            url="https://www.clipster.com/campaigns/cmp-ts5-prop",
            title=f"{song} - {artist}",
            kind="clipping",
            platforms=["instagram", "tiktok", "youtube"],
            cpm_by_platform={"instagram": 2.0, "tiktok": 2.0, "youtube": 2.0},
            min_views=1000,
            max_payout_per_clip=200.0,
            budget_total=10000.0,
            budget_spent=500.0,
            ends_at="2027-02-01T00:00:00+00:00",
            requires_application=False,
            brief_text="\n".join(brief_parts),
            source_footage_urls=["https://f.io/sample"],
            must_use_provided_sound=need_sound,
            score_factors=(
                {
                    "official_sounds": {
                        "tiktok": {"sound_url": "https://www.tiktok.com/music/t-1", "sound_name": f"{song} - {artist}"},
                        "instagram": {"sound_url": "https://www.instagram.com/reels/audio/1/", "sound_name": f"{song} - {artist}"},
                    }
                }
                if need_sound
                else {}
            ),
        )
        actions = requirements.needs_you_actions(camp, platform=platform)
        flag = requirements.needs_you_flag(camp, platform=platform)
        reason = approval_policy.clip_manual_reason(conn, camp, platform=platform)

        if need_sound or need_comment:
            assert actions
            assert flag.startswith("needs you: ")
            assert platform in flag.lower()
            assert reason == flag
            if need_sound:
                assert any("official sound" in a for a in actions)
            if need_comment:
                assert any(f"{song} - {artist}" in a for a in actions)
                if like_own:
                    assert any("like your own comment" in a for a in actions)
        else:
            assert actions == []
            assert flag == ""
            assert reason == ""
    finally:
        conn.close()


_ANY_SOURCE_ST = st.one_of(
    st.sampled_from([
        "unpaid",
        "warmup",
        "UNPAID",
        "WARMUP",
        " unpaid ",
        " warmup ",
        *_PAID_SOURCES,
    ]),
    st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), min_size=0, max_size=24),
)


@seed(2026122806)
@settings(derandomize=True, database=None, deadline=None, max_examples=60)
@given(
    source=_ANY_SOURCE_ST,
    platform=st.sampled_from(["", "instagram", "tiktok", "youtube"]),
)
def test_property_TS5_unpaid_warmup_exception_biconditional_all_sources(
    tmp_path_factory,
    source: str,
    platform: str,
):
    """TS5 (47c1ac5): across all sources, the phone-step exception holds iff source is unpaid or warmup."""
    from autoclip import config

    home = tmp_path_factory.mktemp("ts5_src_prop")
    cfg = config.load(home=home)
    conn = db.connect(cfg)
    try:
        camp = Campaign(
            id="cmp-src-bicond",
            source=source,
            url="https://example.com/campaigns/cmp-src-bicond",
            title="Burn This Shit Down - Travis Scott",
            kind="music",
            platforms=["instagram", "tiktok", "youtube"],
            cpm_by_platform={"instagram": 2.0},
            min_views=1000,
            max_payout_per_clip=200.0,
            budget_total=5000.0,
            budget_spent=500.0,
            ends_at="2027-02-01T00:00:00+00:00",
            requires_application=False,
            brief_text=(
                "Content seed the music video. Use the official sound on TikTok and Instagram Reels. "
                "Comment the song name + like your own comment: Burn This Shit Down - Travis Scott"
            ),
            source_footage_urls=["https://f.io/src1"],
            must_use_provided_sound=True,
            score_factors={
                "official_sounds": {
                    "tiktok": {"sound_url": "https://www.tiktok.com/music/1", "sound_name": "Burn This Shit Down - Travis Scott"},
                    "instagram": {"sound_url": "https://www.instagram.com/reels/audio/1/", "sound_name": "Burn This Shit Down - Travis Scott"},
                }
            },
        )
        actions = requirements.needs_you_actions(camp, platform=platform)
        flag = requirements.needs_you_flag(camp, platform=platform)
        info = requirements.needs_you_instructions(camp, platform=platform)
        manual_reason = approval_policy.clip_manual_reason(conn, camp, platform=platform)

        is_exempt = source.strip().lower() in ("unpaid", "warmup")
        if is_exempt:
            assert actions == []
            assert flag == ""
            assert info == {"flag": "", "steps": [], "official_sounds": {}, "required_comment": None}
            assert manual_reason == ""
        else:
            assert len(actions) >= 2
            assert flag.startswith("needs you: ")
            assert info["flag"] == flag
            assert manual_reason != ""
    finally:
        conn.close()


@seed(2026122807)
@settings(**_COMMON_SETTINGS)
@given(
    artist=_ARTIST_ST,
    song=_SONG_ST,
    platform=st.sampled_from(["", "instagram", "tiktok", "youtube"]),
    like_own=st.booleans(),
)
def test_property_TS6_no_em_dashes_no_fabricated_claims_verbatim_song_titles(
    artist: str,
    song: str,
    platform: str,
    like_own: bool,
):
    """TS6: machine-generated rule strings, flags, and instructions contain zero em dashes, no fabricated claims, and verbatim titles."""
    raw = _make_music_api_payload(
        artist=artist,
        song=song,
        start_m=0,
        start_s=30,
        end_pair=None,
        require_sound=True,
        platforms=[("TIKTOK", "tiktok"), ("INSTAGRAM", "instagram")],
        like_own=like_own,
        min_views=5000,
        min_eng=4.0,
    )
    camp = clipster.campaign_from_api(raw, NOW_ISO)
    rules = compliance.extract_campaign_rules(camp)
    actions = requirements.needs_you_actions(camp, platform=platform)
    flag = requirements.needs_you_flag(camp, platform=platform)
    info = requirements.needs_you_instructions(camp, platform=platform)
    cap = clip.build_caption(
        hook=f"{song} official visual",
        tags=["#music"],
        campaign=camp,
        platform=platform or "tiktok",
        niche="music",
        music=True,
    )

    strings_to_check = [
        rules["artist"],
        rules["song_title"],
        rules["full_song_name"],
        rules["focus_subject"],
        *rules["keep_exact"],
        flag,
        *actions,
        *info["steps"],
        cap["caption"],
        cap["title"],
    ]
    for s in strings_to_check:
        assert EM_DASH not in str(s)

    # Exact required song title preserved verbatim everywhere it appears.
    assert rules["song_title"] == song
    assert rules["full_song_name"] == f"{song} - {artist}"
    assert song in flag
    assert song in cap["caption"]

    # No fabricated claims about desktop web sound attachment.
    joined_steps = " ".join(info["steps"]).lower()
    assert "desktop web can attach" not in joined_steps
    assert "automatically attaches official sound" not in joined_steps
    if platform in ("instagram", "tiktok"):
        assert "phone app" in joined_steps
