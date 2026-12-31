"""Focused and property tests for the 15 mutation-testing behavioural gaps (ROUND-SPEC.md).

Written strictly against ROUND-SPEC.md, INTERFACES.md, and existing test helpers
without reading anything under autoclip/src. No em dashes are used anywhere.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import tempfile
from typing import Any

from hypothesis import given, settings, strategies as st
import pytest

from autoclip import config, db, janitor, loop, niche
from conftest import iso, make_campaign

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CREATED = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
FAR_END = iso(NOW + timedelta(days=25))
ACTIVE_PLATFORMS = frozenset({"instagram", "youtube"})

SRC_A = "a" * 64
SRC_B = "b" * 64
SRC_C = "c" * 64
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512
UNIT = 0.125  # 1/8 s: exact in IEEE-754 binary floating point

HASH_BASE = "ab12cd34ef56ab12"
HASH_FAR_1 = "ffff0000ffff0000"
HASH_FAR_2 = "0000ffff0000ffff"
HASH_FAR_3 = "5555aaaa5555aaaa"

LAYERS_1 = ["context_card"]
LAYERS_2 = ["storyline_edit", "context_card"]
LAYERS_3 = ["storyline_edit", "context_card", "voiceover"]

SEG_POSTED = [{"start": 100.0, "end": 140.0}]
SEG_DISJOINT = {"start": 10.0, "end": 35.0}
SEG_DISJOINT_2 = {"start": 45.0, "end": 70.0}

LANE_CAMPAIGN_TEXT: dict[str, tuple[str, str, list[str]]] = {
    "gaming": (
        "Clip the Esports and Gaming Streams",
        "Short highlights from gaming and esports streams: clutch plays and big moments.",
        ["#gaming", "#esports", "#gamer", "#gameplay"],
    ),
    "sports": (
        "NBA and Football Sports Highlights",
        "Clip big plays and live sports highlights from NBA basketball and football games.",
        ["#sports", "#nba", "#football", "#highlights"],
    ),
    "music": (
        "Clip the Daily Music and Podcast Show",
        "Clip the best moments of the music and podcast episode and add captions.",
        ["#podcast", "#music", "#interview", "#newmusic"],
    ),
    "general": (
        "Everyday Creator Story Compilation",
        "Clip funny reaction moments and everyday stories with captions and a hook.",
        ["#stories", "#creator", "#moments", "#clips"],
    ),
}


def _flip_bits(hex_hash: str, bit_indices: tuple[int, ...] | list[int]) -> str:
    mask = 0
    for idx in bit_indices:
        mask |= 1 << idx
    val = int(hex_hash, 16) ^ mask
    return f"{val:016x}"


def _bit_distance(h1: str, h2: str) -> int:
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def _distinct_hash(tag: str) -> str:
    return hashlib.sha256(f"mut-gap-phash-{tag}".encode("utf-8")).hexdigest()[:16]


def _cand_ids(cands: list[Any]) -> list[str]:
    out: list[str] = []
    for item in cands:
        seq = item if isinstance(item, (tuple, list)) else (item,)
        rec = next(x for x in seq if hasattr(x, "campaign_id") and hasattr(x, "id"))
        out.append(str(rec.id))
    return out


def _picked_id(picked: Any) -> str | None:
    if picked is None:
        return None
    seq = picked if isinstance(picked, (tuple, list)) else (picked,)
    rec = next((x for x in seq if hasattr(x, "campaign_id") and hasattr(x, "id")), None)
    return None if rec is None else str(rec.id)


def _resolved_set(paths: list[str | Path]) -> set[Path]:
    return {Path(p).resolve() for p in paths}


class _GapWorld:
    """Self-contained temporary AUTOCLIP_HOME + SQLite world driving only public APIs."""

    def __init__(self, root: Path, cfg: config.Config, conn) -> None:
        self.root = root
        self.cfg = cfg
        self.conn = conn
        self._seq = 0
        self._sources: set[str] = set()
        self._shared_mp4 = self.cfg.clips_dir / "_shared.mp4"
        self._shared_mp4.parent.mkdir(parents=True, exist_ok=True)
        self._shared_mp4.write_bytes(MP4_BYTES)

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def acct(self, account_id: str):
        return next(a for a in self.cfg.accounts if a.id == account_id)

    def add_campaign(
        self,
        cid: str,
        *,
        lane: str = "music",
        status: str = "joined",
        platforms: list[str] | None = None,
        ends_at: str = FAR_END,
    ) -> str:
        title, brief, _tags = LANE_CAMPAIGN_TEXT[lane]
        plats = list(platforms or ["instagram", "youtube"])
        camp = make_campaign(
            id=cid,
            url=f"https://www.contentrewards.example/c/{cid}",
            title=title,
            kind="clipping",
            brief_text=brief,
            platforms=plats,
            cpm_by_platform={p: 3.0 for p in plats},
            ends_at=ends_at,
        )
        db.save_campaign(self.conn, camp, status=status)
        return cid

    def ensure_source(self, cid: str, sha: str) -> None:
        if not sha or sha in self._sources:
            return
        self._sources.add(sha)
        src_p = self.cfg.sources_dir / cid / f"{sha[:12]}.mp4"
        src_p.parent.mkdir(parents=True, exist_ok=True)
        if not src_p.exists():
            src_p.write_bytes(b"SOURCE")
        self.conn.execute(
            "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, cid, str(src_p), iso(CREATED)),
        )

    def add_clip(
        self,
        label: str,
        *,
        cid: str = "cr-main",
        source_sha256: str | None = SRC_A,
        phash: Any = HASH_BASE,
        include_phash_key: bool = True,
        segments: Any = None,
        include_segments_key: bool = True,
        score: float = 80.0,
        originality: list[str] | None = None,
        caption_preset: str = "bold",
        card_style: str = "a",
        platform: str = "instagram",
        status: str = "ready",
        created_at: str | None = iso(NOW),
        own_file: bool = False,
        with_sidecar: bool = False,
        lane_vocab: str = "music",
    ) -> tuple[str, Path, Path]:
        n = self._next()
        clip_id = f"clip-{n:04d}-{label}"
        if source_sha256:
            self.ensure_source(cid, source_sha256)
        if own_file or with_sidecar:
            mp4 = self.cfg.clips_dir / cid / f"{clip_id}.mp4"
            mp4.parent.mkdir(parents=True, exist_ok=True)
            mp4.write_bytes(MP4_BYTES)
        else:
            mp4 = self._shared_mp4
        sidecar = mp4.with_suffix(".evidence.json")
        if with_sidecar:
            sidecar.write_text(json.dumps({"clip_id": clip_id}), encoding="utf-8")

        _title, _brief, tags = LANE_CAMPAIGN_TEXT.get(lane_vocab, LANE_CAMPAIGN_TEXT["music"])
        payload: dict[str, Any] = {
            "id": clip_id,
            "campaign_id": cid,
            "source_sha256": source_sha256 or "",
            "path": str(mp4),
            "duration_s": 28.0,
            "score": float(score),
            "best_platform": platform,
            "originality": list(originality if originality is not None else LAYERS_1),
            "caption_preset": caption_preset,
            "card_style": card_style,
            # A distinct hook line per clip (an account never repeats a hook it already posted).
            "caption_text": f"Nobody expected how this conversation ended number{n} variant{n}",
            "hashtags": list(tags),
            "title": "Nobody expected this ending",
        }
        if include_phash_key:
            payload["phash"] = phash
        if include_segments_key:
            payload["segments"] = segments

        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                clip_id,
                cid,
                source_sha256,
                str(mp4),
                json.dumps(payload, allow_nan=True),
                float(score),
                status,
                created_at,
            ),
        )
        self.conn.commit()
        return clip_id, mp4, sidecar

    def add_post(
        self,
        clip_id: str,
        *,
        account_id: str = "ig1",
        platform: str = "instagram",
        status: str = "published",
        posted_at: str | None = iso(NOW - timedelta(hours=24)),
        mark_clip_posted: bool = True,
    ) -> int:
        n = self._next()
        if mark_clip_posted:
            self.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
        cur = self.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, "
            "post_url, post_id, verified_public, short_confirmed, posted_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                clip_id,
                account_id,
                platform,
                f"idem-{n:05d}-{clip_id}",
                status,
                f"https://example.test/{platform}/{n}" if status == "published" else None,
                f"P{n}" if status == "published" else None,
                1 if status == "published" else 0,
                1 if status == "published" else 0,
                posted_at,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def seed_prior_post(
        self,
        label: str,
        *,
        account_id: str = "ig1",
        platform: str = "instagram",
        status: str = "published",
        hours_ago: float = 24.0,
        phash: Any = HASH_FAR_1,
        source_sha256: str = SRC_B,
        segments: Any = None,
        caption_preset: str = "bold",
        card_style: str = "a",
        originality: list[str] | None = None,
        cid: str = "cr-main",
        lane_vocab: str = "music",
    ) -> str:
        segs = segments if segments is not None else [{"start": 100.0, "end": 140.0}]
        clip_id, _, _ = self.add_clip(
            label,
            cid=cid,
            source_sha256=source_sha256,
            phash=phash,
            segments=segs,
            caption_preset=caption_preset,
            card_style=card_style,
            originality=originality or LAYERS_1,
            platform=platform,
            status="posted",
            lane_vocab=lane_vocab,
        )
        self.add_post(
            clip_id,
            account_id=account_id,
            platform=platform,
            status=status,
            posted_at=iso(NOW - timedelta(hours=hours_ago)),
            mark_clip_posted=True,
        )
        return clip_id

    def clip_status(self, clip_id: str) -> str:
        row = self.conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()
        assert row is not None
        return str(row[0])

    def reset_clips_and_posts(self) -> None:
        self.conn.execute("DELETE FROM posts")
        self.conn.execute("DELETE FROM clips")
        self.conn.commit()

    def scan(self, account_id: str = "ig1", *, mark: bool = False):
        return loop.scan_clips(
            self.conn,
            self.acct(account_id),
            NOW,
            None,
            set(ACTIVE_PLATFORMS),
            mark=mark,
        )

    def pick(self, account_id: str = "ig1", *, mark: bool = False) -> str | None:
        picked = loop.pick_clip(
            self.conn,
            self.acct(account_id),
            NOW,
            None,
            set(ACTIVE_PLATFORMS),
            mark=mark,
        )
        return _picked_id(picked)


@contextmanager
def _make_world(
    accounts: list[dict[str, Any]] | None = None,
    *,
    default_campaign_lane: str | None = "music",
    settings_extra: dict[str, Any] | None = None,
):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home = root / "home"
        data_dir = root / "data"
        repo_dir = root / "publikclip"
        pk_home = root / "pk_home"
        for d in (home, data_dir, repo_dir, pk_home):
            d.mkdir(parents=True, exist_ok=True)

        acct_list = accounts or [
            {"id": "ig1", "platform": "instagram", "niche": "podcasts"},
            {"id": "ig2", "platform": "instagram", "niche": "podcasts"},
            {"id": "yt1", "platform": "youtube", "niche": "podcasts"},
        ]
        cfg_accounts = [
            {
                "id": a["id"],
                "platform": a["platform"],
                "niche": a.get("niche", "podcasts"),
                "created_at": a.get("created_at", iso(CREATED)),
                "profile_dir": f"profiles/{a['id']}",
                "active_hours": [0, 23],
                "active": a.get("active", True),
            }
            for a in acct_list
        ]
        cfg_settings = {
            "timezone": "UTC",
            "data_dir": str(data_dir),
            "publikclip_repo": str(repo_dir),
            "publikclip_home": str(pk_home),
        }
        if settings_extra:
            cfg_settings.update(settings_extra)

        (home / "accounts.yaml").write_text(
            json.dumps({"settings": cfg_settings, "accounts": cfg_accounts}),
            encoding="utf-8",
        )
        cfg = config.load(home)
        cfg.ensure_dirs()
        conn = db.connect(cfg)
        try:
            world = _GapWorld(root, cfg, conn)
            if default_campaign_lane is not None:
                world.add_campaign("cr-main", lane=default_campaign_lane)
            yield world
        finally:
            conn.close()


# ====================================================================================================
# Requirement 1: Consecutive-post caption and card style rotation without starving the account
# ====================================================================================================
@pytest.mark.parametrize(
    "prior_posts,diff_caption,diff_card",
    [
        (1, "hormozi", "a"),
        (1, "bold", "b"),
        (1, "hormozi", "b"),
        (5, "hormozi", "a"),
        (5, "bold", "b"),
        (5, "hormozi", "b"),
    ],
)
def test_req01_rotates_to_highest_ranked_clip_when_caption_or_card_differs(
    prior_posts: int,
    diff_caption: str,
    diff_card: str,
) -> None:
    with _make_world() as w:
        for i in range(prior_posts):
            w.seed_prior_post(
                f"prev-{i}",
                hours_ago=120.0 - i * 12.0,
                phash=_distinct_hash(f"req01-prev-{i}"),
                caption_preset="bold" if i == prior_posts - 1 else "minimal",
                card_style="a" if i == prior_posts - 1 else "c",
            )
        same_top, _, _ = w.add_clip(
            "same-top",
            phash=_distinct_hash("req01-same-top"),
            score=96.0,
            originality=LAYERS_2,
            caption_preset="bold",
            card_style="a",
        )
        diff_best, _, _ = w.add_clip(
            "diff-best",
            phash=_distinct_hash("req01-diff-best"),
            score=84.0,
            originality=LAYERS_2,
            caption_preset=diff_caption,
            card_style=diff_card,
        )
        diff_lower, _, _ = w.add_clip(
            "diff-lower",
            phash=_distinct_hash("req01-diff-lower"),
            score=71.0,
            originality=LAYERS_2,
            caption_preset="karaoke-pop",
            card_style="z",
        )
        assert same_top != diff_best != diff_lower
        assert w.pick("ig1") == diff_best


@pytest.mark.parametrize("prior_posts", [1, 5])
def test_req01_repeats_style_without_starving_when_all_candidates_match_previous_post(
    prior_posts: int,
) -> None:
    with _make_world() as w:
        for i in range(prior_posts):
            w.seed_prior_post(
                f"prev-{i}",
                hours_ago=100.0 - i * 10.0,
                phash=_distinct_hash(f"req01-starve-prev-{i}"),
                caption_preset="bold",
                card_style="a",
            )
        best_repeat, _, _ = w.add_clip(
            "repeat-high",
            phash=_distinct_hash("req01-repeat-high"),
            score=91.0,
            originality=LAYERS_2,
            caption_preset="bold",
            card_style="a",
        )
        lower_repeat, _, _ = w.add_clip(
            "repeat-low",
            phash=_distinct_hash("req01-repeat-low"),
            score=73.0,
            originality=LAYERS_2,
            caption_preset="bold",
            card_style="a",
        )
        picked = w.pick("ig1")
        assert picked is not None
        assert picked == best_repeat
        assert picked != lower_repeat


def test_req01_rotation_checks_only_latest_post_on_same_account() -> None:
    with _make_world() as w:
        # Another account's latest post must not rotate ig1 away from ("bold", "a") when ig1 has no post.
        w.seed_prior_post(
            "other-acct",
            account_id="ig2",
            hours_ago=12.0,
            phash=_distinct_hash("req01-other-acct"),
            caption_preset="bold",
            card_style="a",
        )
        c_bold, _, _ = w.add_clip(
            "bold-high",
            phash=_distinct_hash("req01-bold-high"),
            score=95.0,
            originality=LAYERS_2,
            caption_preset="bold",
            card_style="a",
        )
        w.add_clip(
            "alt-low",
            phash=_distinct_hash("req01-alt-low"),
            score=80.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        assert w.pick("ig1") == c_bold

        # Once ig1 has two posts (older ("hormozi", "b"), latest ("bold", "a")), ("hormozi", "b") is eligible.
        w.seed_prior_post(
            "ig1-older",
            account_id="ig1",
            hours_ago=48.0,
            phash=_distinct_hash("req01-ig1-older"),
            caption_preset="hormozi",
            card_style="b",
        )
        w.seed_prior_post(
            "ig1-latest",
            account_id="ig1",
            hours_ago=24.0,
            phash=_distinct_hash("req01-ig1-latest"),
            caption_preset="bold",
            card_style="a",
        )
        c_hormozi, _, _ = w.add_clip(
            "hormozi-mid",
            phash=_distinct_hash("req01-hormozi-mid"),
            score=86.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        assert w.pick("ig1") == c_hormozi


# ====================================================================================================
# Requirement 2: First-five-posts originality priority preserved under consecutive-post style rotation
# ====================================================================================================
@pytest.mark.parametrize(
    "counted_statuses,extra_uncounted",
    [
        (["published"], []),
        (["unknown"], []),
        (["lost"], []),
        (["published", "published"], []),
        (["published", "unknown", "lost"], []),
        (["published", "published", "unknown", "lost"], []),
        (["published", "published", "unknown", "lost"], ["failed", "failed_safe", "pending"]),
    ],
)
def test_req02_fewer_than_five_counted_posts_never_trades_originality_for_style_rotation(
    counted_statuses: list[str],
    extra_uncounted: list[str],
) -> None:
    assert 1 <= len(counted_statuses) < 5
    with _make_world() as w:
        all_statuses = extra_uncounted + counted_statuses
        for idx, st_name in enumerate(all_statuses):
            is_last = idx == len(all_statuses) - 1
            w.seed_prior_post(
                f"p-{idx}-{st_name}",
                status=st_name,
                hours_ago=200.0 - idx * 10.0,
                phash=_distinct_hash(f"req02-a-{idx}"),
                caption_preset="bold" if is_last else "minimal",
                card_style="a" if is_last else "z",
            )
        most_orig_same_style, _, _ = w.add_clip(
            "most-orig-same-style",
            phash=_distinct_hash("req02-a-orig3"),
            score=62.0,
            originality=LAYERS_3,
            caption_preset="bold",
            card_style="a",
        )
        w.add_clip(
            "two-layers-diff-style",
            phash=_distinct_hash("req02-a-orig2"),
            score=99.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        w.add_clip(
            "one-layer-diff-style",
            phash=_distinct_hash("req02-a-orig1"),
            score=97.0,
            originality=LAYERS_1,
            caption_preset="beast",
            card_style="c",
        )
        assert w.pick("ig1") == most_orig_same_style


@pytest.mark.parametrize("fifth_status", ["published", "unknown", "lost"])
def test_req02_exact_boundary_four_vs_five_counted_posts_for_each_counted_status(
    fifth_status: str,
) -> None:
    with _make_world() as w:
        for i in range(4):
            w.seed_prior_post(
                f"p-{i}",
                status="published",
                hours_ago=150.0 - i * 15.0,
                phash=_distinct_hash(f"req02-b-{i}"),
                caption_preset="bold",
                card_style="a",
            )
        most_orig_same_style, _, _ = w.add_clip(
            "orig3-same",
            phash=_distinct_hash("req02-b-orig3"),
            score=92.0,
            originality=LAYERS_3,
            caption_preset="bold",
            card_style="a",
        )
        less_orig_diff_style, _, _ = w.add_clip(
            "orig1-diff",
            phash=_distinct_hash("req02-b-orig1"),
            score=80.0,
            originality=LAYERS_1,
            caption_preset="hormozi",
            card_style="b",
        )
        # At 4 counted posts (< 5): originality wins over style rotation.
        assert w.pick("ig1") == most_orig_same_style

        # Add the 5th counted post (published, unknown, or lost): now count == 5, so style rotation wins.
        w.seed_prior_post(
            "p-fifth",
            status=fifth_status,
            hours_ago=24.0,
            phash=_distinct_hash("req02-b-fifth"),
            caption_preset="bold",
            card_style="a",
        )
        assert w.pick("ig1") == less_orig_diff_style


@pytest.mark.parametrize(
    "prior_count,diff_caption,diff_card",
    [
        (1, "hormozi", "a"),
        (1, "bold", "b"),
        (4, "hormozi", "b"),
    ],
)
def test_req02_style_rotation_breaks_ties_among_max_originality_during_first_five_posts(
    prior_count: int,
    diff_caption: str,
    diff_card: str,
) -> None:
    with _make_world() as w:
        for i in range(prior_count):
            w.seed_prior_post(
                f"p-{i}",
                status="published",
                hours_ago=120.0 - i * 15.0,
                phash=_distinct_hash(f"req02-c-{i}"),
                caption_preset="bold",
                card_style="a",
            )
        w.add_clip(
            "tied-max-same-style",
            phash=_distinct_hash("req02-c-same"),
            score=95.0,
            originality=LAYERS_3,
            caption_preset="bold",
            card_style="a",
        )
        tied_max_diff_style, _, _ = w.add_clip(
            "tied-max-diff-style",
            phash=_distinct_hash("req02-c-diff"),
            score=72.0,
            originality=LAYERS_3,
            caption_preset=diff_caption,
            card_style=diff_card,
        )
        w.add_clip(
            "fewer-layers-top-score",
            phash=_distinct_hash("req02-c-fewer"),
            score=99.0,
            originality=LAYERS_2,
            caption_preset="beast",
            card_style="z",
        )
        assert w.pick("ig1") == tied_max_diff_style


# ====================================================================================================
# Requirement 3: Niche-assigned accounts prefer their own niche over general fallback campaigns
# ====================================================================================================
@pytest.mark.parametrize("lane", ["gaming", "sports", "music"])
@pytest.mark.parametrize("prior_posts", [0, 6])
def test_req03_niche_account_prefers_own_lane_over_higher_scoring_more_original_general_clip(
    lane: str,
    prior_posts: int,
) -> None:
    accounts = [{"id": "ig_lane", "platform": "instagram", "niche": lane}]
    with _make_world(accounts, default_campaign_lane=None) as w:
        own_cid = w.add_campaign("cr-own", lane=lane)
        gen_cid = w.add_campaign("cr-gen", lane="general")

        own_camp = db.get_campaign(w.conn, own_cid)
        gen_camp = db.get_campaign(w.conn, gen_cid)
        assert niche.account_lane(w.acct("ig_lane").niche) == lane
        assert niche.campaign_lane(own_camp) == lane
        assert niche.campaign_lane(gen_camp) == "general"

        for i in range(prior_posts):
            w.seed_prior_post(
                f"hist-{i}",
                account_id="ig_lane",
                cid=own_cid,
                hours_ago=200.0 - i * 12.0,
                phash=_distinct_hash(f"req03-hist-{i}"),
                caption_preset="bold",
                card_style="a",
                lane_vocab=lane,
            )

        gen_clip, _, _ = w.add_clip(
            "general-superior",
            cid=gen_cid,
            source_sha256=SRC_B,
            phash="aaaa1111bbbb2222",
            score=99.0,
            originality=LAYERS_3,
            caption_preset="hormozi",
            card_style="b",
            lane_vocab="general",
        )
        own_clip, _, _ = w.add_clip(
            "own-modest",
            cid=own_cid,
            source_sha256=SRC_A,
            phash="cccc3333dddd4444",
            score=52.0,
            originality=LAYERS_1,
            caption_preset="bold",
            card_style="a",
            lane_vocab=lane,
        )
        assert gen_clip != own_clip
        assert w.pick("ig_lane") == own_clip


@pytest.mark.parametrize("lane", ["gaming", "sports", "music"])
def test_req03_niche_account_falls_back_to_general_when_no_own_niche_clip_is_eligible(
    lane: str,
) -> None:
    accounts = [{"id": "ig_lane", "platform": "instagram", "niche": lane}]
    with _make_world(accounts, default_campaign_lane=None) as w:
        own_cid = w.add_campaign("cr-own", lane=lane)
        gen_cid = w.add_campaign("cr-gen", lane="general")

        # Own-niche clip is already excluded, so zero own-niche clips are eligible.
        w.add_clip(
            "own-excluded",
            cid=own_cid,
            source_sha256=SRC_A,
            phash="1111aaaa2222bbbb",
            score=90.0,
            status="excluded",
            lane_vocab=lane,
        )
        gen_clip, _, _ = w.add_clip(
            "general-fallback",
            cid=gen_cid,
            source_sha256=SRC_B,
            phash="3333cccc4444dddd",
            score=65.0,
            originality=LAYERS_1,
            lane_vocab="general",
        )
        assert w.pick("ig_lane") == gen_clip


# ====================================================================================================
# Requirement 4: Zero-length candidate segments do not crash the posting scan
# ====================================================================================================
@pytest.mark.parametrize(
    "zero_segments,bit_dist",
    [
        ([{"start": 0.0, "end": 0.0}], 0),
        ([{"start": 25.5, "end": 25.5}], 0),
        ([{"start": 120.0, "end": 120.0}], 0),
        ([{"start": 5.0, "end": 5.0}, {"start": 30.0, "end": 30.0}], 0),
        ([{"start": 25.5, "end": 25.5}], 6),
    ],
)
def test_req04_zero_length_candidate_segments_excluded_as_duplicate_without_crashing(
    zero_segments: list[dict[str, float]],
    bit_dist: int,
) -> None:
    cand_hash = _flip_bits(HASH_BASE, list(range(bit_dist)))
    assert _bit_distance(HASH_BASE, cand_hash) == bit_dist <= loop.PHASH_MAX_DISTANCE

    with _make_world() as w:
        w.seed_prior_post(
            "posted",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=SEG_POSTED,
        )
        zero_cid, _, _ = w.add_clip(
            "zero-len",
            source_sha256=SRC_A,
            phash=cand_hash,
            segments=zero_segments,
        )
        cands_ro, stats_ro = w.scan("ig1", mark=False)
        assert _cand_ids(cands_ro) == []
        assert stats_ro["duplicate"] == 1
        assert w.clip_status(zero_cid) == "ready"

        cands_rw, stats_rw = w.scan("ig1", mark=True)
        assert _cand_ids(cands_rw) == []
        assert stats_rw["duplicate"] == 1
        assert w.clip_status(zero_cid) == "excluded"


def test_req04_positive_disjoint_segment_contrasts_with_zero_length_and_posted_zero_length() -> None:
    # Positive non-overlapping segment on both sides -> allowed through.
    with _make_world() as w:
        w.seed_prior_post("posted-pos", source_sha256=SRC_A, phash=HASH_BASE, segments=SEG_POSTED)
        pos_cid, _, _ = w.add_clip(
            "tiny-pos",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=[{"start": 25.5, "end": 25.625}],
        )
        cands, stats = w.scan("ig1", mark=True)
        assert _cand_ids(cands) == [pos_cid]
        assert stats["ready"] == 1
        assert stats["duplicate"] == 0

    # Symmetric zero-length on the posted clip -> also treated as absent and excludes candidate.
    with _make_world() as w:
        w.seed_prior_post(
            "posted-zero",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=[{"start": 25.5, "end": 25.5}],
        )
        cand_cid, _, _ = w.add_clip(
            "cand-pos",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=[SEG_DISJOINT],
        )
        cands2, stats2 = w.scan("ig1", mark=True)
        assert _cand_ids(cands2) == []
        assert stats2["duplicate"] == 1
        assert w.clip_status(cand_cid) == "excluded"


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(
    timestamps=st.lists(
        st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=4,
    ),
    bit_flips=st.lists(st.integers(min_value=0, max_value=63), min_size=0, max_size=6, unique=True),
    mark=st.booleans(),
)
def test_req04_property_zero_length_segments_never_raise_or_escape_exclusion(
    timestamps: list[float],
    bit_flips: list[int],
    mark: bool,
) -> None:
    zero_segs = [{"start": t, "end": t} for t in timestamps]
    cand_hash = _flip_bits(HASH_BASE, bit_flips)
    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=SEG_POSTED)
        cid, _, _ = w.add_clip("cand", source_sha256=SRC_A, phash=cand_hash, segments=zero_segs)
        cands, stats = w.scan("ig1", mark=mark)
        assert cid not in _cand_ids(cands)
        assert stats["duplicate"] == 1
        assert w.clip_status(cid) == ("excluded" if mark else "ready")


# ====================================================================================================
# Requirement 5: Non-string perceptual hashes in clip metadata neither crash nor match posted clips
# ====================================================================================================
@pytest.mark.parametrize(
    "bad_phash",
    [
        1,
        987654321,
        int(HASH_BASE, 16),
        0,
        -7,
        42.5,
        True,
        False,
        [HASH_BASE],
        list(HASH_BASE),
        [1, 2, 3],
        [],
        {"phash": HASH_BASE},
        {},
        None,
    ],
    ids=[
        "pos_int_1",
        "pos_int_large",
        "pos_int_matching_hex64",
        "zero_int",
        "neg_int",
        "float_val",
        "bool_true",
        "bool_false",
        "nonempty_list_hex_str",
        "nonempty_list_16_hex_chars",
        "nonempty_list_ints",
        "empty_list",
        "nonempty_dict",
        "empty_dict",
        "null",
    ],
)
def test_req05_non_string_phash_neither_crashes_nor_matches_posted_clip(bad_phash: Any) -> None:
    with _make_world() as w:
        w.seed_prior_post("posted-hex", source_sha256=SRC_B, phash=HASH_BASE, segments=SEG_POSTED)
        cand_id, _, _ = w.add_clip(
            "non-str-phash",
            source_sha256=SRC_A,
            phash=bad_phash,
            segments=[SEG_DISJOINT],
        )
        cands_ro, stats_ro = w.scan("ig1", mark=False)
        assert _cand_ids(cands_ro) == [cand_id]
        assert stats_ro["ready"] == 1
        assert stats_ro["duplicate"] == 0

        cands_rw, stats_rw = w.scan("ig1", mark=True)
        assert _cand_ids(cands_rw) == [cand_id]
        assert stats_rw["ready"] == 1
        assert stats_rw["duplicate"] == 0
        assert w.clip_status(cand_id) == "ready"


@pytest.mark.parametrize("shared_non_str", [123456, [HASH_BASE], True])
def test_req05_non_string_phash_never_matches_even_identical_non_string_posted_phash(
    shared_non_str: Any,
) -> None:
    with _make_world() as w:
        w.seed_prior_post("posted-nonstr", source_sha256=SRC_B, phash=shared_non_str, segments=SEG_POSTED)
        cand_id, _, _ = w.add_clip(
            "cand-nonstr",
            source_sha256=SRC_A,
            phash=shared_non_str,
            segments=[SEG_DISJOINT],
        )
        cands, stats = w.scan("ig1", mark=True)
        assert _cand_ids(cands) == [cand_id]
        assert stats["ready"] == 1
        assert stats["duplicate"] == 0
        assert w.clip_status(cand_id) == "ready"


_NON_STRING_JSON_ST: st.SearchStrategy[Any] = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-(1 << 64), max_value=1 << 64),
        st.floats(allow_nan=False, allow_infinity=False),
    ),
    lambda children: st.one_of(
        st.lists(children, min_size=0, max_size=5),
        st.lists(st.sampled_from(list("0123456789abcdef")), min_size=1, max_size=16),
        st.dictionaries(st.text(min_size=0, max_size=8), children, max_size=4),
    ),
    max_leaves=8,
)


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(
    non_str_phash=_NON_STRING_JSON_ST,
    posted_val=st.integers(min_value=0, max_value=(1 << 64) - 1),
    same_source=st.booleans(),
    mark=st.booleans(),
)
def test_req05_property_non_string_phashes_never_raise_or_match(
    non_str_phash: Any,
    posted_val: int,
    same_source: bool,
    mark: bool,
) -> None:
    assert not isinstance(non_str_phash, str)
    posted_hex = f"{posted_val:016x}"
    with _make_world() as w:
        w.seed_prior_post(
            "posted",
            source_sha256=SRC_A if same_source else SRC_B,
            phash=posted_hex,
            segments=SEG_POSTED,
        )
        cid, _, _ = w.add_clip(
            "cand",
            source_sha256=SRC_A,
            phash=non_str_phash,
            segments=SEG_POSTED,
        )
        cands, stats = w.scan("ig1", mark=mark)
        assert _cand_ids(cands) == [cid]
        assert stats["ready"] == 1
        assert stats["duplicate"] == 0
        assert w.clip_status(cid) == "ready"


# ====================================================================================================
# Requirement 6: Malformed segment containers and entries neither crash nor bypass duplicate exclusion
# ====================================================================================================
@pytest.mark.parametrize(
    "malformed_segments",
    [
        None,
        0,
        42,
        -7,
        3.25,
        True,
        False,
        "10.0-35.0",
        {"start": 10.0, "end": 35.0},
        [None],
        [42],
        ["10-35"],
        [SEG_DISJOINT, None],
        [SEG_DISJOINT, 42],
        [{"end": 35.0}],
        [SEG_DISJOINT, {"end": 60.0}],
        [{"start": 10.0}],
        [SEG_DISJOINT, {"start": 50.0}],
        [{}],
        [SEG_DISJOINT, {}],
        [{"start": None, "end": 35.0}],
        [SEG_DISJOINT, {"start": None, "end": 60.0}],
        [{"start": "not-a-number", "end": 35.0}],
        [SEG_DISJOINT, {"start": "not-a-number", "end": 60.0}],
        [{"start": "", "end": 35.0}],
        [SEG_DISJOINT, {"start": [10.0], "end": 60.0}],
        [{"start": {}, "end": 35.0}],
        [{"start": 10.0, "end": None}],
        [SEG_DISJOINT, {"start": 50.0, "end": None}],
        [{"start": 10.0, "end": "not-a-number"}],
        [SEG_DISJOINT, {"start": 50.0, "end": "not-a-number"}],
        [{"start": 10.0, "end": ""}],
        [SEG_DISJOINT, {"start": 50.0, "end": [60.0]}],
        [{"start": 10.0, "end": {}}],
    ],
    ids=[
        "null",
        "int_zero",
        "int_pos",
        "int_neg",
        "float_num",
        "bool_true",
        "bool_false",
        "string_container",
        "dict_container",
        "list_null_entry",
        "list_int_entry",
        "list_str_entry",
        "valid_then_null_entry",
        "valid_then_int_entry",
        "missing_start_first",
        "missing_start_after_valid",
        "missing_end_first",
        "missing_end_after_valid",
        "empty_dict_first",
        "empty_dict_after_valid",
        "null_start_first",
        "null_start_after_valid",
        "str_start_first",
        "str_start_after_valid",
        "empty_str_start_first",
        "list_start_after_valid",
        "dict_start_first",
        "null_end_first",
        "null_end_after_valid",
        "str_end_first",
        "str_end_after_valid",
        "empty_str_end_first",
        "list_end_after_valid",
        "dict_end_first",
    ],
)
def test_req06_malformed_segments_container_or_entry_treated_as_absent_and_excluded(
    malformed_segments: Any,
) -> None:
    cand_hash = _flip_bits(HASH_BASE, [0, 3, 9])  # distance 3 <= PHASH_MAX_DISTANCE
    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=SEG_POSTED)
        cid, _, _ = w.add_clip(
            "malformed",
            source_sha256=SRC_A,
            phash=cand_hash,
            segments=malformed_segments,
        )
        cands, stats = w.scan("ig1", mark=True)
        assert _cand_ids(cands) == []
        assert stats["duplicate"] == 1
        assert w.clip_status(cid) == "excluded"


_NON_NUMERIC_BOUND_ST = st.one_of(
    st.none(),
    st.sampled_from(["", "abc", "10s", "null", "undefined", "1,5"]),
    st.lists(st.integers(0, 50), max_size=2),
    st.dictionaries(st.text(max_size=4), st.integers(0, 50), max_size=2),
)

_MALFORMED_SEG_ENTRY_ST = st.one_of(
    st.none(),
    st.integers(-50, 50),
    st.booleans(),
    st.text(max_size=8),
    st.just({}),
    st.fixed_dictionaries({"start": st.floats(0.0, 40.0, allow_nan=False, allow_infinity=False)}),
    st.fixed_dictionaries({"end": st.floats(10.0, 50.0, allow_nan=False, allow_infinity=False)}),
    st.fixed_dictionaries(
        {"start": _NON_NUMERIC_BOUND_ST, "end": st.floats(10.0, 50.0, allow_nan=False, allow_infinity=False)}
    ),
    st.fixed_dictionaries(
        {"start": st.floats(0.0, 40.0, allow_nan=False, allow_infinity=False), "end": _NON_NUMERIC_BOUND_ST}
    ),
)

_MALFORMED_SEGMENTS_ST = st.one_of(
    st.none(),
    st.integers(-100, 100),
    st.floats(allow_nan=False, allow_infinity=False),
    st.booleans(),
    st.text(max_size=12),
    st.just({"start": 10.0, "end": 35.0}),
    st.tuples(
        st.lists(st.sampled_from([SEG_DISJOINT, SEG_DISJOINT_2]), min_size=0, max_size=2),
        _MALFORMED_SEG_ENTRY_ST,
        st.lists(st.sampled_from([SEG_DISJOINT, SEG_DISJOINT_2]), min_size=0, max_size=2),
    ).map(lambda parts: [*parts[0], parts[1], *parts[2]]),
)


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(
    bad_segments=_MALFORMED_SEGMENTS_ST,
    bit_flips=st.lists(st.integers(min_value=0, max_value=63), min_size=0, max_size=6, unique=True),
    mark=st.booleans(),
)
def test_req06_property_malformed_segments_never_raise_or_escape_exclusion(
    bad_segments: Any,
    bit_flips: list[int],
    mark: bool,
) -> None:
    cand_hash = _flip_bits(HASH_BASE, bit_flips)
    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=SEG_POSTED)
        cid, _, _ = w.add_clip("cand", source_sha256=SRC_A, phash=cand_hash, segments=bad_segments)
        cands, stats = w.scan("ig1", mark=mark)
        assert cid not in _cand_ids(cands)
        assert stats["duplicate"] == 1
        assert w.clip_status(cid) == ("excluded" if mark else "ready")


# ====================================================================================================
# Requirement 7: Held excluded clips with unreadable hold and creation timestamps stay protected
# ====================================================================================================
@pytest.mark.parametrize(
    "hold_raw",
    [
        json.dumps({"reason": "manual hold", "by": "cli"}),
        json.dumps({"reason": "manual hold", "ts": None}),
        json.dumps({"reason": "manual hold", "ts": ""}),
        json.dumps({"reason": "manual hold", "ts": "   "}),
        json.dumps({"reason": "manual hold", "ts": "not-a-timestamp"}),
        "{corrupt-json",
        "",
    ],
    ids=[
        "missing_ts_key",
        "null_ts",
        "empty_ts",
        "blank_ts",
        "unparseable_ts",
        "corrupt_json",
        "empty_kv_value",
    ],
)
@pytest.mark.parametrize(
    "clip_created_at",
    ["", None, "   ", "not-a-valid-date"],
    ids=["empty_created", "null_created", "blank_created", "unparseable_created"],
)
def test_req07_held_excluded_clip_with_unreadable_hold_and_creation_timestamps_stays_on_disk(
    hold_raw: str,
    clip_created_at: str | None,
) -> None:
    with _make_world() as w:
        held_id, held_mp4, held_side = w.add_clip(
            "held",
            status="excluded",
            created_at=clip_created_at,
            own_file=True,
            with_sidecar=True,
        )
        unheld_id, unheld_mp4, unheld_side = w.add_clip(
            "unheld",
            status="excluded",
            created_at=clip_created_at,
            own_file=True,
            with_sidecar=True,
        )
        db.kv_set(w.conn, f"clip_hold:{held_id}", hold_raw)

        res = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res["errors"] == []
        assert held_mp4.exists() and held_side.exists()
        assert held_mp4.resolve() not in _resolved_set(res["deleted"])
        assert held_side.resolve() not in _resolved_set(res["deleted"])
        assert not unheld_mp4.exists() and not unheld_side.exists()
        assert unheld_id != held_id


# ====================================================================================================
# Requirement 8: Published post rows with missing or malformed timestamps do not abort janitor cleanup
# ====================================================================================================
@pytest.mark.parametrize(
    "bad_posted_at",
    [None, "", "   ", "not-a-timestamp", "2026-99-99T99:99:99+00:00"],
    ids=["null", "empty", "blank", "garbage", "invalid_calendar_date"],
)
def test_req08_posted_clip_with_only_unreadable_published_timestamps_kept_without_aborting_sweep(
    bad_posted_at: str | None,
) -> None:
    with _make_world() as w:
        # Spendable clip BEFORE the unreadable-timestamp clip.
        expired_before, exp_before_mp4, exp_before_side = w.add_clip(
            "expired-before",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        w.add_post(expired_before, status="published", posted_at=iso(NOW - timedelta(hours=10)))

        # Posted clip with ONLY an unreadable published timestamp.
        unreadable_id, unreadable_mp4, unreadable_side = w.add_clip(
            "unreadable-post",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        w.add_post(unreadable_id, status="published", posted_at=bad_posted_at)

        # Spendable clips AFTER the unreadable-timestamp clip.
        expired_after, exp_after_mp4, exp_after_side = w.add_clip(
            "expired-after",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        w.add_post(expired_after, status="published", posted_at=iso(NOW - timedelta(hours=9)))
        _, excl_mp4, excl_side = w.add_clip(
            "excluded-after",
            status="excluded",
            own_file=True,
            with_sidecar=True,
        )

        res = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res["errors"] == []
        assert unreadable_mp4.exists() and unreadable_side.exists()
        assert not exp_before_mp4.exists() and not exp_before_side.exists()
        assert not exp_after_mp4.exists() and not exp_after_side.exists()
        assert not excl_mp4.exists() and not excl_side.exists()


@pytest.mark.parametrize("bad_posted_at", [None, "", "not-a-timestamp"])
@pytest.mark.parametrize("bad_first", [True, False], ids=["bad_then_expired", "expired_then_bad"])
def test_req08_posted_clip_with_unreadable_and_expired_published_timestamp_is_deleted(
    bad_posted_at: str | None,
    bad_first: bool,
) -> None:
    with _make_world() as w:
        clip_id, mp4, side = w.add_clip(
            "mixed-posts",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        expired_ts = iso(NOW - timedelta(hours=8))
        if bad_first:
            w.add_post(clip_id, status="published", posted_at=bad_posted_at)
            w.add_post(clip_id, status="published", posted_at=expired_ts)
        else:
            w.add_post(clip_id, status="published", posted_at=expired_ts)
            w.add_post(clip_id, status="published", posted_at=bad_posted_at)

        res = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res["errors"] == []
        assert not mp4.exists() and not side.exists()


# ====================================================================================================
# Requirement 9: Inverted or non-finite segment bounds cannot let same-source duplicates escape
# ====================================================================================================
@pytest.mark.parametrize(
    "invalid_segments",
    [
        [{"start": 20.0, "end": 10.0}],
        [{"start": 10.0001, "end": 10.0}],
        [SEG_DISJOINT, {"start": 50.0, "end": 40.0}],
        [{"start": 50.0, "end": 40.0}, SEG_DISJOINT],
        [{"start": float("nan"), "end": 35.0}],
        [SEG_DISJOINT, {"start": float("nan"), "end": 60.0}],
        [{"start": 10.0, "end": float("nan")}],
        [SEG_DISJOINT, {"start": 50.0, "end": float("nan")}],
        [{"start": float("nan"), "end": float("nan")}],
        [{"start": float("-inf"), "end": 35.0}],
        [SEG_DISJOINT, {"start": float("-inf"), "end": 35.0}],
        [{"start": 200.0, "end": float("inf")}],
        [SEG_DISJOINT, {"start": 200.0, "end": float("inf")}],
        [{"start": float("-inf"), "end": float("inf")}],
        [{"start": float("inf"), "end": float("inf")}],
        [{"start": float("-inf"), "end": float("-inf")}],
    ],
    ids=[
        "inverted_only",
        "inverted_epsilon",
        "valid_then_inverted",
        "inverted_then_valid",
        "nan_start_only",
        "valid_then_nan_start",
        "nan_end_only",
        "valid_then_nan_end",
        "both_nan",
        "neginf_start_disjoint_from_posted",
        "valid_then_neginf_start",
        "posinf_end_disjoint_from_posted",
        "valid_then_posinf_end",
        "neginf_to_posinf",
        "posinf_to_posinf",
        "neginf_to_neginf",
    ],
)
def test_req09_inverted_or_nonfinite_segments_reject_entire_list_and_exclude_duplicate(
    invalid_segments: list[dict[str, float]],
) -> None:
    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=SEG_POSTED)
        cid, _, _ = w.add_clip(
            "bad-bounds",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=invalid_segments,
        )
        cands, stats = w.scan("ig1", mark=True)
        assert _cand_ids(cands) == []
        assert stats["duplicate"] == 1
        assert w.clip_status(cid) == "excluded"


def _parse_valid_segments(raw: Any) -> list[tuple[float, float]] | None:
    if not isinstance(raw, list):
        return None
    out: list[tuple[float, float]] = []
    for item in raw:
        if not isinstance(item, dict) or "start" not in item or "end" not in item:
            return None
        try:
            s = float(item["start"])
            e = float(item["end"])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(s) and math.isfinite(e)) or s > e:
            return None
        if e > s:
            out.append((s, e))
    return out if out else None


def _spec_same_source_exempt(raw_a: Any, raw_b: Any) -> bool:
    va = _parse_valid_segments(raw_a)
    vb = _parse_valid_segments(raw_b)
    if not va or not vb:
        return False
    len_a = sum(e - s for s, e in va)
    len_b = sum(e - s for s, e in vb)
    shorter = min(len_a, len_b)
    if shorter <= 0.0:
        return False
    overlap = 0.0
    for sa, ea in va:
        for sb, eb in vb:
            ov = min(ea, eb) - max(sa, sb)
            if ov > 0.0:
                overlap += ov
    return (overlap / shorter) <= loop.PHASH_SAME_SOURCE_MAX_OVERLAP


_ODD_BOUND_SEGMENT_ST = st.one_of(
    st.tuples(
        st.floats(min_value=-500.0, max_value=500.0, allow_nan=False, allow_infinity=False),
        st.floats(min_value=0.125, max_value=100.0, allow_nan=False, allow_infinity=False),
    ).map(lambda t: {"start": t[0] + t[1], "end": t[0]}),
    st.sampled_from(
        [
            {"start": float("nan"), "end": 35.0},
            {"start": 10.0, "end": float("nan")},
            {"start": float("nan"), "end": float("nan")},
            {"start": float("-inf"), "end": 35.0},
            {"start": 200.0, "end": float("inf")},
            {"start": float("-inf"), "end": float("inf")},
            {"start": float("inf"), "end": 250.0},
            {"start": 10.0, "end": float("-inf")},
        ]
    ),
)

_MIXED_ARBITRARY_SEGMENTS_ST = st.one_of(
    _MALFORMED_SEGMENTS_ST,
    st.tuples(
        st.lists(st.sampled_from([SEG_DISJOINT, SEG_DISJOINT_2]), min_size=0, max_size=2),
        _ODD_BOUND_SEGMENT_ST,
        st.lists(st.sampled_from([SEG_DISJOINT, SEG_DISJOINT_2]), min_size=0, max_size=2),
    ).map(lambda parts: [*parts[0], parts[1], *parts[2]]),
    st.lists(
        st.integers(min_value=0, max_value=180).flatmap(
            lambda s_u: st.integers(min_value=0, max_value=40).map(
                lambda d_u: {"start": s_u * UNIT, "end": (s_u + d_u) * UNIT}
            )
        ),
        min_size=0,
        max_size=4,
    ),
)


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(
    cand_segments=_MIXED_ARBITRARY_SEGMENTS_ST,
    bit_flips=st.lists(st.integers(min_value=0, max_value=63), min_size=0, max_size=6, unique=True),
    mark=st.booleans(),
)
def test_req09_property_scan_never_raises_or_lets_same_source_match_through_unless_valid_and_within_overlap(
    cand_segments: Any,
    bit_flips: list[int],
    mark: bool,
) -> None:
    cand_hash = _flip_bits(HASH_BASE, bit_flips)
    posted_segs = [{"start": 12.0, "end": 22.0}]  # 10s window at [12, 22]
    expected_exempt = _spec_same_source_exempt(posted_segs, cand_segments)

    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=posted_segs)
        cid, _, _ = w.add_clip("cand", source_sha256=SRC_A, phash=cand_hash, segments=cand_segments)
        cands, stats = w.scan("ig1", mark=mark)
        let_through = cid in _cand_ids(cands)

        assert let_through == expected_exempt
        if expected_exempt:
            assert stats["ready"] == 1
            assert stats["duplicate"] == 0
            assert w.clip_status(cid) == "ready"
        else:
            assert stats["ready"] == 0
            assert stats["duplicate"] == 1
            assert w.clip_status(cid) == ("excluded" if mark else "ready")


# ====================================================================================================
# Requirement 10: Multi-post clip retention is measured from the most recent published post
# ====================================================================================================
@pytest.mark.parametrize("insertion_order", ["oldest_first", "newest_first"])
def test_req10_multi_post_clip_retention_measured_from_most_recent_published_post(
    insertion_order: str,
) -> None:
    with _make_world() as w:
        assert w.cfg.clip_retention_h == 6.0
        clip_id, mp4, side = w.add_clip(
            "multi-post",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        older_ts = iso(NOW - timedelta(hours=12))  # > 6h ago
        newer_ts = iso(NOW - timedelta(hours=2))   # < 6h ago

        if insertion_order == "oldest_first":
            w.add_post(clip_id, account_id="ig1", status="published", posted_at=older_ts)
            w.add_post(clip_id, account_id="yt1", platform="youtube", status="published", posted_at=newer_ts)
        else:
            w.add_post(clip_id, account_id="yt1", platform="youtube", status="published", posted_at=newer_ts)
            w.add_post(clip_id, account_id="ig1", status="published", posted_at=older_ts)

        # At NOW (latest post is 2h old, earliest is 12h old): kept.
        res_keep = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res_keep["errors"] == []
        assert mp4.exists() and side.exists()

        # At NOW + 4h (latest post is exactly 6h old): still kept.
        res_edge = janitor.sweep(w.conn, w.cfg, now=NOW + timedelta(hours=4))
        assert res_edge["errors"] == []
        assert mp4.exists() and side.exists()

        # At NOW + 4h + 1s (latest post is 6h00m01s old): deleted.
        res_del = janitor.sweep(w.conn, w.cfg, now=NOW + timedelta(hours=4, seconds=1))
        assert res_del["errors"] == []
        assert not mp4.exists() and not side.exists()


# ====================================================================================================
# Requirement 11: Clip retention honours settings dictionary overrides and falls back to six hours
# ====================================================================================================
@pytest.mark.parametrize(
    "settings_override,kept_age_h,deleted_age_h",
    [
        (2.0, 1.5, 3.0),
        (24.0, 10.0, 25.0),
    ],
    ids=["shorter_2h_override", "longer_24h_override"],
)
def test_req11_settings_dict_override_applies_when_attribute_remains_at_default(
    settings_override: float,
    kept_age_h: float,
    deleted_age_h: float,
) -> None:
    with _make_world() as w:
        assert w.cfg.clip_retention_h == 6.0
        w.cfg.settings["clip_retention_h"] = settings_override
        assert w.cfg.clip_retention_h == 6.0

        kept_id, kept_mp4, kept_side = w.add_clip("kept", status="posted", own_file=True, with_sidecar=True)
        w.add_post(kept_id, status="published", posted_at=iso(NOW - timedelta(hours=kept_age_h)))

        del_id, del_mp4, del_side = w.add_clip("deleted", status="posted", own_file=True, with_sidecar=True)
        w.add_post(del_id, status="published", posted_at=iso(NOW - timedelta(hours=deleted_age_h)))

        res = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res["errors"] == []
        assert kept_mp4.exists() and kept_side.exists()
        assert not del_mp4.exists() and not del_side.exists()


@pytest.mark.parametrize(
    "attr_val,settings_val",
    [
        (None, {}),
        (None, None),
        (None, {"clip_retention_h": None}),
        ("", {"clip_retention_h": ""}),
        ("not-a-number", {"clip_retention_h": "still-not-a-number"}),
        ([], {"clip_retention_h": {}}),
    ],
    ids=[
        "none_attr_empty_settings",
        "none_attr_none_settings",
        "none_attr_none_key",
        "empty_str_both",
        "non_numeric_str_both",
        "container_both",
    ],
)
def test_req11_missing_or_invalid_retention_falls_back_to_six_hours(
    attr_val: Any,
    settings_val: Any,
) -> None:
    with _make_world() as w:
        w.cfg.clip_retention_h = attr_val
        w.cfg.settings = settings_val

        c_55, mp4_55, side_55 = w.add_clip("age-5h30m", status="posted", own_file=True, with_sidecar=True)
        w.add_post(c_55, status="published", posted_at=iso(NOW - timedelta(hours=5, minutes=30)))

        c_65, mp4_65, side_65 = w.add_clip("age-6h30m", status="posted", own_file=True, with_sidecar=True)
        w.add_post(c_65, status="published", posted_at=iso(NOW - timedelta(hours=6, minutes=30)))

        res = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res["errors"] == []
        assert mp4_55.exists() and side_55.exists()
        assert not mp4_65.exists() and not side_65.exists()


# ====================================================================================================
# Requirement 12: Perceptual hashes at seven-bit distance are neither duplicates nor look-alikes
# ====================================================================================================
@pytest.mark.parametrize(
    "seven_bits,six_bits",
    [
        ((0, 1, 2, 3, 4, 5, 6), (0, 1, 2, 3, 4, 5)),
        ((57, 58, 59, 60, 61, 62, 63), (58, 59, 60, 61, 62, 63)),
        ((0, 9, 18, 27, 36, 45, 54), (0, 9, 18, 27, 36, 45)),
    ],
    ids=["low_bits", "high_bits", "spread_bits"],
)
def test_req12_seven_bit_distance_stays_ready_while_six_bit_distance_is_excluded(
    seven_bits: tuple[int, ...],
    six_bits: tuple[int, ...],
) -> None:
    h_7 = _flip_bits(HASH_BASE, seven_bits)
    h_6 = _flip_bits(HASH_BASE, six_bits)
    assert _bit_distance(HASH_BASE, h_7) == 7
    assert _bit_distance(HASH_BASE, h_6) == 6

    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_B, phash=HASH_BASE, segments=SEG_POSTED)
        cid_7, _, _ = w.add_clip("dist-7", source_sha256=SRC_A, phash=h_7, segments=[SEG_DISJOINT])
        cid_6, _, _ = w.add_clip("dist-6", source_sha256=SRC_C, phash=h_6, segments=[SEG_DISJOINT])

        cands, stats = w.scan("ig1", mark=True)
        assert _cand_ids(cands) == [cid_7]
        assert stats["ready"] == 1
        assert stats["duplicate"] == 1
        assert w.clip_status(cid_7) == "ready"
        assert w.clip_status(cid_6) == "excluded"


@pytest.mark.parametrize(
    "bit_indices,expected_deferred",
    [
        ((0, 1, 2, 3, 4, 5, 6), False),
        ((0, 9, 18, 27, 36, 45, 54), False),
        ((0, 1, 2, 3, 4, 5), True),
        ((0, 9, 18, 27, 36, 45), True),
    ],
    ids=["7bit_low_not_deferred", "7bit_spread_not_deferred", "6bit_low_deferred", "6bit_spread_deferred"],
)
def test_req12_seven_bit_distance_not_deferred_as_lookalike_while_six_bit_is_deferred(
    bit_indices: tuple[int, ...],
    expected_deferred: bool,
) -> None:
    cand_hash = _flip_bits(HASH_BASE, bit_indices)
    assert _bit_distance(HASH_BASE, cand_hash) == len(bit_indices)

    with _make_world() as w:
        w.seed_prior_post(
            "recent",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=SEG_POSTED,
            caption_preset="bold",
            card_style="a",
        )
        high_id, _, _ = w.add_clip(
            "high",
            source_sha256=SRC_A,
            phash=cand_hash,
            segments=[SEG_DISJOINT],
            score=93.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        low_id, _, _ = w.add_clip(
            "low-distant",
            source_sha256=SRC_A,
            phash=HASH_FAR_2,
            segments=[SEG_DISJOINT_2],
            score=61.0,
            originality=LAYERS_2,
            caption_preset="minimal",
            card_style="c",
        )
        assert w.pick("ig1") == (low_id if expected_deferred else high_id)


# ====================================================================================================
# Requirement 13: Zero-length segments alongside valid non-overlapping segments keep clip eligible
# ====================================================================================================
@pytest.mark.parametrize(
    "cand_segments,expect_ready",
    [
        ([{"start": 0.0, "end": 0.0}, {"start": 10.0, "end": 35.0}], True),
        ([{"start": 10.0, "end": 35.0}, {"start": 120.0, "end": 120.0}], True),
        ([{"start": 5.0, "end": 5.0}, {"start": 84.0, "end": 104.0}], True),       # exact 4 / 20 == 0.2
        ([{"start": 5.0, "end": 5.0}, {"start": 84.125, "end": 104.125}], False),  # 4.125 / 20 == 0.20625 > 0.2
    ],
    ids=[
        "zero_before_disjoint",
        "zero_inside_posted_after_disjoint",
        "zero_plus_exact_0_20_overlap",
        "zero_plus_above_0_20_overlap",
    ],
)
def test_req13_zero_length_alongside_valid_segment_preserves_valid_windows_and_overlap_threshold(
    cand_segments: list[dict[str, float]],
    expect_ready: bool,
) -> None:
    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=SEG_POSTED)
        cid, _, _ = w.add_clip(
            "cand",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=cand_segments,
        )
        cands, stats = w.scan("ig1", mark=True)
        if expect_ready:
            assert _cand_ids(cands) == [cid]
            assert stats["ready"] == 1
            assert stats["duplicate"] == 0
            assert w.clip_status(cid) == "ready"
        else:
            assert _cand_ids(cands) == []
            assert stats["ready"] == 0
            assert stats["duplicate"] == 1
            assert w.clip_status(cid) == "excluded"


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(
    cand_start_u=st.integers(min_value=0, max_value=240),
    cand_len_u=st.integers(min_value=8, max_value=160),
    zero_points_u=st.lists(st.integers(min_value=-80, max_value=400), min_size=1, max_size=3),
    insert_idx=st.integers(min_value=0, max_value=3),
    bit_flips=st.lists(st.integers(min_value=0, max_value=63), min_size=0, max_size=6, unique=True),
)
def test_req13_property_zero_length_alongside_valid_segments_preserves_overlap_rule(
    cand_start_u: int,
    cand_len_u: int,
    zero_points_u: list[int],
    insert_idx: int,
    bit_flips: list[int],
) -> None:
    posted_segs = [{"start": 80 * UNIT, "end": 160 * UNIT}]  # [10.0, 20.0], length 10.0s
    pos_seg = {"start": cand_start_u * UNIT, "end": (cand_start_u + cand_len_u) * UNIT}
    cand_segs: list[dict[str, float]] = [{"start": z * UNIT, "end": z * UNIT} for z in zero_points_u]
    pos = min(insert_idx, len(cand_segs))
    cand_segs.insert(pos, pos_seg)

    cand_hash = _flip_bits(HASH_BASE, bit_flips)
    expected_ready = _spec_same_source_exempt(posted_segs, cand_segs)

    with _make_world() as w:
        w.seed_prior_post("posted", source_sha256=SRC_A, phash=HASH_BASE, segments=posted_segs)
        cid, _, _ = w.add_clip("cand", source_sha256=SRC_A, phash=cand_hash, segments=cand_segs)
        cands, stats = w.scan("ig1", mark=False)
        assert (cid in _cand_ids(cands)) == expected_ready
        assert stats["duplicate"] == (0 if expected_ready else 1)


# ====================================================================================================
# Requirement 14: Recent-post look-alike window of one checks latest post; negative limits disable
# ====================================================================================================
def test_req14_lookalike_limit_of_one_defers_match_with_latest_post_but_not_older_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loop, "LOOKALIKE_RECENT_POSTS", 1)

    # Subcase A: candidate matches the single most recent post -> deferred behind non-lookalike.
    with _make_world() as w:
        w.seed_prior_post(
            "older",
            source_sha256=SRC_B,
            phash=HASH_FAR_1,
            hours_ago=48.0,
            caption_preset="bold",
            card_style="a",
        )
        w.seed_prior_post(
            "latest",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=SEG_POSTED,
            hours_ago=24.0,
            caption_preset="bold",
            card_style="a",
        )
        match_latest, _, _ = w.add_clip(
            "match-latest",
            source_sha256=SRC_A,
            phash=_flip_bits(HASH_BASE, [0, 2]),
            segments=[SEG_DISJOINT],
            score=95.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        non_match, _, _ = w.add_clip(
            "non-match",
            source_sha256=SRC_C,
            phash=HASH_FAR_2,
            segments=[SEG_DISJOINT_2],
            score=60.0,
            originality=LAYERS_2,
            caption_preset="minimal",
            card_style="c",
        )
        assert match_latest != non_match
        assert w.pick("ig1") == non_match

    # Subcase B: candidate matches ONLY the 2nd most recent post (outside window=1) -> NOT deferred.
    with _make_world() as w:
        w.seed_prior_post(
            "older",
            source_sha256=SRC_A,
            phash=HASH_FAR_1,
            segments=SEG_POSTED,
            hours_ago=48.0,
            caption_preset="bold",
            card_style="a",
        )
        w.seed_prior_post(
            "latest",
            source_sha256=SRC_B,
            phash=HASH_BASE,
            segments=SEG_POSTED,
            hours_ago=24.0,
            caption_preset="bold",
            card_style="a",
        )
        match_older, _, _ = w.add_clip(
            "match-older",
            source_sha256=SRC_A,
            phash=HASH_FAR_1,
            segments=[SEG_DISJOINT],
            score=95.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        w.add_clip(
            "non-match",
            source_sha256=SRC_C,
            phash=HASH_FAR_2,
            segments=[SEG_DISJOINT_2],
            score=60.0,
            originality=LAYERS_2,
            caption_preset="minimal",
            card_style="c",
        )
        assert w.pick("ig1") == match_older


@pytest.mark.parametrize("limit", [-1, -2, -10, 0])
def test_req14_negative_and_zero_lookalike_limits_disable_deferral(
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
) -> None:
    monkeypatch.setattr(loop, "LOOKALIKE_RECENT_POSTS", limit)
    with _make_world() as w:
        w.seed_prior_post(
            "older",
            source_sha256=SRC_A,
            phash=HASH_FAR_1,
            segments=SEG_POSTED,
            hours_ago=48.0,
            caption_preset="bold",
            card_style="a",
        )
        w.seed_prior_post(
            "latest",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=[{"start": 200.0, "end": 240.0}],
            hours_ago=24.0,
            caption_preset="bold",
            card_style="a",
        )
        top_lookalike, _, _ = w.add_clip(
            "top-lookalike",
            source_sha256=SRC_A,
            phash=HASH_BASE,
            segments=[SEG_DISJOINT],
            score=96.0,
            originality=LAYERS_2,
            caption_preset="hormozi",
            card_style="b",
        )
        w.add_clip(
            "lower-distinct",
            source_sha256=SRC_C,
            phash=HASH_FAR_3,
            segments=[SEG_DISJOINT_2],
            score=62.0,
            originality=LAYERS_2,
            caption_preset="minimal",
            card_style="c",
        )
        assert w.pick("ig1") == top_lookalike


# ====================================================================================================
# Requirement 15: Posted clips at the exact retention boundary are still retained
# ====================================================================================================
@pytest.mark.parametrize("retention_h", [1.0, 6.0, 24.0])
def test_req15_posted_clip_at_exact_retention_boundary_is_kept_and_strictly_older_is_deleted(
    retention_h: float,
) -> None:
    with _make_world(settings_extra={"clip_retention_h": retention_h}) as w:
        assert w.cfg.clip_retention_h == retention_h
        ret_delta = timedelta(hours=retention_h)

        exact_id, exact_mp4, exact_side = w.add_clip(
            "exact-boundary",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        w.add_post(exact_id, status="published", posted_at=iso(NOW - ret_delta))

        over_us_id, over_us_mp4, over_us_side = w.add_clip(
            "one-us-over",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        w.add_post(
            over_us_id,
            status="published",
            posted_at=iso(NOW - ret_delta - timedelta(microseconds=1)),
        )

        over_s_id, over_s_mp4, over_s_side = w.add_clip(
            "one-sec-over",
            status="posted",
            own_file=True,
            with_sidecar=True,
        )
        w.add_post(
            over_s_id,
            status="published",
            posted_at=iso(NOW - ret_delta - timedelta(seconds=1)),
        )

        res = janitor.sweep(w.conn, w.cfg, now=NOW)
        assert res["errors"] == []
        deleted_set = _resolved_set(res["deleted"])

        assert exact_mp4.exists() and exact_side.exists()
        assert exact_mp4.resolve() not in deleted_set
        assert exact_side.resolve() not in deleted_set

        assert not over_us_mp4.exists() and not over_us_side.exists()
        assert over_us_mp4.resolve() in deleted_set

        assert not over_s_mp4.exists() and not over_s_side.exists()
        assert over_s_mp4.resolve() in deleted_set

        # Advancing clock by 1 microsecond makes elapsed age strictly exceed retention -> now deleted.
        res_after = janitor.sweep(w.conn, w.cfg, now=NOW + timedelta(microseconds=1))
        assert res_after["errors"] == []
        assert not exact_mp4.exists() and not exact_side.exists()
