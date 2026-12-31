"""Space out look-alike clips on one account (ROUND-SPEC.md).

Written strictly from ROUND-SPEC.md, INTERFACES.md, and existing test helpers (never reading autoclip/src).

Covers:
  Rule 1: When picking a clip for an account's post, eligible ready clips (everything passing every
      existing check, in the existing order of preference) are split into "look-alike" clips (hash
      within PHASH_MAX_DISTANCE of the hash of any of that account's last LOOKALIKE_RECENT_POSTS = 3
      posts with status published, unknown, lost or pending, newest first, by the posted clip's hash)
      and the rest.
  Rule 2: Pick is the best clip of the rest by the existing order; only when the rest is empty is the
      best look-alike picked. Nothing is excluded or marked: a look-alike stays ready and is picked
      later once other clips are posted in between or when nothing else is eligible.
  Rule 3: Clips or posts without a hash are never look-alikes.
  Rule 4: Read-only scans (dry run, status, buffer counting) report the same pick the real scan would
      make and change nothing. Counters and reason texts are unchanged.
  Expected: All five scenarios from ROUND-SPEC.md.

Assumptions where the spec leaves detail open (marked ASSUMPTION where used):
  * loop.LOOKALIKE_RECENT_POSTS is exposed as a module-level constant on autoclip.loop with value 3,
    alongside loop.PHASH_MAX_DISTANCE.
  * A recent post without a hash still occupies one of the account's last LOOKALIKE_RECENT_POSTS = 3
    post slots (Rule 1 defines the window over the account's last 3 posts with counting statuses;
    Rule 3 says a post without a hash never matches as a look-alike).
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import iso, make_campaign
from loopclock import FakeClock
from loopkit import install_post_spy, neutralize_stages, pick_campaign
from nichekit import GAMING_NICHE
from test_join_gate_nospeech import use_settings
from test_remote import NOW, Desk
from test_remote_visibility import MUSIC_NICHE, plan_of
from test_selfheal_loop import install_submit

ACTIVE = {"instagram", "youtube"}
BOTH = ["instagram", "youtube"]
FAR_END = iso(NOW + timedelta(days=30))
EM_DASH = chr(0x2014)

# Perceptual hashes: HASH_A / HASH_ZERO are base hashes; distinct hashes are far (> 20 bits apart).
HASH_ZERO = "0000000000000000"
HASH_A = "ab12cd34ef56ab12"
HASH_B = "55aa55aa55aa55aa"
HASH_C = "f0f0f0f00f0f0f0f"
HASH_D = "00ff00ffff00ff00"
HASH_E = "33cc33cccc33cc33"
HASH_F = "0f0ff0f0f0f00f0f"
HASH_G = "a5a55a5aa5a55a5a"

SRC_S = "a" * 64
SRC_S2 = "b" * 64
SRC_S3 = "c" * 64
SRC_T = "d" * 64

# Disjoint source segments so same-source clips with matching hashes pass the existing duplicate check.
SEG_1 = [{"start": 100.0, "end": 140.0}]
SEG_2 = [{"start": 200.0, "end": 240.0}]
SEG_3 = [{"start": 300.0, "end": 340.0}]
SEG_4 = [{"start": 400.0, "end": 440.0}]
SEG_OVERLAP = [{"start": 110.0, "end": 150.0}]

ONE_LAYER = ["context_card"]
TWO_LAYERS = ["storyline_edit", "context_card"]
THREE_LAYERS = ["storyline_edit", "context_card", "voiceover"]

COUNTING_STATUSES = ("published", "unknown", "lost", "pending")
NON_COUNTING_STATUSES = ("failed", "failed_safe", "blocked", "posting", "pending_verify")


def hex_at_distance(base_hex: str, bits: int) -> str:
    """Return a 16-char hex 64-bit hash at exact Hamming distance `bits` from `base_hex`."""
    val = int(base_hex, 16) ^ ((1 << bits) - 1)
    return f"{val:016x}"


def cand_records(cands) -> list:
    out = []
    for c in cands:
        rec = next(x for x in (c if isinstance(c, (tuple, list)) else (c,)) if hasattr(x, "campaign_id"))
        out.append(rec)
    return out


def cand_ids(cands) -> list[str]:
    return [str(r.id) for r in cand_records(cands)]


def picked_clip_id(picked) -> str | None:
    if picked is None:
        return None
    items = picked if isinstance(picked, (tuple, list)) else (picked,)
    for x in items:
        if x is not None and hasattr(x, "campaign_id") and hasattr(x, "id"):
            return str(x.id)
    return None


class SpacingWorld:
    """Fleet with two Instagram podcast accounts (ig1, ig2) and one YouTube podcast account (yt1)."""

    def __init__(self, env, desk, tmp_path: Path) -> None:
        self.env = env
        self.desk = desk
        self.tmp = tmp_path
        self._seq = 0
        self._sources: set[str] = set()
        self.campaign = self.add_campaign("cr-pod", "Clip the Daily Podcast")

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def add_campaign(
        self,
        cid: str,
        title: str,
        *,
        status: str = "joined",
        platforms=None,
        brief_text: str | None = None,
    ):
        plats = list(BOTH if platforms is None else platforms)
        kw = dict(
            id=cid,
            url=f"https://www.contentrewards.example/c/{cid}",
            title=title,
            platforms=plats,
            cpm_by_platform={p: 3.0 for p in plats},
            ends_at=FAR_END,
        )
        if brief_text is not None:
            kw["brief_text"] = brief_text
        c = make_campaign(**kw)
        pick_campaign(self.env, c, status=status)
        return c

    def ensure_source(self, sha: str, campaign_id: str = "cr-pod") -> str:
        if sha and sha not in self._sources:
            self._sources.add(sha)
            src_path = self.tmp / f"src-{sha[:12]}.mp4"
            if not src_path.exists():
                src_path.write_bytes(b"SOURCE-BYTES")
            self.env.conn.execute(
                "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                (sha, campaign_id, str(src_path), iso(NOW - timedelta(days=10))),
            )
            self.env.conn.commit()
        return sha

    def add_clip(
        self,
        name: str,
        *,
        source_sha256: str = SRC_S,
        phash: str | None = HASH_A,
        include_phash_key: bool = True,
        segments: list[dict] | None = None,
        status: str = "ready",
        platform: str = "instagram",
        score: float = 80.0,
        originality: list[str] | None = None,
        campaign_id: str = "cr-pod",
        create_file: bool = True,
    ) -> str:
        self.ensure_source(source_sha256, campaign_id=campaign_id)
        clip_id = f"clip-{self._next():04d}-{name}"
        path = self.tmp / f"{clip_id}.mp4"
        if create_file:
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        payload = {
            "id": clip_id,
            "campaign_id": campaign_id,
            "source_sha256": source_sha256,
            "path": str(path),
            "duration_s": 32.0,
            "score": float(score),
            "best_platform": platform,
            "originality": list(ONE_LAYER if originality is None else originality),
            "caption_preset": "bold",
            "card_style": "a",
            "caption_text": f"He quit a six figure job for this one idea number{self._seq} variant{self._seq}",
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"],
            "title": "He quit a six figure job",
        }
        if include_phash_key:
            payload["phash"] = phash
        if segments is not None:
            payload["segments"] = list(segments)
        self.env.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clip_id, campaign_id, source_sha256, str(path), json.dumps(payload),
             float(score), status, iso(NOW - timedelta(days=8))),
        )
        self.env.conn.commit()
        return clip_id

    def add_post(
        self,
        clip_id: str,
        *,
        account_id: str = "ig1",
        platform: str = "instagram",
        status: str = "published",
        hours_ago: float = 48.0,
    ) -> int:
        n = self._next()
        when = NOW - timedelta(hours=hours_ago)
        url = f"https://www.instagram.com/reel/P{n}/" if status == "published" else None
        pid = self.env.conn.execute(
            "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
            "verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (clip_id, account_id, platform, f"key-{clip_id}-{n}", status, url,
             f"P{n}" if status == "published" else None,
             1 if status == "published" else 0,
             1 if status == "published" else 0,
             iso(when)),
        ).lastrowid
        self.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
        self.env.conn.commit()
        return int(pid)

    def seed_post(
        self,
        name: str,
        *,
        account_id: str = "ig1",
        platform: str = "instagram",
        status: str = "published",
        hours_ago: float = 48.0,
        source_sha256: str = SRC_S,
        phash: str | None = HASH_A,
        include_phash_key: bool = True,
        segments: list[dict] | None = None,
    ) -> str:
        cid = self.add_clip(
            name,
            source_sha256=source_sha256,
            phash=phash,
            include_phash_key=include_phash_key,
            segments=SEG_1 if segments is None else segments,
            status="posted",
            platform=platform,
        )
        self.add_post(cid, account_id=account_id, platform=platform, status=status, hours_ago=hours_ago)
        return cid

    def acct(self, account_id: str = "ig1"):
        return next(a for a in self.env.cfg.accounts if a.id == account_id)

    def scan(self, account_id: str = "ig1", *, mark: bool = False, now=NOW):
        from autoclip import loop

        return loop.scan_clips(self.env.conn, self.acct(account_id), now, None, set(ACTIVE), mark=mark)

    def pick(self, account_id: str = "ig1", *, now=NOW) -> str | None:
        from autoclip import loop

        return picked_clip_id(loop.pick_clip(self.env.conn, self.acct(account_id), now, None, set(ACTIVE)))

    def dry_stage(self, account_id: str = "ig1", *, now=NOW) -> dict:
        from autoclip import loop

        out = loop.post_stage(self.env.conn, self.env.cfg, now=now, account_id=account_id, dry_run=True)
        assert out, f"post_stage returned nothing for {account_id}"
        return out[0]

    def tick(self, now=NOW) -> dict:
        return self.desk.tick(now=now)

    def clip_status(self, clip_id: str) -> str:
        return self.env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))[0][0]

    def clip_json(self, clip_id: str) -> dict:
        return json.loads(self.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])

    def clip_path(self, clip_id: str) -> Path:
        return Path(self.env.rows("SELECT path FROM clips WHERE id=?", (clip_id,))[0][0])

    def snapshot(self) -> dict:
        tables = ("clips", "posts", "submissions", "campaigns", "sources", "account_events")
        snap = {t: self.env.rows(f"SELECT * FROM {t} ORDER BY 1") for t in tables}
        snap["kv"] = self.env.rows("SELECT key, value FROM kv ORDER BY key")
        return snap


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def world(make_env, tmp_path, monkeypatch, public):
    public.result = False
    created = iso((NOW - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "ig2", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "yt1", "platform": "youtube", "niche": MUSIC_NICHE, "created_at": created},
    ]
    env = make_env(accounts)
    neutralize_stages(monkeypatch)
    return SpacingWorld(env, Desk(env, tmp_path, monkeypatch), tmp_path)


# ================================================================================================================
# Constant (Rule 1)
# ================================================================================================================
def test_rule1_lookalike_recent_posts_constant_is_3(loop):
    # ASSUMPTION: LOOKALIKE_RECENT_POSTS is exposed as a module-level constant on autoclip.loop.
    assert loop.LOOKALIKE_RECENT_POSTS == 3


# ================================================================================================================
# Spec Expected scenarios
# ================================================================================================================
def test_expected1_last_post_lookalike_deprioritized_and_stays_ready(world):
    """Expected 1: last post is A (hash H); ready B (hash H, score 95) and C (other hash, score 50) -> C picked."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == c
    dry = world.dry_stage("ig1")
    assert dry["action"] == "would_post" and str(dry["clip"]) == c, dry
    plan = plan_of(world.tick())["ig1"]
    assert plan["action"] == "would_post" and str(plan["clip"]) == c, plan

    # B is neither excluded nor marked
    assert world.clip_status(b) == "ready"
    assert not world.clip_json(b).get("exclude_reason")


