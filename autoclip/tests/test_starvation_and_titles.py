"""Regression tests for Step 1 (niche-starvation unblocking) and Step 2 (robotic/truncated title hygiene)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoclip import db, loop
from autoclip.config import Account, Config
from autoclip.post import captions, lines
from autoclip.types import Campaign, ClipRecord, Source

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def _make_cfg(tmp_path: Path, accounts: list[Account], *, clip_buffer: int = 8, max_joins: int = 10, top_n: int = 5) -> Config:
    home = tmp_path / "home"
    data = tmp_path / "data"
    cfg = Config(
        home=home,
        data_dir=data,
        publikclip_repo=tmp_path / "publikclip",
        accounts=accounts,
        clip_buffer=clip_buffer,
        top_n_campaigns=top_n,
        settings={"max_joins_per_day": max_joins, "timezone": "UTC"},
    )
    cfg.ensure_dirs()
    return cfg


def _acct(
    aid: str,
    platform: str,
    niche: str,
    *,
    created_at: date,
    active: bool = True,
) -> Account:
    return Account(
        id=aid,
        platform=platform,
        handle=f"@{aid}",
        niche=niche,
        profile_dir=Path(f"/tmp/{aid}"),
        active=active,
        created_at=created_at,
    )


def _camp(
    cid: str,
    title: str,
    *,
    status: str = "open",
    score: float = 80.0,
    kind: str = "clipping",
    brief: str = "",
    platforms: list[str] | None = None,
    source: str = "contentrewards",
) -> Campaign:
    plats = platforms or ["youtube", "instagram"]
    return Campaign(
        id=cid,
        source=source,
        title=title,
        url=f"https://contentrewards.cc/c/{cid}",
        cpm_by_platform={p: 2.0 for p in plats},
        min_views=100,
        max_payout_per_clip=100.0,
        budget_total=5000.0,
        budget_spent=500.0,
        platforms=plats,
        brief_text=brief,
        source_footage_urls=[f"https://youtu.be/{cid}"],
        kind=kind,
        score=score,
        status=status,
    )


def _add_ready_clip(conn, tmp_path: Path, cid: str, clip_id: str, *, campaign_source: str = "s1") -> None:
    mp4 = tmp_path / f"{clip_id}.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    db.save_clip(
        conn,
        ClipRecord(
            id=clip_id,
            campaign_id=cid,
            source_sha256=campaign_source,
            path=str(mp4),
            duration_s=28.0,
            score=0.9,
            originality=["captions", "crop"],
            caption_text=f"Wild comeback play {clip_id}",
            title=f"Wild comeback play {clip_id}",
            hashtags=["#gaming"],
        ),
        status="ready",
    )


# ---------------------------------------------------------------------------------------------------------
# Step 1: Niche-starvation unblocking tests
# ---------------------------------------------------------------------------------------------------------


def test_gaming_pending_joined_does_not_starve_music_joins(tmp_path: Path) -> None:
    """Reproduces Phase 8A/8B exact deadlock: 2 gaming campaigns in pending_joined must NOT block joining
    open music campaigns when yt_music & ig_music are starved at 0 ready clips."""
    old_day = NOW.date() - timedelta(days=14)
    warmup_day = NOW.date()  # IG day 0 -> inside NO_POST_DAYS warmup

    accounts = [
        _acct("yt_gaming", "youtube", "gaming", created_at=old_day),
        _acct("ig_gaming", "instagram", "gaming", created_at=old_day),
        _acct("yt_music", "youtube", "music and podcasts", created_at=old_day),
        _acct("ig_music", "instagram", "music and podcasts", created_at=old_day),
        _acct("ig_sports_warmup", "instagram", "sports", created_at=warmup_day),
        _acct("yt_blocked", "youtube", "sports", created_at=old_day),
    ]
    cfg = _make_cfg(tmp_path, accounts, clip_buffer=4, max_joins=10)
    conn = db.connect(cfg)
    try:
        # Block yt_blocked on login_required
        db.record_event(conn, "yt_blocked", "login_required", "Google login required", ts=NOW - timedelta(hours=1))

        # 2 gaming campaigns stuck in pending_joined (joined, 0 sources fetched yet)
        g1 = _camp("g_mma", "MMA RISE TO CHAMPION (Roblox)", status="joined", score=95.0, brief="Roblox gaming clips")
        g2 = _camp("g_irl", "I Recreated Video Games in Real Life", status="joined", score=92.0, brief="Gaming video games")
        g_done = _camp("g_done", "Minecraft Modded Arena", status="joined", score=88.0, brief="Minecraft gaming clips")
        g_open = _camp("g_open", "Fortnite Tournament Clipping", status="open", score=99.0, brief="Fortnite gaming clips")
        m_open = _camp(
            "m_open",
            "Higgsfield 20VC Founder Podcast Clipping",
            status="open",
            score=75.0,
            kind="clipping",
            brief="Podcast and founder interview highlights",
        )
        for c in (g1, g2, g_done, g_open, m_open):
            db.upsert_campaign(conn, c)

        # Give gaming 4 ready clips (fully buffered) and mark g_done productive so only g1 & g2 are pending_joined
        db.save_source(conn, Source(g_done.id, str(tmp_path / "g_done.mp4"), "sha_gdone"))
        db.kv_set(conn, "clipped:sha_gdone", 4)
        for i in range(4):
            _add_ready_clip(conn, tmp_path, g_done.id, f"clip_g_{i}", campaign_source="sha_gdone")

        # Pending joined checks
        pj = loop.pending_joined(conn, NOW)
        assert set(pj) == {"g_mma", "g_irl"}
        assert set(loop.pending_joined_for_lane(conn, "gaming", NOW)) == {"g_mma", "g_irl"}
        assert loop.pending_joined_for_lane(conn, "music", NOW) == []

        # Starved active accounts: ONLY yt_music and ig_music (not buffered gaming, not warmup IG, not blocked YT)
        starved = loop.starved_active_accounts(conn, cfg, NOW)
        assert {a.id for a in starved} == {"yt_music", "ig_music"}

        # Backward compatibility: _join_allowed without candidate is still False when global pending_joined is non-empty
        assert loop._join_allowed(conn, cfg, NOW) is False
        # Gaming open campaign is STILL blocked because gaming lane already has pending_joined
        assert loop._join_allowed(conn, cfg, NOW, candidate=g_open) is False
        # Music open campaign IS ALLOWED because yt_music/ig_music are starved and music lane has 0 pending_joined!
        assert loop._join_allowed(conn, cfg, NOW, candidate=m_open) is True

        # Daily join budget is STILL strictly respected even for starved accounts
        db.kv_set(conn, f"joins:{loop._join_day(cfg, NOW)}", 10)
        assert loop._join_allowed(conn, cfg, NOW, candidate=m_open) is False
        db.kv_set(conn, f"joins:{loop._join_day(cfg, NOW)}", 0)

        # pick_heavy_job prioritizes starved music campaign ahead of well-buffered gaming campaigns!
        job = loop.pick_heavy_job(conn, cfg, NOW)
        assert job is not None
        kind, payload = job
        assert kind == "join"
        assert payload.id == "m_open"

        # When paused, starved_active_accounts returns empty
        cfg.pause_file.write_text("paused\n", encoding="utf-8")
        assert loop.starved_active_accounts(conn, cfg, NOW) == []
    finally:
        conn.close()


def test_starved_account_bypasses_full_global_buffer_and_top_n_open_crowdout(tmp_path: Path) -> None:
    """When gaming clips fill the global clip_buffer (allow_clip=False) OR top_n_campaigns is filled with open
    campaigns while daily join budget is spent, already-joined music sources for starved accounts are still clipped."""
    old_day = NOW.date() - timedelta(days=10)
    accounts = [
        _acct("yt_gaming", "youtube", "gaming", created_at=old_day),
        _acct("yt_music", "youtube", "music and podcasts", created_at=old_day),
    ]
    cfg = _make_cfg(tmp_path, accounts, clip_buffer=4, max_joins=2, top_n=2)
    conn = db.connect(cfg)
    try:
        # Fill gaming well above clip_buffer
        g_camp = _camp("g_full", "Roblox Obby Marathon", status="joined", score=99.0, brief="Roblox gaming")
        db.upsert_campaign(conn, g_camp)
        g_src = tmp_path / "g_src.mp4"
        g_src.write_bytes(b"video")
        db.save_source(conn, Source(g_camp.id, str(g_src), "sha_gsrc"))
        for i in range(6):
            _add_ready_clip(conn, tmp_path, g_camp.id, f"gclip_{i}", campaign_source="sha_gsrc_done")

        # 2 higher-scoring OPEN music campaigns fill top_n_campaigns=2, while daily join budget is exhausted
        for idx, sc in enumerate((95.0, 90.0), start=1):
            db.upsert_campaign(
                conn,
                _camp(
                    f"m_open_{idx}",
                    f"Open Podcast & Music Campaign {idx}",
                    status="open",
                    score=sc,
                    kind="clipping",
                    brief="Podcast and music interviews",
                ),
            )
        db.kv_set(conn, f"joins:{loop._join_day(cfg, NOW)}", 2)  # daily join cap reached

        # Existing JOINED music campaign sits below the open campaigns in score, with an unclipped source ready
        m_joined = _camp(
            "m_joined_jason",
            "Jason Wojo Podcast & Music Clips",
            status="joined",
            score=70.0,
            kind="clipping",
            brief="Podcast and music entrepreneurship clips",
        )
        db.upsert_campaign(conn, m_joined)
        m_src = tmp_path / "m_src.mp4"
        m_src.write_bytes(b"podcast-video")
        db.save_source(conn, Source(m_joined.id, str(m_src), "sha_msrc"))

        # Even with allow_clip=False (global buffer full of gaming clips!), starved yt_music MUST clip m_joined_jason
        job = loop.pick_heavy_job(conn, cfg, NOW, allow_clip=False)
        assert job is not None
        kind, payload = job
        assert kind == "clip"
        src, camp = payload
        assert camp.id == "m_joined_jason"
        assert src.sha256 == "sha_msrc"

        # Add 3 ready music clips (still below STARVED_ACCOUNT_MIN_RESERVE=4): still allowed even with allow_clip=False
        for i in range(3):
            _add_ready_clip(conn, tmp_path, m_joined.id, f"mclip_{i}", campaign_source="sha_old_m")
        job2 = loop.pick_heavy_job(conn, cfg, NOW, allow_clip=False)
        assert job2 is not None and job2[0] == "clip" and job2[1][1].id == "m_joined_jason"

        # Once 4 ready music clips exist (reserve met) and allow_clip=False, stop clipping
        _add_ready_clip(conn, tmp_path, m_joined.id, "mclip_3", campaign_source="sha_old_m")
        job3 = loop.pick_heavy_job(conn, cfg, NOW, allow_clip=False)
        assert job3 is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------------------------------------
# Step 2: Robotic third-person & mid-sentence truncated title fixes
# ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_title", "forbidden_substrings", "forbidden_endings"),
    [
        (
            "The speaker demonstrates a hidden modded chess ability against an",
            ["the speaker", "demonstrates"],
            {"against", "an", "a", "of", "to", "his"},
        ),
        (
            "Players check the scoreboard and try to guess a drawing of a",
            ["players "],
            {"of", "a", "an", "to", "his"},
        ),
        (
            "The group piles on to roast Jerome's drawing and compare it to his",
            ["the group", "piles on"],
            {"to", "his", "a", "an", "of"},
        ),
        (
            "The streamer blurts out an edgy dad insult and immediately regrets",
            ["the streamer", "blurts out"],
            {"regrets", "immediately", "and"},
        ),
    ],
)
def test_real_pebblo_robotic_truncated_titles_cleaned_in_youtube_title_and_caption(
    raw_title: str,
    forbidden_substrings: list[str],
    forbidden_endings: set[str],
) -> None:
    assert lines.is_third_person_summary(raw_title), f"Must detect third-person lead: {raw_title!r}"

    yt = captions.youtube_title(raw_title)
    cap_first = captions.build_caption(raw_title, ["#gaming"]).split("\n", 1)[0]

    for out in (yt, cap_first):
        assert out, f"Output should not be empty for {raw_title!r}"
        assert len(out) <= captions.YT_TITLE_MAX
        assert len(out.split()) >= 3, f"Output too short: {out!r}"
        low = out.lower()
        for bad in forbidden_substrings:
            assert bad not in low, f"Found robotic lead {bad!r} in {out!r}"
        last_word = out.split()[-1].lower().strip(".,!?-:")
        assert last_word not in forbidden_endings, f"Dangling ending {last_word!r} in {out!r}"
        assert last_word not in lines.DANGLING, f"DANGLING ending {last_word!r} in {out!r}"
        assert last_word not in lines.TRUNCATED_TAIL_DANGLING, f"TRUNCATED_TAIL_DANGLING ending {last_word!r} in {out!r}"


@pytest.mark.parametrize(
    "raw_line",
    [
        "The gamer rages at the final boss without",
        "The squad celebrates a clutch win during",
        "They debate whether ranked matchmaking is broken",
        "The crew roasts his terrible aim between",
        "The creator discovers a secret room behind the",
        "Friends laugh at an insane glitch against an",
    ],
)
def test_expanded_third_person_subjects_and_pre_truncated_endings(raw_line: str) -> None:
    assert lines.is_third_person_summary(raw_line)
    yt = captions.youtube_title(raw_line)
    assert yt
    assert not lines.is_third_person_summary(yt)
    last = yt.split()[-1].lower().strip(".,!?-:")
    assert last not in lines.DANGLING
    assert last not in lines.TRUNCATED_TAIL_DANGLING
