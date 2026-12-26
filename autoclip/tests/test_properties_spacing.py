"""Property tests for look-alike clip spacing on one account (ROUND-SPEC.md).

Covers catalogue items L1, L2, L3, L4, and L5.
Written against ROUND-SPEC.md and spec-space.md without reading autoclip/src.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile

from hypothesis import assume, given, settings, strategies as st

from autoclip import config, db, loop
from autoclip.types import Campaign
from conftest import iso, make_campaign
from nichekit import campaign as make_niche_campaign

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CREATED = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
FAR_END = iso(NOW + timedelta(days=30))
ACTIVE_PLATFORMS = {"instagram", "youtube"}

SRC_SHARED = "a" * 64
SRC_OTHER = "b" * 64

COUNTING_POST_STATUSES = ("published", "unknown", "lost", "pending")
NON_COUNTING_POST_STATUSES = ("failed", "failed_safe", "blocked", "posting", "pending_verify")
ALL_POST_STATUSES = COUNTING_POST_STATUSES + NON_COUNTING_POST_STATUSES

LAYERS_NONE: list[str] = []
LAYERS_ONE = ["context_card"]
LAYERS_TWO = ["storyline_edit", "context_card"]
LAYERS_THREE = ["storyline_edit", "context_card", "voiceover"]


def _cand_records(cands) -> list:
    out = []
    for item in cands:
        seq = item if isinstance(item, (tuple, list)) else (item,)
        rec = next(x for x in seq if hasattr(x, "campaign_id") and hasattr(x, "id"))
        out.append(rec)
    return out


def _picked_id(picked) -> str | None:
    if picked is None:
        return None
    seq = picked if isinstance(picked, (tuple, list)) else (picked,)
    rec = next((x for x in seq if hasattr(x, "campaign_id") and hasattr(x, "id")), None)
    return str(rec.id) if rec is not None else None


def _pick_with_rule_off(conn, acct) -> str | None:
    saved = loop.LOOKALIKE_RECENT_POSTS
    loop.LOOKALIKE_RECENT_POSTS = 0
    try:
        return _picked_id(loop.pick_clip(conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False))
    finally:
        loop.LOOKALIKE_RECENT_POSTS = saved


def _hex_bit_distance(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


class _SpacingWorld:
    def __init__(self, root: Path, cfg, conn, pod_camp: Campaign, game_camp: Campaign) -> None:
        self.root = root
        self.cfg = cfg
        self.conn = conn
        self.pod_camp = pod_camp
        self.game_camp = game_camp
        self._seq = 0
        self._slot = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def next_disjoint_segments(self) -> list[dict]:
        self._slot += 1
        start = float(self._slot * 100)
        return [{"start": start, "end": start + 30.0}]

    def acct(self, account_id: str):
        return next(a for a in self.cfg.accounts if a.id == account_id)

    def add_clip(
        self,
        name: str,
        *,
        campaign_id: str | None = None,
        source_sha256: str = SRC_SHARED,
        phash: str | None = "0" * 16,
        segments: list[dict] | None = None,
        score: float = 80.0,
        originality: list[str] | None = None,
        platform: str = "instagram",
        status: str = "ready",
        create_file: bool = True,
    ) -> str:
        n = self._next()
        cid = campaign_id or self.pod_camp.id
        clip_id = f"c-{n:03d}-{name}"
        mp4 = self.root / f"{clip_id}.mp4"
        if create_file:
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
        if source_sha256:
            src_path = self.root / f"src-{source_sha256[:12]}.mp4"
            if not src_path.exists():
                src_path.write_bytes(b"SOURCE")
            self.conn.execute(
                "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                (source_sha256, cid, str(src_path), iso(NOW - timedelta(days=10))),
            )
        real_segs = self.next_disjoint_segments() if segments is None else list(segments)
        payload: dict = {
            "id": clip_id,
            "campaign_id": cid,
            "source_sha256": source_sha256,
            "path": str(mp4),
            "duration_s": 30.0,
            "score": float(score),
            "best_platform": platform,
            "originality": list(LAYERS_ONE if originality is None else originality),
            "caption_preset": "bold",
            "card_style": "a",
            "caption_text": "He quit a six figure job for this one idea",
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"],
            "title": "He quit a six figure job",
            "segments": real_segs,
        }
        if phash is not None:
            payload["phash"] = phash
        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                clip_id,
                cid,
                source_sha256,
                str(mp4),
                json.dumps(payload),
                float(score),
                status,
                iso(NOW - timedelta(hours=12)),
            ),
        )
        self.conn.commit()
        return clip_id

    def seed_post(
        self,
        name: str,
        *,
        account_id: str = "ig1",
        platform: str = "instagram",
        status: str = "published",
        phash: str | None = "0" * 16,
        hours_ago: float = 48.0,
    ) -> tuple[str, list[dict]]:
        segs = self.next_disjoint_segments()
        clip_id = self.add_clip(
            f"post-{name}",
            source_sha256=SRC_SHARED,
            phash=phash,
            segments=segs,
            platform=platform,
            status="posted",
        )
        n = self._next()
        when = NOW - timedelta(hours=hours_ago)
        url = (
            f"https://www.instagram.com/reel/P{n}/"
            if (status == "published" and platform == "instagram")
            else (f"https://www.youtube.com/shorts/P{n}" if status == "published" else None)
        )
        self.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                clip_id,
                account_id,
                platform,
                f"k-{clip_id}-{n}",
                status,
                url,
                f"P{n}" if status == "published" else None,
                1 if status == "published" else 0,
                1 if status == "published" else 0,
                iso(when),
            ),
        )
        self.conn.commit()
        return clip_id, segs


@contextmanager
def _make_spacing_world():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        (home / "accounts.yaml").write_text(
            json.dumps(
                {
                    "settings": {
                        "timezone": "UTC",
                        "data_dir": str(root / "data"),
                        "publikclip_repo": str(root / "repo"),
                        "publikclip_home": str(root / "pkhome"),
                    },
                    "accounts": [
                        {
                            "id": "ig1",
                            "platform": "instagram",
                            "niche": "podcasts",
                            "created_at": iso(CREATED),
                            "profile_dir": "profiles/ig1",
                            "active_hours": [0, 23],
                        },
                        {
                            "id": "ig2",
                            "platform": "instagram",
                            "niche": "podcasts",
                            "created_at": iso(CREATED),
                            "profile_dir": "profiles/ig2",
                            "active_hours": [0, 23],
                        },
                        {
                            "id": "yt1",
                            "platform": "youtube",
                            "niche": "podcasts",
                            "created_at": iso(CREATED),
                            "profile_dir": "profiles/yt1",
                            "active_hours": [0, 23],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        cfg = config.load(home)
        conn = db.connect(cfg)
        try:
            pod_camp = make_campaign(
                id="cr-pod",
                url="https://www.contentrewards.example/c/cr-pod",
                title="Clip the Daily Podcast",
                platforms=["instagram", "youtube"],
                cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                ends_at=FAR_END,
            )
            game_camp = make_niche_campaign(
                "play3",
                80.0,
                platforms=["instagram", "youtube"],
                ends_at=FAR_END,
            )
            db.save_campaign(conn, pod_camp, status="joined")
            db.save_campaign(conn, game_camp, status="joined")
            yield _SpacingWorld(root, cfg, conn, pod_camp, game_camp)
        finally:
            conn.close()


# ----------------------------------------------------------------------------------------------------------
# Strategies: 0..6 posts and 3..8 candidate clips with random hashes, scores, originality, and eligibility
# ----------------------------------------------------------------------------------------------------------
@st.composite
def _hex64_st(draw) -> str:
    val = draw(st.integers(min_value=0, max_value=(1 << 64) - 1))
    raw = f"{val:016x}"
    return raw.upper() if draw(st.booleans()) else raw


def _flip_bits(hex_hash: str, bits: list[int], upper: bool = False) -> str:
    val = int(hex_hash, 16)
    for b in bits:
        val ^= 1 << b
    out = f"{val:016x}"
    return out.upper() if upper else out


@st.composite
def _post_spec_st(draw) -> dict:
    has_hash = draw(st.sampled_from([True, True, True, False]))
    ph = draw(_hex64_st()) if has_hash else draw(st.sampled_from(["", None]))
    status = draw(st.sampled_from(ALL_POST_STATUSES))
    return {"status": status, "phash": ph}


@st.composite
def _clip_spec_st(draw, post_hashes: list[str]) -> dict:
    non_empty_post_hashes = [h for h in post_hashes if h]
    hash_mode = draw(st.sampled_from(["near_post", "boundary_post", "far_random", "empty"]))
    if hash_mode in ("near_post", "boundary_post") and non_empty_post_hashes:
        anchor = draw(st.sampled_from(non_empty_post_hashes))
        dist = (
            draw(st.sampled_from([0, 1, loop.PHASH_MAX_DISTANCE - 1, loop.PHASH_MAX_DISTANCE]))
            if hash_mode == "near_post"
            else draw(st.sampled_from([loop.PHASH_MAX_DISTANCE, loop.PHASH_MAX_DISTANCE + 1, loop.PHASH_MAX_DISTANCE + 2]))
        )
        bits = draw(st.lists(st.integers(0, 63), unique=True, min_size=dist, max_size=dist))
        phash: str | None = _flip_bits(anchor, bits, upper=draw(st.booleans()))
    elif hash_mode == "empty":
        phash = draw(st.sampled_from(["", None]))
    else:
        phash = draw(_hex64_st())

    elig_kind = draw(
        st.sampled_from(
            [
                "eligible",
                "eligible",
                "eligible",
                "wrong_platform",
                "other_niche",
                "no_layer",
                "missing_file",
                "excluded_status",
                "diff_source_dup",
            ]
        )
    )
    score = draw(
        st.one_of(
            st.sampled_from([50.0, 60.0, 75.0, 80.0, 95.0]),
            st.floats(min_value=1.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        )
    )
    originality = draw(st.sampled_from([LAYERS_ONE, LAYERS_TWO, LAYERS_THREE]))
    return {
        "phash": phash,
        "elig_kind": elig_kind,
        "score": score,
        "originality": originality,
    }


@st.composite
def _account_scenario_st(draw, min_posts: int = 0, max_posts: int = 6) -> dict:
    acct_id = draw(st.sampled_from(["ig1", "yt1"]))
    posts = draw(st.lists(_post_spec_st(), min_size=min_posts, max_size=max_posts))
    sibling_posts = draw(st.lists(_post_spec_st(), min_size=0, max_size=2))
    post_hashes = [p["phash"] for p in posts if p["phash"]] + [p["phash"] for p in sibling_posts if p["phash"]]
    clips = draw(st.lists(_clip_spec_st(post_hashes), min_size=3, max_size=8))
    return {
        "acct_id": acct_id,
        "posts": posts,
        "sibling_posts": sibling_posts,
        "clips": clips,
    }


def _populate_scenario(w: _SpacingWorld, scenario: dict) -> tuple[str, str, list[str]]:
    """Seed posts (oldest to newest) and candidate clips; return (acct_id, platform, recent_counting_hashes)."""
    acct_id = scenario["acct_id"]
    platform = "instagram" if acct_id == "ig1" else "youtube"
    other_platform = "youtube" if platform == "instagram" else "instagram"
    sibling_acct = "ig2" if acct_id == "ig1" else "ig1"
    sibling_plat = "instagram"

    # Seed account posts with strictly decreasing hours_ago so the last item is the newest post.
    total_posts = len(scenario["posts"])
    counting_newest_first: list[str | None] = []
    for idx, p in enumerate(scenario["posts"]):
        hours_ago = float((total_posts - idx + 1) * 24)
        w.seed_post(
            f"acct-{idx}",
            account_id=acct_id,
            platform=platform,
            status=p["status"],
            phash=p["phash"],
            hours_ago=hours_ago,
        )
    for p in reversed(scenario["posts"]):
        if p["status"] in COUNTING_POST_STATUSES:
            counting_newest_first.append(p["phash"])

    recent_window = counting_newest_first[: loop.LOOKALIKE_RECENT_POSTS]
    recent_hashes = [h for h in recent_window if h]

    # Seed sibling account posts (must never count toward acct_id's look-alike window).
    for idx, sp in enumerate(scenario["sibling_posts"]):
        w.seed_post(
            f"sib-{idx}",
            account_id=sibling_acct,
            platform=sibling_plat,
            status=sp["status"],
            phash=sp["phash"],
            hours_ago=float((idx + 2) * 24),
        )

    # Seed 3..8 candidate clips with diverse eligibility.
    for idx, c in enumerate(scenario["clips"]):
        kind = c["elig_kind"]
        w.add_clip(
            f"cand-{idx}",
            campaign_id=w.game_camp.id if kind == "other_niche" else w.pod_camp.id,
            source_sha256=SRC_OTHER if kind == "diff_source_dup" else SRC_SHARED,
            phash=c["phash"],
            score=c["score"],
            originality=LAYERS_NONE if kind == "no_layer" else c["originality"],
            platform=other_platform if kind == "wrong_platform" else platform,
            status="excluded" if kind == "excluded_status" else "ready",
            create_file=(kind != "missing_file"),
        )

    return acct_id, platform, recent_hashes


def _is_spec_lookalike(phash: str | None, recent_hashes: list[str]) -> bool:
    if not phash:
        return False
    return any(_hex_bit_distance(phash, rh) <= loop.PHASH_MAX_DISTANCE for rh in recent_hashes)


# ==========================================================================================================
# L1, L2, L3, L4, L5: Look-alike spacing invariants
# ==========================================================================================================
@settings(max_examples=150, deadline=None, derandomize=True)
@given(scenario=_account_scenario_st(min_posts=0, max_posts=6))
def test_L1_pick_is_eligible_or_none(scenario: dict) -> None:
    with _make_spacing_world() as w:
        acct_id, _, _ = _populate_scenario(w, scenario)
        acct = w.acct(acct_id)

        cands, _ = loop.scan_clips(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        eligible_ids = {str(r.id) for r in _cand_records(cands)}
        picked_id = _picked_id(loop.pick_clip(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False))

        if not eligible_ids:
            assert picked_id is None
        else:
            assert picked_id in eligible_ids


@settings(max_examples=150, deadline=None, derandomize=True)
@given(scenario=_account_scenario_st(min_posts=0, max_posts=6))
def test_L2_non_lookalike_preferred_in_existing_order(scenario: dict) -> None:
    with _make_spacing_world() as w:
        acct_id, _, recent_hashes = _populate_scenario(w, scenario)
        acct = w.acct(acct_id)

        cands, _ = loop.scan_clips(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        eligible = _cand_records(cands)
        non_lookalike_ids = {
            str(r.id) for r in eligible if not _is_spec_lookalike(getattr(r, "phash", ""), recent_hashes)
        }
        assume(bool(non_lookalike_ids))

        picked_id = _picked_id(loop.pick_clip(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False))
        assert picked_id is not None
        assert picked_id in non_lookalike_ids

        # Restrict ready clips to non-look-alikes only and switch the rule off to observe the old order on them.
        for row_id, _ in w.conn.execute("SELECT id, status FROM clips WHERE status='ready'").fetchall():
            if str(row_id) not in non_lookalike_ids:
                w.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (row_id,))
        w.conn.commit()

        old_order_pick = _pick_with_rule_off(w.conn, acct)
        assert picked_id == old_order_pick


@st.composite
def _all_lookalike_scenario_st(draw) -> dict:
    acct_id = draw(st.sampled_from(["ig1", "yt1"]))
    # 1..6 posts on the account, at least one counting post with a valid hash in the last 3 counting posts.
    n_posts = draw(st.integers(min_value=1, max_value=6))
    posts = draw(st.lists(_post_spec_st(), min_size=n_posts, max_size=n_posts))
    anchor_hash = draw(_hex64_st())
    posts[-1] = {"status": draw(st.sampled_from(COUNTING_POST_STATUSES)), "phash": anchor_hash}

    counting_newest = [p["phash"] for p in reversed(posts) if p["status"] in COUNTING_POST_STATUSES]
    recent_hashes = [h for h in counting_newest[: loop.LOOKALIKE_RECENT_POSTS] if h]
    assert recent_hashes

    n_clips = draw(st.integers(min_value=3, max_value=8))
    clips: list[dict] = []
    for _ in range(n_clips):
        target = draw(st.sampled_from(recent_hashes))
        dist = draw(st.integers(min_value=0, max_value=loop.PHASH_MAX_DISTANCE))
        bits = draw(st.lists(st.integers(0, 63), unique=True, min_size=dist, max_size=dist))
        ph = _flip_bits(target, bits, upper=draw(st.booleans()))
        elig_kind = draw(
            st.sampled_from(
                ["eligible", "eligible", "eligible", "wrong_platform", "other_niche", "no_layer", "missing_file"]
            )
        )
        score = draw(
            st.one_of(
                st.sampled_from([40.0, 65.0, 80.0, 95.0]),
                st.floats(min_value=1.0, max_value=100.0, allow_nan=False, allow_infinity=False),
            )
        )
        originality = draw(st.sampled_from([LAYERS_ONE, LAYERS_TWO, LAYERS_THREE]))
        clips.append({"phash": ph, "elig_kind": elig_kind, "score": score, "originality": originality})

    return {"acct_id": acct_id, "posts": posts, "sibling_posts": [], "clips": clips}


@settings(max_examples=150, deadline=None, derandomize=True)
@given(scenario=_all_lookalike_scenario_st())
def test_L3_all_lookalikes_equals_rule_switched_off(scenario: dict) -> None:
    with _make_spacing_world() as w:
        acct_id, _, recent_hashes = _populate_scenario(w, scenario)
        acct = w.acct(acct_id)

        cands, _ = loop.scan_clips(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        eligible = _cand_records(cands)
        assert all(_is_spec_lookalike(getattr(r, "phash", ""), recent_hashes) for r in eligible)

        pick_on = _picked_id(loop.pick_clip(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False))
        pick_off = _pick_with_rule_off(w.conn, acct)
        assert pick_on == pick_off


@settings(max_examples=150, deadline=None, derandomize=True)
@given(scenario=_account_scenario_st(min_posts=0, max_posts=0))
def test_L4_no_posts_equals_rule_switched_off(scenario: dict) -> None:
    with _make_spacing_world() as w:
        acct_id, _, _ = _populate_scenario(w, scenario)
        acct = w.acct(acct_id)

        assert w.conn.execute("SELECT COUNT(*) FROM posts WHERE account_id=?", (acct_id,)).fetchone()[0] == 0

        pick_on = _picked_id(loop.pick_clip(w.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False))
        pick_off = _pick_with_rule_off(w.conn, acct)
        assert pick_on == pick_off


@settings(max_examples=150, deadline=None, derandomize=True)
@given(scenario=_account_scenario_st(min_posts=0, max_posts=6))
def test_L5_never_changes_clip_status(scenario: dict) -> None:
    # Check 1: read-only pick leaves every clip status untouched.
    with _make_spacing_world() as w_ro:
        acct_id, _, _ = _populate_scenario(w_ro, scenario)
        acct = w_ro.acct(acct_id)
        before_ro = [tuple(r) for r in w_ro.conn.execute("SELECT id, status FROM clips ORDER BY id").fetchall()]

        loop.pick_clip(w_ro.conn, acct, NOW, None, set(ACTIVE_PLATFORMS), mark=False)

        after_ro = [tuple(r) for r in w_ro.conn.execute("SELECT id, status FROM clips ORDER BY id").fetchall()]
        assert after_ro == before_ro

    # Check 2: under mark=True and post_stage(dry_run=True), the look-alike spacing rule itself never changes
    # any clip's status (every eligible clip, including skipped look-alikes, stays ready, and statuses match rule-off).
    with _make_spacing_world() as w_on, _make_spacing_world() as w_off:
        acct_id, _, _ = _populate_scenario(w_on, scenario)
        _populate_scenario(w_off, scenario)

        cands, _ = loop.scan_clips(w_on.conn, w_on.acct(acct_id), NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        eligible_ids = {str(r.id) for r in _cand_records(cands)}

        loop.pick_clip(w_on.conn, w_on.acct(acct_id), NOW, None, set(ACTIVE_PLATFORMS), mark=True)
        loop.post_stage(w_on.conn, w_on.cfg, now=NOW, account_id=acct_id, dry_run=True)

        saved = loop.LOOKALIKE_RECENT_POSTS
        loop.LOOKALIKE_RECENT_POSTS = 0
        try:
            loop.pick_clip(w_off.conn, w_off.acct(acct_id), NOW, None, set(ACTIVE_PLATFORMS), mark=True)
            loop.post_stage(w_off.conn, w_off.cfg, now=NOW, account_id=acct_id, dry_run=True)
        finally:
            loop.LOOKALIKE_RECENT_POSTS = saved

        statuses_on = dict(w_on.conn.execute("SELECT id, status FROM clips ORDER BY id").fetchall())
        statuses_off = dict(w_off.conn.execute("SELECT id, status FROM clips ORDER BY id").fetchall())
        assert statuses_on == statuses_off
        for cid in eligible_ids:
            assert statuses_on[cid] == "ready"