def test_expected1_real_post_stage_uploads_non_lookalike_and_keeps_lookalike_ready(world, monkeypatch):
    """Expected 1 end to end: real post_stage uploads C and leaves B ready on disk and in DB."""
    from autoclip import loop

    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)
    loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=False)

    assert [str(call["video_path"]) for call in spy.calls] == [str(world.clip_path(c))]
    assert world.clip_status(b) == "ready"
    assert not world.clip_json(b).get("exclude_reason")
    assert world.clip_path(b).exists()


@pytest.mark.parametrize("ineligible_reason", [
    "wrong_niche",
    "wrong_platform",
    "no_layer",
    "missing_file",
    "excluded_status",
    "no_other_clip",
])
def test_expected2_ineligible_non_lookalike_falls_back_to_lookalike(world, ineligible_reason):
    """Expected 2: when C is ineligible for ig1 (or absent), the rest is empty and look-alike B is picked."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)

    if ineligible_reason == "wrong_niche":
        world.add_campaign(
            "cr-game",
            "Clip the Esports and Gaming Streams",
            platforms=BOTH,
            brief_text="Short highlights from gaming and esports streams: clutch plays and big wins.",
        )
        world.add_clip("c", campaign_id="cr-game", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)
    elif ineligible_reason == "wrong_platform":
        world.add_campaign("cr-yt-only", "Podcast YouTube Only", platforms=["youtube"])
        world.add_clip(
            "c",
            campaign_id="cr-yt-only",
            platform="youtube",
            source_sha256=SRC_T,
            phash=HASH_C,
            segments=SEG_1,
            score=50.0,
        )
    elif ineligible_reason == "no_layer":
        world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0, originality=[])
    elif ineligible_reason == "missing_file":
        world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0, create_file=False)
    elif ineligible_reason == "excluded_status":
        world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0, status="excluded")

    assert world.pick("ig1") == b
    dry = world.dry_stage("ig1")
    assert dry["action"] == "would_post" and str(dry["clip"]) == b, dry
    plan = plan_of(world.tick())["ig1"]
    assert plan["action"] == "would_post" and str(plan["clip"]) == b, plan


def test_expected3_after_three_other_posts_lookalike_is_picked_ahead_of_lower_score(world):
    """Expected 3: after three other posts on ig1, A is 4th most recent so B (higher score) is picked."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=120)
    world.seed_post("x1", account_id="ig1", source_sha256=SRC_T, phash=HASH_B, segments=SEG_1, hours_ago=96)
    world.seed_post("x2", account_id="ig1", source_sha256=SRC_T, phash=HASH_D, segments=SEG_2, hours_ago=72)
    world.seed_post("x3", account_id="ig1", source_sha256=SRC_T, phash=HASH_E, segments=SEG_3, hours_ago=48)

    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == b
    dry = world.dry_stage("ig1")
    assert dry["action"] == "would_post" and str(dry["clip"]) == b, dry
    plan = plan_of(world.tick())["ig1"]
    assert plan["action"] == "would_post" and str(plan["clip"]) == b, plan


def test_expected4_lookalike_of_another_account_same_platform_not_affected(world):
    """Expected 4 (same platform): ig2 posted A; ig1 is not affected and picks higher-scored B."""
    world.seed_post("a", account_id="ig2", platform="instagram", source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b
    assert str(plan_of(world.tick())["ig1"]["clip"]) == b


def test_expected4_lookalike_of_another_account_other_platform_not_affected(world):
    """Expected 4 (other platform): yt1 posted A; ig1 is not affected and picks higher-scored B."""
    world.seed_post("a", account_id="yt1", platform="youtube", source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S2, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b


def test_expected4_same_platform_account_that_posted_a_still_deprioritizes_b(world):
    """Expected 4 contrast: ig2 posted A while ig1 did not -> ig1 picks B, ig2 picks C."""
    world.seed_post("a", account_id="ig2", platform="instagram", source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert world.pick("ig2") == c
    plans = plan_of(world.tick())
    assert str(plans["ig1"]["clip"]) == b
    assert str(plans["ig2"]["clip"]) == c


def test_expected5_no_posts_yet_on_account_picks_by_existing_rules(world):
    """Expected 5: with zero posts on ig1, the pick follows the existing order (score and originality)."""
    b_score = world.add_clip("b-high", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1,
                             score=95.0, originality=ONE_LAYER)
    world.add_clip("c-low", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1,
                   score=50.0, originality=ONE_LAYER)
    assert world.pick("ig1") == b_score

    # Adding a clip with more originality layers wins under the existing first-5-posts rule
    d_orig = world.add_clip("d-orig", source_sha256=SRC_S2, phash=HASH_B, segments=SEG_1,
                            score=40.0, originality=TWO_LAYERS)
    assert world.pick("ig1") == d_orig
    assert str(world.dry_stage("ig1")["clip"]) == d_orig


# ================================================================================================================
# Rule 1: Exact window of 3 posts, ordering newest first, and PHASH_MAX_DISTANCE boundary
# ================================================================================================================
@pytest.mark.parametrize("other_posts_after_a", [0, 1, 2], ids=["1st_newest", "2nd_newest", "3rd_newest"])
def test_rule1_window_positions_1_2_3_all_treat_clip_as_lookalike(world, other_posts_after_a):
    """Window of exactly 3: A at 1st, 2nd, or 3rd most recent post still makes B a look-alike."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=120)
    other_hashes = [HASH_B, HASH_D]
    for idx in range(other_posts_after_a):
        world.seed_post(
            f"x{idx}",
            account_id="ig1",
            source_sha256=SRC_T,
            phash=other_hashes[idx],
            segments=[{"start": 10.0 + idx * 50.0, "end": 40.0 + idx * 50.0}],
            hours_ago=96 - idx * 24,
        )

    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == c
    assert str(world.dry_stage("ig1")["clip"]) == c
    assert world.clip_status(b) == "ready"


def test_rule1_any_of_last_three_posts_marks_matching_clip_as_lookalike(world):
    """Ready clips matching any of the last 3 posts' hashes are all in the look-alike group."""
    world.seed_post("a1", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=96)
    world.seed_post("a2", account_id="ig1", source_sha256=SRC_S2, phash=HASH_B, segments=SEG_1, hours_ago=72)
    world.seed_post("a3", account_id="ig1", source_sha256=SRC_S3, phash=HASH_D, segments=SEG_1, hours_ago=48)

    b1 = world.add_clip("b1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=99.0)
    b2 = world.add_clip("b2", source_sha256=SRC_S2, phash=HASH_B, segments=SEG_2, score=95.0)
    b3 = world.add_clip("b3", source_sha256=SRC_S3, phash=HASH_D, segments=SEG_2, score=90.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=40.0)

    assert world.pick("ig1") == c
    assert str(world.dry_stage("ig1")["clip"]) == c
    for bid in (b1, b2, b3):
        assert world.clip_status(bid) == "ready"


def test_rule1_window_orders_by_posted_at_newest_first_not_row_id(world):
    """A inserted first (lowest row id) but with newest posted_at is inside the last 3 posts."""
    world.seed_post("a-newest", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    world.seed_post("x1-old", account_id="ig1", source_sha256=SRC_T, phash=HASH_B, segments=SEG_1, hours_ago=120)
    world.seed_post("x2-old", account_id="ig1", source_sha256=SRC_T, phash=HASH_D, segments=SEG_2, hours_ago=96)
    world.seed_post("x3-old", account_id="ig1", source_sha256=SRC_T, phash=HASH_E, segments=SEG_3, hours_ago=72)

    world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == c


def test_rule1_window_oldest_posted_at_with_highest_row_id_is_outside_last_three(world):
    """A inserted last (highest row id) but with oldest posted_at is 4th and outside the last 3 posts."""
    world.seed_post("x1", account_id="ig1", source_sha256=SRC_T, phash=HASH_B, segments=SEG_1, hours_ago=96)
    world.seed_post("x2", account_id="ig1", source_sha256=SRC_T, phash=HASH_D, segments=SEG_2, hours_ago=72)
    world.seed_post("x3", account_id="ig1", source_sha256=SRC_T, phash=HASH_E, segments=SEG_3, hours_ago=48)
    world.seed_post("a-oldest", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=144)

    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == b


@pytest.mark.parametrize("offset_name", ["exact_0", "dist_1", "exact_max"])
def test_rule1_hash_within_phash_max_distance_is_lookalike(world, loop, offset_name):
    """Hamming distance 0, 1, and exact PHASH_MAX_DISTANCE from a recent post hash are look-alikes."""
    dist = {"exact_0": 0, "dist_1": 1, "exact_max": loop.PHASH_MAX_DISTANCE}[offset_name]
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_ZERO, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=hex_at_distance(HASH_ZERO, dist), segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == c
    assert str(world.dry_stage("ig1")["clip"]) == c
    assert world.clip_status(b) == "ready"


def test_rule1_hash_beyond_phash_max_distance_is_not_lookalike(world, loop):
    """Hamming distance PHASH_MAX_DISTANCE + 1 is not a look-alike: higher-scored B is picked."""
    far_hash = hex_at_distance(HASH_ZERO, loop.PHASH_MAX_DISTANCE + 1)
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_ZERO, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=far_hash, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b


# ================================================================================================================
# Rule 1: Post statuses that count vs statuses that do not count
# ================================================================================================================
@pytest.mark.parametrize("post_status", COUNTING_STATUSES)
def test_rule1_counting_post_statuses_trigger_lookalike(world, post_status):
    """Posts on the account with status published, unknown, lost, or pending count in the last 3."""
    world.seed_post("a", account_id="ig1", status=post_status, source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == c
    dry = world.dry_stage("ig1")
    if post_status == "published" or dry["action"] == "would_post":
        assert dry["action"] == "would_post" and str(dry["clip"]) == c, dry
    assert world.clip_status(b) == "ready"


def test_rule1_counting_post_statuses_fill_the_window_of_three(world):
    """Intervening unknown, lost, and pending posts all count and push an earlier published post out."""
    world.seed_post("a", account_id="ig1", status="published", source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=120)
    world.seed_post("x1", account_id="ig1", status="unknown", source_sha256=SRC_T,
                    phash=HASH_B, segments=SEG_1, hours_ago=96)
    world.seed_post("x2", account_id="ig1", status="lost", source_sha256=SRC_T,
                    phash=HASH_D, segments=SEG_2, hours_ago=72)
    world.seed_post("x3", account_id="ig1", status="pending", source_sha256=SRC_T,
                    phash=HASH_E, segments=SEG_3, hours_ago=48)

    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == b
    cands, stats = world.scan("ig1", mark=False)
    assert len(cands) == 2 and stats["ready"] == 2 and stats["duplicate"] == 0


@pytest.mark.parametrize("post_status", NON_COUNTING_STATUSES)
def test_rule1_non_counting_post_statuses_do_not_trigger_lookalike(world, post_status):
    """Posts with status outside {published, unknown, lost, pending} do not make B a look-alike."""
    world.seed_post("a", account_id="ig1", status=post_status, source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b


@pytest.mark.parametrize("post_status", NON_COUNTING_STATUSES)
def test_rule1_non_counting_post_statuses_do_not_push_older_post_out_of_window(world, post_status):
    """Non-counting posts after A do not consume slots in the window of 3: A is still in the last 3."""
    world.seed_post("a", account_id="ig1", status="published", source_sha256=SRC_S,
                    phash=HASH_A, segments=SEG_1, hours_ago=120)
    for idx, hrs in enumerate((96, 72, 48)):
        world.seed_post(
            f"bad-{idx}",
            account_id="ig1",
            status=post_status,
            source_sha256=SRC_T,
            phash=[HASH_B, HASH_D, HASH_E][idx],
            segments=[SEG_1, SEG_2, SEG_3][idx],
            hours_ago=hrs,
        )

    world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == c
    assert str(world.dry_stage("ig1")["clip"]) == c


# ================================================================================================================
# Rule 2: Existing preference order preserved within each group, and multi-post spacing flow
# ================================================================================================================
def test_rule2_existing_originality_order_preserved_within_rest_under_five_posts(world):
    """Under 5 posts, non-look-alikes beat a more-original look-alike; within the rest, originality wins."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b-lookalike", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2,
                       score=99.0, originality=THREE_LAYERS)
    c_orig = world.add_clip("c-orig", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1,
                            score=55.0, originality=TWO_LAYERS)
    world.add_clip("c-plain", source_sha256=SRC_T, phash=HASH_D, segments=SEG_2,
                   score=90.0, originality=ONE_LAYER)

    assert world.pick("ig1") == c_orig
    assert str(world.dry_stage("ig1")["clip"]) == c_orig
    assert world.clip_status(b) == "ready"


def test_rule2_existing_score_order_preserved_within_rest_after_five_posts(world):
    """After 5 published posts, score order applies within the rest while the top-scored look-alike waits."""
    for idx, (h, hrs) in enumerate([(HASH_B, 144), (HASH_D, 120), (HASH_E, 96), (HASH_F, 72)]):
        world.seed_post(f"old-{idx}", account_id="ig1", source_sha256=SRC_T, phash=h,
                        segments=[{"start": 10.0 + idx * 50.0, "end": 40.0 + idx * 50.0}], hours_ago=hrs)
    world.seed_post("a-last", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)

    b = world.add_clip("b-lookalike", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2,
                       score=99.0, originality=ONE_LAYER)
    c_high = world.add_clip("c-high", source_sha256=SRC_S2, phash=HASH_C, segments=SEG_1,
                            score=75.0, originality=ONE_LAYER)
    world.add_clip("c-low", source_sha256=SRC_S3, phash=HASH_G, segments=SEG_1,
                   score=50.0, originality=THREE_LAYERS)

    assert world.pick("ig1") == c_high
    assert str(world.dry_stage("ig1")["clip"]) == c_high
    assert world.clip_status(b) == "ready"


def test_rule2_best_lookalike_picked_by_existing_order_when_rest_is_empty(world):
    """When only look-alikes are eligible, the best look-alike by existing order is picked."""
    # Under 5 posts: more originality layers wins among look-alikes
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b_orig = world.add_clip("b-orig", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2,
                            score=60.0, originality=TWO_LAYERS)
    b_plain = world.add_clip("b-plain", source_sha256=SRC_S, phash=HASH_A, segments=SEG_3,
                             score=95.0, originality=ONE_LAYER)
    assert world.pick("ig1") == b_orig

    # Add 4 older published posts so ig1 has 5 published posts total: now score wins among look-alikes
    for idx, (h, hrs) in enumerate([(HASH_B, 168), (HASH_D, 144), (HASH_E, 120), (HASH_F, 96)]):
        world.seed_post(f"old-{idx}", account_id="ig1", source_sha256=SRC_T, phash=h,
                        segments=[{"start": 10.0 + idx * 50.0, "end": 40.0 + idx * 50.0}], hours_ago=hrs)
    assert world.pick("ig1") == b_plain


def test_rule2_end_to_end_sequential_posts_space_lookalike_by_three_and_then_pick_it(world, monkeypatch):
    """Full spacing flow: B waits through 3 other posts (C1, C2, C3), then beats C4 on the 4th post."""
    from autoclip import loop

    clock = FakeClock(NOW).install(monkeypatch)
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)

    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=99.0)
    c1 = world.add_clip("c1", source_sha256=SRC_T, phash=HASH_B, segments=SEG_1, score=70.0)
    c2 = world.add_clip("c2", source_sha256=SRC_T, phash=HASH_C, segments=SEG_2, score=65.0)
    c3 = world.add_clip("c3", source_sha256=SRC_T, phash=HASH_D, segments=SEG_3, score=60.0)
    c4 = world.add_clip("c4", source_sha256=SRC_T, phash=HASH_E, segments=SEG_4, score=55.0)

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)

    # First three posts must be C1, C2, C3 while B stays ready
    for expected in (c1, c2, c3):
        loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
        assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(expected))
        assert world.clip_status(b) == "ready", f"B must remain ready after posting {expected}"
        clock.advance(timedelta(days=1))

    # Fourth post: three posts (C1, C2, C3) are now between A and B -> B beats C4
    loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
    assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(b))
    assert world.clip_status(c4) == "ready"


def test_rule2_end_to_end_lookalike_picked_later_when_nothing_else_remains(world, monkeypatch):
    """After C is posted, only look-alike B remains ready and is picked on the next posting pass."""
    from autoclip import loop

    clock = FakeClock(NOW).install(monkeypatch)
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    spy = install_post_spy(monkeypatch)
    install_submit(monkeypatch)

    loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
    assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(c))
    assert world.clip_status(b) == "ready"

    clock.advance(timedelta(days=1))
    loop.post_stage(world.env.conn, world.env.cfg, now=clock.now(), account_id="ig1", dry_run=False)
    assert str(spy.calls[-1]["video_path"]) == str(world.clip_path(b))


# ================================================================================================================
# Rule 3: Clips or posts without a hash are never look-alikes
# ================================================================================================================
@pytest.mark.parametrize("post_phash, b_phash, b_has_key", [
    (HASH_A, "", True),
    (HASH_A, None, True),
    (HASH_A, None, False),
    ("", "", True),
    (None, None, False),
], ids=["post_hashed_b_empty", "post_hashed_b_none", "post_hashed_b_omitted", "both_empty", "both_omitted"])
def test_rule3_ready_clip_without_hash_is_never_lookalike(world, post_phash, b_phash, b_has_key):
    """Rule 3: a ready clip with empty, None, or omitted phash is never treated as a look-alike."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=post_phash,
                    include_phash_key=(post_phash is not None), segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=b_phash, include_phash_key=b_has_key,
                       segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b


@pytest.mark.parametrize("post_phash, post_has_key", [
    ("", True),
    (None, True),
    (None, False),
], ids=["post_empty", "post_none", "post_omitted"])
def test_rule3_recent_post_without_hash_makes_nothing_a_lookalike(world, post_phash, post_has_key):
    """Rule 3: a recent post whose clip has no hash never makes any ready clip a look-alike."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=post_phash,
                    include_phash_key=post_has_key, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b


def test_rule3_ready_clip_without_hash_beats_lookalike_clip(world):
    """Rule 3: a hashless ready clip C is in the rest and beats a higher-scored look-alike B."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash="", segments=SEG_1, score=50.0)

    assert world.pick("ig1") == c
    assert str(world.dry_stage("ig1")["clip"]) == c
    assert world.clip_status(b) == "ready"


def test_rule3_recent_post_without_hash_still_occupies_one_of_last_three_slots(world):
    """ASSUMPTION: a hashless recent post counts as one of the account's last 3 posts, pushing A to 4th."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=120)
    world.seed_post("x1-nohash", account_id="ig1", source_sha256=SRC_T, phash="", segments=SEG_1, hours_ago=96)
    world.seed_post("x2", account_id="ig1", source_sha256=SRC_T, phash=HASH_D, segments=SEG_2, hours_ago=72)
    world.seed_post("x3", account_id="ig1", source_sha256=SRC_T, phash=HASH_E, segments=SEG_3, hours_ago=48)

    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_4, score=50.0)

    assert world.pick("ig1") == b
    assert str(world.dry_stage("ig1")["clip"]) == b


# ================================================================================================================
# Rule 4: Read-only scans, counters, reason texts, buffer counting, and existing duplicate check
# ================================================================================================================
def test_rule4_read_only_scans_match_real_pick_and_change_nothing(world):
    """Rule 4: dry run, remote.tick(), and scan_clips(mark=False) report the real pick and mutate nothing."""
    from autoclip import remote

    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    before = world.snapshot()

    def _without_pacing_kv(snap: dict) -> dict:
        return {
            **snap,
            "kv": [(k, v) for k, v in snap["kv"] if not str(k).startswith("pacing:")],
        }

    cands, stats = world.scan("ig1", mark=False)
    assert set(cand_ids(cands)) == {b, c}
    assert stats["ready"] == 2
    assert stats["duplicate"] == 0
    assert world.snapshot() == before, "scan_clips(mark=False) must not mutate the database"

    dry = world.dry_stage("ig1")
    assert dry["action"] == "would_post" and str(dry["clip"]) == c, dry
    assert _without_pacing_kv(world.snapshot()) == _without_pacing_kv(before), (
        "post_stage(dry_run=True) must not mutate clips, posts, other tables, or non-pacing kv rows"
    )

    for minutes in (0, 5):
        st = world.tick(now=NOW + timedelta(minutes=minutes))
        plan = plan_of(st)["ig1"]
        assert plan["action"] == "would_post" and str(plan["clip"]) == c, plan
        camp_entry = next(x for x in st["campaigns"] if x["id"] == "cr-pod")
        assert camp_entry["ready"] == 2
        formatted = remote.format_status(st)
        assert EM_DASH not in formatted
    assert _without_pacing_kv(world.snapshot()) == _without_pacing_kv(before), (
        "remote.tick() must not mutate clips, posts, other tables, or non-pacing kv rows"
    )

    # Real pick matches read-only scans and still does not exclude or mark B
    assert world.pick("ig1") == c
    assert world.clip_status(b) == "ready"
    assert not world.clip_json(b).get("exclude_reason")


def test_rule4_scan_clips_counters_unchanged_and_mark_true_never_excludes_lookalike(world):
    """Rule 4: scan_clips stats are identical whether B is a look-alike or not, and mark=True leaves B ready."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    c = world.add_clip("c", source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    cands_ro, stats_ro = world.scan("ig1", mark=False)
    cands_rw, stats_rw = world.scan("ig1", mark=True)
    assert set(cand_ids(cands_ro)) == {b, c}
    assert set(cand_ids(cands_rw)) == {b, c}
    assert stats_ro == stats_rw
    assert stats_rw["ready"] == 2
    assert stats_rw["duplicate"] == 0
    assert world.clip_status(b) == "ready"
    assert not world.clip_json(b).get("exclude_reason")

    # Control: change B's hash to a completely distinct hash -> exact same counter keys and values
    payload = world.clip_json(b)
    payload["phash"] = HASH_G
    world.env.conn.execute("UPDATE clips SET json=? WHERE id=?", (json.dumps(payload), b))
    world.env.conn.commit()
    _, stats_ctrl = world.scan("ig1", mark=False)
    assert stats_ro == stats_ctrl


@pytest.mark.parametrize("second_is_lookalike", [False, True], ids=["mixed_buffer", "all_lookalikes_buffer"])
def test_rule4_buffer_counting_counts_lookalike_clips_and_is_read_only(world, loop, second_is_lookalike):
    """Rule 4: clip_allowed counts look-alike ready clips in the lane buffer and mutates nothing."""
    from autoclip import db

    ig_camp = world.add_campaign("cr-ig-only", "Podcast Instagram Only", platforms=["instagram"])
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    world.add_clip("b1", campaign_id=ig_camp.id, source_sha256=SRC_S, phash=HASH_A, segments=SEG_2, score=95.0)
    if second_is_lookalike:
        world.add_clip("b2", campaign_id=ig_camp.id, source_sha256=SRC_S, phash=HASH_A, segments=SEG_3, score=85.0)
    else:
        world.add_clip("c", campaign_id=ig_camp.id, source_sha256=SRC_T, phash=HASH_C, segments=SEG_1, score=50.0)

    loaded = db.get_campaign(world.env.conn, ig_camp.id)
    assert loaded is not None

    use_settings(world.env, clip_buffer=2)
    before = world.snapshot()
    assert loop.clip_allowed(world.env.conn, world.env.cfg, loaded, NOW) is False
    assert world.snapshot() == before

    use_settings(world.env, clip_buffer=3)
    before = world.snapshot()
    assert loop.clip_allowed(world.env.conn, world.env.cfg, loaded, NOW) is True
    assert world.snapshot() == before


def test_rule4_existing_duplicate_phash_still_excluded_and_reason_text_unchanged(world, loop):
    """Control: clips failing the existing duplicate-phash check are still excluded, not kept as look-alikes."""
    world.seed_post("a", account_id="ig1", source_sha256=SRC_S, phash=HASH_A, segments=SEG_1, hours_ago=48)
    b_diff = world.add_clip("b-diff-src", source_sha256=SRC_T, phash=HASH_A, segments=SEG_2, score=95.0)
    b_ov = world.add_clip("b-overlap", source_sha256=SRC_S, phash=HASH_A, segments=SEG_OVERLAP, score=90.0)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["ready"] == 0
    assert stats["duplicate"] == 2
    assert world.clip_status(b_diff) == "excluded"
    assert world.clip_status(b_ov) == "excluded"

    reason = loop.no_clip_reason(world.acct("ig1"), stats)
    assert "2" in reason and "duplicate" in reason.lower(), reason
    assert EM_DASH not in reason
